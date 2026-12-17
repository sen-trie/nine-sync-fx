"""Expose the source PMX inputs used by the selected material conversion."""

from functools import wraps
from importlib import import_module
from pathlib import Path

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, PointerProperty, StringProperty
from mathutils import Vector

from ...common.constants import NINESYNC_CATEGORY
from ...fx.errors import FxError, FxUnsupported
from ...fx.loader import fx_parse_file
from ...runtime.live_fx.analysis import MATERIAL
from ...runtime.live_fx.compiler import (
    DEFAULT_LIGHT_DIRECTION, LIGHT_ATTRIBUTES, LIGHT_INPUTS, LIGHT_VECTOR, LIVE_LIGHT, MANUAL_LIGHT,
    bind_light_attribute, light_inputs, material_light_source,
)
from ...runtime.live_fx.controllers import wire
from ...runtime.live_fx.scene_inputs import (
    LIGHT_AUTO, LIGHT_LOCATION, LIGHT_ROTATION, LIGHT_TRANSFORM, light_uses_rotation, light_world_direction,
)
from ...runtime.live_fx.targets import CORE_NODE, ORIGINAL, OWNER, SOURCE, TOKEN, apply, remove_materials
from ...runtime.live_fx.vertex import VERTEX_CORE, VERTEX_NODE


_MMD_PANELS = ("MATERIAL_PT_mmd_tools_material", "MATERIAL_PT_mmd_tools_texture")
_mmd_callbacks = {}
_LIGHT_TRANSFORMS = (
    ("AUTO", "Auto", "Use rotation for Blender lights and location for other objects", LIGHT_AUTO),
    ("ROTATION", "Rotation", "Follow the object's world-space local −Z axis", LIGHT_ROTATION),
    ("LOCATION", "Location", "Aim from the object's world position toward the world origin", LIGHT_LOCATION),
)


def _materials(context):
    obj = context.active_object
    override = obj.active_material if obj and obj.type == "MESH" else None
    if override is None or not override.get(TOKEN):
        return None, None
    return override, override.get(ORIGINAL)


class _SourceContext:
    def __init__(self, context, original):
        self._context = context
        self.active_object = _SourceObject(context.active_object, original)

    def __getattr__(self, name):
        return getattr(self._context, name)


class _SourceObject:
    def __init__(self, obj, original):
        self._obj = obj
        self.active_material = original

    def __getattr__(self, name):
        return getattr(self._obj, name)


def _route_source(cls, method):
    key = cls, method
    if key in _mmd_callbacks:
        return
    callback = getattr(cls, method)

    @wraps(callback)
    def routed(self, context):
        _, original = _materials(context)
        return callback(self, _SourceContext(context, original) if original else context)

    setattr(cls, method, routed)
    _mmd_callbacks[key] = callback, routed


def route_mmd_material_panels():
    """Use MMD Tools' own draw and texture actions against the editable source."""
    for name in _MMD_PANELS:
        panel = getattr(bpy.types, name, None)
        if panel is not None:
            _route_source(panel, "draw")
    panel = getattr(bpy.types, _MMD_PANELS[1], None)
    if panel is not None:
        package = panel.__module__.rsplit(".", 2)[0]
        operators = import_module(package + ".operators.material")
        for name in ("OpenTexture", "RemoveTexture", "OpenSphereTextureSlot", "RemoveSphereTexture"):
            cls = getattr(operators, name, None)
            if cls is not None:
                _route_source(cls, "execute")


def restore_mmd_panels():
    for (cls, method), (callback, routed) in _mmd_callbacks.items():
        if getattr(cls, method) is routed:
            setattr(cls, method, callback)
    _mmd_callbacks.clear()


def _shader_node(override):
    if not override.node_tree:
        return None
    return next((node for node in override.node_tree.nodes
                 if node.get(CORE_NODE) == override[TOKEN]), None)


def _core(override):
    node = _shader_node(override)
    return node.node_tree if node else None


class NINESYNC_FX_OT_rebuild_fx_material(bpy.types.Operator):
    bl_idname = "ninesync_fx.rebuild_fx_material"
    bl_label = "Rebuild FX Material"
    bl_description = "Refresh the material using its current source textures and saved FX assignment"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        override, original = _materials(context)
        if original is None or context.object.mode != "OBJECT":
            return False
        core = _core(override)
        return core is not None and "ninesync_fx_pass_binding_names" not in core

    def execute(self, context):
        override, _ = _materials(context)
        core = _core(override)
        if core is None or "ninesync_fx_units" not in core:
            self.report({"ERROR"}, "Use Apply Effect to Selected Mesh once to update this saved assignment.")
            return {"CANCELLED"}
        pass_type = core.get("ninesync_fx_pass")
        try:
            light = (override.ninesync_mme_light_object if override.get("ninesync_mme_has_light_selection")
                     else core.get("ninesync_fx_light"))
            result = _rebuild(context, core, light, pass_type)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        for warning in result.warnings:
            self.report({"WARNING"}, warning)
        return {"FINISHED"}


def _rebuild(context, core, light, pass_type, *, obj=None, slot=None):
    obj = context.active_object if obj is None else obj
    return apply(obj, core[SOURCE], MATERIAL, scene=context.scene, slot=obj.active_material_index if slot is None else slot,
                 units=core["ninesync_fx_units"], image=core.get("ninesync_fx_explicit_image"),
                 light=light, force_rebuild=True, pass_type=pass_type if pass_type != "auto" else None)


def _bind_pass_light(context, index, material, core, light, *, obj=None):
    rotation = bool(light and light_uses_rotation(light, material.get(LIGHT_TRANSFORM, LIGHT_AUTO)))
    if (core.get("ninesync_fx_light") == light
            and (light is None or core.get("ninesync_fx_uses_light_rotation") == rotation)):
        return
    if not core.get(LIVE_LIGHT):
        _rebuild(context, core, light, core.get("ninesync_fx_pass"), obj=obj, slot=index)
        return
    if light and (context.scene.objects.get(light.name) != light or light == material.get(OWNER)):
        raise FxError("Select a light source in this scene other than the shaded object.")
    for attribute in LIGHT_ATTRIBUTES:
        if attribute in core:
            bind_light_attribute(material[OWNER], core[attribute], material, light)
    for tree in (core, core.get(VERTEX_CORE)):
        if tree:
            for node in tree.nodes:
                binding = node.get(LIVE_LIGHT)
                if binding:
                    kind, index = binding
                    wire(node.outputs[0], material_light_source(material, light, kind, int(index)))
    if light:
        core["ninesync_fx_light"] = light
        core["ninesync_fx_uses_light_rotation"] = rotation
    else:
        for key in ("ninesync_fx_light", "ninesync_fx_uses_light_rotation"):
            if key in core:
                del core[key]


def _stored_direction(material, direction):
    vector = Vector(direction)
    if vector.length_squared:
        unit = vector.normalized()
        previous = Vector(material.get(LIGHT_VECTOR, (0, 0, 0)))
        if (previous - unit).length_squared > 1e-12:
            material[LIGHT_VECTOR] = tuple(unit)
            return True
    return False


def _change_light_object(material, context):
    _update_bound_light(material, context, selected=True)


def _change_light_transform(material, context):
    _update_bound_light(material, context)


def _set_light_transform(material, mode):
    material[LIGHT_TRANSFORM] = mode


def _update_bound_light(material, context, *, selected=False):
    override, _ = _materials(context)
    if material != override:
        return
    if selected:
        material["ninesync_mme_has_light_selection"] = True
    core = _core(material)
    if core is None or "ninesync_fx_units" not in core or "ninesync_fx_pass_binding_names" in core:
        return
    try:
        light = (material.ninesync_mme_light_object if material.get("ninesync_mme_has_light_selection")
                 else core.get("ninesync_fx_light"))
        _bind_pass_light(context, context.active_object.active_material_index, material, core, light)
        if "ninesync_mme_light_error" in material:
            del material["ninesync_mme_light_error"]
    except (FxError, OSError, RuntimeError, ValueError) as error:
        material["ninesync_mme_light_error"] = str(error)


def _light_direction(material):
    direction = Vector(material.get(LIGHT_VECTOR, DEFAULT_LIGHT_DIRECTION))
    return direction.normalized() if direction.length_squared else Vector(DEFAULT_LIGHT_DIRECTION).normalized()


def _set_light_direction(material, value):
    direction = Vector(value)
    if direction.length_squared:
        material[LIGHT_VECTOR] = tuple(direction.normalized())
        material.update_tag()


def _set_override_light(material, enabled):
    if enabled and not material.get(MANUAL_LIGHT):
        core = _core(material)
        light = core.get("ninesync_fx_light") if core else None
        mode = material.get(LIGHT_TRANSFORM, LIGHT_AUTO)
        _stored_direction(material, light_world_direction(light, mode) if light else DEFAULT_LIGHT_DIRECTION)
    material[MANUAL_LIGHT] = enabled
    if enabled and not Vector(material.get(LIGHT_VECTOR, DEFAULT_LIGHT_DIRECTION)).length_squared:
        material[LIGHT_VECTOR] = DEFAULT_LIGHT_DIRECTION
    material.update_tag()


def _effect_members(obj, source):
    for index, slot in enumerate(obj.material_slots):
        material = slot.material
        if material and material.get(ORIGINAL) and material.get(TOKEN):
            core = _core(material)
            if core and core.get(SOURCE) == source:
                yield index, material, core


def _pass_sockets(obj, material, core):
    nodes = [_shader_node(material)]
    vertex = core.get(VERTEX_CORE)
    if vertex:
        nodes.extend(node for mod in obj.modifiers if mod.type == "NODES" and mod.node_group
                     for node in mod.node_group.nodes if node.get(VERTEX_NODE) == material[TOKEN]
                     and node.node_tree == vertex)
    return {socket.name: socket for node in nodes if node for socket in node.inputs
            if socket.enabled and socket.type == "VALUE"
            and not socket.is_linked and hasattr(socket, "default_value")}


def _apply_shared_values(obj, material, core, rows):
    sockets = _pass_sockets(obj, material, core)
    for row in rows:
        for key, value in zip(row.keys.split("|"), row["values"]):
            if key in sockets:
                sockets[key].default_value = value


def _parameter_update(row, context):
    if isinstance(row.id_data, bpy.types.Material):
        return
    group = row.id_data.ninesync_mme_passes.get(row.source)
    if group:
        for _, material, core in _effect_members(row.id_data, row.source):
            if material.ninesync_mme_inherit:
                _apply_shared_values(row.id_data, material, core, (row,))


def _parameter_get(size):
    def get(row):
        values = tuple(row["values"])
        material = row.id_data
        if isinstance(material, bpy.types.Material):
            core = _core(material)
            if core:
                sockets = _pass_sockets(material[OWNER], material, core)
                values = tuple(sockets[key].default_value if key in sockets else value
                               for key, value in zip(row.keys.split("|"), values))
        return values[0] if size == 1 else values
    return get


def _parameter_set(size):
    def set_value(row, value):
        values = (value,) if size == 1 else tuple(value)
        row["values"] = values
        material = row.id_data
        if isinstance(material, bpy.types.Material):
            core = _core(material)
            if core:
                sockets = _pass_sockets(material[OWNER], material, core)
                for key, component in zip(row.keys.split("|"), values):
                    if key in sockets:
                        sockets[key].default_value = component
    return set_value


class NineSyncMMEParameter(bpy.types.PropertyGroup):
    source: StringProperty()
    keys: StringProperty()
    label: StringProperty()
    field: StringProperty()
    scalar: FloatProperty(get=_parameter_get(1), set=_parameter_set(1), update=_parameter_update)
    vector2: FloatVectorProperty(size=2, get=_parameter_get(2), set=_parameter_set(2), update=_parameter_update)
    vector3: FloatVectorProperty(size=3, get=_parameter_get(3), set=_parameter_set(3), update=_parameter_update)
    vector4: FloatVectorProperty(size=4, get=_parameter_get(4), set=_parameter_set(4), update=_parameter_update)
    rgb: FloatVectorProperty(size=3, subtype="COLOR_GAMMA", soft_min=0, soft_max=1,
                             get=_parameter_get(3), set=_parameter_set(3), update=_parameter_update)
    rgba: FloatVectorProperty(size=4, subtype="COLOR_GAMMA", soft_min=0, soft_max=1,
                              get=_parameter_get(4), set=_parameter_set(4), update=_parameter_update)


def _apply_shared_light(group, context, index, material, core):
    changed = _stored_direction(material, group.direction) if group.manual else False
    if material.get(MANUAL_LIGHT) != group.manual:
        material[MANUAL_LIGHT] = group.manual
        changed = True
    if changed:
        material.update_tag()
    material[LIGHT_TRANSFORM] = group.get("light_transform", LIGHT_AUTO)
    try:
        _bind_pass_light(context, index, material, core, group.light, obj=group.id_data)
        if "ninesync_mme_light_error" in material:
            del material["ninesync_mme_light_error"]
    except (FxError, OSError, RuntimeError, ValueError) as error:
        material["ninesync_mme_light_error"] = str(error)


def _shared_light_update(group, context):
    for index, material, core in _effect_members(group.id_data, group.name):
        if material.ninesync_mme_inherit:
            _apply_shared_light(group, context, index, material, core)


def _shared_light_selected(group, context):
    if group.name and not group.get("setting_light_default"):
        group["light_selected"] = True
        _shared_light_update(group, context)


def _shared_manual_update(group, context):
    if group.manual and group.name:
        ray = (light_world_direction(group.light, group.get("light_transform", LIGHT_AUTO)) if group.light
               else Vector(DEFAULT_LIGHT_DIRECTION))
        if ray.length_squared:
            group.direction = tuple(ray.normalized())
            return
    _shared_light_update(group, context)


class NineSyncMMEGlobalPass(bpy.types.PropertyGroup):
    show_specific: BoolProperty(name="Specific Pass Settings")
    parameters: CollectionProperty(type=NineSyncMMEParameter)
    light: PointerProperty(name="Light Object", type=bpy.types.Object, update=_shared_light_selected)
    light_transform: EnumProperty(name="Direction From", items=_LIGHT_TRANSFORMS, update=_shared_light_update)
    manual: BoolProperty(name="Manual Light Direction", update=_shared_manual_update)
    direction: FloatVectorProperty(name="Light Direction", size=3, subtype="DIRECTION",
                                   default=DEFAULT_LIGHT_DIRECTION, update=_shared_light_update)


def _save_local_pass(obj, material, core):
    material["ninesync_mme_local_parameters"] = {name: socket.default_value
                                                 for name, socket in _pass_sockets(obj, material, core).items()}
    material["ninesync_mme_local_direction"] = tuple(material.get(LIGHT_VECTOR, DEFAULT_LIGHT_DIRECTION))
    material["ninesync_mme_local_manual"] = bool(material.get(MANUAL_LIGHT))
    material["ninesync_mme_local_light_transform"] = material.get(LIGHT_TRANSFORM, LIGHT_AUTO)
    light = core.get("ninesync_fx_light")
    if light:
        material["ninesync_mme_local_light"] = light
    elif "ninesync_mme_local_light" in material:
        del material["ninesync_mme_local_light"]


def _change_inheritance(material, context):
    obj = material.get(OWNER)
    core = _core(material) if obj and material.get(TOKEN) else None
    group = obj.ninesync_mme_passes.get(core[SOURCE]) if core and SOURCE in core else None
    if group is None:
        return
    index = next((index for index, member, _ in _effect_members(obj, group.name) if member == material), None)
    if index is None:
        return
    if material.ninesync_mme_inherit:
        _save_local_pass(obj, material, core)
        _apply_shared_values(obj, material, core, group.parameters)
        _apply_shared_light(group, context, index, material, core)
    else:
        sockets = _pass_sockets(obj, material, core)
        for key, value in material.get("ninesync_mme_local_parameters", {}).items():
            if key in sockets:
                sockets[key].default_value = value
        material[LIGHT_VECTOR] = tuple(material.get("ninesync_mme_local_direction", group.direction))
        material[MANUAL_LIGHT] = material.get("ninesync_mme_local_manual", group.manual)
        material[LIGHT_TRANSFORM] = material.get("ninesync_mme_local_light_transform",
                                                 group.get("light_transform", LIGHT_AUTO))
        material.update_tag()
        light = (material.get("ninesync_mme_local_light") if "ninesync_mme_local_manual" in material
                 else group.light)
        try:
            _bind_pass_light(context, index, material, core, light, obj=obj)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            material["ninesync_mme_light_error"] = str(error)


def configure_shared_passes(obj, context, *, created_sun=None, applied_slots=()):
    groups = {}
    sun_members = {obj.material_slots[index].material for index in applied_slots} if created_sun else set()
    for slot in obj.material_slots:
        material = slot.material
        if material and material.get(TOKEN) and material.get(ORIGINAL) and material.get(OWNER) == obj:
            core = _core(material)
            if core and SOURCE in core and "ninesync_fx_units" in core:
                groups.setdefault(core[SOURCE], []).append((material, core))
    for source, members in groups.items():
        group = obj.ninesync_mme_passes.get(source)
        if group is None:
            group = obj.ninesync_mme_passes.add()
            exemplar, core = members[0]
            # Set the initial defaults before linking this record to its slots.
            group.light = core.get("ninesync_fx_light")
            group["light_transform"] = exemplar.get(LIGHT_TRANSFORM, LIGHT_AUTO)
            group.manual = bool(exemplar.get(MANUAL_LIGHT))
            group.direction = tuple(exemplar.get(LIGHT_VECTOR, DEFAULT_LIGHT_DIRECTION))
            group.name = source
        light = None
        if any(material in sun_members and material.ninesync_mme_inherit for material, _ in members):
            light = created_sun
            group["manual"] = False
            group["light_transform"] = LIGHT_AUTO
            group["light_selected"] = True
        elif group.light is None and not group.get("light_selected"):
            light = next((core["ninesync_fx_light"] for _, core in members
                          if core.get("ninesync_fx_light")), None)
        if light:
            group["setting_light_default"] = True
            try:
                group.light = light
            finally:
                del group["setting_light_default"]
        sockets = {}
        for material, core in members:
            for name, socket in _pass_sockets(obj, material, core).items():
                sockets.setdefault(name, socket)
        try:
            params = fx_parse_file(source).params
        except (FxError, OSError):
            params = {}
        for key in sockets:
            name, _, suffix = key.rpartition(".")
            if not suffix.isdecimal():
                name = key
                keys = [key]
            else:
                declared = params.get(name, {}).get("default", ())
                keys = ([f"{name}.{i}" for i in range(len(declared))] if declared else
                        [f"{name}.{i}" for i in range(4) if f"{name}.{i}" in sockets])
            if group.parameters.get(name):
                continue
            row = group.parameters.add()
            row.name, row.source, row.keys = name, source, "|".join(keys)
            meta = params.get(name, {})
            row.label = meta.get("label") or name
            defaults = meta.get("default", ())
            values = [socket.default_value if (socket := sockets.get(part)) else defaults[i]
                      for i, part in enumerate(keys)]
            row["values"] = values
            size = len(keys)
            row.field = ("rgba" if size == 4 else "rgb") if size in (3, 4) and meta.get("color") else (
                "scalar" if size == 1 else f"vector{size}")
        for index, material, core in _effect_members(obj, source):
            available = _pass_sockets(obj, material, core)
            local_rows = material.ninesync_mme_local_rows
            for row in group.parameters:
                if any(key in available for key in row.keys.split("|")):
                    local = local_rows.get(row.name) or local_rows.add()
                    local.name, local.label, local.keys, local.field = row.name, row.label, row.keys, row.field
                    local["values"] = tuple(row["values"])
            if material.ninesync_mme_inherit:
                if "ninesync_mme_local_parameters" not in material:
                    _save_local_pass(obj, material, core)
                _apply_shared_values(obj, material, core, group.parameters)
                _apply_shared_light(group, context, index, material, core)
            elif material in sun_members:
                material[MANUAL_LIGHT] = False
                material[LIGHT_TRANSFORM] = LIGHT_AUTO
                material["ninesync_mme_has_light_selection"] = True
                material.ninesync_mme_light_object = created_sun
                material.update_tag()
                try:
                    _bind_pass_light(context, index, material, core, created_sun, obj=obj)
                    if "ninesync_mme_light_error" in material:
                        del material["ninesync_mme_light_error"]
                except (FxError, OSError, RuntimeError, ValueError) as error:
                    material["ninesync_mme_light_error"] = str(error)


def initialize_shared_passes(context):
    if context.scene is None or not hasattr(bpy.types.Object, "ninesync_mme_passes"):
        return
    for obj in context.scene.objects:
        if obj.type == "MESH" and not obj.ninesync_mme_passes:
            configure_shared_passes(obj, context)


def register_material_controls():
    bpy.types.Object.ninesync_mme_passes = CollectionProperty(type=NineSyncMMEGlobalPass)
    bpy.types.Object.ninesync_mme_show_specific = BoolProperty(name="Specific Pass Settings")
    bpy.types.Material.ninesync_mme_local_rows = CollectionProperty(type=NineSyncMMEParameter)
    bpy.types.Material.ninesync_mme_inherit = BoolProperty(
        name="Inherit Global Pass", default=True, update=_change_inheritance,
    )
    bpy.types.Material.ninesync_mme_light_object = PointerProperty(
        name="Light Object", type=bpy.types.Object,
        description="Object that supplies the MME light direction and, for a Blender light, its color",
        update=_change_light_object,
    )
    bpy.types.Material.ninesync_mme_light_transform = EnumProperty(
        name="Direction From", items=_LIGHT_TRANSFORMS,
        get=lambda material: material.get(LIGHT_TRANSFORM, LIGHT_AUTO),
        set=_set_light_transform, update=_change_light_transform,
    )
    bpy.types.Material.ninesync_mme_direction_picker = FloatVectorProperty(
        name="Light Direction", description="Direction the light travels in Blender world axes",
        size=3, subtype="DIRECTION", min=-1.0, max=1.0,
        get=_light_direction, set=_set_light_direction, options=set(),
    )
    bpy.types.Material.ninesync_mme_override_scene_light = BoolProperty(
        name="Manual Light Direction", get=lambda material: bool(material.get(MANUAL_LIGHT)),
        set=_set_override_light, options=set(),
    )


def unregister_material_controls():
    del bpy.types.Object.ninesync_mme_passes
    del bpy.types.Object.ninesync_mme_show_specific
    del bpy.types.Material.ninesync_mme_local_rows
    del bpy.types.Material.ninesync_mme_inherit
    del bpy.types.Material.ninesync_mme_light_object
    del bpy.types.Material.ninesync_mme_light_transform
    del bpy.types.Material.ninesync_mme_direction_picker
    del bpy.types.Material.ninesync_mme_override_scene_light


class _ConvertedMaterialPanel:
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "material"

    @classmethod
    def poll(cls, context):
        _, original = _materials(context)
        return original is not None


class NINESYNC_FX_PT_fx_pass(_ConvertedMaterialPanel, bpy.types.Panel):
    bl_idname = "NINESYNC_FX_PT_fx_pass"
    bl_label = "MME Pass"

    def draw(self, context):
        draw_mme_pass(self.layout, context.active_object, _materials(context)[0])


def _draw_parameter(layout, parameter):
    if parameter.field.startswith("vector"):
        row = layout.row(align=True)
        row.label(text=parameter.label)
        for index, axis in enumerate("XYZW"[:int(parameter.field[-1])]):
            row.prop(parameter, parameter.field, index=index, text=axis)
    else:
        layout.prop(parameter, parameter.field, text=parameter.label)


def _light_inputs(core):
    if not core:
        return set()
    if LIGHT_INPUTS in core:
        return set(core[LIGHT_INPUTS].split())
    return light_inputs(core, core.get(VERTEX_CORE))


def _draw_light_color(layout, light, fields):
    if "color" in fields and light and light.type == "LIGHT":
        layout.prop(light.data, "color", text="Light Color (Shared)")


def _draw_material_lighting(layout, original, core):
    # These fields belong to the source material, even when the light is inherited.
    if not core or not original:
        return
    used = set()
    for tree in (core, core.get(VERTEX_CORE)):
        if tree and tree.animation_data:
            for curve in tree.animation_data.drivers:
                for variable in curve.driver.variables:
                    for target in variable.targets:
                        if target.id == original:
                            used.add(target.data_path.partition("[")[0])
    fields = (("diffuse_color", "Diffuse"), ("ambient_color", "Ambient"),
              ("specular_color", "Specular"), ("shininess", "Shininess"))
    mmd = getattr(original, "mmd_material", None)
    props = [(mmd, key, label) for key, label in fields if mmd and "mmd_material." + key in used]
    if "diffuse_color" in used:
        props.append((original, "diffuse_color", "Diffuse"))
    if props:
        layout.label(text="Material Lighting")
        for owner, key, label in props:
            layout.prop(owner, key, text=label)


def draw_mme_pass(layout, obj, override):
    shader = _shader_node(override)
    core = shader.node_tree if shader else None
    if core and "ninesync_fx_units" in core:
        row = layout.row(align=True)
        row.operator(NINESYNC_FX_OT_rebuild_fx_material.bl_idname, text="Rebuild FX", icon="FILE_REFRESH")
        row.operator_context = "EXEC_DEFAULT"
        row.operator("ninesync_fx.remove_effect", text="Remove Specific Pass", icon="X").target = MATERIAL
    else:
        layout.label(text="Reapply this FX to update its saved settings.", icon="INFO")
    group = obj.ninesync_mme_passes.get(core.get(SOURCE, "")) if core else None
    if group:
        layout.prop(override, "ninesync_mme_inherit")
    outer = layout
    fields = _light_inputs(core)
    controls = layout.column()
    controls.enabled = not group or not override.ninesync_mme_inherit
    layout = controls
    if fields and LIGHT_VECTOR in override:
        light = core.get("ninesync_fx_light") if core else None
        if light and not override.get("ninesync_mme_has_light_selection"):
            layout.label(text=f"Assigned light: {light.name}", icon="LIGHT")
        if group and override.ninesync_mme_inherit:
            layout.prop(group, "light")
        else:
            layout.prop(override, "ninesync_mme_light_object", text="Light Object")
            _draw_light_color(layout, light, fields)
            if light and "direction" in fields:
                transform = layout.row()
                transform.enabled = not override.get(MANUAL_LIGHT)
                transform.prop(override, LIGHT_TRANSFORM)
        if override.get("ninesync_mme_light_error"):
            layout.label(text=override["ninesync_mme_light_error"], icon="ERROR")
        if "direction" in fields:
            layout.prop(override, "ninesync_mme_override_scene_light")
            if override[MANUAL_LIGHT]:
                layout.label(text="Light Direction")
                row = layout.row()
                row.alignment = "CENTER"
                row.prop(override, "ninesync_mme_direction_picker", text="")
            elif not light:
                layout.label(text="Fallback direction: (0.5, -0.5, -1)")

    if group:
        for row in override.ninesync_mme_local_rows:
            _draw_parameter(layout, row)
    elif core:
        for socket in _pass_sockets(obj, override, core).values():
            layout.prop(socket, "default_value", text=socket.name)

    if fields:
        _draw_material_lighting(outer, override.get(ORIGINAL), core)


class NINESYNC_FX_OT_select_material_slot(bpy.types.Operator):
    bl_idname = "ninesync_fx.select_material_slot"
    bl_label = "Select Material Slot"
    bl_options = {"INTERNAL"}

    slot: IntProperty(min=0)

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "MESH"

    def execute(self, context):
        obj = context.active_object
        if self.slot >= len(obj.material_slots):
            return {"CANCELLED"}
        obj.active_material_index = self.slot
        return {"FINISHED"}


def _material_icon(material):
    tree = material.node_tree if material else None
    texture = tree.nodes.get("mmd_base_tex") if tree else None
    preview = texture.image.preview_ensure() if texture and texture.image else None
    return {"icon_value": preview.icon_id} if preview and preview.icon_id else {}


def _converted_slots(obj):
    for index, slot in enumerate(obj.material_slots):
        material = slot.material
        if material and material.get(TOKEN) and material.get(ORIGINAL):
            core = _core(material)
            yield index, material, core.get(SOURCE, "") if core else ""


class NineSyncMMERemovalSlot(bpy.types.PropertyGroup):
    index: IntProperty(min=0)
    token: StringProperty()
    selected: BoolProperty()


class NINESYNC_FX_OT_remove_material_effect(bpy.types.Operator):
    bl_idname = "ninesync_fx.remove_material_effect"
    bl_label = "Remove Effect"
    bl_description = "Restore the original materials in the selected slots"
    bl_options = {"UNDO"}

    source: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    mesh_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    slots: CollectionProperty(type=NineSyncMMERemovalSlot, options={"HIDDEN", "SKIP_SAVE"})

    def _all_selected(self):
        return bool(self.slots) and all(slot.selected for slot in self.slots)

    def _select_all(self, selected):
        for slot in self.slots:
            slot.selected = selected

    select_all: BoolProperty(name="Select All", get=_all_selected, set=_select_all, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return bool(obj and obj.type == "MESH" and obj.mode == "OBJECT" and not obj.library
                    and not obj.override_library)

    def invoke(self, context, event):
        obj = context.active_object
        self.mesh_name = obj.name
        self.slots.clear()
        for index, material, source in _converted_slots(obj):
            if source == self.source and material.get(OWNER) == obj:
                slot = self.slots.add()
                slot.index, slot.token = index, material[TOKEN]
                slot.name = material[ORIGINAL].name
        if not self.slots:
            self.report({"WARNING"}, "This mesh has no material slots using that effect.")
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(
            self, width=480, title="Remove MME Effect", confirm_text="Remove Effect",
        )

    def draw(self, context):
        layout = self.layout
        if self.source:
            layout.label(text=Path(self.source).name, icon="SHADERFX")
        grid = layout.grid_flow(columns=3, row_major=True, even_columns=True, align=True)
        for slot in self.slots:
            row = grid.row(align=True)
            row.prop(slot, "selected", text="")
            row.label(text=slot.name, **_material_icon(bpy.data.materials.get(slot.name)))
        layout.separator()
        layout.prop(self, "select_all")

    def execute(self, context):
        obj = context.active_object
        slots = [slot for slot in self.slots if slot.selected]
        if not slots:
            self.report({"INFO"}, "Select the materials to restore.")
            return {"CANCELLED"}
        try:
            current = {index: material[TOKEN] for index, material, source in _converted_slots(obj)
                       if source == self.source and material.get(OWNER) == obj}
            if obj.name != self.mesh_name or any(current.get(slot.index) != slot.token for slot in slots):
                raise FxUnsupported("The mesh or its material slots changed. Open Remove Effect again.")
            remove_materials(obj, (slot.index for slot in slots), scene=context.scene)
        except (FxError, RuntimeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


class NINESYNC_FX_PT_fx_materials(bpy.types.Panel):
    bl_idname = "NINESYNC_FX_PT_fx_materials"
    bl_label = "MME Materials"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = NINESYNC_CATEGORY
    bl_order = 3

    @classmethod
    def poll(cls, context):
        obj = context.active_object
        return obj is not None and obj.type == "MESH"

    def draw(self, context):
        layout = self.layout
        obj = context.active_object
        row = layout.row()
        row.operator_context = "INVOKE_DEFAULT"
        row.operator("ninesync_fx.apply_effect", icon="SHADERFX")
        active = obj.active_material_index
        effects = {}
        for index, material, source in _converted_slots(obj):
            effects.setdefault(source, []).append((index, material))
        for source, materials in effects.items():
            box = layout.box()
            box.label(text=Path(source).name if source else "Missing FX source", icon="SHADERFX")
            group = obj.ninesync_mme_passes.get(source)
            if group:
                box.label(text="Global Pass")
                fields = set()
                for _, material in materials:
                    fields.update(_light_inputs(_core(material)))
                    if len(fields) == 2:
                        break
                if fields:
                    box.prop(group, "light")
                    _draw_light_color(box, group.light, fields)
                if group.light and "direction" in fields:
                    transform = box.row()
                    transform.enabled = not group.manual
                    transform.prop(group, "light_transform")
                if "direction" in fields:
                    box.prop(group, "manual")
                failure = next((material.get("ninesync_mme_light_error") for _, material in materials
                                if material.ninesync_mme_inherit and material.get("ninesync_mme_light_error")), None)
                if failure:
                    box.label(text=failure, icon="ERROR")
                if group.manual and "direction" in fields:
                    row = box.row()
                    row.alignment = "CENTER"
                    row.prop(group, "direction", text="")
            remove_row = box.row()
            remove_row.operator_context = "INVOKE_DEFAULT"
            remove_row.operator(NINESYNC_FX_OT_remove_material_effect.bl_idname, icon="X").source = source
            if group:
                for parameter in group.parameters:
                    _draw_parameter(box, parameter)
            specific = box.box()
            expanded = group.show_specific if group else obj.ninesync_mme_show_specific
            specific.prop(group or obj, "show_specific" if group else "ninesync_mme_show_specific",
                          text="Specific Pass Settings", emboss=False,
                          icon="TRIA_DOWN" if expanded else "TRIA_RIGHT")
            if not expanded:
                continue
            grid = specific.grid_flow(columns=3, row_major=True, even_columns=True, align=True)
            for index, material in materials:
                original = material[ORIGINAL]
                grid.operator(NINESYNC_FX_OT_select_material_slot.bl_idname, text=original.name,
                              depress=index == active, **_material_icon(original)).slot = index
            if any(index == active for index, _ in materials):
                draw_mme_pass(specific, obj, obj.active_material)
