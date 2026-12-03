"""Exercise the Blender import operators with original paired and self-contained effects."""
import argparse
from pathlib import Path
import sys

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from t_middle_converters import set_scene
from t_middle_pmx import load_importer, model_object, position_camera, resolve_textures
import harness_fx  # Registers NineSync FX for operator tests.
from ninesync_fx.fx.loader import fx_parse_file
from ninesync_fx.runtime.middle.analysis import MATERIAL, RENDER
from ninesync_fx.runtime.middle.raster_targets import CONFIG
from ninesync_fx.runtime.middle.render_policy import scene_inputs
from ninesync_fx.runtime.middle.targets import ORIGINAL, TOKEN, _core_node
from ninesync_fx.runtime.middle.controllers import saved_bindings
from ninesync_fx.runtime.middle.morph_controls import accessory_slider, effect_shape_keys
from ninesync_fx.ui.operators.middle_setup import companion_effect, matching_model, requires_sun


def run(args):
    pmx, importer = load_importer(args.mmd_tools)
    from mmd_tools.core.pmd.importer import import_pmd_to_pmx

    scene = set_scene()
    scene.render.resolution_x, scene.render.resolution_y = 64, 48
    beam = next((args.effects / "BeamMan").rglob("BeamCharge.pmd"))
    source = beam.with_suffix(".fx")
    target = beam.with_name("BeamCharge_Tgt.x")
    assert companion_effect(target) == (str(source), beam.name, target.name)
    assert scene_inputs(fx_parse_file(str(source))) == (False, False)
    assert matching_model(bpy.context, beam.name) is None

    model = import_pmd_to_pmx(str(beam))
    resolve_textures(model, beam, beam.parent)
    importer().execute(pmx=model, scale=.08, types={"MESH", "ARMATURE", "MORPHS"}, fix_bone_order=False)
    obj = model_object(scene, model)
    position_camera(scene, obj)
    bpy.context.view_layer.objects.active = obj
    assert matching_model(bpy.context, beam.name) == obj
    accessory = bpy.ops.import_scene.ninesync_fx_accessory
    camera = scene.camera
    scene.camera = None
    keys = effect_shape_keys(scene, obj, source)
    assert {"\u9032\u884c", "\u8ddd\u96e2"} <= keys.keys()
    animated = keys["\u9032\u884c"]
    animated.value = .25
    animated.keyframe_insert("value", frame=1)
    assert accessory(filepath=str(target), bind_shape_keys=True) == {"FINISHED"}
    assert CONFIG not in obj
    wrapper = next(mod.node_group for mod in obj.modifiers if mod.type == "NODES" and mod.node_group.get(TOKEN))
    bound = saved_bindings(_core_node(wrapper, wrapper[TOKEN]).node_tree)[target.name]
    assert bound["ninesync_mme_name"] == target.name
    assert accessory_slider(animated, scene) is None
    distance = keys["\u8ddd\u96e2"]
    owner, prop = accessory_slider(distance, scene)
    assert owner == bound
    owner.keyframe_insert(prop, frame=1)
    owner["Morph " + distance.name] = .375
    owner.keyframe_insert(prop, frame=2)
    scene.frame_set(2)
    assert abs(distance.value - .375) < 1e-6 and abs(animated.value - .25) < 1e-6
    scene.camera = camera
    print("PASS BeamCharge applies editable deformation automatically without a camera", flush=True)

    reflect = next((args.effects / "BeamMan").rglob("ReflectBeam.pmd"), None)
    if reflect:
        scene = set_scene()
        scene.render.resolution_x, scene.render.resolution_y = 64, 48
        model = import_pmd_to_pmx(str(reflect))
        resolve_textures(model, reflect, reflect.parent)
        importer().execute(pmx=model, scale=.08, types={"MESH", "ARMATURE", "MORPHS"}, fix_bone_order=False)
        obj = model_object(scene, model)
        bpy.context.view_layer.objects.active = obj
        target = reflect.with_name("reflect_tgt.x")
        assert accessory(filepath=str(target), bind_shape_keys=True) == {"FINISHED"}
        distance = effect_shape_keys(scene, obj, reflect.with_suffix(".fx"))["\u8ddd\u96e2"]
        owner, prop = accessory_slider(distance, scene)
        assert owner["ninesync_mme_name"] == target.name and owner.path_resolve(prop) == distance.value
        print("PASS fresh ReflectBeam reads shape-key controls from its target accessory", flush=True)

    shadow = args.effects / "DropShadow_0_3" / "DropShadow.x"
    assert scene_inputs(fx_parse_file(str(shadow.with_suffix(".fx")))) == (True, True)
    before = set(scene.objects)
    for operator, filepath in ((accessory, shadow),
                               (bpy.ops.ninesync_fx.middle_apply, shadow.with_suffix(".fx"))):
        try:
            operator(filepath=str(filepath))
        except RuntimeError as error:
            assert "scene rendering" in str(error)
        else:
            raise AssertionError("Scene-render-only FX was accepted by a live import operator.")
        assert set(scene.objects) == before
    assert accessory(filepath=str(shadow), use_effect=False) == {"FINISHED"}
    assert any(obj.type == "MESH" for obj in set(scene.objects) - before)
    print("PASS DropShadow FX is out of support, and imports as plain geometry on request", flush=True)

    if args.toon_model:
        scene = set_scene()
        model = pmx.load(str(args.toon_model))
        resolve_textures(model, args.toon_model, args.toon_model.parent)
        importer().execute(pmx=model, scale=.08, types={"MESH", "ARMATURE", "MORPHS"}, fix_bone_order=False)
        obj = model_object(scene, model)
        bpy.context.view_layer.objects.active = obj
        obj.active_material_index = next(i for i, slot in enumerate(obj.material_slots) if slot.name == "\u9854")
        face = args.effects / "ToonDX" / "Toon" / "\u9854.fx"
        assert not any(light.type == "LIGHT" for light in scene.objects)
        assert not requires_sun(face, MATERIAL) and not requires_sun(face, RENDER)
        assert bpy.ops.ninesync_fx.middle_apply(filepath=str(face), material_scope="ACTIVE",
                                              create_sun=True) == {"FINISHED"}
        assert obj.active_material.get(ORIGINAL) and not any(light.type == "LIGHT" for light in scene.objects)
        print("PASS original ToonDX without Sun through Apply Effect", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--effects", required=True, type=Path)
    parser.add_argument("--mmd-tools", required=True, type=Path)
    parser.add_argument("--toon-model", type=Path)
    run(parser.parse_args(sys.argv[sys.argv.index("--") + 1:]))
