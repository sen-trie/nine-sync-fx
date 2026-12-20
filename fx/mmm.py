"""MikuMikuMoving model inputs for already skinned Blender meshes."""

from .preprocessor import FxPreprocessor


_INPUTS = """
struct MMM_SKINNING_INPUT {
    float4 Pos : POSITION0;
    float3 Normal : NORMAL0;
    float2 Tex : TEXCOORD0;
    float4 AddUV1 : TEXCOORD1;
};
struct MMM_SKINNING_OUTPUT {
    float4 Position;
    float3 Normal;
};
MMM_SKINNING_OUTPUT nsfx_skinned(float4 p, float3 n) {
    MMM_SKINNING_OUTPUT skin;
    skin.Position = p;
    skin.Normal = n;
    return skin;
}
float3 nsfx_ray : DIRECTION < string Object = "Light"; >;
float3 nsfx_diffuse : DIFFUSE < string Object = "Light"; >;
float3 nsfx_ambient : AMBIENT < string Object = "Light"; >;
float3 nsfx_specular : SPECULAR < string Object = "Light"; >;
"""


def model_source(path, folder, defines):
    pre = FxPreprocessor(folder, defines)
    pre.define("MMM_LightCount 3")
    pre.define("MMM_IsDinamicProjection false")
    text = pre.run_file(path)
    # Host calls can span lines. Expand only these two intrinsics on the
    # complete source, after the effect's own conditional preprocessing.
    skin = FxPreprocessor(folder)
    skin.define("MMM_SkinnedPositionNormal(p,n,w,i,c,r0,r1) nsfx_skinned(p,n)")
    skin.define("MMM_SkinnedPosition(p,w,i,c,r0,r1) (p)")
    return _INPUTS + skin.expand(text), pre.files


def bind_model(program):
    # Only the first light is active. Use ordinary globals so dependency
    # analysis and template binding see the same sources as an MME shader.
    lights = {"LIGHTDIRECTIONS": "nsfx_ray", "LIGHTDIFFUSECOLORS": "nsfx_diffuse",
              "LIGHTAMBIENTCOLORS": "nsfx_ambient", "LIGHTSPECULARCOLORS": "nsfx_specular"}
    zero = ("num", 0.0, "f")
    for g in program.globals.values():
        if g.array and g.array[:2] == ("num", 3) and g.init is None:
            if g.semantic == "LIGHTENABLES":
                g.init = ("init", [("num", 1.0, "i"), zero, zero])
            elif g.semantic in lights and g.type == "float3":
                g.init = ("init", [("id", lights[g.semantic]), zero, zero])
            else:
                continue
            g.semantic = None
    program.mmm_model = True
