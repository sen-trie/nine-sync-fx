"""Recover object-space positions from a proven final camera projection."""

from ...fx.annotations import fx_annotation
from ...fx.errors import FxUnsupported
from ...fx.interp.executor import FxExec
from ...fx.interp.intrinsics import fx_intrinsic_values
from ...fx.types import FxValue, fx_is_numeric
from ...nodes.socket import MmeSock
from .node_math import point_difference


class PositionExec(FxExec):
    def __init__(self, program, backend, env):
        super().__init__(program, backend, env)
        self.projected = {}
        self.depth_bias = {}
        self.clipped = {}
        self.cull_mask = None
        self.visible_instances = {}
        self.scaled_clips = {}
        self.paper_clips = {}

    def run_function(self, function, args, *, untouched_out=None):
        if function.name in {"CalcSplineLength", "Spline3L"} and untouched_out is None:
            from .flow_board import matches, segment
            if matches(self):
                return segment(self, args), {}
        return super().run_function(function, args, untouched_out=untouched_out)

    def merge(self, mask, new, old):
        result = super().merge(mask, new, old)
        # A clone shader can early-return a zero homogeneous vector to hide
        # entire instances. Only transfer a proven loop-only mask to instancing.
        if self.env.analysis.loops and new.t == ("f", (4,)):
            if self.B.known(old.c[3]) == 1 and tuple(self.B.known(c) for c in new.c) == (0, 0, 0, 0):
                self.visible_instances[self.B.key(result.c[3])] = self.B.sub(1.0, mask)
            elif self.B.known(new.c[3]) == 1 and tuple(self.B.known(c) for c in old.c) == (0, 0, 0, 0):
                self.visible_instances[self.B.key(result.c[3])] = mask
        # A few particle deformers replace an entire projected vertex with
        # (0,0,0,-1). Keep the real clip value for all downstream shader reads.
        if (self.env.recover_position and new.t == ("f", (4,))
                and tuple(self.B.known(c) for c in new.c) == (0, 0, 0, -1)):
            source = tuple(self.B.key(c) for c in old.c)
            if source in self.projected:
                self.clipped[tuple(self.B.key(c) for c in result.c)] = source, mask
        elif self.projected and new.t == ("f", ()) and self.B.known(new.c[0]) is not None:
            # Negative Z or W cannot satisfy 0 <= Z <= W. Match only
            # when the three other projected components remain intact.
            if self.B.known(new.c[0]) < 0:
                for source in self.projected:
                    for axis in (2, 3):
                        if source[axis] == self.B.key(old.c[0]):
                            key = (*source[:axis], self.B.key(result.c[0]), *source[axis + 1:])
                            self.clipped[key] = source, mask
        return result

    def eval_assign(self, node):
        if (self.frames and self.frames[-1].function.name == "CalcModelProjPosition"
                and self.env.analysis.paper_surface):
            # The shader takes XY from the flattened point and Z/W from
            # a second projection. Express the same NDC with the latter W
            # so the inverse projection can recover a real mesh position.
            flat, depth = ("id", "pposFlat"), ("id", "ppos")
            ratio = ("bin", "/", ("member", depth, "z"), ("member", depth, "w"))
            if node == ("assign", "=", ("member", flat, "z"), ("bin", "*", ratio, ("member", flat, "w"))):
                a, b = self.eval(flat), self.eval(depth)
                if all(v.t == ("f", (4,)) and tuple(self.B.key(c) for c in v.c) in self.projected for v in (a, b)):
                    result = super().eval_assign(node)
                    # Leave shader reads of the original clip W untouched.
                    self.paper_clips[tuple(self.B.key(c) for c in self.eval(flat).c)] = b
                    return result
        # Track a distance bias separately from the actual shader value.
        # Varyings that read the modified depth must still see the original math.
        if not self.env.vertex_fields or not (_distance_bias(node) or self._overlay_bias(node)):
            return super().eval_assign(node)
        vector = node[2][1]
        original = tuple(self.B.key(c) for c in self.eval(vector).c)
        result = super().eval_assign(node)
        if original in self.projected:
            key = tuple(self.B.key(c) for c in self.eval(vector).c)
            self.depth_bias[key] = original
        return result

    def _overlay_bias(self, node):
        # Layered decals multiply a small depth slider by a constant rank
        # and a smooth distance fade. Only accept the original clip W.
        match node:
            case ('assign', '-=', ('member', ('member', ('id', _), _) as clip, 'z'),
                  ('bin', '*', ('bin', '*', ('bin', '*', ('call', 'max', [('id', name), ('num', 0, _)]),
                   ('id', fade)), ('id', rank)), ('member', source, 'w'))) if source == clip:
                pass
            case _:
                return False
        slider = self.program.globals.get(name)
        if (not slider or slider.type != 'float' or self.lookup(name)[0] is not None or self.lookup(rank)[0] is None
                or 'smoothstep' in self.program.functions or 'max' in self.program.functions):
            return False
        limit = fx_annotation(slider, "UIMax", self.program)
        order = self.eval(('id', rank))
        scale = self.B.known(order.c[0]) if order.t == ('f', ()) else None
        if not isinstance(limit, float) or scale is None or not (0 < scale <= 5 and 0 < limit <= .002):
            return False
        body = self.frames[-1].function.body[1]
        for previous, statement in zip(body, body[1:]):
            if statement != ('expr', node):
                continue
            match previous:
                case ('decl', 'float', [(var, None, ('bin', '-', ('num', 1, _),
                      ('call', 'smoothstep', [('num', near, _), ('num', far, _), ('id', _)])))], _):
                    return var == fade and 0 <= near < far
        return False

    def binary(self, op, left, right):
        if op == "-":
            value = point_difference(self.B, left, right)
            if value is not None:
                return value
        result = super().binary(op, left, right)
        if op == "*" and self.env.vertex_fields and result.t == ("f", (4,)):
            scale, clip = (left, right) if left.t == ("f", ()) else (right, left)
            if scale.t == ("f", ()) and clip.t == result.t:
                key = tuple(self.B.key(c) for c in clip.c)
                if key in self.projected and any(
                        v.t == scale.t and self.B.key(v.c[0]) == self.B.key(scale.c[0])
                        for v in self.env.vertex_parameters.values()):
                    self.scaled_clips[tuple(self.B.key(c) for c in result.c)] = key, scale
        return result

    def call_node(self, node):
        if (node[1] == "smoothstep" and getattr(self, "_flow_board", False)
                and self.frames and self.frames[-1].function.name == "Obj_VS"):
            # Both board fades default to zero width. Map Range would
            # otherwise make every board transparent, even inside the path.
            lo, hi, x = (self.eval(arg).c[0] for arg in node[2])
            width = self.B.cmp(">", hi, lo)
            fade = super().call_node(node).c[0]
            return self.scalar(self.B.select(width, fade, self.B.cmp(">", x, lo)))
        if node[1] != "mul" or "mul" in self.program.functions:
            return super().call_node(node)
        values = [self.eval(argument) for argument in node[2]]
        projection = False
        if len(values) == 2:
            vector, matrix = values
            projection = (fx_is_numeric(vector.t) and vector.t[1] == (4,) and matrix.t == ("f", (4, 4))
                          and tuple(self.B.key(c) for c in matrix.c) in self.env.projection_roots)
        if not projection and self.B.resolved_intrinsic is not None:
            grouped = self.B.resolved_intrinsic(self.B, "mul", values)
            if grouped is not None:
                return grouped
        result = fx_intrinsic_values(self, "mul", values)
        if projection:
            self.projected[tuple(self.B.key(c) for c in result.c)] = (
                FxValue(vector.t, list(vector.c)), list(result.c), matrix)
        return result

    def local_position(self, outputs):
        clip = outputs.get("POSITION0")
        if not fx_is_numeric(getattr(clip, "t", None)) or clip.t[1] != (4,):
            raise FxUnsupported("Vertex position recovery requires a float4 POSITION0 output.")
        # Hidden light markers can return a constant outside the D3D depth
        # range for the whole draw, without evaluating a camera projection.
        if tuple(self.B.known(c) for c in clip.c) == (0, 0, 1, 0):
            self.cull_mask = True
            self.env.warnings.add("The vertex shader clips the entire draw.")
            return FxValue(clip.t, self.env.attribute("POSITION0"))
        key = tuple(self.B.key(c) for c in clip.c)
        if key in self.paper_clips:
            depth = self.paper_clips[key]
            scale = self.B.div(depth.c[3], clip.c[3])
            clip = FxValue(clip.t, [self.B.mul(x, scale) for x in clip.c[:2]] + depth.c[2:])
            key = tuple(self.B.key(c) for c in clip.c)
        if key in self.scaled_clips:
            # A uniform positive factor cancels in XYZ/W and interpolation.
            # Keep the actual scaled output for other reads and hide nonpositive W.
            key, self.env.clip_scale = self.scaled_clips[key]
        if key in self.clipped:
            key, self.cull_mask = self.clipped[key]
            self.env.warnings.add("Vertex culling removes faces touching a culled point. Partial triangles are not clipped.")
        projection = self.projected.get(key)
        if projection is None and key in self.depth_bias:
            projection = self.projected[self.depth_bias[key]]
            self.env.warnings.add("Material geometry omits the distance-based raster depth bias.")
        if projection is not None:
            result, _, matrix = projection
        else:
            # XY-only clip edits retain the original depth and homogeneous W,
            # hence also retain clipping and perspective-correct interpolation.
            # Recover their local displacement with the live inverse camera matrix.
            matches = [value for projected, value in self.projected.items() if projected[2:] == key[2:]]
            if len(matches) != 1:
                if self.env.projection_camera_error is not None:
                    raise self.env.projection_camera_error
                raise FxUnsupported("Vertex position is not a proven final projection or depth-preserving XY clip edit.")
            original, projected, matrix = matches[0]
            inverse = self.B.new("FunctionNodeInvertMatrix")
            self.B.links.new(self.B.matrix_of(matrix.c).socket, inverse.inputs[0])
            transform = self.B.new("FunctionNodeTransformDirection")
            self.B.links.new(inverse.outputs[0], transform.inputs["Transform"])
            offset = self.B.vector_of([self.B.sub(clip.c[i], projected[i]) for i in range(2)] + [0.0], force=True)
            self.B.links.new(offset.socket, transform.inputs["Direction"])
            delta = self.B.split_vector(MmeSock(transform.outputs[0]))
            result = FxValue(original.t, [self.B.add(a, b) for a, b in zip(original.c[:3], delta)] + [original.c[3]])
            self.env.warnings.add("Depth-preserving XY clip edits use the live inverse camera projection.")
        visible = self.visible_instances.get(self.B.key(result.c[3]))
        if visible is not None and projection is not None:
            from .instances import instance_selection
            self.env.instance_selection = instance_selection(self.env, visible)
            result = FxValue(result.t, [*result.c[:3], 1.0])
        if self.B.known(result.c[3]) != 1.0:
            raise FxUnsupported("Recovered object-space position requires a constant homogeneous W of 1.")
        semantic = self.env.projection_roots[tuple(self.B.key(c) for c in matrix.c)]
        if semantic != "WORLDVIEWPROJECTION":
            from .scene_inputs import model_view, world_matrix
            world = semantic == "VIEWPROJECTION"
            source = world_matrix(self.env, self.env.obj) if world else model_view(self.env)
            inverse = self.B.new("FunctionNodeInvertMatrix")
            inverse.label = "World to model" if world else "View to model"
            self.B.links.new(self.B.matrix_of(source).socket, inverse.inputs[0])
            transform = self.B.new("FunctionNodeTransformPoint")
            self.B.links.new(inverse.outputs[0], transform.inputs["Transform"])
            self.B.links.new(self.B.vector_of(result.c[:3], force=True).socket, transform.inputs[0])
            result = FxValue(result.t, [*self.B.split_vector(MmeSock(transform.outputs[0])), 1.0])
        return result


def _distance_bias(node):
    match node:
        # Bounded normalized depth bias, faded by a saturated scalar.
        case ('assign', '-=', ('member', ('member', ('id', _), _) as clip, 'z'),
              ('bin', '*', ('bin', '*', ('num', amount, _), ('call', 'saturate', [('id', _)])),
               ('member', source, 'w'))):
            return source == clip and 0 < amount <= 0.001
        case ('assign', '-=', ('member', ('member', ('id', _), _), 'z'),
              ('call', 'max', [('num', 0, _), ('cast', 'int',
               ('bin', '*', ('bin', '-', ('id', _), ('num', start, _)), ('num', scale, _)))])):
            return start > 0 and scale > 0
    return False


def capture_cull(B, geometry, cull):
    if cull is True:
        return geometry, True
    # Capture on the input topology so vertex indices and positions stay stable.
    mask = B.new("GeometryNodeCaptureAttribute")
    mask.domain = "POINT"
    mask.capture_items.new("BOOLEAN", "Culled")
    B.links.new(geometry.socket, mask.inputs["Geometry"])
    B.links.new(cull.socket, mask.inputs["Culled"])
    return MmeSock(mask.outputs["Geometry"]), MmeSock(mask.outputs["Culled"])


def discard_culled(B, geometry, mask):
    drop = B.new("GeometryNodeDeleteGeometry")
    drop.domain, drop.mode = "POINT", "ALL"
    drop.label = "Cull hidden vertices"
    B.links.new(geometry.socket, drop.inputs["Geometry"])
    B.feed(drop.inputs["Selection"], mask)
    return MmeSock(drop.outputs["Geometry"])


def uses_corner_data(env, values):
    """Check only fields that survive into position or vertex visibility."""
    pending = [value.socket.node for value in values if isinstance(value, MmeSock)]
    seen = set()
    while pending:
        node = pending.pop()
        if node.name in seen:
            continue
        seen.add(node.name)
        if node.bl_idname == "GeometryNodeInputNamedAttribute":
            attribute = env.obj.data.attributes.get(node.inputs["Name"].default_value)
            if attribute and attribute.domain == "CORNER":
                return True
        pending.extend(link.from_node for socket in node.inputs for link in socket.links)
    return False


def is_passthrough(env, position):
    original = env.attribute("POSITION0")
    return all(env.backend.key(a) == env.backend.key(b) for a, b in zip(position.c[:3], original[:3]))
