"""Factor generated shader arithmetic without sharing any material bindings."""

from hashlib import sha256

import bpy

from ...common.constants import MME_KEY_PROP
from ...nodes.layout import mme_compact_layout
from .motion_inputs import _FIELDS, _LABELS
from .node_library import (BINDING, BINDING_SEAL, SEAL, _settings, _socket_value,
                           binding_seal, sealed)

PIXEL = "ninesync_fx_pixel_key"
_ARITHMETIC = {
    "ShaderNodeMath", "ShaderNodeVectorMath", "ShaderNodeCombineXYZ",
    "ShaderNodeSeparateXYZ", "ShaderNodeSeparateColor", "ShaderNodeClamp",
    "ShaderNodeMix", "GeometryNodeSwitch",
}
_PORTS = {"VALUE": "NodeSocketFloat", "VECTOR": "NodeSocketVector",
          "RGBA": "NodeSocketColor", "BOOLEAN": "NodeSocketBool", "SHADER": "NodeSocketShader"}


def _pure(node):
    if node.bl_idname in _ARITHMETIC:
        return True
    if node.type != "GROUP" or not node.node_tree:
        return False
    # Keep texel-address helpers where template rebinding can set image sizes.
    key = node.node_tree.get(MME_KEY_PROP, "")
    return (key.startswith("core:ShaderNodeTree:") and "Base texel address" not in key
            and sealed(node.node_tree))


def _region(core, final):
    """Cut only at external sources or sinks, never across a sampling dependency."""
    nodes = [n for n in core.nodes if _pure(n)]
    selected = set(nodes)
    edges = [(link.from_node, link.to_node) for link in core.links]
    if not final:
        edges = [(dst, src) for src, dst in edges]
    boundary = {"GROUP_OUTPUT"} if final else {"VALUE", "ATTRIBUTE", "GROUP_INPUT"}
    previous = -1
    while len(selected) != previous:
        previous = len(selected)
        for node, other in edges:
            if node in selected and other not in selected and other.type not in boundary:
                selected.remove(node)
    return [node for node in nodes if node in selected]


def _ordered_ports(core, incoming):
    # Match the output order of the PMX group installed after driver binding.
    lanes = {}
    if core.animation_data:
        for curve in core.animation_data.drivers:
            if len(curve.driver.variables) != 1:
                continue
            target = curve.driver.variables[0].targets[0]
            if target.id_type == 'MATERIAL' and target.data_path in _FIELDS:
                lanes[curve.data_path] = _FIELDS.index(target.data_path)
    sources = {}
    def key(socket):
        node = socket.node
        if node.type == 'VALUE':
            lane = lanes.get(socket.path_from_id("default_value"))
            if lane is not None:
                return (0, lane, 0)
        rank = sources.setdefault(node, len(sources))
        return (2 if node.get("ninesync_fx_sampler") else 1, rank, list(node.outputs).index(socket))
    ordered = sorted(incoming, key=key)
    names = []
    for socket in ordered:
        kind, index, _ = key(socket)
        label = socket.node.label
        if kind == 0:
            names.append(_LABELS[index])
        elif label and len(socket.node.outputs) > 1:
            names.append(f"{label} · {socket.name}")
        else:
            names.append(label or socket.name)
    return ordered, names


def _plan(core, nodes):
    order = {n: i for i, n in enumerate(nodes)}
    sources = {}
    destinations = {}
    for link in core.links:
        sources[link.to_socket] = link.from_socket
        if link.to_node not in order:
            destinations.setdefault(link.from_socket, []).append(link.to_socket)
    incoming = {}
    outgoing = {}
    layout = []
    for node in nodes:
        child = node.node_tree if node.type == "GROUP" else None
        args = []
        for socket in node.inputs:
            if socket not in sources:
                args.append((socket.identifier, "constant", _socket_value(socket)))
                continue
            src = sources[socket]
            if src.node in order:
                args.append((socket.identifier, order[src.node], src.identifier))
            else:
                index = incoming.setdefault(src, len(incoming))
                args.append((socket.identifier, "input", index, src.type))
        layout.append((node.bl_idname, _settings(node), getattr(node, "input_type", None),
                       child and (child[MME_KEY_PROP], child[SEAL]), tuple(args)))
        for socket in node.outputs:
            if socket in destinations:
                outgoing[socket] = destinations[socket]
    if not outgoing or any(s.type not in _PORTS for s in (*incoming, *outgoing)):
        return None
    outputs = [(order[s.node], s.identifier, s.type) for s in outgoing]
    inputs, names = _ordered_ports(core, incoming)
    ports = [(incoming[s], name) for s, name in zip(inputs, names)]
    digest = sha256(repr((core["ninesync_fx_source"], layout, ports, outputs)).encode()).hexdigest()
    return digest, inputs, names, outgoing


def _build(core, name, nodes, inputs, names, outputs, digest):
    # Copying preserves Blender's socket subtypes and node-specific evaluation flags.
    group = core.copy()
    try:
        group.name = name
        group.use_fake_user = False
        group.animation_data_clear()
        for key in list(group.keys()):
            del group[key]
        keep = {n.name for n in nodes}
        for node in list(group.nodes):
            if node.name not in keep:
                group.nodes.remove(node)
        group.interface.clear()
        sources = {}
        result = group.nodes.new("NodeGroupOutput")
        ports = {socket: i for i, socket in enumerate(inputs)}
        for socket, label in zip(inputs, names):
            group.interface.new_socket(name=label,
                                       in_out="INPUT", socket_type=_PORTS[socket.type])
        for link in core.links:
            if link.from_socket in ports and link.to_node.name in keep:
                target = group.nodes[link.to_node.name]
                # Local interface nodes avoid running a bundle across the entire shader.
                if target not in sources:
                    sources[target] = group.nodes.new("NodeGroupInput")
                    sources[target].width = 210
                source = sources[target]
                index = list(link.to_node.inputs).index(link.to_socket)
                group.links.new(source.outputs[ports[link.from_socket]], target.inputs[index])
        for i, socket in enumerate(outputs):
            group.interface.new_socket(name=f"{socket.name} {i+1}", in_out="OUTPUT",
                                       socket_type=_PORTS[socket.type])
            index = list(socket.node.outputs).index(socket)
            group.links.new(group.nodes[socket.node.name].outputs[index], result.inputs[i])
        mme_compact_layout(group, {}, {}, refine_columns=True, align_ports=True)
        group[PIXEL] = digest
        group[BINDING] = group.name
        seal = binding_seal(group)
        if not seal:
            raise ValueError("Could not verify shared FX arithmetic")
        group[BINDING_SEAL] = seal
        return group
    except Exception:
        bpy.data.node_groups.remove(group)
        raise


def _factor(core, nodes, label):
    if len(nodes) < 6:
        return
    plan = _plan(core, nodes)
    if not plan:
        return
    digest, inputs, names, outputs = plan
    name = f"MME FX {label} {digest[:20]}"
    group = bpy.data.node_groups.get(name)
    if (not group or group.library or group.get(PIXEL) != digest or
            not group.get(BINDING_SEAL) or group[BINDING_SEAL] != binding_seal(group)):
        group = _build(core, name, nodes, inputs, names, outputs, digest)
    instance = core.nodes.new("ShaderNodeGroup")
    instance.node_tree = group
    instance.label = label
    instance.width = 285
    instance.location = (min(n.location.x for n in nodes), max(n.location.y for n in nodes))
    try:
        for i, socket in enumerate(inputs):
            core.links.new(socket, instance.inputs[i])
        for i, destinations in enumerate(outputs.values()):
            for target in destinations:
                core.links.new(instance.outputs[i], target)
    except Exception:
        core.nodes.remove(instance)
        for socket, destinations in outputs.items():
            for target in destinations:
                core.links.new(socket, target)
        if not group.users:
            bpy.data.node_groups.remove(group)
        raise
    for node in nodes:
        core.nodes.remove(node)


def share(core):
    """Keep image sampling, attributes, animated values and their RNA paths local."""
    if (not core.get("ninesync_fx_source") or core.library or core.users > 1
            or core.bl_idname != "ShaderNodeTree" or core.get(PIXEL)):
        return
    animation = core.animation_data
    if animation:
        local = {n.outputs[0].path_from_id("default_value") for n in core.nodes if n.type == "VALUE"}
        if animation.action or animation.nla_tracks or any(d.data_path not in local for d in animation.drivers):
            return
    if any(n.mute or n.parent for n in core.nodes) or any(l.is_muted or not l.is_valid for l in core.links):
        return
    _factor(core, _region(core, True), "Pixel lighting")
    _factor(core, _region(core, False), "Texture coordinates")
    core[PIXEL] = True
