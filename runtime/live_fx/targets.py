"""Apply, update and remove FX on an existing Blender mesh."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
from math import isfinite
from uuid import uuid4

import bpy

from ...common.digest import digest
from ...common.log import log
from ...fx.errors import FxUnsupported
from ...nodes.core_library import group_batch
from ...nodes.material_compile import mme_tree_signature
from ...nodes.library_store import mme_group_closure
from .analysis import DEFORM, MATERIAL, analyze, transparent_pass
from .compiler import (
    DEFAULT_LIGHT_DIRECTION, LIGHT_ATTRIBUTES, LIGHT_INPUTS, LIGHT_VECTOR, MANUAL_LIGHT,
    bind_light_attribute, light_inputs,
    compile_core, has_sphere_map, is_mmd_material, remove_light_attribute, validate_base_image,
)
from .controllers import (
    accessory_attributes, bind_accessory_attributes, binding_diagnostics, remove_accessory_attributes,
    retarget as retarget_core, saved_bindings,
)
from .images import batch_signatures, discard_unused, views_current
from .material_morphs import signature as morph_signature, diagnostics as morph_diagnostics
from .material_templates import MaterialTemplate, template_inputs
from . import material_fallback, material_layout, material_scenes
from .pixel_groups import share as share_pixel_math
from .sampling import sampler_templates
from .vertex_batch import ORIGINAL_STAGE, edits, prepare_edit, refresh, sync_layout
from .node_library import discard_groups, owned_children
from .scene_inputs import LIGHT_AUTO, LIGHT_TRANSFORM, light_uses_rotation, light_world_direction
from .vertex import (
    VERTEX_CORE, VERTEX_NAMESPACE, VERTEX_NODE, stage as vertex_stage, locate as vertex_node,
    install as install_vertex, uninstall as uninstall_vertex, uninstall_slots, slot_label, slot_selector,
)


OWNER = "ninesync_fx_owner"
TOKEN = "ninesync_fx_token"
ORIGINAL = "ninesync_fx_original"
CORE_NODE = "ninesync_fx_core_node"
STAGE_NODE = "ninesync_fx_edit_node"
SOURCE = "ninesync_fx_source"
SIGNATURE = "ninesync_fx_signature"
PROFILE = 39
AUTO = "AUTO"


@dataclass(frozen=True)
class Result:
    destination: object
    core: object
    status: str
    warnings: tuple
    rebuilt: bool


def _require_model(obj, scene):
    if obj is None or obj.type != "MESH" or obj.library or obj.override_library or obj.mode != "OBJECT":
        raise FxUnsupported("Select a local editable mesh in Object mode.")
    if scene.objects.get(obj.name) != obj:
        raise FxUnsupported("The destination mesh is outside the chosen scene.")


def _slot(obj, index):
    if not isinstance(index, int) or not 0 <= index < len(obj.material_slots):
        raise FxUnsupported("Choose one existing material slot by index.")
    return obj.material_slots[index]


def _deformer(obj):
    found = [mod for mod in obj.modifiers if mod.type == "NODES" and mod.node_group
             and mod.node_group.get(TOKEN)]
    if any(mod.node_group.get(OWNER) != obj for mod in found):
        raise FxUnsupported("The FX modifier belongs to a different object.")
    if len(found) > 1:
        raise FxUnsupported("Multiple copies of the owned modifier exist. Keep one before updating it.")
    return found[0] if found else None


def _core_node(tree, token):
    found = [node for node in tree.nodes if node.get(CORE_NODE) == token]
    if len(found) != 1 or not found[0].node_tree or found[0].node_tree.get(TOKEN) != token:
        raise FxUnsupported("The generated core connection is missing or has been duplicated.")
    return found[0]


def _socket_fields(tree, *, legacy_material=False):
    return tuple((item.in_out, item.name, item.socket_type) for item in tree.interface.items_tree
                 if item.item_type == "SOCKET" and item.socket_type != "NodeSocketClosure" and not (
                     legacy_material and item.in_out == "OUTPUT" and item.name == "Scene Lighting Surface"
                     and item.socket_type == "NodeSocketShader"))


def _swap_core(wrapper, node, new, *, legacy_material=False):
    old = node.node_tree
    if _socket_fields(old, legacy_material=legacy_material) != _socket_fields(new):
        raise FxUnsupported("The FX input/output interface changed. The existing effect was kept.")
    defaults = {s.name: s.default_value for s in node.inputs if s.type == "VALUE"}
    incoming = [(link.from_socket, link.to_socket.name) for link in wrapper.links
                if link.to_node == node]
    outgoing = [(link.from_socket.name, link.to_socket) for link in wrapper.links if link.from_node == node]

    def install(group):
        node.node_tree = group
        for name, value in defaults.items():
            node.inputs[name].default_value = value
        for source, name in incoming:
            if name in node.inputs and not any(link.from_socket == source for link in node.inputs[name].links):
                wrapper.links.new(source, node.inputs[name])
        for name, dest in outgoing:
            if name in node.outputs and not any(link.to_socket == dest for link in node.outputs[name].links):
                wrapper.links.new(node.outputs[name], dest)

    try:
        install(new)
    except (RuntimeError, KeyError, TypeError):
        install(old)
        raise
    _free(bpy.data.node_groups, old)


def _free(collection, block):
    if block and not block.users:
        groups = owned_children(block) if collection == bpy.data.node_groups else ()
        collection.remove(block)
        discard_groups(groups)
        discard_unused()


def _upstream(socket):
    """Follow only direct, enabled links and reroutes."""
    seen = set()
    while socket and socket not in seen:
        seen.add(socket)
        links = socket.links
        if len(links) != 1 or not links[0].is_valid or links[0].is_muted:
            return None
        source = links[0].from_socket
        node = source.node
        if node.mute:
            return None
        if node.type != "REROUTE":
            return source
        socket = node.inputs[0]
    return None


def _surface_image(output):
    surface = _upstream(output.inputs.get("Surface"))
    if not surface:
        return None
    shader = surface.node
    port = {"BSDF_PRINCIPLED": "Base Color", "BSDF_DIFFUSE": "Color", "EMISSION": "Color"}.get(shader.type)
    color = _upstream(shader.inputs.get(port)) if port else None
    if (color and color.node.type == "TEX_IMAGE" and color.identifier == "Color"
            and color.node.name not in {"mmd_toon_tex", "mmd_sphere_tex"}):
        return color.node.image
    return None


def _source_image(material, explicit):
    if explicit is not None:
        return explicit
    if not material.node_tree:
        return None
    tree = material.node_tree
    base = tree.nodes.get("mmd_base_tex")
    if base and base.type == "TEX_IMAGE":
        return base.image
    # An isolated image may be a mask, normal map or unused artist reference.
    # The generated surface is shared, so renderer-specific outputs must agree.
    outputs = {tree.get_output_node(target) for target in ("ALL", "EEVEE", "CYCLES")}
    images = {_surface_image(output) for output in outputs if output}
    return next(iter(images)) if len(images) == 1 else None


def _reconcile_slot(obj, material, index):
    if material.get(OWNER) != obj:
        raise FxUnsupported("The selected override belongs to a different object.")
    if material.users - int(material.use_fake_user) > 1:
        if sum(slot.material == material for slot in obj.material_slots) > 1:
            raise FxUnsupported("The same FX override appears in multiple material slots.")
        raise FxUnsupported("The FX output is shared. Make its destination independent before updating.")
    if material.get("ninesync_fx_slot") == index:
        return
    token = material[TOKEN]
    if not material.node_tree:
        raise FxUnsupported("The generated material node tree is missing.")
    core = _core_node(material.node_tree, token).node_tree
    vertex = core.get(VERTEX_CORE)
    if vertex:
        wrapper, node = vertex_node(obj, token)
        if node.node_tree != vertex or vertex.get(TOKEN) != token:
            raise FxUnsupported("The material's vertex core connection changed.")
        if core.users > 1 or vertex.users > 2:
            raise FxUnsupported("The material's generated core is shared.")
        selector = slot_selector(vertex)
        if selector is None:
            raise FxUnsupported("The generated material index comparison is missing or modified.")
        selector.inputs[1].default_value = index
        vertex["ninesync_fx_slot"] = index
        node.label = slot_label(vertex)
        vertex.update_tag()
        wrapper.update_tag()
    material["ninesync_fx_slot"] = index
    material.update_tag()
    obj.update_tag(refresh={"DATA"})


_slot_warnings = {}


def reconcile_slots(objects, *, render=False):
    """Repair moved overrides without recompiling or replacing user shader nodes."""
    for obj in objects:
        if obj.type != "MESH" or obj.library or obj.override_library or obj.mode != "OBJECT":
            continue
        if material_fallback.sync(obj, render=render):
            continue
        warnings = set()
        try:
            # The render callback only repairs slot bindings and visibility.
            changed = not render and (sync_layout(obj) or obj.session_uid in _slot_warnings)
        except FxUnsupported as error:
            log.warning("Cannot restore FX on %s: %s", obj.name, error)
            continue
        for index, slot in enumerate(obj.material_slots):
            material = slot.material
            if not material or not material.get(TOKEN):
                continue
            try:
                _reconcile_slot(obj, material, index)
            except FxUnsupported as error:
                warning = (material.name, str(error))
                if warning not in warnings and warning not in _slot_warnings.get(obj.session_uid, ()):
                    log.warning("Cannot reconcile FX on %s / %s: %s", obj.name, *warning)
                warnings.add(warning)
        if warnings:
            _slot_warnings[obj.session_uid] = warnings
        else:
            _slot_warnings.pop(obj.session_uid, None)
            if changed:
                refresh(obj)


def _material_token(obj, slot):
    # A moved or temporarily detached material can still own its old slot ID.
    occupied = {m.get(TOKEN) for m in bpy.data.materials if m.get(OWNER) == obj}
    modifier = vertex_stage(obj)
    if modifier:
        root = modifier.node_group
        occupied.update(n.get(VERTEX_NODE) for n in root.get(ORIGINAL_STAGE, root).nodes)
    index = 0
    while True:
        token = digest(("material", obj.name_full, slot, index))
        if (token not in occupied and "nsfx_light_" + token not in obj
                and "nsfx_light_color_" + token not in obj):
            return token
        index += 1


def _validate_material(obj, slot, index):
    material = slot.material
    if material is None:
        raise FxUnsupported("The selected slot has no source material.")
    if not material.get(TOKEN):
        return material, None
    _reconcile_slot(obj, material, index)
    original = material.get(ORIGINAL)
    if original is None:
        raise FxUnsupported("The override's original material is unavailable.")
    return original, material


def _current(obj, target, slot):
    if target == MATERIAL:
        material = _slot(obj, slot).material
        if not material or not material.get(TOKEN) or material.get(OWNER) != obj:
            raise FxUnsupported("The selected slot has no FX material override.")
        return material, material.node_tree, material[TOKEN]
    if target == DEFORM:
        mod = _deformer(obj)
        if mod is None:
            raise FxUnsupported("The object has no FX deformer.")
        return mod, mod.node_group, mod.node_group[TOKEN]
    raise FxUnsupported(f"Unknown target {target!r}.")


def _new_material(obj, slot, index, original, core, token, result):
    link = slot.link
    try:
        result.diffuse_color = original.diffuse_color
        result.surface_render_method = "DITHERED"
        result[OWNER], result[TOKEN], result[ORIGINAL] = obj, token, original
        result["ninesync_fx_slot"] = index
        result["ninesync_fx_original_link"] = link
        tree = result.node_tree
        tree.nodes.clear()
        node = tree.nodes.new("ShaderNodeGroup")
        node.label = "Generated FX shader"
        node[CORE_NODE] = token
        node.node_tree = core
        output = tree.nodes.new("ShaderNodeOutputMaterial")
        output.location.x = 290
        tree.links.new(node.outputs["Surface"], output.inputs["Surface"])
        slot.link = "OBJECT"
        slot.material = result
    except Exception:
        if slot.link == "OBJECT" and link == "DATA":
            slot.material = None
            slot.link = "DATA"
        if slot.material != original and link == "OBJECT":
            slot.material = original
        raise
    return result


def _socket(tree, name, direction, socket_type):
    return tree.interface.new_socket(name, in_out=direction, socket_type=socket_type)


def _new_deformer(obj, core, token, modifier_index):
    wrapper = bpy.data.node_groups.new("MME FX Deformer", "GeometryNodeTree")
    stage, mod = None, None
    try:
        wrapper[OWNER], wrapper[TOKEN] = obj, token
        for io, name, kind in sorted(_socket_fields(core), key=lambda port: port[1] != "Geometry"):
            item = _socket(wrapper, name, io, kind)
            source = next(s for s in core.interface.items_tree if s.in_out == io and s.name == name)
            if kind == "NodeSocketFloat":
                item.default_value = source.default_value
                item.description = source.description
                item.force_non_field = True
        stage = bpy.data.node_groups.new("Edit Deformation", "GeometryNodeTree")
        stage[TOKEN] = token
        _socket(stage, "Geometry", "INPUT", "NodeSocketGeometry")
        _socket(stage, "Geometry", "OUTPUT", "NodeSocketGeometry")
        stage_in = stage.nodes.new("NodeGroupInput")
        stage_out = stage.nodes.new("NodeGroupOutput")
        stage_out.location.x = 240
        stage.links.new(stage_in.outputs["Geometry"], stage_out.inputs["Geometry"])
        stage["ninesync_fx_initial_stage"] = mme_tree_signature(stage)

        group_in = wrapper.nodes.new("NodeGroupInput")
        group_in.location.x = -300
        node = wrapper.nodes.new("GeometryNodeGroup")
        node[CORE_NODE] = token
        node.label = "Generated FX deformation"
        node.node_tree = core
        edit = wrapper.nodes.new("GeometryNodeGroup")
        edit[STAGE_NODE] = token
        edit.node_tree = stage
        edit.location.x = 230
        group_out = wrapper.nodes.new("NodeGroupOutput")
        group_out.location.x = 470
        for port in core.interface.items_tree:
            if port.in_out == "INPUT":
                wrapper.links.new(group_in.outputs[port.name], node.inputs[port.name])
        wrapper.links.new(node.outputs["Geometry"], edit.inputs["Geometry"])
        wrapper.links.new(edit.outputs["Geometry"], group_out.inputs["Geometry"])
        mod = obj.modifiers.new("MME FX Deformation", "NODES")
        mod.node_group = wrapper
        if modifier_index is not None:
            obj.modifiers.move(len(obj.modifiers) - 1, modifier_index)
    except Exception:
        if mod is not None:
            obj.modifiers.remove(mod)
        _free(bpy.data.node_groups, wrapper)
        _free(bpy.data.node_groups, stage)
        raise
    return mod


@contextmanager
def material_batch():
    """Retain temporary math helpers until all slots have finished compiling."""
    prior_groups = set(bpy.data.node_groups)
    token = batch_signatures.set({})
    sampler_token = sampler_templates.set({})
    templates = {}
    try:
        with edits():
            yield templates
    finally:
        templates.clear()
        sampler_templates.reset(sampler_token)
        batch_signatures.reset(token)
        discard_groups(set(bpy.data.node_groups) - prior_groups)
        discard_unused()


def _deformation_source(obj, image):
    original = None
    used_slots = {polygon.material_index for polygon in obj.data.polygons}
    sources = {obj.material_slots[index].material for index in used_slots
               if index < len(obj.material_slots) and obj.material_slots[index].material}
    sources = {material.get(ORIGINAL, material) for material in sources}
    if len(sources) == 1:
        original = next(iter(sources))
        image = _source_image(original, image)
    return original, image


def deformation_requires_sun(path, meshes, scene, units):
    from .compiler import deformation_uses_sun

    for mesh in meshes:
        material, image = _deformation_source(mesh, None)
        flags = None if material is None else {
            "UseTexture": image is not None, "UseSphereMap": has_sphere_map(material),
            "UseToon": is_mmd_material(material)}
        facts = analyze(path, material_flags=flags, destination=DEFORM)
        if deformation_uses_sun(facts, mesh, scene, material, image, units):
            return True
    return False


@edits()
@group_batch()
def apply(obj, path, target, *, scene=None, slot=0, bindings=None, units=1.0, image=None, light=None,
          modifier_index=None, force_rebuild=False, interpolate_vertices=None, pass_type=None, pass_context=None,
          templates=None, toon_fallback=None):
    """Apply one target. Material slots and optional modifier positions are zero-based."""
    scene = scene if scene is not None else bpy.context.scene
    if target == AUTO:
        target = MATERIAL
    _require_model(obj, scene)
    if pass_context:
        pass_context.validate(scene)
        if pass_context.screen:
            if target != MATERIAL:
                raise FxUnsupported("A screen pass requires a material destination on the renderer quad.")
            interpolate_vertices = False
    if not isfinite(units) or units <= 0.0:
        raise FxUnsupported("Blender units per MMD unit must be positive and finite.")
    if light is not None and (light == obj or scene.objects.get(light.name) != light):
        raise FxUnsupported("The light direction source must be another object in the destination scene.")

    original = selected_slot = existing = wrapper = None
    explicit_image = image
    if target == MATERIAL:
        if len(bpy.data.scenes) > 1:
            material_scenes.ensure_owner(scene, obj)
        selected_slot = _slot(obj, slot)
        prepare_edit(obj)
        original, existing = _validate_material(obj, selected_slot, slot)
        wrapper = existing.node_tree if existing else None
        image = _source_image(original, image)
    elif target == DEFORM:
        original, image = _deformation_source(obj, image)
        existing = _deformer(obj)
        wrapper = existing.node_group if existing else None
        if existing and modifier_index is not None and obj.modifiers.find(existing.name) != modifier_index:
            raise FxUnsupported("Move an existing FX modifier explicitly in the modifier stack.")
        if modifier_index is not None and not 0 <= modifier_index <= len(obj.modifiers):
            raise FxUnsupported("Modifier position is outside the stack.")
        vertex_modifier = vertex_stage(obj)
        if vertex_modifier and modifier_index is not None and modifier_index > obj.modifiers.find(vertex_modifier.name):
            raise FxUnsupported("Place deformation before the material vertex-input stage.")
    else:
        raise FxUnsupported(f"Unknown target {target!r}.")

    flags = None
    sphere_mode = 0
    if original is not None:
        mmd = getattr(original, "mmd_material", None)
        sphere_mode = int(mmd.sphere_texture_type) if mmd else 0
        flags = {"UseTexture": image is not None,
                 "UseSphereMap": has_sphere_map(original),
                 "UseToon": is_mmd_material(original)}
    facts = analyze(path, slot if target == MATERIAL else 0, material_flags=flags,
                    pass_type=pass_type, pass_context=pass_context, destination=target,
                    mmd_camera=target == MATERIAL and is_mmd_material(original))
    if target == DEFORM:
        for material_slot in obj.material_slots:
            material = material_slot.material
            if not material or not material.get(TOKEN) or material.get(OWNER) != obj:
                continue
            shader = _core_node(material.node_tree, material[TOKEN]).node_tree
            vertex = shader.get(VERTEX_CORE)
            if (vertex and (vertex.get("ninesync_fx_vertex_deforms") or vertex.get("ninesync_fx_instance_loops"))
                    and shader.get(SOURCE) == str(facts.path)):
                raise FxUnsupported("The same FX already supplies material vertex deformation. Remove that copy before adding standalone deformation.")
    if target not in facts.targets:
        reason = " ".join(facts.problems) or (
            "No whole-mesh object VS with a recoverable or annotated local position." if target == DEFORM
            else "No single supported object pixel shader.")
        raise FxUnsupported(reason)
    owner = existing if target == MATERIAL else wrapper
    token = owner[TOKEN] if owner else (_material_token(obj, slot) if target == MATERIAL else uuid4().hex)
    node = _core_node(wrapper, token) if existing else None
    old = node.node_tree if node else None
    if target == MATERIAL and (toon_fallback or (old and "ninesync_fx_toon_fallback" in old)):
        from .compiler import material_toon_image
        if material_toon_image(original):
            toon_fallback = None
        elif toon_fallback is None and old and old.get(SOURCE) == str(facts.path):
            toon_fallback = old.get("ninesync_fx_toon_fallback")
    old_vertex = old.get(VERTEX_CORE) if old else None
    old_attributes = {old[name] for name in LIGHT_ATTRIBUTES if name in old} if old else set()
    old_light = old.get("ninesync_fx_light") if old else None
    old_controls = accessory_attributes(old) if old and target == MATERIAL else set()
    new_controls = set()
    bound_attributes = set()
    vertex_wrapper = vertex_group_node = None
    if old_vertex:
        vertex_wrapper, vertex_group_node = vertex_node(obj, token)
        if vertex_group_node.node_tree != old_vertex:
            raise FxUnsupported("The material's vertex core connection changed.")
        if old_vertex.users > 2:
            raise FxUnsupported("The material's vertex core is shared. Make it independent before updating.")
        stage = vertex_stage(obj)
        if obj.modifiers.find(stage.name) != len(obj.modifiers) - 1:
            raise FxUnsupported("Place the material vertex-input stage after the model's other modifiers.")
    if existing and target == DEFORM and wrapper.users > 1:
        raise FxUnsupported("The FX output is shared. Make its destination independent before updating.")
    used_bindings = saved_bindings(old) if old else {}
    if old_vertex:
        used_bindings.update(saved_bindings(old_vertex))
    if old:
        for name in json.loads(old.get("ninesync_fx_pass_binding_names", "[]")):
            used_bindings.pop(name, None)
    if bindings:
        used_bindings.update(bindings)
    if pass_context:
        for name, mapped in pass_context.bindings.items():
            if bindings and name in bindings and bindings[name] != mapped:
                raise FxUnsupported(f"Controller {name!r} conflicts with the specialist's pass mapping.")
            used_bindings[name] = mapped
    colors = obj.data.color_attributes.active_color
    source_images = []
    if original and original.node_tree:
        for texture in original.node_tree.nodes:
            if texture.type == "TEX_IMAGE" and texture.image:
                source_images.append((texture.name, texture.image, tuple(texture.image.size),
                                      texture.image.colorspace_settings.name))
    if toon_fallback:
        validate_base_image(toon_fallback)
        source_images.append(("toon fallback", toon_fallback, tuple(toon_fallback.size),
                              toon_fallback.colorspace_settings.name))
    interpolation = target == MATERIAL and (is_mmd_material(original) if interpolate_vertices is None else interpolate_vertices)
    if facts.loops and target == MATERIAL and not interpolation:
        raise FxUnsupported("Material instance loops require the vertex interpolation stage.")
    morphs = morph_signature(obj, original)
    # Mesh-only downstream modifiers need realized vertices.
    allow_instances = (target == DEFORM and len(facts.loops) == 1
                       and len(obj.data.vertices) * facts.loops[0][1] >= 1_000_000
                       and not vertex_modifier and modifier_index in (None, len(obj.modifiers))
                       and (existing is None or existing == obj.modifiers[-1]))
    profile = (PROFILE, "rigid-instances-v2") if allow_instances else PROFILE
    signature = digest([profile, bpy.app.version, scene.camera.data.type if scene.camera else None,
                        facts.signature, facts.technique.name, pass_type, flags, sphere_mode, source_images,
                        pass_context.signature if pass_context else None,
                        morphs, interpolation, tuple(image.size) if image else (),
                        target, slot if target == MATERIAL else 0,
                        units, tuple(layer.name for layer in obj.data.uv_layers), colors.name if colors else ""])
    if old and old.get(SIGNATURE) == signature and not force_rebuild and not bindings:
        messages = binding_diagnostics(old, scene, include_stored=False, obj=obj)
        if old_vertex:
            messages += binding_diagnostics(old_vertex, scene, include_stored=False)
        if (old.get("ninesync_fx_scene") == scene
                and old.get("ninesync_fx_image") == image
                and old.get("ninesync_fx_light") == light
                and old.get("ninesync_fx_camera") == scene.camera and not messages
                and views_current([old] + ([old_vertex] if old_vertex else []), scene,
                                  samplers=wrapper if target == MATERIAL else None)):
            if old.get("ninesync_fx_samples_base"):
                validate_base_image(image)
            warnings = tuple(filter(None, old.get("ninesync_fx_warnings", "").splitlines()))
            return Result(existing, old, "PARTIAL" if warnings else "SUPPORTED", warnings, False)

    template = template_key = None
    if (templates is not None and batch_signatures.get() is not None and interpolation
            and not existing and not force_rebuild
            and not explicit_image and not used_bindings and not pass_context and not facts.controller_refs
            and not facts.loops and flags["UseToon"] and original.node_tree
            and morphs == digest([])):
        template_key, images = template_inputs(facts, obj, scene, light, units, flags, sphere_mode, original, image,
                                               toon_fallback=toon_fallback)
        template = templates.get(template_key)
        if template and template.sampler:
            sampler = template.buffer_for(facts, scene, image)
            if sampler is None:
                template = None

    kind = "ShaderNodeTree" if target == MATERIAL else "GeometryNodeTree"
    prior_groups = set(bpy.data.node_groups) if batch_signatures.get() is None else None
    core = template.core.copy() if template else bpy.data.node_groups.new(f"MME FX Core | {facts.path.stem}", kind)
    core[TOKEN] = token
    vertex = None
    light_material = existing if target == MATERIAL else None
    new_material = None
    added_light_controls = False
    inserted = swapped = False
    try:
        if target == MATERIAL:
            if light_material is None:
                new_material = light_material = bpy.data.materials.new(f"{original.name} | MME FX")
            if LIGHT_VECTOR not in light_material:
                ray = light_world_direction(light) if light else None
                direction = tuple(ray.normalized()) if ray is not None and ray.length_squared else DEFAULT_LIGHT_DIRECTION
                light_material[LIGHT_VECTOR] = direction
                light_material.id_properties_ui(LIGHT_VECTOR).update(
                    description="Direction the light travels, in Blender world axes")
                light_material[MANUAL_LIGHT] = False
                added_light_controls = True
        if interpolation:
            vertex = (template.core[VERTEX_CORE].copy() if template else
                      bpy.data.node_groups.new(f"MME FX Vertices | {facts.path.stem}", "GeometryNodeTree"))
            vertex[TOKEN] = token
            vertex["ninesync_fx_slot"] = slot
            stage = vertex_stage(obj)
            if stage and obj.modifiers.find(stage.name) != len(obj.modifiers) - 1:
                raise FxUnsupported("Place the material vertex-input stage after the model's other modifiers.")
            vertex[VERTEX_NAMESPACE] = stage.node_group[VERTEX_NAMESPACE] if stage else token
        if template:
            if template.sampler:
                core.nodes[template.sampler].node_tree = sampler
            warnings = template.bind(core, vertex, original, light_material, images, slot)
        else:
            warnings = compile_core(core, target, facts, obj, scene, original, image, used_bindings, units, light,
                                    vertex_tree=vertex, attribute_prefix="nsfx_" + vertex[VERTEX_NAMESPACE] + "_" if vertex else None,
                                    vertex_slot=slot, pass_context=pass_context, light_material=light_material,
                                    toon_fallback=toon_fallback, allow_instances=allow_instances)
            if toon_fallback:
                core["ninesync_fx_toon_fallback"] = toon_fallback
        if (vertex and not vertex.get("ninesync_fx_vertex_attributes")
                and not vertex.get("ninesync_fx_vertex_deforms") and not vertex.get("ninesync_fx_instance_loops")):
            _free(bpy.data.node_groups, vertex)
            vertex = None
        if vertex and (vertex.get("ninesync_fx_vertex_deforms") or vertex.get("ninesync_fx_instance_loops")):
            deformer = _deformer(obj)
            if deformer and _core_node(deformer.node_group, deformer.node_group[TOKEN]).node_tree.get(SOURCE) == str(facts.path):
                raise FxUnsupported("The same FX already supplies standalone deformation. Remove that copy before applying the full material FX.")
        if old and _socket_fields(old, legacy_material=target == MATERIAL) != _socket_fields(core):
            raise FxUnsupported("The FX input/output interface changed. The existing effect was kept.")
        if old_vertex and vertex and _socket_fields(old_vertex) != _socket_fields(vertex):
            raise FxUnsupported("The FX vertex interface changed. The existing effect was kept.")
        if vertex:
            core[VERTEX_CORE] = vertex
            vertex[SOURCE], vertex[SIGNATURE] = str(facts.path), signature
        core[SOURCE], core[SIGNATURE] = str(facts.path), signature
        core["ninesync_fx_scene"] = scene
        core["ninesync_fx_technique"] = facts.technique.name
        core["ninesync_fx_pass"] = pass_type or "auto"
        if target == MATERIAL:
            core["ninesync_fx_units"] = units
            core["ninesync_fx_live_light"] = True
            if "ninesync_fx_point_sphere" not in core:
                core["ninesync_fx_point_sphere"] = False
            if explicit_image:
                core["ninesync_fx_explicit_image"] = explicit_image
        if scene.camera:
            core["ninesync_fx_camera"] = scene.camera
        if image:
            core["ninesync_fx_image"] = image
            core["ninesync_fx_samples_base"] = any(
                (n.type == "TEX_IMAGE" and n.image == image) or
                (n.bl_idname == "GeometryNodeImageTexture" and n.inputs["Image"].default_value == image)
                for tree in mme_group_closure([core] + ([vertex] if vertex else [])) for n in tree.nodes)
        if light:
            core["ninesync_fx_light"] = light
            mode = light_material.get(LIGHT_TRANSFORM, LIGHT_AUTO) if light_material else LIGHT_AUTO
            core["ninesync_fx_uses_light_rotation"] = light_uses_rotation(light, mode)
        core["ninesync_fx_warnings"] = "\n".join(warnings)
        for attribute in LIGHT_ATTRIBUTES:
            if attribute in core:
                key = core[attribute]
                if any(getattr(n, "attribute_name", None) == key for n in core.nodes):
                    bound_attributes.add(key)
                    bind_light_attribute(obj, key, light_material, light)
                else:
                    del core[attribute]
        if target == MATERIAL:
            if not pass_context:
                bind_accessory_attributes(obj, core, scene, new_controls)
            samplers = material_layout.prepare(core, original, image)
            if not template:
                core[LIGHT_INPUTS] = " ".join(sorted(light_inputs(core, vertex)))
                share_pixel_math(core)
            material_layout.layout(core)
        if vertex:
            if old_vertex:
                _swap_core(vertex_wrapper, vertex_group_node, vertex)
                swapped = True
            else:
                install_vertex(obj, vertex, token)
                inserted = True
        if old:
            _swap_core(wrapper, node, core, legacy_material=target == MATERIAL)
            if target == MATERIAL:
                # Drop the retired EEVEE output from materials built by an older version.
                for output in list(wrapper.nodes):
                    if output.bl_idname == "ShaderNodeOutputMaterial" and output.get("ninesync_fx_scene_lighting_output"):
                        wrapper.nodes.remove(output)
                if "ninesync_fx_use_scene_lighting" in existing:
                    del existing["ninesync_fx_use_scene_lighting"]
        elif target == MATERIAL:
            existing = _new_material(obj, selected_slot, slot, original, core, token, new_material)
        else:
            existing = _new_deformer(obj, core, token, modifier_index)
            stage = vertex_stage(obj)
            if stage and modifier_index is None:
                obj.modifiers.move(obj.modifiers.find(existing.name), obj.modifiers.find(stage.name))
        if target == MATERIAL:
            tree = existing.node_tree
            material_layout.attach(tree, _core_node(tree, token), samplers)
            if transparent_pass(facts.shader_pass.states) and not (pass_context and pass_context.screen):
                if "ninesync_fx_prior_blend" not in existing:
                    existing["ninesync_fx_prior_blend"] = existing.surface_render_method
                existing.surface_render_method = "BLENDED"
            elif "ninesync_fx_prior_blend" in existing:
                existing.surface_render_method = existing["ninesync_fx_prior_blend"]
                del existing["ninesync_fx_prior_blend"]
            cull = facts.shader_pass.states.get("cullmode")
            if cull is not None:
                existing.use_backface_culling = str(cull).strip().lower() in ("ccw", "3")
                existing["ninesync_fx_cull_override"] = True
            elif existing.get("ninesync_fx_cull_override") or existing.get("ninesync_fx_two_sided"):
                existing.use_backface_culling = original.use_backface_culling
                if "ninesync_fx_cull_override" in existing:
                    del existing["ninesync_fx_cull_override"]
            if "ninesync_fx_two_sided" in existing:
                del existing["ninesync_fx_two_sided"]
        if old_vertex and not vertex:
            uninstall_vertex(obj, token)
        if old_vertex:
            _free(bpy.data.node_groups, old_vertex)
        remove_accessory_attributes(obj, old_controls)
        for key in old_attributes - bound_attributes:
            remove_light_attribute(obj, key)
    except Exception:
        remove_accessory_attributes(obj, new_controls)
        for key in bound_attributes - old_attributes:
            remove_light_attribute(obj, key)
        for key in bound_attributes & old_attributes:
            bind_light_attribute(obj, key, light_material, old_light)
        if inserted:
            uninstall_vertex(obj, token)
        if swapped:
            vertex_group_node.node_tree = old_vertex
        _free(bpy.data.node_groups, core)
        _free(bpy.data.node_groups, vertex)
        if new_material is not None:
            _free(bpy.data.materials, new_material)
        elif added_light_controls and light_material:
            del light_material[LIGHT_VECTOR]
            del light_material[MANUAL_LIGHT]
        raise
    finally:
        if prior_groups is not None:
            discard_groups(set(bpy.data.node_groups) - prior_groups)
            discard_unused()
    if template_key is not None and template_key not in templates:
        templates[template_key] = MaterialTemplate.capture(core, original, existing, images, warnings, facts)
    if target == MATERIAL:
        material_scenes.remember_inputs(obj, existing, core)
        if len(bpy.data.scenes) > 1 and len(obj.users_scene) > 1:
            material_scenes.refresh_object(scene, obj)
    return Result(existing, core, "PARTIAL" if warnings else "SUPPORTED", warnings, True)


def inspect_bindings(obj, target, *, slot=0, scene=None):
    _destination, wrapper, token = _current(obj, target, slot)
    core = _core_node(wrapper, token).node_tree
    result = binding_diagnostics(core, scene or bpy.context.scene, obj=obj)
    result += morph_diagnostics(core)
    if core.get(VERTEX_CORE):
        result += binding_diagnostics(core[VERTEX_CORE], scene or bpy.context.scene)
        result += morph_diagnostics(core[VERTEX_CORE])
        try:
            _vertex_wrapper, vertex_group_node = vertex_node(obj, token)
            if vertex_group_node.node_tree != core[VERTEX_CORE]:
                result += ("The material's vertex core connection changed.",)
        except FxUnsupported as error:
            result += (str(error),)
    return result


@edits()
def retarget(obj, target, name, replacement, *, slot=0, scene=None):
    scene = scene or bpy.context.scene
    _require_model(obj, scene)
    if target == MATERIAL:
        prepare_edit(obj)
    if name.lower() == "(offscreenowner)":
        raise FxUnsupported("The effect specialist supplies (OffscreenOwner). Update the pass context to change it.")
    destination, wrapper, token = _current(obj, target, slot)
    if (target == DEFORM and wrapper.users > 1) or (target == MATERIAL and destination.users > 1):
        raise FxUnsupported("The FX output is shared.")
    core = _core_node(wrapper, token).node_tree
    if core.users > 1:
        raise FxUnsupported("The FX core is shared.")
    cores = [core] + ([core[VERTEX_CORE]] if core.get(VERTEX_CORE) else [])
    if core.get(VERTEX_CORE):
        _vertex_wrapper, vertex_group_node = vertex_node(obj, token)
        if vertex_group_node.node_tree != core[VERTEX_CORE] or core[VERTEX_CORE].users > 2:
            raise FxUnsupported("The material's vertex core is shared or its connection changed.")
    if name in json.loads(core.get("ninesync_fx_pass_binding_names", "[]")):
        raise FxUnsupported(f"The effect specialist supplies {name!r}. Update the pass mapping to change it.")
    affected = [group for group in cores if name in saved_bindings(group)]
    if not affected:
        raise FxUnsupported(f"No generated input reads controller {name!r}.")
    for group in affected:
        retarget_core(group, scene, obj, name, replacement, validate_only=True)
    for group in affected:
        retarget_core(group, scene, obj, name, replacement)
    if target == MATERIAL:
        material_scenes.remember_inputs(obj, destination, core)


@edits()
def remove_materials(obj, slots, *, scene=None):
    _require_model(obj, scene or bpy.context.scene)
    prepare_edit(obj)
    materials, cores, vertices = set(), set(), {}
    restorations = []
    for slot in dict.fromkeys(slots):
        destination, wrapper, token = _current(obj, MATERIAL, slot)
        if wrapper is None:
            raise FxUnsupported("The generated material node tree is missing.")
        core = _core_node(wrapper, token).node_tree
        ref = _slot(obj, slot)
        original = destination.get(ORIGINAL)
        link = destination.get("ninesync_fx_original_link")
        if original is None:
            raise FxUnsupported("The override's original material is unavailable.")
        if link not in {"DATA", "OBJECT"}:
            raise FxUnsupported("The override's original slot link is unavailable.")
        if link == "DATA" and obj.data.materials[slot] != original:
            raise FxUnsupported("The underlying data slot changed. Restore its source material before removing.")
        vertex = core.get(VERTEX_CORE)
        if vertex:
            _, node = vertex_node(obj, token)
            if node.node_tree != vertex:
                raise FxUnsupported("The material's vertex core connection changed.")
            vertices[token] = vertex
        restorations.append((ref, original, link))
        materials.add(destination)
        cores.add(core)

    for ref, original, link in restorations:
        if link == "DATA":
            if ref.link == "OBJECT":
                ref.material = None
                ref.link = "DATA"
        else:
            ref.material = original
    uninstall_slots(obj, vertices)
    for material in materials:
        material_scenes.forget_inputs(obj, material)
    for core in cores:
        remove_accessory_attributes(obj, accessory_attributes(core))
        for attribute in LIGHT_ATTRIBUTES:
            remove_light_attribute(obj, core.get(attribute))
    # Release owners before their dependencies. Shared helpers and images
    # need only one orphan check after all slots have been restored.
    # After restoring a single slot its whole private chain can usually
    # be released in one Blender operation. Extra users require the staged
    # path below. The core is referenced by the material group node and
    # the optional vertex tree by the core's VERTEX_CORE property.
    if len(restorations) == 1:
        material, = materials
        core, = cores
        vertex = core.get(VERTEX_CORE)
        if not material.users and core.users == 1 and (not vertex or vertex.users == 1):
            helpers = owned_children(core)
            garbage = [material, core]
            if vertex:
                helpers.update(owned_children(vertex))
                garbage.append(vertex)
            bpy.data.batch_remove(garbage)
            discard_groups(helpers)
            discard_unused()
            return
    helpers = set()
    for blocks in (materials, cores, set(vertices.values())):
        unused = [block for block in blocks if not block.users]
        if unused:
            if blocks is not materials:
                for tree in unused:
                    helpers.update(owned_children(tree))
            if len(unused) == 1:
                collection = bpy.data.materials if blocks is materials else bpy.data.node_groups
                collection.remove(unused[0])
            else:
                bpy.data.batch_remove(unused)
    discard_groups(helpers)
    discard_unused()


def remove(obj, target, *, slot=0, scene=None):
    if target == MATERIAL:
        remove_materials(obj, (slot,), scene=scene)
        return
    _require_model(obj, scene or bpy.context.scene)
    destination, wrapper, token = _current(obj, target, slot)
    core = _core_node(wrapper, token).node_tree
    vertex = core.get(VERTEX_CORE)
    stage = next((node.node_tree for node in wrapper.nodes if node.get(STAGE_NODE) == token), None)
    if stage and stage.get(TOKEN) == token and mme_tree_signature(stage) != stage.get("ninesync_fx_initial_stage"):
        stage.use_fake_user = True
    obj.modifiers.remove(destination)
    _free(bpy.data.node_groups, wrapper)
    if stage and stage.get(TOKEN) == token:
        _free(bpy.data.node_groups, stage)
    _free(bpy.data.node_groups, core)
    _free(bpy.data.node_groups, vertex)
