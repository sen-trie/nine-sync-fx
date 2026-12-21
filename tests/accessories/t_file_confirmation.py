"""File picker confirmations must keep the pointer away from a default footer action."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_fx import bpy
from ninesync_fx.ui.operators import accessories
from ninesync_fx.ui.operators.apply_effect import ModelEffectOptions
from ninesync_fx.runtime.live_fx.analysis import DEFORM, MATERIAL
from ninesync_fx.ui.panels.fx_materials import NINESYNC_FX_PT_fx_materials

# The same FX may support both destinations. Each action must pin its own.
layout = Mock()
actions = layout.column.return_value
material, deform = Mock(), Mock()
actions.operator.side_effect = [material, deform]
mesh = SimpleNamespace(active_material_index=0, material_slots=[], type="MESH", mode="OBJECT", library=None, override_library=None)
NINESYNC_FX_PT_fx_materials.draw(SimpleNamespace(layout=layout), SimpleNamespace(active_object=mesh, selected_objects=[mesh]))
layout.label.assert_called_once_with(text="Selected Meshes (1)", icon="MESH_DATA")
assert NINESYNC_FX_PT_fx_materials.bl_label == "MME Effects"
assert [call.kwargs["text"] for call in actions.operator.call_args_list] == [
    "Apply Material Effect", "Apply Mesh Deformation"]
assert (material.target, deform.target) == (MATERIAL, DEFORM)
target = bpy.ops.ninesync_fx.apply_effect.get_rna_type().properties["target"]
assert set(target.enum_items.keys()) == {MATERIAL, DEFORM}

context = Mock()
context.preferences.inputs.mouse_double_click_time = 500
op = Mock()
op.bl_idname = "import_scene.ninesync_fx_accessory"
ModelEffectOptions.invoke_file_confirmation(op, context, width=505)
context.window_manager.invoke_popup.assert_called_once_with(op, width=505)
deadline = op.confirmation_deadline
assert ModelEffectOptions.file_confirmation_pending(op)
ModelEffectOptions.invoke_file_confirmation(op, context, width=505, from_browser=False)
assert op.confirmation_deadline == deadline

buttons = op.layout.row.return_value
action = buttons.row.return_value
ModelEffectOptions.confirmation_buttons(op, "Import Accessory")
assert buttons.operator_context == "EXEC_DEFAULT"
for row, label in ((buttons, "Cancel"), (action, "Import Accessory")):
    args = row.template_popup_confirm.call_args.kwargs
    assert args["text"] == label and args["cancel_default"] and not args["cancel_text"]

# Simulate a second picker click. A delayed execution must still reopen review.
op.files = [SimpleNamespace(name=name) for name in ("first.x", "second.x")]
op.directory = "folder"
op.setup_bindings = [SimpleNamespace(name="handle.x", object="Handle")]
op.as_keywords.return_value = dict(confirmed=True, scale=0.2, confirmation_deadline=deadline)
op.submit_accessory = True
op.file_confirmation_pending.return_value = True
op.filepath = "folder/first.x"
with patch.object(accessories, "refuse_if_outdated", return_value=False), \
     patch.object(accessories, "run_after_popup") as defer:
    accessories.NINESYNC_FX_OT_import_accessory.execute(op, context)
    options = defer.call_args.args[2]
    assert options["reopen_accessory"] and options["confirmation_deadline"] == deadline
    assert options["files"] == [{"name": "first.x"}, {"name": "second.x"}]
    assert options["setup_bindings"] == [{"name": "handle.x", "object": "Handle"}]
    assert options["scale"] == 0.2
    op.submit_accessory = False
    op.reopen_accessory = True
    op.file_confirmation_pending.return_value = False
    accessories.NINESYNC_FX_OT_import_accessory.execute(op, context)
    op.invoke_file_confirmation.assert_called_once_with(context, width=505, from_browser=False)
    assert not op.reopen_accessory
