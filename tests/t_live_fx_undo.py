"""Verify Blender Undo and Redo through the Apply Effect operator."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from t_live_fx_converters import MATERIAL, TOON, add_empty, make_model, set_scene
import ninesync_fx
from ninesync_fx.runtime.live_fx.targets import CORE_NODE, SOURCE
from ninesync_fx.ui.operators.apply_effect import material_supports_light_object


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
    print("PASS U-01 Sun creation updates shared or independent light bindings and is undoable", flush=True)


if __name__ == "__main__":
    run()
