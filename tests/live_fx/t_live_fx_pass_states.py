"""Verify single-pass model raster defaults, face culling and safe rejections."""

from math import pi
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
from bpy_extras.object_utils import world_to_camera_view

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import SOURCE, MATERIAL, analyze, apply, assert_near, make_model, remove, render, set_scene, swatch
import ninesync_fx
from ninesync_fx.fx.errors import FxUnsupported


def hair_shells(shader, obj, projection):
    declarations = """
    int Hair_Layer_Multiplication = 2;
    float Hair_Height = .04;
    int INTPH;
    bool ART_Valid : CONTROLOBJECT < string name = "AlphaRT.x"; >;
    texture2D Mask : MATERIALTEXTURE;
    sampler2D Alpha_Mask_L_Sampler = sampler_state { Texture = <Mask>; };
    struct Input { float4 Pos : POSITION; float3 Normal : NORMAL; };
    """
    script = "Pass=DrawObject;"
    passes = ""
    for i, scale in enumerate(("", "", " * float(.5)", " * float(.25)")):
        name = "HairP" + "I" * i if i else "DrawObject"
        suffix = "I" * (i + 1) if i else ""
        extra = ", uniform int HairMath" if i else ""
        move = "IN.Pos.xyz += normalize(IN.Normal) * Hair_Height * HairMath" + scale + ";" if i else ""
        declarations += f"""
        Vertex BufferShadow_VS{suffix}(Input IN{extra}) {{
            Vertex o;
            float a = 0;
            float b = 0;
            {move}
            o.pos = mul(IN.Pos, Camera);
            o.projected = mul(IN.Pos, Light);
            return o;
        }}
        """
        if i:
            script += f"LoopByCount=Hair_Layer_Multiplication;Pass={name};LoopGetIndex=INTPH;LoopEnd=;"
        passes += f"""
        pass {name} {{
            SrcBlend=SrcAlpha; DestBlend=INVSrcAlpha;
            {"ZWriteEnable=FALSE;" if i else ""}
            VertexShader = compile vs_3_0 BufferShadow_VS{suffix}({"(Hair_Layer_Multiplication-INTPH)+1" if i else ""});
            PixelShader = compile ps_3_0 BufferShadow_PS{"II" if i else ""}();
        }}
        """
    pixel = projection[projection.index("float4 PS("):projection.index("technique Main")]
    for suffix, alpha in (("", "if (ART_Valid) { tint.a *= .8; } tint.a *= .9; tint.a *= .8;"),
                          ("II", "tint.a *= .5; float2 uv2 = 0; float a = tex2D(Alpha_Mask_L_Sampler, uv2).r; tint.a *= a;")):
        declarations += pixel.replace("PS(", "BufferShadow_PS" + suffix + "(").replace(
            "input.projected /=", alpha + " input.projected /=")
    source = projection.split("Vertex VS(")[0] + declarations + (
        'technique Hair < string MMDPass="object_ss"; string Script="' + script + '"; > {' + passes + '}')
    for invalid in (source.replace("float(.25)", "float(.3)"), source.replace("FALSE", "TRUE"),
                    source.replace("LoopGetIndex=INTPH;", "")):
        shader.write_text(invalid)
        assert analyze(shader).problems
    shader.write_text(source)
    assert analyze(shader).hair_shells and not analyze(shader, pass_type="object_ss").hair_shells
    apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    sockets = {socket.name: socket for mod in obj.modifiers if mod.type == "NODES"
               for node in mod.node_group.nodes for socket in node.inputs}
    for count, height in ((2, .04), (0, .04), (1, .04), (3, .07)):
        sockets["Hair_Layer_Multiplication"].default_value = count
        sockets["Hair_Height"].default_value = height
        bpy.context.view_layer.update()
        mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        assert sum(face.material_index == 0 for face in mesh.polygons) == 1
        expected = [0.]
        previous = 0
        for factor in (1., .5, .25):
            for iteration in range(count):
                expected.append(round((count - previous + 1) * height * factor, 5))
                previous = iteration
        assert sorted(round(face.center.z, 5) for face in mesh.polygons if face.material_index == 1) == sorted(expected)
    remove(obj, MATERIAL, slot=1)
    print("PASS editable hair shell heights and counts, untouched neighbor and strict pass matching")


def toon_redraw(shader, scene, obj, directory):
    source = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    struct VOut { float4 Pos : POSITION; float4 VColor : TEXCOORD0; };
    VOut Basic_VS(float4 p : POSITION) {
        VOut o;
        o.Pos = mul(p, WVP);
        o.VColor = float4(0,0,MASK,1);
        return o;
    }
    float4 Basic_PS(VOut IN, uniform bool Z_Enable) : COLOR {
        if(!Z_Enable) { if(IN.VColor.b == 0) { discard; } }
        else { if(IN.VColor.b == 1) { discard; } }
        return float4(IN.VColor.b, .5, 0, 1);
    }
    float4 Edge_VS(float4 p : POSITION) : POSITION { return mul(p, WVP); }
    float4 Edge_PS() : COLOR { return 0; }
    technique Main < string MMDPass = "object"; > {
        pass Base {
            VertexShader = compile vs_3_0 Basic_VS();
            PixelShader = compile ps_3_0 Basic_PS(true);
        }
        pass Edge {
            CullMode = CW;
            VertexShader = compile vs_3_0 Edge_VS();
            PixelShader = compile ps_3_0 Edge_PS();
        }
        pass Front {
            ZEnable = false;
            VertexShader = compile vs_3_0 Basic_VS();
            PixelShader = compile ps_3_0 Basic_PS(false);
        }
    }
    """
    for mask in (0, 1):
        shader.write_text(source.replace("MASK", str(mask)))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("normal depth ordering" in w for w in result.warnings)
        assert_near(swatch(render(scene, directory / "front.exr", 1)), (mask, .5, 0))
        remove(obj, MATERIAL, slot=1)
    for changed in (source.replace("== 1", "== 0"), source.replace(".5, 0, 1", "Z_Enable, 0, 1"),
                    source.replace("ZEnable = false;", "ZEnable = false; SrcBlend = ONE;")):
        shader.write_text(changed.replace("MASK", "1"))
        assert any("one object draw" in p for p in analyze(shader).problems)
    print("PASS complementary depth redraw preserves both masks and rejects changed colors and states")


def crystal_surface(shader, source):
    crystal = source.split("#define PIXEL")[0] + """
    const float revese_surface_factor = 0.0;
    float2 ScreenSize : VIEWPORTPIXELSIZE;
    struct AMaterialParam { float3 albedo; };
    struct AGbufferParam { float4 data : COLOR0; };
    AGbufferParam MaterialPS() { return (AGbufferParam)0; }
    void ADecodeGbuffer(float4 a, float4 b, out AMaterialParam material) {
        material.albedo = a.xyz;
    }
    GbufferParam Material2PS(float2 vpos:VPOS, float3 normal:TEXCOORD0, float2 coord:TEXCOORD1,
                             float4 worldPos:TEXCOORD2, float3 eye:TEXCOORD3) {
        float2 tcoord = (vpos + 0.5) / ScreenSize;
        float4 MRT5 = tex2Dlod(Gbuffer5Map, float4(tcoord, 0, 0));
        float4 MRT8 = tex2Dlod(Gbuffer8Map, float4(tcoord, 0, 0));
        AMaterialParam p_material;
        ADecodeGbuffer(MRT5, MRT8, p_material);
        MaterialParam material = (MaterialParam)0;
        float div_factor = dot(normal, eye);
        material.albedo = 0.5;
        material.albedo -= revese_surface_factor * max(revese_surface_factor - (p_material.albedo + 0.15 * div_factor),0);
        material.alpha = 1;
        return EncodeGbuffer(material, worldPos.w);
    }
    technique Main < string MMDPass = "object";
        string Script = "RenderColorTarget0=Gbuffer5RT;RenderColorTarget1=Gbuffer8RT;Pass=DrawObject;"
                        "RenderColorTarget0=Gbuffer5RT;RenderColorTarget1=Gbuffer6RT;"
                        "RenderColorTarget2=Gbuffer7RT;RenderColorTarget3=Gbuffer8RT;Pass=DrawAlphaObject;"; > {
    """ + source[source.index("pass DrawObject"):]
    for unsafe in (crystal.replace("factor = 0.0", "factor = 0.5"),
                   crystal.replace("const float revese", "float revese"),
                   crystal.replace("material.alpha = 1", "material.alpha = p_material.albedo.x"),
                   crystal.replace("material.albedo = a.xyz", "clip(a.w); material.albedo = a.xyz")):
        shader.write_text(unsafe)
        assert MATERIAL not in analyze(shader).targets
    shader.write_text(crystal)
    facts = analyze(shader)
    assert MATERIAL in facts.targets and facts.shader_pass.name == "DrawAlphaObject"
    assert [p.name for p in facts.material_entry.params] == ["normal", "coord", "worldPos", "eye"]
    print("PASS zero-weight crystal back-face lookup and live buffer dependency rejection")


def ray_surface(shader, scene, obj, directory):
    source = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    struct MaterialParam {
        float3 albedo, normal, specular, emissive;
        float alpha, visibility, emissiveIntensity, smoothness, metalness;
    };
    struct GbufferParam { float4 target : COLOR0; };
    GbufferParam EncodeGbuffer(MaterialParam m, float depth) {
        GbufferParam g; g.target = float4(m.albedo, depth); return g;
    }
    void MaterialVS(float4 p : POSITION, out float4 pos : POSITION, out float4 worldPos : TEXCOORD3) {
        pos = mul(p, WVP); worldPos = p;
    }
    #define PIXEL(NAME, LIMIT, COVERAGE) \
    GbufferParam NAME(float4 worldPos : TEXCOORD3) { \
        worldPos.xyz *= 1; float alpha = 1.0; clip(alpha - LIMIT); \
        MaterialParam material = (MaterialParam)0; \
        material.normal = float3(0,1,0); material.visibility = 1; \
        material.emissive = float3(.2,.4,.6); material.emissiveIntensity = 1; \
        material.alpha = COVERAGE; return EncodeGbuffer(material, worldPos.w); }
    PIXEL(MaterialPS, 0.999, 1)
    PIXEL(Material2PS, 0.01, alpha > 0.999 ? 0 : alpha)
    technique Main < string MMDPass = "object";
        string Script = "RenderColorTarget0=;RenderColorTarget1=Gbuffer2RT;RenderColorTarget2=Gbuffer3RT;"
                        "RenderColorTarget3=Gbuffer4RT;Pass=DrawObject;RenderColorTarget0=Gbuffer5RT;"
                        "RenderColorTarget1=Gbuffer6RT;RenderColorTarget2=Gbuffer7RT;"
                        "RenderColorTarget3=Gbuffer8RT;Pass=DrawAlphaObject;"; > {
        pass DrawObject { AlphaTestEnable=false; AlphaBlendEnable=false;
            VertexShader=compile vs_3_0 MaterialVS(); PixelShader=compile ps_3_0 MaterialPS(); }
        pass DrawAlphaObject { AlphaTestEnable=false; AlphaBlendEnable=false;
            VertexShader=compile vs_3_0 MaterialVS(); PixelShader=compile ps_3_0 Material2PS(); }
    }
    """
    crystal_surface(shader, source)
    for unsafe in (source.replace("Gbuffer4RT", "OtherRT"), source.replace("0.01,", "0.1,"),
                   source.replace("alpha > 0.999", "alpha < 0.999"),
                   source.replace("material.visibility = 1", "material.visibility = LIMIT")):
        shader.write_text(unsafe)
        assert MATERIAL not in analyze(shader).targets
    for coverage in (1.0, 0.5, 0.0):
        shader.write_text(source.replace("alpha = 1.0", f"alpha = {coverage}"))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("Standalone Principled" in warning for warning in result.warnings)
        pixel = render(scene, directory / f"ray-{coverage}.exr", 1)[32, 61]
        assert_near(pixel, [coverage * c for c in (.2, .4, .6, 1)], .001)
        remove(obj, MATERIAL, slot=1)
    print("PASS standalone Ray emission, alpha split and mismatched pass rejection")
    legacy = source.replace(", metalness;", ";").replace(
        "float4 worldPos : TEXCOORD3", "float3 normal : TEXCOORD0, float3 coord : TEXCOORD1, float3 worldPos : TEXCOORD2"
    ).replace("out float3 normal : TEXCOORD0, float3 coord : TEXCOORD1, float3 worldPos",
              "out float3 normal : TEXCOORD0, out float3 coord : TEXCOORD1, out float3 worldPos").replace(
        "worldPos = p;", "normal = p.xyz; coord = p.xyz; worldPos = p.xyz;").replace("worldPos.w", "coord.z")
    legacy = "float GetMetalness(float2 uv) { return 0.0; }\n" + legacy
    shader.write_text(legacy.replace("return 0.0;", "return 0.5;"))
    assert MATERIAL not in analyze(shader).targets
    hook = """
    void onFetchDataAfter(inout MaterialParam m, float3 normal, float2 coord, float4 worldPos) {
        m.emissive *= .5;
    }
    """
    wet = source.replace("#define PIXEL", hook + "#define PIXEL").replace(
        "material.alpha = COVERAGE;", "material.alpha = COVERAGE; onFetchDataAfter(material, normal, coord, worldPos);"
    ).replace("worldPos.xyz *= 1;", "float3 normal = 0;").replace("material.normal = float3(0,1,0);",
                                                          "float2 coord = 0; material.normal = float3(0,1,0);")
    for text, scale in ((legacy, 1.), (wet, .5)):
        shader.write_text(text)
        apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        pixel = render(scene, directory / "legacy-ray.exr", 1)[32, 61]
        assert_near(pixel, [scale * c for c in (.2, .4, .6)] + [1.], .001)
        remove(obj, MATERIAL, slot=1)
    print("PASS legacy dielectric depth and programmable material hook before packing")


def ikpolish_surface(shader, scene, obj, directory):
    from ninesync_fx.nodes.library_store import mme_group_closure
    source = """
    float4x4 WVP:WORLDVIEWPROJECTION;
    struct VS_OUTPUT { float4 pos:POSITION; float2 uv:TEXCOORD0; };
    struct PS_OUT_MRT { float4 Color:COLOR0; float4 Normal:COLOR1; float4 Material:COLOR2; };
    struct MaterialParam { float metalness, smoothness, intensity, sssValue, f0; };
    VS_OUTPUT Basic_VS(float4 p:POSITION, float2 uv:TEXCOORD0, uniform bool a, uniform bool b) {
        VS_OUTPUT o; o.pos=mul(p,WVP); o.uv=uv; return o;
    }
    PS_OUT_MRT Basic_PS(VS_OUTPUT IN, uniform bool a, uniform bool b) {
        float4 albedo=float4(1,.4,.3,.75);
        clip(albedo.a-.5);
        float3 N=float3(0,1,0);
        float depth=2;
        MaterialParam params=(MaterialParam)0;
        params.metalness=.25; params.smoothness=.8; params.intensity=.7; params.f0=.04;
        PS_OUT_MRT Out;
        Out.Color=float4(albedo.rgb,0);
        Out.Normal=float4(N,depth);
        Out.Material=PackMaterial(params);
        return Out;
    }
    technique Main < string MMDPass="object";
        string Script="RenderColorTarget0=;RenderColorTarget1=PPPNormalMapRT;"
        "RenderColorTarget2=PPPMaterialMapRT;RenderDepthStencilTarget=;Pass=DrawObject;"; > {
        pass DrawObject { AlphaTestEnable=false; AlphaBlendEnable=false;
            VertexShader=compile vs_3_0 Basic_VS(false,false); PixelShader=compile ps_3_0 Basic_PS(false,false); }
    }
    """
    for bad in (source.replace("PPPNormalMapRT", "Other"), source.replace("PackMaterial", "CustomPack"),
                source.replace("albedo.rgb,0", "albedo.bgr,0")):
        shader.write_text(bad)
        assert MATERIAL not in analyze(shader).targets
    for visible in (True, False):
        shader.write_text(source if visible else source.replace("albedo.a-.5", "albedo.a-.9"))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        group = next(n for g in mme_group_closure([result.core]) for n in g.nodes
                     if n.type == "GROUP" and n.node_tree.name.startswith("MME ikPolish material surface"))
        assert_near([group.inputs[k].default_value for k in ("Metallic", "Smoothness", "Intensity", "Reflectance")],
                    (.25, .8, .7, .04), .0001)
        assert abs(group.inputs["Alpha"].default_value - (.75 if visible else 0)) < .001
        # Cycles stochastically samples the Principled transparent lobe.
        image = render(scene, directory / f"ikpolish-{visible}.exr", 1)
        coverage = image[14:34, 56:72, 3].mean()
        assert abs(coverage - (.75 if visible else 0)) < .12, coverage
        remove(obj, MATERIAL, slot=1)
    print("PASS ikPolish surface inputs, alpha clip, shadow selector and incompatible target rejection")


def paper_surface(shader, scene, obj):
    source = """
    float4x4 WVP:WORLDVIEWPROJECTION, WV:WORLDVIEW, P:PROJECTION;
    bool use_texture, use_spheremap, use_toon;
    float4 flatten(float4 p) { p.y=0; return p; }
    float4 CalcModelProjPosition(float4 p) {
        float4 pposFlat = mul(p,WVP);
        float4 view = mul(p,WV);
        view.z -= .5;
        float4 ppos = mul(view,P);
        pposFlat.z = ppos.z / ppos.w * pposFlat.w;
        return pposFlat;
    }
    float4 Object_VS(float4 p:POSITION, uniform bool a, uniform bool b, uniform bool c, uniform bool d):POSITION {
        return CalcModelProjPosition(flatten(p));
    }
    float4 Object_PS(uniform bool a, uniform bool b, uniform bool c, uniform bool d):COLOR { return 1; }
    technique Main < string MMDPass="object";
            string Script="Pass=DrawPanelEdge;Pass=DrawMask;Pass=DrawObject;"; > {
        pass DrawPanelEdge { CullMode=None; VertexShader=compile vs_3_0 Panel_VS(false,true);
                             PixelShader=compile ps_3_0 Panel_PS(use_toon,false); }
        pass DrawMask { CullMode=None; VertexShader=compile vs_3_0 Panel_VS(false,false);
                        PixelShader=compile ps_3_0 Panel_PS(use_toon,false); }
        pass DrawObject { VertexShader=compile vs_3_0 Object_VS(use_texture,use_spheremap,use_toon,false);
                          PixelShader=compile ps_3_0 Object_PS(use_texture,use_spheremap,use_toon,false); }
    }
    """
    for bad in (source.replace("DrawMask;", "DrawObject;"), source.replace("CullMode=None", "CullMode=CW")):
        shader.write_text(bad)
        assert MATERIAL not in analyze(shader).targets
    shader.write_text(source)
    for mode in ("PERSP", "ORTHO"):
        scene.camera.data.type = mode
        bpy.context.view_layer.update()
        base = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        before = [base.vertices[i].co.copy() for i in base.polygons[1].vertices]
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("paper front" in warning for warning in result.warnings)
        bpy.context.view_layer.update()
        mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
        face = next(p for p in mesh.polygons if p.material_index == 1)
        assert len(face.vertices) == len(before)
        for i, point in zip(face.vertices, before):
            co = mesh.vertices[i].co
            assert abs(co.z - .5) < .001, tuple(co)
            scale = 1.0 if mode == "ORTHO" else 5.5 / 6
            assert_near(co[:2], (point.x * scale, point.y * scale), .001)
        remove(obj, MATERIAL, slot=1)
    print("PASS paper depth and projected size in perspective and orthographic cameras")


def hidden_surface(shader, scene, obj, directory):
    source = "\n".join(f'technique T{i} < string MMDPass="{role}"; > {{}}'
                       for i, role in enumerate(("object", "object_ss", "edge", "shadow")))
    for bad in ("technique Unknown {}", source.replace("object_ss", "other"),
                source.replace("{}", "{pass P{}}", 1), "float value;\n" + source):
        shader.write_text(bad)
        assert not analyze(shader).hidden_surface
    shader.write_text(source)
    original = obj.material_slots[1].material
    adjacent = obj.material_slots[0].material
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert any(n.type == "BSDF_TRANSPARENT" for n in result.core.nodes)
    image = render(scene, directory / "hidden.exr", 1)
    assert image[32, 61, 3] == 0 and image[:, :, 3].max() == 1
    assert obj.material_slots[0].material == adjacent
    remove(obj, MATERIAL, slot=1)
    assert obj.material_slots[1].material == original
    assert render(scene, directory / "restored.exr", 1)[32, 61, 3] > 0
    print("PASS explicit hidden slot, adjacent visibility, restoration and empty technique rejection")


def water_surface(shader, obj):
    source = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    float4 MaterialDiffuse : DIFFUSE < string Object="Geometry"; >;
    float time : TIME;
    texture WaveNoiseMap < string ResourceName="stale-fourcc.dds"; >;
    sampler S = sampler_state { Texture=<WaveNoiseMap>; };
    const float3 scatteringLow=.4, scatteringHigh=.1;
    const float smoothness=.8, smoothnessBaseSpecular=.02;
    struct MaterialParam {
        float3 albedo, normal, specular, customDataB, emissive;
        float smoothness, alpha, customDataA, emissiveIntensity, visibility;
        int lightModel;
    };
    struct GbufferParam { float4 target:COLOR; };
    void MaterialVS(float4 p:POSITION, float2 uv:TEXCOORD0, out float4 clipPos:POSITION,
        out float3 n:TEXCOORD0, out float2 tc:TEXCOORD1, out float4 wp:TEXCOORD2, out float4 v:TEXCOORD3) {
        n=float3(0,1,0); tc=uv; wp=p; v=1; clipPos=mul(p,WVP);
    }
    float GetWaterHeight(float2 uv) { return tex2D(S,uv).r * sin(time+uv.x); }
    float3 GetWaveNormal(float2 uv, float3 n, float3 v, float4 wp) {
        return normalize(n+float3(GetWaterHeight(uv),0,GetWaterHeight(uv+.2)));
    }
    GbufferParam MaterialPS(float3 normal:TEXCOORD0, float2 coord:TEXCOORD1,
        float4 worldPos:TEXCOORD2, float4 viewdir:TEXCOORD3) {
        MaterialParam material=(MaterialParam)0;
        material.albedo=scatteringLow;
        material.normal=GetWaveNormal(coord,normal,normalize(viewdir.xyz),worldPos);
        material.smoothness=smoothness; material.specular=smoothnessBaseSpecular;
        material.customDataA=0; material.customDataB=scatteringHigh;
        material.emissive=0.; material.emissiveIntensity=0.; material.visibility=0.;
        material.lightModel=4; material.alpha=MaterialDiffuse.a;
        return EncodeGbuffer(material,viewdir.w);
    }
    technique Main < string MMDPass="object";
        string Script="RenderColorTarget0=Gbuffer5RT;RenderColorTarget1=Gbuffer6RT;"
                      "RenderColorTarget2=Gbuffer7RT;RenderColorTarget3=Gbuffer8RT;Pass=DrawObject;"; > {
        pass DrawObject { AlphaTestEnable=false; AlphaBlendEnable=false;
            VertexShader=compile vs_3_0 MaterialVS(); PixelShader=compile ps_3_0 MaterialPS(); }
    }
    """
    for bad in (source.replace("lightModel=4", "lightModel=2"), source.replace("Gbuffer6RT", "Other")):
        shader.write_text(bad)
        assert MATERIAL not in analyze(shader).targets
    shader.write_text(source)
    for _ in range(2):
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("Standalone water" in warning for warning in result.warnings)
        waves = [n.node_tree for n in result.core.nodes if n.label == "Wave height"]
        assert len(waves) == 2 and waves[0] == waves[1]
        name = waves[0].name
        assert all(link.is_valid for tree in (result.core, waves[0]) for link in tree.links)
        remove(obj, MATERIAL, slot=1)
        assert name not in bpy.data.node_groups
    print("PASS water height reuse, removal, rebuild and incompatible pass rejection")


def sdpbr_surface(shader, scene, obj, directory):
    source = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    struct VS_OUTPUT { float4 pos:POSITION; float2 uv:TEXCOORD0; };
    struct GB1_OUTPUT { float4 Color0:COLOR0; float4 Color1:COLOR1; float4 Color2:COLOR2; float4 Color3:COLOR3; };
    struct Material {
        float3 baseColor, emissiveColor;
        float2 ambientVisibility;
        float metallic, roughness, specular, subsurface, sheen, clearcoat, clearcoatGloss, anisotropic;
    };
    VS_OUTPUT BufferShadow_VS(float4 p:POSITION, float2 uv:TEXCOORD0) {
        VS_OUTPUT o; o.pos=mul(p,WVP); o.uv=uv; return o;
    }
    void SetMaterialParam(inout Material m, float2 uv) {
        float u = uv.x;
        float3x3 basis = float3x3(u+.1,u+.1,u-1, u+.2,u+.2,u-1, u+.3,u+.3,u-1);
        float3 color = mul(basis, float3(u,1-u,u)) - u*u;
        if (uv.x > 0.1) {
            for (int i=0; i<4; i++) {
                if (i == 2 && uv.y < 0.99) break;
                m.emissiveColor += color;
            }
        }
    }
    void ResolveNormalMapping(inout float3 n) { n = float3(0,1,0); }
    void ResolveMaterialMapping(inout Material m) { m.ambientVisibility=1; }
    GB1_OUTPUT GBufferPS1(VS_OUTPUT IN, float face:VFACE, uniform float AlphaThre,
                         uniform bool AlphaOnly, float2 vpos:VPOS) {
        float4 MMDColor = 1; float3 Eye = 0; float3 n = 0; Material m = (Material)0;
        SetMaterialParam(m, IN.uv);
        ResolveNormalMapping(n);
        clip(MMDColor.a-AlphaThre);
        ResolveMaterialMapping(m);
        if (AlphaOnly) clip(.98-MMDColor.a);
        float4x4 r = EncodeGBuffer(CurrentShadingModelID, m, n, length(Eye), MMDColor.a);
        GB1_OUTPUT o;
        o.Color0=r[0]; o.Color1=r[1]; o.Color2=r[2]; o.Color3=r[3]; return o;
    }
    technique T < string MMDPass="object";
        string Script="RenderColorTarget0=;RenderDepthStencilTarget=;Pass=DrawObject;"
        "RenderDepthStencilTarget=sdPBR_GDepth0;RenderColorTarget0=sdPBR_GBuffer0;"
        "RenderColorTarget1=sdPBR_GBuffer1;RenderColorTarget2=sdPBR_GBuffer2;"
        "RenderColorTarget3=sdPBR_GBuffer3;Pass=DrawGBuffer1;"
        "RenderColorTarget0=sdPBR_GBuffer0A;RenderColorTarget1=sdPBR_GBuffer1A;"
        "RenderColorTarget2=sdPBR_GBuffer2A;RenderColorTarget3=sdPBR_GBuffer3A;Pass=DrawGBuffer1A;"; > {
        pass DrawObject { VertexShader=compile vs_3_0 Basic_VS(); PixelShader=compile ps_3_0 Basic_PS(); }
        pass DrawGBuffer1 { VertexShader=compile vs_3_0 BufferShadow_VS();
                            PixelShader=compile ps_3_0 GBufferPS1(.98,false); }
        pass DrawGBuffer1A { VertexShader=compile vs_3_0 BufferShadow_VS();
                             PixelShader=compile ps_3_0 GBufferPS1(0,true); }
    }
    """
    for unsafe in (source.replace(".98,false", ".50,false"), source.replace("sdPBR_GBuffer1A", "Other"),
                   source.replace("if (AlphaOnly) clip(.98", "if (AlphaOnly) clip(.7")):
        shader.write_text(unsafe)
        assert MATERIAL not in analyze(shader).targets
    shader.write_text(source)
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert any("Standalone sdPBR" in warning for warning in result.warnings)
    assert sum(g.name.startswith("MME Project onto basis") for g in bpy.data.node_groups) == 1
    assert_near(swatch(render(scene, directory / "sdpbr.exr", 1)), (.2, .4, .6), .001)
    remove(obj, MATERIAL, slot=1)
    print("PASS sdPBR surface callback, masked counted loop and dynamic break")


def camera_pass_selection(shader):
    from ninesync_fx.runtime.live_fx.analysis import DEFORM

    source = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    float4 Move(float4 p:POSITION):POSITION { p.x += 130; return mul(p,WVP); }
    float4 Still(float4 p:POSITION):POSITION { return mul(p,WVP); }
    float4 Red():COLOR { return float4(1,0,0,1); }
    float4 Green():COLOR { return float4(0,1,0,1); }
    technique Edit <string MMDPass="object";> {
        pass P { VertexShader=compile vs_3_0 Move(); PixelShader=compile ps_3_0 Red(); }
    }
    technique Camera <string MMDPass="object_ss"; bool UseTexture=true;> {
        pass P { VertexShader=compile vs_3_0 Still(); PixelShader=compile ps_3_0 Green(); }
    }
    """
    shader.write_text(source)
    flags = {"UseTexture": True}
    def selected(**kwargs):
        return analyze(shader, material_flags=flags, mmd_camera=True, **kwargs).technique.name

    assert selected() == "Camera"
    assert selected(pass_type="object") == "Edit"
    assert selected(destination=DEFORM) == "Edit"
    assert analyze(shader, material_flags=flags).technique.name == "Edit"
    flags["UseTexture"] = False
    assert selected() == "Edit"
    flags["UseTexture"] = True
    shader.write_text(source.replace('bool UseTexture=true;', 'string Subset="1";'))
    assert selected() == "Edit"
    shader.write_text("bool use_selfshadow;\n" + source.replace("return float4(0,1,0,1);",
                                                             "return use_selfshadow * float4(0,1,0,1);"))
    assert selected() == "Edit"
    print("PASS MMD camera and edit pass selection, material flags, subset and unsupported shadow fallback")


def run(directory):
    from struct import pack_into
    from ninesync_fx.fx.dds import load_float_dds
    header = bytearray(128)
    pack_into("<4s7I", header, 0, b"DDS ", 124, 0x100f, 1, 1, 4, 1, 1)
    pack_into("<2I4s5I", header, 76, 32, 0x41, b"DX10", 32, 0xff0000, 0xff00, 0xff, 0xff000000)
    texture = directory / "stale-fourcc.dds"
    texture.write_bytes(header + bytes((51, 102, 153, 204)))
    assert_near(load_float_dds(texture).pixels[0, 0], (.6, .4, .2, .8))
    pack_into("<I", header, 80, 4)
    texture.write_bytes(header)
    assert load_float_dds(texture) is None
    print("PASS BGRA DDS channel order with inactive FourCC and genuine DX10 dispatch")
    scene = set_scene()
    scene.render.film_transparent = True
    obj, _, originals, _ = make_model(scene)
    shader = directory / "states.fx"
    camera_pass_selection(shader)
    ray_surface(shader, scene, obj, directory)
    pack_into("<I", header, 80, 0x41)
    texture.write_bytes(header + bytes((51, 102, 153, 204)))
    water_surface(shader, obj)
    hidden_surface(shader, scene, obj, directory)
    paper_surface(shader, scene, obj)
    ikpolish_surface(shader, scene, obj, directory)
    sdpbr_surface(shader, scene, obj, directory)
    optional = """
    texture2D Legacy;
    sampler2D Old = sampler_state { Texture = <Legacy>; };
    bool HgShadow_Valid : CONTROLOBJECT < string Name = "HgShadow.x"; >;
    shared texture2D HgShadow_ViewportMap2 : RENDERCOLORTARGET;
    sampler2D HgShadow_ViewportMapSamp = sampler_state { Texture = <HgShadow_ViewportMap2>; };
    float HgShadow_GetSelfShadowRate(float2 uv) {
        float comp = 1.0 - tex2Dlod(HgShadow_ViewportMapSamp, float4(uv, 0, 0)).r;
        return comp;
    }
    """ + SOURCE.replace("CULL_STATE", "").replace("return float4(1, 0, 0, 1);", """
        float strength = tex2D(Old, float2(.5,.5)).x;
        strength = HgShadow_GetSelfShadowRate(float2(.5,.5));
        return float4(strength, 0, 0, 1);""")
    shader.write_text(optional)
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert any("zero screen occlusion" in warning for warning in result.warnings)
    assert_near(swatch(render(scene, directory / "optional.exr", 1)), (1, 0, 0))
    remove(obj, MATERIAL, slot=1)
    for variant, reason in ((optional.replace("strength = Hg", "strength *= Hg"), "Legacy"),
                            (optional.replace("1.0 - tex2Dlod", "tex2Dlod"), "requires render target")):
        shader.write_text(variant)
        try:
            apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        except FxUnsupported as error:
            assert reason in str(error), error
        else:
            raise AssertionError(reason)
    print("PASS unused texture removal, live image rejection and absent shadow accessory")

    blend = """
    shared texture2D Scatter : RENDERCOLORTARGET;
    sampler2D ScatterSampler = sampler_state { Texture = <Scatter>; };
    """ + SOURCE.replace("CULL_STATE", "").replace("return float4(1, 0, 0, 1);", """
        float3 scatter = tex2D(ScatterSampler, float2(.5,.5)).rgb;
        float3 base = float3(.6, .4, .2);
        return float4(lerp(scatter, base, 1.0), 1);
    """)
    for expression in ("scatter, base, 1.0", "base, scatter, 0.0"):
        shader.write_text(blend.replace("scatter, base, 1.0", expression))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert not any(n.type == "TEX_IMAGE" or n.label == "lerp" for n in result.core.nodes)
        assert_near(swatch(render(scene, directory / "endpoint.exr", 1)), (.6, .4, .2))
        remove(obj, MATERIAL, slot=1)
    for factor in ("0.5", "Strength"):
        shader.write_text("float Strength = 1.0;\n" + blend.replace("base, 1.0", "base, " + factor))
        try:
            apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        except FxUnsupported as error:
            assert "requires render target 'Scatter'" in str(error), error
        else:
            raise AssertionError(factor)
    print("PASS static lerp endpoints drop unused targets, fractional and editable factors stay live")
    light_projection = """
    float4x4 Camera : WORLDVIEWPROJECTION;
    float4x4 Light : WORLDVIEWPROJECTION < string Object = "Light"; >;
    sampler Shadow : register(s0);
    struct Vertex { float4 pos : POSITION; float4 projected : TEXCOORD0; };
    Vertex VS(float4 p : POSITION) {
        Vertex o;
        o.pos = mul(p, Camera);
        o.projected = mul(p, Light);
        return o;
    }
    float4 PS(Vertex input) : COLOR {
        float4 tint = float4(.8, .4, .2, 1);
        input.projected /= input.projected.w;
        float2 uv;
        uv.x = (1.0 + input.projected.x) * 0.5;
        uv.y = (1.0 - input.projected.y) * 0.5;
        if (any(saturate(uv) != uv)) {
            tint.rgb *= .5;
            return tint;
        } else {
            float delta = input.projected.z - tex2D(Shadow, uv).r;
            return tint * saturate(delta);
        }
    }
    technique Main < string MMDPass = "object_ss"; > {
        pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
    }
    """
    for unsafe in (light_projection.replace("mul(p, Light)", "mul(p, Camera)"),
                   light_projection.replace("register(s0)", "register(s1)"),
                   light_projection.replace("tint.rgb *= .5", "tint *= tex2D(Shadow, uv)"),
                   light_projection.replace("projected.z -", "projected.x -")):
        shader.write_text(unsafe)
        assert any("self-shadow" in p for p in analyze(shader).problems)
    shader.write_text(light_projection)
    assert analyze(shader).outside_shadow
    explicit = analyze(shader, pass_type="object_ss")
    assert not explicit.outside_shadow and explicit.program.functions["PS"][0].body[1][-1][0] == "if"
    result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
    assert any("outside the shadow map" in warning for warning in result.warnings)
    assert_near(swatch(render(scene, directory / "outside.exr", 1)), (.4, .2, .1))
    remove(obj, MATERIAL, slot=1)
    print("PASS authored outside-shadow lighting and isolation of explicit pass selection")
    optional = """
    bool PLRT_Valid : CONTROLOBJECT < string name = "PointLight.x"; >;
    shared texture2D PointLight : RENDERCOLORTARGET;
    sampler2D Lamp = sampler_state { Texture = <PointLight>; };
    struct Input { float4 Pos : POSITION; };
    """ + light_projection.replace("float4 p : POSITION", "Input p").replace(
        "mul(p,", "mul(p.Pos,").replace("Shadow, uv", "Shadow, uv + float2(0,0)").replace(
        "input.projected /=", """
        if (PLRT_Valid) {
            float4 PointLight = tex2D(Lamp, float2(.5,.5));
            tint += PointLight;
        }
        input.projected /=""")
    for unsafe in (optional.replace("if (PLRT_Valid)", "if (!PLRT_Valid)"),
                   optional.replace("float2(0,0)", "float2(1,0)"),
                   optional.replace("input.projected /=", "tint += PointLight; input.projected /=")):
        shader.write_text(unsafe)
        assert analyze(shader).problems
    shader.write_text(optional)
    assert analyze(shader).outside_shadow and not analyze(shader).problems
    apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert_near(swatch(render(scene, directory / "optional.exr", 1)), (.4, .2, .1))
    remove(obj, MATERIAL, slot=1)
    print("PASS optional lighting respects local sampler result scope and the controller guard")
    hair_shells(shader, obj, light_projection)
    for name, old, new in (
        ("stencilenable", "StencilEnable = FALSE", "StencilEnable = TRUE"),
        ("colorwriteenable", "ColorWriteEnable = 15", "ColorWriteEnable = 7"),
        ("zfunc", "LESSEQUAL", "ALWAYS"),
        ("zwriteenable", "ZWriteEnable = TRUE", "ZWriteEnable = FALSE"),
        ("fillmode", "SOLID", "INVALID"),
        ("blendop", "ADD", "SUBTRACT"),
    ):
        shader.write_text(SOURCE.replace("CULL_STATE", "CullMode = NONE;").replace(old, new))
        problems = analyze(shader).problems
        assert any("Unsupported pass states" in p and name in p for p in problems), problems
    print("PASS active stencil, partial color writes and non-default depth, fill and blend states rejected")

    receiver = SOURCE.replace("StencilEnable = FALSE", "StencilEnable = TRUE").replace(
        "CULL_STATE", "CullMode = NONE; StencilFail = KEEP; StencilZFail = KEEP;").replace(
        "StencilRef = 0; StencilWriteMask = 0;", "StencilRef = 1; StencilWriteMask = 1;")
    for unsafe in (receiver.replace("ALWAYS", "EQUAL"), receiver.replace("StencilZFail = KEEP", "StencilZFail = INCR")):
        shader.write_text(unsafe)
        assert any("stencil" in problem for problem in analyze(shader).problems)
    shader.write_text(receiver)
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert any("omits stencil writes" in warning for warning in result.warnings)
    assert_near(swatch(render(scene, directory / "receiver.exr", 1)), (1, 0, 0))
    remove(obj, MATERIAL, slot=1)
    print("PASS unconditional stencil receiver surface and rejection of dependent tests")

    for comparison in ("LESS", "2"):
        shader.write_text(SOURCE.replace("CULL_STATE", "CullMode = NONE;").replace("LESSEQUAL", comparison))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("LESS rejects ties" in warning for warning in result.warnings)
        assert_near(swatch(render(scene, directory / f"less-{comparison}.exr", 1)), (1, 0, 0))
        remove(obj, MATERIAL, slot=1)
    print("PASS standalone strict depth test with explicit equal-depth warning")

    for value in ("false", "0"):
        shader.write_text(SOURCE.replace("CULL_STATE", "CullMode = NONE;").replace(
            "ZEnable = TRUE; ZWriteEnable = TRUE; ZFunc = LESSEQUAL;", f"ZEnable = {value};"))
        result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        assert any("Nearer geometry" in warning for warning in result.warnings)
        assert_near(swatch(render(scene, directory / f"billboard-{value}.exr", 1)), (1, 0, 0))
        remove(obj, MATERIAL, slot=1)
    print("PASS standalone depth-disabled surface with occlusion warning")

    border = """
    texture2D Base : MATERIALTEXTURE;
    sampler2D S = sampler_state {
        Texture = <Base>; AddressU = BORDER; AddressV = BORDER;
        BorderColor = float4(0,0,0,0);
        MinFilter = LINEAR; MagFilter = LINEAR; MipFilter = NONE;
    };
    """ + SOURCE.replace("CULL_STATE", "CullMode = NONE;").replace(
        "return float4(1, 0, 0, 1);",
        "float4 c = tex2D(S, float2(-1, 0.5)); return float4(1-c.a, c.r, c.g, 1);")
    shader.write_text(border)
    apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert_near(swatch(render(scene, directory / "border.exr", 1)), (1, 0, 0))
    remove(obj, MATERIAL, slot=1)
    shader.write_text(border.replace("float4(0,0,0,0)", "0xffffffff"))
    try:
        apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    except FxUnsupported as error:
        assert "transparent black" in str(error)
    else:
        raise AssertionError("Opaque texture borders cannot use Blender Clip")
    print("PASS transparent texture border and rejection of opaque borders")

    shader.write_text("""
    float4x4 WVP : WORLDVIEWPROJECTION;
    struct VSOut { float4 pos : POSITION; float2 tex : TEXCOORD0; };
    VSOut VS(float4 p : POSITION, float2 uv : TEXCOORD0) {
        VSOut o; o.pos = mul(p, WVP); o.tex = uv; return o;
    }
    float4 PS(VSOut i) : COLOR {
        return float4(ddx(i.tex.x), ddy(i.tex.y), fwidth(i.tex.x + i.tex.y), 1);
    }
    technique Main < string MMDPass = "object"; > {
        pass P { VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS(); }
    }
    """)
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert any("surface gradients" in warning for warning in result.warnings)
    for percent in (100, 50):
        scene.render.resolution_percentage = percent
        pixels = render(scene, directory / f"gradient-{percent}.exr", 1)
        dx = scene.camera.data.ortho_scale / pixels.shape[1]
        dy = dx / 1.3
        assert_near(pixels[32 * percent // 100, 61 * percent // 100, :3], (dx, dy, dx + dy), 0.0001)
    scene.render.resolution_percentage = 100
    remove(obj, MATERIAL, slot=1)
    print("PASS live UV derivatives at two render resolutions")

    rim = """
    pass DrawScreenRim {
        VertexShader = compile vs_3_0 VS();
        PixelShader = compile ps_3_0 Rim();
        AlphaBlendEnable = TRUE; ZWriteEnable = FALSE;
        SrcBlend = ONE; DestBlend = ONE; BlendOp = ADD;
    }
}
"""
    source = """
shared texture2D Depth : RENDERCOLORTARGET;
sampler2D DepthSampler = sampler_state { Texture = <Depth>; };
float4 Rim() : COLOR { return tex2D(DepthSampler, float2(0, 0)); }
""" + SOURCE.replace("CULL_STATE", "").rstrip()[:-1] + rim
    source = source.replace("return float4(1, 0, 0, 1);", "return float4(rcp(float2(2, 4)), 0, 1);")
    for modified in (source.replace("RENDERCOLORTARGET", "MATERIALTEXTURE"),
                     source.replace("DestBlend = ONE", "DestBlend = ZERO"),
                     source.replace("DrawScreenRim", "DrawLight")):
        shader.write_text(modified)
        assert any("one object draw" in problem for problem in analyze(shader).problems)
    shader.write_text(source)
    result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
    assert any("DrawScreenRim" in warning for warning in result.warnings)
    assert_near(swatch(render(scene, directory / "reciprocal.exr", 1)), (0.5, 0.25, 0))
    print("PASS vector reciprocal and separate additive screen rim with render target")
    remove(obj, MATERIAL, slot=1)

    hair = source.replace("DrawScreenRim", "DrawHairRim").replace("pass P {", "pass DrawObject {")
    shader.write_text(hair)
    assert analyze(shader).omitted_hair_passes == ("DrawHairRim",)
    decal = """
    pass DrawHairFaceShadow {
        VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS();
        AlphaBlendEnable = TRUE; ZWriteEnable = FALSE; SrcBlend = SRCALPHA; DestBlend = INVSRCALPHA;
        StencilEnable = TRUE; StencilFunc = EQUAL; StencilPass = INVERT;
    }
    """
    hair = hair.replace("StencilEnable = FALSE;", "StencilEnable = TRUE; StencilFail = KEEP; StencilZFail = KEEP;")
    hair = hair.replace("pass DrawObject", decal + "pass DrawObject")
    for unsafe in (hair.replace("RENDERCOLORTARGET", "MATERIALTEXTURE"),
                   hair.replace("StencilFunc = ALWAYS", "StencilFunc = EQUAL"),
                   hair.replace("ZWriteEnable = FALSE; SrcBlend", "ZWriteEnable = TRUE; SrcBlend"),
                   hair.replace("DrawHairFaceShadow", "DrawLighting")):
        shader.write_text(unsafe)
        assert any("one object draw" in problem for problem in analyze(shader).problems)
    shader.write_text(hair)
    assert not analyze(shader, destination="MESH_DEFORM").omitted_hair_passes
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert any("DrawHairFaceShadow, DrawHairRim" in warning for warning in result.warnings)
    assert_near(swatch(render(scene, directory / "hair.exr", 1)), (0.5, 0.25, 0))
    remove(obj, MATERIAL, slot=1)
    print("PASS standalone hair color with separate projected face shadow and target-dependent rim")

    tinted = SOURCE.replace("CULL_STATE", "").replace("return float4(1, 0, 0, 1);", "return egColor;")
    for declaration, expected, fallback in (
        ("float4 egColor;", (1., 1., 1.), True),
        ("static float4 egColor = float4(.25,.5,.75,1);", (.25, .5, .75), False),
    ):
        shader.write_text(declaration + tinted)
        result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
        assert any("Unbound egColor" in warning for warning in result.warnings) == fallback
        assert_near(swatch(render(scene, directory / "host-color.exr", 1)), expected)
        remove(obj, MATERIAL, slot=1)
    print("PASS missing host color defaults to white and authored color stays intact")

    fallback = """
texture2D Base : MATERIALTEXTURE;
sampler2D S = sampler_state { Texture = <Base>; };
""" + SOURCE.replace("CULL_STATE", "").replace('"object"', '"object_ss"').replace(
        "return float4(1, 0, 0, 1);", "return tex2D(S, float2(.5, .5));")
    for unsafe in (fallback.replace("MATERIALTEXTURE", "RENDERCOLORTARGET"),
                   fallback.replace("MATERIALTEXTURE", "OFFSCREENRENDERTARGET"),
                   fallback.replace(" = sampler_state { Texture = <Base>; }", " : register(s0)"),
                   "bool use_selfshadow;\n" + fallback.replace("return tex2D", "return use_selfshadow * tex2D")):
        shader.write_text(unsafe)
        assert any("self-shadow" in p for p in analyze(shader).problems)
    shader.write_text(fallback)
    result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
    assert any("without native self-shadow" in warning for warning in result.warnings)
    auto = swatch(render(scene, directory / "automatic.exr", 1))
    remove(obj, MATERIAL, slot=1)
    apply(obj, shader, MATERIAL, slot=1, pass_type="object_ss", interpolate_vertices=True)
    assert_near(auto, swatch(render(scene, directory / "explicit.exr", 1)))
    assert max(auto) > 0
    remove(obj, MATERIAL, slot=1)
    print("PASS standalone object_ss material matches explicit selection, shadow inputs remain gated")
    toon_redraw(shader, scene, obj, directory)

    masks = """
shared texture2D ScreenShadowMapProcessed : RENDERCOLORTARGET < string Format = "D3DFMT_R16F"; >;
shared texture2D SSAO_Tex3 : RENDERCOLORTARGET < string Format = "D3DFMT_R16F"; >;
sampler2D ScreenShadowMapProcessedSamp = sampler_state { Texture = <ScreenShadowMapProcessed>; };
sampler2D SSAOSamp = sampler_state { Texture = <SSAO_Tex3>; };
""" + SOURCE.replace("CULL_STATE", "").replace('"object"', '"object_ss"').replace(
        "PS()", "BufferShadow_PS()").replace("return float4(1, 0, 0, 1);", """
        float visibility = tex2D(ScreenShadowMapProcessedSamp, float2(.5,.5)).r;
        float ao = tex2D(SSAOSamp, float2(.5,.5)).r;
        return float4(.25 * visibility, .5 * ao, .75 * visibility * ao, 1);""")
    for unsafe in (masks.replace("SSAO_Tex3", "OtherMap"), masks.replace("R16F", "R32F"),
                   masks.replace("shared texture2D", "texture2D"), masks.replace("BufferShadow_PS", "OtherPS")):
        shader.write_text(unsafe)
        assert any("self-shadow" in p for p in analyze(shader).problems)
    shader.write_text(masks)
    assert not analyze(shader, pass_type="object_ss").neutral_visibility
    result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
    assert any("without screen shadows or ambient occlusion" in warning for warning in result.warnings)
    assert_near(swatch(render(scene, directory / "unshadowed.exr", 1)), (.25, .5, .75))
    remove(obj, MATERIAL, slot=1)
    print("PASS neutral NCHL visibility preserves surface color and rejects unrelated masks")

    particles = """
    float4x4 WVP : WORLDVIEWPROJECTION;
    float Time : TIME;
    struct V { float4 p : POSITION; float opacity : TEXCOORD0; };
    V VS(float4 p : POSITION, float2 uv : TEXCOORD0) {
        V o;
        p.x += 0.01;
        o.p = mul(p, WVP);
        if (p.x > 100) o.p.z = -2;
        o.opacity = uv.x * step(.5, Time);
        return o;
    }
    float4 PS(V i) : COLOR { return float4(1,0,0,i.opacity * .5); }
    technique Main < string MMDPass = "object"; > {
        pass P {
            ZWriteEnable = FALSE; AlphaBlendEnable = TRUE;
            SrcBlend = SRCALPHA; DestBlend = INVSRCALPHA;
            VertexShader = compile vs_3_0 VS(); PixelShader = compile ps_3_0 PS();
        }
    }
    """
    for source, expected in ((particles, (1, 2, 1)),
                             (particles.replace("i.opacity * .5", "i.opacity + .5"), (2, 2, 2))):
        shader.write_text(source)
        apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
        for frame, count in zip((1, 18, 1), expected):
            scene.frame_set(frame)
            mesh = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
            assert sorted(p.material_index for p in mesh.polygons) == list(range(count)), (frame, len(mesh.polygons))
        remove(obj, MATERIAL, slot=1)
    print("PASS zero opacity removes whole faces only, retaining mixed corners and adjacent slots")

    def rebuild(state):
        shader.write_text(SOURCE.replace("CULL_STATE", state))
        result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
        assert all(link.is_valid for link in result.core.links)
        return result.destination

    originals[1].use_backface_culling = False
    material = rebuild("CullMode = CCW;")
    assert material.use_backface_culling
    assert_near(swatch(render(scene, directory / "front.exr", 1)), (1, 0, 0))
    scene.camera.location.z = -6
    scene.camera.rotation_euler.x = pi
    assert_near(swatch(render(scene, directory / "back.exr", 1)), (0, 0, 0))
    assert not rebuild("").use_backface_culling
    assert rebuild("CullMode = 3;").use_backface_culling
    assert not rebuild("CullMode = NONE;").use_backface_culling
    assert_near(swatch(render(scene, directory / "both.exr", 1)), (1, 0, 0))
    originals[1].use_backface_culling = True
    assert rebuild("").use_backface_culling
    remove(obj, MATERIAL, slot=1)
    assert obj.material_slots[1].material == originals[1]
    print("PASS CCW front/back pixels, two-sided rebuild and original culling restoration")
    shader.write_text(SOURCE.replace("CULL_STATE", "CullMode = NONE;").replace("SOLID", "WIREFRAME"))
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    wire, = [node for node in result.core.nodes if node.type == "WIREFRAME"]
    assert wire.use_pixel_size and wire.outputs[0].is_linked
    pixels = render(scene, directory / "wire.exr", 1)
    red = pixels[:, pixels.shape[1] // 2 + 3:, 0]
    assert (red > 0.5).any() and (red > 0.5).sum() < red.size // 5
    remove(obj, MATERIAL, slot=1)
    print("PASS single-pixel triangle wireframe coverage")
    shader.write_text(SOURCE.replace("CULL_STATE", "CullMode = NONE;").replace("SOLID", "POINT"))
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    scene.cycles.samples = 8
    for camera_type, percentage in (("ORTHO", 100), ("PERSP", 50)):
        scene.camera.data.type = camera_type
        scene.render.resolution_percentage = percentage
        scene.frame_set(1)
        evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get())
        mesh = evaluated.data
        slots = [p.material_index for p in mesh.polygons]
        assert slots.count(0) == 1 and slots.count(1) == 4, slots
        for polygon in mesh.polygons:
            if polygon.material_index == 1:
                coords = [world_to_camera_view(scene, scene.camera, evaluated.matrix_world @ mesh.vertices[i].co)
                          for i in polygon.vertices]
                for axis, size in enumerate((scene.render.resolution_x, scene.render.resolution_y)):
                    values = [v[axis] for v in coords]
                    assert_near((max(values) - min(values)) * size * percentage / 100, 1, 0.001)
        rendered = render(scene, directory / f"points-{camera_type}.exr", 1)
        red = rendered[:, rendered.shape[1] // 2 + 3:, 0]
        assert 0 < (red > .2).sum() <= 8
    remove(obj, MATERIAL, slot=1)
    print("PASS one-pixel point quads for perspective and orthographic cameras, untouched adjacent slot")
    scene.render.resolution_percentage = 100
    scene.camera.data.type = "ORTHO"
    scene.render.film_transparent = False
    scene.world.use_nodes = True
    background = scene.world.node_tree.nodes.get("Background")
    background.inputs["Color"].default_value = (.2, .2, .2, 1)
    background.inputs["Strength"].default_value = 1
    blended = SOURCE.replace("ZWriteEnable = TRUE", "ZWriteEnable = FALSE").replace(
        "AlphaBlendEnable = FALSE", "AlphaBlendEnable = TRUE; SrcBlend = SRCALPHA; DestBlend = ONE")
    shader.write_text(blended.replace("CULL_STATE", "CullMode = NONE;").replace("1, 0, 0, 1", "1, 0, 0, 0.25"))
    result = apply(obj, shader, MATERIAL, slot=1, interpolate_vertices=True)
    assert result.destination.surface_render_method == "BLENDED"
    assert_near(swatch(render(scene, directory / "add.exr", 1)), (.45, .2, .2), .005)
    shader.write_text(shader.read_text().replace("SrcBlend = SRCALPHA", "SrcBlend = ONE"))
    apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
    assert_near(swatch(render(scene, directory / "add-one.exr", 1)), (1.2, .2, .2), .005)
    assert rebuild("CullMode = NONE;").surface_render_method == "DITHERED"
    remove(obj, MATERIAL, slot=1)
    print("PASS source-alpha emission adds to the background and blend mode resets on rebuild")


if __name__ == "__main__":
    ninesync_fx.register()
    try:
        with TemporaryDirectory() as tmp:
            run(Path(tmp))
    finally:
        ninesync_fx.unregister()
