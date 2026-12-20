"""Move affine corner expressions into one shared material shader per mesh."""

import json

import bpy

from ...common.constants import MME_KEY_PROP
from ...nodes.layout import mme_compact_layout, mme_prune_tree
from . import material_layout, motion_inputs
from .vertex import VERTEX_CORE, VERTEX_NAMESPACE, VERTEX_OWNER

SHADER = "ninesync_fx_interpolants"
UNIFORM = "ninesync_fx_uniform"
_READERS = "ninesync_fx_corner_readers"
# The scalar helpers in older saves expose the same outputs as the vector versions.
NORMAL = tuple(f"core:GeometryNodeTree:FX normal row transform (GN):r{r}:" for r in (5, 6))
POINT = tuple(f"core:GeometryNodeTree:FX vector from transformed point:r{r}:" for r in (1, 2))
_SHARED_PREFIX = "nsfx_interpolated_"


class Unsupported(Exception):
    """Keep the existing packed writers for any unproven expression."""


def _copy_driver(tree, socket, curve):
    new = tree.animation_data_create().drivers.from_existing(src_driver=curve)
    new.data_path = socket.path_from_id("default_value")


def _source(socket):
    if not socket.is_linked:
        raise Unsupported
    return socket.links[0].from_socket


def _compact_vectors(shader, packed):
    """Recover componentwise vector math after inlining the affine GN helpers."""
    def source(socket):
        return socket.links[0].from_socket if socket.is_linked else None

    def replace(old, new):
        for link in list(old.links):
            shader.links.new(new, link.to_socket)

    def uses_z(output):
        # Only componentwise operations preserve the independence of X/Y
        # from Z. A scalar conversion (including a Scale input) needs all lanes.
        for link in output.links:
            node = link.to_node
            if node.type == "SEPXYZ":
                if node.outputs[2].is_linked:
                    return True
            elif (node.type == "VECT_MATH" and link.to_socket.type == "VECTOR"
                  and node.operation in {"ADD", "SUBTRACT", "SCALE", "MULTIPLY", "DIVIDE"}):
                if uses_z(node.outputs[0]):
                    return True
            else:
                return True
        return False

    # The helper boundaries split a vector immediately after assembling it.
    # Some sphere-map consumers only use X/Y. Do not keep the unused Z path.
    for node in list(shader.nodes):
        if node.type != "SEPXYZ":
            continue
        vector = source(node.inputs[0])
        if vector and vector.node.type == "COMBXYZ":
            for out, value in zip(node.outputs, vector.node.inputs):
                if value.is_linked and source(value).type == 'VALUE':
                    replace(out, source(value))

    def vector(parts, exclusive=False):
        if not all(parts):
            return None
        if parts[0] == parts[1] == parts[2]:
            return parts[0] if parts[0].type == 'VALUE' else None
        nodes = [p.node for p in parts]
        if nodes[0].type == "SEPXYZ" and parts == list(nodes[0].outputs):
            return source(nodes[0].inputs[0])
        if any(n.type != "MATH" or n.use_clamp for n in nodes):
            return None
        if exclusive and (len(set(parts)) != 3 or any(len(p.links) != 1 for p in parts)):
            return None
        op = nodes[0].operation
        if op not in {"ADD", "SUBTRACT", "MULTIPLY", "DIVIDE"} or any(n.operation != op for n in nodes):
            return None
        operands = []
        for lane in (0, 1):
            sockets = [n.inputs[lane] for n in nodes]
            if not any(s.is_linked for s in sockets):
                operands.append(tuple(s.default_value for s in sockets))
                continue
            value = vector([source(s) for s in sockets], exclusive)
            if not value:
                return None
            operands.append(value)
        result = shader.nodes.new("ShaderNodeVectorMath")
        result.operation = op
        for value, target in zip(operands, result.inputs):
            if isinstance(value, tuple):
                target.default_value = value
            else:
                shader.links.new(value, target)
        return result.outputs[0]

    # Inlining can leave separate copies for the same normal attribute.
    splits = {}
    for node in shader.nodes:
        if node.type == "SEPXYZ" and node.inputs[0].is_linked:
            original = splits.setdefault(source(node.inputs[0]), node)
            if original != node:
                for old, new in zip(node.outputs, original.outputs):
                    replace(old, new)

    for node in list(shader.nodes):
        if node.type == "COMBXYZ" and node.outputs[0].is_linked:
            parts = [source(s) for s in node.inputs]
            # Sphere UVs only use two columns of each view row. Reuse the
            # original vector when just its unused Z component was changed.
            if (parts[0] and parts[0].node.type == "SEPXYZ"
                    and parts[:2] == list(parts[0].node.outputs[:2]) and not uses_z(node.outputs[0])):
                result = source(parts[0].node.inputs[0])
            else:
                result = vector(parts)
            if result and result.type == 'VECTOR':
                replace(node.outputs[0], result)

    # Remove bypassed combines before counting live consumers.
    mme_prune_tree(shader)
    # A vector can straddle RGB, alpha and the next pack. Fold only private
    # scalar chains so a second consumer never keeps a duplicate calculation.
    for i in range(len(packed) - 2):
        targets = packed[i:i+3]
        parts = [source(s) for s in targets]
        if not all(p and p.node.type == "MATH" for p in parts):
            continue
        result = vector(parts, exclusive=True)
        if result and result.type == 'VECTOR':
            split = shader.nodes.new("ShaderNodeSeparateXYZ")
            shader.links.new(result, split.inputs[0])
            for value, target in zip(split.outputs, targets):
                shader.links.new(value, target)
    mme_prune_tree(shader)


def _build(shader, tree, normal, name, alpha, omitted, position):
    """Translate the live expression DAG. Only affine functions commute with interpolation."""
    shader.interface.new_socket(name="Alpha", in_out="INPUT", socket_type="NodeSocketFloat")
    inputs = shader.nodes.new("NodeGroupInput")
    masks = {}
    for slots in omitted.values():
        if frozenset(slots) not in masks:
            masks[frozenset(slots)] = len(masks) + 1
            shader.interface.new_socket(name=f"Channels {len(masks)}", in_out="INPUT",
                                        socket_type="NodeSocketFloat")
    output = shader.nodes.new("NodeGroupOutput")
    attribute = shader.nodes.new("ShaderNodeAttribute")
    attribute.attribute_name = name
    drivers = {d.data_path: d for d in tree.animation_data.drivers} if tree.animation_data else {}
    cache = {}
    varying = {attribute}
    uniforms = []
    uniform_outputs = {}
    fields = {}
    components = None
    normal_output = next(n for n in normal.node_tree.nodes if n.type == "GROUP_OUTPUT")
    normalized = _source(normal_output.inputs["Normal"])

    def uniform(curve):
        # Animating a shared shader socket dirties every material using it.
        # Object attributes instead update per draw without touching the shader.
        nonlocal components
        if curve.data_path in uniform_outputs:
            return uniform_outputs[curve.data_path]
        lane = len(uniforms) % 3
        if not lane:
            attr = shader.nodes.new("ShaderNodeAttribute")
            attr.attribute_type = "OBJECT"
            attr.attribute_name = f"nsfx_transform_{tree[VERTEX_NAMESPACE]}_{len(uniforms) // 3}"
            attr[UNIFORM] = attr.attribute_name
            components = shader.nodes.new("ShaderNodeSeparateXYZ")
            shader.links.new(attr.outputs["Vector"], components.inputs[0])
        uniforms.append(curve)
        uniform_outputs[curve.data_path] = components.outputs[lane]
        return uniform_outputs[curve.data_path]

    def feed(src, dst, parent=None):
        if src.is_linked:
            result = emit(_source(src), parent)
            shader.links.new(result, dst)
            return result.node in varying
        dst.default_value = src.default_value
        if parent is None and (curve := drivers.get(src.path_from_id("default_value"))):
            shader.links.new(uniform(curve), dst)
        return False

    def emit(src, parent=None):
        node = src.node
        if (parent == normal and src == normalized) or src == normal.outputs["Normal"]:
            return attribute.outputs["Vector"]
        if node.type == "GROUP_INPUT" and parent:
            return emit(_source(parent.inputs[src.name]))
        if node.type == "GROUP":
            key = node.node_tree.get(MME_KEY_PROP, "")
            if parent or not (key.startswith(POINT) or node == normal):
                raise Unsupported
            out = next(n for n in node.node_tree.nodes if n.type == "GROUP_OUTPUT")
            return emit(_source(out.inputs[src.name]), node)
        if (parent, node) in cache:
            return cache[parent, node].outputs[src.name]
        if src in fields:
            return fields[src]
        if node.type == "POSITION":
            if position:
                new = shader.nodes.new("ShaderNodeAttribute")
                new.attribute_name = position
                varying.add(new)
                fields[src] = new.outputs["Vector"]
            else:
                new = shader.nodes.new("ShaderNodeTexCoord")
                varying.add(new)
                fields[src] = new.outputs["Object"]
            return fields[src]
        if node.type == "INPUT_ATTRIBUTE" and node.data_type == "FLOAT_VECTOR" and src.name == "Attribute":
            new = shader.nodes.new("ShaderNodeAttribute")
            new.attribute_name = node.inputs["Name"].default_value
            varying.add(new)
            fields[src] = new.outputs["Vector"]
            return fields[src]
        if node.type not in {"VALUE", "SEPXYZ", "COMBXYZ", "MATH", "CLAMP", "VECT_MATH"}:
            raise Unsupported
        if node.type == "VALUE":
            curve = drivers.get(src.path_from_id("default_value")) if not parent else None
            if curve and alpha and curve.data_path == alpha.data_path:
                return inputs.outputs["Alpha"]
            if curve:
                return uniform(curve)
        new = shader.nodes.new(node.bl_idname)
        cache[parent, node] = new
        if node.type == "VALUE":
            new.outputs[0].default_value = src.default_value
        if node.type == "MATH":
            new.operation, new.use_clamp = node.operation, node.use_clamp
        if node.type == "VECT_MATH":
            if node.operation not in {"SCALE", "ADD", "SUBTRACT"}:
                raise Unsupported
            new.operation = node.operation
        if node.type == "CLAMP":
            new.clamp_type = node.clamp_type
        dynamic = {i for i, s in enumerate(node.inputs) if s.enabled and feed(s, new.inputs[i], parent)}
        if dynamic:
            if node.type == "CLAMP":
                raise Unsupported
            if node.type == "VECT_MATH" and node.operation == "SCALE" and len(dynamic) > 1:
                raise Unsupported
            if node.type == "MATH":
                if node.use_clamp or node.operation not in {
                        "ADD", "SUBTRACT", "MULTIPLY", "MULTIPLY_ADD", "DIVIDE"}:
                    raise Unsupported
                if node.operation == "DIVIDE" and 1 in dynamic:
                    raise Unsupported
                if node.operation.startswith("MULTIPLY") and {0, 1} <= dynamic:
                    raise Unsupported
            varying.add(new)
        return new.outputs[src.name]

    stores = [n for n in tree.nodes if n.type == "STORE_NAMED_ATTRIBUTE"]
    names = []
    packed = []
    for i, store in enumerate(stores):
        pack = _source(store.inputs["Value"]).node
        if pack.type != "COMBINE_COLOR" or pack.mode != "RGB":
            raise Unsupported
        names.append(store.inputs["Name"].default_value)
        rgb = shader.nodes.new("ShaderNodeCombineColor")
        shader.interface.new_socket(name=f"Color {i}", in_out="OUTPUT", socket_type="NodeSocketColor")
        shader.interface.new_socket(name=f"Alpha {i}", in_out="OUTPUT", socket_type="NodeSocketFloat")
        shader.links.new(rgb.outputs[0], output.inputs[2*i])
        for lane, dst in enumerate([*rgb.inputs[:3], output.inputs[2*i+1]]):
            slots = omitted.get((names[-1], lane))
            if slots:
                mask = shader.nodes.new("ShaderNodeMath")
                mask.operation = "MULTIPLY"
                shader.links.new(inputs.outputs[masks[frozenset(slots)]], mask.inputs[1])
                shader.links.new(mask.outputs[0], dst)
                dst = mask.inputs[0]
            packed.append(dst)
            feed(pack.inputs[lane], dst)
    keys = [n[UNIFORM] for n in shader.nodes if n.get(UNIFORM)]
    _compact_vectors(shader, packed)
    live = {n[UNIFORM] for n in shader.nodes if n.get(UNIFORM)}
    uniforms = [(keys[i // 3], i % 3, curve) for i, curve in enumerate(uniforms)
                if keys[i // 3] in live]
    mme_compact_layout(shader, {}, {})
    return names, masks, uniforms


def _reduce(tree, normal, name, position):
    # Keep the original normalization, including custom split normals and nonuniform scale.
    source = next(n for n in tree.nodes if n.type == "GROUP_INPUT")
    output = next(n for n in tree.nodes if n.type == "GROUP_OUTPUT")
    store = tree.nodes.new("GeometryNodeStoreNamedAttribute")
    store.domain = "CORNER"
    store.data_type = "FLOAT_VECTOR"
    store.inputs["Name"].default_value = name
    geometry = source.outputs[0]
    if position:
        # MMD outline shells displace points after the FX stage. Preserve the
        # source position once per point for the shader's eye vector.
        keep = tree.nodes.new("GeometryNodeStoreNamedAttribute")
        keep.domain = "POINT"
        keep.data_type = "FLOAT_VECTOR"
        keep.inputs["Name"].default_value = position
        tree.links.new(geometry, keep.inputs["Geometry"])
        tree.links.new(tree.nodes.new("GeometryNodeInputPosition").outputs[0], keep.inputs["Value"])
        geometry = keep.outputs[0]
    tree.links.new(geometry, store.inputs["Geometry"])
    tree.links.new(normal.outputs["Normal"], store.inputs["Value"])
    tree.links.new(store.outputs[0], output.inputs[0])
    for socket in normal.inputs[4:]:
        for link in list(socket.links):
            tree.links.remove(link)
    mme_prune_tree(tree)
    # Removing a node does not reliably remove its F-curves in older builds.
    if tree.animation_data:
        for curve in list(tree.animation_data.drivers):
            try:
                tree.path_resolve(curve.data_path)
            except ValueError:
                tree.animation_data.drivers.remove(curve)
    mme_compact_layout(tree, {}, {})


def restore(shader, obj):
    cores = set()
    motion_inputs.restore_light_colors(obj, shader)
    motion_inputs.release(obj, [n[UNIFORM] for n in shader.nodes
                                if n.get(UNIFORM, "").startswith("nsfx_transform_")])
    for core in bpy.data.user_map(subset=[shader])[shader]:
        # Older generated cores can lack VERTEX_CORE but still carry their token.
        if (not isinstance(core, bpy.types.ShaderNodeTree) or core.library
                or not core.get("ninesync_fx_token")):
            continue
        for node in list(core.nodes):
            if node.type != "GROUP" or node.node_tree != shader:
                continue
            cores.add(core)
            if _READERS in node:
                for index, name, label, location, attribute in json.loads(node[_READERS]):
                    reader = core.nodes.new("ShaderNodeAttribute")
                    reader.name, reader.label, reader.location = name, label, location
                    reader.attribute_name = attribute
                    for offset, port in enumerate(("Color", "Alpha")):
                        for link in list(node.outputs[index + offset].links):
                            core.links.new(reader.outputs[port], link.to_socket)
            else:
                # Earlier builds kept unused corner readers attached to spare inputs.
                for i, socket in enumerate(node.inputs[-len(node.outputs):]):
                    if socket.is_linked:
                        for link in list(node.outputs[i].links):
                            core.links.new(_source(socket), link.to_socket)
            node.inputs[0].driver_remove("default_value")
            core.nodes.remove(node)
    motion_inputs.restore(obj, shader, cores)
    if not shader.users:
        bpy.data.node_groups.remove(shader)


def _attributes_only(group, mesh):
    """Allow a downstream modifier that only adds unrelated named attributes."""
    node = next((n for n in group.nodes if n.type == "GROUP_OUTPUT" and n.is_active_output), None)
    visited = set()
    while node and node not in visited and node.inputs and node.inputs[0].is_linked:
        visited.add(node)
        node = node.inputs[0].links[0].from_node
        if node.type == "GROUP_INPUT":
            return True
        if node.type != "STORE_NAMED_ATTRIBUTE":
            return False
        name = node.inputs["Name"]
        if (name.is_linked or not name.default_value or name.default_value.startswith("nsfx_")
                or name.default_value in mesh.uv_layers or name.default_value in {"position", "material_index"}):
            return False
    return False


def downstream(obj):
    tail = []
    for modifier in reversed(list(obj.modifiers)):
        if modifier.type == "NODES" and modifier.node_group:
            if modifier.node_group.get(VERTEX_OWNER) == obj:
                break
            if _attributes_only(modifier.node_group, obj.data):
                continue
        tail.append(modifier.type)
    return tail


def shared_names_available(obj):
    # Geometry attributes live on each evaluated mesh. Equal names let Blender
    # reuse shader programs across meshes. Avoid existing fields and modifiers
    # whose output attributes cannot be inferred from the source mesh.
    for suffix in ("normal", "position"):
        name = _SHARED_PREFIX + suffix
        if name in obj.data.attributes or name in obj.vertex_groups:
            return False
    return all(m.type != "NODES" or not m.node_group or m.node_group.get(VERTEX_OWNER) == obj
               or _attributes_only(m.node_group, obj.data) for m in obj.modifiers)


def install(obj, wrapper, tree, members, omitted):
    normals = [n for n in tree.nodes if n.type == "GROUP" and
               n.node_tree.get(MME_KEY_PROP, "").startswith(NORMAL)]
    tail = downstream(obj)
    if len(normals) != 1 or set(tail) - {"MASK", "SOLIDIFY"}:
        return False
    if any(n.type == "INPUT_ATTRIBUTE" and n.inputs["Name"].default_value not in obj.data.uv_layers
           for n in tree.nodes):
        return False
    prefix = _SHARED_PREFIX if shared_names_available(obj) else "nsfx_" + tree[VERTEX_NAMESPACE] + "_"
    name = prefix + "normal"
    position = None
    if "SOLIDIFY" in tail and any(n.type == "POSITION" for n in tree.nodes):
        position = prefix + "position"
    shader = bpy.data.node_groups.new("MME FX interpolated inputs", "ShaderNodeTree")
    try:
        names, masks, uniforms = _build(shader, tree, normals[0], name, members[0][2], omitted, position)
        if motion_inputs.occupied(obj, [n[UNIFORM] for n in shader.nodes if n.get(UNIFORM)]):
            raise Unsupported
        bindings = []
        original = wrapper["ninesync_fx_original_stage"]
        for member, slot, alpha in members:
            mat = obj.material_slots[slot].material
            vertex = original.nodes[member].node_tree
            token = mat["ninesync_fx_token"]
            if not mat.node_tree:
                raise Unsupported
            # Older saves can omit the pointer but retain the unique stage token.
            cores = [n.node_tree for n in mat.node_tree.nodes if n.type == "GROUP" and
                     n.node_tree and n.node_tree.get("ninesync_fx_token") == token and
                     n.node_tree.get(VERTEX_CORE) in (None, vertex)]
            if len(cores) != 1 or cores[0].users != 1:
                raise Unsupported
            core = cores[0]
            if core.get("ninesync_fx_point_sphere"):
                # Keep the UVs computed on corners. Compatible slots can
                # still use a single batched Geometry Nodes writer.
                raise Unsupported
            attrs = [n for n in core.nodes if n.type == "ATTRIBUTE" and n.attribute_name in names]
            if (not attrs or len({n.attribute_name for n in attrs}) != len(attrs)
                    or any(n.attribute_type != "GEOMETRY" or n.outputs["Vector"].is_linked
                           or n.outputs["Fac"].is_linked or n.parent or n.mute
                           or any(s.is_linked for s in n.inputs) for n in attrs)):
                raise Unsupported
            bindings.append((core, attrs, alpha, slot))
    except Unsupported:
        bpy.data.node_groups.remove(shader)
        return False
    except Exception:
        bpy.data.node_groups.remove(shader)
        raise
    wrapper[SHADER] = shader
    for key, lane, curve in uniforms:
        if lane == 0:
            obj[key] = [0.0, 0.0, 0.0]
        driver = obj.animation_data_create().drivers.from_existing(src_driver=curve)
        driver.data_path = f'["{key}"]'
        driver.array_index = lane
    _reduce(tree, normals[0], name, position)
    for core, attrs, alpha, slot in bindings:
        node = core.nodes.new("ShaderNodeGroup")
        node.node_tree = shader
        node.location = attrs[0].location
        node.location.x -= 220
        if alpha:
            _copy_driver(core, node.inputs[0], alpha)
        for slots, index in masks.items():
            node.inputs[index].default_value = float(slot not in slots)
        node[_READERS] = json.dumps([(names.index(n.attribute_name) * 2, n.name, n.label,
                                     list(n.location), n.attribute_name) for n in attrs])
        for attr in attrs:
            i = names.index(attr.attribute_name) * 2
            for j, port in enumerate(("Color", "Alpha")):
                src = attr.outputs[port]
                destinations = [link.to_socket for link in src.links]
                for dst in destinations:
                    core.links.new(node.outputs[i+j], dst)
            core.nodes.remove(attr)
        motion_inputs.install(obj, shader, core, slot, node.inputs[0])
        material_layout.layout(core)
    motion_inputs.share_light_colors(obj, shader, (core for core, *_ in bindings))
    return True
