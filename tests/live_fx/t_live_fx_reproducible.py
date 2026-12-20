"""Compile the same inputs with different editors and render engines."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import MATERIAL, TOON, apply, make_model, set_scene
from ninesync_fx.runtime.live_fx.node_library import _shape
from ninesync_fx.runtime.live_fx.vertex import stage
import ninesync_fx


def drivers(block):
    if not block.animation_data:
        return []
    return sorted((c.data_path, c.array_index, c.driver.type, c.driver.expression,
                   tuple((v.type, v.name, t.id_type, t.id and t.id.name_full, t.data_path,
                          t.transform_type, t.transform_space, t.bone_target)
                         for v in c.driver.variables for t in v.targets))
                  for c in block.animation_data.drivers)


def snapshot(obj):
    trees = {}

    def record(tree):
        if tree in trees:
            return trees[tree][0]
        index = len(trees)
        trees[tree] = (index,)
        nodes = [(n.name, n.label, getattr(n, "attribute_name", None),
                  record(n.node_tree) if n.type == "GROUP" else None,
                  getattr(n, "image", None) and n.image.name_full)
                 for n in tree.nodes]
        trees[tree] = index, _shape(tree), nodes, drivers(tree)
        return index

    for slot in obj.material_slots:
        record(slot.material.node_tree)
    record(stage(obj).node_group)
    return list(trees.values()), drivers(obj)


def run(directory):
    ninesync_fx.register()
    scene = set_scene()
    obj, _, _, sibling = make_model(scene)
    bpy.data.objects.remove(sibling, do_unlink=True)
    name = obj.name
    shader = directory / "repeatable.fx"
    shader.write_text(TOON.read_text().replace('string Subset = "1";', '').replace(
        "float ControllerX : CONTROLOBJECT", "// float ControllerX : CONTROLOBJECT").replace(
        "Intensity * ControllerX", "Intensity").replace("float4x4 WVP",
        "float4x4 World : WORLD;\nfloat4x4 WVP").replace(
        "o.normal = v.normal;", "o.normal = normalize(mul(v.normal, (float3x3)World));"))
    path = str(directory / "same-inputs.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    expected = None
    for engine, editor in (("CYCLES", False), ("BLENDER_EEVEE", True),
                           ("CYCLES", True), ("BLENDER_EEVEE", False)):
        bpy.ops.wm.open_mainfile(filepath=path, use_scripts=False)
        scene = bpy.context.scene
        obj = bpy.data.objects[name]
        scene.render.engine = engine
        area = next(a for a in bpy.context.screen.areas if a.type in {"NODE_EDITOR", "VIEW_3D"})
        area.type = 'NODE_EDITOR' if editor else 'VIEW_3D'
        if editor:
            area.ui_type = 'ShaderNodeTree'
        bpy.context.view_layer.objects.active = obj
        obj.active_material_index = int(editor)
        for slot in (0, 1):
            apply(obj, shader, MATERIAL, slot=slot, interpolate_vertices=True)
        bpy.context.view_layer.update()
        actual = snapshot(obj)
        if expected is None:
            expected = actual
        assert expected == actual, (engine, editor)
        ninesync_fx.mme_render_slots(scene)
        ninesync_fx.mme_viewport_slots(scene)
        assert expected == snapshot(obj)
        for slot in (0, 1):
            apply(obj, shader, MATERIAL, slot=slot, interpolate_vertices=True, force_rebuild=True)
        bpy.context.view_layer.update()
        assert expected == snapshot(obj)

        # Shared, animated artist groups in the wrapper must never be rewritten.
        artist = bpy.data.node_groups.new("Artist rim", "ShaderNodeTree")
        strength = artist.nodes.new("ShaderNodeMath").inputs[1]
        strength.keyframe_insert("default_value", frame=1)
        action = artist.animation_data.action
        instances = []
        for slot in obj.material_slots:
            node = slot.material.node_tree.nodes.new("ShaderNodeGroup")
            node.node_tree = artist
            instances.append(node)
        before = drivers(obj)
        strength.node.operation = "MULTIPLY"
        scene.frame_set(2)
        ninesync_fx.mme_render_slots(scene)
        ninesync_fx.mme_viewport_slots(scene)
        assert all(node.node_tree == artist for node in instances)
        assert artist.animation_data.action == action and strength.node.operation == "MULTIPLY"
        assert drivers(obj) == before
        print('PASS generated graphs', engine, editor, len(actual[0]), 'trees', len(actual[1]), 'object drivers')


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        run(Path(directory))
