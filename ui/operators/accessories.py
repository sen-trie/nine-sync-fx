import bpy
import json
import os
import traceback
from pathlib import Path
from bpy.app.translations import pgettext_rpt as rpt_
from bpy.props import BoolProperty, CollectionProperty, FloatProperty, StringProperty
from bpy.types import Operator, OperatorFileListElement
from bpy_extras.io_utils import ImportHelper

from ... import hooks
from ...accessories.standalone_import import import_plain_accessory, import_standalone_accessory, standalone_accessory
from ...common.animation import iter_fcurves
from ...common.constants import (
    MME_UNSUPPORTED_PROP,
    NINESYNC_NAME,
    REPORT_LOG_LINES,
    REPORT_TEXT_NAME,
)
from ...common.log import (
    LOG_TEXT_NAME,
    log,
)
from ...common.scene_utils import (
    redact_paths,
    redraw_all,
    short_text,
)
from ...fx.errors import FxError, FxUnsupported
from ...fx.loader import fx_parse_file
from ...runtime.live_fx.analysis import DEFORM, analyze
from ...runtime.live_fx.render_policy import require_live_effect
from ...runtime.live_fx.morph_controls import bind_morphs, can_bind, effect_shape_keys, save_morph_controls
from ...runtime.effect_files import mme_find_effect
from ...runtime.live_fx.targets import AUTO
from ..helpers import accessory_visibility_keyed
from ..hook_entry import (
    clean_hook,
    report_hook,
)
from ..relink import refuse_if_outdated
from .apply_effect import ModelEffectOptions, _EffectMesh, automatic_destination, default_import_scale, run_after_popup
from ...runtime.inputs.controls_resolve import accessory_self_reference
from .model_effect_setup import companion_effect, matching_model, shader_controls


class NINESYNC_FX_OT_key_accessory_visibility(Operator):
    bl_idname = "ninesync_fx.key_accessory_visibility"
    bl_label = "Keyframe Visibility"
    bl_description = "Insert a visibility keyframe (Hide in Viewport and Disable in Renders) on this accessory's meshes at the current frame. Click on a keyed frame to remove the key"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    root_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        root = bpy.data.objects.get(self.root_name)
        if root is None:
            return {"CANCELLED"}
        frame = context.scene.frame_current
        remove = accessory_visibility_keyed(root, frame)
        for child in root.children:
            for path in ("hide_viewport", "hide_render"):
                if remove:
                    try:
                        child.keyframe_delete(path, frame=frame)
                    except RuntimeError:
                        pass
                else:
                    child.keyframe_insert(path, frame=frame)
            anim = child.animation_data
            if anim is not None and anim.action is not None:
                for fcurve in iter_fcurves(anim.action):
                    if fcurve.data_path in ("hide_viewport", "hide_render"):
                        for point in fcurve.keyframe_points:
                            point.interpolation = "CONSTANT"
        redraw_all()
        return {"FINISHED"}


class NINESYNC_FX_OT_import_accessory(Operator, ModelEffectOptions, ImportHelper):
    bl_idname = "import_scene.ninesync_fx_accessory"
    bl_label = "Import MMD Accessory"
    bl_description = "Import an MMD accessory mesh and optionally build its companion effect"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".x"
    check_extension = False
    filter_glob: StringProperty(default="*.x", options={"HIDDEN"})
    files: CollectionProperty(type=OperatorFileListElement, options={"HIDDEN", "SKIP_SAVE"})
    directory: StringProperty(subtype="DIR_PATH", options={"HIDDEN", "SKIP_SAVE"})
    scale: FloatProperty(
        name="Scale",
        description="Size multiplier, matching mmd_tools' import scale (0.08 by default)",
        default=0.08,
        min=0.0001,
        soft_max=10.0,
    )
    use_effect: BoolProperty(
        name="MME Effect",
        description="Apply the companion MME effect when importing an .x file",
        default=True,
    )
    effect_path: StringProperty(
        name="Effect File",
        description="Effect (.fx) to use instead of the one next to the .x. Leave empty to look it up",
        subtype="FILE_PATH",
    )
    show_confirmation: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    submit_accessory: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    reopen_accessory: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_path: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmed_effect: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    confirmation_summary: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    companion_model: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    companion_control: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    companion_mesh: StringProperty(name="Model Mesh", options={"SKIP_SAVE"})
    companion_destination: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    bind_shape_keys: BoolProperty(
        name="Bind Shape Keys to Accessory",
        description="Drive the effect's unanimated shape keys from keyframeable accessory controls",
        options={"SKIP_SAVE"},
    )

    def invoke(self, context, event):
        if not self.properties.is_property_set("scale"):
            self.scale = default_import_scale(context)
        self.show_confirmation = True
        self.confirmed = False
        return super().invoke(context, event)

    def draw(self, context):
        layout = self.layout
        if self.confirmed:
            self.confirmation_header("Import MMD Accessory")
            self.draw_accessory_summary(context)
            # Blender also draws this operator in Adjust Last Operation.
            if not getattr(self, "_reviewing_accessory", False):
                return
            confirm = self.confirmation_buttons("Import Accessory")
            # Popup confirmation executes a fresh operator. Preserve the file
            # selection, controller edits and original double-click deadline.
            for key, value in self.as_keywords(ignore=("files", "setup_bindings")).items():
                setattr(confirm, key, value)
            confirm.submit_accessory = True
            for file in self.files:
                confirm.files.add().name = file.name
            for binding in self.setup_bindings:
                item = confirm.setup_bindings.add()
                item.name, item.object = binding.name, binding.object
            return
        layout.prop(self, "scale")
        layout.prop(self, "use_effect")

    def draw_accessory_summary(self, context):
        layout = self.layout
        if not self.confirmed_path:
            layout.label(text=f"Import {len(self.files)} accessories.")
            for line in self.confirmation_summary.splitlines():
                layout.label(text=line)
            return
        layout.label(text=Path(self.confirmed_path).name, icon="IMPORT")
        if not self.confirmed_effect:
            layout.label(text="Import the accessory mesh.")
            return
        effect = Path(self.confirmed_effect).name
        if self.companion_model:
            if self.companion_mesh:
                layout.label(text=f"Import the controller and bind {effect} to {self.companion_model}.")
            else:
                layout.label(text=f"Import {self.companion_model} first, then select its mesh.", icon="INFO")
            layout.prop_search(self, "companion_mesh", context.scene, "objects")
            if self.companion_destination == DEFORM:
                layout.label(text="Live Geometry Nodes preview in the viewport.")
            mesh = context.scene.objects.get(self.companion_mesh)
            if mesh and mesh.type == "MESH":
                keys = effect_shape_keys(context.scene, mesh, self.confirmed_effect)
                if keys:
                    bindable = sum(can_bind(key) for key in keys.values())
                    row = layout.row()
                    row.enabled = bindable > 0
                    row.prop(self, "bind_shape_keys")
                    if bindable < len(keys):
                        layout.label(text="Existing shape-key animation and drivers are kept.", icon="INFO")
        else:
            layout.label(text=f"Import the accessory and apply {effect}.")
        self.draw_setup(layout, context.scene)

    def effect_for_accessory(self, context, path, effect_path):
        if not self.use_effect:
            return "", "", ""
        source = effect_path or mme_find_effect(standalone_accessory(path, ""), path, context.scene.ninesync_fx, None)
        source, model, control = (source, "", "") if source else companion_effect(path)
        if source:
            require_live_effect(source)
        return source, model, control

    def prepare_confirmation(self, context, paths, effect_path):
        plans = [(path, *self.effect_for_accessory(context, path, effect_path)) for path in paths]
        if len(plans) > 1:
            if any(model or (source and any(
                    not accessory_self_reference(name, path)
                    for name in shader_controls(fx_parse_file(str(source)))))
                   for path, source, model, _ in plans):
                raise FxUnsupported("Import accessories with controller bindings one at a time.")
            self.confirmed_path = ""
            self.confirmation_summary = "\n".join(
                f"{Path(path).name}  →  {Path(source).name}" if source else Path(path).name
                for path, source, _, _ in plans)
        else:
            path, source, model, control = plans[0]
            self.confirmed_path = path
            self.confirmed_effect = source
            self.companion_model = model
            self.companion_control = control
            self.companion_destination = ""
            if model:
                mesh = matching_model(context, model)
                self.companion_mesh = mesh.name if mesh else ""
                if self.target != AUTO:
                    self.companion_destination = self.target
                elif DEFORM in analyze(source, destination=DEFORM).targets:
                    self.companion_destination = DEFORM
            if source:
                excluded = {control}
                if not model:
                    excluded.update(name for name in shader_controls(fx_parse_file(str(source)))
                                    if accessory_self_reference(name, path))
                self.prepare_effect_setup(context, source, excluded)
        self.confirmed = True
        self._reviewing_accessory = True
        return self.invoke_file_confirmation(context, width=505)

    def import_with_destination(self, context, path, effect_path, *, model=None, control="",
                                destination=None):
        source = effect_path or mme_find_effect(standalone_accessory(path, ""), path, context.scene.ninesync_fx, None)
        if not source or not os.path.isfile(source):
            raise FxUnsupported("No .fx file found for this accessory. Select an Effect File or disable MME Effect.")
        if self.preview:
            return self.apply_effect(context, None, source, self.scale)
        keys = effect_shape_keys(context.scene, model, source) if control and model else {}
        root = import_plain_accessory(context, path, self.scale)
        children = list(root.children_recursive)
        meshes = [child for child in children if child.type == "MESH"]
        result = {"CANCELLED"}
        try:
            if model is None and len(meshes) != 1:
                raise FxUnsupported("This destination needs an accessory with one mesh. Import it without an effect and select a mesh.")
            mesh = model if model is not None else meshes[0]
            if control:
                for child in meshes:
                    child.hide_render = True
                    child.hide_set(True)
            root["mmd_bridge_accessory"] = True
            root["mme_tr"] = 1.0
            result = self.apply_effect(context, mesh, source, self.scale,
                                       destination=destination, bindings={control: root} if control else None)
            if "FINISHED" in result and control:
                if self.bind_shape_keys:
                    try:
                        bind_morphs(root, keys)
                    except (TypeError, RuntimeError, ValueError) as error:
                        self.report({"WARNING"}, f"Could not bind shape keys: {error}")
                save_morph_controls(mesh, root, source, keys)
            if "FINISHED" in result and mesh.name in context.view_layer.objects:
                for selected in context.selected_objects:
                    selected.select_set(False)
                mesh.select_set(True)
                context.view_layer.objects.active = mesh
            return result
        finally:
            if "FINISHED" not in result:
                mesh_data = {mesh.data for mesh in meshes}
                for obj in (*children, root):
                    bpy.data.objects.remove(obj, do_unlink=True)
                for data in mesh_data:
                    if not data.users:
                        bpy.data.meshes.remove(data)

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        names = [f.name for f in self.files if f.name] or [os.path.basename(self.filepath)]
        folder = self.directory or os.path.dirname(self.filepath)
        fx_files = [name for name in names if Path(name).suffix.lower() == ".fx"]
        if fx_files:
            if len(names) != 1:
                self.report({"ERROR"}, rpt_("Select one .fx file to apply to the active mesh."))
                return {"CANCELLED"}
            if not self.preview and not _EffectMesh.poll(context):
                self.report({"ERROR"}, rpt_("Select a mesh in Object Mode before applying an effect."))
                return {"CANCELLED"}
            path = os.path.join(folder, fx_files[0])
            try:
                destination = self.target
                if destination == AUTO and not self.preview:
                    destination = automatic_destination(context.object, path, self.selected_slots(context.object))
                return self.apply_effect(context, context.object, path, self.scale, destination=destination)
            except (FxError, OSError, RuntimeError, ValueError) as error:
                self.report({"ERROR"}, str(error))
                return {"CANCELLED"}

        if self.submit_accessory:
            options = self.as_keywords(ignore=("files", "setup_bindings", "submit_accessory"))
            options["files"] = [{"name": file.name} for file in self.files]
            options["setup_bindings"] = [{"name": b.name, "object": b.object} for b in self.setup_bindings]
            options["reopen_accessory"] = self.file_confirmation_pending()
            return run_after_popup(context, bpy.ops.import_scene.ninesync_fx_accessory, options,
                                   "Could not import " + Path(self.filepath).name)
        if self.confirmed and (self.reopen_accessory or self.file_confirmation_pending()):
            self.reopen_accessory = False
            self._reviewing_accessory = True
            return self.invoke_file_confirmation(context, width=505, from_browser=False)
        effect_path = bpy.path.abspath(self.effect_path) if self.effect_path else ""
        paths = [os.path.join(folder, name) for name in names]
        if self.show_confirmation and not self.confirmed and not bpy.app.background and not self.preview:
            try:
                return self.prepare_confirmation(context, paths, effect_path)
            except (FxError, OSError, RuntimeError, ValueError) as error:
                self.report({"ERROR"}, str(error))
                return {"CANCELLED"}
        imported = skipped = 0
        objects_before = set(context.scene.objects) if not self.preview else set()
        stages_before = len(getattr(context.scene, "compositor_effects", ()))
        for name, path in zip(names, paths):
            if not os.path.isfile(path):
                self.report({"WARNING"}, rpt_("Not found: %s") % path)
                continue
            try:
                if self.confirmed and self.confirmed_path:
                    path, source, model_name, control = (self.confirmed_path, self.confirmed_effect,
                                                          self.companion_model, self.companion_control)
                else:
                    source, model_name, control = self.effect_for_accessory(context, path, effect_path)
                if model_name:
                    model = (context.scene.objects.get(self.companion_mesh) if self.companion_mesh
                             else matching_model(context, model_name))
                    if model is None or model.type != "MESH" or context.scene.objects.get(model.name) != model:
                        raise FxUnsupported(f"Import {model_name} first and choose its mesh in the import dialog.")
                    destination = (self.companion_destination if self.confirmed else "") or (
                        self.target if self.target != AUTO else
                        DEFORM if DEFORM in analyze(source, destination=DEFORM).targets else
                        automatic_destination(model, source, self.selected_slots(model)))
                    if "FINISHED" in self.import_with_destination(context, path, source, model=model,
                            control=control, destination=destination):
                        imported += 1
                    continue
                if self.preview or (self.use_effect and self.target != AUTO):
                    if "FINISHED" in self.import_with_destination(context, path, source):
                        imported += 1
                    continue
                root = import_standalone_accessory(context, path, self.scale, bool(source), source,
                                                   bindings=self.controller_objects(context.scene))
            except Exception as error:
                log.error("import of '%s' failed: %s\n%s", path, error, traceback.format_exc())
                self.report({"ERROR"}, "%s: %s" % (name, short_text(error, 80)))
                continue
            if root is not None:
                imported += 1
        if not self.preview:
            created = set(context.scene.objects) - objects_before
            meshes = sum(obj.type == "MESH" for obj in created)
            for obj in created:
                if MME_UNSUPPORTED_PROP not in obj:
                    continue
                try:
                    skipped += sum(item.endswith(" (full-screen draw)") for item in json.loads(obj[MME_UNSUPPORTED_PROP]))
                except (TypeError, ValueError):
                    log.warning("Accessory %s has invalid full-screen pass metadata", obj.name)
            stages_added = len(getattr(context.scene, "compositor_effects", ())) - stages_before
            self.report({"INFO"}, rpt_(
                "Imported %d accessory file(s), %d object(s), %d mesh(es). "
                "Skipped %d full-screen pass(es). Added %d compositor stage(s)."
            ) % (imported, len(created), meshes, skipped, stages_added))
        redraw_all()
        return {"FINISHED"} if imported else {"CANCELLED"}


def menu_import_accessory(self, context):
    core = hooks.registry().get("core") or {}
    if hooks.compatible() and (draw := core.get("draw_project_import")):
        draw(self, context)
    self.layout.operator(NINESYNC_FX_OT_import_accessory.bl_idname, text="MMD Accessory (.x)", icon="EMPTY_AXIS")


class NINESYNC_FX_OT_select_object(Operator):
    bl_idname = "ninesync_fx.select_object"
    bl_label = "Select"
    bl_description = "Select this object and make it active"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        obj = bpy.data.objects.get(self.name)
        if obj is None:
            return {"CANCELLED"}
        for other in context.selected_objects:
            other.select_set(False)
        obj.hide_select = False
        obj.select_set(True)
        context.view_layer.objects.active = obj
        return {"FINISHED"}


class NINESYNC_FX_OT_clean(Operator):
    bl_idname = "ninesync_fx.clean"
    bl_label = "Clean Accessories"
    bl_description = "Delete imported accessory objects, their effects and their animation. Your own data is never touched"
    bl_options = {"REGISTER", "UNDO"}

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        counts = clean_hook(context.scene, {"fx": True})
        self.report({"INFO"}, rpt_("Removed %d accessory(ies)") % counts["accessories"])
        redraw_all()
        return {"FINISHED"}


class NINESYNC_FX_OT_copy_report(Operator):
    bl_idname = "ninesync_fx.copy_report"
    bl_label = "Support Report"
    bl_description = "Copy a support report with versions, effect settings and the recent log to the clipboard. User folders are redacted, but check it before posting"

    def execute(self, context):
        lines = [NINESYNC_NAME + " FX support report"] + report_hook(context)
        block = bpy.data.texts.get(LOG_TEXT_NAME)
        lines.append("")
        lines.append("---- last %d log lines ----" % REPORT_LOG_LINES)
        if block is not None:
            lines.extend(block.as_string().splitlines()[-REPORT_LOG_LINES:])
        text = redact_paths("\n".join(lines))
        context.window_manager.clipboard = text
        report = bpy.data.texts.get(REPORT_TEXT_NAME) or bpy.data.texts.new(REPORT_TEXT_NAME)
        report.clear()
        report.write(text)
        self.report({"INFO"}, rpt_("Support report copied (%d lines) and saved to the %s text") % (len(text.splitlines()), REPORT_TEXT_NAME))
        return {"FINISHED"}
