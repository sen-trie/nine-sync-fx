"""Fresh-import render and rebuild regression for the original accessory pass graphs."""
import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
import sys
from unittest.mock import patch

import bpy
from mathutils import Vector
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paths

paths.prepare("ninesync_fx")
import ninesync_fx
from ninesync_fx.common.constants import MME_PASS_KEY_PROP, MME_STAGE_PROP
from ninesync_fx.runtime import build_effect


def make_scene():
    scene = bpy.context.scene
    for obj in list(scene.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    camera = bpy.data.objects.new("Audit camera", bpy.data.cameras.new("Audit lens"))
    scene.collection.objects.link(camera)
    scene.camera = camera
    camera.location = (0, -5, 1.8)
    camera.rotation_euler = (Vector((0, 0, .5)) - camera.location).to_track_quat("-Z", "Y").to_euler()
    camera.data.lens = 32
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 3
    scene.cycles.use_denoising = False
    scene.cycles.transparent_max_bounces = 64
    scene.render.threads_mode = "FIXED"
    scene.render.threads = 1
    scene.render.film_transparent = True
    scene.render.resolution_x, scene.render.resolution_y = 224, 160
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.image_settings.color_depth = "32"
    scene.view_settings.view_transform = "Standard"
    scene.frame_start, scene.frame_end = 0, 60
    scene.frame_set(12)
    return scene


def draws(scene):
    return [obj for obj in scene.objects if MME_PASS_KEY_PROP in obj]


def wrappers(scene):
    return {obj[MME_PASS_KEY_PROP]: next(mod.node_group for mod in obj.modifiers if mod.type == "NODES")
            for obj in draws(scene) if any(mod.type == "NODES" for mod in obj.modifiers)}


def mesh_digest(scene):
    depsgraph = bpy.context.evaluated_depsgraph_get()
    digest = sha256()
    for obj in sorted(draws(scene), key=lambda item: item.name):
        evaluated = obj.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
        try:
            digest.update(obj.name.encode())
            for items, field, width, dtype in (
                (mesh.vertices, "co", 3, np.float32),
                (mesh.loops, "vertex_index", 1, np.int32),
                (mesh.polygons, "material_index", 1, np.int32),
            ):
                values = np.empty(len(items) * width, dtype)
                items.foreach_get(field, values)
                digest.update(values.tobytes())
        finally:
            evaluated.to_mesh_clear()
    return digest.hexdigest()


def render(scene, output, tag, frame, only=None):
    objects = draws(scene)
    visibility = [(obj, obj.hide_render) for obj in objects]
    if only is not None:
        for obj in objects:
            obj.hide_render = obj.hide_render or only not in obj.name
    try:
        scene.frame_set(frame)
        target = output / f"{tag}-{frame}.exr"
        scene.render.filepath = str(target)
        assert bpy.ops.render.render(write_still=True) == {"FINISHED"}
        image = bpy.data.images.load(str(target), check_existing=False)
        try:
            rgba = np.empty((image.size[1], image.size[0], 4), np.float32)
            image.pixels.foreach_get(rgba.ravel())
            return rgba
        finally:
            bpy.data.images.remove(image)
    finally:
        for obj, hidden in visibility:
            obj.hide_render = hidden


def add_edit():
    tree = next(group for group in bpy.data.node_groups if str(group.get(MME_STAGE_PROP, "")).endswith("|final"))
    output = next(node for node in tree.nodes if node.type == "GROUP_OUTPUT")
    source = output.inputs[0].links[0].from_socket
    transform = tree.nodes.new("GeometryNodeTransform")
    transform.inputs["Translation"].default_value = (.15, .03, .1)
    tree.links.new(source, transform.inputs["Geometry"])
    tree.links.new(transform.outputs["Geometry"], output.inputs[0])
    return tree, transform.name


def capture(scene, args, tag):
    captures = {}
    for order in ("FULL", "MMD", "SORTED"):
        scene.ninesync_fx.mme_transparency_order = order
        captures[order] = render(scene, args.output, f"{tag}-{order}", 6)
    scene.ninesync_fx.mme_transparency_order = "MMD"
    if args.accessory.stem == "Thunder_lv1":
        for name in ("_Line", "_Wave"):
            isolated = captures[name] = render(scene, args.output, tag + name, 6, only=name)
            assert np.any(np.abs(isolated[..., :3]) > .001), f"{name} lost its visible contribution"
    if args.accessory.stem == "MasterSpark":
        for obj in draws(scene):
            isolated = captures[obj.name] = render(scene, args.output, f"{tag}-{obj.name}", 20, only=obj.name)
            assert np.any(np.abs(isolated) > .001), f"{obj.name} lost its visible contribution"
    return captures


def run(args):
    args.output.mkdir(parents=True, exist_ok=False)
    ninesync_fx.register()
    scene = make_scene()
    deferred = []
    with patch.object(build_effect, "mme_group_effect_frames", side_effect=deferred.append):
        assert bpy.ops.import_scene.ninesync_fx_accessory(filepath=str(args.accessory), scale=.08) == {"FINISHED"}
    root = next(obj for obj in scene.objects if obj.get("mme_fx"))
    for frame, opacity in ((6, .72), (20, .38)):
        root["mme_tr"] = opacity
        root.keyframe_insert(data_path='["mme_tr"]', frame=frame)
    scene.frame_set(6)
    tree, edit = add_edit()
    original = wrappers(scene)
    assert original and deferred
    inline_file = args.output / "inline.blend"
    grouped_file = args.output / "grouped.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(inline_file))
    for runtime in deferred:
        build_effect.mme_group_effect_frames(runtime)
    assert any(group.get("mme_stage_frame") and group.users for group in bpy.data.node_groups)
    if args.accessory.stem == "Ice_lv1":
        assert any("MainIceFunc" in group.name and group.users for group in bpy.data.node_groups)
    bpy.ops.wm.save_as_mainfile(filepath=str(grouped_file))
    assert bpy.ops.ninesync_fx.refresh_effects(root_name=root.name, force=True) == {"FINISHED"}
    assert wrappers(scene) == original and edit in tree.nodes

    bpy.ops.wm.open_mainfile(filepath=str(inline_file))
    scene = bpy.context.scene
    inline_mesh = mesh_digest(scene)
    baseline = capture(scene, args, "inline")
    bpy.ops.wm.open_mainfile(filepath=str(grouped_file))
    scene = bpy.context.scene
    assert mesh_digest(scene) == inline_mesh
    cleaned = capture(scene, args, "grouped")
    assert baseline.keys() == cleaned.keys()
    for name, rgba in baseline.items():
        np.testing.assert_array_equal(rgba.view(np.uint32), cleaned[name].view(np.uint32), err_msg=name)

    if args.accessory.stem != "MasterSpark":
        scene.frame_start, scene.frame_end = 6, 8
        scene.frame_set(6)
        checkpoint = args.output / "baked.blend"
        bpy.ops.wm.save_as_mainfile(filepath=str(checkpoint))
        assert bpy.ops.ninesync_fx.bake_effects() == {"FINISHED"}
        baked = Counter(bool(obj.get("mme_baked")) for obj in draws(scene))
        assert baked[True] == len(original) and baked[False] == 0
        image = render(scene, args.output, "baked", 7)
        bpy.ops.wm.save_as_mainfile(filepath=str(checkpoint))
        bpy.ops.wm.open_mainfile(filepath=str(checkpoint))
        scene = bpy.context.scene
        assert Counter(bool(obj.get("mme_baked")) for obj in draws(scene)) == baked
        reopened = render(scene, args.output, "reopened", 7)
        np.testing.assert_array_equal(image.view(np.uint32), reopened.view(np.uint32))
    print("PASS ORIGINAL MIDDLE PASS GRAPHS", args.accessory.stem, len(cleaned), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accessory", type=lambda value: Path(value).resolve(), required=True)
    parser.add_argument("--output", type=lambda value: Path(value).resolve(), required=True)
    run(parser.parse_args(sys.argv[sys.argv.index("--") + 1:]))
