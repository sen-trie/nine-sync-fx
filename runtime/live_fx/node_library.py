"""Shared FX node implementations and their generated resource bindings."""

from hashlib import sha256
import json

import bpy

from ...common.constants import MME_CORE_VERSION
from ...nodes.core_library import mme_core_group
from ...nodes.library_store import mme_group_closure
from ...nodes.socket import MmeSock


SEAL = "ninesync_fx_helper_seal"
BINDING = "ninesync_fx_resource_binding"
BINDING_IMAGE = "ninesync_fx_binding_image"
BINDING_CONFIG = "ninesync_fx_binding_config"
BINDING_SEAL = "ninesync_fx_binding_seal"


def inputs(backend, fields):
    items = [(name, backend.tree.interface.new_socket(name, in_out="INPUT", socket_type=kind))
             for name, kind in fields]
    node = backend.new("NodeGroupInput")
    return {name: MmeSock(next(socket for socket in node.outputs if socket.identifier == item.identifier))
            for name, item in items}


def call(backend, group, label, values):
    node = backend.new(backend.group_idname)
    node.node_tree = group
    node.label = label
    for name, value in values.items():
        backend.feed_value(node.inputs[name], value)
    return node.outputs


def _socket_value(socket):
    value = getattr(socket, "default_value", None)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return tuple(value)


_NODE_FIELDS = ("operation", "use_clamp", "data_type", "blend_type", "clamp_factor",
                "clamp_result", "factor_mode", "is_active_output", "mode")
_field_indices = {}


def _settings(node):
    # RNA lookups for missing properties dominate small shader removals.
    # Cache the schema only. Always read current values to protect artist edits.
    kind = node.bl_idname
    fields = _field_indices.get(kind)
    if fields is None:
        fields = tuple((i, key) for i, key in enumerate(_NODE_FIELDS) if hasattr(node, key))
        _field_indices[kind] = fields
    values = [None] * len(_NODE_FIELDS)
    for i, key in fields:
        values[i] = getattr(node, key, None)
    if kind == "ShaderNodeClamp":
        values.append(node.clamp_type)
    return values


def _shape(group):
    """Fingerprint the interface and evaluation of a pure, leaf implementation."""
    order = {node: index for index, node in enumerate(group.nodes)}
    interface = [(item.item_type, item.identifier, item.in_out, item.socket_type, item.name,
                  _socket_value(item)) for item in group.interface.items_tree]
    nodes = [(node.bl_idname, node.mute,
              _settings(node),
              [(socket.identifier, _socket_value(socket)) for socket in node.inputs])
             for node in group.nodes]
    links = sorted((order[link.from_node], link.from_socket.identifier, order[link.to_node],
                    link.to_socket.identifier, link.is_muted) for link in group.links)
    payload = json.dumps((group.bl_idname, interface, nodes, links), separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def sealed(group):
    try:
        animation = group.animation_data
        if animation and (animation.action or animation.drivers or animation.nla_tracks):
            return False
        return bool(group.get(SEAL)) and group[SEAL] == _shape(group)
    except (AttributeError, TypeError, ValueError):
        return False


def binding_seal(group):
    try:
        animation = group.animation_data
        if animation and (animation.action or animation.drivers or animation.nla_tracks):
            return None
        resources = []
        for node in group.nodes:
            if node.type == 'GROUP':
                if not node.node_tree or not sealed(node.node_tree):
                    return None
                resources.append((node.node_tree.name_full, node.node_tree[SEAL]))
            elif node.type == 'TEX_IMAGE':
                if not node.image or node.image.source not in {'FILE', 'GENERATED'}:
                    return None
                resources.append((node.image.name_full, node.interpolation, node.extension,
                                  node.projection, node.projection_blend))
            elif node.type == 'VALTORGB':
                ramp = node.color_ramp
                resources.append((ramp.interpolation, ramp.color_mode, ramp.hue_interpolation,
                                  [(point.position, tuple(point.color)) for point in ramp.elements]))
            elif node.type == 'BUMP':
                resources.append(node.invert)
            elif node.type == 'SWITCH':
                resources.append(node.input_type)
            resources.append([_socket_value(socket) for socket in node.outputs])
        payload = json.dumps((_shape(group), resources), separators=(',', ':'))
        return sha256(payload.encode()).hexdigest()
    except (AttributeError, ReferenceError, TypeError, ValueError):
        return None


def helper(backend_type, tree_type, label, revision, fields, emit, *, align_ports=False):
    key = f"core:{tree_type}:{label}:r{revision}:v{MME_CORE_VERSION}"

    def build(group):
        backend = backend_type(group)
        backend.compact_layout = True
        backend.finish(emit(backend, inputs(backend, fields)), refine_columns=align_ports, align_ports=align_ports)
        group[SEAL] = _shape(group)

    return mme_core_group("MME " + label, tree_type, key, build, validate=sealed)


def generated_group(group):
    # Renamed or copied bindings can be kept as artist-owned definitions.
    return group.get(BINDING) == group.name or sealed(group)


def discard_groups(groups):
    pending = set(groups)
    while unused := {group for group in pending if not group.users and generated_group(group)}:
        pending -= unused
        bpy.data.batch_remove(unused)


def owned_children(tree):
    groups = mme_group_closure([tree])
    groups.remove(tree)
    return groups
