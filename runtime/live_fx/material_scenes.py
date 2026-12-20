"""Keep generated material bindings local to their Blender owner and scene."""

import bpy

from ...common.log import log
from ...fx.errors import FxUnsupported
from . import interpolants, material_fallback, material_layout, vertex_batch
from .compiler import LIGHT_ATTRIBUTES, LIVE_LIGHT, bind_light_attribute, material_light_source
from .controllers import CONTROL_REF, wire
from .scene_inputs import LIGHT_AUTO, LIGHT_TRANSFORM, light_uses_rotation
from .vertex import VERTEX_CORE, VERTEX_NODE, VERTEX_OWNER

_REFERENCES = "ninesync_fx_scene_refs_"
_LIGHT = "ninesync_fx_light"
_LIGHT_RIG = "ninesync_fx_light_rig"
_SCENE = "ninesync_fx_scene"
_TOKEN = "ninesync_fx_token"
_OWNER = "ninesync_fx_owner"
_ROTATION = "ninesync_fx_uses_light_rotation"
_POINT_SPHERE = "ninesync_fx_point_sphere"


def remember_inputs(obj, material, core):
    # Full Copy remaps pointers on objects but leaves material node trees
    # shared. Retain the exact correspondence even for renamed controllers.
    refs = {}
    light = core.get(_LIGHT)
    if light:
        root = light.parent
        if (light.type == 'LIGHT' and root and getattr(root, "mmd_type", None) == 'LIGHT'
                and "mmd_bridge_scale" in root):
            if core.get(_LIGHT_RIG) != root:
                core[_LIGHT_RIG] = root
        elif _LIGHT_RIG in core:
            del core[_LIGHT_RIG]
    for tree in (core, core.get(VERTEX_CORE)):
        if tree:
            for key, value in tree.items():
                if (key in (_LIGHT, _LIGHT_RIG) or key.startswith(CONTROL_REF)) and value and value != obj:
                    refs[key] = value
    key = _REFERENCES + material[_TOKEN]
    if refs and dict(obj.get(key, {}).items()) == refs:
        return
    if refs:
        obj[key] = refs
    elif key in obj:
        del obj[key]


def forget_inputs(obj, material):
    key = _REFERENCES + material[_TOKEN]
    if key in obj:
        del obj[key]


def bind_light(material, core, light, *, deleted=False):
    """Update both native driver paths and the copied-scene input map."""
    for attribute in LIGHT_ATTRIBUTES:
        if attribute in core:
            bind_light_attribute(material[_OWNER], core[attribute], material, light)
    for tree in (core, core.get(VERTEX_CORE)):
        if tree:
            for node in tree.nodes:
                binding = node.get(LIVE_LIGHT)
                if binding:
                    kind, channel = binding
                    wire(node.outputs[0], material_light_source(material, light, kind, int(channel)))
    if light:
        core[_LIGHT] = light
        core[_ROTATION] = light_uses_rotation(light, material.get(LIGHT_TRANSFORM, LIGHT_AUTO))
    else:
        if not deleted and _LIGHT_RIG in core:
            del core[_LIGHT_RIG]
        for key in (_LIGHT, _ROTATION):
            if key in core:
                del core[key]
    remember_inputs(material[_OWNER], material, core)


def restore_rig_lights(scene):
    """Reconnect only a deleted sun's own controller after Core repairs it."""
    from . import motion_inputs
    from .targets import SOURCE, _core_node

    for obj in scene.objects:
        if obj.type != 'MESH' or obj.library or obj.override_library:
            continue
        restored = []
        for mat in _materials(obj):
            if mat[_OWNER] != obj or not mat.node_tree:
                continue
            refs = obj.get(_REFERENCES + mat[_TOKEN], {})
            root = refs.get(_LIGHT_RIG)
            if not root or refs.get(_LIGHT) or scene.objects.get(root.name) != root:
                continue
            try:
                core = _core_node(mat.node_tree, mat[_TOKEN]).node_tree
            except FxUnsupported as exc:
                log.warning("Could not restore the sun on %s: %s", mat.name, exc)
                continue
            if core.get(_SCENE) != scene or core.get(_LIGHT) or core.get(_LIGHT_RIG) != root:
                continue
            lights = [child for child in root.children if child.type == 'LIGHT'
                      and scene.objects.get(child.name) == child]
            if len(lights) != 1:
                continue
            light = lights[0]
            bind_light(mat, core, light)
            restored.append((mat, core))
            group = obj.ninesync_mme_passes.get(core.get(SOURCE, ""))
            if group and mat.ninesync_mme_inherit and group.light is None:
                group["setting_light_default"] = True
                try:
                    group.light = light
                finally:
                    del group["setting_light_default"]
            if mat.get("ninesync_mme_has_light_selection") and mat.ninesync_mme_light_object is None:
                mat.ninesync_mme_light_object = light
        # Rebinding splits the shared RGB channels. Merge identical sources
        # again once every repaired slot has its final driver targets.
        if restored:
            restored.sort(key=lambda pair: pair[0].get("ninesync_fx_slot", -1))
            for mod in obj.modifiers:
                if mod.type == 'NODES' and mod.node_group and mod.node_group.get(VERTEX_OWNER) == obj:
                    shader = mod.node_group.get(interpolants.SHADER)
                    if shader:
                        motion_inputs.restore_light_colors(obj, shader)
                        motion_inputs.share_light_colors(obj, shader, (core for _, core in restored))


def _drivers(block):
    return block.animation_data.drivers if block.animation_data else ()


def _remap(block, mapping):
    for key, value in list(block.items()):
        if key.startswith("ninesync_") and isinstance(value, bpy.types.ID) and value in mapping:
            block[key] = mapping[value]
    if isinstance(block, bpy.types.NodeTree):
        for node in block.nodes:
            if node.type == 'GROUP' and node.node_tree in mapping:
                node.node_tree = mapping[node.node_tree]
            for key, value in list(node.items()):
                if key.startswith("ninesync_") and isinstance(value, bpy.types.ID) and value in mapping:
                    node[key] = mapping[value]
    for curve in _drivers(block):
        if isinstance(block, bpy.types.Object) and not curve.data_path.startswith('["nsfx_'):
            continue
        for var in curve.driver.variables:
            for target in var.targets:
                if target.id in mapping:
                    target.id = mapping[target.id]


def _copy_stage(scene, obj, owner, materials):
    """Duplicate private trees once per mesh. Keep library helpers shared."""
    from .targets import _core_node

    mapping = {owner: obj}
    trees = set()
    modifiers = []
    for mod in obj.modifiers:
        if mod.type != 'NODES' or not mod.node_group or mod.node_group.get(VERTEX_OWNER) != owner:
            continue
        modifiers.append(mod)
        root = mod.node_group
        trees.add(root)
        trees.update(t for t in (root.get(vertex_batch.ORIGINAL_STAGE), root.get(interpolants.SHADER)) if t)
        for wrapper in (root, root.get(vertex_batch.ORIGINAL_STAGE)):
            if wrapper:
                trees.update(n.node_tree for n in wrapper.nodes if n.get(VERTEX_NODE) and n.node_tree)

    for mat in materials:
        core = _core_node(mat.node_tree, mat[_TOKEN]).node_tree
        trees.add(core)
        if core.get(VERTEX_CORE):
            trees.add(core[VERTEX_CORE])
        if core.get(_SCENE):
            mapping[core[_SCENE]] = scene
        if core.get("ninesync_fx_camera") and scene.camera:
            mapping[core["ninesync_fx_camera"]] = scene.camera
        key = _REFERENCES + mat[_TOKEN]
        for name, src in owner.get(key, {}).items():
            dest = obj.get(key, {}).get(name)
            if src and dest and src != dest:
                mapping[src] = dest
    for src, dest in list(mapping.items()):
        if not isinstance(src, bpy.types.Object):
            continue
        if src.data and dest.data and src.data != dest.data:
            mapping[src.data] = dest.data
            if getattr(src.data, 'shape_keys', None) and dest.data.shape_keys:
                mapping[src.data.shape_keys] = dest.data.shape_keys
        if src.type == 'MESH' and dest.type == 'MESH':
            old, new = src.find_armature(), dest.find_armature()
            if old and new and old != new:
                mapping[old], mapping[old.data] = new, new.data
    # Render-size helpers have scene drivers. Static helpers can be reused.
    for tree in list(trees):
        trees.update(n.node_tree for n in tree.nodes if n.type == 'GROUP' and n.node_tree
                     and any(t.id in mapping for c in _drivers(n.node_tree)
                             for v in c.driver.variables for t in v.targets))
    copies = []
    try:
        for src in [*materials, *trees]:
            mapping[src] = src.copy()
            copies.append(mapping[src])
        for block in list(copies):
            _remap(block, mapping)
            if isinstance(block, bpy.types.Material):
                _remap(block.node_tree, mapping)
            # ID.copy() shares the action, including artist-keyed wrapper nodes.
            for animated in (block, getattr(block, "node_tree", None)):
                animation = animated.animation_data if animated else None
                if animation and animation.action:
                    action = animation.action
                    if action not in mapping:
                        mapping[action] = action.copy()
                        copies.append(mapping[action])
                    animation.action = mapping[action]
    except Exception:
        bpy.data.batch_remove(copies)
        raise
    _remap(obj, mapping)
    for mod in modifiers:
        mod.node_group = mapping[mod.node_group]
    for slot in obj.material_slots:
        if slot.link == 'OBJECT' and slot.material in materials:
            slot.material = mapping[slot.material]
    saved = obj.get(material_fallback._STATE)
    if saved:
        for key, mat in list(saved.items()):
            if mat in materials:
                saved[key] = mapping[mat]
        # DATA-linked slots still hold a hidden object override.
        sources = {mat.get("ninesync_fx_original") for mat in materials}
        for slot in obj.material_slots:
            if slot.link == 'DATA' and slot.material in sources:
                slot.link = 'OBJECT'
                if slot.material in materials:
                    slot.material = mapping[slot.material]
                slot.link = 'DATA'
    obj.update_tag(refresh={'DATA'})


def _materials(obj):
    mats = {s.material for s in obj.material_slots if s.link == 'OBJECT' and s.material}
    mats.update(obj.get(material_fallback._STATE, {}).values())
    return {m for m in mats if m and m.get(_TOKEN) and m.get(_OWNER)}


def ensure_owner(scene, obj):
    # Same-scene duplicates and separated meshes still require an explicit
    # decision. A full scene copy has its own mesh and a disjoint object set.
    materials = _materials(obj)
    owners = {mat[_OWNER] for mat in materials}
    if len(owners) != 1 or obj in owners:
        return
    owner = owners.pop()
    if owner.data == obj.data or owner.name in scene.objects:
        return
    source_scenes = owner.users_scene
    if source_scenes and set(source_scenes).isdisjoint(obj.users_scene):
        _copy_stage(scene, obj, owner, materials)


def _camera_drivers(block, shared):
    for curve in _drivers(block):
        if isinstance(block, bpy.types.Object) and not curve.data_path.startswith('["nsfx_'):
            continue
        for var in curve.driver.variables:
            target = var.targets[0]
            if not target.data_path.startswith("camera.matrix_world["):
                continue
            if var.type == 'SINGLE_PROP' and target.id_type == 'SCENE':
                if shared:
                    path = target.data_path
                    target.id = None
                    var.type = 'CONTEXT_PROP'
                    target = var.targets[0]
                    target.context_property = 'ACTIVE_SCENE'
                    target.data_path = path
            elif var.type != 'CONTEXT_PROP':
                continue
            if not target.use_fallback_value:
                target.use_fallback_value = True
            if not curve.driver.is_valid:
                curve.driver.expression = curve.driver.expression


def _legacy_point_sphere(mat, core):
    # Older graphs stored only the sampler roles. If the sphere and base
    # use the same image the compiler exposes both reads on the base port.
    source = mat.get("ninesync_fx_original")
    sphere = source.node_tree.nodes.get("mmd_sphere_tex") if source and source.node_tree else None
    image = getattr(sphere, "image", None)
    if not image:
        return False
    alias = core.get("ninesync_fx_image") == image
    return any(n.get("interpolation") == "Closest" and n.type != "GROUP" and
               (n.get(material_layout.ROLE) == "Sphere" or alias and n.get(material_layout.ROLE) == "Base")
               for n in core.nodes)


def refresh_object(scene, obj, *, migrate=False):
    from .targets import _core_node

    if len(bpy.data.scenes) > 1:
        ensure_owner(scene, obj)
    mats = [m for m in _materials(obj) if m[_OWNER] == obj]
    if not mats:
        return
    shared = len(bpy.data.scenes) > 1 and len(obj.users_scene) > 1
    trees = set()
    for mat in mats:
        if not mat.node_tree:
            continue
        core = _core_node(mat.node_tree, mat[_TOKEN]).node_tree
        if not core.get(LIVE_LIGHT):
            continue
        trees.add(core)
        if core.get(VERTEX_CORE):
            trees.add(core[VERTEX_CORE])
        light = core.get(_LIGHT)
        bound = core.get(_SCENE)
        if not bound or obj.name not in bound.objects:
            core[_SCENE] = bound = scene
        removed = (_ROTATION in core if light is None else bound.objects.get(light.name) != light)
        if removed:
            bind_light(mat, core, None, deleted=light is None)
            if mat.get("ninesync_mme_local_light") == light and "ninesync_mme_local_light" in mat:
                del mat["ninesync_mme_local_light"]
            if light and mat.ninesync_mme_light_object == light:
                mat.ninesync_mme_light_object = None
            for group in list(obj.ninesync_mme_passes):
                if light and group.light == light:
                    group.light = None
        if migrate:
            if _POINT_SPHERE not in core:
                core[_POINT_SPHERE] = _legacy_point_sphere(mat, core)
                # Pre-migration color drivers pointed directly to a Light ID.
                if light and not removed and light.type == 'LIGHT':
                    bind_light(mat, core, light)
            remember_inputs(obj, mat, core)
    if shared or migrate:
        for mod in obj.modifiers:
            if mod.type == 'NODES' and mod.node_group and mod.node_group.get(VERTEX_OWNER) == obj:
                if (migrate and mod.node_group.get(interpolants.SHADER)
                        and any(t.get(_POINT_SPHERE) for t in trees)):
                    vertex_batch.restore(mod)
                    vertex_batch.refresh(obj)
                trees.update(n.node_tree for n in mod.node_group.nodes if n.get(VERTEX_NODE) and n.node_tree)
        for block in [obj, *trees]:
            _camera_drivers(block, shared)


def refresh_scene(scene, *, migrate=False):
    for obj in scene.objects:
        if obj.type != 'MESH' or obj.library or obj.override_library or not obj.material_slots:
            continue
        try:
            refresh_object(scene, obj, migrate=migrate)
        except (FxUnsupported, RuntimeError, ValueError, KeyError, TypeError) as exc:
            log.warning("Could not update FX bindings on %s: %s", obj.name, exc)
