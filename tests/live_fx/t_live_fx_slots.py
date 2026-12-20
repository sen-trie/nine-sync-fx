"""Headless regression for material slot moves after FX generation."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import MATERIAL, TOON, apply, assert_near, make_model, reject, render, set_scene, targets
import ninesync_fx
from ninesync_fx.runtime.live_fx.vertex import locate, slot_selector, stage


def check(obj, index, material):
    assert obj.material_slots[index].material == material
    _, node = locate(obj, material[targets.TOKEN])
    vertex = node.node_tree
    assert material["ninesync_fx_slot"] == vertex["ninesync_fx_slot"] == index
    assert node.label.startswith(f"Slot {index}:")
    assert slot_selector(vertex).inputs[1].default_value == index


def run(directory):
    ninesync_fx.register()
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    shader = directory / "slots.fx"
    shader.write_text(TOON.read_text().replace('string Subset = "1";', '').replace(
        "float ControllerX : CONTROLOBJECT", "// float ControllerX : CONTROLOBJECT").replace(
        "Intensity * ControllerX", "Intensity"))

    def assign(index):
        return apply(obj, shader, MATERIAL, slot=index, interpolate_vertices=True).destination

    mat = assign(1)
    tree = mat.node_tree
    rim = tree.nodes.new("ShaderNodeAddShader")
    rim.name = "Custom rim"
    output = next(n for n in tree.nodes if n.type == "OUTPUT_MATERIAL")
    tree.links.new(output.inputs["Surface"].links[0].from_socket, rim.inputs[0])
    tree.links.new(rim.outputs[0], output.inputs["Surface"])
    check(obj, 1, mat)
    obj.data.polygons[0].material_index = 1
    bpy.context.view_layer.update()
    assert bpy.ops.object.material_slot_remove_unused() == {"FINISHED"}
    bpy.context.view_layer.update()
    check(obj, 0, mat)
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
    attrs = [a for a in evaluated.attributes if a.name.startswith("nsfx_")]
    assert attrs and all(any(any(v.color) for v in a.data) for a in attrs)
    assert output.inputs["Surface"].links[0].from_node == rim
    obj.data.materials.append(originals[0])
    other = assign(1)
    obj.active_material_index = 1
    bpy.ops.object.material_slot_move(direction="UP")
    bpy.context.view_layer.update()
    check(obj, 1, mat)
    check(obj, 0, other)
    print("PASS remove unused, evaluated attributes, rim shader and reorder", flush=True)

    obj.data.materials.append(originals[0])
    extra = obj.material_slots[2]
    extra.link = "OBJECT"
    extra.material = mat
    reject(lambda: assign(2), "multiple material slots")
    check(obj, 1, mat)
    extra.material = None
    obj.active_material_index = 2
    bpy.ops.object.material_slot_remove()
    duplicate = obj.copy()
    scene.collection.objects.link(duplicate)
    reject(lambda: apply(duplicate, shader, MATERIAL, slot=1), "different object")
    reject(lambda: assign(1), "shared")
    bpy.data.objects.remove(duplicate, do_unlink=True)
    assert assign(1) == mat
    assert output.inputs["Surface"].links[0].from_node == rim
    print("PASS duplicate slots, foreign owner, shared output and reapply", flush=True)

    # Simulate a file saved with the pre-fix stale selector.
    def stale():
        _, node = locate(obj, mat[targets.TOKEN])
        vertex = node.node_tree
        slot_selector(vertex).inputs[1].default_value = 13
        vertex["ninesync_fx_slot"] = mat["ninesync_fx_slot"] = 13
        node.label = "Slot 13: slots"

    stale()
    assert assign(1) == mat
    check(obj, 1, mat)
    bpy.app.handlers.depsgraph_update_post.remove(ninesync_fx.mme_param_watch)
    baseline = render(scene, directory / "baseline.exr", 1)
    assert baseline[:, :, :3].max() > 0
    stale()
    bpy.app.handlers.render_pre.remove(ninesync_fx.mme_render_slots)
    broken = render(scene, directory / "broken.exr", 1)
    assert abs(broken - baseline).max() > 0.001
    bpy.app.handlers.render_pre.append(ninesync_fx.mme_render_slots)
    repaired = render(scene, directory / "repaired.exr", 1)
    check(obj, 1, mat)
    assert_near(repaired, baseline)
    stale()
    name, material_name = obj.name, mat.name
    path = str(directory / "slots.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    bpy.app.handlers.depsgraph_update_post.append(ninesync_fx.mme_param_watch)
    obj, mat = bpy.data.objects[name], bpy.data.materials[material_name]
    check(obj, 1, mat)
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    obj, mat = bpy.data.objects[name], bpy.data.materials[material_name]
    check(obj, 1, mat)
    assert mat.node_tree.nodes["Custom rim"].outputs[0].is_linked
    print("PASS reapply, render callback, load repair and save/reopen", flush=True)

    obj.data.polygons[0].material_index = 0
    obj.data.polygons[1].material_index = 1
    before = set(bpy.context.scene.objects)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.separate(type="MATERIAL")
    bpy.ops.object.mode_set(mode="OBJECT")
    bpy.context.view_layer.update()
    separated, = set(bpy.context.scene.objects) - before
    # Blender 5.3 copies the modifier and retains a reference to the
    # override even when the separated mesh shows only its base material.
    assert obj.material_slots[0].material == mat
    assert obj.modifiers[-1].node_group == separated.modifiers[-1].node_group
    reject(lambda: assign(0), "shared")
    assert mat["ninesync_fx_slot"] == 1
    bpy.data.objects.remove(separated, do_unlink=True)
    # Reload to let Blender recompute the material user count after separation.
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    check(bpy.data.objects[name], 0, bpy.data.materials[material_name])
    print("PASS separation waits for an independent owner", flush=True)
    check_fallback(directory, shader)


def check_fallback(directory, shader):
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    # Cover both a mesh material and a pre-existing object override.
    obj.material_slots[1].link = "OBJECT"
    originals[1] = originals[1].copy()
    obj.material_slots[1].material = originals[1]
    original = render(scene, directory / "original.exr", 1)
    fx = [apply(obj, shader, MATERIAL, slot=i, interpolate_vertices=True).destination for i in range(2)]
    modifier = stage(obj)
    effect = render(scene, directory / "enabled.exr", 1)
    assert abs(effect - original).max() > 0.001
    for viewport, final in ((False, True), (False, False), (True, False), (True, True)):
        modifier.show_viewport, modifier.show_render = viewport, final
        bpy.context.view_layer.update()
        visible = fx if viewport else originals
        assert [s.material for s in obj.material_slots] == visible
        pixels = render(scene, directory / "visibility.exr", 1)
        assert_near(pixels, effect if final else original)
        assert [s.material for s in obj.material_slots] == visible
    modifier.show_viewport = False
    bpy.context.view_layer.update()
    obj.active_material_index = 1
    assert bpy.ops.object.material_slot_move(direction="UP") == {"FINISHED"}
    bpy.context.view_layer.update()
    modifier.show_viewport = True
    bpy.context.view_layer.update()
    assert [s.material for s in obj.material_slots] == fx[::-1]
    modifier.show_viewport = False
    bpy.context.view_layer.update()
    replacement = bpy.data.materials.new("Replacement")
    obj.material_slots[0].material = replacement
    modifier.show_viewport = True
    bpy.context.view_layer.update()
    assert [s.material for s in obj.material_slots] == [replacement, fx[0]]
    print("PASS original materials, independent viewport/render switches, moves and replacement")
    check_deleted_stage(directory, shader)


def check_deleted_stage(directory, shader):
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    obj.material_slots[1].link = "OBJECT"
    originals[1] = originals[1].copy()
    obj.material_slots[1].material = originals[1]
    obj.data.materials.append(originals[0])
    pixel = apply(obj, shader, MATERIAL, slot=2, interpolate_vertices=False).destination
    control = render(scene, directory / "control.exr", 1)
    fx = [apply(obj, shader, MATERIAL, slot=i, interpolate_vertices=True).destination for i in range(2)]
    fx[0].node_tree.nodes.new("ShaderNodeValue").label = "Artist edit"
    modifier = stage(obj)
    wrapper = modifier.node_group
    obj.modifiers.remove(modifier)
    bpy.context.view_layer.update()
    assert [s.material for s in obj.material_slots] == [*originals, pixel]
    assert [s.link for s in obj.material_slots] == ["DATA", "OBJECT", "OBJECT"]
    assert sibling.data == obj.data and sibling.material_slots[0].material == originals[0]
    assert_near(render(scene, directory / "deleted.exr", 1), control)
    restored = obj.modifiers.new("Arbitrary name", "NODES")
    restored.node_group = wrapper
    bpy.context.view_layer.update()
    assert [s.material for s in obj.material_slots] == [*fx, pixel]
    assert any(n.label == "Artist edit" for n in fx[0].node_tree.nodes)
    name = obj.name
    assigned = [s.material.name for s in obj.material_slots]
    bpy.ops.ed.undo_push(message="Stage restored")
    obj.modifiers.remove(restored)
    bpy.context.view_layer.update()
    bpy.ops.ed.undo_push(message="Stage deleted")
    assert bpy.ops.ed.undo() == {"FINISHED"}
    obj = bpy.data.objects[name]
    bpy.context.view_layer.update()
    assert [s.material.name for s in obj.material_slots] == assigned
    assert any(n.label == "Artist edit" for n in obj.material_slots[0].material.node_tree.nodes)
    pixel = obj.material_slots[2].material
    original = obj.material_slots[1].material[targets.ORIGINAL]
    restored = stage(obj)
    restored.show_viewport = False
    bpy.context.view_layer.update()
    obj.modifiers.remove(restored)
    bpy.context.view_layer.update()
    fresh = apply(obj, shader, MATERIAL, slot=0, interpolate_vertices=True).destination
    bpy.context.view_layer.update()
    assert [s.material for s in obj.material_slots] == [fresh, original, pixel]
    print("PASS deleted stage, mixed shader-only slots, restoration and fresh apply")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        run(Path(directory))
