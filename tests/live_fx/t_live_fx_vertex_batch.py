"""Headless coverage for reversible shared material vertex inputs."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import MATERIAL, TOON, apply, make_model, reject, render, set_scene, targets
import ninesync_fx
from ninesync_fx.runtime.live_fx import vertex_batch as batch
from ninesync_fx.runtime.live_fx.vertex import locate, stage, VERTEX_NODE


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


def check_interpolation(directory):
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    shader = directory / "interpolation.fx"
    source = TOON.read_text().replace('string Subset = "1";', '').replace(
        "float ControllerX : CONTROLOBJECT", "// float ControllerX : CONTROLOBJECT").replace(
        "Intensity * ControllerX", "Intensity")
    source = source.replace("float4x4 WVP", "float4x4 World : WORLD;\nfloat4x4 WVP").replace(
        "o.normal = v.normal;", "o.normal = normalize(mul(v.normal, (float3x3)World));")
    shader.write_text(source)
    for index in range(2):
        apply(obj, shader, MATERIAL, slot=index, interpolate_vertices=True)
    scene.frame_set(1)
    tag = batch.interpolants.SHADER
    mod = stage(obj)
    assert mod.node_group.get(tag)
    assert mod.node_group[tag].users == 3
    obj.scale = (1.1, 0.8, 0.9)
    obj.rotation_euler.y = 0.13
    image = render(scene, directory / "interpolated.exr", 2)
    mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
    attrs = [a for a in mesh.attributes if a.name.startswith("nsfx_")]
    assert len(attrs) == 1 and attrs[0].data_type == "FLOAT_VECTOR"
    batch.restore(mod)
    reference = render(scene, directory / "corner.exr", 2)
    assert abs(image - reference).max() < 1e-4
    assert batch.optimize(obj)
    obj.active_material_index = 1
    bpy.ops.object.material_slot_move(direction="UP")
    bpy.context.view_layer.update()
    assert mod.node_group.get(tag)
    extra = obj.modifiers.new("Post deformation", "SMOOTH")
    targets.reconcile_slots([obj])
    assert not mod.node_group.get(tag)
    obj.modifiers.remove(extra)
    targets.reconcile_slots([obj])
    assert mod.node_group.get(tag)
    bpy.data.materials.remove(obj.material_slots[0].material, do_unlink=True)
    bpy.context.view_layer.update()
    assert mod.node_group.get(tag)
    assert mod.node_group[tag].users == 2
    print("PASS interpolated shader, rendered parity, modifier order, slot move and deletion")


def check_partial(directory):
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    obj.data.materials[0] = originals[1]
    for _ in range(3):
        obj.data.materials.append(originals[1])
    shader = directory / "interpolation.fx"
    with targets.material_batch() as templates:
        mats = [apply(obj, shader, MATERIAL, slot=i, templates=templates,
                      interpolate_vertices=True).destination for i in range(5)]
    mod = stage(obj)
    batch.restore(mod)
    root = mod.node_group
    middle = locate(obj, mats[2][targets.TOKEN])[1]
    # An unrecognized tree separates two sets of compatible slots.
    artist = middle.node_tree.nodes.new("ShaderNodeVectorMath")
    artist.label = "Artist adjustment"

    def curves():
        return sorted((n[VERTEX_NODE], d.data_path, batch.driver_key(d, d.driver.variables[0].targets[0].id.name))
                      for n in root.nodes if n.get(VERTEX_NODE) and n.node_tree.animation_data
                      for d in n.node_tree.animation_data.drivers)

    before = curves()
    assert before
    assert batch.optimize(obj) == 2
    wrapper = mod.node_group
    assert len(curves()) < len(before)
    assert wrapper.nodes[middle.name].node_tree == middle.node_tree
    assert sum(n.type == 'GROUP' for n in wrapper.nodes) == 3
    adjustment = wrapper.nodes.new("ShaderNodeMath")
    reject(lambda: batch.restore(mod), "custom edits")
    assert mod.node_group == wrapper and adjustment.name in wrapper.nodes
    wrapper.nodes.remove(adjustment)
    scene.frame_set(3)
    batch.restore(mod)
    assert curves() == before and artist.label == "Artist adjustment"
    # The override ID is gone but its writer survives until reconciliation.
    token = mats[4][targets.TOKEN]
    bpy.data.materials.remove(mats[4], do_unlink=True)
    obj.material_slots[4].link = "DATA"
    replacement = apply(obj, shader, MATERIAL, slot=4, interpolate_vertices=True).destination
    assert replacement[targets.TOKEN] != token
    bpy.context.view_layer.update()
    assert locate(obj, token)[1].mute
    assert locate(obj, replacement[targets.TOKEN])[1].node_tree == targets._core_node(
        replacement.node_tree, replacement[targets.TOKEN]).node_tree[targets.VERTEX_CORE]
    targets.remove_materials(obj, [4])
    print("PASS partial batching, driver roundtrip, custom writer and deleted override token")


def check_old_bindings(directory):
    scene = set_scene()
    obj, _, _, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    mat = apply(obj, directory / "interpolation.fx", MATERIAL, slot=1, interpolate_vertices=True).destination
    token = mat[targets.TOKEN]
    mod = stage(obj)
    batch.restore(mod)
    root, live = locate(obj, token)
    old = root.nodes.new("GeometryNodeGroup")
    old.node_tree = live.node_tree.copy()
    old[VERTEX_NODE] = token
    root.links.new(live.inputs[0].links[0].from_socket, old.inputs[0])
    root.links.new(old.outputs[0], live.inputs[0])
    extra = old.node_tree.nodes.new("GeometryNodeSetPosition")
    batch.prepare_edit(obj)
    assert not old.mute
    reject(lambda: locate(obj, token), "duplicated")
    old.node_tree.nodes.remove(extra)
    batch.prepare_edit(obj)
    assert old.mute and old.node_tree and locate(obj, token)[1] == live
    targets.remove_materials(obj, [1])
    assert not obj.material_slots[1].material.get(targets.TOKEN)
    print("PASS obsolete binding retained, ambiguous edits untouched, removal restored")


def check_sparse_variants(directory):
    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    obj.data.materials[0] = originals[1]
    # Seven live lanes fit in two packs alone. Moving them into those packs
    # would break sharing with the nine-lane variant that also consumes UV.
    source = """
float3 CameraPosition : POSITION < string Object = "Camera"; >;
float4x4 World : WORLD;
float4x4 WVP : WORLDVIEWPROJECTION;
struct Input { float4 pos : POSITION0; float3 normal : NORMAL0; float2 uv : TEXCOORD0; };
struct Varying {
    float4 pos : POSITION0;
    float2 uv : TEXCOORD1;
    float3 normal : TEXCOORD2;
    float3 eye : TEXCOORD3;
    float alpha : COLOR0;
};
Varying VS(Input v) {
    Varying o;
    o.pos = mul(v.pos, WVP);
    o.uv = v.uv;
    o.normal = normalize(mul(v.normal, (float3x3)World));
    o.eye = CameraPosition - mul(v.pos, World);
    o.alpha = v.pos.x;
    return o;
}
float4 PS(Varying v) : COLOR0 {
    return float4(0.4 + 0.1 * (v.normal + UV_TERM) + 0.002 * v.eye + 0.001 * v.alpha, 1.0);
}
technique Model < string MMDPass = "object"; > {
    pass Draw { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
}
"""
    for i, term in enumerate(("float3(v.uv, 0.0)", "0.0")):
        path = directory / f"sparse{i}.fx"
        path.write_text(source.replace("UV_TERM", term))
        apply(obj, path, MATERIAL, slot=i, interpolate_vertices=True)
    root = stage(obj).node_group
    assert root.get(batch.interpolants.SHADER)
    # Eye spans green, blue and alpha. Recover one vector before packing.
    shared = root[batch.interpolants.SHADER]
    eye, = [n for n in shared.nodes if n.type == "VECT_MATH" and n.operation == "SUBTRACT"]
    split, = [link.to_node for link in eye.outputs[0].links]
    assert split.type == "SEPXYZ" and all(s.is_linked for s in split.outputs)
    writer, = [n.node_tree for n in root.nodes if n.type == "GROUP"]
    assert sum(n.type == "STORE_NAMED_ATTRIBUTE" for n in writer.nodes) == 1
    store = next(n for n in writer.nodes if n.type == "STORE_NAMED_ATTRIBUTE")
    assert store.inputs["Name"].default_value == "nsfx_interpolated_normal"
    occupied = obj.data.attributes.new("nsfx_interpolated_normal", "FLOAT", "POINT")
    occupied.data[0].value = 0.375
    obj.update_tag()
    bpy.context.view_layer.update()
    writer, = [n.node_tree for n in stage(obj).node_group.nodes if n.type == "GROUP"]
    store = next(n for n in writer.nodes if n.type == "STORE_NAMED_ATTRIBUTE")
    assert store.inputs["Name"].default_value != occupied.name
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    assert evaluated.data.attributes[occupied.name].data[0].value == 0.375
    obj.scale = (1.1, 0.8, 0.9)
    obj.rotation_euler.y = 0.21
    obj.location = (0.12, -0.08, 0.25)
    image = render(scene, directory / "packed-eye.exr", 2)
    batch.restore(stage(obj))
    reference = render(scene, directory / "corner-eye.exr", 2)
    assert reference[:, :, :3].max() > 0.1
    assert abs(image - reference).max() < 1e-4
    print("PASS sparse and full variants share one corner normal writer")


def check_slot_fields(directory):
    from live_helpers import MaterialInputs
    from ninesync_fx.runtime.live_fx.controllers import DriverSource, wire

    scene = set_scene()
    obj, _, originals, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    # Compile the same texture variant but give each slot its own PMX target.
    obj.data.materials[0] = originals[1]
    mats = [apply(obj, directory / "batch.fx", MATERIAL, slot=i,
                  interpolate_vertices=True).destination for i in range(2)]
    mod = stage(obj)
    batch.restore(mod)
    register = not hasattr(bpy.types.Material, "mmd_material")
    if register:
        bpy.utils.register_class(MaterialInputs)
        bpy.types.Material.mmd_material = bpy.props.PointerProperty(type=MaterialInputs)
    try:
        for i, mat in enumerate(mats):
            source = originals[i]
            for frame in (1, 4):
                source.mmd_material.diffuse_color = (0.1*frame, 0.2+i*0.5, 0.3)
                source.mmd_material.keyframe_insert("diffuse_color", frame=frame)
            tree = locate(obj, mat[targets.TOKEN])[1].node_tree
            pack = next(n for n in tree.nodes if n.type == "COMBINE_COLOR")
            for channel in range(3):
                value = tree.nodes.new("ShaderNodeValue").outputs[0]
                wire(value, DriverSource(source, "mmd_material.diffuse_color", index=channel))
                tree.links.new(value, pack.inputs[channel])
        def sample():
            frames = []
            for frame in (1, 4):
                scene.frame_set(frame)
                frames.append(attributes(obj))
            return frames
        before = sample()
        assert before[0] != before[1]
        colors = next(iter(before[0].values()))
        assert abs(colors[0][1] - colors[-1][1]) > 0.4
        assert batch.optimize(obj) == 1
        assert sample() == before
        batch.restore(mod)
        assert sample() == before
        print("PASS per-slot animated diffuse fields and individual driver restoration")
    finally:
        if register:
            del bpy.types.Material.mmd_material
            bpy.utils.unregister_class(MaterialInputs)


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        run(Path(folder))
        check_interpolation(Path(folder))
        check_partial(Path(folder))
        check_old_bindings(Path(folder))
        check_sparse_variants(Path(folder))
        check_slot_fields(Path(folder))
