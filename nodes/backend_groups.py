import json
import math

from ..common.constants import (
    MME_CORE_VERSION,
    MME_GROUP_LABEL,
    MME_RET_PROP,
)
from ..common.scene_utils import node_socket
from ..fx.constants import FX_GROUP_INTRINSICS
from ..fx.errors import FxError, FxUnsupported
from ..fx.function_info import (
    fx_comp_label,
    fx_function_info,
    fx_type_name,
)
from ..fx.interp.executor import FxExec
from ..fx.interp.intrinsics import fx_intrinsic_values
from ..fx.program import FxStruct
from ..fx.semantics import fx_sampler_texture_global
from ..fx.text import MME_LABEL_LIMIT
from ..fx.types import (
    FxValue,
    fx_count,
    fx_is_numeric,
    fx_resolve_type,
)
from .core_library import mme_core_group
from .images import mme_slot_image
from .names import mme_group_name
from .socket import MmeSock


# Environment used while building a shared group: it supplies no globals and turns texture reads into image-
# slot inputs of the group.
class MmeGroupEnv:
    def __init__(self, program):
        self.program = program
        self.rt_lookup = None

    def global_value(self, ex, g):
        return None

    def sample(self, ex, info, u, v, lod):
        g = fx_sampler_texture_global(self.program, info)
        slot = g.name if g is not None else (info.name if info is not None else "texture")
        point = info.point() if info else False
        address = info.address() if info else "WRAP"
        extension = {"CLAMP": "EXTEND", "MIRROR": "MIRROR"}.get(address, "REPEAT")
        return ex.B.image_slot(slot, "Closest" if point else "Linear", extension, u, v)


# Everything about shared node groups for the tree backends: HLSL functions and intrinsics as reusable groups,
# vector/matrix packing,
# and native node versions of common intrinsics.
class MmeGroupCalls:
    group_mode = False
    use_shared_groups = True
    resolved_intrinsic = None

    # How a group exposes a value: float3 as one vector socket, float4x4 as one matrix socket (Geometry Nodes
    # only), anything else as separate float sockets.
    def iface_kind(self, t):
        if t == ("f", (3,)):
            return "VECTOR"
        if t == ("f", (4, 4)) and self.tree_tag == "GN":
            return "MATRIX"
        return "FLOATS"

    @staticmethod
    def vector_source(comps):
        """Recover a vector from its three ordered Separate XYZ outputs."""
        if len(comps) == 3 and all(isinstance(c, MmeSock) for c in comps):
            node = comps[0].socket.node
            if (
                node.bl_idname == "ShaderNodeSeparateXYZ"
                and all(c.socket.node == node for c in comps)
                and [c.socket.identifier for c in comps] == [o.identifier for o in node.outputs[:3]]
                and node.inputs[0].is_linked
            ):
                source = node.inputs[0].links[0].from_socket
                if source.type == "VECTOR":
                    return MmeSock(source)
        return None

    # Packs three scalars into a vector socket, or a plain tuple while all are constants.
    def vector_of(self, comps, force=False):
        comps = list(comps)
        if not force and all(not isinstance(c, MmeSock) for c in comps):
            return tuple(float(c) for c in comps)
        source = self.vector_source(comps)
        if source is not None:
            return source
        key = ("vec3",) + tuple(self.key(c) for c in comps)
        found = self.cache.get(key)
        if found is not None:
            return found
        node = self.new("ShaderNodeCombineXYZ")
        for k, comp in enumerate(comps):
            self.feed(node.inputs[k], comp)
        result = MmeSock(node.outputs[0])
        self.cache[key] = result
        return result

    def split_vector(self, value):
        if not isinstance(value, MmeSock):
            return [float(v) for v in value]
        key = ("split3", self.key(value))
        found = self.cache.get(key)
        if found is not None:
            return list(found)
        combine = value.socket.node
        # Keep the Combine XYZ when one of its lanes performs a socket conversion.
        if combine.bl_idname == "ShaderNodeCombineXYZ" and not combine.mute:
            sources = [lane.links[0].from_socket for lane in combine.inputs if lane.is_linked]
            if len(sources) == 3 and all(source.type == "VALUE" for source in sources):
                comps = [MmeSock(source) for source in sources]
                self.cache[key] = comps
                return list(comps)
        node = self.new("ShaderNodeSeparateXYZ")
        self.links.new(value.socket, node.inputs[0])
        comps = [MmeSock(node.outputs[k]) for k in range(3)]
        self.cache[key] = comps
        return list(comps)

    def bypass_vector_round_trips(self):
        """Forward live float lanes after the compiler knows which outputs survived."""
        changed = False
        if self.tree.bl_idname == "ShaderNodeTree" and getattr(self, "vector_arithmetic", False):
            # A sampled RGB color already converts to XYZ at a vector input.
            # Keep interpolant readers intact for the vertex export liveness pass.
            for combine in self.nodes:
                if combine.type != "COMBXYZ" or combine.mute or not all(s.is_linked for s in combine.inputs):
                    continue
                lanes = [s.links[0].from_socket for s in combine.inputs]
                split = lanes[0].node
                if (split.type != "SEPARATE_COLOR" or split.mode != "RGB" or split.mute
                        or lanes != list(split.outputs[:3]) or not split.inputs[0].is_linked):
                    continue
                color = split.inputs[0].links[0].from_socket
                if color.type != "RGBA" or color.node.type not in {"TEX_IMAGE", "GROUP"}:
                    continue
                for link in list(combine.outputs[0].links):
                    if link.to_socket.type == "VECTOR" and not link.to_socket.is_multi_input:
                        self.links.new(color, link.to_socket)
                        changed = True
        for separate in self.nodes:
            if separate.bl_idname != "ShaderNodeSeparateXYZ" or separate.mute or not separate.inputs[0].is_linked:
                continue
            combine = separate.inputs[0].links[0].from_node
            if combine.bl_idname != "ShaderNodeCombineXYZ" or combine.mute:
                continue
            live = [(lane, list(out.links)) for lane, out in zip(combine.inputs, separate.outputs) if out.is_linked]
            if not live or any(not self._can_forward_vector_lane(lane, links) for lane, links in live):
                continue
            for lane, links in live:
                if lane.is_linked:
                    source = lane.links[0].from_socket
                    for link in links:
                        self.links.new(source, link.to_socket)
                else:
                    for link in links:
                        target = link.to_socket
                        target.default_value = lane.default_value
                        self.links.remove(link)
            changed = True
        return changed

    @staticmethod
    def _can_forward_vector_lane(lane, links):
        if lane.is_linked:
            return (lane.links[0].from_socket.type == "VALUE"
                    and all(not link.to_socket.is_multi_input for link in links))
        # Math inputs use the same float storage as Combine XYZ. Other socket
        # types can apply a conversion or supply a field when left unlinked.
        return math.isfinite(lane.default_value) and all(
            link.to_node.bl_idname == "ShaderNodeMath" and not link.to_node.mute
            and link.to_socket.type == "VALUE" and link.to_socket.enabled for link in links
        )

    def pack_vector_math(self):
        """Replace private, lane-wise float math feeding a Combine XYZ."""
        incoming, uses = {}, {}
        for link in self.links:
            incoming[link.to_socket] = link.from_socket
            uses[link.from_socket] = uses.get(link.from_socket, 0) + 1

        def operand(lanes):
            sources = [incoming.get(lane) for lane in lanes]
            if all(source is None for source in sources):
                return tuple(lane.default_value for lane in lanes)
            if any(source is not None and source.type != "VALUE" for source in sources):
                return None
            if sources[0] is not None:
                if sources.count(sources[0]) == 3:
                    return MmeSock(sources[0])
                separate = sources[0].node
                if (separate.bl_idname == "ShaderNodeSeparateXYZ" and not separate.mute
                        and sources == list(separate.outputs)):
                    original = incoming.get(separate.inputs[0])
                    if original is not None and original.type == "VECTOR":
                        return MmeSock(original)
            return [MmeSock(source) if source is not None else lane.default_value
                    for lane, source in zip(lanes, sources)]

        def as_vector(value):
            if isinstance(value, tuple) or isinstance(value, MmeSock) and value.socket.type == "VECTOR":
                return value
            # The earlier prune can leave stale entries in the compiler cache.
            node = self.new("ShaderNodeCombineXYZ")
            for socket, lane in zip(node.inputs, value if isinstance(value, list) else [value] * 3):
                self.feed(socket, lane)
            return MmeSock(node.outputs[0])

        saved_block = self.block
        changed = False
        for combine in [node for node in self.nodes if node.bl_idname == "ShaderNodeCombineXYZ"]:
            links = list(combine.outputs[0].links)
            if combine.mute or not links or any(link.to_socket.is_multi_input for link in links):
                continue
            sources = [incoming.get(lane) for lane in combine.inputs]
            if any(source is None or uses[source] != 1 for source in sources):
                continue
            math = [source.node for source in sources]
            if any(node.bl_idname != "ShaderNodeMath" or node.use_clamp or node.mute for node in math):
                continue
            operation = math[0].operation
            if operation not in {"ADD", "SUBTRACT", "MULTIPLY"} or any(node.operation != operation for node in math):
                continue
            a, b = (operand([node.inputs[i] for node in math]) for i in range(2))
            if a is None or b is None:
                continue
            vector_a = isinstance(a, MmeSock) and a.socket.type == "VECTOR"
            vector_b = isinstance(b, MmeSock) and b.socket.type == "VECTOR"
            source, other = (a, b) if vector_a else (b, a)
            self.block = self.block_of.get(combine.name)
            node = self.new("ShaderNodeVectorMath")
            if operation == "MULTIPLY" and (vector_a or vector_b) and (
                isinstance(other, MmeSock) and other.socket.type == "VALUE"
                or isinstance(other, tuple) and other.count(other[0]) == 3
            ):
                node.operation = "SCALE"
                node.label = "Scale vector"
                self.feed_value(node.inputs[0], source)
                self.feed(node.inputs["Scale"], other if isinstance(other, MmeSock) else other[0])
            else:
                node.operation = operation
                node.label = combine.label or "Vector " + operation.lower()
                self.feed_value(node.inputs[0], as_vector(a))
                self.feed_value(node.inputs[1], as_vector(b))
            # Replacing a link can invalidate its RNA handle immediately.
            for target in [link.to_socket for link in links]:
                self.links.new(node.outputs[0], target)
                incoming[target] = node.outputs[0]
            changed = True
        self.block = saved_block
        return changed

    # Same shortcut as vector_of for 16 scalars and Combine/Separate Matrix.
    def matrix_of(self, comps):
        comps = list(comps)
        if all(isinstance(c, MmeSock) for c in comps):
            node = comps[0].socket.node
            if (
                node.bl_idname == "FunctionNodeSeparateMatrix"
                and all(c.socket.node == node for c in comps)
                and [c.socket.identifier for c in comps] == [o.identifier for o in node.outputs[:16]]
                and node.inputs[0].is_linked
            ):
                return MmeSock(node.inputs[0].links[0].from_socket)
        key = ("mat4",) + tuple(self.key(c) for c in comps)
        found = self.cache.get(key)
        if found is not None:
            return found
        node = self.new("FunctionNodeCombineMatrix")
        for k, comp in enumerate(comps):
            self.feed(node.inputs[k], comp)
        result = MmeSock(node.outputs[0])
        self.cache[key] = result
        return result

    def split_matrix(self, value):
        key = ("split16", self.key(value))
        found = self.cache.get(key)
        if found is not None:
            return list(found)
        node = self.new("FunctionNodeSeparateMatrix")
        self.links.new(value.socket, node.inputs[0])
        comps = [MmeSock(node.outputs[k]) for k in range(16)]
        self.cache[key] = comps
        return list(comps)

    def feed_value(self, socket, value):
        if isinstance(value, MmeSock):
            self.links.new(value.socket, socket)
        elif isinstance(value, tuple):
            socket.default_value = value
        else:
            self.feed(socket, value)

    def group_inputs(self, label, t):
        kind = self.iface_kind(t)
        if kind == "VECTOR":
            return FxValue(t, self.split_vector(self.new_input(label, "NodeSocketVector", label)))
        if kind == "MATRIX":
            return FxValue(t, self.split_matrix(self.new_input(label, "NodeSocketMatrix", label)))
        return FxValue(t, [self.new_input(fx_comp_label(label, t, k), "NodeSocketFloat", fx_comp_label(label, t, k)) for k in range(fx_count(t[1]))])

    def group_outputs(self, label, value):
        if isinstance(value.t, FxStruct):
            return [socket for name, *_ in value.t.members
                    for socket in self.group_outputs(f"{label}.{name}", value.c[name])]
        t = ("f", value.t[1])
        kind = self.iface_kind(t)
        if kind == "VECTOR":
            return [(label, self.vector_of(value.c, force=True), "NodeSocketVector")]
        if kind == "MATRIX":
            return [(label, self.matrix_of(value.c), "NodeSocketMatrix")]
        return [(fx_comp_label(label, t, k), c, "NodeSocketFloat") for k, c in enumerate(value.c)]

    # Builds a user HLSL function as a shared group, keyed by its content hash so the same function in another
    # effect reuses the group.
    def function_group(self, ex, function, ptypes, rt, info, captures):
        key = "fn:%s:%s:%s:vector:v%d" % (self.tree_tag, function.name, info["hash"], MME_CORE_VERSION)
        if info["slots"]:
            key += ":image-forwarding"
        if captures:
            key += ":" + ",".join(fx_type_name(value.t) for _name, _label, value in captures)
        name = mme_group_name("fn %s" % function.name, self.tree_tag, key)
        program = ex.program
        backend = type(self)

        def build(group):
            sub = backend(group)
            sub.group_mode = True
            sub_ex = FxExec(program, sub, MmeGroupEnv(program))
            values = [sub.group_inputs(p.name, pt) for p, pt in zip(function.params, ptypes)]
            for name, label, value in captures:
                sub_ex.overrides[name] = sub.group_inputs(label, value.t)
            result, _outs = sub_ex.run_function(function, values)
            result = sub_ex.convert(result, rt)
            sub.statement("return")
            sub.finish(sub.group_outputs("return", result))
            if fx_is_numeric(rt):
                group[MME_RET_PROP] = json.dumps([rt[0], list(rt[1])])
            group.description = "HLSL function %s from an MME effect" % function.name

        return mme_core_group(name, self.tree.bl_idname, key, build)

    def group_return_supported(self, program, t, parents=()):
        if fx_is_numeric(t):
            return True
        return isinstance(t, FxStruct) and t not in parents and bool(t.members) and all(
            array is None and self.group_return_supported(program, fx_resolve_type(member_type, program), (*parents, t))
            for _name, member_type, _semantic, array in t.members
        )

    # Builds an intrinsic overload (for example mul(float4, float4x4)) as a shared group, preferring the
    # native matrix nodes, then vector maths, then the generic implementation.
    def intrinsic_group_tree(self, ex, name, types):
        signature = "%s(%s)" % (name, ",".join(fx_type_name(t) for t in types))
        # Older matrix helpers in the library have a Group Input per lane.
        revision = ":shared_input" if name == "mul" and self.tree_tag == "GN" else ""
        key = "in:%s:%s%s:v%d" % (self.tree_tag, signature, revision, MME_CORE_VERSION)
        program = ex.program
        backend = type(self)

        def build(group):
            sub = backend(group)
            sub.group_mode = True
            sub_ex = FxExec(program, sub, MmeGroupEnv(program))
            labels = ["abc"[i] if i < 3 else "arg%d" % i for i in range(len(types))]
            sub.statement(signature)
            result = sub.matrix_intrinsic(name, types, labels)
            if result is None and name == "mul":
                result = sub.vector_mul(types, labels)
            if result is None:
                values = [sub.group_inputs(label, t) for label, t in zip(labels, types)]
                result = fx_intrinsic_values(sub_ex, name, values)
            rt = ("f", result.t[1])
            group[MME_RET_PROP] = json.dumps([rt[0], list(rt[1])])
            sub.finish(sub.group_outputs("result", FxValue(rt, result.c)))
            group.description = "HLSL intrinsic %s" % signature

        return mme_core_group(mme_group_name(signature, self.tree_tag, key), self.tree.bl_idname, key, build)

    # mul with a 4x4 matrix on Geometry Nodes maps onto the Matrix Multiply node. A vector becomes the first
    # column of a matrix and
    # the matrix is transposed when needed, since HLSL here uses row vectors and Blender uses column vectors.
    def matrix_intrinsic(self, name, types, labels):
        if self.tree_tag != "GN" or name != "mul":
            return None
        m4, v4 = ("f", (4, 4)), ("f", (4,))
        if types == [v4, m4] or types == [m4, v4]:
            vector_first = types[0] == v4
            v = self.group_inputs(labels[0] if vector_first else labels[1], v4)
            m = self.new_input(labels[1] if vector_first else labels[0], "NodeSocketMatrix", labels[1] if vector_first else labels[0])
            column = self.new("FunctionNodeCombineMatrix")
            column.label = "vector as a matrix column"
            for k in range(16):
                self.feed(column.inputs[k], v.c[k] if k < 4 else 0.0)
            source = m.socket
            if not vector_first:
                transpose = self.new("FunctionNodeTransposeMatrix")
                self.links.new(m.socket, transpose.inputs[0])
                source = transpose.outputs[0]
            multiply = self.new("FunctionNodeMatrixMultiply")
            self.links.new(source, multiply.inputs[0])
            self.links.new(column.outputs[0], multiply.inputs[1])
            out = self.split_matrix(MmeSock(multiply.outputs[0]))
            return FxValue(v4, out[:4])
        if types == [m4, m4]:
            a = self.new_input(labels[0], "NodeSocketMatrix", labels[0])
            b = self.new_input(labels[1], "NodeSocketMatrix", labels[1])
            multiply = self.new("FunctionNodeMatrixMultiply")
            self.links.new(b.socket, multiply.inputs[0])
            self.links.new(a.socket, multiply.inputs[1])
            return FxValue(m4, self.split_matrix(MmeSock(multiply.outputs[0])))
        return None

    def vm(self, op, label, a, b=None, scale=None, output="Vector", *, c=None):
        inputs = [("Vector", a)]
        if b is not None:
            inputs.append(("Vector_001", b))
        if c is not None:
            inputs.append(("Vector_002", c))
        if scale is not None:
            inputs.append(("Scale", scale))
        return self.native_node("ShaderNodeVectorMath", label, {"operation": op}, inputs, output)

    # Row vector times matrix as scaled row sums; the w component is computed separately with a dot product
    # when the matrix has four columns.
    def vec_mat(self, v, m, dims):
        rows, cols = dims
        k = min(len(v), rows)
        acc = None
        for i in range(k):
            row = self.vector_of(m[i * cols:i * cols + 3])
            term = self.vm("SCALE", "v[%d] * row %d" % (i, i), row, scale=v[i])
            acc = term if acc is None else self.vm("ADD", "sum of rows", acc, term)
        out = self.split_vector(acc)
        if cols == 4:
            column = self.vector_of([m[i * cols + 3] for i in range(3)])
            w = self.vm("DOT_PRODUCT", "w = dot(v.xyz, column w)", self.vector_of(v[:3]), column, output="Value")
            if k == 4:
                w = self.add(w, self.mul(v[3], m[3 * cols + 3]))
            out.append(w)
        return out

    # Matrix times column vector as one dot product per row.
    def mat_vec(self, m, dims, v):
        rows, cols = dims
        k = min(cols, len(v))
        vector = self.vector_of(v[:3])
        out = []
        for i in range(rows):
            value = self.vm("DOT_PRODUCT", "dot(row %d, v)" % i, self.vector_of(m[i * cols:i * cols + 3]), vector, output="Value")
            if k == 4:
                value = self.add(value, self.mul(m[i * cols + 3], v[3]))
            out.append(value)
        return out

    # mul() built from vector-maths nodes for the shader tree, where there is no matrix socket. Only 3- and
    # 4-wide shapes are handled; others return None.
    def vector_mul(self, types, labels):
        (da, db) = (types[0][1], types[1][1])
        ok = False
        if len(da) == 1 and len(db) == 2:
            ok = db[1] in (3, 4) and min(da[0], db[0]) in (3, 4)
        elif len(da) == 2 and len(db) == 1:
            ok = min(da[1], db[0]) in (3, 4)
        elif len(da) == 2 and len(db) == 2:
            ok = db[1] in (3, 4) and min(da[1], db[0]) in (3, 4)
        if not ok:
            return None
        a, b = [self.group_inputs(label, t) for label, t in zip(labels, types)]
        if len(da) == 1:
            return FxValue(("f", (db[1],)), self.vec_mat(a.c, b.c, db))
        if len(db) == 1:
            return FxValue(("f", (da[0],)), self.mat_vec(a.c, da, b.c))
        out = []
        for i in range(da[0]):
            out.extend(self.vec_mat(a.c[i * da[1]:(i + 1) * da[1]], b.c, db))
        return FxValue(("f", (da[0], db[1])), out)

    # Instantiates a shared group: feeds each argument to its whole-vector, whole-matrix or per-component
    # inputs and unpacks the result.
    # Identical calls (same group, same input sockets) are cached and reused.
    def place_group(self, group, names, values, out_name, label, slots=(), env=None, return_type=None, program=None):
        if return_type is None:
            try:
                ret = json.loads(group.get(MME_RET_PROP, '["f", []]'))
            except (TypeError, ValueError):
                ret = ["f", []]
            return_type = (ret[0], tuple(ret[1]))
        cache_key = ("call", group.name) + tuple(self.key(c) for v in values for c in v.c)
        found = self.cache.get(cache_key)
        if found is not None:
            return found
        node = self.new(self.group_idname)
        node.node_tree = group
        node.label = ("%s: %s" % (MME_GROUP_LABEL, label))[:MME_LABEL_LIMIT]
        inputs = {s.name: s for s in node.inputs}
        for name, value in zip(names, values):
            whole = inputs.get(name)
            if whole is not None and whole.type == "VECTOR":
                self.feed_value(whole, self.vector_of(value.c))
                continue
            if whole is not None and whole.type == "MATRIX":
                self.feed_value(whole, self.matrix_of(value.c))
                continue
            for k, comp in enumerate(value.c):
                target = inputs.get(fx_comp_label(name, value.t, k))
                if target is not None:
                    self.feed(target, comp)
        for slot in slots:
            name = "tex:" + slot
            target = inputs.get(name)
            if target is not None:
                if self.group_mode:
                    self.links.new(self.new_input(name, "NodeSocketImage", name).socket, target)
                else:
                    target.default_value = mme_slot_image(env, slot)
        outputs = {s.name: s for s in node.outputs}
        result = self.group_result(outputs, out_name, return_type, program)
        self.cache[cache_key] = result
        return result

    def group_result(self, outputs, out_name, rt, program):
        if isinstance(rt, FxStruct):
            return FxValue(rt, {
                name: self.group_result(outputs, f"{out_name}.{name}", fx_resolve_type(member_type, program), program)
                for name, member_type, _semantic, _array in rt.members
            })
        whole = outputs.get(out_name)
        if whole is not None and whole.type == "VECTOR":
            comps = self.split_vector(MmeSock(whole))
        elif whole is not None and whole.type == "MATRIX":
            comps = self.split_matrix(MmeSock(whole))
        else:
            comps = []
            for k in range(fx_count(rt[1])):
                socket = outputs.get(fx_comp_label(out_name, rt, k))
                comps.append(MmeSock(socket) if socket is not None else 0.0)
        return FxValue(rt, comps)

    # Decides whether a user function call can be a group call: the function must be pure, have no out
    # parameters or arrays,
    # and at least one argument must be non-constant. Otherwise the function is inlined.
    def call_group(self, ex, function, args):
        if not self.use_shared_groups:
            return None
        info = fx_function_info(ex.program, function)
        if not info["pure"] or (info["slots"] and not self.image_inputs):
            return None
        # Inline helpers that sample point geometry through the vertex environment.
        plan = getattr(ex.program, "particle_buffer", None)
        if plan and (plan.data in info["slots"] or plan.order in info["slots"]):
            return None
        params = function.params
        if len(args) != len(params):
            return None
        if any("out" in p.quals or "inout" in p.quals for p in params):
            return None
        try:
            rt = fx_resolve_type(function.ret, ex.program)
            ptypes = [fx_resolve_type(p.type, ex.program) for p in params]
            if not self.group_return_supported(ex.program, rt):
                return None
        except FxError:
            return None
        for p, pt, a in zip(params, ptypes, args):
            if p.array is not None or not fx_is_numeric(pt) or not fx_is_numeric(a.t):
                return None
        loop_values = [ex.overrides.get(name) for name in info["loop_inputs"]]
        if any(value is None or not fx_is_numeric(value.t) or value.t[1] for value in loop_values):
            return None
        captures = [(name, "LoopGetIndex " + name, value) for name, value in zip(info["loop_inputs"], loop_values)]
        captures.extend((name, "Global " + name, ex.global_value(name)) for name in info["global_inputs"])
        if any(not fx_is_numeric(value.t) for _name, _label, value in captures):
            return None
        values = [ex.convert(a, pt) for a, pt in zip(args, ptypes)] + [value for _name, _label, value in captures]
        if all(self.known(c) is not None for v in values for c in v.c):
            return None
        try:
            group = self.function_group(ex, function, ptypes, rt, info, captures)
        except FxUnsupported:
            # The caller may have constants that make an otherwise dynamic group body representable.
            return None
        label = "%s(%s)" % (function.name, ", ".join(p.name for p in params))
        names = [p.name for p in params] + [label for _name, label, _value in captures]
        result = self.place_group(group, names, values, "return", label, info["slots"], ex.env, rt, ex.program)
        return ex.convert(result, rt)

    # Creates (or reuses) a plain node with given properties and inputs; the cache key includes the properties
    # so different operations do not collide.
    def native_node(self, idname, label, props, inputs, output):
        key = ("native", idname, tuple(sorted(props.items()))) + tuple((n, self.key(v) if not isinstance(v, tuple) else v) for n, v in inputs)
        found = self.cache.get(key)
        if found is not None:
            return found
        node = self.new(idname)
        node.label = label
        for prop, value in props.items():
            setattr(node, prop, value)
        for identifier, value in inputs:
            self.feed_value(node_socket(node, identifier), value)
        result = MmeSock(node_socket(node, output, outputs=True))
        self.cache[key] = result
        return result

    # Maps an intrinsic onto a single native node (vector maths, clamp, map range or mix) when the argument
    # shapes allow it, so most shaders do not need a group per call.
    def native_intrinsic(self, ex, name, args):
        if not args or not all(fx_is_numeric(a.t) for a in args):
            return None
        if all(self.known(c) is not None for a in args for c in a.c):
            return None
        v3 = ("f", (3,))
        v4 = ("f", (4,))
        types = [("f", a.t[1]) for a in args]
        if name in ("dot", "length", "normalize") and all(t == v4 for t in types):
            a = args[0]
            b = args[1] if name == "dot" else args[0]
            d = self.vm("DOT_PRODUCT", "dot(xyz)", self.vector_of(a.c[:3]), self.vector_of(b.c[:3]), output="Value")
            d = self.add(d, self.mul(a.c[3], b.c[3]))
            if name == "dot":
                return FxValue(("f", ()), [d])
            length = self.unary("sqrt", d)
            if name == "length":
                return FxValue(("f", ()), [length])
            inv = self.select(self.cmp(">", length, 1e-20), self.div(1.0, length), 0.0)
            xyz = self.split_vector(self.vm("SCALE", "normalize xyz", self.vector_of(a.c[:3]), scale=inv))
            return FxValue(v4, xyz + [self.mul(a.c[3], inv)])
        if name in ("cross", "normalize", "length", "dot", "distance", "reflect") and all(t == v3 for t in types):
            vectors = [self.vector_of(a.c) for a in args]
            if name == "normalize":
                out = self.native_node("ShaderNodeVectorMath", "normalize", {"operation": "NORMALIZE"}, [("Vector", vectors[0])], "Vector")
                return FxValue(v3, self.split_vector(out))
            if name == "length":
                out = self.native_node("ShaderNodeVectorMath", "length", {"operation": "LENGTH"}, [("Vector", vectors[0])], "Value")
                return FxValue(("f", ()), [out])
            if name == "cross":
                out = self.native_node("ShaderNodeVectorMath", "cross", {"operation": "CROSS_PRODUCT"}, [("Vector", vectors[0]), ("Vector_001", vectors[1])], "Vector")
                return FxValue(v3, self.split_vector(out))
            if name == "dot":
                out = self.native_node("ShaderNodeVectorMath", "dot", {"operation": "DOT_PRODUCT"}, [("Vector", vectors[0]), ("Vector_001", vectors[1])], "Value")
                return FxValue(("f", ()), [out])
            if name == "distance":
                out = self.native_node("ShaderNodeVectorMath", "distance", {"operation": "DISTANCE"}, [("Vector", vectors[0]), ("Vector_001", vectors[1])], "Value")
                return FxValue(("f", ()), [out])
            d = self.native_node("ShaderNodeVectorMath", "dot(n, i)", {"operation": "DOT_PRODUCT"}, [("Vector", vectors[1]), ("Vector_001", vectors[0])], "Value")
            scaled = self.native_node("ShaderNodeVectorMath", "2 * dot(n, i) * n", {"operation": "SCALE"}, [("Vector", vectors[1]), ("Scale", self.mul(2.0, d))], "Vector")
            out = self.native_node("ShaderNodeVectorMath", "reflect", {"operation": "SUBTRACT"}, [("Vector", vectors[0]), ("Vector_001", scaled)], "Vector")
            return FxValue(v3, self.split_vector(out))
        if name == "lerp" and len(args) == 3:
            a, b, t = args
            if types[0] == v3 and types[1] == v3 and types[2] in (v3, ("f", ())):
                uniform = types[2] == ("f", ())
                factor = t.c[0] if uniform else self.vector_of(t.c)
                out = self.native_node(
                    "ShaderNodeMix",
                    "lerp",
                    {"data_type": "VECTOR", "factor_mode": "UNIFORM" if uniform else "NON_UNIFORM", "clamp_factor": False},
                    [("Factor_Float" if uniform else "Factor_Vector", factor), ("A_Vector", self.vector_of(a.c)), ("B_Vector", self.vector_of(b.c))],
                    "Result_Vector",
                )
                return FxValue(v3, self.split_vector(out))

            def mix(x, y, s):
                folded = self.fold(lambda p, q, r: p + (q - p) * r, x, y, s)
                if folded is not None:
                    return folded
                return self.native_node("ShaderNodeMix", "lerp", {"data_type": "FLOAT", "clamp_factor": False}, [("Factor_Float", s), ("A_Float", x), ("B_Float", y)], "Result_Float")

            return ex.elementwise(mix, FxValue(("f", a.t[1]), a.c), b, t)
        if name == "smoothstep" and len(args) == 3:

            def step(lo, hi, x):
                if self.known(lo) is not None and self.known(hi) is not None and self.known(x) is not None:
                    return self.np_smoothstep(lo, hi, x)
                return self.native_node(
                    "ShaderNodeMapRange",
                    "smoothstep",
                    {"data_type": "FLOAT", "interpolation_type": "SMOOTHSTEP", "clamp": True},
                    [("From Min", lo), ("From Max", hi), ("Value", x), ("To Min", 0.0), ("To Max", 1.0)],
                    "Result",
                )

            return ex.elementwise(step, FxValue(("f", args[0].t[1]), args[0].c), args[1], args[2])
        if name in ("saturate", "clamp"):
            lo_hi = [0.0, 1.0] if name == "saturate" else None

            def clamp(x, lo, hi):
                folded = self.fold(lambda p, q, r: min(max(p, q), r), x, lo, hi)
                if folded is not None:
                    return folded
                # saturate(saturate(x)) is common at VS output boundaries.
                # Only fold a second clamp with the very same limits.
                limits = self.key(lo), self.key(hi)
                if self.cache.get(("clamp_limits", self.key(x))) == limits:
                    return x
                result = self.native_node("ShaderNodeClamp", name, {"clamp_type": "MINMAX"},
                                          [("Value", x), ("Min", lo), ("Max", hi)], "Result")
                self.cache[("clamp_limits", self.key(result))] = limits
                return result

            if lo_hi is not None:
                a = args[0]
                return FxValue(("f", a.t[1]), [clamp(c, 0.0, 1.0) for c in a.c])
            if len(args) != 3:
                return None
            return ex.elementwise(clamp, args[0], args[1], args[2])
        return None

    def np_smoothstep(self, lo, hi, x):
        t = min(max((float(x) - float(lo)) / (float(hi) - float(lo)), 0.0), 1.0) if float(hi) != float(lo) else 0.0
        return t * t * (3.0 - 2.0 * t)

    def intrinsic_group(self, ex, name, args):
        if not self.use_shared_groups or name not in FX_GROUP_INTRINSICS or not args:
            return None
        if not all(fx_is_numeric(a.t) for a in args):
            return None
        if any(all(self.known(c) is not None for c in a.c) for a in args):
            return None
        if name == "mul" and not any(len(a.t[1]) == 2 for a in args):
            return None
        if name in ("dot", "length", "normalize", "distance") and max(fx_count(a.t[1]) for a in args) < 3:
            return None
        types = [("f", a.t[1]) for a in args]
        values = [FxValue(t, list(a.c)) for t, a in zip(types, args)]
        group = self.intrinsic_group_tree(ex, name, types)
        names = ["abc"[i] if i < 3 else "arg%d" % i for i in range(len(args))]
        return self.place_group(group, names, values, "result", name, (), ex.env)
