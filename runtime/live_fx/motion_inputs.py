"""Use object uniforms for animated PMX values and share scene resolution reads."""

import json
from hashlib import sha256

import bpy

from ...nodes.layout import mme_compact_layout
from .node_library import BINDING, _shape

_INPUTS = "ninesync_fx_motion_inputs"
_KEYS = "ninesync_fx_motion_properties"
_SIGNATURE = "ninesync_fx_motion_signature"
_LIGHT_COLORS = "ninesync_fx_shared_light_colors"
_FIELDS = tuple(f"mmd_material.{name}_color[{i}]" for name in ("diffuse", "ambient", "specular")
                for i in range(3)) + ("mmd_material.shininess", "mmd_material.alpha")
_LABELS = tuple(f"{name} {channel}" for name in ("Diffuse", "Ambient", "Specular")
                for channel in "RGB") + ("Shininess", "Alpha")
_RESOLUTION = ("render.resolution_x", "render.resolution_y", "render.resolution_percentage")


def occupied(obj, keys):
    """An existing driver can outlive the property it controls."""
    paths = {f'["{key}"]' for key in keys}
    return any(key in obj for key in keys) or bool(
        obj.animation_data and any(d.data_path in paths for d in obj.animation_data.drivers))


def release(obj, keys):
    """Release only the exact keys recorded by this generated stage on its owner."""
    paths = {f'["{key}"]' for key in keys}
    if obj.animation_data:
        drivers = obj.animation_data.drivers
        for curve in list(drivers):
            if curve.data_path in paths:
                drivers.remove(curve)
    for key in keys:
        if key in obj:
            del obj[key]


def _simple(curve):
    driver = curve.driver
    if (curve.mute or curve.modifiers or curve.sampled_points or curve.array_index
            or driver.type != "SCRIPTED" or driver.use_self or len(driver.variables) != 1):
        return False
    var = driver.variables[0]
    return var.type == "SINGLE_PROP" and var.targets[0].id and not var.targets[0].use_fallback_value


def share_light_colors(obj, shader, cores):
    """Share only identical RGB drivers. Manual direction remains per material."""
    from .compiler import LIGHT_COLOR_ATTRIBUTE
    from .vertex_batch import driver_key

    if not obj.animation_data:
        return
    channels = {(d.data_path, d.array_index): d for d in obj.animation_data.drivers}
    leaders = {}
    aliases = {}
    for core in cores:
        key = core.get(LIGHT_COLOR_ATTRIBUTE)
        if not key or key not in obj:
            continue
        nodes = [n for n in core.nodes if n.type == 'ATTRIBUTE' and n.attribute_type == 'OBJECT'
                 and n.attribute_name == key]
        if len(nodes) != 1:
            continue
        colors = [channels.get((f'["{key}"]', i)) for i in range(3)]
        if not all(d and not d.lock and d.driver.type == 'SCRIPTED' and not d.mute and not d.modifiers
                   and not d.driver.use_self and not d.sampled_points and len(d.driver.variables) == 1
                   and d.driver.expression == 'channel' for d in colors):
            continue
        targets = [d.driver.variables[0].targets[0] for d in colors]
        if not all(t.id and ((t.id_type == "OBJECT" and t.data_path == f"data.color[{i}]")
                             or (t.id_type == "LIGHT" and t.data_path == f"color[{i}]"))
                   and not t.use_fallback_value for i, t in enumerate(targets)):
            continue
        signature = tuple(driver_key(d, t.id) for d, t in zip(colors, targets))
        leader = leaders.setdefault(signature, key)
        if key != leader:
            aliases[key] = leader
            nodes[0][_LIGHT_COLORS] = key
            nodes[0].attribute_name = leader
    if aliases:
        shader[_LIGHT_COLORS] = json.dumps(aliases)
        for key in aliases:
            obj.driver_remove(f'["{key}"]')


def restore_light_colors(obj, shader, key=None):
    """Split the shared colors before a slot is rebound, removed or reordered."""
    from .compiler import LIGHT_COLOR_ATTRIBUTE

    if _LIGHT_COLORS not in shader:
        return
    aliases = json.loads(shader[_LIGHT_COLORS])
    if key and key not in aliases and key not in aliases.values():
        return
    channels = {(d.data_path, d.array_index): d for d in obj.animation_data.drivers} if obj.animation_data else {}
    for dst, src in aliases.items():
        if dst not in obj:
            continue
        for i in range(3):
            path = f'["{dst}"]'
            curve = channels.get((f'["{src}"]', i))
            if curve and (path, i) not in channels:
                copied = obj.animation_data.drivers.from_existing(src_driver=curve)
                copied.data_path = path
                copied.array_index = i
    for core in bpy.data.user_map(subset=[shader])[shader]:
        dst = core.get(LIGHT_COLOR_ATTRIBUTE)
        if dst in aliases and isinstance(core, bpy.types.ShaderNodeTree):
            for node in core.nodes:
                if node.get(_LIGHT_COLORS) == dst:
                    if node.attribute_name == aliases[dst]:
                        node.attribute_name = dst
                    del node[_LIGHT_COLORS]
    del shader[_LIGHT_COLORS]


def _signature(group):
    from .vertex_batch import driver_key

    attributes = [(n.attribute_type, n.attribute_name) for n in group.nodes if n.type == "ATTRIBUTE"]
    curves = []
    if group.animation_data:
        if group.animation_data.action or group.animation_data.nla_tracks:
            return None
        for curve in group.animation_data.drivers:
            if not _simple(curve):
                return None
            target = curve.driver.variables[0].targets[0].id
            curves.append((curve.data_path, driver_key(curve, target.name_full)))
    return sha256(repr((_shape(group), attributes, curves)).encode()).hexdigest()


def _group(name, labels, keys=(), curves=()):
    group = bpy.data.node_groups.get(name)
    if group and not group.library and group.get(_SIGNATURE) and group[_SIGNATURE] == _signature(group):
        if not curves or all(a.driver.variables[0].targets[0].id == b.driver.variables[0].targets[0].id
                             for a, b in zip(group.animation_data.drivers, curves)):
            return group
    group = bpy.data.node_groups.new(name, "ShaderNodeTree")
    try:
        group[BINDING] = group.name
        output = group.nodes.new("NodeGroupOutput")
        for i, label in enumerate(labels):
            group.interface.new_socket(name=label, in_out="OUTPUT", socket_type="NodeSocketFloat")
            if curves:
                node = group.nodes.new("ShaderNodeValue")
                node.label = label
                socket = node.outputs[0]
                socket.default_value = curves[i].id_data.path_resolve(curves[i].data_path)
                driver = group.animation_data_create().drivers.from_existing(src_driver=curves[i])
                driver.data_path = socket.path_from_id("default_value")
            else:
                if i % 3 == 0:
                    attr = group.nodes.new("ShaderNodeAttribute")
                    attr.attribute_type = "OBJECT"
                    attr.attribute_name = keys[i // 3]
                    split = group.nodes.new("ShaderNodeSeparateXYZ")
                    group.links.new(attr.outputs["Vector"], split.inputs[0])
                socket = split.outputs[i % 3]
            group.links.new(socket, output.inputs[i])
        mme_compact_layout(group, {}, {})
        group[_SIGNATURE] = _signature(group)
        return group
    except Exception:
        bpy.data.node_groups.remove(group)
        raise


def _replace(core, group, bindings, reversible=False):
    instance = core.nodes.new("ShaderNodeGroup")
    instance.node_tree = group
    instance.width = 210
    instance.location = next(iter(bindings)).location
    if reversible:
        instance[_INPUTS] = json.dumps({i: (n.name, n.label, list(n.location)) for n, i in bindings.items()})
    for node, index in bindings.items():
        for link in list(node.outputs[0].links):
            core.links.new(instance.outputs[index], link.to_socket)
    for node in bindings:
        core.nodes.remove(node)
    return instance


def _resolution(core, bindings):
    from .vertex_batch import driver_key

    # Equal RNA paths can still have different expressions or F-curve mappings.
    unique, indices = {}, {}
    for node, curve in bindings.items():
        target = curve.driver.variables[0].targets[0].id
        key = driver_key(curve, target.name_full)
        if key not in unique:
            unique[key] = len(unique), curve
        indices[node] = unique[key][0]
    digest = sha256(repr(tuple(unique)).encode()).hexdigest()[:18]
    curves = [curve for _, curve in unique.values()]
    labels = [d.driver.variables[0].targets[0].data_path.split(".")[-1] + f" {i+1}"
              for i, d in enumerate(curves)]
    group = _group("MME FX Render size " + digest, labels, curves=curves)
    _replace(core, group, indices)


def install(obj, shader, core, slot, alpha_socket):
    animation = core.animation_data
    if not animation or animation.action or animation.nla_tracks:
        return
    values = {n.outputs[0].path_from_id("default_value"): n for n in core.nodes
              if n.type == "VALUE" and not n.mute and not n.parent}
    alpha_path = alpha_socket.path_from_id("default_value")
    channels, sizes = {}, {}
    for curve in animation.drivers:
        if not _simple(curve):
            continue
        var = curve.driver.variables[0]
        target = var.targets[0]
        node = values.get(curve.data_path)
        if node and target.id_type == "SCENE" and target.data_path in _RESOLUTION:
            sizes[node] = curve
        if (target.id_type != "MATERIAL" or target.data_path not in _FIELDS
                or not node and curve.data_path != alpha_path):
            continue
        lane = _FIELDS.index(target.data_path)
        if lane in channels:
            return
        channels[lane] = node, curve
    if len(sizes) > 1:
        _resolution(core, sizes)
    if len(channels) != len(_FIELDS) or channels[10][0] is not None:
        return
    keys = [f"nsfx_pmx_{slot}_{i}" for i in range(4)]
    if occupied(obj, keys):
        return
    group = _group(f"MME FX Material inputs {slot}", _LABELS, keys=keys)
    shader[_KEYS] = shader.get(_KEYS, "") + " ".join(keys) + " "
    for key in keys:
        obj[key] = [0.0, 0.0, 0.0]
    for lane, (node, curve) in channels.items():
        key = keys[lane // 3]
        obj[key][lane % 3] = core.path_resolve(curve.data_path)
        driver = obj.animation_data_create().drivers.from_existing(src_driver=curve)
        driver.data_path = f'["{key}"]'
        driver.array_index = lane % 3
    instance = _replace(core, group, {node: i for i, (node, _) in channels.items() if node}, True)
    instance[_KEYS] = " ".join(keys)
    alpha_socket.driver_remove("default_value")
    core.links.new(instance.outputs[10], alpha_socket)


def restore(obj, shader, cores):
    keys = shader.get(_KEYS, "").split()
    if not keys:
        return
    drivers = {(d.data_path, d.array_index): d for d in obj.animation_data.drivers} if obj.animation_data else {}
    groups = set()
    for core in cores:
        for instance in list(core.nodes):
            if not instance.get(_INPUTS):
                continue
            group = instance.node_tree
            groups.add(group)
            attrs = instance.get(_KEYS, "").split() or [
                n.attribute_name for n in group.nodes if n.type == "ATTRIBUTE"]
            for lane, (name, label, location) in json.loads(instance[_INPUTS]).items():
                i = int(lane)
                node = core.nodes.new("ShaderNodeValue")
                node.name, node.label, node.location = name, label, location
                socket = node.outputs[0]
                key = attrs[i // 3]
                if key in obj:
                    socket.default_value = obj[key][i % 3]
                driver = drivers.get((f'["{key}"]', i % 3))
                if driver:
                    copied = core.animation_data_create().drivers.from_existing(src_driver=driver)
                    copied.data_path = socket.path_from_id("default_value")
                    copied.array_index = 0
                for link in list(instance.outputs[i].links):
                    core.links.new(socket, link.to_socket)
            core.nodes.remove(instance)
    release(obj, [key for key in keys if key.startswith("nsfx_pmx_")])
    for group in groups:
        if not group.users:
            bpy.data.node_groups.remove(group)
