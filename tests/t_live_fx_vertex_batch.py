"""Headless coverage for reversible shared material vertex inputs."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from t_live_fx_converters import MATERIAL, TOON, apply, make_model, render, set_scene, targets
import ninesync_fx
from ninesync_fx.runtime.live_fx import vertex_batch as batch
from ninesync_fx.runtime.live_fx.vertex import locate, stage


def attributes(obj):
    bpy.context.view_layer.update()
    mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
    return {a.name: [tuple(v.color) for v in a.data] for a in mesh.attributes if a.name.startswith("nsfx_")}


def run(directory):
    ninesync_fx.register()
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    shader = directory / "batch.fx"
    shader.write_text(TOON.read_text().replace('string Subset = "1";', '').replace(
        "float ControllerX : CONTROLOBJECT", "// float ControllerX : CONTROLOBJECT").replace(
        "Intensity * ControllerX", "Intensity"))
    obj.data.materials[0] = originals[1]

    def assign(index):
        return apply(obj, shader, MATERIAL, slot=index, interpolate_vertices=True).destination

    first = assign(0)
    bpy.ops.ed.undo_push(message="First material")
    second = assign(1)
    scene.frame_set(1)
    name = obj.name
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    bpy.ops.ed.undo_push(message="Both materials")
    assert bpy.ops.ed.undo() == {"FINISHED"}
    assert batch.ORIGINAL_STAGE not in stage(bpy.data.objects[name]).node_group
    assert bpy.ops.ed.redo() == {"FINISHED"}
    obj = bpy.data.objects[name]
    scene = bpy.context.scene
    first, second = (s.material for s in obj.material_slots)
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    baseline = attributes(obj)
    assert baseline
    shared = render(scene, directory / "shared.exr", 1)
    batch.restore(stage(obj))
    assert attributes(obj) == baseline
    reference = render(scene, directory / "individual.exr", 1)
    assert reference[:, :, :3].max() > 0
    assert abs(reference - shared).max() < 1e-5
    group = locate(obj, first[targets.TOKEN])[1].node_tree
    store = next(n for n in group.nodes if n.type == "STORE_NAMED_ATTRIBUTE")
    original_name = store.inputs["Name"].default_value
    store.inputs["Name"].default_value += "_different"
    assert batch.optimize(obj) == 0
    store.inputs["Name"].default_value = original_name
    assert batch.optimize(obj) == 1
    print("PASS automatic grouping, undo/redo, corner data and rendered parity")
    assert batch.optimize(obj) == 0
    assert locate(obj, first[targets.TOKEN])[1].node_tree
    obj.data.materials.append(first)
    attributes(obj)
    assert batch.ORIGINAL_STAGE not in stage(obj).node_group
    assert batch.optimize(obj) == 0
    obj.data.materials.pop(index=2)
    attributes(obj)
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    obj.active_material_index = 1
    bpy.ops.object.material_slot_move(direction="UP")
    assert attributes(obj) == baseline
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    assert second["ninesync_fx_slot"] == 0
    obj.material_slots[0].material = None
    attributes(obj)
    assert locate(obj, second[targets.TOKEN])[1].mute
    obj.material_slots[0].material = second
    attributes(obj)
    assert not locate(obj, second[targets.TOKEN])[1].mute
    assert attributes(obj) == baseline
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    path = str(directory / "shared.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    obj = bpy.data.objects[name]
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    bpy.context.scene.frame_set(1)
    reopened = attributes(obj)
    assert reopened == baseline
    batch.restore(stage(obj))
    assert attributes(obj) == reopened
    assert batch.optimize(obj) == 1
    assign(0)
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    targets.remove_materials(obj, [1])
    assert len(stage(obj).node_group.nodes) == 3
    assign(1)
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    targets.remove_materials(obj, [0, 1])
    assert stage(obj) is None
    first, second = assign(0), assign(1)
    token = first[targets.TOKEN]
    assert batch.ORIGINAL_STAGE in stage(obj).node_group
    bpy.data.materials.remove(first, do_unlink=True)
    attributes(obj)
    assert locate(obj, token)[1].mute
    assert not locate(obj, second[targets.TOKEN])[1].mute
    obj.active_material_index = 0
    assert bpy.ops.object.material_slot_remove() == {"FINISHED"}
    attributes(obj)
    assert obj.material_slots[0].material == second
    assert second["ninesync_fx_slot"] == 0
    print("PASS sharing, duplicate, move, detach, reattach, save, reopen, reapply, remove and delete")


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        run(Path(folder))
