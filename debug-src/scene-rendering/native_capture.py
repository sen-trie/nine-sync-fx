"""Native draw profiles and calibrated compatibility settings for original effects."""

from ...common.digest import digest
from ...fx.entry import pass_sampler_key
from ...fx.loader import fx_parse_source


DROP_SHADOW_SOURCE = "3418ae429bada91461cca88ebf1d41bd"
# Saved render histories use this identifier for built-in material capture.
MATERIAL_CAPTURE = "@ninesync/drop-shadow-coverage-v1"
MATERIAL_LIGHTING = "@ninesync/pmx-base-material"
NUKE_SOURCE = "af3e1ae110af8981c2166bfd9b1d5c4d"
NUKE_INCLUDES = {"45db5f10f3833d7dd69ffbbe649779c4", "5bcaabb6c6a7a62f6c74d6a1803edf26"}
WATER_PUDDLE_SOURCE = "84bfda289b0a8cb17596c473ff6f984b"
WATER_PUDDLE_INCLUDES = {"4337b28bd37f5745be8f9533ca499ce6", "86d89e988b9df844f82adbfdc09c1e94",
                         "b9db638e20c9b3ca53f24096f4bed5da"}

# Reflected stages and draw-start reads verified against distinct-target D3D9Ex
# controls. Keep the exact source and include contents in the profile key.
_TAKEN_FRAME = ("1e9d14d874e9ed0c3422850f0cbb6aff",)
_Z_PARTICLE = ("b12507335436cae037c7ec398e95c37f", "6d2d022464d5914ddc2153b1c0336cac",
               "71e846baabf212ccf6b276e35ddc5a33", "c37faecb307b0fc5471764c21bdf678e")
_PUNI = ("cde3e1d8c54166e686e988afc6cab166", "0dde540e4d604290eac25853a7e5078e",
         "e9379c5a96c4b59c256d3dfbb780423f")
_PUNI_COLLIDERS = frozenset({
    *(f"Puni{shape}{i}.x" for shape in ("Sphere", "Plane", "Box") for i in range(3)),
    *(f"PuniCol_Capsule_{i}.pmx" for i in range(10)),
    *(f"PuniCol_Tentacle_{i}.pmx" for i in range(3)),
})
_SDPBR_AL_SOURCES = {"020b956358fcfd87133688e924b58205", "087a671cc6d76e0cde0236de8077008c"}
_SDPBR_AL_MORPHS = frozenset({"LightUp", "LightUpE", "LightOff", "LightBlink", "LightBS",
                            "LightDuty", "LightMin", "LClockUp", "LClockDown"})
_SDPBR_LIGHT_CLOSURES = {
    "25574c05687aedbc4a9638dbc01be7d7": "c4748a6c6b958760689b8dfa96a61c27",  # SpotLight
    "8c5207405ba0be8bc0595a85da6338b8": "b4c3d5d63d02944f3232cad859b8362f",  # OmniLight
}
_GRAZE = ("889e4421e6f767865980cc81a9f0e83a",)
_INITIAL_COLORS = {_GRAZE: {"ParticleBaseTex2": (0, 0, 0, 1)}}
_STOCK_SAMPLERS = {
    ("1475992c8a71d3d4b8a98263fe4bbbd9",): {
        "ps_3_0:lineSystem_Pixel_Shader_main":
            {"PalletSamp": {"slot": 0, "magfilter": "LINEAR", "minfilter": "ANISOTROPIC"}},
    },
    ("44d31dd64ce1c457426ace1c06d3dbfb",): {
        "ps_3_0:Mask_PS": {name: slot for slot, name in enumerate((
            "DistortionView", "DepthView", "ParticleSamp", "Particle_AddSamp",
            "Particle_NormalSamp", "Particle_AlphaSamp"))},
    },
    ("f46113ff70f14c05e0affe6e96aba472",): {
        "vs_3_0:lineSystem_Vertex_Shader_main": {"rnd": 0},
        "ps_3_0:lineSystem_Pixel_Shader_main": {
            "LineTexSampler": 1,
            "PalletSamp": {"slot": 0, "magfilter": "LINEAR", "minfilter": "ANISOTROPIC", "maxanisotropy": 16},
        },
    },
    _GRAZE: {
        pass_sampler_key(0, 0, "ps"): {"ParticleBase2": 1, "SavePosSamp": 0},
        pass_sampler_key(0, 1, "ps"): {"ParticleBase": 0},
        pass_sampler_key(0, 3, "vs"): {"ParticleBase2": 1, "rnd": 0},
        pass_sampler_key(0, 3, "ps"): {"Particle": 0},
    },
}
_FEEDBACK_READS = {
    _TAKEN_FRAME: {
        (0, 0): (("ps", "ScnSamp2", 1, "ScnMap2", 0),),
        (0, 1): (("ps", "ScnSamp3", 1, "ScnMap3", 0),),
        (0, 2): (("ps", "UpdateTimeSmp", 0, "UpdateTime", 0),),
    },
    _Z_PARTICLE: {
        (1, 32): (("ps", "ParticlePosSamp", 3, "ParticlePosTex", 1),
                  ("ps", "ParticleVecSamp", 4, "ParticleVecTex", 2)),
    },
    _PUNI: {
        # CopyVertCalc writes COLOR0. D3D9Ex preserved the sampled COLOR1
        # attachment and copied its contents exactly to the primary target.
        (0, 4): (("ps", "CalcSamp0", 0, "CalcTex0", 1),),
    },
}
_REFLECTED_SAMPLERS = {
    _TAKEN_FRAME: {
        (0, 0, "ps"): {"ScnSamp": 0, "ScnSamp2": 1, "UpdateTimeSmp": 2},
        (0, 1, "ps"): {"ScnSamp2": 0, "ScnSamp3": 1, "UpdateTimeSmp": 2},
        (0, 2, "ps"): {"UpdateTimeSmp": 0},
        (0, 3, "ps"): {"ScnSamp2": 0, "ScnSamp3": 1, "UpdateTimeSmp": 2},
    },
    _Z_PARTICLE: {
        (1, 32, "ps"): {"NormalMap": 0, "rnd": 1, "rnd_linear": 2, "ParticlePosSamp": 3,
                      "ParticleVecSamp": 4, **{f"WorldCoordSmp{i}": i + 5 for i in range(4)}},
        (1, 36, "vs"): {"rnd": 0, "ParticlePosSamp": 1, "ParticleVecSamp": 2, "SortSamp": 3},
        (1, 36, "ps"): {"BaseSamp": 0, "SPE_DepthSamp": 1},
    },
    _PUNI: {
        (0, 0, "ps"): {"PuniVertexPos_Samp": 0, "NormalSamp": 1, "MaskSamp": 2},
        (0, 1, "ps"): {"ColSamp": 0},
        (0, 2, "ps"): {"PuniVertexPos_Samp": 0, "NormalSamp": 1, "MaskSamp": 2},
        (0, 3, "ps"): {"PuniVertexPos_Samp": 0, "NormalSamp": 1, "CalcSamp1": 2,
                       "ColSamp2": 3, "CalcVecSamp2": 4, "MaskSamp": 5},
        (0, 4, "ps"): {"CalcSamp0": 0},
        (0, 5, "ps"): {"PuniVertexPos_Samp": 0},
        (0, 6, "ps"): {"PuniVertexPos_Samp": 0, "PosBufSamp": 1, "CalcSamp1": 2,
                       "ColSamp": 3, "CalcVecSamp2": 4},
        (0, 7, "ps"): {"CalcVecSamp1": 0},
        (0, 8, "ps"): {"PuniVertexPos_Samp": 0},
        (0, 9, "ps"): {"CalcSamp2": 0},
    },
}


def _source_contents(program):
    return tuple(digest for _, digest in getattr(program, "_raster_source_signature", ()))


def initial_target_colors(program):
    """Return the fresh history colors verified against native MME readbacks."""
    return _INITIAL_COLORS.get(_source_contents(program), {})


def puni_engine_profile(program):
    return _source_contents(program) == _PUNI


def optional_raster_controllers(program):
    # The stock engine checks the presence of each collider before using it.
    return _PUNI_COLLIDERS if puni_engine_profile(program) else frozenset()


def optional_accessory_morphs(program):
    # The stock sdPBR emitter capture assigns the model shader to accessories
    # too. An X mesh has no PMX lighting morphs and uses their zero defaults.
    sources = _source_contents(program)
    return _SDPBR_AL_MORPHS if sources and sources[0] in _SDPBR_AL_SOURCES else frozenset()


def feedback_profile(program):
    source = _source_contents(program)
    if source and source[0] in _SDPBR_LIGHT_CLOSURES and digest(source) == _SDPBR_LIGHT_CLOSURES[source[0]]:
        # RenderAlpha adds transparent lighting to the preceding RenderOpaque
        # result. On the reference device its point read at s7 matched a copy.
        samplers = {name: slot for slot, name in enumerate((
            "LUTAtlasSamp", "GSamp0", "GSamp0A", "GSamp1A", "GSamp2A", "GSamp3A",
            "GMaskSamp", "RenderSamp", "SpotLightShadowSamp"))}
        return ({(0, 4): (("ps", "RenderSamp", 7, "sdPBR_DeferredRenderBuffer", 0),)},
                {pass_sampler_key(0, 4, "ps"): samplers}, {})
    registers = dict(_STOCK_SAMPLERS.get(source, {}))
    registers.update({pass_sampler_key(*key): slots for key, slots in _REFLECTED_SAMPLERS.get(source, {}).items()})
    # The D3DX WorldCoord_PS writes the four WorldMatrix rows. Its unused
    # "Pos" calculation is the only source reference to WorldCoordSmp3.
    dead_reads = {(1, 33): {("ps", "WorldCoordSmp3")}} if source == _Z_PARTICLE else {}
    return _FEEDBACK_READS.get(source, {}), registers, dead_reads


def drop_shadow_profile(program):
    # The generic offscreen fixtures use their own authored draw rules. The
    # original DropShadow capture inherits ordinary material coverage in MME.
    sources = getattr(program, "_raster_source_signature", ())
    return bool(sources and sources[0][1] == DROP_SHADOW_SOURCE)


def nuke_smoke_profile(program):
    sources = getattr(program, "_raster_source_signature", ())
    return bool(sources and sources[0][1] == NUKE_SOURCE and {digest for _, digest in sources[1:]} == NUKE_INCLUDES)


def water_puddle_profile(program):
    sources = getattr(program, "_raster_source_signature", ())
    return bool(sources and sources[0][1] == WATER_PUDDLE_SOURCE
                and {digest for _, digest in sources[1:]} == WATER_PUDDLE_INCLUDES)


def material_capture():
    # A default X draw uses signed light ambient and a tenth of the panel-scaled specular term.
    return fx_parse_source("""
        float4x4 WVP : WORLDVIEWPROJECTION;
        float4x4 LightWVP : WORLDVIEWPROJECTION < string Object="Light"; >;
        float4x4 World : WORLD;
        float4x4 NormalMatrix : WORLDINVERSETRANSPOSE;
        float3 Eye : POSITION < string Object="Camera"; >;
        float3 LightRay : DIRECTION < string Object="Light"; >;
        float3 LightAmbient : AMBIENT < string Object="Light"; >;
        float3 LightSpecular : SPECULAR < string Object="Light"; >;
        float3 Emissive : EMISSIVE;
        float3 Specular : SPECULAR;
        float Power : SPECULARPOWER;
        float4 BaseColor : DIFFUSE < string Object="Geometry"; >;
        float4 EdgeColor : EDGECOLOR;
        float4 GroundColor : GROUNDSHADOWCOLOR;
        texture BaseMap : MATERIALTEXTURE;
        sampler BaseSampler = sampler_state {
            Texture=<BaseMap>; MinFilter=LINEAR; MagFilter=LINEAR; MipFilter=LINEAR;
        };
        struct Output { float4 Position:POSITION; float2 UV:TEXCOORD0; };
        float4 SolidVS(float4 p:POSITION) : POSITION { return mul(p, WVP); }
        Output TexturedVS(float4 p:POSITION, float2 uv:TEXCOORD0) {
            Output o; o.Position=mul(p, WVP); o.UV=uv; return o;
        }
        float4 SolidPS() : COLOR0 { return BaseColor; }
        float4 EdgePS() : COLOR0 { return EdgeColor; }
        float4 TexturedPS(Output i) : COLOR0 { return BaseColor * tex2D(BaseSampler, i.UV); }
        struct LitOutput { float4 Position:POSITION; float2 UV:TEXCOORD0; float4 Color:COLOR0; float3 Highlight:COLOR1; };
        LitOutput AccessorySolidVS(float4 p:POSITION, float3 n:NORMAL) {
            LitOutput o;
            o.Position=mul(p,WVP);
            o.UV=0;
            float3 normal=normalize(mul(n,(float3x3)NormalMatrix));
            float diffuse=saturate(dot(normal,-LightRay));
            o.Color=float4(saturate(BaseColor.rgb * (LightAmbient + diffuse) + Emissive),BaseColor.a);
            float3 halfVector=normalize(normalize(Eye - mul(p,World).xyz) - LightRay);
            float gloss=diffuse > 0 ? pow(saturate(dot(normal,halfVector)),Power) : 0;
            o.Highlight=saturate(gloss * .1 * Specular * LightSpecular);
            return o;
        }
        LitOutput AccessoryTexturedVS(float4 p:POSITION, float3 n:NORMAL, float2 uv:TEXCOORD0) {
            LitOutput o=AccessorySolidVS(p,n);
            o.UV=uv;
            return o;
        }
        float4 AccessorySolidPS(LitOutput i) : COLOR0 { return float4(i.Color.rgb + i.Highlight,i.Color.a); }
        float4 AccessoryTexturedPS(LitOutput i) : COLOR0 {
            float4 color=i.Color * tex2D(BaseSampler,i.UV);
            return float4(color.rgb + i.Highlight,color.a);
        }
        float4 GroundPS() : COLOR0 { return GroundColor; }
        struct DepthOutput { float4 Position:POSITION; float4 Clip:TEXCOORD0; };
        DepthOutput DepthVS(float4 p:POSITION) {
            DepthOutput o; o.Position=mul(p, LightWVP); o.Clip=o.Position; return o;
        }
        float4 DepthPS(DepthOutput i) : COLOR0 { return float4(i.Clip.z / i.Clip.w, 0, 0, 1); }
        technique Solid < string MMDPass="object"; bool UseTexture=false; bool UseAccessoryLighting=false; > {
            pass Capture {
                VertexShader=compile vs_3_0 SolidVS(); PixelShader=compile ps_3_0 SolidPS();
            }
        }
        technique Textured < string MMDPass="object"; bool UseTexture=true; bool UseAccessoryLighting=false; > {
            pass Capture {
                VertexShader=compile vs_3_0 TexturedVS(); PixelShader=compile ps_3_0 TexturedPS();
            }
        }
        technique AccessorySolid < string MMDPass="object"; bool UseTexture=false; bool UseAccessoryLighting=true; > {
            pass Capture {
                VertexShader=compile vs_3_0 AccessorySolidVS(); PixelShader=compile ps_3_0 AccessorySolidPS();
            }
        }
        technique AccessoryTextured < string MMDPass="object"; bool UseTexture=true; bool UseAccessoryLighting=true; > {
            pass Capture {
                VertexShader=compile vs_3_0 AccessoryTexturedVS(); PixelShader=compile ps_3_0 AccessoryTexturedPS();
            }
        }
        technique Ground < string MMDPass="shadow"; > {
            pass Cast {
                VertexShader=compile vs_3_0 SolidVS(); PixelShader=compile ps_3_0 GroundPS();
            }
        }
        technique Depth < string MMDPass="zplot"; > {
            pass CastDepth {
                VertexShader=compile vs_2_0 DepthVS(); PixelShader=compile ps_2_0 DepthPS();
            }
        }
        technique Edge < string MMDPass="edge"; > {
            pass DrawEdge { VertexShader=compile vs_3_0 SolidVS(); PixelShader=compile ps_3_0 EdgePS(); }
        }
    """, ".", ())


def material_lighting():
    # PMX draws with no authored shaders inherit MMD's ordinary surface lighting.
    techniques = []
    for textured in (False, True):
        for toon in (False, True):
            name = ("Textured" if textured else "Solid") + ("Toon" if toon else "")
            base_flag, toon_flag = str(textured).lower(), str(toon).lower()
            vertex = "MaterialTexturedVS" if textured else "MaterialSolidVS"
            techniques.append(f"""
                technique {name} < bool UseTexture={base_flag}; bool UseToon={toon_flag}; > {{
                    pass Base {{
                        VertexShader=compile vs_3_0 {vertex}();
                        PixelShader=compile ps_3_0 BasePS({base_flag}, {toon_flag});
                    }}
                }}
            """)
    return fx_parse_source("""
        float4x4 WVP : WORLDVIEWPROJECTION;
        float4x4 World : WORLD;
        float4x4 NormalMatrix : WORLDINVERSETRANSPOSE;
        float3 Eye : POSITION < string Object="Camera"; >;
        float3 LightRay : DIRECTION < string Object="Light"; >;
        float3 LightColor : AMBIENT < string Object="Light"; >;
        float4 Diffuse : DIFFUSE;
        float3 MaterialAmbient : EMISSIVE;
        float3 Specular : SPECULAR;
        float Power : SPECULARPOWER;
        texture BaseMap : MATERIALTEXTURE;
        texture ToonMap : MATERIALTOONTEXTURE;
        sampler BaseSampler = sampler_state {
            Texture=<BaseMap>; MinFilter=LINEAR; MagFilter=LINEAR; MipFilter=LINEAR;
            AddressU=WRAP; AddressV=WRAP;
        };
        sampler ToonSampler = sampler_state {
            Texture=<ToonMap>; MinFilter=LINEAR; MagFilter=LINEAR; MipFilter=NONE;
            AddressU=CLAMP; AddressV=CLAMP;
        };
        struct BaseVertex {
            float4 Position:POSITION;
            float2 UV:TEXCOORD0;
            float ToonV:TEXCOORD1;
            float4 Color:COLOR0;
            float3 Highlight:COLOR1;
        };
        BaseVertex MaterialSolidVS(float4 p:POSITION, float3 n:NORMAL) {
            BaseVertex o;
            o.Position = mul(p,WVP);
            o.UV = float2(0,0);
            float3 normal = normalize(mul(n,(float3x3)NormalMatrix));
            float facing = dot(normal,-LightRay);
            o.ToonV = .5 - .5 * facing;
            o.Color = float4(saturate(MaterialAmbient + Diffuse.rgb * LightColor),Diffuse.a);
            float3 halfVector = normalize(normalize(Eye - mul(p,World).xyz) - LightRay);
            float gloss = facing > 0 ? pow(saturate(dot(normal,halfVector)),Power) : 0;
            o.Highlight = saturate(gloss * Specular * LightColor);
            return o;
        }
        BaseVertex MaterialTexturedVS(float4 p:POSITION, float3 n:NORMAL, float2 uv:TEXCOORD0) {
            BaseVertex o = MaterialSolidVS(p,n);
            o.UV = uv;
            return o;
        }
        float4 BasePS(BaseVertex i, uniform bool textured, uniform bool toon):COLOR0 {
            float4 color = i.Color;
            if (textured) color *= tex2D(BaseSampler,i.UV);
            if (toon) color.rgb *= tex2D(ToonSampler,float2(.5,i.ToonV)).rgb;
            return float4(color.rgb + i.Highlight,color.a);
        }
    """ + "".join(techniques), ".", ())
