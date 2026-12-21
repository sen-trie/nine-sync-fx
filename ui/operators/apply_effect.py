"""Apply and manage effects on existing Blender meshes."""

import json
from functools import lru_cache
from pathlib import Path
from textwrap import wrap

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper
from mathutils import Vector

from ... import hooks
from ...fx.errors import FxError, FxUnsupported
from ...runtime.live_fx.analysis import DEFORM, MATERIAL, analyze
from ...runtime.live_fx.compiler import DEFAULT_LIGHT_DIRECTION, has_sphere_map, is_mmd_material, material_toon_image
from ...runtime.live_fx.material_morphs import model_root
from ...runtime.live_fx.targets import AUTO, ORIGINAL, _source_image, apply, material_batch, remove, retarget
from ...runtime.live_fx.render_policy import require_live_effect
from ...runtime.progress import mme_progress_begin, mme_progress_end, mme_progress_step, mme_progress_within
from .model_effect_setup import EffectSetup, NineSyncFXMaterialChoice, TRANSIENT
from ...runtime.live_fx.targets import deformation_requires_sun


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


def _material_analysis(obj, path, index, pass_type=None):
    material = obj.material_slots[index].material if index < len(obj.material_slots) else None
    original = material.get(ORIGINAL, material) if material else None
    mmd = is_mmd_material(original)
    flags = ({"UseTexture": _source_image(original, None) is not None,
              "UseSphereMap": has_sphere_map(original), "UseToon": mmd} if original else None)
    return analyze(path, index, material_flags=flags, mmd_camera=mmd, pass_type=pass_type), mmd


def needs_toon_fallback(plan, path, pass_type=None):
    for mesh, slots in plan:
        for index in slots:
            if not 0 <= index < len(mesh.material_slots):
                continue
            mat = mesh.material_slots[index].material
            if not mat or material_toon_image(mat.get(ORIGINAL, mat)):
                continue
            facts, _ = _material_analysis(mesh, path, index, pass_type)
            if any(g.semantic in {"MATERIALTOONTEXTURE", "TOONCOLOR"} for g in facts.program.globals.values()):
                return True
    return False


def material_camera_inputs(obj, path, slots, pass_type=None):
    inputs = set()
    for index in slots:
        facts, mmd = _material_analysis(obj, path, index, pass_type)
        if MATERIAL in facts.targets:
            inputs.update(camera_input for camera_input in facts.camera_inputs
                          if camera_input != "WORLDVIEWPROJECTION" or mmd)
    return tuple(sorted(inputs))


def material_supports_light_object(obj, path, slots, pass_type=None):
    for index in slots:
        facts, _mmd = _material_analysis(obj, path, index, pass_type)
        if MATERIAL in facts.targets and facts.uses_light_object:
            return True
    return False


def automatic_destination(obj, path, slots, pass_type=None):
    # Choose from the authored passes before confirmation. A compile or
    # controller error after confirmation must not change the destination.
    candidates = []
    for index in slots or [0]:
        facts, _mmd = _material_analysis(obj, path, index, pass_type)
        if MATERIAL in facts.targets:
            return MATERIAL
        candidates.append(facts)
    require_live_effect(path)
    if DEFORM in analyze(path, destination=DEFORM).targets:
        return DEFORM
    if any(DEFORM in facts.targets for facts in candidates):
        return DEFORM
    raise FxUnsupported(" ".join(candidates[0].problems) or "No supported FX destination for this mesh.")


def selected_meshes(context):
    return [o for o in context.selected_objects
            if o.type == "MESH" and o.mode == "OBJECT" and not o.library and not o.override_library]


class _EffectMesh:
    @classmethod
    def poll(cls, context):
        return context.object is not None and context.object.type == "MESH" and context.object.mode == "OBJECT"


def run_after_popup(context, operator, options, error_title):
    window = context.window

    def apply_after_popup():
        with bpy.context.temp_override(window=window):
            try:
                operator("EXEC_DEFAULT", **options)
            except RuntimeError as error:
                # A timer has no invoking UI to display the operator's reports.
                messages = str(error).strip().splitlines()

                def draw_error(menu, context):
                    for message in messages:
                        for line in wrap(message.removeprefix("Error: "), width=85):
                            menu.layout.label(text=line)

                bpy.context.window_manager.popup_menu(
                    draw_error, title=error_title, icon="ERROR")

    # Import and compilation can redraw the window. Let Blender close the popup first.
    bpy.app.timers.register(apply_after_popup)
    return {"CANCELLED"}


class ModelEffectOptions(EffectSetup):
    target: EnumProperty(name="Destination", default=AUTO, items=(*_TARGETS,
        (AUTO, "Automatic", "Use the standard accessory or material workflow")))
    slot: IntProperty(name="Material Slot", description="Zero-based slot index. -1 uses the active slot.", default=-1, min=-1)
    material_pass: EnumProperty(name="MMD Pass", items=(
        ("auto", "Automatic", "Use the self-shadow pass when available."),
        ("object", "Standard", "Always use the standard object pass."),
    ), default="auto")
    material_scope: EnumProperty(name="Apply To", items=(
        ("ALL", "All Materials", "Apply to every populated material slot on each target mesh"),
        ("ACTIVE", "Active Slot", "Apply to the active material slot of each target mesh"),
    ), default="ACTIVE")
    light: StringProperty(name="Light Direction Source",
                          description="Leave blank to use the scene's first Sun for mesh shading")
    preview: BoolProperty(name="Analyze Only", description="Inspect the selected source without applying an effect")
    force_rebuild: BoolProperty(name="Rebuild Generated Core")

    def invoke(self, context, event):
        if not self.properties.is_property_set("material_scope") and self.slot == -1:
            self.material_scope = "ALL"
        return super().invoke(context, event)

    def confirmation_header(self, text):
        title = self.layout.row()
        title.emboss = "NONE"
        title.label(text=text)
        self.layout.separator(type="LINE")

    def confirmation_buttons(self, text, *, enabled=True):
        self.layout.separator()
        buttons = self.layout.row(align=True)
        buttons.operator_context = "EXEC_DEFAULT"
        # A default button makes Blender anchor the entire popup to its footer.
        buttons.template_popup_confirm(NINESYNC_FX_OT_cancel_material_confirmation.bl_idname,
                                       text="Cancel", cancel_text="", cancel_default=True)
        action = buttons.row(align=True)
        action.enabled = enabled
        return action.template_popup_confirm(self.bl_idname, text=text, cancel_text="", cancel_default=True)

    def selected_pass(self):
        return None if self.material_pass == "auto" else self.material_pass

    def apply_material_slots(self, context, plan, path, units, light, bindings=None, *, created_sun=None):
        from ..panels.fx_materials import configure_shared_passes

        failures = {}
        warnings = set()
        total = sum(len(slots) for _, slots in plan)
        if not total:
            raise FxUnsupported("The selected meshes have no materials to apply this effect to.")
        toon = None
        if getattr(self, "toon_file", ""):
            toon = bpy.data.images.load(bpy.path.abspath(self.toon_file), check_existing=True)
        elif getattr(self, "toon_image", ""):
            toon = bpy.data.images.get(self.toon_image)
            if not toon:
                raise FxUnsupported("The selected toon image is no longer available.")
        owns_progress = mme_progress_begin(context, f"Applying {Path(path).name}", total)
        step = successes = objects = 0
        try:
            with material_batch() as templates:
                for obj, slots in plan:
                    applied_slots = []
                    if not slots:
                        failures.setdefault("No populated material slots", []).append(obj.name)
                    for index in slots:
                        label = obj.material_slots[index].name if 0 <= index < len(obj.material_slots) else str(index)
                        name = f"{obj.name} / {label}"
                        if owns_progress:
                            mme_progress_step(step, name)
                        try:
                            result = apply(obj, path, MATERIAL, scene=context.scene, slot=index, units=units,
                                           light=light, force_rebuild=self.force_rebuild,
                                           pass_type=self.selected_pass(),
                                           bindings=bindings, templates=templates, toon_fallback=toon)
                            warnings.update(result.warnings)
                            applied_slots.append(index)
                        except (FxError, OSError, RuntimeError, ValueError) as error:
                            failures.setdefault(str(error), []).append(name)
                        step += 1
                        if owns_progress:
                            mme_progress_within(1.0)
                    if applied_slots:
                        successes += len(applied_slots)
                        objects += 1
                        configure_shared_passes(obj, context, created_sun=created_sun, applied_slots=applied_slots)
        finally:
            if owns_progress:
                mme_progress_end()
        for warning in sorted(warnings):
            self.report({"WARNING"}, warning)
        for error, names in failures.items():
            affected = ", ".join(names[:3])
            if len(names) > 3:
                affected += f" (+{len(names) - 3} more)"
            self.report({"WARNING" if successes else "ERROR"}, f"{affected}: {error}")
        self.report({"INFO" if successes else "ERROR"},
                    f"Applied to {successes} of {total} material slots on {objects} of {len(plan)} meshes.")
        return {"FINISHED"} if successes else {"CANCELLED"}

    def selected_slots(self, obj):
        if self.material_scope == "ALL":
            return [index for index, slot in enumerate(obj.material_slots) if slot.material]
        return [obj.active_material_index if self.slot == -1 else self.slot]

    def apply_effect(self, context, obj, path, units, destination=None, bindings=None, *, light_object=None, material_plan=None):
        slot = (obj.active_material_index if obj else 0) if self.slot == -1 else self.slot
        destination = destination or (MATERIAL if self.target == AUTO else self.target)
        bindings = {**self.controller_objects(context.scene), **(bindings or {})} or None
        try:
            if self.preview:
                if destination == MATERIAL and obj is not None:
                    facts, _ = _material_analysis(obj, path, slot, self.selected_pass())
                else:
                    facts = analyze(path, destination=DEFORM if destination == DEFORM else None)
                targets = facts.targets
                found = "Candidates: " + ", ".join(targets) if targets else "No supported FX destination"
                if not context.scene.camera and destination == MATERIAL:
                    camera_inputs = material_camera_inputs(obj, path, self.selected_slots(obj), self.selected_pass())
                    if camera_inputs:
                        found += " | Active scene camera may be required: " + ", ".join(camera_inputs)
                if facts.controller_refs:
                    found += " | Controllers " + ", ".join(f"{name} / {item}" for _, name, item, _ in facts.controller_refs)
                self.report({"INFO"}, " | ".join((found, *facts.problems)))
                return {"CANCELLED"}
            # Explicit mesh deformation validates just the vertex inputs in
            # analyze(). AUTO still checks the whole effect before falling back.
            light = light_object or context.scene.objects.get(self.light)
            if self.light and light is None:
                raise FxUnsupported(f"Light direction source {self.light!r} is outside this scene.")
            if light is None:
                light = first_sun(context.scene)
            if obj is not None and destination == MATERIAL:
                plan = material_plan if material_plan is not None else [(obj, self.selected_slots(obj))]
                return self.apply_material_slots(context, plan, path, units, light, bindings,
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


@lru_cache(maxsize=32)
def _mesh_items(snapshot):
    # Keep dynamic enum strings alive for Blender.
    return [(name, name, "", "MESH_DATA", i) for i, (name, _) in enumerate(json.loads(snapshot))]


def _visible_choices(props):
    mesh = props.editing_mesh
    return [item for item in props.choices if item.mesh == mesh]


class NINESYNC_FX_OT_apply_effect(bpy.types.Operator, ModelEffectOptions, ImportHelper, _EffectMesh):
    bl_idname = "ninesync_fx.apply_effect"
    bl_label = "Apply MME Effect"
    bl_description = "Apply a material effect to one or more meshes, or deform the selected meshes"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".fx"
    check_extension = False
    filter_glob: StringProperty(default="*.fx", options={"HIDDEN"})
    target: EnumProperty(name="Destination", items=_TARGETS, default=MATERIAL, options={"SKIP_SAVE"})
    units: FloatProperty(name="Scale", default=0.08, min=0.000001, precision=4)
    create_sun: BoolProperty(name="Create Sun", description="Add a Sun for this effect if the scene has none",
                             default=True, options={"SKIP_SAVE"})
    create_material_sun: BoolProperty(name="Create and Bind Sun",
                                      description="Add a new Sun and bind it as this material effect's MMD light source",
                                      options={"SKIP_SAVE"})
    material_light_available: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    toon_notice: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    toon_image: StringProperty(name="Toon Image", options={"SKIP_SAVE"})
    toon_file: StringProperty(name="Toon File", subtype="FILE_PATH", options={"SKIP_SAVE"})
    confirmed_destination: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_object: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_slot: IntProperty(options={"HIDDEN", "SKIP_SAVE"}, default=-1)
    submit_material_dialog: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    reopen_material_dialog: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    needs_sun: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    camera_notice: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    object_scope: EnumProperty(name="Meshes", items=(
        ("ACTIVE", "Active Mesh", "Apply the effect to the active mesh only"),
        ("SELECTED", "Selected Meshes", "Apply the effect to each selected editable mesh"),
    ), default="ACTIVE", options={"SKIP_SAVE"})
    picker_meshes: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_slots: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    choices: CollectionProperty(type=NineSyncFXMaterialChoice, options=TRANSIENT)

    def mesh_items(self, context):
        return _mesh_items(self.picker_meshes) if self.picker_meshes else [("NONE", "No object", "", 0)]

    editing_mesh: EnumProperty(name="Object", items=mesh_items, options=TRANSIENT)

    def _all_selected(self):
        slots = _visible_choices(self)
        return bool(slots) and all(item.selected for item in slots)

    def _select_all(self, value):
        for item in _visible_choices(self):
            item.selected = value

    apply_all: BoolProperty(name="Apply to All", description="Toggle all materials on this object",
                            get=_all_selected, set=_select_all, options=TRANSIENT)

    def prepare_choices(self, context, plan):
        self.picker_meshes = json.dumps(self.mesh_names(context))
        self.editing_mesh = plan[0][0].name
        self.choices.clear()
        for obj, selected in plan:
            for index, slot in enumerate(obj.material_slots):
                if slot.material:
                    item = self.choices.add()
                    item.mesh, item.index = obj.name, index
                    item.name = slot.material.get(ORIGINAL, slot.material).name
                    item.selected = index in selected

    def draw_choices(self):
        from ..panels.fx_materials import draw_material_grid

        box = self.layout.box()
        header = box.split(factor=0.7)
        if len(_mesh_items(self.picker_meshes)) > 1:
            header.prop(self, "editing_mesh", text="")
        else:
            header.label(text=self.editing_mesh, icon="MESH_DATA", translate=False)
        header.prop(self, "apply_all")
        slots = _visible_choices(self)
        if slots:
            draw_material_grid(box, slots)
        else:
            box.label(text="No materials on this object")

    @staticmethod
    def mesh_selection(context):
        active = context.object
        meshes = sorted(selected_meshes(context), key=lambda o: (o != active, o.name))
        return [[o.name, o.session_uid] for o in meshes]

    def mesh_names(self, context):
        meshes = json.loads(self.picker_meshes) if self.picker_meshes else self.mesh_selection(context)
        return meshes if self.object_scope == "SELECTED" else meshes[:1]

    def draw_meshes(self, context):
        meshes = self.mesh_names(context)
        column = self.layout.column(align=True)
        column.label(text=f"Target Meshes ({len(meshes)})")
        for name, _uid in meshes:
            column.label(text=name, icon="MESH_DATA", translate=False)

    def target_meshes(self, context):
        expected = self.mesh_names(context)
        current = self.mesh_selection(context)
        if self.object_scope == "ACTIVE":
            current = current[:1]
        if not current or current[0][0] != context.object.name or expected != current:
            raise FxUnsupported("The selected meshes changed. Apply the effect again.")
        return [context.scene.objects[name] for name, _uid in expected]

    def apply_deformations(self, context, meshes, path, light):
        bindings = self.controller_objects(context.scene)
        warnings = set()
        failures = []
        owns_progress = mme_progress_begin(context, f"Applying {Path(path).name}", len(meshes))
        try:
            for index, mesh in enumerate(meshes):
                if owns_progress:
                    mme_progress_step(index, mesh.name)
                try:
                    result = apply(mesh, path, DEFORM, scene=context.scene, units=self.units,
                                   light=light, bindings=bindings, force_rebuild=self.force_rebuild)
                    warnings.update(result.warnings)
                except (FxError, OSError, RuntimeError, ValueError) as error:
                    failures.append(f"{mesh.name}: {error}")
        finally:
            if owns_progress:
                mme_progress_end()
        count = len(meshes) - len(failures)
        for warning in sorted(warnings):
            self.report({"WARNING"}, warning)
        for failure in failures:
            self.report({"WARNING" if count else "ERROR"}, failure)
        self.report({"INFO" if count else "ERROR"}, f"Applied deformation to {count} of {len(meshes)} meshes.")
        return {"FINISHED"} if count else {"CANCELLED"}

    @staticmethod
    def slot_signature(plan):
        targets = []
        for obj, slots in plan:
            materials = []
            for index in slots:
                slot = obj.material_slots[index] if 0 <= index < len(obj.material_slots) else None
                materials.append((index, slot.material.session_uid if slot and slot.material else None))
            targets.append((obj.session_uid, obj.data.session_uid, materials))
        return json.dumps(targets)

    def invoke(self, context, event):
        meshes = self.mesh_selection(context)
        if not meshes or meshes[0][0] != context.object.name:
            self.report({"ERROR"}, "Select an editable mesh as the active object.")
            return {"CANCELLED"}
        self.picker_meshes = json.dumps(meshes)
        if not self.properties.is_property_set("object_scope"):
            self.object_scope = "SELECTED" if len(meshes) > 1 else "ACTIVE"
        if not self.properties.is_property_set("units"):
            self.units = default_import_scale(context)
        self.confirmed_destination = ""
        return super().invoke(context, event)

    def draw(self, context):
        if self.confirmed_destination:
            path = Path(self.filepath).name
            destination = self.confirmed_destination
            self.confirmation_header("Apply Material Effect" if destination == MATERIAL else "Apply Mesh Deformation")
            if destination == MATERIAL:
                self.layout.label(text=path, icon="SHADERFX", translate=False)
            elif destination == DEFORM:
                self.layout.label(text=f"{path} will add mesh deformation.")
            if destination == MATERIAL:
                self.draw_choices()
                self.layout.prop(self, "material_pass")
                if self.toon_notice:
                    box = self.layout.box()
                    box.label(text="Toon texture missing on some materials", icon="INFO")
                    box.label(text="Choose a fallback image or file. Existing toon textures stay unchanged.")
                    if not self.toon_file:
                        box.prop_search(self, "toon_image", bpy.data, "images")
                    if not self.toon_image:
                        box.prop(self, "toon_file")
            else:
                self.draw_meshes(context)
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
            self.draw_effect_confirmation(destination)
            return
        if self.target == DEFORM:
            self.layout.label(text="Apply Mesh Deformation")
            self.layout.label(text="Keeps existing materials.")
        else:
            self.layout.label(text="Apply Material Effect")
        self.layout.prop(self, "object_scope")
        self.draw_meshes(context)
        self.layout.prop(self, "units")

    def draw_effect_confirmation(self, destination):
        if destination == MATERIAL:
            count = sum(item.selected for item in self.choices)
            confirm = self.confirmation_buttons(f"Apply Effect ({count})", enabled=count > 0)
        else:
            confirm = self.confirmation_buttons("Apply Deformation")
        confirm.submit_material_dialog = True
        options = self.material_confirmation_options()
        for choice in options.pop("choices"):
            item = confirm.choices.add()
            for key, value in choice.items():
                setattr(item, key, value)
        bindings = options.pop("setup_bindings")
        for field, value in options.items():
            setattr(confirm, field, value)
        for binding in bindings:
            item = confirm.setup_bindings.add()
            item.name, item.object = binding["name"], binding["object"]

    def material_confirmation_options(self):
        options = {field: getattr(self, field) for field in (
            "filepath", "target", "units", "light", "slot", "material_scope", "material_pass", "force_rebuild", "confirmed_destination",
            "confirmed_object", "confirmed_slot", "object_scope", "picker_meshes", "confirmed_slots",
            "confirmation_deadline", "create_material_sun",
            "toon_notice", "toon_image", "toon_file",
            "material_light_available", "needs_sun", "create_sun", "camera_notice",
        )}
        options["choices"] = [dict(mesh=c.mesh, index=c.index, name=c.name, selected=c.selected)
                              for c in self.choices]
        options["setup_bindings"] = [{"name": item.name, "object": item.object} for item in self.setup_bindings]
        return options

    def execute(self, context):
        if self.submit_material_dialog:
            # Classify the click before the timer can outlive the double-click interval.
            early_click = self.file_confirmation_pending()
            options = self.material_confirmation_options()
            options["reopen_material_dialog"] = early_click
            return run_after_popup(context, bpy.ops.ninesync_fx.apply_effect, options,
                                   "Could not apply " + Path(self.filepath).name)
        obj = context.object
        path = bpy.path.abspath(self.filepath)
        confirmed = bool(self.confirmed_destination)
        if confirmed and (self.reopen_material_dialog or self.file_confirmation_pending()):
            self.reopen_material_dialog = False
            return self.invoke_file_confirmation(context, width=480, from_browser=False)
        try:
            if confirmed:
                if obj.name != self.confirmed_object or (self.confirmed_slot >= 0
                        and obj.active_material_index != self.confirmed_slot):
                    raise FxUnsupported("The selected object or material slot changed. Apply the effect again.")
                destination = self.confirmed_destination
                self.confirmed_destination = ""
            else:
                destination = self.target
            show_confirmation = not confirmed and not bpy.app.background and not self.preview
            meshes = self.target_meshes(context)
            plan = [(mesh, self.selected_slots(mesh)) for mesh in meshes] if destination == MATERIAL else []
            if confirmed and self.confirmed_slots and self.slot_signature(plan) != self.confirmed_slots:
                raise FxUnsupported("The target material slots changed. Apply the effect again.")
            if confirmed and destination == MATERIAL and self.choices:
                selected = {mesh.name: [] for mesh, _ in plan}
                for item in self.choices:
                    if item.selected:
                        selected[item.mesh].append(item.index)
                plan = [(mesh, selected[mesh.name]) for mesh, _ in plan if selected[mesh.name]]
                if not plan:
                    raise FxUnsupported("Select at least one material.")
            if show_confirmation and destination == MATERIAL:
                self.prepare_choices(context, plan)
                # Snapshot all populated slots, including initially unchecked choices.
                self.material_scope = "ALL"
                plan = [(mesh, self.selected_slots(mesh)) for mesh in meshes]
            material_light = (
                destination == MATERIAL and not self.preview and not self.light
                and (show_confirmation or self.create_material_sun) and any(
                    material_supports_light_object(mesh, path, slots, self.selected_pass()) for mesh, slots in plan)
            )
            if show_confirmation:
                self.toon_notice = destination == MATERIAL and needs_toon_fallback(plan, path, self.selected_pass())
                self.material_light_available = material_light
                self.confirmed_slots = self.slot_signature(plan)
                self.camera_notice = not context.scene.camera and any(
                    material_camera_inputs(mesh, path, slots, self.selected_pass()) for mesh, slots in plan)
                self.prepare_effect_setup(context, path)
                self.needs_sun = (
                    destination == DEFORM and not self.light and first_sun(context.scene) is None
                    and deformation_requires_sun(path, meshes, context.scene, self.units)
                )
                self.confirmed_destination = destination
                self.confirmed_object = obj.name
                self.confirmed_slot = obj.active_material_index if destination == MATERIAL and self.material_scope == "ACTIVE" else -1
                return self.invoke_file_confirmation(context, width=480)
        except (FxError, OSError, RuntimeError, ValueError) as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}
        needs_sun = confirmed and self.needs_sun and not self.light and first_sun(context.scene) is None
        if needs_sun and not self.create_sun:
            self.report({"ERROR"}, "This shader requires a Sun for its vertex deformation.")
            return {"CANCELLED"}
        def apply_targets(sun=None):
            if destination == DEFORM and len(meshes) > 1 and not self.preview:
                light = sun or context.scene.objects.get(self.light)
                if self.light and light is None:
                    self.report({"ERROR"}, f"Light direction source {self.light!r} is outside this scene.")
                    return {"CANCELLED"}
                return self.apply_deformations(context, meshes, path, light or first_sun(context.scene))
            return self.apply_effect(context, obj, path, self.units, destination=destination,
                                     light_object=sun, material_plan=plan)

        if not (needs_sun or (material_light and self.create_material_sun)):
            return apply_targets()

        data = bpy.data.lights.new("MME Sun", "SUN")
        sun = bpy.data.objects.new("MME Sun", data)
        result = {"CANCELLED"}
        try:
            context.scene.collection.objects.link(sun)
            sun.rotation_euler = Vector(DEFAULT_LIGHT_DIRECTION).to_track_quat("-Z", "Y").to_euler()
            context.view_layer.update()
            result = apply_targets(sun)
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
