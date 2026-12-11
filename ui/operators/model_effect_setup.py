"""Read-only effect discovery and setup shared by the two import dialogs."""
from pathlib import Path
from time import monotonic

import bpy
from bpy.props import CollectionProperty, StringProperty

from ...fx.errors import FxError, FxUnsupported
from ...fx.loader import fx_parse_file
from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_classify_global
from ...runtime.live_fx.analysis import DEFORM, analyze
from ...runtime.live_fx.material_morphs import model_root


def shader_controls(program):
    return {source[1] for declaration in program.globals.values()
            if (source := fx_classify_global(declaration, program)) and source[0] == "control"
            and source[1] and not source[1].startswith("(")}


def companion_effect(path):
    """Find a sibling model effect that explicitly names this controller accessory."""
    folder = Path(path).parent
    siblings = sorted(folder.iterdir())
    models = {file.stem.casefold(): file for file in siblings
              if file.suffix.lower() in {".pmd", ".pmx"}}
    matches = []
    for file in siblings:
        model = models.get(file.stem.casefold())
        if file.suffix.lower() != ".fx" or not model:
            continue
        try:
            program = fx_parse_file(str(file))
            names = sorted(name for name in shader_controls(program)
                           if name.casefold() == Path(path).name.casefold())
        except (FxError, OSError, ValueError):
            continue
        if names:
            matches.append((str(file), model.name, names[0]))
    if len(matches) > 1:
        raise FxUnsupported("Multiple sibling model effects reference this accessory. Apply the chosen .fx to its model.")
    return matches[0] if matches else ("", "", "")


def matching_model(context, model):
    stem = Path(model).stem.casefold()
    selected_root = model_root(context.object)
    matches = []
    for mesh in context.scene.objects:
        if mesh.type != "MESH":
            continue
        root = model_root(mesh)
        if root and stem in {root.name.casefold(), mesh.name.casefold().removesuffix("_mesh")}:
            matches.append(mesh)
    selected = [mesh for mesh in matches if mesh == context.object or model_root(mesh) == selected_root]
    return next(iter(selected)) if len(selected) == 1 else matches[0] if len(matches) == 1 else None


def requires_sun(path, destination):
    # Material effects supply the MME fallback light.
    if destination != DEFORM:
        return False
    facts = analyze(path, destination=DEFORM)
    if not facts.shader_pass:
        return False
    used = fx_vs_globals(facts.program, [facts.shader_pass], stages=("vs",))
    return any(name in used and (ref := fx_classify_global(declaration, facts.program))
               and ref[:2] == ("direction", "light")
               for name, declaration in facts.program.globals.items())


class NineSyncFXSetupBinding(bpy.types.PropertyGroup):
    object: StringProperty()


SETUP_CLASSES = (NineSyncFXSetupBinding,)
TRANSIENT = {"HIDDEN", "SKIP_SAVE"}


class EffectSetup:
    setup_bindings: CollectionProperty(type=NineSyncFXSetupBinding, options=TRANSIENT)
    confirmation_deadline: StringProperty(options=TRANSIENT)

    def file_confirmation_pending(self):
        return bool(self.confirmation_deadline) and monotonic() < float(self.confirmation_deadline)

    def invoke_file_confirmation(self, context, *, title, confirm_text, width, from_browser=True,
                                 custom_buttons=False):
        window = context.window
        if from_browser:
            delay = context.preferences.inputs.mouse_double_click_time / 1000.0
            self.confirmation_deadline = str(monotonic() + delay)
        # Blender anchors property dialogs to the cursor. Position the dialog
        # independently of the chosen file and leave the pointer above the buttons.
        x, y = window.width // 2, window.height * 2 // 3
        window.cursor_warp(x, y)
        if custom_buttons:
            return context.window_manager.invoke_popup(self, width=width)
        result = context.window_manager.invoke_props_dialog(
            self, title=title, confirm_text=confirm_text, width=width, cancel_default=True,
        )
        safe_y = min(window.height - 1, y + round(42 * context.preferences.system.ui_scale))
        window.cursor_warp(x, safe_y)
        return result

    def prepare_effect_setup(self, context, path, excluded=()):
        self.setup_bindings.clear()
        program = fx_parse_file(str(path))
        for name in sorted(shader_controls(program) - set(excluded)):
            item = self.setup_bindings.add()
            item.name = name
            matches = [obj for obj in context.scene.objects
                       if obj.name.casefold() == name.casefold()
                       or str(obj.get("ninesync_mme_name", "")).casefold() == name.casefold()]
            if len(matches) == 1:
                item.object = matches[0].name
            elif not matches and Path(name).suffix.lower() in {".pmd", ".pmx"}:
                model = matching_model(context, name)
                if model:
                    item.object = model.name

    def draw_setup(self, layout, scene):
        if self.setup_bindings:
            box = layout.box()
            box.label(text="Effect Controllers")
            for binding in self.setup_bindings:
                box.prop_search(binding, "object", scene, "objects", text=binding.name)

    def controller_objects(self, scene):
        return {item.name: scene.objects.get(item.object) for item in self.setup_bindings if item.object}
