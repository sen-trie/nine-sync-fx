"""Share equivalent generated shader bodies within one effect build."""

from hashlib import sha256
from struct import pack

import bpy

from .stage_frames import MME_STAGE_FRAME_PROP, mme_group_stage_frames


MME_STAGE_BODY_PROP = "mme_stage_body"

# These nodes either compute from their sockets or refer to a datablock whose
# identity is included below. Stateful nodes and nodes with dynamic items stay private.
_SUPPORTED = frozenset("""
    NodeGroupInput NodeGroupOutput GeometryNodeGroup ShaderNodeGroup
    FunctionNodeCombineMatrix FunctionNodeSeparateMatrix FunctionNodeMatrixMultiply
    FunctionNodeInvertMatrix FunctionNodeTransposeMatrix FunctionNodeTransformPoint
    FunctionNodeTransformDirection FunctionNodeIntegerMath FunctionNodeBitMath
    FunctionNodeBooleanMath FunctionNodeCompare FunctionNodeFloatToInt
    FunctionNodeSeparateColor FunctionNodeCombineColor GeometryNodeSwitch
    GeometryNodeImageTexture ShaderNodeTexImage ShaderNodeValue ShaderNodeRGB
    ShaderNodeMath ShaderNodeVectorMath ShaderNodeClamp ShaderNodeMix ShaderNodeMapRange
    ShaderNodeSeparateXYZ ShaderNodeCombineXYZ ShaderNodeSeparateColor ShaderNodeCombineColor
""".split())

_EDITOR_PROPERTIES = {
    "name", "label", "location", "location_absolute", "width", "height", "dimensions",
    "select", "hide", "color", "use_custom_color", "show_options", "show_preview",
    "show_texture", "warning_propagation",
}


def _value(value):
    if isinstance(value, bpy.types.ID):
        return ("id", value.session_uid)
    if isinstance(value, float):
        return pack("!d", value)
    if isinstance(value, (str, int, bool, type(None))):
        return value
    if isinstance(value, set):
        return frozenset(value)
    return tuple(_value(element) for element in value)


def _properties(item):
    return tuple(
        (prop.identifier, _value(getattr(item, prop.identifier)))
        for prop in item.bl_rna.properties
        if prop.type in {"BOOLEAN", "INT", "FLOAT", "STRING", "ENUM"}
        and not prop.is_readonly and prop.identifier not in _EDITOR_PROPERTIES
    )


def _interface(tree):
    return {
        direction: [item for item in tree.interface.items_tree if item.in_out == direction]
        for direction in ("INPUT", "OUTPUT")
    }


def _signature(tree):
    if tree.animation_data or any(item.item_type != "SOCKET" for item in tree.interface.items_tree):
        return None
    nodes = [node for node in tree.nodes if node.bl_idname != "NodeFrame"]
    if len(tree.nodes) <= 6 or any(node.bl_idname not in _SUPPORTED or node.mute for node in nodes):
        return None
    if any(link.is_muted or not link.is_valid or link.to_socket.is_multi_input for link in tree.links):
        return None
    if any((node.image is not None and node.image.source not in {"FILE", "GENERATED"})
           or node.color_mapping.use_color_ramp
           for node in nodes if node.bl_idname == "ShaderNodeTexImage"):
        return None
    inputs, outputs = _interface(tree).values()
    ports = {item.identifier: (item.in_out, index)
             for items in (inputs, outputs) for index, item in enumerate(items)}
    indices = {node: index for index, node in enumerate(nodes)}

    def port(node, identifier):
        return ports.get(identifier, identifier) if node.type in {"GROUP_INPUT", "GROUP_OUTPUT"} else identifier

    def sockets(node, items):
        return tuple((socket.bl_idname, port(node, socket.identifier), socket.enabled,
                      _value(getattr(socket, "default_value", None))) for socket in items)

    def node_key(node):
        extra = ()
        if node.type == "GROUP":
            extra = (_value(node.node_tree),)
        elif node.bl_idname == "ShaderNodeTexImage":
            extra = (_value(node.image), _properties(node.image_user),
                     _properties(node.texture_mapping), _properties(node.color_mapping))
        return (node.bl_idname, _properties(node), extra, sockets(node, node.inputs), sockets(node, node.outputs))

    try:
        interface = tuple(tuple((item.name, item.socket_type, _properties(item),
                                 _value(getattr(item, "default_value", None))) for item in items)
                          for items in (inputs, outputs))
        links = tuple(sorted(
            (indices[link.from_node], port(link.from_node, link.from_socket.identifier),
             indices[link.to_node], port(link.to_node, link.to_socket.identifier))
            for link in tree.links
        ))
        parts = (tree.bl_idname, interface, tuple(node_key(node) for node in nodes), links)
        return sha256(repr(parts).encode("utf-8")).digest()
    except (TypeError, ValueError):
        return None


def _wrap(stage, body):
    original = list(stage.nodes)
    inputs = stage.nodes.new("NodeGroupInput")
    output = stage.nodes.new("NodeGroupOutput")
    call = stage.nodes.new("GeometryNodeGroup" if stage.bl_idname == "GeometryNodeTree" else "ShaderNodeGroup")
    call.node_tree = body
    call.label = "Generated shader body"
    call.width = 240
    inputs.location = (-240, 0)
    output.location = (340, 0)
    for source, target in zip(inputs.outputs, call.inputs):
        stage.links.new(source, target)
    inputs.outputs[-1].hide = True
    for source, target in zip(call.outputs, output.inputs):
        stage.links.new(source, target)
    for node in original:
        stage.nodes.remove(node)


def mme_share_stage(runtime, stage):
    """Reuse a generated body and preserve both stages' original interfaces."""
    cache = runtime.stage_bodies
    signature = _signature(stage)
    if signature is None:
        return
    previous = bpy.data.node_groups.get(cache.get(signature, ""))
    if previous is None or _signature(previous) != signature:
        cache[signature] = stage.name
        return
    if previous == stage:
        return
    if not previous.get(MME_STAGE_BODY_PROP):
        body = previous.copy()
        body.name = "MME Body " + previous.name.removeprefix("MME ")
        body.description = "Generated implementation shared by matching stages of this effect"
        body[MME_STAGE_BODY_PROP] = True
        _wrap(previous, body)
        cache[signature] = body.name
    else:
        body = previous
    _wrap(stage, body)


def mme_group_effect_frames(runtime):
    # Identical stages have already been shared. Group their statements only
    # after the last pass has compared the original generated signatures.
    for name in dict.fromkeys(runtime.stage_bodies.values()):
        stage = bpy.data.node_groups.get(name)
        if stage is not None:
            mme_group_stage_frames(stage)


def mme_stage_bodies(stage):
    return {body for node in stage.nodes if (body := getattr(node, "node_tree", None))
            and body.get(MME_STAGE_BODY_PROP)}


def mme_generated_stage_groups(stage):
    groups = set()
    pending = [stage]
    while pending:
        tree = pending.pop()
        bodies = mme_stage_bodies(tree)
        bodies.update(body for node in tree.nodes if (body := getattr(node, "node_tree", None))
                      and body.get(MME_STAGE_FRAME_PROP))
        pending.extend(bodies - groups)
        groups.update(bodies)
    return groups
