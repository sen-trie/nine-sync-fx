"""Shared Blender scenes, material inputs and render comparisons for live FX tests."""

import bpy
import numpy as np

import paths

paths.prepare()
from ninesync_fx.fx.errors import FxError
from ninesync_fx.runtime.live_fx import targets
from ninesync_fx.runtime.live_fx.analysis import analyze
from ninesync_fx.runtime.live_fx.targets import MATERIAL, apply, remove

FIX = paths.FIXTURES
TOON = FIX / "live_fx" / "model_toon.fx"
WAVE = FIX / "live_fx" / "model_wave.fx"
SCREEN = FIX / "live_fx" / "screen.fx"
FRAMES = (1, 10, 20)
CONTROL = {1: 0.25, 10: 0.5, 20: 0.9}
BONE = {1: 0.0, 10: 0.2, 20: -0.1}
MORPH = {1: 0.0, 10: 0.35, 20: 0.65}
BASE = np.array([0.8, 0.6, 0.4])
PIXEL = np.array([0.625, 0.5, 0.75])

SOURCE = """
float4x4 WVP : WORLDVIEWPROJECTION;
float4 VS(float4 p : POSITION) : POSITION { return mul(p, WVP); }
float4 PS() : COLOR { return float4(1, 0, 0, 1); }
technique Main < string MMDPass = "object"; > {
    pass P {
        VertexShader = compile vs_3_0 VS();
        PixelShader = compile ps_3_0 PS();
        ZEnable = TRUE; ZWriteEnable = TRUE; ZFunc = LESSEQUAL;
        AlphaBlendEnable = FALSE; BlendOp = ADD; AlphaTestEnable = FALSE;
        ColorWriteEnable = 15; FillMode = SOLID;
        StencilEnable = FALSE; StencilFunc = ALWAYS; StencilPass = REPLACE;
        StencilRef = 0; StencilWriteMask = 0;
        CULL_STATE
    }
}
"""


class MaterialInputs(bpy.types.PropertyGroup):
    diffuse_color: bpy.props.FloatVectorProperty(size=3)
    ambient_color: bpy.props.FloatVectorProperty(size=3)
    specular_color: bpy.props.FloatVectorProperty(size=3)
    alpha: bpy.props.FloatProperty(default=1)
    shininess: bpy.props.FloatProperty(default=1)


def reject(action, expected):
    try:
        action()
    except (FxError, OSError) as error:
        assert expected.lower() in str(error).lower(), str(error)
        return str(error)
    raise AssertionError("Expected rejection: " + expected)


def set_scene():
    scene = bpy.context.scene
    for obj in list(scene.objects):
        bpy.data.objects.remove(obj, do_unlink=True)
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 1
    scene.cycles.use_denoising = False
    scene.render.threads_mode = "FIXED"
    scene.render.threads = 4
    scene.render.resolution_x, scene.render.resolution_y = 96, 48
    scene.render.resolution_percentage = 100
    scene.view_settings.view_transform = "Standard"
    scene.render.fps = 25
    scene.render.fps_base = 1.0
    scene.frame_end = 20
    scene.world.color = (0.0, 0.0, 0.0)
    data = bpy.data.cameras.new("Test camera")
    data.type = "ORTHO"
    data.ortho_scale = 3.8
    camera = bpy.data.objects.new("Test camera", data)
    scene.collection.objects.link(camera)
    camera.location = (0.0, 0.0, 6.0)
    scene.camera = camera
    return scene


def add_empty(scene, name, xyz=(0.0, 0.0, 0.0)):
    obj = bpy.data.objects.new(name, None)
    scene.collection.objects.link(obj)
    obj.location = xyz
    return obj


def base_material(name, color):
    mat = bpy.data.materials.new(name)
    mat.diffuse_color = (*color, 1.0)
    tree = mat.node_tree
    for node in list(tree.nodes):
        if node.type == "BSDF_PRINCIPLED":
            tree.nodes.remove(node)
    shade = tree.nodes.new("ShaderNodeEmission")
    shade.inputs["Color"].default_value = (*color, 1.0)
    tree.links.new(shade.outputs[0], tree.nodes.get("Material Output").inputs["Surface"])
    return mat


def make_model(scene):
    data = bpy.data.meshes.new("Original mesh")
    data.from_pydata([(-1, -0.65, 0), (0, -0.65, 0), (1, -0.65, 0),
                      (-1, 0.65, 0), (0, 0.65, 0), (1, 0.65, 0)],
                     [], [(0, 1, 4, 3), (1, 2, 5, 4)])
    obj = bpy.data.objects.new("Demo model", data)
    scene.collection.objects.link(obj)
    original = [base_material("Keep material", (0.1, 0.2, 0.35)), base_material("Original material", BASE)]
    data.materials.append(original[0])
    data.materials.append(original[1])
    data.polygons[1].material_index = 1
    uv = data.uv_layers.new(name="Original UV")
    for polygon in data.polygons:
        for index, coords in zip(polygon.loop_indices, [(0, 0), (1, 0), (1, 1), (0, 1)]):
            uv.uv[index].vector = coords
    pixels = bpy.data.images.new("Original base image", 2, 2, alpha=True, float_buffer=True)
    pixels.pixels = [0.25, 0.75, 0.5, 1.0] * 2 + [*PIXEL, 1.0] * 2
    pixels.pack()
    node = original[1].node_tree.nodes.new("ShaderNodeTexImage")
    node.name = "mmd_base_tex"
    node.image = pixels
    basis = obj.shape_key_add(name="Basis")
    lift = obj.shape_key_add(name="Lift")
    for source, point in zip(basis.data, lift.data):
        point.co.z = source.co.z + 0.18
    for frame, value in MORPH.items():
        lift.value = value
        lift.keyframe_insert("value", frame=frame)

    arm = bpy.data.armatures.new("Original armature")
    rig = bpy.data.objects.new("Demo Rig", arm)
    scene.collection.objects.link(rig)
    bpy.context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    for name, x in (("Main", 0.0), ("Signal", 0.0)):
        bone = arm.edit_bones.new(name)
        bone.head, bone.tail = (x, 0, 0), (x, 1, 0)
        bone.use_deform = name == "Main"
    bpy.ops.object.mode_set(mode="OBJECT")
    rig.select_set(False)
    for frame, value in BONE.items():
        main = rig.pose.bones["Main"]
        main.location.x = 0.1 + value * 0.2
        main.rotation_mode = "XYZ"
        main.rotation_euler.y = value * 0.25
        main.keyframe_insert("location", frame=frame)
        main.keyframe_insert("rotation_euler", frame=frame)
        signal = rig.pose.bones["Signal"]
        signal.location.z = value
        signal.keyframe_insert("location", frame=frame)
    group = obj.vertex_groups.new(name="Main")
    group.add(range(len(data.vertices)), 1.0, "REPLACE")
    modifier = obj.modifiers.new("Original skinning", "ARMATURE")
    modifier.object = rig
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    # Exercise an object-local override while a second object shares the underlying mesh and materials.
    sibling = bpy.data.objects.new("Linked model", data)
    scene.collection.objects.link(sibling)
    sibling.hide_render = True
    sibling.hide_viewport = True
    return obj, rig, original, sibling


def vertices(scene, obj, frame):
    scene.frame_set(frame)
    deps = bpy.context.evaluated_depsgraph_get()
    evaluated = obj.evaluated_get(deps)
    mesh = evaluated.to_mesh()
    try:
        return np.array([tuple(v.co) for v in mesh.vertices])
    finally:
        evaluated.to_mesh_clear()


def assert_near(actual, expected, limit=2e-5):
    error = float(np.max(np.abs(np.array(actual) - np.array(expected))))
    assert error < limit, f"error {error} > {limit}, actual={actual}, expected={expected}"
    return error


def render(scene, path, frame):
    scene.frame_set(frame)
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.render.image_settings.color_depth = "32"
    scene.render.filepath = str(path)
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(str(path), check_existing=False)
    data = np.array(image.pixels[:]).reshape(image.size[1], image.size[0], 4)
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_depth = "8"
    image.save_render(str(path.with_suffix(".png")), scene=scene)
    bpy.data.images.remove(image)
    return data


def swatch(image):
    return image[32, 61, :3]
