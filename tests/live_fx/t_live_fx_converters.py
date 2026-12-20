"""Headless integration and evidence for live material and deformation destinations."""

import argparse
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paths

paths.prepare()

from ninesync_fx.fx.loader import fx_parse_file
from ninesync_fx.fx.types import FxValue
from ninesync_fx.nodes.backend_ps import MmePsBackend
from ninesync_fx.nodes.socket import MmeSock
from ninesync_fx.runtime.live_fx import images, targets
from ninesync_fx.runtime.live_fx.vertex import VERTEX_CORE
from ninesync_fx.runtime.live_fx.sampling import sample_base_linear
from ninesync_fx.runtime.live_fx.analysis import analyze
from ninesync_fx.runtime.live_fx.compiler import (LIGHT_ATTRIBUTE, LIGHT_COLOR_ATTRIBUTE, LIGHT_INPUTS,
                                                LIGHT_VECTOR, LIVE_LIGHT, MANUAL_LIGHT)
from ninesync_fx.runtime.live_fx.scene_inputs import LIGHT_TRANSFORM, LIGHT_ROTATION
from ninesync_fx.runtime.live_fx.targets import DEFORM, MATERIAL, apply, inspect_bindings, material_batch, remove, retarget
from ninesync_fx.ui.operators.apply_effect import material_camera_inputs
from ninesync_fx.ui.panels.fx_materials import _bind_pass_light
from live_helpers import (
    BASE, BONE, CONTROL, FIX, FRAMES, MORPH, PIXEL, SCREEN, TOON, WAVE,
    add_empty, assert_near, make_model, reject, render, set_scene, swatch, vertices,
)

tests = []


def passed(key, detail):
    tests.append(key)
    print(f"PASS {key} {detail}", flush=True)


def wave_expected(scene, positions, frame, control, amplitude=0.2, frequency=1.25, offset=0.0):
    expected = positions.copy()
    expected[:, 2] += offset + amplitude * control * (1 + BONE[frame] + MORPH[frame]) * np.sin(
        (positions[:, 0] - control) * frequency + frame / scene.render.fps
    )
    return expected


def shade(result):
    return next(n for n in result.destination.node_tree.nodes if n.type == "GROUP" and n.node_tree == result.core)


def modifier_port(mod, name):
    key = next(i.identifier for i in mod.node_group.interface.items_tree if i.in_out == "INPUT" and i.name == name)
    return getattr(mod.properties.inputs, key)


def owned_counts():
    groups = [g for g in bpy.data.node_groups if g.get("ninesync_fx_token")]
    material = [m for m in bpy.data.materials if m.get("ninesync_fx_token")]
    drivers = sum(len(g.animation_data.drivers) for g in groups if g.animation_data)
    return len(material), len(groups), drivers, len(bpy.data.meshes), len(bpy.data.objects)


def elapsed(action, repeats):
    start = perf_counter()
    for _ in range(repeats):
        action()
    return 1000 * (perf_counter() - start) / repeats


def check_material_batch(output):
    source = bpy.data.images.new("Batch texture", 3, 2, alpha=True)
    source.pixels[:] = [0.2, 0.4, 0.8, 0.5] * 6
    source.file_format = "PNG"
    source.filepath_raw = str(output / "batch.png")
    source.save()
    bpy.data.images.remove(source)
    source = bpy.data.images.load(str(output / "batch.png"))
    with material_batch():
        external = images.encoded_image(source)
        assert external == images.encoded_image(source)
        expected = tuple(external.pixels)
    source.pack()
    tree = bpy.data.node_groups.new("Sampler test", "ShaderNodeTree")
    try:
        with material_batch():
            encoded = images.encoded_image(source)
            assert encoded.packed_file and tuple(encoded.pixels) == expected
            assert source.colorspace_settings.name == "sRGB"
            B = MmePsBackend(tree)
            u = MmeSock(B.new("ShaderNodeValue").outputs[0])
            for mode in ("EXTEND", "REPEAT"):
                sample_base_linear(B, encoded, u, 0.5, mode)
            groups = [n.node_tree for n in tree.nodes if n.type == "GROUP"]
            assert len(groups) == 4 and len(set(groups)) == 2
            assert all(n.type != "TEX_IMAGE" for g in groups for n in g.nodes)
            assert images.views_current([tree])
            def saturate(x):
                return B.native_intrinsic(None, "saturate", [FxValue(("f", ()), [x])]).c[0]
            bounded = saturate(u)
            assert saturate(bounded).socket == bounded.socket
            raise RuntimeError("abort batch")
    except RuntimeError as error:
        assert str(error) == "abort batch"
    assert images.batch_signatures.get() is None
    source.pixels[0] = 0.75
    source.update()
    with material_batch():
        assert not images.views_current([tree])
        edited = images.encoded_image(source)
        assert edited != encoded and abs(edited.pixels[0] - source.pixels[0]) < 0.005
    bpy.data.node_groups.remove(tree)
    from ninesync_fx.runtime.live_fx.node_library import discard_groups
    discard_groups(groups)
    images.discard_unused()
    bpy.data.images.remove(source)
    passed("M-07", "Shared sampler math, repeated clamp, packed and external textures, edits after a failed batch.")


def check_material_inputs(output, obj, source, light):
    shader = output / "model-inputs.fx"
    image = bpy.data.images.new("Threshold test", 2, 2)
    image.filepath_raw = str(output / "threshold.png")
    image.file_format = "PNG"
    image.save()
    bpy.data.images.remove(image)
    source = source.replace("texture BaseMap : MATERIALTEXTURE;",
                            'texture2D BaseMap : TEXTURE < string ResourceName = "threshold.png"; >;')
    source = source.replace("pass SurfacePass {", "pass SurfacePass { CullMode = NONE; AlphaTestEnable = TRUE;")
    source = source.replace("AddressU = CLAMP;", "AddressU = CLAMP; AddressW = CLAMP;")
    bias = "o.position.z -= max(0, (int)((distanceToCamera - 6000) * 0.04));"
    source = source.replace("o.uv = v.uv;", "float distanceToCamera = length(v.position.xyz); " + bias + " o.uv = v.uv;")
    shader.write_text(source)
    counts = []
    for _ in range(2):
        result = apply(obj, shader, MATERIAL, slot=1, light=light, force_rebuild=True, interpolate_vertices=True)
        assert any("depth bias" in warning for warning in result.warnings)
        assert not result.destination.use_backface_culling
        trees = (result.core, result.core[VERTEX_CORE])
        assert all(link.is_valid for tree in trees for link in tree.links)
        assert not any(n.label == "Blender projection" for n in trees[1].nodes)
        counts.append(tuple((len(tree.nodes), len(tree.links)) for tree in trees))
    assert counts[0] == counts[1]
    remove(obj, MATERIAL, slot=1)
    fade = "o.position.z -= 0.0005 * saturate(distanceToCamera) * o.position.w;"
    shader.write_text(source.replace(bias, fade))
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    assert any("depth bias" in warning for warning in result.warnings)
    remove(obj, MATERIAL, slot=1)
    for unsafe in (fade.replace("0.0005", "0.5"), fade.replace("o.position.w", "v.position.w")):
        shader.write_text(source.replace(bias, unsafe))
        reject(lambda: apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True), "projection")
    overlay = "float Offset < float UIMax = 0.002; > = 0.0002;\n" + source.replace(bias, """
        float rank = 4.0;
        float fade = 1.0 - smoothstep(8.0, 24.0, distanceToCamera);
        o.position.z -= max(Offset, 0.0) * fade * rank * o.position.w;
    """)
    shader.write_text(overlay)
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    assert any("depth bias" in warning for warning in result.warnings)
    remove(obj, MATERIAL, slot=1)
    for unsafe in (overlay.replace("0.002;", "0.2;"), overlay.replace("rank = 4.0", "rank = distanceToCamera"),
                   overlay.replace("1.0 - smoothstep", "2.0 - smoothstep")):
        shader.write_text(unsafe)
        reject(lambda: apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True), "projection")
    shader.write_text(source.replace(bias, "o.position.z *= 0.5;"))
    reject(lambda: apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True), "projection")
    # A disabled light marker clips only its own material slot.
    shader.write_text(source.replace(bias, "o.position = float4(0, 0, 1, 0);"))
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    assert any("clips the entire draw" in warning for warning in result.warnings)
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
    assert [face.material_index for face in evaluated.data.polygons] == [0]
    remove(obj, MATERIAL, slot=1)
    shader.write_text(source.replace(bias, "o.position = float4(0, 0, 1, 1);"))
    reject(lambda: apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True), "projection")
    shader.write_text(source.replace("CullMode = NONE", "CullMode = CW"))
    assert any("pass states" in problem for problem in analyze(shader).problems)
    # Preserve the base material when a second pass draws only an outline.
    paired = source.rsplit("}", 1)[0] + """
    pass DrawEdge {
        CullMode = CW;
        VertexShader = compile vs_3_0 VS();
        PixelShader = compile ps_3_0 PS();
    }
    }"""
    shader.write_text(paired.replace("DrawEdge", "ExtraLight"))
    assert any("one object draw" in problem for problem in analyze(shader).problems)
    named = paired.replace(' : TEXTURE < string ResourceName = "threshold.png"; >', '')
    named = named.replace("AddressU = CLAMP;", "AddressU = WRAP;")
    named = named.replace("AddressW = CLAMP;", "AddressW = CLAMP; SrgbTexture = TRUE;")
    named = "float ClipScale = 1;\n" + named.replace(bias, "o.position *= ClipScale;")
    shader.write_text(named)
    material = obj.material_slots[1].material
    node = material.node_tree.nodes.new("ShaderNodeTexImage")
    node.name = "BaseMap"
    node.image = material.node_tree.nodes["mmd_base_tex"].image
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    assert any("outline pass" in message for message in result.warnings)
    assert any("named image" in message for message in result.warnings)
    assert any("clip scale" in message for message in result.warnings)
    from ninesync_fx.nodes.library_store import mme_group_closure
    assert any(n.label == "Decode sRGB sample" for tree in mme_group_closure([result.core]) for n in tree.nodes)
    remove(obj, MATERIAL, slot=1)
    material.node_tree.nodes.remove(node)
    shader.write_text(source.replace(bias, "").replace("distanceToCamera = length(v.position.xyz)",
                                                      "distanceToCamera = pow(v.position.x)"))
    reject(lambda: apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True), "base and exponent")
    passed("M-12", "Resource-backed textures and depth bias rebuild with stable, pruned graphs.")


def check_world_deformation(output, scene, obj):
    shader = output / "world-deform.fx"
    shader.write_text("""
    float4x4 W : WORLD;
    float4x4 VP : VIEWPROJECTION;
    float4 VS(float4 p : POSITION) : POSITION {
        p = mul(p, W);
        float2 a, b;
        float4(a, b) = float4(1, 2, 3, 4);
        p.x += b.y - a.y;
        return mul(p, VP);
    }
    float4 PS() : COLOR { return 1; }
    technique Main < string MMDPass = "object"; > {
        pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
    }
    """)
    saved = obj.matrix_basis.copy()
    try:
        obj.location = (1, -2, 3)
        obj.scale = (2, 3, 4)
        obj.rotation_euler.z = np.pi / 2
        before = vertices(scene, obj, 1)
        result = apply(obj, shader, DEFORM)
        assert_near(vertices(scene, obj, 1), before + (0, -2/3, 0))
        assert all(link.is_valid for link in result.core.links)
        assert not any(n.label == "Blender projection" for n in result.core.nodes)
        remove(obj, DEFORM)
        shader.write_text(shader.read_text().replace("W : WORLD;", "W : WORLDVIEW;")
                          .replace("VP : VIEWPROJECTION;", "VP : PROJECTION;"))
        result = apply(obj, shader, DEFORM)
        delta = obj.matrix_world.to_3x3().inverted() @ scene.camera.matrix_world.to_3x3().col[0]
        assert_near(vertices(scene, obj, 1), before + 2 * np.array(delta))
        remove(obj, DEFORM)
        shader.write_text("""
        float4 Forward : DIRECTION < string Object = "Camera"; >;
        float4x4 WVP : WORLDVIEWPROJECTION;
        float4 VS(float4 p : POSITION) : POSITION { return mul(p + Forward, WVP); }
        float4 PS() : COLOR { return 1; }
        technique Main < string MMDPass = "object"; > {
            pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
        }
        """)
        assert "DIRECTION" in analyze(shader).camera_inputs
        apply(obj, shader, DEFORM)
        forward = -scene.camera.matrix_world.col[2].to_3d().normalized()
        assert_near(vertices(scene, obj, 1), before + np.array(forward))
        remove(obj, DEFORM)
        shader.write_text("""
        float4x4 WVP : WORLDVIEWPROJECTION;
        float4 VS(float4 p : POSITION, float2 uv : TEXCOORD0) : POSITION {
            p.y += uv.x;
            float4 clip = mul(p, WVP);
            if (p.x > 0.5) { clip = float4(0, 0, 0, -1); }
            return clip;
        }
        float4 PS() : COLOR { return 1; }
        technique Main < string MMDPass = "object"; > {
            pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
        }
        """)
        result = apply(obj, shader, DEFORM)
        assert result.core["ninesync_fx_split_corners"]
        assert any("culled point" in message for message in result.warnings)
        expected = []
        for loop in obj.data.loops:
            p = before[loop.vertex_index].copy()
            if p[0] <= 0.5:
                p[2] += obj.data.uv_layers[0].uv[loop.index].vector.x
                expected.append(tuple(p))
        assert_near(sorted(map(tuple, vertices(scene, obj, 1))), sorted(expected))
        remove(obj, DEFORM)
        assert_near(vertices(scene, obj, 1), before)
        shader.write_text(shader.read_text().replace("clip = float4(0, 0, 0, -1);", "clip.z = -2;"))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("culled point" in message for message in result.warnings)
        evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
        assert [face.material_index for face in evaluated.data.polygons] == [0]
        remove(obj, MATERIAL, slot=1)
        assert_near(vertices(scene, obj, 1), before)
        shader.write_text("""
        texture Scene : OFFSCREENRENDERTARGET;
        sampler2D Capture = sampler_state { Texture = <Scene>; };
        """ + shader.read_text().replace("clip.z = -2;", "clip.w = -2;").replace(
            "return 1;", "return tex2D(Capture, float2(0, 0));"))
        result = apply(obj, shader, DEFORM)
        assert any("omits pixel shading" in message for message in result.warnings)
        assert_near(sorted(map(tuple, vertices(scene, obj, 1))), sorted(expected))
        remove(obj, DEFORM)
        shader.write_text(shader.read_text().replace("p.y += uv.x;", "p.y += tex2Dlod(Capture, float4(uv,0,0)).x;"))
        assert DEFORM not in analyze(shader, destination=DEFORM).targets
        shader.write_text("""
        int Copies = 4;
        int index = 0;
        float4x4 WVP : WORLDVIEWPROJECTION;
        float4 Clone(float4 p) {
            if (index >= 2) { p.xyzw = 0; return p; }
            p.x += index * 4;
            p.y += noise(float2(index, 0)) + noise(float2(0, index));
            return p;
        }
        float4 VS(float4 p : POSITION) : POSITION { return mul(Clone(p), WVP); }
        float4 PS() : COLOR { return 1; }
        technique Main < string MMDPass = "object";
            string Script = "LoopByCount=Copies; LoopGetIndex=index; Pass=P; LoopEnd=;"; > {
            pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
        }
        """)
        result = apply(obj, shader, DEFORM)
        noise_groups = [n.node_tree for n in result.core.nodes if n.label == "2D gradient noise"]
        assert len(noise_groups) == 2 and noise_groups[0] == noise_groups[1]
        expected = np.concatenate([before, before + (4, 0, 0)])
        assert_near(sorted(map(tuple, vertices(scene, obj, 1))), sorted(map(tuple, expected)))
        remove(obj, DEFORM)
        shader.write_text(shader.read_text().replace("index >= 2", "p.x > 0"))
        reject(lambda: apply(obj, shader, DEFORM), "loop-index")
    finally:
        obj.matrix_basis = saved
        scene.frame_set(1)
    passed("G-05", "World-space deformation recovers local coordinates on a transformed model.")


def check_model_variants(output, obj, light):
    from struct import pack_into
    from types import SimpleNamespace
    from ninesync_fx.fx.interp.intrinsics import fx_i_noise
    from ninesync_fx.fx.interp.numpy_backend import FxNumpyBackend
    from ninesync_fx.fx.preprocessor import FxPreprocessor
    from ninesync_fx.fx.types import FxValue
    from ninesync_fx.nodes.images import mme_effect_image

    spans = []
    pre = FxPreprocessor(output, trace_line=lambda _, span, *args: spans.append(span))
    expanded = pre.run_text('#define JOIN(a,b) a##b\nJOIN(\n Eye,\n Overlay)\n#undef JOIN', output)
    assert expanded.strip() == "EyeOverlay" and spans == [(1, 1), (2, 4), (5, 5)]
    expanded = pre.run_text("""
    #define SHADOW_PASS(x)
    #define COLOR_PASS(x) pass x {}
    #define EXTRA1 SHADOW_PASS
    #define EXTRA2 COLOR_PASS
    #define DRAW(x) EXTRA1(x) EXTRA2(x)
    #define SELF(x) SELF(x)
    DRAW(Main)
    EXTRA2 (
        Second)
    SELF(0)
    """, output)
    assert expanded.split() == ["pass", "Main", "{}", "pass", "Second", "{}", "SELF(0)"]

    coords = np.array([0., 0.25, 289.25, -1., -0.00001, 0.00001])
    point = FxValue(("f", (2,)), [coords, np.zeros_like(coords)])
    executor = SimpleNamespace(B=FxNumpyBackend(), eval=lambda value: value)
    noise = fx_i_noise(executor, [point]).c[0]
    assert_near(noise[[0, 3]], [0, 0])
    assert abs(noise[1]) > 0.05 and abs(noise[1] - noise[2]) < 1e-6
    assert abs(noise[-1] - noise[-2]) < 0.00003

    data = bytearray(128 + 16)
    pack_into("<4s7I", data, 0, b"DDS ", 124, 8, 2, 1, 8, 0, 1)
    pack_into("<3I", data, 76, 32, 4, 36)
    pack_into("<8H", data, 128, 65535, 0, 0, 65535, 0, 32768, 0, 65535)
    path = output / "lookup.dds"
    path.write_bytes(data)
    image = mme_effect_image(str(path))
    assert image == mme_effect_image(str(path)) and image.packed_file
    assert_near(image.pixels[:], [0, 32768 / 65535, 0, 1, 1, 0, 0, 1])

    shader = output / "model-variants.fx"
    source = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    float4x4 LV : VIEW < string Object = "Light"; >;
    float4x4 WV : WORLDVIEW;
    int VertexCount;
    struct S { float4 p : POSITION; float3 tint : COLOR0; };
    S VS(float4 pos : POSITION, float4 n : NORMAL, int i : _INDEX) {
        S o;
        o.p = mul(pos, WVP);
        o.tint = mul(n, LV).xyz + mul(pos, WV).xyz + (float)i / VertexCount;
        return o;
    }
    float4 PS(S s) : COLOR0 { return float4(s.tint,1); }
    technique Main < string MMDPass = "object"; > {
        pass P { SRGBWriteEnable = 0; VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
    }
    """
    shader.write_text(source.replace("SRGBWriteEnable = 0", "SRGBWriteEnable = 1"))
    assert any("srgbwriteenable" in problem for problem in analyze(shader, destination=MATERIAL).problems)
    shader.write_text(source)
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    tree = result.core[VERTEX_CORE]
    assert sum(n.bl_idname == "GeometryNodeAttributeDomainSize" for n in tree.nodes) == 1
    assert all(link.is_valid for link in tree.links)
    remove(obj, MATERIAL, slot=1)

    shader.write_text(source[:source.index("S VS")] + """
    bool active[MMM_LightCount] : LIGHTENABLES;
    float3 rays[MMM_LightCount] : LIGHTDIRECTIONS;
    S VS(MMM_SKINNING_INPUT v) {
        MMM_SKINNING_OUTPUT skin = MMM_SkinnedPositionNormal(v.Pos, v.Normal, v.BlendWeight,
            v.BlendIndices, v.SdefC, v.SdefR0, v.SdefR1);
        S o;
        o.p = mul(skin.Position, WVP);
        o.tint = active[0] ? skin.Normal * rays[0] : float3(0,0,0);
        return o;
    }
    """ + source[source.index("float4 PS"):])
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    assert any("MMM" in warning for warning in result.warnings)
    assert all(link.is_valid for link in result.core[VERTEX_CORE].links)
    remove(obj, MATERIAL, slot=1)
    passed("M-13", "Numeric DDS, model matrices, point indices and evaluated MMM skin inputs.")


def check_cube_sampler(output, obj, light):
    from struct import pack_into
    from ninesync_fx.fx.interp.numpy_backend import FxNumpyBackend
    from ninesync_fx.fx.dds import load_cube_faces
    from ninesync_fx.nodes.library_store import mme_group_closure
    from ninesync_fx.runtime.live_fx.cubemap import address, cube_image

    data = bytearray(128 + 6 * 4)
    pack_into("<4s7I", data, 0, b"DDS ", 124, 8, 2, 2, 2, 0, 1)
    pack_into("<8I", data, 76, 32, 0x20000, 0, 8, 255, 0, 0, 0)
    pack_into("<I", data, 112, 0xfe00)
    data[128:] = bytes(range(24))
    path = output / "faces.dds"
    path.write_bytes(data)
    mip_path = output / "faces-mips.dds"
    mip_header = data[:128]
    pack_into("<I", mip_header, 8, 0x20008)
    pack_into("<I", mip_header, 28, 2)
    mip_path.write_bytes(mip_header + b"".join(bytes([i] * 4 + [128 + i]) for i in range(6)))
    assert_near(load_cube_faces(mip_path)[:, 0, 0, 0] * 255, np.arange(6))
    assert_near(load_cube_faces(mip_path, 1)[:, 0, 0, 0] * 255, 128 + np.arange(6))
    assert_near(load_cube_faces(mip_path, 9), load_cube_faces(mip_path, 1))
    assert cube_image(mip_path, 1) != cube_image(mip_path)
    assert cube_image(mip_path, 1) == cube_image(mip_path, 1)
    atlas = cube_image(path)
    assert atlas == cube_image(path)
    pixels = np.array(atlas.pixels[:]).reshape(8, 12, 4)[::-1]
    for i in range(6):
        axis, sign = divmod(i, 2)
        xyz = np.eye(3)[axis] * (-1 if sign else 1)
        uv = address(FxNumpyBackend(), xyz, 0.5)
        assert_near(uv, ((axis + 0.5) / 3, (sign + 0.5) / 2))
        assert_near(pixels[4*sign:4*sign+4, 4*axis:4*axis+4, 0] * 255,
                    np.pad(np.arange(4).reshape(2, 2) + 4*i, 1, mode="edge"))
    assert_near(address(FxNumpyBackend(), (1., .5, -.5), .5), (.625/3, .375/2))
    bc1 = output / "compressed.dds"
    compressed = bytearray(128 + 6 * 8)
    compressed[:128] = data[:128]
    pack_into("<4I", compressed, 8, 0, 4, 4, 8)
    pack_into("<II4s", compressed, 76, 32, 4, b"DXT1")
    pack_into("<HHI", compressed, 128, 0xf800, 0x001f, 0xe4)
    pack_into("<HHI", compressed, 136, 0x001f, 0xf800, 0xe4)
    bc1.write_bytes(compressed)
    faces = load_cube_faces(bc1)
    assert_near(faces[0, 0, :, 0], (1, 0, 2/3, 1/3))
    assert_near(faces[1, 0, :, 3], (1, 1, 1, 0))
    bc3 = output / "faces-bc3.dds"
    header = compressed[:128]
    pack_into("<I", header, 20, 16)
    pack_into("<4s", header, 84, b"DXT5")
    block = bytes([255, 0, 8, 0, 0, 0, 0, 0]) + compressed[128:136]
    bc3.write_bytes(header + block * 6)
    assert_near(load_cube_faces(bc3)[5, 0, :, 3], (1, 0, 1, 1))
    shader = output / "cube.fx"
    shader.write_text("""
    textureCUBE Map < string ResourceName = "faces.dds"; >;
    sampler Cube = sampler_state { Texture = <Map>; };
    float4x4 WVP : WORLDVIEWPROJECTION;
    struct S { float4 p : POSITION; float3 n : TEXCOORD0; };
    S VS(float4 p: POSITION, float3 n: NORMAL) {
        S o; o.p = mul(p, WVP); o.n = n; return o;
    }
    float4 PS(S s) : COLOR { return texCUBE(Cube, s.n) + texCUBE(Cube, -s.n); }
    technique Main < string MMDPass = "object"; > {
        pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
    }
    """)
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    calls = [n.node_tree for tree in mme_group_closure([result.core])
             for n in tree.nodes if n.label == "Cube face address"]
    assert len(calls) == 2 and calls[0] == calls[1]
    assert all(n.type != "TEX_IMAGE" for n in calls[0].nodes)
    remove(obj, MATERIAL, slot=1)
    original = obj.material_slots[1].material
    binding = original.node_tree.nodes.new("ShaderNodeTexImage")
    binding.name = "Map"
    binding.image = cube_image(bc1)
    try:
        result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
        assert not any("Bound cube" in warning for warning in result.warnings)
        remove(obj, MATERIAL, slot=1)
        shader.write_text(shader.read_text().replace("faces.dds", "missing.dds"))
        result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
        assert any("Bound cube 'Map'" in warning for warning in result.warnings)
        assert all(link.is_valid for link in result.core.links)
        remove(obj, MATERIAL, slot=1)
    finally:
        original.node_tree.nodes.remove(binding)
    passed("M-14", "Six DDS faces and one reusable, image-independent cube address group.")


def check_animation(output, obj, source, light):
    from ninesync_fx.nodes.library_store import mme_group_closure
    try:
        from PIL import Image
    except ImportError:
        print("SKIP M-15 requires Pillow")
        return
    path = output / "frames.png"
    frames = [Image.new("RGBA", (2, 2), color) for color in ("red", "blue")]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=100, loop=0)
    shader = output / "frames.fx"
    shader.write_text(source.replace("texture BaseMap : MATERIALTEXTURE;",
        'texture2D BaseMap : ANIMATEDTEXTURE < string ResourceName = "frames.png"; >;'))
    result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
    trees = list(mme_group_closure([result.core]))
    assert all(link.is_valid for tree in trees for link in tree.links)
    assert any(n.label == "Animated texture address" for tree in trees for n in tree.nodes)
    image = next(n.image for tree in trees for n in tree.nodes
                 if n.type == "TEX_IMAGE" and n.image and n.image.get("ninesync_animation"))
    assert image.packed_file and tuple(image["frame_grid"]) == (2, 1, 2)
    assert image["frame_rate"] == 10
    assert_near(image.pixels[:4], (1, 0, 0, 1))
    assert_near(image.pixels[16:20], (0, 0, 1, 1))
    remove(obj, MATERIAL, slot=1)
    from ninesync_fx.runtime.live_fx.animated_texture import frame_atlas
    stripes = output / "stripes.png"
    frames[0].putpixel((1, 0), (0, 255, 0, 255))
    frames[0].save(stripes, save_all=True, append_images=frames[1:], duration=100, loop=0)
    clamped = frame_atlas(stripes)
    repeated = frame_atlas(stripes, wrap=True)
    # First source row after Blender's vertical flip. Left padding must
    # repeat the opposite edge of this frame, never the neighboring tile.
    start = 2 * repeated.size[0] * 4
    assert_near(clamped.pixels[start:start+4], (1, 0, 0, 1))
    assert_near(repeated.pixels[start:start+4], (0, 1, 0, 1))
    from unittest.mock import patch
    from ninesync_fx.runtime.live_fx import animated_texture
    # The accessory budget keeps RGBA frames separate even above the material limit.
    with patch.object(animated_texture, "_MAX_PIXELS", 16):
        rgba = frame_atlas(path, color=True)
        assert rgba != image and rgba == frame_atlas(path, color=True)
        assert rgba["frame_lanes"] == 1 and tuple(rgba["frame_grid"]) == (2, 1, 2)
        assert_near(rgba.pixels[:4], (1, 0, 0, 1))
        assert_near(rgba.pixels[16:20], (0, 0, 1, 1))
    gif = output / "mono.gif"
    mono = [Image.new("L", (2, 2), value) for value in (0, 85, 170, 255)]
    mono[0].save(gif, save_all=True, append_images=mono[1:], loop=0)
    shader.write_text(shader.read_text().replace("frames.png", "mono.gif"))
    with patch.object(animated_texture, "_MAX_PIXELS", 32):
        result = apply(obj, shader, MATERIAL, slot=1, light=light, interpolate_vertices=True)
        assert any("10 frames per second" in warning for warning in result.warnings)
        atlas = frame_atlas(gif)
        assert tuple(atlas["frame_grid"]) == (2, 1, 4) and atlas["frame_lanes"] == 3
        assert_near(atlas.pixels[:4], (0, 1/3, 2/3, 1))
        assert_near(atlas.pixels[16:20], (1, 0, 0, 1))
        assert all(link.is_valid for tree in mme_group_closure([result.core]) for link in tree.links)
        remove(obj, MATERIAL, slot=1)
    passed("M-15", "Constant-rate APNG frames with padded tiles and a shared address group.")


def check_slot_templates(output, obj, originals, light):
    from unittest.mock import patch

    class TestMaterial(bpy.types.PropertyGroup):
        material_id: bpy.props.IntProperty(default=1)
        diffuse_color: bpy.props.FloatVectorProperty(size=3)
        alpha: bpy.props.FloatProperty(default=1)
        sphere_texture_type: bpy.props.IntProperty()
        is_shared_toon_texture: bpy.props.BoolProperty()
        toon_texture: bpy.props.StringProperty()

    shader = output / "slots.fx"
    source = TOON.read_text().replace('string Subset = "1";', '').replace(
        "float ControllerX : CONTROLOBJECT", "// float ControllerX : CONTROLOBJECT").replace(
        "Intensity * ControllerX", "Intensity").replace("Filter = POINT;", "Filter = LINEAR;")
    source = source.replace("MagFilter = LINEAR;", "MagFilter = LINEAR; MipFilter = NONE;")
    source = ('float3 SunColor : AMBIENT < string Object = "Light"; >;\n' + source).replace(
        "float2 uv : TEXCOORD0;", "float2 uv : TEXCOORD0; float3 tint : COLOR0;").replace(
        "o.uv = v.uv;", "o.uv = v.uv; o.tint = saturate(SunColor * ModelDiffuse.rgb);").replace(
        "base.rgb * (band", "base.rgb * v.tint * (band")
    lamp = bpy.data.lights.new("Color source", "SUN")
    sun = bpy.data.objects.new("Color source", lamp)
    bpy.context.scene.collection.objects.link(sun)
    shader.write_text(source)
    node = originals[0].node_tree.nodes.new("ShaderNodeTexImage")
    node.name = "mmd_base_tex"
    texture = bpy.data.images.new("Other base", 8, 4, float_buffer=True, alpha=True)
    texture.pixels = [0.1, 0.3, 0.6, 0.5] * 32
    node.image = texture
    register = not hasattr(bpy.types.Material, "mmd_material")
    if register:
        bpy.utils.register_class(TestMaterial)
        bpy.types.Material.mmd_material = bpy.props.PointerProperty(type=TestMaterial)
    try:
        with patch.object(targets, "compile_core", wraps=targets.compile_core) as compile_graph:
            with material_batch() as templates:
                cores = [apply(obj, shader, MATERIAL, slot=i, light=sun, templates=templates).core
                         for i in (0, 1)]
            assert compile_graph.call_count == 1, list(templates)
        assert cores[0] != cores[1] and cores[0][LIGHT_ATTRIBUTE] != cores[1][LIGHT_ATTRIBUTE]
        from ninesync_fx.runtime.live_fx.pixel_groups import PIXEL
        shared = [{n.node_tree for n in core.nodes if n.type == "GROUP" and n.node_tree.get(PIXEL)}
                  for core in cores]
        assert shared[0] and shared[0] == shared[1]
        for group in shared[0]:
            assert not group.animation_data
            assert not any(n.type in {"ATTRIBUTE", "TEX_IMAGE", "VALUE"} for n in group.nodes)
        # A new compilation outside the template batch must find the same definitions.
        cores[1] = apply(obj, shader, MATERIAL, slot=1, light=sun, force_rebuild=True).core
        assert {n.node_tree for n in cores[1].nodes if n.type == "GROUP"
                and n.node_tree.get(PIXEL)} == shared[0]
        colors = [core[LIGHT_COLOR_ATTRIBUTE] for core in cores]
        assert len(set(colors)) == 2
        lamp.color = (0.2, 0.45, 0.7)
        bpy.context.view_layer.update()
        for i, core in enumerate(cores):
            vertex = core[VERTEX_CORE]
            assert core[LIGHT_INPUTS] == "color direction"
            assert_near(obj[colors[i]], lamp.color)
            assert not any(n.get(LIVE_LIGHT) for n in vertex.nodes)
            assert not any(t.id == lamp for tree in (core, vertex) if tree.animation_data
                           for f in tree.animation_data.drivers for v in f.driver.variables for t in v.targets)
            assert not any(n.label == "Blender projection" for n in vertex.nodes)
            compare, = [link.to_node for link in vertex.links
                        if link.from_node.bl_idname == "GeometryNodeInputMaterialIndex"]
            assert compare.inputs[1].default_value == i
            address, = [n for n in core.nodes if n.label == "Base · Bilinear"]
            image = originals[i].node_tree.nodes["mmd_base_tex"].image
            assert tuple(address.inputs["Size"].default_value)[:2] == tuple(image.size)
            outer = obj.material_slots[i].material.node_tree
            sampler, = [n for n in outer.nodes if n.type == "TEX_IMAGE"]
            assert sampler.image.get(images.ENCODED_SOURCE, sampler.image) == image
            assert sampler.inputs["Vector"].links[0].from_node.bl_idname == "NodeClosureInput"
            assert len([n for n in address.node_tree.nodes if n.bl_idname == "NodeEvaluateClosure"]) == 4
            owners = {t.id for f in core.animation_data.drivers for v in f.driver.variables for t in v.targets}
            assert originals[i] in owners and originals[1-i] not in owners
        _bind_pass_light(bpy.context, 0, obj.material_slots[0].material, cores[0], light)
        lamp.energy = 73.0
        lamp.color = (0.83, 0.7, 0.5)
        bpy.context.view_layer.update()
        assert_near(obj[colors[0]], (154 / 255,) * 3)
        assert_near(obj[colors[1]], lamp.color)
        for i in (0, 1):
            remove(obj, MATERIAL, slot=i)
            if i == 0:
                assert all(g.users == 1 for g in shared[1])
        assert not any(key in obj for key in colors)
        check_buffer_templates(obj, originals, sun, shader, source)
        check_material_inputs(output, obj, source, sun)
        check_model_variants(output, obj, sun)
        check_cube_sampler(output, obj, sun)
        check_animation(output, obj, source, sun)
        shader.write_text(source.replace("o.uv = v.uv;", "o.uv = v.uv + o.position.xy * 0.01;")
                          .replace("SunColor * ModelDiffuse.rgb", "SunColor * v.normal"))
        projected = apply(obj, shader, MATERIAL, slot=1, light=light).core[VERTEX_CORE]
        assert any(n.label == "Blender projection" for n in projected.nodes)
        assert any(n.get(LIVE_LIGHT) for n in projected.nodes)
        remove(obj, MATERIAL, slot=1)
    finally:
        bpy.data.objects.remove(sun, do_unlink=True)
        bpy.data.lights.remove(lamp)
        originals[0].node_tree.nodes.remove(node)
        bpy.data.images.remove(texture)
        if register:
            del bpy.types.Material.mmd_material
            bpy.utils.unregister_class(TestMaterial)
    passed("M-09", "Independent Sun colors, fallback, vertex-varying light expressions and driver cleanup.")
    passed("M-08", "Independent slot textures, drivers, selection and live projection after template reuse.")


def check_buffer_templates(obj, originals, light, shader, source):
    from unittest.mock import patch
    from ninesync_fx.runtime.live_fx import sampling
    from ninesync_fx.runtime.live_fx.node_library import BINDING_IMAGE

    shader.write_text(source.replace("struct Surface {", """
texture Filtered : RENDERCOLORTARGET < int MipLevels = 0; string Format = "A8R8G8B8"; >;
sampler2D Filter = sampler_state {
    Texture = <Filtered>;
    MinFilter = ANISOTROPIC; MagFilter = ANISOTROPIC; MipFilter = LINEAR; MaxAnisotropy = 4;
};
struct Quad { float4 position : POSITION0; float2 uv : TEXCOORD0; };
Quad PassThrough(Quad v) { return v; }
float4 Copy(float2 uv : TEXCOORD0) : COLOR0 { return tex2D(Base, uv); }
struct Surface {""").replace("tex2D(Base, v.uv)", "tex2D(Filter, v.uv)").replace(
        "    pass SurfacePass {", """
    pass Prepare < string Script = "Draw=Buffer;"; > {
        AlphaBlendEnable = FALSE;
        VertexShader = compile vs_3_0 PassThrough();
        PixelShader = compile ps_3_0 Copy();
    }
    pass SurfacePass {""").replace('string MMDPass = "object";', '''
    string MMDPass = "object";
    string Script = "RenderColorTarget0=Filtered;Pass=Prepare;RenderColorTarget0=;Pass=SurfacePass;";
    '''))
    third = originals[0].copy()
    texture = bpy.data.images.new("Third base", 6, 3, float_buffer=True, alpha=True)
    texture.pixels = [0.7, 0.4, 0.2, 0.75] * 18
    third.node_tree.nodes["mmd_base_tex"].image = texture
    obj.data.materials.append(third)
    with (patch.object(targets, "compile_core", wraps=targets.compile_core) as compile_graph,
          patch.object(sampling, "_copy_sampler", wraps=sampling._copy_sampler) as clone):
        with material_batch() as templates:
            cores = [apply(obj, shader, MATERIAL, slot=i, light=light, templates=templates).core
                     for i in (0, 1, 2)]
            assert compile_graph.call_count == 1 and clone.call_count == 1
    assert sampling.sampler_templates.get() is None
    for i, core in enumerate(cores):
        node, = [n for n in core.nodes if n.type == "GROUP" and n.node_tree.get(BINDING_IMAGE)]
        binding = node.node_tree
        source_image = obj.data.materials[i].node_tree.nodes["mmd_base_tex"].image
        assert binding[BINDING_IMAGE][images.BUFFER_SOURCE] == source_image
        assert all(n.image[images.BUFFER_SOURCE] == source_image for n in binding.nodes if n.type == "TEX_IMAGE")
        assert all(s.is_linked for s in node.inputs) and node.outputs["Color"].is_linked
        output, = [n for n in binding.nodes if n.type == "GROUP_OUTPUT"]
        assert output.inputs["Alpha"].is_linked == (i != 1)
        if i == 1:
            assert output.inputs["Alpha"].default_value == 1
    for i in (0, 1, 2):
        remove(obj, MATERIAL, slot=i)
    obj.data.materials.pop(index=2)
    bpy.data.materials.remove(third)
    bpy.data.images.remove(texture)
    explicit = shader.read_text().replace("tex2D(Filter, v.uv)", "tex2Dlod(Filter, float4(v.uv, 0, 1))")
    shader.write_text(explicit)
    reject(lambda: apply(obj, shader, MATERIAL, slot=1, light=light), "rendered mip levels")
    shader.write_text(explicit.replace("MipFilter = LINEAR", "MipFilter = NONE"))
    apply(obj, shader, MATERIAL, slot=1, light=light)
    remove(obj, MATERIAL, slot=1)
    passed("M-10", "Buffered templates rebind mip atlases and specialize alpha per source.")


def check_buffer_quads():
    from ninesync_fx.runtime.live_fx.raster import Rasterizer, RasterState
    from ninesync_fx.runtime.live_fx.texture_pass import RasterEnvironment, _QuadRasterizer

    pos = np.array([[-1, 1, 0, 1], [1, 1, 0, 1], [1, -1, 0, 1], [-1, -1, 0, 1]], np.float32)
    triangles = np.array([[0, 1, 2], [0, 2, 3]])

    def pixels(cls, w, h, uv):
        env = object.__new__(RasterEnvironment)
        raster = cls(w, h, fragment_batch=128, derivatives=True, buffer=True)
        actual = np.full((h, w, 8), np.nan)
        packed = False
        for x, y, _, inputs in raster.fragments(pos, {"TEXCOORD0": uv}, triangles, RasterState()):
            n = len(x)
            packed |= bool(getattr(inputs, "packed_quads", False))
            env.fragment_lanes = (n, inputs.derivative_signs)
            u, v = inputs["TEXCOORD0"].astype(np.float32).T
            signal = u * u * v
            actual[y, x] = np.column_stack([u[:n], v[:n], *[
                env.screen_derivative(signal, axis, coarse=coarse)[:n]
                for axis in ("x", "y", "width") for coarse in (False, True)]])
        return actual, packed

    for w, h, fast in [(30, 18, True), (32, 16, False), (31, 17, False)]:
        uv = np.array([[0, 0], [1, 0], [1, 1], [0, 1]], np.float32)
        uv += [.5 / w, .5 / h]
        reference, _ = pixels(Rasterizer, w, h, uv)
        actual, packed = pixels(_QuadRasterizer, w, h, uv)
        assert packed == fast and np.array_equal(reference, actual), (w, h, packed, np.max(abs(reference - actual)))
        uv[2, 0] *= .5
        assert not pixels(_QuadRasterizer, w, h, uv)[1]
    passed("BUF-01", "Full-screen quad UVs and fine/coarse derivatives match triangle rasterization.")


def check_source_images():
    mat = bpy.data.materials.new("Source selection")
    tree = mat.node_tree
    shader = next(n for n in tree.nodes if n.type == "BSDF_PRINCIPLED")
    shader.name = "Artist shader"
    mask = tree.nodes.new("ShaderNodeTexImage")
    mask.image = bpy.data.images.new("Mask", 2, 2)
    assert targets._source_image(mat, None) is None
    tree.links.new(mask.outputs["Color"], shader.inputs["Roughness"])
    assert targets._source_image(mat, None) is None
    base = tree.nodes.new("ShaderNodeTexImage")
    base.image = bpy.data.images.new("Albedo", 2, 2)
    reroute = tree.nodes.new("NodeReroute")
    tree.links.new(base.outputs["Color"], reroute.inputs[0])
    tree.links.new(reroute.outputs[0], shader.inputs["Base Color"])
    assert targets._source_image(mat, None) == base.image
    for name in ("mmd_sphere_tex", "mmd_toon_tex"):
        base.name = name
        assert targets._source_image(mat, None) is None
    base.name = "Artist image"
    base.mute = True
    assert targets._source_image(mat, None) is None
    base.mute = False
    other = tree.nodes.new("ShaderNodeOutputMaterial")
    other.target = "CYCLES"
    other.is_active_output = True
    diffuse = tree.nodes.new("ShaderNodeBsdfDiffuse")
    tree.links.new(diffuse.outputs[0], other.inputs["Surface"])
    tree.links.new(mask.outputs["Color"], diffuse.inputs["Color"])
    assert targets._source_image(mat, None) is None
    assert targets._source_image(mat, base.image) == base.image
    tree.links.new(base.outputs["Color"], diffuse.inputs["Color"])
    assert targets._source_image(mat, None) == base.image
    mask.name = "mmd_base_tex"
    assert targets._source_image(mat, None) == mask.image
    bpy.data.materials.remove(mat)
    print("PASS source texture roles and renderer outputs")


def run(output):
    check_buffer_quads()
    output.mkdir(parents=True, exist_ok=True)
    scene = set_scene()
    check_source_images()
    check_material_batch(output)
    bpy.context.preferences.filepaths.save_version = 0
    handler_names = tuple(map(len, (bpy.app.handlers.frame_change_post, bpy.app.handlers.depsgraph_update_post)))
    obj, rig, original, sibling = make_model(scene)
    data, keys = obj.data, obj.data.shape_keys
    original_arm = obj.modifiers[0]
    control = add_empty(scene, "MME Control")
    light = add_empty(scene, "Direction source", (0, 0, 2))
    alternative = add_empty(scene, "Other control", (0.45, 0, 0))
    for frame, value in CONTROL.items():
        control.location.x = value
        control.keyframe_insert("location", index=0, frame=frame)
    baseline = {frame: vertices(scene, obj, frame) for frame in FRAMES}
    assert_near(baseline[1][1], (0.1, -0.65, 0.0))
    assert abs(baseline[20][1, 2] - baseline[1][1, 2]) > 0.05
    scene.frame_set(1)
    bpy.ops.wm.save_as_mainfile(filepath=str(output / "model-before.blend"))
    before = render(scene, output / "material-before.exr", 1)
    assert_near(swatch(before), BASE)
    generic = analyze(FIX / "Synth" / "synth.fx")
    assert "ACCESSORY" in generic.targets and SCREEN.is_file()
    assert analyze(WAVE).local_position == "TEXCOORD7"
    assert MATERIAL not in analyze(TOON, 0).targets
    assert "SCREEN" in analyze(SCREEN).targets
    assert {ref[1] for ref in analyze(WAVE).controller_refs} == {"MME Control", "Demo Rig", "(self)"}
    passed("A-01", "Parsed subset, existing-mesh output, controller annotations, accessory pair and screen requirements.")

    camera_fx = output / "camera-material.fx"
    camera_fx.write_text(TOON.read_text().replace(
        "float4 ModelDiffuse", 'float3 CameraPosition : POSITION < string Object = "Camera"; >;\nfloat4 ModelDiffuse',
    ).replace("base.rgb * (band", "base.rgb * CameraPosition.x * (band"))
    assert material_camera_inputs(obj, camera_fx, [1]) == ("POSITION",)
    assert material_camera_inputs(obj, TOON, [1]) == ()
    camera, scene.camera = scene.camera, None
    signature = owned_counts()
    try:
        for interpolate, semantic in ((False, "POSITION"), (True, "WORLDVIEWPROJECTION")):
            reject(lambda: apply(obj, camera_fx, MATERIAL, slot=1, light=light, interpolate_vertices=interpolate),
                   f"requires an active scene camera for {semantic}")
            assert owned_counts() == signature
    finally:
        scene.camera = camera

    # Core can make a newly imported, parented camera active during PMM sync.
    rig_camera = camera.copy()
    scene.collection.objects.link(rig_camera)
    parent = add_empty(scene, "Imported camera rig", (1.5, 0, 0))
    rig_camera.parent = parent
    from ninesync_fx.handlers import _refresh_camera_inputs
    bpy.app.handlers.depsgraph_update_post.append(_refresh_camera_inputs)
    try:
        camera_core = apply(obj, camera_fx, MATERIAL, slot=1, light=light, units=1.0).core
        scene.camera = rig_camera
        for x in (1.5, 2.5):
            parent.location.x = x
            bpy.context.view_layer.update()
            curves = camera_core.animation_data.drivers
            path, = [f.data_path for f in curves if any(t.id == scene and t.data_path == "camera.matrix_world[3][0]"
                                                       for v in f.driver.variables for t in v.targets)]
            assert_near(camera_core.path_resolve(path), x)
        scene.camera = camera
        bpy.context.view_layer.update()
        assert_near(camera_core.path_resolve(path), camera.location.x)
        remove(obj, MATERIAL, slot=1)
    finally:
        bpy.app.handlers.depsgraph_update_post.remove(_refresh_camera_inputs)
        scene.camera = camera
        bpy.data.objects.remove(rig_camera, do_unlink=True)
        bpy.data.objects.remove(parent, do_unlink=True)
    passed("M-11", "Camera position follows active camera changes and the imported camera rig.")

    check_slot_templates(output, obj, original, light)
    check_world_deformation(output, scene, obj)
    count = owned_counts()
    start = perf_counter()
    result = apply(obj, TOON, MATERIAL, slot=1, light=light)
    material_ms = 1000 * (perf_counter() - start)
    material, core = result.destination, result.core
    assert material != original[1] and obj.material_slots[0].material == original[0]
    assert obj.material_slots[1].link == "OBJECT" and obj.data.materials[1] == original[1]
    assert sibling.material_slots[1].material == original[1]
    assert owned_counts()[-2:] == count[-2:]
    assert len(core.nodes) > 10
    key = core[LIGHT_ATTRIBUTE]
    assert any(n.type == "ATTRIBUTE" and n.attribute_type == "OBJECT" and n.attribute_name == key
               for n in core.nodes)

    def check_direction(expected):
        bpy.context.view_layer.update()
        assert_near(obj[key], expected)

    check_direction((0, 0, -2))
    material[LIGHT_TRANSFORM] = LIGHT_ROTATION
    _bind_pass_light(bpy.context, 1, material, core, light)
    light.rotation_euler.x = np.pi / 2
    check_direction((0, 1, 0))
    material[LIGHT_VECTOR] = (1., 0., 0.)
    material[MANUAL_LIGHT] = True
    material.update_tag()
    check_direction((1, 0, 0))
    material[MANUAL_LIGHT] = False
    material.update_tag()
    del material[LIGHT_TRANSFORM]
    _bind_pass_light(bpy.context, 1, material, core, alternative)
    check_direction((-.45, 0, 0))
    _bind_pass_light(bpy.context, 1, material, core, light)
    check_direction((0, 0, -2))
    passed("M-06", "Object light attribute follows rotation, location, manual override and rebinding.")
    node = shade(result)
    assert {socket.name for socket in node.inputs} == {"Intensity", "Threshold", "Base texture"}
    assert node.inputs["Base texture"].is_linked
    for frame in (1, 10, 20, 1):
        rgba = render(scene, output / f"material-frame-{frame:02}.exr", frame)
        expected = BASE * PIXEL * 0.8 * CONTROL[frame]
        assert_near(swatch(rgba), expected, 0.007)
        assert_near(rgba[15, 61, :3], BASE * (0.25, 0.75, 0.5) * 0.8 * CONTROL[frame], 0.007)
        assert_near(rgba[32, 39, :3], (0.1, 0.2, 0.35), 0.007)
    passed("M-01", f"Slot 1 only. Linked mesh and slot 0 retain originals. Core has {len(core.nodes)} nodes, Cycles validates two UV texels.")
    passed("C-01", "Empty X drives rendered RGB at frames 1, 10, 20 and reverse to 1.")
    node.inputs["Intensity"].default_value = 0.4
    node.inputs["Threshold"].default_value = 1.2
    rgba = render(scene, output / "material-edited.exr", 20)
    assert_near(swatch(rgba), BASE * PIXEL * 0.4 * 0.9 * 0.25, 0.007)
    node.inputs["Threshold"].default_value = 0.5
    passed("M-02", f"Intensity and directional band change rendered RGB to {swatch(rgba).tolist()}.")
    assert_near(vertices(scene, obj, 20), baseline[20])
    assert obj.data == data and data.shape_keys == keys and rig.pose.bones.get("Main")
    passed("M-03", "Animated skin and shape-key positions match the pre-import mesh.")

    geometry_camera = scene.camera
    geometry_camera.location = (2.2, -3.5, 0.75)
    geometry_camera.rotation_euler = (-geometry_camera.location).to_track_quat("-Z", "Y").to_euler()
    original_view = render(scene, output / "wave-before.exr", 20)
    baseline_steps = iter((1, 10, 20) * 20)
    baseline_ms = elapsed(lambda: vertices(scene, obj, next(baseline_steps)), 60)
    start = perf_counter()
    deformation = apply(obj, WAVE, DEFORM)
    geom_ms = 1000 * (perf_counter() - start)
    mod = deformation.destination
    assert list(obj.modifiers) == [original_arm, mod] and data.materials[1] == original[1]
    assert data.uv_layers[0].name == "Original UV" and [p.material_index for p in data.polygons] == [0, 1]
    amp = modifier_port(mod, "Amplitude")
    freq = modifier_port(mod, "Frequency")
    assert abs(amp.value - 0.2) < 1e-6
    errors = [assert_near(vertices(scene, obj, f), wave_expected(scene, baseline[f], f, CONTROL[f]))
              for f in (*FRAMES, 10, 1)]
    assert max(abs(vertices(scene, obj, 20)[:, 2] - baseline[20][:, 2])) > 0.1
    wave_view = render(scene, output / "wave-after.exr", 20)
    assert float(np.mean(np.abs(wave_view - original_view))) > 0.005
    geometry_camera.location = (0.0, 0.0, 6.0)
    geometry_camera.rotation_euler = (0.0, 0.0, 0.0)
    passed("G-01", f"Live Set Position on the original skinned mesh. Max position error {max(errors):.3g}.")
    passed("G-03", "Default post-armature order. Original mesh, UVs, indices, rig, morph and slots preserved.")
    passed("C-02", "Empty translation changes the GN amplitude and pivot at all keyed frames.")
    passed("C-03", "Wave gain matches the keyed world-space bone signal and original shape key at all keyed frames.")
    amp.value = 0.0
    obj.update_tag()
    assert_near(vertices(scene, obj, 20), baseline[20])
    obj.keyframe_insert(data_path=amp.path_from_id("value"), frame=20)
    amp.value = 0.35
    freq.value = 2.5
    obj.keyframe_insert(data_path=amp.path_from_id("value"), frame=1)
    obj.update_tag()
    assert_near(vertices(scene, obj, 1), wave_expected(scene, baseline[1], 1, CONTROL[1], 0.35, 2.5))
    assert_near(vertices(scene, obj, 20), baseline[20])
    obj.keyframe_delete(data_path=amp.path_from_id("value"), frame=1)
    obj.keyframe_delete(data_path=amp.path_from_id("value"), frame=20)
    amp.value, freq.value = 0.2, 1.25
    obj.update_tag()
    passed("G-02", "Zero and keyed amplitudes, frequency edit and backward scrubbing agree with the numerical reference.")

    stable = owned_counts()
    reject(lambda: apply(obj, SCREEN, MATERIAL, slot=1), "render-target")
    reject(lambda: apply(obj, SCREEN, DEFORM), "render-target")
    invalid = output / "invalid-reimport.fx"
    invalid.write_text(TOON.read_text(encoding="utf-8-sig").replace("tex2D(Base, v.uv)", "MissingOperation(v.uv)"),
                       encoding="utf-8")
    reject(lambda: apply(obj, invalid, MATERIAL, slot=1, light=light), "MissingOperation")
    missing = bpy.data.images.new("Missing test image", 1, 1)
    missing.source = "FILE"
    missing.filepath = str(output / "missing.png")
    reject(lambda: apply(obj, TOON, MATERIAL, slot=1, image=missing, light=light), "Base image file is missing")
    bpy.data.images.remove(missing)
    assert owned_counts() == stable and node.node_tree == core
    passed("M-05", "Screen shader, missing image and compile error leave the prior effect and owned counts intact.")

    impostor = add_empty(scene, "Duplicate imported controller")
    impostor["ninesync_mme_name"] = control.name
    reject(lambda: apply(obj, TOON, MATERIAL, slot=1, light=light, force_rebuild=True,
                         bindings={control.name: None}), "outside")
    # Ignore the stored mapping on a first import and confirm explicit ambiguity.
    other = obj.copy()
    other.data = data
    scene.collection.objects.link(other)
    other.material_slots[1].link = "DATA"
    reject(lambda: apply(other, TOON, MATERIAL, slot=1, light=light), "ambiguous")
    bpy.data.objects.remove(other, do_unlink=True)
    bpy.data.objects.remove(impostor, do_unlink=True)
    control.name = "Renamed controller"
    assert "stored object" in inspect_bindings(obj, MATERIAL, slot=1)[0]
    assert_near(vertices(scene, obj, 20), wave_expected(scene, baseline[20], 20, CONTROL[20]))
    bpy.data.objects.remove(control, do_unlink=True)
    stable = owned_counts()
    assert "missing" in inspect_bindings(obj, DEFORM)[0]
    reject(lambda: apply(obj, TOON, MATERIAL, slot=1, light=light), "outside")
    assert node.node_tree == core and owned_counts() == stable
    retarget(obj, MATERIAL, "MME Control", alternative, slot=1)
    retarget(obj, DEFORM, "MME Control", alternative)
    assert node.node_tree == core
    assert_near(vertices(scene, obj, 10), wave_expected(scene, baseline[10], 10, 0.45))
    passed("C-04", "Ambiguous initial mapping rejected, rename retains the ID, deletion is diagnosed and explicit retarget restores output.")

    outer = material.node_tree
    artist = outer.nodes.new("ShaderNodeMixShader")
    artist.name = "Artist material edit"
    artist.inputs[0].default_value = 1.0
    outer.links.new(node.outputs["Surface"], artist.inputs[2])
    outer.links.new(artist.outputs[0], outer.nodes.get("Material Output").inputs["Surface"])
    edit = next(n.node_tree for n in mod.node_group.nodes if n.type == "GROUP" and n.node_tree.name.startswith("Edit Deformation"))
    artist_geom = edit.nodes.new("GeometryNodeSetPosition")
    artist_geom.name = "Artist geometry edit"
    artist_geom.inputs["Offset"].default_value = (0.0, 0.0, 0.02)
    edit.links.new(next(n for n in edit.nodes if n.type == "GROUP_INPUT").outputs[0], artist_geom.inputs["Geometry"])
    edit.links.new(artist_geom.outputs["Geometry"], next(n for n in edit.nodes if n.type == "GROUP_OUTPUT").inputs["Geometry"])
    before_rebuild = owned_counts()
    sampler, = [n for n in outer.nodes if n.type == "TEX_IMAGE"]
    generated = sampler.image
    replacement = generated.copy()
    sampler.image = replacement
    updated = apply(obj, TOON, MATERIAL, slot=1, light=light, force_rebuild=True)
    assert [n for n in outer.nodes if n.type == "TEX_IMAGE"] == [sampler]
    assert sampler.image == replacement
    end = shade(updated).inputs["Base texture"].links[0].from_node
    assert end.inputs["Color"].links[0].from_node == sampler
    sampler.image = generated
    bpy.data.images.remove(replacement)
    assert updated.core[LIGHT_ATTRIBUTE] == key and key in obj
    assert sum(d.data_path == f'["{key}"]' for d in obj.animation_data.drivers) == 3
    updated_geom = apply(obj, WAVE, DEFORM, force_rebuild=True)
    assert updated.destination == material and updated_geom.destination == mod
    assert artist.inputs[2].links[0].from_node == shade(updated)
    assert abs(shade(updated).inputs["Intensity"].default_value - 0.4) < 1e-6
    assert owned_counts() == before_rebuild
    altered = output / "updated-material.fx"
    source = TOON.read_text(encoding="utf-8-sig")
    altered.write_text(source.replace("? 1.0 : 0.25", "? 0.75 : 0.25"), encoding="utf-8")
    edited_result = apply(obj, altered, MATERIAL, slot=1, light=light)
    assert edited_result.rebuilt and artist.inputs[2].links[0].from_node == shade(edited_result)
    rgba = render(scene, output / "material-reimport.exr", 10)
    assert_near(swatch(rgba), BASE * PIXEL * 0.4 * 0.45 * 0.75, 0.007)
    changed_interface = output / "changed-interface.fx"
    changed_interface.write_text(source.replace("Intensity", "Power"), encoding="utf-8")
    reject(lambda: apply(obj, changed_interface, MATERIAL, slot=1, light=light), "interface changed")
    assert shade(edited_result).node_tree == edited_result.core
    apply(obj, TOON, MATERIAL, slot=1, light=light)
    assert owned_counts() == before_rebuild
    assert_near(vertices(scene, obj, 10), wave_expected(scene, baseline[10], 10, 0.45, offset=0.02))

    estimate = iter((1, 10, 20) * 20)
    animated_ms = elapsed(lambda: vertices(scene, obj, next(estimate)), 60)
    parse_ms = elapsed(lambda: fx_parse_file(str(WAVE)), 30)
    analysis_ms = elapsed(lambda: analyze(WAVE), 30)
    rebuild_ms = elapsed(lambda: apply(obj, WAVE, DEFORM, force_rebuild=True), 5)
    # Restore the declaration name on the explicitly mapped target for unchanged-source cache timings.
    alternative.name = "MME Control"
    warm_ms = elapsed(lambda: apply(obj, WAVE, DEFORM), 20)
    assert not apply(obj, WAVE, DEFORM).rebuilt
    demo = output / "live-fx.blend"
    scene.frame_set(10)
    render(scene, output / "combined-after.exr", 10)
    scene.render.filepath = "//"
    bpy.ops.wm.save_as_mainfile(filepath=str(demo))
    bpy.ops.wm.open_mainfile(filepath=str(demo), load_ui=False)
    scene, obj = bpy.context.scene, bpy.data.objects["Demo model"]
    material = obj.material_slots[1].material
    mod = obj.modifiers[-1]
    assert material.node_tree.nodes["Artist material edit"].inputs[2].is_linked
    assert bpy.data.node_groups["Edit Deformation"].nodes["Artist geometry edit"]
    assert str(Path(demo)) == bpy.data.filepath
    assert not inspect_bindings(obj, MATERIAL, slot=1)
    assert not inspect_bindings(obj, DEFORM)
    assert_near(vertices(scene, obj, 10), wave_expected(scene, baseline[10], 10, 0.45, offset=0.02))
    opened = render(scene, output / "combined-reopened.exr", 10)
    assert_near(swatch(opened), BASE * PIXEL * 0.4 * 0.45, 0.007)
    light = bpy.data.objects["Direction source"]
    assert not apply(obj, TOON, MATERIAL, slot=1, light=light).rebuilt
    assert not apply(obj, WAVE, DEFORM).rebuilt
    passed("M-04", "Connected wrapper edit and FX values survive rebuild, save and reopen.")
    passed("G-04", "Connected edit stage survives rebuild and reopen with stable owner counts.")
    assert tuple(map(len, (bpy.app.handlers.frame_change_post, bpy.app.handlers.depsgraph_update_post))) == handler_names
    passed("C-05", "Retarget survives save and reopen in native drivers. No Python handlers were added.")

    stage = bpy.data.node_groups["Edit Deformation"]
    remove(obj, MATERIAL, slot=1)
    remove(obj, DEFORM)
    assert stage.use_fake_user and stage.nodes["Artist geometry edit"]
    assert obj.material_slots[1].material == bpy.data.materials["Original material"]
    assert len(obj.modifiers) == 1 and obj.modifiers[0].type == "ARMATURE"
    assert_near(vertices(scene, obj, 20), baseline[20])
    bpy.data.node_groups.remove(stage)
    clean = owned_counts()
    all_groups = len(bpy.data.node_groups)
    for _ in range(3):
        apply(obj, TOON, MATERIAL, slot=1, light=light)
        apply(obj, WAVE, DEFORM)
        remove(obj, MATERIAL, slot=1)
        remove(obj, DEFORM)
        assert not any(key.startswith("nsfx_light_") for key in obj.keys())
        assert not obj.animation_data or not any("nsfx_light_" in d.data_path for d in obj.animation_data.drivers)
        assert owned_counts() == clean, (owned_counts(), clean)
        assert len(bpy.data.node_groups) == all_groups
    assert (0, 0, 0) == clean[:3]
    passed("R-03", f"Three apply/remove cycles leave original counts. Material/group/driver/mesh/object counts {clean}.")
    pre_skin = apply(obj, WAVE, DEFORM, modifier_index=0)
    assert obj.modifiers[0] == pre_skin.destination
    # Mixing local X and Z separates the pre/post positions under the keyed Y rotation.
    assert abs(vertices(scene, obj, 10)[0, 0] - baseline[10][0, 0]) > 0.001
    remove(obj, DEFORM)
    print(f"MEASURE ms material_apply={material_ms:.3f} geometry_apply={geom_ms:.3f} "
          f"original_evaluate_and_read={baseline_ms:.3f} animated_evaluate_and_read={animated_ms:.3f} parser_warm={parse_ms:.3f} analyze_warm={analysis_ms:.3f} "
          f"forced_rebuild={rebuild_ms:.3f} geometry_warm={warm_ms:.3f}", flush=True)
    print(f"PASS COUNT {len(tests)}; saved {demo}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    if options.output:
        run(options.output.resolve())
    else:
        with TemporaryDirectory(prefix="ninesync_live_fx_") as directory:
            run(Path(directory))
