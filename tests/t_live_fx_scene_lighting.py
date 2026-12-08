"""Render the EEVEE toon profile and exercise the per-material switch."""

import argparse
from math import pi
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from t_live_fx_converters import MATERIAL, TOON, add_empty, base_material, set_scene
import ninesync_fx
from ninesync_fx.runtime.live_fx.scene_lighting import SCENE_OUTPUT, SCENE_SURFACE, USE_SCENE_LIGHTING
from ninesync_fx.runtime.live_fx.targets import apply


def sun(scene, name, color, angle, energy=pi):
    data = bpy.data.lights.new(name, "SUN")
    data.energy, data.color = energy, color
    lamp = bpy.data.objects.new(name, data)
    scene.collection.objects.link(lamp)
    lamp.rotation_euler.x = angle
    return lamp


def sample(scene, folder):
    path = folder / "sample.exr"
    scene.render.filepath = str(path)
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        width, height = image.size
        pixels = np.array(image.pixels[:]).reshape(height, width, 4)
        return pixels[height // 4:3 * height // 4, width // 4:3 * width // 4].mean(axis=(0, 1))
    finally:
        bpy.data.images.remove(image)


def close(actual, expected):
    np.testing.assert_allclose(actual, expected, atol=0.008, rtol=0.02)


def run(folder):
    ninesync_fx.register()
    scene = set_scene()
    scene.render.resolution_x = scene.render.resolution_y = 32
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_mode = "RGBA"
    scene.render.image_settings.color_depth = "32"
    bpy.ops.mesh.primitive_plane_add(size=4)
    obj = bpy.context.object
    obj.location.z = 0.2
    obj.data.materials.append(base_material("Other", (1, 1, 1)))
    original = base_material("Toon", (0.8, 0.6, 0.4))
    obj.data.materials.append(original)
    obj.data.polygons[0].material_index = 1
    obj.active_material_index = 1
    texel = (0.75, 0.5, 0.625, 0.5)
    image = bpy.data.images.new("Base", 2, 2, alpha=True, float_buffer=True)
    image.pixels = texel * 4
    image.pack()
    texture = original.node_tree.nodes.new("ShaderNodeTexImage")
    texture.name, texture.image = "mmd_base_tex", image
    add_empty(scene, "MME Control", (0.5, 0, 0))
    add_empty(scene, "MME Control.x", (0.5, 0, 0))
    direction = add_empty(scene, "MMD direction", (0, 0, 2))

    # Simulate a material saved before scene lighting and reopen it in EEVEE.
    legacy = apply(obj, TOON, MATERIAL, slot=1, light=direction)
    assert USE_SCENE_LIGHTING not in legacy.destination
    legacy_path = folder / "legacy.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(legacy_path))
    bpy.ops.wm.open_mainfile(filepath=str(legacy_path), load_ui=False)
    scene, obj = bpy.context.scene, bpy.context.object
    direction = bpy.data.objects["MMD direction"]
    scene.render.engine = "BLENDER_EEVEE"
    material = obj.active_material
    assert not material.ninesync_mme_use_scene_lighting
    bright = np.array([0.8, 0.6, 0.4]) * texel[:3] * 0.4 * texel[3]
    close(sample(scene, folder), [*bright, 0.5])
    upgraded = apply(obj, TOON, MATERIAL, slot=1, light=direction)
    assert not upgraded.destination.ninesync_mme_use_scene_lighting
    assert SCENE_SURFACE in [item.name for item in upgraded.core.interface.items_tree]
    close(sample(scene, folder), [*bright, 0.5])
    bpy.ops.ninesync_fx.remove_effect(target=MATERIAL)

    declared_only = folder / "light_declaration_only.fx"
    declared_only.write_text(TOON.read_text().replace(
        "dot(normalize(v.normal), -LightRay) >= Threshold ? 1.0 : 0.25", "1.0"))
    shadow = folder / "shadow_role.fx"
    shadow.write_text(TOON.read_text().replace('MMDPass = "object"', 'MMDPass = "object_ss"'))
    for source, role in ((declared_only, None), (shadow, "object_ss")):
        result = apply(obj, source, MATERIAL, slot=1, light=direction, pass_type=role)
        assert SCENE_SURFACE not in [item.name for item in result.core.interface.items_tree]
        bpy.ops.ninesync_fx.remove_effect(target=MATERIAL)

    for source in (TOON.with_name("pmx_toon.fx"), TOON):
        result = apply(obj, source, MATERIAL, slot=1, light=direction, interpolate_vertices=True)
        material = result.destination
        assert material.ninesync_mme_use_scene_lighting
        assert sum(node.bl_idname == "ShaderNodeLightAccumulation" for node in result.core.nodes) == 1
        assert not any(node.bl_idname == "ShaderNodeShadowRaycast" for node in result.core.nodes)
        if source != TOON:
            bpy.ops.ninesync_fx.remove_effect(target=MATERIAL)
    key = sun(scene, "Key", (1, 1, 1), 0.0)
    close(sample(scene, folder), [*bright, 0.5])
    key.rotation_euler.x = pi / 2
    close(sample(scene, folder), [*(bright * 0.25), 0.5])
    fill = sun(scene, "Fill", (0, 0.25, 1), pi)
    tint = np.array(fill.data.color)
    key.rotation_euler.x = 0.0
    close(sample(scene, folder), [*(bright * (1 + 0.25 * tint)), 0.5])
    fill.rotation_euler.x = 0.0
    close(sample(scene, folder), [*(bright * (1 + tint)), 0.5])

    control = bpy.data.objects["MME Control"]
    control.location.x = 0.25
    close(sample(scene, folder), [*(bright * 0.5 * (1 + tint)), 0.5])
    control.location.x = 0.5

    # The ALL output still supplies the legacy shader to other engines.
    scene.render.engine = "CYCLES"
    enabled_in_cycles = sample(scene, folder)
    material.ninesync_mme_use_scene_lighting = False
    close(sample(scene, folder), enabled_in_cycles)
    material.ninesync_mme_use_scene_lighting = True
    scene.render.engine = "BLENDER_EEVEE"
    material.ninesync_mme_use_scene_lighting = False
    assert not any(node.get(SCENE_OUTPUT) for node in material.node_tree.nodes)
    close(sample(scene, folder), [*bright, 0.5])
    fill.rotation_euler.x = pi
    material.ninesync_mme_override_scene_light = True
    material.ninesync_mme_direction_picker = (0, 0, 1)
    close(sample(scene, folder), [*(bright * 0.25), 0.5])
    saved = folder / "disabled.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(saved))
    bpy.ops.wm.open_mainfile(filepath=str(saved), load_ui=False)
    assert bpy.ops.ninesync_fx.rebuild_fx_material() == {"FINISHED"}
    assert not bpy.context.object.active_material.ninesync_mme_use_scene_lighting
    close(sample(bpy.context.scene, folder), [*(bright * 0.25), 0.5])
    bpy.context.object.active_material.ninesync_mme_use_scene_lighting = True
    scene = bpy.context.scene
    close(sample(scene, folder), [*(bright * (1 + 0.25 * tint)), 0.5])
    bpy.data.objects["Key"].hide_render = bpy.data.objects["Fill"].hide_render = True
    lamp = bpy.data.lights.new("Point", "POINT")
    lamp.energy = 64 * pi
    lamp.use_custom_distance = True
    lamp.cutoff_distance = 100
    point = bpy.data.objects.new("Point", lamp)
    scene.collection.objects.link(point)
    point.location.z = 4.2
    near = sample(scene, folder)
    point.location.z = 8.2
    far = sample(scene, folder)
    assert near[0] > 0.02
    np.testing.assert_allclose(far[:3] / near[:3], 0.25, atol=0.02)
    close(far[3], 0.5)
    print("PASS scene lighting, alpha, MMD fallback, save/reopen and rebuild", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    if options.output:
        options.output.mkdir(parents=True, exist_ok=True)
        run(options.output.resolve())
    else:
        with TemporaryDirectory(prefix="ninesync_scene_lighting_") as directory:
            run(Path(directory))
