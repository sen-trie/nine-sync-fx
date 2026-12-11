"""Apply and manage effects on existing Blender meshes."""

from pathlib import Path

import bpy
from bpy.props import BoolProperty, EnumProperty, FloatProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper
from mathutils import Vector

from ... import hooks
from ...fx.errors import FxError, FxUnsupported
from ...runtime.live_fx.analysis import DEFORM, MATERIAL, analyze
from ...runtime.live_fx.compiler import DEFAULT_LIGHT_DIRECTION, has_sphere_map, is_mmd_material
from ...runtime.live_fx.material_morphs import model_root
from ...runtime.live_fx.targets import AUTO, ORIGINAL, _source_image, apply, remove, retarget
from ...runtime.live_fx.render_policy import require_live_effect
from ...runtime.progress import mme_progress_begin, mme_progress_end, mme_progress_step, mme_progress_within
from .model_effect_setup import EffectSetup, requires_sun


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


def _material_analysis(obj, path, index):
    material = obj.material_slots[index].material if index < len(obj.material_slots) else None
    original = material.get(ORIGINAL, material) if material else None
    mmd = is_mmd_material(original)
    flags = ({"UseTexture": _source_image(original, None) is not None,
              "UseSphereMap": has_sphere_map(original), "UseToon": mmd} if original else None)
    return analyze(path, index, material_flags=flags), mmd


def material_camera_inputs(obj, path, slots):
    inputs = set()
    for index in slots:
        facts, mmd = _material_analysis(obj, path, index)
        if MATERIAL in facts.targets:
            inputs.update(camera_input for camera_input in facts.camera_inputs
                          if camera_input != "WORLDVIEWPROJECTION" or mmd)
    return tuple(sorted(inputs))


def material_supports_light_object(obj, path, slots):
    for index in slots:
        facts, _mmd = _material_analysis(obj, path, index)
        if MATERIAL in facts.targets and facts.uses_light_object:
            return True
    return False


def automatic_destination(obj, path, slots):
    # Choose from the authored passes before confirmation. A compile or
    # controller error after confirmation must not change the destination.
    candidates = []
    for index in slots or [0]:
        facts, _mmd = _material_analysis(obj, path, index)
        if MATERIAL in facts.targets:
            return MATERIAL
        candidates.append(facts)
    require_live_effect(path)
    if DEFORM in analyze(path, destination=DEFORM).targets:
        return DEFORM
    if any(DEFORM in facts.targets for facts in candidates):
        return DEFORM
    raise FxUnsupported(" ".join(candidates[0].problems) or "No supported FX destination for this mesh.")


class _EffectMesh:
    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "MESH" and context.object.mode == "OBJECT"


class ModelEffectOptions(EffectSetup):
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

    def apply_material_slots(self, context, obj, path, units, light, slots, bindings=None, *, created_sun=None):
        failures = {}
        warnings = set()
        applied_slots = []
        owns_progress = mme_progress_begin(context, f"Applying {Path(path).name}", len(slots))
        try:
            for step, index in enumerate(slots):
                name = obj.material_slots[index].name if 0 <= index < len(obj.material_slots) else str(index)
                if owns_progress:
                    mme_progress_step(step, name)
                try:
                    result = apply(obj, path, MATERIAL, scene=context.scene, slot=index, units=units,
                                   light=light, force_rebuild=self.force_rebuild,
                                   bindings=bindings)
                    warnings.update(result.warnings)
                    applied_slots.append(index)
                except (FxError, OSError, RuntimeError, ValueError) as error:
                    failures.setdefault(str(error), []).append(name)
                if owns_progress:
                    mme_progress_within(1.0)
        finally:
            if owns_progress:
                mme_progress_end()
        for warning in sorted(warnings):
            self.report({"WARNING"}, warning)
        successes = len(applied_slots)
        if successes:
            from ..panels.fx_materials import configure_shared_passes

            configure_shared_passes(obj, context, created_sun=created_sun, applied_slots=applied_slots)
        for error, names in failures.items():
            affected = names[0] if len(names) == 1 else f"{len(names)} material slots"
            self.report({"WARNING" if successes else "ERROR"}, f"{affected}: {error}")
        self.report({"INFO" if successes else "ERROR"}, f"Applied to {successes} of {len(slots)} material slots.")
        return {"FINISHED"} if successes else {"CANCELLED"}

    def selected_slots(self, obj):
        if self.material_scope == "ALL":
            return [index for index, slot in enumerate(obj.material_slots) if slot.material]
        return [obj.active_material_index if self.slot == -1 else self.slot]

    def apply_effect(self, context, obj, path, units, destination=None, bindings=None, *, light_object=None):
        slot = (obj.active_material_index if obj else 0) if self.slot == -1 else self.slot
        destination = destination or (MATERIAL if self.target == AUTO else self.target)
        bindings = {**self.controller_objects(context.scene), **(bindings or {})} or None
        try:
            if self.preview:
                facts = analyze(path, slot if destination == MATERIAL else 0,
                                destination=destination if destination in (MATERIAL, DEFORM) else None)
                targets = facts.targets
                found = "Candidates: " + ", ".join(targets) if targets else "No supported FX destination"
                if not context.scene.camera and destination == MATERIAL:
                    camera_inputs = material_camera_inputs(obj, path, self.selected_slots(obj))
                    if camera_inputs:
                        found += " | Active scene camera may be required: " + ", ".join(camera_inputs)
                if facts.controller_refs:
                    found += " | Controllers " + ", ".join(f"{name} / {item}" for _, name, item, _ in facts.controller_refs)
                self.report({"INFO"}, " | ".join((found, *facts.problems)))
                return {"CANCELLED"}
            if destination != MATERIAL:
                require_live_effect(path)
            light = light_object or context.scene.objects.get(self.light)
            if self.light and light is None:
                raise FxUnsupported(f"Light direction source {self.light!r} is outside this scene.")
            if light is None:
                light = first_sun(context.scene)
            if obj is not None and destination == MATERIAL:
                slots = self.selected_slots(obj)
                if not slots:
                    raise FxUnsupported("The object has no materials to apply this effect to.")
                return self.apply_material_slots(context, obj, path, units, light, slots, bindings,
                                                 created_sun=light_object)
            result = apply(obj, path, destination, scene=context.scene, slot=slot, units=units,
                           light=light, force_rebuild=self.force_rebuild,
                           bindings=bindings)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        for warning in result.warnings:
            self.report({"WARNING"}, warning)
        self.report({"INFO"}, f"{result.status.title()} | " + ("Applied" if result.rebuilt else "Up to date"))
        return {"FINISHED"}


class NINESYNC_FX_OT_cancel_material_confirmation(bpy.types.Operator):
    bl_idname = "ninesync_fx.cancel_material_confirmation"
    bl_label = "Cancel"
    bl_options = {"INTERNAL"}

    def execute(self, context):
        return {"FINISHED"}


class NINESYNC_FX_OT_apply_effect(bpy.types.Operator, ModelEffectOptions, ImportHelper, _EffectMesh):
    bl_idname = "ninesync_fx.apply_effect"
    bl_label = "Apply Effect to Selected Mesh"
    bl_description = "Apply an MME effect to the selected mesh"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".fx"
    check_extension = False
    filter_glob: StringProperty(default="*.fx", options={"HIDDEN"})
    target: EnumProperty(items=(*_TARGETS, (AUTO, "Automatic", "Choose the FX destination")), default=AUTO)
    units: FloatProperty(name="Scale", default=0.08, min=0.000001, precision=4)
    create_sun: BoolProperty(name="Create Sun", description="Add a Sun for this effect if the scene has none",
                             default=True, options={"SKIP_SAVE"})
    create_material_sun: BoolProperty(name="Create and Bind Sun",
                                      description="Add a new Sun and bind it as this material effect's MMD light source",
                                      options={"SKIP_SAVE"})
    material_light_available: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_destination: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_object: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_slot: IntProperty(options={"HIDDEN", "SKIP_SAVE"}, default=-1)
    submit_material_dialog: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    needs_sun: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    camera_notice: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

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
                self.layout.label(text="Apply MME Effect")
                self.layout.separator(type="LINE")
                selection = "all material slots" if self.material_scope == "ALL" else "the active material slot"
                self.layout.label(text=f"{path} will convert {selection} to MME FX.")
            elif destination == DEFORM:
                self.layout.label(text=f"{path} will add mesh deformation.")
            self.layout.label(text=self.confirmed_object, icon="OBJECT_DATA")
            if self.camera_notice and context.scene.camera is None:
                notice = self.layout.column(align=True)
                notice.alert = True
                notice.label(text="This effect reads scene camera inputs.", icon="ERROR")
                notice.label(text="Set the active camera in Scene Properties before applying.")
            if destination == MATERIAL and self.material_light_available:
                self.layout.prop(self, "create_material_sun")
            if self.needs_sun and not self.light and first_sun(context.scene) is None:
                self.layout.prop(self, "create_sun")
            self.draw_setup(self.layout, context.scene)
            if destination == MATERIAL:
                self.draw_material_confirmation()
            return
        self.draw_effect_options(context)
        self.layout.prop(self, "units")

    def draw_material_confirmation(self):
        self.layout.separator()
        buttons = self.layout.row(align=True)
        buttons.operator_context = "EXEC_DEFAULT"
        # Draw each action separately to control the order on Windows as well.
        buttons.template_popup_confirm(NINESYNC_FX_OT_cancel_material_confirmation.bl_idname,
                                       text="Cancel", cancel_text="", cancel_default=True)
        confirm = buttons.template_popup_confirm(self.bl_idname, text="Apply Effect", cancel_text="")
        confirm.submit_material_dialog = True
        options = self.material_confirmation_options()
        bindings = options.pop("setup_bindings")
        for field, value in options.items():
            setattr(confirm, field, value)
        for binding in bindings:
            item = confirm.setup_bindings.add()
            item.name, item.object = binding["name"], binding["object"]

    def material_confirmation_options(self):
        options = {field: getattr(self, field) for field in (
            "filepath", "units", "light", "slot", "material_scope", "force_rebuild", "confirmed_destination",
            "confirmed_object", "confirmed_slot", "confirmation_deadline", "create_material_sun",
            "material_light_available", "needs_sun", "create_sun", "camera_notice",
        )}
        options["setup_bindings"] = [{"name": item.name, "object": item.object} for item in self.setup_bindings]
        return options

    def execute(self, context):
        if self.submit_material_dialog:
            options = self.material_confirmation_options()
            window = context.window

            def apply_after_popup():
                with bpy.context.temp_override(window=window):
                    try:
                        bpy.ops.ninesync_fx.apply_effect("EXEC_DEFAULT", **options)
                    except RuntimeError as error:
                        # Blender already records the operator's error as a report.
                        if not str(error).startswith("Error: "):
                            raise

            # Compilation can redraw the window. Let Blender close the popup first.
            bpy.app.timers.register(apply_after_popup)
            return {"CANCELLED"}
        obj = context.object
        path = bpy.path.abspath(self.filepath)
        confirmed = bool(self.confirmed_destination)
        if confirmed and self.file_confirmation_pending():
            return self.invoke_file_confirmation(context, title="Apply MME Effect",
                                                 confirm_text="Apply Effect", width=480, from_browser=False,
                                                 custom_buttons=self.confirmed_destination == MATERIAL)
        try:
            if confirmed:
                if obj.name != self.confirmed_object or (self.confirmed_slot >= 0
                        and obj.active_material_index != self.confirmed_slot):
                    raise FxUnsupported("The selected object or material slot changed. Apply the effect again.")
                destination = self.confirmed_destination
                self.confirmed_destination = ""
            else:
                destination = self.target
                if not self.preview and destination == AUTO:
                    destination = automatic_destination(obj, path, self.selected_slots(obj))
            show_confirmation = not confirmed and not bpy.app.background and not self.preview
            slots = self.selected_slots(obj) if destination == MATERIAL else ()
            material_light = (
                destination == MATERIAL and not self.preview and not self.light
                and (show_confirmation or self.create_material_sun) and material_supports_light_object(obj, path, slots)
            )
            if show_confirmation:
                self.material_light_available = material_light
                self.camera_notice = not context.scene.camera and bool(material_camera_inputs(obj, path, slots))
                self.prepare_effect_setup(context, path)
                self.needs_sun = requires_sun(path, destination)
                self.confirmed_destination = destination
                self.confirmed_object = obj.name
                self.confirmed_slot = obj.active_material_index if self.material_scope == "ACTIVE" else -1
                return self.invoke_file_confirmation(context, title="Apply MME Effect",
                                                     confirm_text="Apply Effect", width=480,
                                                     custom_buttons=destination == MATERIAL)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        needs_sun = confirmed and self.needs_sun and not self.light and first_sun(context.scene) is None
        if needs_sun and not self.create_sun:
            self.report({"ERROR"}, "This shader requires a Sun for its vertex deformation.")
            return {"CANCELLED"}
        if not (needs_sun or (material_light and self.create_material_sun)):
            return self.apply_effect(context, obj, path, self.units, destination=destination)

        data = bpy.data.lights.new("MME Sun", "SUN")
        sun = bpy.data.objects.new("MME Sun", data)
        result = {"CANCELLED"}
        try:
            context.scene.collection.objects.link(sun)
            sun.rotation_euler = Vector(DEFAULT_LIGHT_DIRECTION).to_track_quat("-Z", "Y").to_euler()
            context.view_layer.update()
            result = self.apply_effect(context, obj, path, self.units, destination=destination, light_object=sun)
            return result
        finally:
            if "FINISHED" not in result:
                bpy.data.objects.remove(sun, do_unlink=True)
                bpy.data.lights.remove(data)


class NINESYNC_FX_OT_remove_effect(bpy.types.Operator, _EffectMesh):
    bl_idname = "ninesync_fx.remove_effect"
    bl_label = "Remove Effect"
    bl_options = {"REGISTER", "UNDO"}

    target: EnumProperty(name="Destination", items=(
        *_TARGETS,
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


class NINESYNC_FX_OT_retarget_fx_controller(bpy.types.Operator, _EffectMesh):
    bl_idname = "ninesync_fx.retarget_fx_controller"
    bl_label = "Retarget FX Controller"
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


def menu_model_effects(self, context):
    if _EffectMesh.poll(context):
        self.layout.separator()
        self.layout.operator("ninesync_fx.retarget_fx_controller")
        self.layout.operator("ninesync_fx.remove_effect")
