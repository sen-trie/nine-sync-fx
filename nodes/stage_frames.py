"""Group closed source-statement regions in generated shader stages."""

from graphlib import CycleError, TopologicalSorter

import bpy

from ..common.constants import MME_OWNER_PROP
from .geo_split import mme_socket_label


MME_STAGE_FRAME_PROP = "mme_stage_frame"

_OPERATIONS = {
    "ShaderNodeMath", "ShaderNodeVectorMath", "ShaderNodeClamp",
    "ShaderNodeCombineXYZ", "ShaderNodeSeparateXYZ", "ShaderNodeMix",
    "FunctionNodeFloatToInt", "FunctionNodeIntegerMath", "FunctionNodeBooleanMath",
}
_SOCKET_TYPES = {
    "VALUE": "NodeSocketFloat", "INT": "NodeSocketInt", "BOOLEAN": "NodeSocketBool",
    "VECTOR": "NodeSocketVector", "RGBA": "NodeSocketColor",
}


def _has_return_path(links, members, outgoing):
    successors = {}
    for link in links:
        successors.setdefault(link.from_node, set()).add(link.to_node)
    outside = {link.to_node for link in outgoing}
    visited = set(outside)
    while outside:
        for successor in successors.get(outside.pop(), ()):
            if successor in members:
                return True
            if successor not in visited:
                visited.add(successor)
                outside.add(successor)
    return False


def _closed_regions(links, members):
    """Assign a new level whenever a dependency leaves the selected operations."""
    parents = {node: set() for node in members}
    for link in links:
        parents.setdefault(link.to_node, set()).add(link.from_node)
    try:
        order = tuple(TopologicalSorter(parents).static_order())
    except CycleError:
        return ()
    levels, regions = {}, {}
    for node in order:
        outside = node not in members
        level = max((levels[parent] + (outside and parent in members)
                     for parent in parents.get(node, ())), default=0)
        levels[node] = level
        if not outside:
            regions.setdefault(level, set()).add(node)
    return tuple(regions[level] for level in sorted(regions))


def _copy_frame(tree, frame, members, internal, incoming, inlets, outlets):
    # Blender's copy preserves socket defaults, enum modes, and implicit link
    # conversions without recreating every node's properties by hand.
    body = tree.copy()
    body.name = "MME Statement " + (frame.label or frame.name)
    body.description = "Generated operations for one shader statement"
    body.use_fake_user = False
    for key in list(body.keys()):
        if key != MME_OWNER_PROP:
            del body[key]
    body[MME_STAGE_FRAME_PROP] = True
    try:
        names = {node.name for node in members}
        for node in list(body.nodes):
            if node.name not in names and node.name != frame.name:
                body.nodes.remove(node)
        copied_frame = body.nodes[frame.name]
        for node in body.nodes:
            if node.parent == copied_frame:
                position = node.location.copy()
                node.parent = None
                node.location = position
        body.nodes.remove(copied_frame)
        for item in list(body.interface.items_tree):
            body.interface.remove(item)
        for direction, sockets in (("INPUT", inlets), ("OUTPUT", outlets)):
            for socket in sockets:
                body.interface.new_socket(mme_socket_label(socket), in_out=direction,
                                          socket_type=_SOCKET_TYPES[socket.type])

        def clone(socket, outputs=False):
            node = body.nodes[socket.node.name]
            return next(item for item in (node.outputs if outputs else node.inputs)
                        if item.identifier == socket.identifier)

        if len(body.links) != len(internal):
            raise ValueError("Copied statement lost its internal links")
        group_input = body.nodes.new("NodeGroupInput")
        group_output = body.nodes.new("NodeGroupOutput")
        group_input.location = min(node.location.x for node in body.nodes) - 200, 0
        group_output.location = max(node.location.x for node in body.nodes) + 260, 0
        for index, socket in enumerate(outlets):
            body.links.new(clone(socket, outputs=True), group_output.inputs[index])
        ports = dict(zip(inlets, group_input.outputs))
        for link in incoming:
            body.links.new(ports[link.from_socket], clone(link.to_socket))
        return body
    except Exception:
        bpy.data.node_groups.remove(body)
        raise


def _group_region(tree, frame, members):
    links = list(tree.links)
    internal, incoming, outgoing = [], [], []
    for link in links:
        if link.from_node in members:
            (internal if link.to_node in members else outgoing).append(link)
        elif link.to_node in members:
            incoming.append(link)
    if any(not link.is_valid or link.is_muted or link.to_socket.is_multi_input
           for link in (*internal, *incoming, *outgoing)):
        return False
    inlets = list(dict.fromkeys(link.from_socket for link in incoming))
    outlets = list(dict.fromkeys(link.from_socket for link in outgoing))
    if not outlets or len(inlets) + len(outlets) > 10 or any(
            socket.type not in _SOCKET_TYPES for socket in (*inlets, *outlets)):
        return False
    if _has_return_path(links, members, outgoing):
        return False

    try:
        body = _copy_frame(tree, frame, members, internal, incoming, inlets, outlets)
    except (RuntimeError, ValueError):
        return False
    call = tree.nodes.new("GeometryNodeGroup" if tree.bl_idname == "GeometryNodeTree" else "ShaderNodeGroup")
    call.node_tree = body
    call.label = frame.label or frame.name
    first = min(members, key=lambda node: (node.location.x, -node.location.y, node.name))
    position = first.location_absolute.copy()
    keep_frame = any(node.parent == frame and node not in members for node in tree.nodes)
    if keep_frame:
        call.parent = frame
        position -= frame.location_absolute
    call.location = position
    call.width = 200
    targets = [(link.from_socket, link.to_socket) for link in outgoing]
    try:
        for index, source in enumerate(inlets):
            tree.links.new(source, call.inputs[index])
        ports = dict(zip(outlets, call.outputs))
        for source, target in targets:
            tree.links.new(ports[source], target)
    except RuntimeError:
        tree.nodes.remove(call)
        for source, target in targets:
            if not any(link.from_socket == source for link in target.links):
                tree.links.new(source, target)
        bpy.data.node_groups.remove(body)
        return False
    for node in members:
        tree.nodes.remove(node)
    if not keep_frame:
        tree.nodes.remove(frame)
    return True


def mme_group_stage_frames(tree):
    """Extract dense operations and keep intervening dependencies outside the groups."""
    grouped = 0
    for frame in [node for node in tree.nodes if node.type == "FRAME"]:
        members = {node for node in tree.nodes
                   if node.parent == frame and node.bl_idname in _OPERATIONS and not node.mute}
        if len(members) < 5:
            continue
        links = list(tree.links)
        outgoing = [link for link in links if link.from_node in members and link.to_node not in members]
        regions = (_closed_regions(links, members) if _has_return_path(links, members, outgoing) else (members,))
        for region in regions:
            if len(region) >= 5:
                grouped += _group_region(tree, frame, region)
    return grouped
