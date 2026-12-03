"""Explicit experimental operators for existing-model FX."""

from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper
from mathutils import Vector

from ... import hooks
from ...fx.errors import FxError, FxUnsupported
from ...runtime.middle.analysis import DEFORM, MATERIAL, RENDER, analyze
from ...runtime.middle.compiler import DEFAULT_LIGHT_DIRECTION, has_sphere_map, is_mmd_material
from ...runtime.middle.material_morphs import model_root
from ...runtime.middle.targets import AUTO, ORIGINAL, _source_image, apply, remove, retarget
from ...runtime.middle.render_policy import SCENE_RENDER_UNSUPPORTED, require_live_effect
from ...runtime.progress import mme_progress_begin, mme_progress_end, mme_progress_step, mme_progress_within
from .middle_setup import EffectSetup, requires_sun


_TARGETS = (
    (MATERIAL, "Material Slot", "Convert the pixel shader for one existing material slot"),
    (DEFORM, "Mesh Deformation", "Convert the local vertex position to a Geometry Nodes modifier"),
)


def default_import_scale(context):
    root = model_root(context.object)
    if root and root.empty_display_size > 0:
        return root.empty_display_size * .2
    return hooks.registry()["shared"].get("import_scale", .08)


def first_sun(scene):
    return next((obj for obj in scene.objects if obj.type == "LIGHT" and obj.data.type == "SUN"), None)


def automatic_destination(obj, path, slots):
    # Choose from the authored passes before confirmation. A compile or
    # controller error after confirmation must not change the destination.
    candidates = []
    for index in slots or [0]:
        material = obj.material_slots[index].material if index < len(obj.material_slots) else None
        original = material.get(ORIGINAL, material) if material else None
        flags = ({"UseTexture": _source_image(original, None) is not None,
                  "UseSphereMap": has_sphere_map(original), "UseToon": is_mmd_material(original)}
                 if original else None)
        facts = analyze(path, index, material_flags=flags)
        if MATERIAL in facts.targets:
            return MATERIAL
        candidates.append(facts)
    require_live_effect(path)
    if DEFORM in analyze(path, destination=DEFORM).targets:
        return DEFORM
    if any(DEFORM in facts.targets for facts in candidates):
        return DEFORM
    if any(RENDER in facts.targets for facts in candidates):
        raise FxUnsupported(SCENE_RENDER_UNSUPPORTED)
    raise FxUnsupported(" ".join(candidates[0].problems) or "No supported FX destination for this mesh.")


class _MiddleMesh:
    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "MESH" and context.object.mode == "OBJECT"


class MiddleEffectOptions(EffectSetup):
    target: EnumProperty(name="Destination", default=AUTO, items=(*_TARGETS,
        (AUTO, "Automatic", "Use the standard accessory or material workflow")))
    slot: IntProperty(name="Material Slot", description="Zero-based slot index. -1 uses the active slot.", default=-1, min=-1)
    material_scope: EnumProperty(name="Apply To", items=(
        ("ALL", "All Materials", "Apply the effect to each populated material slot on this object"),
        ("ACTIVE", "Active Slot", "Apply the effect only to the selected material slot"),
    ), default="ACTIVE")
    light: StringProperty(name="Light Direction Source",
                          description="Leave blank to use the scene's first Sun for mesh shading")
    preview: BoolProperty(name="Analyze Only", description="Inspect the selected source without applying an effect")
    force_rebuild: BoolProperty(name="Rebuild Generated Core")

    def invoke(self, context, event):
        if not self.properties.is_property_set("material_scope") and self.slot == -1:
            self.material_scope = "ALL"
        return super().invoke(context, event)

    def draw_effect_options(self, context):
        layout = self.layout
        if self.target in (AUTO, MATERIAL):
            layout.prop(self, "material_scope", expand=True)

    def apply_material_slots(self, context, obj, path, units, light, owner, slots, bindings=None):
        failures = {}
        warnings = set()
        owns_progress = mme_progress_begin(context, f"Applying {Path(path).name}", len(slots))
        try:
            for step, index in enumerate(slots):
                name = obj.material_slots[index].name if 0 <= index < len(obj.material_slots) else str(index)
                if owns_progress:
                    mme_progress_step(step, name)
                try:
                    result = apply(obj, path, MATERIAL, scene=context.scene, slot=index, units=units,
                                   light=light, force_rebuild=self.force_rebuild, offscreen_owner=owner,
                                   bindings=bindings)
                    warnings.update(result.warnings)
                except (FxError, OSError, RuntimeError, ValueError) as error:
                    failures.setdefault(str(error), []).append(name)
                if owns_progress:
                    mme_progress_within(1.0)
        finally:
            if owns_progress:
                mme_progress_end()
        for warning in sorted(warnings):
            self.report({"WARNING"}, warning)
        successes = len(slots) - sum(map(len, failures.values()))
        if successes:
            from ..panels.middle_material import configure_shared_passes

            configure_shared_passes(obj, context)
        for error, names in failures.items():
            affected = names[0] if len(names) == 1 else f"{len(names)} material slots"
            self.report({"WARNING" if successes else "ERROR"}, f"{affected}: {error}")
        self.report({"INFO" if successes else "ERROR"}, f"Applied to {successes} of {len(slots)} material slots.")
        return {"FINISHED"} if successes else {"CANCELLED"}

    def selected_slots(self, obj):
        if self.material_scope == "ALL":
            return [index for index, slot in enumerate(obj.material_slots) if slot.material]
        return [obj.active_material_index if self.slot == -1 else self.slot]

    def apply_effect(self, context, obj, path, units, owner=None, destination=None, bindings=None):
        slot = (obj.active_material_index if obj else 0) if self.slot == -1 else self.slot
        destination = destination or (MATERIAL if self.target == AUTO else self.target)
        bindings = {**self.controller_objects(context.scene), **(bindings or {})} or None
        try:
            if self.preview:
                facts = analyze(path, slot if destination == MATERIAL else 0,
                                destination=destination if destination in (MATERIAL, DEFORM) else None)
                targets = [target for target in facts.targets if target != RENDER]
                found = "Candidates: " + ", ".join(targets) if targets else "No supported FX destination"
                if facts.controller_refs:
                    found += " | Controllers " + ", ".join(f"{name} / {item}" for _, name, item, _ in facts.controller_refs)
                self.report({"INFO"}, " | ".join((found, *facts.problems)))
                return {"CANCELLED"}
            if destination != MATERIAL:
                require_live_effect(path)
            light = context.scene.objects.get(self.light)
            if self.light and light is None:
                raise FxUnsupported(f"Light direction source {self.light!r} is outside this scene.")
            if not self.light:
                light = first_sun(context.scene)
            if obj is not None and destination == MATERIAL:
                slots = self.selected_slots(obj)
                if not slots:
                    raise FxUnsupported("The object has no materials to apply this effect to.")
                return self.apply_material_slots(context, obj, path, units, light, owner, slots, bindings)
            result = apply(obj, path, destination, scene=context.scene, slot=slot, units=units,
                           light=light, force_rebuild=self.force_rebuild,
                           offscreen_owner=owner, bindings=bindings)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        for warning in result.warnings:
            self.report({"WARNING"}, warning)
        self.report({"INFO"}, f"{result.status.title()} | " + ("Applied" if result.rebuilt else "Up to date"))
        return {"FINISHED"}


class NINESYNC_FX_OT_middle_apply(bpy.types.Operator, MiddleEffectOptions, ImportHelper, _MiddleMesh):
    bl_idname = "ninesync_fx.middle_apply"
    bl_label = "Apply Effect (.fx)"
    bl_description = "Apply an MME effect to the selected mesh"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".fx"
    check_extension = False
    filter_glob: StringProperty(default="*.fx", options={"HIDDEN"})
    target: EnumProperty(items=(*_TARGETS, (AUTO, "Automatic", "Choose the FX destination")), default=AUTO)
    units: FloatProperty(name="Scale", default=0.08, min=0.000001, precision=4)
    create_sun: BoolProperty(name="Create Sun", description="Add a Sun for this effect if the scene has none",
                             default=True, options={"SKIP_SAVE"})
    confirmed_destination: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_object: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_slot: IntProperty(options={"HIDDEN", "SKIP_SAVE"}, default=-1)
    needs_sun: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, event):
        if not self.properties.is_property_set("units"):
            self.units = default_import_scale(context)
        self.confirmed_destination = ""
        return super().invoke(context, event)

    def draw(self, context):
        if self.confirmed_destination:
            path = Path(self.filepath).name
            destination = self.confirmed_destination
            if destination == MATERIAL:
                selection = "all material slots" if self.material_scope == "ALL" else "the active material slot"
                self.layout.label(text=f"{path} will convert {selection} to MME FX.")
            elif destination == DEFORM:
                self.layout.label(text=f"{path} will add mesh deformation.")
            self.layout.label(text=self.confirmed_object, icon="OBJECT_DATA")
            if self.needs_sun and not self.light and first_sun(context.scene) is None:
                self.layout.prop(self, "create_sun")
            self.draw_setup(self.layout, context.scene)
            return
        self.draw_effect_options(context)
        self.layout.prop(self, "units")

    def execute(self, context):
        obj = context.object
        path = bpy.path.abspath(self.filepath)
        confirmed = bool(self.confirmed_destination)
        try:
            if confirmed:
                if obj.name != self.confirmed_object or (self.confirmed_slot >= 0
                        and obj.active_material_index != self.confirmed_slot):
                    raise FxUnsupported("The selected object or material slot changed. Apply the effect again.")
                destination = self.confirmed_destination
                self.confirmed_destination = ""
            else:
                destination = self.target
                if not self.preview:
                    if destination == AUTO:
                        destination = automatic_destination(obj, path, self.selected_slots(obj))
                if not bpy.app.background and not self.preview:
                    self.prepare_effect_setup(context, path)
                    self.needs_sun = requires_sun(path, destination)
                    self.confirmed_destination = destination
                    self.confirmed_object = obj.name
                    self.confirmed_slot = obj.active_material_index if self.material_scope == "ACTIVE" else -1
                    return context.window_manager.invoke_props_dialog(self, title="Apply MME Effect",
                                                                      confirm_text="Apply Effect", width=480)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        required = self.needs_sun
        needs_sun = confirmed and required and not self.light and first_sun(context.scene) is None
        if not needs_sun:
            return self.apply_effect(context, obj, path, self.units, destination=destination)
        if not self.create_sun:
            self.report({"ERROR"}, "This shader requires a Sun for its vertex deformation.")
            return {"CANCELLED"}

        data = bpy.data.lights.new("MME Sun", "SUN")
        sun = bpy.data.objects.new("MME Sun", data)
        result = {"CANCELLED"}
        try:
            context.scene.collection.objects.link(sun)
            sun.rotation_euler = Vector(DEFAULT_LIGHT_DIRECTION).to_track_quat("-Z", "Y").to_euler()
            context.view_layer.update()
            result = self.apply_effect(context, obj, path, self.units, destination=destination)
            return result
        finally:
            if "FINISHED" not in result:
                bpy.data.objects.remove(sun, do_unlink=True)
                bpy.data.lights.remove(data)


class NINESYNC_FX_OT_middle_remove(bpy.types.Operator, _MiddleMesh):
    bl_idname = "ninesync_fx.middle_remove"
    bl_label = "Remove Experimental MME FX from Model"
    bl_options = {"REGISTER", "UNDO"}

    target: EnumProperty(name="Destination", items=(
        *_TARGETS, (RENDER, "Saved Scene Effect", "Remove a saved scene-render assignment"),
    ))

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        obj = context.object
        try:
            remove(obj, self.target, scene=context.scene, slot=obj.active_material_index)
        except (FxError, RuntimeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


class NINESYNC_FX_OT_middle_retarget(bpy.types.Operator, _MiddleMesh):
    bl_idname = "ninesync_fx.middle_retarget"
    bl_label = "Retarget Experimental MME Controller"
    bl_options = {"REGISTER", "UNDO"}

    target: EnumProperty(name="Destination", items=_TARGETS)
    name: StringProperty(name="FX Controller Name")
    replacement: StringProperty(name="Replacement Object")

    def invoke(self, context, event):
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, "target")
        self.layout.prop(self, "name")
        self.layout.prop_search(self, "replacement", context.scene, "objects")

    def execute(self, context):
        obj = context.object
        try:
            retarget(obj, self.target, self.name, context.scene.objects.get(self.replacement),
                     scene=context.scene, slot=obj.active_material_index)
        except (FxError, RuntimeError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        return {"FINISHED"}


def menu_middle_effects(self, context):
    if _MiddleMesh.poll(context):
        self.layout.separator()
        self.layout.operator("ninesync_fx.middle_retarget")
        self.layout.operator("ninesync_fx.middle_remove")
