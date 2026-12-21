"""Adapt the shared FX draw planner's loops to an existing evaluated mesh."""

from ...fx.interp.executor import FxExec
from ...fx.types import FxValue, fx_resolve_type
from ...fx.errors import FxUnsupported
from ...nodes.socket import MmeSock


def _dependent_counts(loops):
    counters = set()
    for variable, _, parameter in loops:
        if parameter in counters:
            return True
        if variable:
            counters.add(variable)
    return False


def _counter_type(env, variable):
    declaration = env.program.globals.get(variable)
    if declaration is None:
        raise FxUnsupported(f"Unknown LoopGetIndex global {variable!r}.")
    t = fx_resolve_type(declaration.type, env.program)
    if t not in (("i", ()), ("f", ())):
        raise FxUnsupported("LoopGetIndex requires a numeric scalar global.")
    return t


def loop_fields(env):
    if hasattr(env, "instance_fields"):
        return env.instance_fields
    B = env.backend
    counts, variables = [], {}
    name = "nsfx_" + B.tree["ninesync_fx_token"] + "_instance"
    dependent = _dependent_counts(env.analysis.loops)
    if dependent:
        for ordinal, (variable, _, _) in enumerate(env.analysis.loops):
            if not variable:
                continue
            attr = B.new("GeometryNodeInputNamedAttribute")
            attr.data_type = "INT"
            attr.inputs["Name"].default_value = f"{name}_{ordinal}"
            variables[variable] = FxValue(_counter_type(env, variable), [MmeSock(attr.outputs["Attribute"])])
        env.instance_fields = variables, None, name
        return env.instance_fields
    attr = B.new("GeometryNodeInputNamedAttribute")
    attr.data_type = "INT"
    attr.inputs["Name"].default_value = name
    remaining = MmeSock(attr.outputs["Attribute"])
    execution = FxExec(env.program, B, env)
    env._building_instance_counts = True
    try:
        for _, _, parameter in env.analysis.loops:
            counts.append(_uniform_count(env, execution, parameter))
    finally:
        env._building_instance_counts = False
    if env.analysis.hair_shells:
        counts[0] = B.add(1., B.mul(3., counts[0]))
        env.warnings.add("Hair layers use Blender transparency ordering. The initial loop index is zero.")
    for (variable, _count, _parameter), count in reversed(list(zip(env.analysis.loops, counts))):
        if variable:
            # Guard zero-count arithmetic; a zero loop still emits no geometry.
            if variable not in variables:
                variables[variable] = FxValue(_counter_type(env, variable), [B.imod(remaining, B.max(count, 1.0))])
        remaining = B.idiv(remaining, B.max(count, 1.0))
    total = 1.0
    for count in counts:
        total = B.mul(total, count)
    env.instance_fields = variables, total, name
    return env.instance_fields


def _uniform_count(env, execution, parameter):
    declaration = env.program.globals.get(parameter)
    if declaration is None:
        try:
            source = float(parameter)
        except ValueError:
            raise FxUnsupported(f"LoopByCount {parameter!r} references an unknown effect parameter.") from None
    else:
        if "static" in declaration.quals:
            raise FxUnsupported(f"LoopByCount {parameter!r} is static and is not an exposed native MME effect parameter.")
        value = execution.global_value(parameter)
        if value.t not in (("f", ()), ("i", ()), ("b", ())):
            raise FxUnsupported(f"LoopByCount {parameter!r} requires a uniform numeric scalar.")
        source = value.c[0]
    return env.backend.unary("floor", env.backend.max(source, 0.0))


def _store_index(B, points, name, index):
    store = B.new("GeometryNodeStoreNamedAttribute")
    store.domain, store.data_type = "POINT", "INT"
    store.inputs["Name"].default_value = name
    B.links.new(points, store.inputs["Geometry"])
    B.links.new(index, store.inputs["Value"])
    return store.outputs["Geometry"]


def _dependent_points(env, name):
    B = env.backend
    execution = FxExec(env.program, B, env)
    loops = env.analysis.loops

    def build(level, counters, attributes):
        variable, _, parameter = loops[level]
        count = counters.get(parameter)
        if count is None:
            count = _uniform_count(env, execution, parameter)
        attribute = f"{name}_{level}"
        if level == len(loops) - 1:
            points = B.new("GeometryNodePoints")
            B.feed(points.inputs["Count"], count)
            result = points.outputs[0]
            if variable:
                index = B.new("GeometryNodeInputIndex")
                result = _store_index(B, result, attribute, index.outputs[0])
            for outer_name, index_socket in attributes:
                result = _store_index(B, result, outer_name, index_socket)
            return result
        entry = B.new("GeometryNodeRepeatInput")
        exit = B.new("GeometryNodeRepeatOutput")
        entry.pair_with_output(exit)
        B.feed(entry.inputs["Iterations"], count)
        index = entry.outputs["Iteration"]
        if variable:
            counters = {**counters, variable: MmeSock(index)}
            attributes = (*attributes, (attribute, index))
        current = build(level + 1, counters, attributes)
        join = B.new("GeometryNodeJoinGeometry")
        # Blender inserts each new multi-input link before the previous links.
        B.links.new(current, join.inputs["Geometry"])
        B.links.new(entry.outputs["Geometry"], join.inputs["Geometry"])
        B.links.new(join.outputs["Geometry"], exit.inputs["Geometry"])
        return exit.outputs["Geometry"]

    env._building_instance_counts = True
    try:
        return build(0, {}, ())
    finally:
        env._building_instance_counts = False


def instance_selection(env, mask):
    """Accept only uniform math and the loop attributes present on instance points."""
    _, _, name = loop_fields(env)
    pending = [mask.socket.node]
    seen = set()
    while pending:
        node = pending.pop()
        if node.name in seen:
            continue
        seen.add(node.name)
        if node.bl_idname == "GeometryNodeInputNamedAttribute":
            key = node.inputs["Name"].default_value
            if key == name or key.startswith(name + "_"):
                continue
        if node.bl_idname not in {"NodeGroupInput", "ShaderNodeMath", "FunctionNodeIntegerMath",
                                  "FunctionNodeCompare", "FunctionNodeBooleanMath", "GeometryNodeSwitch",
                                  "ShaderNodeValue", "FunctionNodeInputInt", "NodeReroute"}:
            raise FxUnsupported("Clone visibility requires a uniform or loop-index condition.")
        pending.extend(link.from_node for socket in node.inputs for link in socket.links)
    return mask


def _split_offset(env, value, source):
    """Peel only additions and subtractions of instance-uniform fields."""
    B = env.backend
    terms = []
    while B.key(value) != B.key(source) and isinstance(value, MmeSock):
        node = value.socket.node
        if (node.bl_idname != "ShaderNodeMath" or node.operation not in {"ADD", "SUBTRACT"}
                or node.use_clamp or not node.inputs[0].is_linked):
            break
        rhs = node.inputs[1]
        delta = instance_selection(env, MmeSock(rhs.links[0].from_socket)) if rhs.is_linked else rhs.default_value
        terms.append((node.operation, delta))
        value = MmeSock(node.inputs[0].links[0].from_socket)
    result = 0.
    for op, delta in reversed(terms):
        result = B.add(result, delta) if op == "ADD" else B.sub(result, delta)
    return value, result


def instance_transform(env, position):
    """Prove a translation or a rigid XZ rotation about a possibly moving pivot."""
    B = env.backend
    x, y, z = env.attribute("POSITION0")[:3]
    try:
        (u, dx), (height, dy), (v, dz) = [
            _split_offset(env, value, source) for value, source in zip(position, (x, y, z))]
        if B.key(height) != B.key(y):
            return None
        rotation = None
        if B.key(u) != B.key(x) or B.key(v) != B.key(z):
            operands = B.cache.get(("planar operands", B.key(u), B.key(v)))
            if not operands:
                return None
            a, b, c, s, neg_s, c2 = operands
            ax, ox = _split_offset(env, a, x)
            bz, oz = _split_offset(env, b, z)
            if B.key(ax) != B.key(x) or B.key(bz) != B.key(z):
                return None
            if B.key(c) != B.key(c2) or B.key(neg_s) != B.key(B.neg(s)):
                return None
            cos, sin = c.socket.node, s.socket.node
            if any(node.bl_idname != "ShaderNodeMath" or node.operation != op or node.use_clamp
                   or not node.inputs[0].is_linked for node, op in ((cos, "COSINE"), (sin, "SINE"))):
                return None
            angle = cos.inputs[0].links[0].from_socket
            if angle != sin.inputs[0].links[0].from_socket:
                return None
            instance_selection(env, MmeSock(angle))
            # Blender swaps MMD Y and Z. Rotate the pre-translation as well as the mesh.
            rotation = B.vector_of((0., 0., B.neg(MmeSock(angle))), force=True)
            dx = B.add(dx, B.add(B.mul(ox, c), B.mul(oz, s)))
            dz = B.add(dz, B.add(B.mul(ox, neg_s), B.mul(oz, c)))
        return B.vector_of([B.mul(t, env.units) for t in (dx, dz, dy)], force=True), rotation
    except FxUnsupported:
        return None


def duplicate(env, geometry, *, offsets=None, rotation=None):
    B = env.backend
    _variables, count, name = loop_fields(env)
    if count is None:
        points_output = _dependent_points(env, name)
    else:
        points = B.new("GeometryNodePoints")
        points.label = "One copy per MME loop iteration"
        B.feed(points.inputs["Count"], count)
        index = B.new("GeometryNodeInputIndex")
        points_output = _store_index(B, points.outputs[0], name, index.outputs[0])
    if offsets is not None:
        move = B.new("GeometryNodeSetPosition")
        move.label = "One translation per clone"
        B.links.new(points_output, move.inputs["Geometry"])
        B.links.new(offsets.socket, move.inputs["Position"])
        points_output = move.outputs["Geometry"]
    instance = B.new("GeometryNodeInstanceOnPoints")
    if rotation is not None:
        euler = B.new("FunctionNodeEulerToRotation")
        B.links.new(rotation.socket, euler.inputs[0])
        B.links.new(euler.outputs[0], instance.inputs["Rotation"])
    if hasattr(env, "instance_selection"):
        B.feed(instance.inputs["Selection"], env.instance_selection)
    B.links.new(points_output, instance.inputs["Points"])
    B.links.new(geometry.socket, instance.inputs["Instance"])
    if offsets is not None:
        B.tree["ninesync_fx_instance_loops"] = True
        env.warnings.add("Large clone sets remain instances. Realize them before mesh-only edits.")
        return MmeSock(instance.outputs["Instances"])
    realize = B.new("GeometryNodeRealizeInstances")
    B.links.new(instance.outputs[0], realize.inputs[0])
    B.tree["ninesync_fx_instance_loops"] = True
    env.warnings.add("Instance loops duplicate the evaluated mesh before vertex shading; large counts increase memory use.")
    return MmeSock(realize.outputs[0])
