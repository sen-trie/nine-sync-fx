"""Verify Blender Undo and Redo through the Apply Effect operator."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import MATERIAL, TOON, WAVE, add_empty, make_model, set_scene
import ninesync_fx
from ninesync_fx.runtime.live_fx.targets import CORE_NODE, DEFORM, SOURCE, TOKEN, remove, remove_materials
from ninesync_fx.ui.operators.apply_effect import NINESYNC_FX_OT_apply_effect, material_supports_light_object
from ninesync_fx.ui.panels import fx_materials


def check_pass_panel(mesh, group):
    mesh.active_material_index = 1
    layout = MagicMock()
    for method in ("box", "column", "row", "grid_flow"):
        getattr(layout, method).return_value = layout
    panel = SimpleNamespace(layout=layout)
    with patch.object(fx_materials, "_material_icon", return_value={}) as preview:
        group.show_specific = False
        fx_materials.NINESYNC_FX_PT_fx_materials.draw(panel, bpy.context)
        layout.grid_flow.assert_not_called()
        preview.assert_not_called()
        layout.reset_mock()
        group.show_specific = True
        fx_materials.NINESYNC_FX_PT_fx_materials.draw(panel, bpy.context)
        labels = {call.kwargs.get("text") for call in layout.mock_calls}
        assert {"Rebuild FX", "Remove Specific Pass", "Diffuse"} <= labels
        assert not {"Ambient", "Specular", "Shininess", "Light Color (Shared)"}.intersection(labels)
        group.show_specific = False
    print("PASS UI-01 Collapsed grid skips previews and expanded controls follow active FX inputs", flush=True)


def check_multi_mesh():
    op = NINESYNC_FX_OT_apply_effect
    context = bpy.context
    scene = set_scene()
    mesh, _, original, sibling = make_model(scene)
    sibling.hide_viewport = False
    context.view_layer.update()
    sibling.select_set(True)
    mesh.select_set(True)
    mesh.active_material_index = sibling.active_material_index = 1
    other = add_empty(scene, "MME Control", (0.5, 0, 0))
    other.select_set(True)
    targets = op.mesh_selection(context)
    assert [name for name, _ in targets] == [mesh.name, sibling.name]
    layout = MagicMock()
    picker = SimpleNamespace(layout=layout, mesh_names=lambda ctx: targets)
    op.draw_meshes(picker, context)
    assert [call.kwargs["text"] for call in layout.column.return_value.label.call_args_list][1:] == [
        mesh.name, sibling.name]
    args = dict(target=MATERIAL, material_scope="ACTIVE", object_scope="SELECTED",
                picker_meshes=json.dumps(targets))
    sibling.select_set(False)
    try:
        bpy.ops.ninesync_fx.apply_effect(filepath=str(TOON), **args)
    except RuntimeError as error:
        assert "selected meshes changed" in str(error), error
    else:
        raise AssertionError("Stale selection accepted")
    assert mesh.material_slots[1].material == original[1]
    sibling.select_set(True)
    choices = [dict(mesh=obj.name, name=obj.material_slots[i].name, index=i, selected=(obj == sibling and i == 1))
               for obj in (mesh, sibling) for i in (0, 1)]
    dialog = dict(args, material_scope="ALL", confirmed_destination=MATERIAL, confirmed_object=mesh.name,
                  confirmed_slots=op.slot_signature([(obj, [0, 1]) for obj in (mesh, sibling)]))
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(TOON), choices=choices, **dialog) == {"FINISHED"}
    assert mesh.material_slots[1].material == original[1]
    assert sibling.material_slots[1].material != original[1]
    assert sibling.material_slots[0].material == original[0]
    remove_materials(sibling, [1])
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(TOON), **args) == {"FINISHED"}
    pair = (mesh, sibling)
    overrides = [obj.material_slots[1].material for obj in pair]
    assert len(set(overrides)) == 2 and original[1] not in overrides
    assert all(obj.material_slots[0].material == original[0] for obj in pair)
    assert mesh.data.materials[1] == original[1]
    with TemporaryDirectory(prefix="ninesync_swap_") as directory:
        replacement = Path(directory) / "alternate.fx"
        replacement.write_text(TOON.read_text().replace("base.rgb *", "0.25 * base.rgb *"))
        assert bpy.ops.ninesync_fx.apply_effect(filepath=str(replacement), **args) == {"FINISHED"}
        for obj, mat in zip(pair, overrides):
            assert obj.material_slots[1].material == mat
            core, = [node.node_tree for node in mat.node_tree.nodes if node.get(CORE_NODE)]
            assert Path(core[SOURCE]) == replacement.resolve()
        for obj in pair:
            remove_materials(obj, [1])
            assert obj.material_slots[1].material == original[1] and obj.material_slots[1].link == "DATA"
    deform = dict(target=DEFORM, object_scope="SELECTED", picker_meshes=json.dumps(targets))
    sibling.select_set(False)
    try:
        bpy.ops.ninesync_fx.apply_effect(filepath=str(WAVE), **deform)
    except RuntimeError as error:
        assert "selected meshes changed" in str(error), error
    else:
        raise AssertionError("Stale deformation selection accepted")
    sibling.select_set(True)

    def deformers(obj):
        return [m for m in obj.modifiers if m.type == "NODES" and m.node_group.get(TOKEN)]

    assert not any(deformers(o) for o in pair)
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(WAVE), **dict(deform, object_scope="ACTIVE")) == {"FINISHED"}
    assert len(deformers(mesh)) == 1 and not deformers(sibling)
    remove(mesh, DEFORM)
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(WAVE), **deform) == {"FINISHED"}
    assert all(len(deformers(o)) == 1 for o in pair)
    assert deformers(mesh)[0].node_group != deformers(sibling)[0].node_group
    for o in pair:
        assert [slot.material for slot in o.material_slots] == list(original)
        remove(o, DEFORM)
    print("PASS Multi-mesh and active-only deformation preserve materials", flush=True)
    print("PASS U-02 Multi-mesh picker, stale selection, independent shader swap and removal", flush=True)


def run():
    ninesync_fx.register()
    bpy.context.preferences.edit.use_global_undo = True
    scene = set_scene()
    mesh, _rig, original, _sibling = make_model(scene)
    name = mesh.name
    original_name = original[1].name
    add_empty(scene, "MME Control", (0.5, 0, 0))
    assert material_supports_light_object(mesh, TOON, [1])
    assert not material_supports_light_object(mesh, TOON, [0])
    with TemporaryDirectory(prefix="ninesync_sun_") as directory:
        camera_fx = Path(directory) / "camera-material.fx"
        camera_fx.write_text(TOON.read_text().replace(
            "float4 ModelDiffuse", 'float3 CameraPosition : POSITION < string Object = "Camera"; >;\nfloat4 ModelDiffuse',
        ).replace("base.rgb * (band", "base.rgb * CameraPosition.x * (band"))
        camera, scene.camera = scene.camera, None
        lights = set(bpy.data.lights)
        try:
            bpy.ops.ninesync_fx.apply_effect(filepath=str(camera_fx), target=MATERIAL, slot=1,
                                               create_material_sun=True)
        except RuntimeError as exc:
            assert "requires an active scene camera" in str(exc), exc
        else:
            raise AssertionError("The camera-dependent material should fail without a camera")
        finally:
            scene.camera = camera
        assert set(bpy.data.lights) == lights
        assert not any(obj.type == "LIGHT" for obj in scene.objects)
        assert mesh.material_slots[1].material == original[1]

    existing_data = bpy.data.lights.new("Existing Sun", "SUN")
    existing_sun = bpy.data.objects.new(existing_data.name, existing_data)
    scene.collection.objects.link(existing_sun)
    assert bpy.ops.ed.undo_push(message="Original model") == {"FINISHED"}
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(TOON), target=MATERIAL, slot=1) == {"FINISHED"}
    previous = mesh.material_slots[1].material
    core, = [node.node_tree for node in previous.node_tree.nodes if node.get(CORE_NODE)]
    assert mesh.ninesync_mme_passes[core[SOURCE]].light == existing_sun
    check_pass_panel(mesh, mesh.ninesync_mme_passes[core[SOURCE]])
    assert bpy.ops.ed.undo_push(message="Model with existing Sun") == {"FINISHED"}
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(TOON), target=MATERIAL, slot=1,
                                           create_material_sun=True) == {"FINISHED"}
    active = bpy.data.objects[name].material_slots[1].material
    active_name = active.name
    assert active_name != original_name
    core, = [node.node_tree for node in active.node_tree.nodes if node.get(CORE_NODE)]
    bound_sun = core["ninesync_fx_light"]
    assert bound_sun.data.type == "SUN" and bound_sun != existing_sun
    sun_name = bound_sun.name
    assert mesh.ninesync_mme_passes[core[SOURCE]].light == bound_sun
    assert bpy.ops.ed.undo_push(message="Model with new Sun") == {"FINISHED"}
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert bpy.data.objects.get(sun_name) is None
    undo_material = bpy.data.objects[name].material_slots[1].material
    undo_core, = [node.node_tree for node in undo_material.node_tree.nodes if node.get(CORE_NODE)]
    assert undo_core["ninesync_fx_light"] == bpy.data.objects["Existing Sun"]
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert bpy.data.objects[name].material_slots[1].material.name == original_name
    assert bpy.ops.ed.redo() == {"FINISHED"}
    assert bpy.ops.ed.redo() == {"FINISHED"}
    restored = bpy.data.objects[name].material_slots[1].material
    assert restored.name == active_name
    core, = [node.node_tree for node in restored.node_tree.nodes if node.get(CORE_NODE)]
    assert core["ninesync_fx_light"] == bpy.data.objects[sun_name]
    mesh = bpy.data.objects[name]
    shared = mesh.ninesync_mme_passes[core[SOURCE]]
    restored.ninesync_mme_inherit = False
    assert bpy.ops.ninesync_fx.apply_effect(filepath=str(TOON), target=MATERIAL, slot=1,
                                           create_material_sun=True) == {"FINISHED"}
    local = mesh.material_slots[1].material
    local_core, = [node.node_tree for node in local.node_tree.nodes if node.get(CORE_NODE)]
    assert local_core["ninesync_fx_light"] == local.ninesync_mme_light_object
    assert local.ninesync_mme_light_object != shared.light
    check_multi_mesh()
    print("PASS U-01 Sun creation updates shared or independent light bindings and is undoable", flush=True)


if __name__ == "__main__":
    run()
