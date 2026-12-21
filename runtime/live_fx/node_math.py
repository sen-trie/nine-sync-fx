"""Recognize typed operations that keep their evaluation order inside a helper."""

from ...fx.interp.intrinsics import fx_dot_comps, fx_gradient_noise
from ...fx.types import FxValue
from ...nodes.socket import MmeSock
from .node_library import call, helper


VECTOR = "NodeSocketVector"
FLOAT = "NodeSocketFloat"
FLOAT3 = ("f", (3,))
FLOAT4 = ("f", (4,))
PLANAR_FIELDS = tuple((name, FLOAT) for name in ("U", "V", "UU", "VU", "UV", "VV"))
HALF_FIELDS = tuple((name, VECTOR) for name in ("Light", "Eye", "Normal"))
SURFACE_FIELDS = tuple((name, FLOAT) for name in ("R", "G", "B", "Alpha"))
ROW_NAMES = ("X row", "Y row", "Z row")
ROW_FIELDS = tuple((name, VECTOR) for name in ("Source", *ROW_NAMES))
POINT_FIELDS = (*ROW_FIELDS, ("Translation", VECTOR))


def _planar(B, values):
    point = [values["U"], values["V"]]
    return [("U", fx_dot_comps(B, point, [values["UU"], values["VU"]]), FLOAT),
            ("V", fx_dot_comps(B, point, [values["UV"], values["VV"]]), FLOAT)]


def _half_dot(B, values):
    combined = B.vm("ADD", "Light + eye", values["Light"], values["Eye"])
    half = B.vm("NORMALIZE", "Half vector", combined)
    dot = B.vm("DOT_PRODUCT", "Half vector · normal", half, values["Normal"], output="Value")
    return [("Facing", dot, FLOAT)]


def planar_group(backend_type):
    return helper(backend_type, "GeometryNodeTree", "Planar row transform", 1, PLANAR_FIELDS, _planar)


def half_specular_group(backend_type):
    def emit(B, values):
        facing = _half_dot(B, values)[0][1]
        return [("Result", _specular(B, {"Facing": facing, "Exponent": values["Exponent"]}), FLOAT),
                ("Facing", facing, FLOAT)]

    return helper(backend_type, "ShaderNodeTree", "Half-vector specular", 2,
                  (*HALF_FIELDS, ("Exponent", FLOAT)), emit)


def _specular(B, values):
    return B.pow(B.max(0.0, values["Facing"]), values["Exponent"])


def _rim(B, values):
    facing = B.max(0.0, values["Facing"])
    bounded = B.native_node("ShaderNodeClamp", "saturate", {"clamp_type": "MINMAX"},
                            [("Value", facing), ("Min", 0.0), ("Max", 1.0)], "Result")
    return B.pow(B.sub(1.0, bounded), values["Exponent"])


def _lambert(B, values):
    return B.max(0.0, B.add(B.mul(values["Facing"], values["Scale"]), values["Offset"]))


def _hemisphere(B, values):
    amount = B.mul(B.add(values["Facing"], 1.0), .5)
    return B.native_node("ShaderNodeMix", "lerp",
                         {"data_type": "VECTOR", "factor_mode": "UNIFORM", "clamp_factor": False},
                         [("Factor_Float", amount), ("A_Vector", values["Ground"]),
                          ("B_Vector", values["Sky"])], "Result_Vector")


LIGHTING = {
    "Rim falloff": (_rim, (("Facing", FLOAT), ("Exponent", FLOAT)), FLOAT),
    "Half-Lambert": (_lambert, (("Facing", FLOAT), ("Scale", FLOAT), ("Offset", FLOAT)), FLOAT),
    "Hemisphere light": (_hemisphere, (("Facing", FLOAT), ("Ground", VECTOR), ("Sky", VECTOR)), VECTOR),
}


def lighting_group(backend_type, name):
    emit, fields, output = LIGHTING[name]
    return helper(backend_type, "ShaderNodeTree", name, 1, fields,
                  lambda B, values: [("Result", emit(B, values), output)])


def _lighting_call(B, name, values):
    return MmeSock(call(B, lighting_group(type(B), name), name, values)["Result"])


def _node_source(value, kind, operation=None):
    if isinstance(value, MmeSock):
        node = value.socket.node
        if node.bl_idname == kind and (operation is None or node.operation == operation):
            return node
    return None


def _node_arg(node, key):
    socket = node.inputs[key]
    return MmeSock(socket.links[0].from_socket) if socket.is_linked else socket.default_value


def _math_args(value, operation):
    node = _node_source(value, "ShaderNodeMath", operation)
    return (_node_arg(node, 0), _node_arg(node, 1)) if node and not node.use_clamp else ()


def _other_lane(args, constant):
    if len(args) != 2:
        return None
    a, b = args
    return b if a == constant else a if b == constant else None


def resolved_math(B, op, args):
    if op == "ADD":
        return resolved_spatial_math(B, op, args)
    if op == "MAXIMUM":
        additive = _math_args(_other_lane(args, 0.0), "ADD")
        for scaled, offset in (additive, additive[::-1]) if additive else ():
            product = _math_args(scaled, "MULTIPLY")
            if not product:
                continue
            for facing, scale in (product, product[::-1]):
                if _vector_source(facing, "DOT_PRODUCT") is not None:
                    return _lighting_call(B, "Half-Lambert", {"Facing": facing, "Scale": scale, "Offset": offset})
    if op == "POWER":
        base, exponent = args
        facing = _other_lane(_math_args(base, "MAXIMUM"), 0.0)
        if facing is not None:
            group = _node_source(facing, "ShaderNodeGroup")
            if group and group.label == "Half-vector facing" and group.node_tree == half_specular_group(type(B)):
                values = {name: _node_arg(group, name) for name, _ in HALF_FIELDS}
                outputs = call(B, half_specular_group(type(B)), "Half-vector specular",
                               {**values, "Exponent": exponent})
                return MmeSock(outputs["Result"])
        inverse = _math_args(base, "SUBTRACT")
        if inverse and inverse[0] == 1.0:
            clamp = _node_source(inverse[1], "ShaderNodeClamp")
            if clamp and clamp.clamp_type == "MINMAX" and _node_arg(clamp, "Min") == 0.0 and _node_arg(clamp, "Max") == 1.0:
                facing = _other_lane(_math_args(_node_arg(clamp, "Value"), "MAXIMUM"), 0.0)
                if _vector_source(facing, "DOT_PRODUCT") is not None:
                    return _lighting_call(B, "Rim falloff", {"Facing": facing, "Exponent": exponent})
    return None


def _hemisphere_lerp(B, args):
    if tuple(value.t for value in args) != (FLOAT3, FLOAT3, ("f", ())):
        return None
    biased = _other_lane(_math_args(args[2].c[0], "MULTIPLY"), .5)
    facing = _other_lane(_math_args(biased, "ADD"), 1.0)
    dot = _vector_source(facing, "DOT_PRODUCT")
    if dot is None or not any(not socket.is_linked and tuple(socket.default_value) == (0., 1., 0.)
                              for socket in dot.inputs[:2]):
        return None
    ground, sky = (B.vector_of(value.c) for value in args[:2])
    key = ("hemisphere light", *(B.key(value) if isinstance(value, MmeSock) else value
                                 for value in (facing, ground, sky)))
    if key not in B.cache:
        B.cache[key] = B.split_vector(_lighting_call(B, "Hemisphere light",
                                                     {"Facing": facing, "Ground": ground, "Sky": sky}))
    return FxValue(FLOAT3, B.cache[key])


def _project_rows(B, values):
    # Preserve fx_dot_comps' (x * row_x + y * row_y) + z * row_z order
    # independently in each lane, including the intermediate float32 rounding.
    x, y, z = [B.vm("SCALE", name, values[name], scale=component)
               for name, component in zip(ROW_NAMES, B.split_vector(values["Source"]))]
    return B.vm("ADD", "Row sum", B.vm("ADD", "X + Y", x, y), z)


def _translate_rows(B, values):
    return B.vm("ADD", "Translate", _project_rows(B, values), values["Translation"])


def point_row_group(backend_type, tree_type):
    def emit(B, values):
        return [("Result", _translate_rows(B, values), VECTOR)]

    label = f"FX point row transform ({backend_type.tree_tag})"
    return helper(backend_type, tree_type, label, 2, POINT_FIELDS, emit)


def normal_row_group(backend_type, tree_type):
    def emit(B, values):
        direction = _project_rows(B, values)
        normal = B.vm("NORMALIZE", "Normalize", direction)
        view = {"Source": normal, **{name: values["View " + name] for name in ROW_NAMES}}
        projected = _project_rows(B, view)
        return [("Normal", normal, VECTOR), *_sphere_uv(B, *B.split_vector(projected)[:2]),
                ("Direction", direction, VECTOR), *_sphere_uv(B, *B.split_vector(direction)[:2], prefix="Direction ")]

    return helper(backend_type, tree_type, f"FX normal row transform ({backend_type.tree_tag})",
                  6, (*ROW_FIELDS, *(("View " + name, VECTOR) for name in ROW_NAMES)), emit, align_ports=True)


def _sphere_uv(B, x, y, *, prefix=""):
    # Scaling by a power of two preserves the finite float32 result when fused.
    return [(prefix + "U", B.math("MULTIPLY_ADD", x, .5, .5), FLOAT),
            (prefix + "V", B.math("MULTIPLY_ADD", y, -.5, .5), FLOAT)]


def point_difference_group(backend_type):
    def emit(B, values):
        result = B.vm("SUBTRACT", "Direction", values["Target"], _translate_rows(B, values))
        return [("Direction", result, VECTOR)]

    return helper(backend_type, "GeometryNodeTree", "FX vector from transformed point", 2,
                  (*POINT_FIELDS, ("Target", VECTOR)), emit)


def _decode_rgb(B, rgb):
    # Share both branches across RGB. Each channel still chooses its own
    # branch, with equality at the sRGB breakpoint taking the linear path.
    channels = [B.native_node("ShaderNodeClamp", "saturate", {"clamp_type": "MINMAX"},
                              [("Value", value), ("Min", 0.0), ("Max", 1.0)], "Result")
                for value in rgb]
    color = B.vector_of(channels)
    offset = B.vm("ADD", "sRGB offset", color, (0.055,) * 3)
    base = B.vm("DIVIDE", "sRGB scale", offset, (1.055,) * 3)
    high = B.vm("POWER", "sRGB power", base, (2.4,) * 3)
    low = B.vm("DIVIDE", "sRGB linear", color, (12.92,) * 3)
    return [B.select(B.cmp(">", channel, 0.04045), nonlinear, linear)
            for channel, nonlinear, linear in zip(channels, B.split_vector(high), B.split_vector(low))]


def decode_sampler_rgb(B, rgba):
    def emit(backend, inputs):
        rgb = _decode_rgb(backend, [inputs[lane] for lane in "RGB"])
        return [(lane, value, "NodeSocketFloat") for lane, value in zip("RGB", rgb)]

    label = "Decode sRGB sample"
    fields = [(lane, "NodeSocketFloat") for lane in "RGB"]
    group = helper(type(B), B.tree.bl_idname, label, 1, fields, emit)
    outputs = call(B, group, label, dict(zip("RGB", rgba)))
    return [MmeSock(outputs[lane]) for lane in "RGB"] + [rgba[3]]


def surface_group(backend_type, encoded, *, additive=False):
    def emit(B, values):
        rgb = [values[lane] for lane in "RGB"]
        if encoded:
            rgb = _decode_rgb(B, rgb)
        combine = B.new("ShaderNodeCombineColor")
        for socket, value in zip(combine.inputs, rgb):
            B.feed(socket, value)
        emission = B.new("ShaderNodeEmission")
        B.links.new(combine.outputs[0], emission.inputs["Color"])
        if additive:
            B.feed(emission.inputs["Strength"], values["Alpha"])
            add = B.new("ShaderNodeAddShader")
            B.links.new(B.new("ShaderNodeBsdfTransparent").outputs[0], add.inputs[0])
            B.links.new(emission.outputs[0], add.inputs[1])
            return [("Surface", MmeSock(add.outputs[0]), "NodeSocketShader")]
        mix = B.new("ShaderNodeMixShader")
        B.feed(mix.inputs[0], values["Alpha"])
        B.links.new(B.new("ShaderNodeBsdfTransparent").outputs[0], mix.inputs[1])
        B.links.new(emission.outputs[0], mix.inputs[2])
        return [("Surface", MmeSock(mix.outputs[0]), "NodeSocketShader")]

    label = "Encoded FX surface" if encoded else "Linear FX surface"
    if additive:
        label += " (additive)"
    return helper(backend_type, "ShaderNodeTree", label, 2 if encoded else 1, SURFACE_FIELDS, emit)


def _vector_source(value, operation):
    return _node_source(value, "ShaderNodeVectorMath", operation)


def _specular_dot(B, args):
    if len(args) != 2 or any(value.t != FLOAT3 for value in args):
        return None
    half = _vector_source(B.vector_of(args[0].c), "NORMALIZE")
    normal = B.vector_of(args[1].c)
    if half is None or not half.inputs[0].is_linked or _vector_source(normal, "NORMALIZE") is None:
        return None
    combined = _vector_source(MmeSock(half.inputs[0].links[0].from_socket), "ADD")
    if combined is None or not all(socket.is_linked for socket in combined.inputs[:2]):
        return None
    left, right = (MmeSock(socket.links[0].from_socket) for socket in combined.inputs[:2])
    key = ("half-vector dot", B.key(left), B.key(right), B.key(normal))
    if key not in B.cache:
        outputs = call(B, half_specular_group(type(B)), "Half-vector facing",
                       {"Light": left, "Eye": right, "Normal": normal, "Exponent": 1.0})
        outputs["Facing"].node.inputs["Exponent"].hide = True
        B.cache[key] = MmeSock(outputs["Facing"])
    return FxValue(("f", ()), [B.cache[key]])


def _planar_mul(B, args):
    if len(args) != 2 or args[0].t != FLOAT4 or args[1].t != ("f", (4, 4)):
        return None
    point, matrix = args
    # Identify a two-lane transform with identity on the other spatial axis
    # and on W. The caller supplies signed coefficients in the FX row order.
    dynamic = {i for i, value in enumerate(matrix.c) if isinstance(value, MmeSock)}
    for u, v in ((0, 1), (0, 2), (1, 2)):
        active = (4*u + u, 4*v + u, 4*u + v, 4*v + v)
        if dynamic == set(active) and all(
            i in dynamic or value == float(i % 5 == 0) for i, value in enumerate(matrix.c)
        ):
            operands = [point.c[u], point.c[v], *(matrix.c[i] for i in active)]
            if any(B.known(value) is not None for value in operands):
                return None
            key = ("planar row transform", *(B.key(value) for value in operands))
            if key not in B.cache:
                outputs = call(B, planar_group(type(B)), "Rotate in source plane",
                               dict(zip((name for name, _ in PLANAR_FIELDS), operands)))
                B.cache[key] = (MmeSock(outputs["U"]), MmeSock(outputs["V"]))
                # Preserve the exact operands for the rigid clone proof.
                B.cache[("planar operands", *(B.key(x) for x in B.cache[key]))] = operands
            result = list(point.c)
            result[u], result[v] = B.cache[key]
            return FxValue(FLOAT4, result)
    return None


def _column_mul(B, args):
    """Project a vector onto a varying basis, keeping individual components available for UVs."""
    if len(args) != 2 or args[0].t != ("f", (3, 3)) or args[1].t != FLOAT3:
        return None
    matrix, source = args
    operands = (*matrix.c, *source.c)
    if any(B.known(value) is not None for value in operands):
        return None

    def emit(backend, values):
        return [(axis, backend.vm("DOT_PRODUCT", row, values[row], values["Source"], output="Value"), FLOAT)
                for axis, row in zip("XYZ", ROW_NAMES)]

    key = ("FX column transform", *(B.key(value) for value in operands))
    if key not in B.cache:
        label = "Project onto basis"
        group = helper(type(B), B.tree.bl_idname, label, 1, ROW_FIELDS, emit)
        values = {name: B.vector_of(matrix.c[i:i+3]) for name, i in zip(ROW_NAMES, (0, 3, 6))}
        values["Source"] = B.vector_of(source.c)
        outputs = call(B, group, label, values)
        B.cache[key] = [MmeSock(outputs[axis]) for axis in "XYZ"]
    return FxValue(FLOAT3, B.cache[key])


def _row_mul(B, args):
    if len(args) != 2:
        return None
    source, matrix = args
    if source.t in (FLOAT3, FLOAT4) and matrix.t == ("f", (3, 3)):
        point = False
        rows = [matrix.c[i:i+3] for i in (0, 3, 6)]
    elif (source.t == FLOAT4 and matrix.t == ("f", (4, 4)) and source.c[3] == 1.0
          and tuple(matrix.c[3::4]) == (0.0, 0.0, 0.0, 1.0)):
        point = True
        rows = [matrix.c[i:i+3] for i in (0, 4, 8, 12)]
    else:
        return None
    operands = (*source.c[:3], *(lane for row in rows for lane in row))
    if any(B.known(value) is not None for value in operands):
        return None
    key = ("FX row transform", point, *(B.key(value) for value in operands))
    if key not in B.cache:
        values = dict(zip((*ROW_NAMES, "Translation"), (B.vector_of(row) for row in rows)))
        values["Source"] = B.vector_of(source.c[:3])
        if point:
            outputs = call(B, point_row_group(type(B), B.tree.bl_idname), "Transform point", values)
            B.cache[key] = B.split_vector(MmeSock(outputs["Result"]))
        else:
            outputs = call(B, normal_row_group(type(B), B.tree.bl_idname), "Transform direction", values)
            node = outputs["Direction"].node
            for name in ROW_NAMES:
                node.inputs["View " + name].hide = True
            B.cache[key] = B.split_vector(MmeSock(outputs["Direction"]))
            B.cache["direction transform", id(values)] = node
        tag = "point-lane" if point else "direction-lane"
        for axis, component in enumerate(B.cache[key]):
            B.cache[tag, B.key(component)] = (values, axis)
    return FxValue(FLOAT4 if point else FLOAT3, B.cache[key] + ([1.0] if point else []))


def _transform_arguments(B, components, tag):
    lanes = [B.cache.get((tag, B.key(value))) for value in components]
    if any(lane is None for lane in lanes):
        return None
    values = lanes[0][0]
    if any(owner is not values or axis != i for i, (owner, axis) in enumerate(lanes)):
        return None
    return values


def _normalized_rows(B, args):
    if len(args) != 1 or args[0].t != FLOAT3:
        return None
    values = _transform_arguments(B, args[0].c, "direction-lane")
    if values is None:
        return None
    key = ("normalized rows", B.key(args[0].c[0]))
    if key not in B.cache:
        node = B.cache["direction transform", id(values)]
        node.label = "Transform and normalize direction"
        normal = MmeSock(node.outputs["Normal"])
        B.cache[key] = B.split_vector(normal)
        B.cache["normalized transform", B.key(normal)] = normal.socket.node
    return FxValue(FLOAT3, B.cache[key])


def point_difference(B, left, right):
    if left.t != FLOAT3 or right.t not in (FLOAT3, FLOAT4):
        return None
    values = _transform_arguments(B, right.c[:3], "point-lane")
    if values is None:
        return None
    key = ("vector from transformed point", B.key(right.c[0]), *(B.key(c) for c in left.c))
    if key not in B.cache:
        outputs = call(B, point_difference_group(type(B)), "Vector from transformed point",
                       {**values, "Target": B.vector_of(left.c)})
        B.cache[key] = B.split_vector(MmeSock(outputs["Direction"]))
    return FxValue(FLOAT3, B.cache[key])


def _normal_uv_outputs(B, values):
    node = B.cache.get(("normalized transform", B.key(values["Source"])))
    if node is None or node.inputs["View X row"].is_linked:
        return None
    rows = [values[name] for name in ROW_NAMES]
    pending = [value.socket.node for value in rows if isinstance(value, MmeSock)]
    upstream = set()
    while pending:
        current = pending.pop()
        if current == node:
            return None
        if current not in upstream:
            upstream.add(current)
            pending.extend(link.from_node for socket in current.inputs for link in socket.links)
    for name, value in zip(ROW_NAMES, rows):
        socket = node.inputs["View " + name]
        socket.hide = False
        B.feed_value(socket, value)
    node.label = "Transform normal and sphere UV"
    return node.outputs


def resolved_spatial_math(B, op, args):
    if op != "ADD":
        return None
    product = _math_args(_other_lane(args, .5), "MULTIPLY")
    if not product:
        return None
    component, scale = product if isinstance(product[0], MmeSock) else product[::-1]
    if not isinstance(component, MmeSock):
        return None
    lane = B.cache.get(("direction-lane", B.key(component)))
    if lane is None:
        return None
    values, axis = lane
    if axis >= 2 or scale != (.5, -.5)[axis]:
        return None
    key = ("spherical UV", *(B.key(value) for value in values.values()))
    if key not in B.cache:
        outputs = _normal_uv_outputs(B, values)
        if outputs is not None:
            B.cache[key] = tuple(MmeSock(outputs[name]) for name in ("U", "V"))
        else:
            node = B.cache["direction transform", id(values)]
            B.cache[key] = tuple(MmeSock(node.outputs[name]) for name in ("Direction U", "Direction V"))
    return B.cache[key][axis]


def resolved_intrinsic(B, name, args):
    if name == "noise" and len(args) == 1 and args[0].t == ("f", (2,)):
        if all(B.known(c) is not None for c in args[0].c):
            return None

        def emit(backend, values):
            return [("Value", fx_gradient_noise(backend, values["X"], values["Y"]), FLOAT)]

        label = "2D gradient noise"
        group = helper(type(B), B.tree.bl_idname, label, 1, [("X", FLOAT), ("Y", FLOAT)], emit)
        out = call(B, group, label, dict(zip("XY", args[0].c)))
        return FxValue(("f", ()), [MmeSock(out["Value"])])
    if name == "normalize":
        return _normalized_rows(B, args)
    if name == "dot" and B.tree_tag == "SH":
        return _specular_dot(B, args)
    if name == "mul":
        return _row_mul(B, args) or (_planar_mul(B, args) if B.tree_tag == "GN" else _column_mul(B, args))
    if name == "lerp" and B.tree_tag == "SH":
        # A constant endpoint selects one entire input. Keep dynamic
        # factors live, including exposed parameters currently set to 0 or 1.
        if len(args) == 3 and args[0].t == args[1].t and args[0].t[0] == "f" and args[2].t == ("f", ()):
            factor = B.known(args[2].c[0])
            if factor in (0., 1.):
                return args[int(factor)]
        return _hemisphere_lerp(B, args)
    return None
