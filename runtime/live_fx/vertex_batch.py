"""Reversible, object-local batching of generated corner attribute writers."""

from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json

import bpy

from ...common.constants import MME_KEY_PROP
from ...common.log import log
from ...fx.errors import FxUnsupported
from .node_library import _socket_value, sealed
from . import interpolants, material_fallback, motion_inputs
from .vertex import VERTEX_NODE, VERTEX_OWNER, slot_selector, stage

ORIGINAL_STAGE = "ninesync_fx_original_stage"
LAYOUT = "ninesync_fx_batch_slots"
MISSING = "ninesync_fx_missing_slot"
_SHARED_DRIVERS = "ninesync_fx_shared_vertex_drivers"
_BATCH_STRUCTURE = "ninesync_fx_batch_signature"
_pending = ContextVar("fx_vertex_edits", default=None)
_ALLOWED = {
    "POSITION", "SEPXYZ", "MATH", "INPUT_NORMAL", "INPUT_ATTRIBUTE", "VALUE",
    "COMBXYZ", "GROUP", "CLAMP", "GROUP_INPUT", "INPUT_MATERIAL_INDEX",
    "STORE_NAMED_ATTRIBUTE", "COMBINE_COLOR", "GROUP_OUTPUT",
}


def driver_key(curve, target):
    driver = curve.driver
    var = driver.variables[0]
    t = var.targets[0]
    points = tuple((tuple(p.co), tuple(p.handle_left), tuple(p.handle_right),
                    p.handle_left_type, p.handle_right_type, p.interpolation,
                    p.easing, p.amplitude, p.back, p.period) for p in curve.keyframe_points)
    return (target, points, curve.extrapolation, var.type, var.name, driver.expression, t.id_type, t.data_path,
            t.transform_type, t.transform_space, t.rotation_mode, t.bone_target)


def _share_drivers(wrapper, parked):
    """Keep one live copy of each repeated curve in the reversible source stage.

    Blender evaluates even the drivers in the retained, disconnected trees.
    Active writers have their own curves and are never used as backups.
    """
    sources = {}
    aliases = []
    removals = []
    for member in wrapper[ORIGINAL_STAGE].nodes:
        if member.name not in parked:
            continue
        tree = member.node_tree
        if (not tree.animation_data or tree.library or tree.users > 2
                or tree.get("ninesync_fx_controls", "[]") != "[]"):
            continue
        token = member[VERTEX_NODE]
        for curve in tree.animation_data.drivers:
            # _key has verified simple scalar drivers. Preserve artist curves
            # and their handles even when the evaluated keys happen to match.
            points = curve.keyframe_points
            if (curve.lock or not curve.data_path.startswith("nodes[")
                    or points and (len(points) != 2 or any(
                        tuple(p.co) != (i, i) or p.interpolation != "BEZIER"
                        or p.handle_left_type != "AUTO_CLAMPED" or p.handle_right_type != "AUTO_CLAMPED"
                        for i, p in enumerate(points)))):
                continue
            target = curve.driver.variables[0].targets[0].id
            key = driver_key(curve, target)
            if key not in sources:
                sources[key] = token, curve.data_path
                continue
            aliases.append((token, curve.data_path, *sources[key]))
            removals.append((tree, curve))
    if aliases:
        wrapper[_SHARED_DRIVERS] = json.dumps(aliases, separators=(",", ":"))
        for tree, curve in removals:
            tree.animation_data.drivers.remove(curve)


def _restore_drivers(wrapper):
    if _SHARED_DRIVERS not in wrapper:
        return
    trees = {n[VERTEX_NODE]: n.node_tree for n in wrapper[ORIGINAL_STAGE].nodes if n.get(VERTEX_NODE)}
    curves = {(token, d.data_path): d for token, t in trees.items() if t and t.animation_data
              for d in t.animation_data.drivers}
    pending = []
    for token, path, owner, original in json.loads(wrapper[_SHARED_DRIVERS]):
        if (token, path) in curves:
            continue
        curve = curves.get((owner, original))
        if not curve or not trees.get(token):
            raise FxUnsupported("Restore the shared vertex driver before editing the stage.")
        pending.append((trees[token], path, curve))
    for tree, path, curve in pending:
        copied = tree.animation_data_create().drivers.from_existing(src_driver=curve)
        copied.data_path = path
    del wrapper[_SHARED_DRIVERS]


def _key(tree):
    # Only merge pure, generated corner writers. Compare the actual wiring and
    # constants, since two techniques in one FX can have different VS outputs.
    selector = slot_selector(tree)
    if (not selector or tree.users > 2 or not tree.get("ninesync_fx_vertex_map")
            or selector.inputs[2].is_linked or selector.inputs[2].default_value != 0
            or any(l.to_node.type != "STORE_NAMED_ATTRIBUTE" or l.to_socket.name != "Selection"
                   for l in selector.outputs[0].links)):
        return None
    animation = tree.animation_data
    if animation and (animation.action or animation.nla_tracks):
        return None
    drivers = {}
    per_slot = {}
    for curve in animation.drivers if animation else ():
        driver = curve.driver
        if (curve.mute or curve.modifiers or driver.type != "SCRIPTED" or driver.use_self
                or len(driver.variables) != 1 or curve.sampled_points or curve.array_index):
            return None
        var = driver.variables[0]
        t = var.targets[0]
        # Only the generated scene camera inputs have a known fallback.
        camera = t.data_path.startswith("camera.matrix_world[") and (
            (var.type == "SINGLE_PROP" and t.id_type == "SCENE" and t.id is not None)
            or (var.type == "CONTEXT_PROP" and t.context_property == "ACTIVE_SCENE"))
        if t.use_fallback_value and (not camera or t.fallback_value != 0):
            return None
        if not camera and (not t.id or var.type not in {"TRANSFORMS", "SINGLE_PROP"}):
            return None
        target = t.id
        if t.id_type == "MATERIAL":
            if (var.type != "SINGLE_PROP" or t.data_path not in motion_inputs._FIELDS
                    or driver.expression != var.name):
                return None
            per_slot[curve.data_path] = curve
            target = None
        drivers[curve.data_path] = driver_key(curve, target)
    nodes = list(tree.nodes)
    indices = {node: i for i, node in enumerate(nodes)}
    parts = []
    fields = {}
    for node in nodes:
        # Vertex-dependent light controls can be rebound on a single slot
        # without rebuilding the material. Keep those original sockets live.
        if node.type not in _ALLOWED or node.mute or node.get("ninesync_fx_live_light"):
            return None
        if node.type == "GROUP" and (not node.node_tree or not sealed(node.node_tree)
                                     or node.node_tree.animation_data):
            return None
        if node.type == "INPUT_ATTRIBUTE" and (
                node.inputs["Name"].is_linked or node.inputs["Name"].default_value.startswith("nsfx_")):
            return None
        if node.type == "STORE_NAMED_ATTRIBUTE" and (
                node.domain != "CORNER" or node.data_type != "FLOAT_COLOR"
                or node.inputs["Name"].is_linked or not node.inputs["Name"].default_value.startswith("nsfx_")
                or not node.inputs["Selection"].is_linked
                or node.inputs["Selection"].links[0].from_node != selector):
            return None
        settings = tuple(getattr(node, k, None) for k in (
            "operation", "use_clamp", "clamp_type", "data_type", "domain", "mode",
            "node_tree", "is_active_output", "invert", "legacy_corner_normals"))
        values = []
        for socket in node.outputs if node.type == "VALUE" else node.inputs:
            if not hasattr(socket, "default_value") or (socket.is_linked and not socket.is_output):
                continue
            path = socket.path_from_id("default_value")
            if path in drivers:
                if path in per_slot:
                    if node.type != "VALUE":
                        return None
                    fields[indices[node]] = per_slot[path]
                values.append((socket.identifier, drivers.pop(path)))
            elif node != selector or socket != selector.inputs[1]:
                value = socket.default_value
                if not isinstance(value, (str, int, float)) and hasattr(value, "__len__"):
                    value = tuple(value)
                values.append((socket.identifier, value))
        parts.append((node.bl_idname, settings, tuple(values)))
    if drivers or any(l.is_muted or not l.is_valid for l in tree.links):
        return None
    links = tuple(sorted((indices[l.from_node], l.from_socket.identifier, indices[l.to_node],
                          l.to_socket.identifier) for l in tree.links))
    # Only alpha has a corresponding socket in the affine shader path.
    # Other PMX inputs stay on corners behind per-slot field switches.
    if len(fields) == 1:
        i, curve = next(iter(fields.items()))
        if curve.driver.variables[0].targets[0].data_path == "mmd_material.alpha":
            return (tuple(parts), links, i), curve
    return (tuple(parts), links, tuple(fields) or None), fields or None


def _switch(tree, index, kind, size, y):
    node = tree.nodes.new("GeometryNodeIndexSwitch")
    node.data_type = kind
    node.location = (index.node.location.x + 200, y)
    while len(node.index_switch_items) < size:
        node.index_switch_items.new()
    tree.links.new(index, node.inputs[0])
    return node


def _channels(tree, key):
    """Compare packed lanes by expression, independent of node names and pruning."""
    parts, links, _ = key
    nodes = list(tree.nodes)
    inputs = {i: dict(part[2]) for i, part in enumerate(parts)}
    for src, out, dst, port in links:
        inputs[dst][port] = (src, out)
    memo = {}

    def expression(i, port):
        if (i, port) in memo:
            return memo[i, port]
        kind, settings, _ = parts[i]
        values = inputs[i]
        node = nodes[i]
        if node.type == "VALUE":
            return values[port]
        # The generated normal output uses only the first four inputs.
        # The three view rows feed the optional sphere UV outputs.
        if (node.type == "GROUP" and node.node_tree and node.outputs[0].identifier == port
                and node.node_tree.get(MME_KEY_PROP, "").startswith(interpolants.NORMAL) and sealed(node.node_tree)):
            values = {s.identifier: values[s.identifier] for s in node.inputs[:4]}
        args = tuple((name, expression(*value) if (i, name) in linked else value)
                     for name, value in sorted(values.items()))
        memo[i, port] = kind, settings, port, args
        return memo[i, port]

    linked = {(dst, port) for _, _, dst, port in links}
    indices = {node: i for i, node in enumerate(nodes)}
    result = {}
    for store in nodes:
        if store.type != "STORE_NAMED_ATTRIBUTE":
            continue
        name = store.inputs["Name"].default_value
        if name in result or not store.inputs["Value"].is_linked:
            return None
        pack = store.inputs["Value"].links[0].from_node
        if pack.type != "COMBINE_COLOR" or pack.mode != "RGB":
            return None
        i = indices[pack]
        result[name] = tuple(expression(*inputs[i][s.identifier]) if s.is_linked
                             else inputs[i][s.identifier] for s in pack.inputs[:4])
    return result


def _fuse(original, groups, *, shader=False):
    """Use a superset writer when the only differences are omitted zero lanes."""
    if len(groups) < 2 or any(isinstance(key[-1], tuple) for key in groups):
        return {}
    layouts = {key: _channels(original.nodes[items[0][0]].node_tree, key)
               for key, items in groups.items()}
    if not all(layouts.values()):
        return {}
    leader = max(layouts, key=lambda k: sum(v != 0 for row in layouts[k].values() for v in row))
    full = layouts[leader]
    omitted = defaultdict(set)
    for key, layout in layouts.items():
        if (not layout.keys() <= full.keys() or (not shader and full.keys() != layout.keys())
                or (leader[-1] is None) != (key[-1] is None)):
            return {}
        for name, row in layout.items():
            for lane, value in enumerate(row):
                if value != full[name][lane]:
                    if value != 0:
                        return {}
                    if not isinstance(full[name][lane], tuple):
                        return {}
                    omitted[name, lane].update(slot for _, slot, _ in groups[key])
    members = groups[leader] + [m for key, items in groups.items() if key != leader for m in items]
    groups.clear()
    groups[leader] = members
    return omitted


def _combine(tree, slots, alpha_index, omitted):
    selector = slot_selector(tree)
    channels = alpha_index if isinstance(alpha_index, tuple) else (() if alpha_index is None else (alpha_index,))
    sources = [(i, tree.nodes[i]) for i in channels]
    index = selector.inputs[0].links[0].from_socket
    size = max(slots) + 1
    mask = _switch(tree, index, "BOOLEAN", size, selector.location.y)
    mask.label = "FX material slots"
    for slot in slots:
        mask.inputs[slot + 1].default_value = True
    for link in list(selector.outputs[0].links):
        tree.links.new(mask.outputs[0], link.to_socket)
    tree.nodes.remove(selector)
    masks = {}
    for store in list(tree.nodes):
        if store.type != "STORE_NAMED_ATTRIBUTE" or not omitted:
            continue
        pack = store.inputs["Value"].links[0].from_node
        for lane, socket in enumerate(pack.inputs[:4]):
            missing = frozenset(omitted.get((store.inputs["Name"].default_value, lane), ()))
            if not missing:
                continue
            if missing not in masks:
                skip = _switch(tree, index, "BOOLEAN", size, mask.location.y + (len(masks) + 1) * (180 + size * 24))
                for slot in missing:
                    skip.inputs[slot + 1].default_value = True
                masks[missing] = skip
            switch = tree.nodes.new("GeometryNodeSwitch")
            switch.input_type = "FLOAT"
            switch.location = (pack.location.x - 220, pack.location.y - lane * 200)
            tree.links.new(masks[missing].outputs[0], switch.inputs["Switch"])
            tree.links.new(socket.links[0].from_socket, switch.inputs["False"])
            tree.links.new(switch.outputs[0], socket)
    for row, (i, source) in enumerate(sources, 1):
        curves = {slot: value[i] if isinstance(value, dict) else value for slot, value in slots.items()}
        # _key already compared the expressions and paths. An identical ID
        # means the copied source drives every slot without a field switch.
        if len({c.driver.variables[0].targets[0].id for c in curves.values()}) == 1:
            continue
        field = _switch(tree, index, "FLOAT", size, mask.location.y - row * (180 + size * 24))
        field.label = (source.label or "PMX alpha") + " by material slot"
        source.outputs[0].driver_remove("default_value")
        for slot, curve in curves.items():
            copied = tree.animation_data.drivers.from_existing(src_driver=curve)
            copied.data_path = field.inputs[slot + 1].path_from_id("default_value")
        for link in list(source.outputs[0].links):
            tree.links.new(field.outputs[0], link.to_socket)
        tree.nodes.remove(source)
    _cache_normals(tree)


def _cache_normals(tree):
    """Resolve split normals once on corners for the packed attribute writers."""
    normals = [n for n in tree.nodes if n.type == "INPUT_NORMAL"]
    if len(normals) != 1 or sum(n.type == "STORE_NAMED_ATTRIBUTE" for n in tree.nodes) < 2:
        return
    source = next(n for n in tree.nodes if n.type == "GROUP_INPUT")
    capture = tree.nodes.new("GeometryNodeCaptureAttribute")
    capture.domain = "CORNER"
    capture.capture_items.new("VECTOR", "Normal")
    capture.location = source.location
    source.location.x -= 240
    for link in list(source.outputs[0].links):
        tree.links.new(capture.outputs[0], link.to_socket)
    tree.links.new(source.outputs[0], capture.inputs[0])
    normal = normals[0].outputs[0]
    for link in list(normal.links):
        tree.links.new(capture.outputs["Normal"], link.to_socket)
    tree.links.new(normal, capture.inputs["Normal"])


def _layout(obj):
    # Moving a deforming modifier after the writer changes shader-space position.
    # Keep the saved layout key on conflict-free meshes. Adding or removing
    # a conflicting attribute must also invalidate the optimized writer.
    layout_id = 5 if interpolants.shared_names_available(obj) else 6
    return json.dumps([layout_id, interpolants.downstream(obj),
                       [s.material.get("ninesync_fx_token") if s.material else None
                        for s in obj.material_slots]])


@contextmanager
def edits():
    """Compile the shared stage once after the outermost material transaction."""
    if _pending.get() is not None:
        yield
        return
    objects = set()
    token = _pending.set(objects)
    try:
        yield
    finally:
        _pending.reset(token)
        for obj in objects:
            refresh(obj)
            material_fallback.sync(obj)


def refresh(obj):
    if _pending.get() is not None:
        _pending.get().add(obj)
        return
    try:
        optimize(obj)
    except (FxUnsupported, RuntimeError, TypeError, ValueError, KeyError) as error:
        log.warning("Keeping individual FX inputs on %s: %s", obj.name, error)


def prepare_edit(obj):
    if any(m.type == "NODES" and m.node_group and m.node_group.get(VERTEX_OWNER) == obj for m in obj.modifiers):
        modifier = stage(obj)
        material_fallback.resume(obj, modifier.node_group)
        restore(modifier)
        _detach_obsolete(obj, modifier.node_group)
    if _pending.get() is not None:
        _pending.get().add(obj)


def sync_layout(obj):
    """Return to per-slot writers on structural edits. Keep detached slots reversible."""
    changed = False
    for mod in obj.modifiers:
        if mod.type != "NODES" or not mod.node_group or mod.node_group.get(VERTEX_OWNER) != obj:
            continue
        wrapper = mod.node_group
        if wrapper.users != 1:
            continue
        if wrapper.get(ORIGINAL_STAGE):
            if not wrapper.get("ninesync_fx_shader_preview") and wrapper.get(LAYOUT) == _layout(obj):
                continue
            restore(mod)
            wrapper = mod.node_group
            changed = True
        if wrapper.get(LAYOUT) != _layout(obj):
            changed = True
        active = {s.material.get("ninesync_fx_token") for s in obj.material_slots
                  if s.material and s.material.get("ninesync_fx_owner") == obj}
        for node in wrapper.nodes:
            token = node.get(VERTEX_NODE)
            if token and token not in active and not node.mute:
                node[MISSING] = True
                node.mute = True
            elif node.get(MISSING) and token in active:
                node.mute = False
                del node[MISSING]
    return changed


def _remove_legacy_shader_inputs(wrapper):
    """Uninstall the discarded shader experiment when opening its test saves."""
    tag = "ninesync_fx_shader_preview"
    trees, helpers = set(), set()
    for member in wrapper.nodes:
        core = member.get("ninesync_fx_preview_core")
        if not core:
            continue
        for node in list(core.nodes):
            if not node.get(tag):
                continue
            if node.type == "GROUP" and node.node_tree:
                trees.add(node.node_tree)
                for output in node.outputs:
                    incoming = node.inputs[output.name].links
                    if incoming:
                        for link in list(output.links):
                            core.links.new(incoming[0].from_socket, link.to_socket)
            core.nodes.remove(node)
    for tree in trees:
        helpers.update(n.node_tree for n in tree.nodes if n.type == "GROUP"
                       and n.node_tree and n.node_tree.get(tag))
    for tree in [*trees, *helpers]:
        if not tree.users:
            bpy.data.node_groups.remove(tree)
    obj = wrapper[VERTEX_OWNER]
    for name in json.loads(wrapper.get("ninesync_fx_preview_attributes", "[]")):
        if name.startswith("nsfx_preview_") and name in obj:
            obj.driver_remove(f'["{name}"]')
            del obj[name]


def _structure(wrapper):
    """Check the generated wrapper and its temporary children, ignoring animated values."""
    trees = [wrapper] + [n.node_tree for n in wrapper.nodes if n.type == "GROUP" and n.node_tree
                         and n.node_tree.get("ninesync_fx_combined")]
    parts = []
    for tree in trees:
        animation = tree.animation_data
        if animation and (animation.action or animation.nla_tracks):
            return None
        driven = {d.data_path for d in animation.drivers} if animation else set()
        order = {node: i for i, node in enumerate(tree.nodes)}
        parts.append([(n.bl_idname, n.mute, n.get(VERTEX_NODE), getattr(n, 'operation', None),
                       getattr(n, 'data_type', None), getattr(n, 'domain', None)) for n in order])
        parts.append([(i, s.identifier, _socket_value(s)) for n, i in order.items()
                      for s in (n.outputs if n.type == "VALUE" else n.inputs)
                      if (s.is_output or not s.is_linked) and hasattr(s, "default_value")
                      and s.type in {"VALUE", "INT", "BOOLEAN", "VECTOR", "RGBA", "STRING"}
                      and s.path_from_id("default_value") not in driven])
        parts.append(sorted((order[l.from_node], l.from_socket.identifier, order[l.to_node],
                             l.to_socket.identifier, l.is_muted) for l in tree.links))
    return sha256(repr(parts).encode()).hexdigest()


def restore(modifier):
    wrapper = modifier.node_group
    original = wrapper.get(ORIGINAL_STAGE)
    if not original:
        return
    if wrapper.users != 1 or original.users != 1:
        raise FxUnsupported("Make the shared vertex stage independent before editing.")
    if _BATCH_STRUCTURE in wrapper and wrapper[_BATCH_STRUCTURE] != _structure(wrapper):
        raise FxUnsupported("The shared FX vertex graph has custom edits. Keep a copy and restore its wiring before rebuilding.")
    if wrapper.get("ninesync_fx_shader_preview"):
        _remove_legacy_shader_inputs(wrapper)
    _restore_inputs(wrapper)
    children = {n.node_tree for n in wrapper.nodes if n.get(VERTEX_NODE) and n.node_tree
                and n.node_tree.get("ninesync_fx_combined")}
    modifier.node_group = original
    bpy.data.node_groups.remove(wrapper)
    for child in children:
        if not child.users:
            bpy.data.node_groups.remove(child)


def _restore_inputs(wrapper):
    _restore_drivers(wrapper)
    shader = wrapper.get(interpolants.SHADER)
    if shader:
        del wrapper[interpolants.SHADER]
        interpolants.restore(shader, wrapper[VERTEX_OWNER])


def _bypass(wrapper, name):
    node = wrapper.nodes[name]
    wrapper.links.new(node.inputs[0].links[0].from_socket, node.outputs[0].links[0].to_socket)
    wrapper.nodes.remove(node)


def _detach_obsolete(obj, original):
    """Quarantine orphaned writers from saves that reused a deleted slot token.

    Keep the old group, its wiring and its drivers available for inspection.
    Never guess between two live bindings or silence a deformation/custom pass.
    """
    from .vertex import VERTEX_CORE, VERTEX_NAMESPACE

    by_token = defaultdict(list)
    for node in original.nodes:
        if node.get(VERTEX_NODE):
            by_token[node[VERTEX_NODE]].append(node)
    if all(len(nodes) == 1 for nodes in by_token.values()):
        return
    if original.animation_data or original.library or any(l.is_muted or not l.is_valid for l in original.links):
        return
    # Require an ordinary, single linear generated chain.
    chain = []
    end = next((n for n in original.nodes if n.type == "GROUP_OUTPUT" and n.is_active_output), None)
    while end and end.type != "GROUP_INPUT":
        if not end.inputs or not end.inputs[0].is_linked:
            return
        end = end.inputs[0].links[0].from_node
        if end.type == "GROUP_INPUT":
            break
        if (not end.get(VERTEX_NODE) or end.type != "GROUP" or not end.node_tree
                or len(end.inputs) != 1 or len(end.outputs) != 1 or end in chain):
            return
        chain.append(end)
    if not end or len(chain) + 2 != len(original.nodes) or len(original.links) != len(chain) + 1:
        return

    def writes(tree):
        if (not tree.get("ninesync_fx_vertex_map") or not slot_selector(tree)
                or tree.get("ninesync_fx_vertex_deforms") or tree.get("ninesync_fx_instance_loops")):
            return set()
        names = set()
        selector = slot_selector(tree)
        for n in tree.nodes:
            if n.mute or n.type not in _ALLOWED or n.type == "GROUP" and (not n.node_tree or not sealed(n.node_tree)):
                return set()
            if n.type == "INPUT_ATTRIBUTE" and (n.inputs["Name"].is_linked
                    or n.inputs["Name"].default_value.startswith("nsfx_")):
                return set()
            if n.type == "STORE_NAMED_ATTRIBUTE":
                name = n.inputs["Name"]
                if (name.is_linked or not name.default_value.startswith("nsfx_")
                        or n.domain != "CORNER" or n.data_type != "FLOAT_COLOR"
                        or not n.inputs["Selection"].is_linked
                        or n.inputs["Selection"].links[0].from_node != selector):
                    return set()
                names.add(name.default_value)
        return names

    for index, slot in enumerate(obj.material_slots):
        mat = slot.material
        if not mat or mat.get("ninesync_fx_owner") != obj or not mat.node_tree:
            continue
        token = mat.get("ninesync_fx_token")
        nodes = by_token.get(token, ())
        if len(nodes) != 2 or mat.users - int(mat.use_fake_user) != 1:
            continue
        cores = [n.node_tree for n in mat.node_tree.nodes if n.type == "GROUP" and n.node_tree
                 and n.node_tree.get("ninesync_fx_token") == token]
        if len(cores) != 1:
            continue
        live, stale = sorted(nodes, key=chain.index)
        current, old = live.node_tree, stale.node_tree
        if (cores[0].get(VERTEX_CORE) != current or live.mute or stale.mute or old.users != 1
                or current == old or not old.get("ninesync_fx_source")
                or any(old.get(k) != current.get(k) for k in (VERTEX_NAMESPACE, "ninesync_fx_source"))
                or any(t.get("ninesync_fx_slot") != index or t.get("ninesync_fx_token") != token
                       for t in (current, old))):
            continue
        attributes = writes(old)
        if not attributes or not attributes <= writes(current):
            continue
        if any(not writes(n.node_tree) for n in chain[chain.index(live)+1:chain.index(stale)]):
            continue
        stale["ninesync_fx_retired_token"] = token
        stale[VERTEX_NODE] = "retired:" + token
        stale[MISSING] = True
        stale.mute = True


def optimize(obj):
    modifier = stage(obj)
    if not modifier or modifier.node_group.get(ORIGINAL_STAGE):
        return 0
    original = modifier.node_group
    _detach_obsolete(obj, original)
    original[LAYOUT] = _layout(obj)
    segments = [defaultdict(list)]
    # Require a single unmodified chain with disjoint slots. No deformation,
    # geometry-dependent side effects or per-instance group parameters.
    if (len(original.nodes) < 3 or original.animation_data or len(original.nodes) != len(original.links) + 1
            or any(l.is_muted or not l.is_valid for l in original.links)):
        return 0
    output = next((n for n in original.nodes if n.type == "GROUP_OUTPUT" and n.is_active_output), None)
    seen = set()
    detached = set()
    while output and output.type != "GROUP_INPUT":
        if len(output.inputs) < 1 or not output.inputs[0].is_linked:
            return 0
        output = output.inputs[0].links[0].from_node
        if output.type == "GROUP_INPUT":
            break
        if not output.get(VERTEX_NODE) or output.type != "GROUP" or len(output.inputs) != 1:
            return 0
        if output.mute and output.get(MISSING) and output.name not in detached:
            detached.add(output.name)
            continue
        if output.mute or not output.node_tree:
            return 0
        tree = output.node_tree
        slot = tree.get("ninesync_fx_slot", -1)
        if slot in seen or not 0 <= slot < min(len(obj.material_slots), 512):
            return 0
        seen.add(slot)
        mat = obj.material_slots[slot].material
        if (not mat or mat.get("ninesync_fx_owner") != obj or mat.get("ninesync_fx_token") != output[VERTEX_NODE]
                or mat.users - int(mat.use_fake_user) != 1):
            return 0
        result = (None if tree.get("ninesync_fx_vertex_deforms") or tree.get("ninesync_fx_instance_loops")
                  else _key(tree))
        if not result:
            # A custom writer may observe earlier writes or change positions.
            # Never move work across it, even for otherwise identical slots.
            segments.append(defaultdict(list))
            continue
        key, alpha = result
        segments[-1][key].append((output.name, slot, alpha))
    if not seen or len(seen) + len(detached) + 2 != len(original.nodes):
        return 0
    plans = []
    shader_plan = None
    for groups in segments:
        omitted = _fuse(original, groups)
        plans.extend((key, members, omitted) for key, members in groups.items() if len(members) > 1)
        if len(segments) == 1 and groups and not any(isinstance(k[-1], tuple) for k in groups):
            candidates = groups.copy()
            masks = _fuse(original, candidates, shader=True) if len(groups) > 1 else omitted
            if len(candidates) == 1:
                key, members = next(iter(candidates.items()))
                shader_plan = key, members, masks
    if not plans and not shader_plan:
        return 0
    wrapper = original.copy()
    copies = []
    parked = set()
    try:
        wrapper[ORIGINAL_STAGE] = original
        wrapper[LAYOUT] = _layout(obj)
        for name in detached:
            _bypass(wrapper, name)
        if shader_plan:
            key, members, masks = shader_plan
            tree = wrapper.nodes[members[0][0]].node_tree.copy()
            copies.append(tree)
            if interpolants.install(obj, wrapper, tree, members, masks):
                plans = [shader_plan]
            else:
                bpy.data.node_groups.remove(copies.pop())
                shader_plan = None
        if not plans:
            bpy.data.node_groups.remove(wrapper)
            return 0
        for key, members, omitted in plans:
            leader = wrapper.nodes[members[0][0]]
            if not shader_plan:
                tree = leader.node_tree.copy()
                copies.append(tree)
                _combine(tree, {slot: alpha for _, slot, alpha in members}, key[-1], omitted)
            tree["ninesync_fx_combined"] = True
            parked.update(name for name, _, _ in members)
            leader.node_tree = tree
            leader.label = "Slots " + ", ".join(str(s) for _, s, _ in reversed(members))
            for name, _, _ in members[1:]:
                _bypass(wrapper, name)
        ordered = sorted((n for n in wrapper.nodes if n.type == "GROUP"), key=lambda n: n.location.x)
        for i, node in enumerate(ordered):
            node.location.x = i * 320
            node.width = 275
        output_node = next(n for n in wrapper.nodes if n.type == "GROUP_OUTPUT")
        output_node.location.x = len(ordered) * 320
        _share_drivers(wrapper, parked)
        wrapper[_BATCH_STRUCTURE] = _structure(wrapper)
        modifier.node_group = wrapper
    except Exception:
        _restore_inputs(wrapper)
        bpy.data.node_groups.remove(wrapper)
        for tree in copies:
            bpy.data.node_groups.remove(tree)
        raise
    return max(1, len(parked) - len(plans))
