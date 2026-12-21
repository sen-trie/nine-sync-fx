import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_fx import bpy
from ninesync_fx.runtime.live_fx.targets import DEFORM, apply, deformation_requires_sun, remove
from ninesync_fx.fx.errors import FxUnsupported

shader = """
int Copies = 4;
int index = 0;
float4x4 WVP : WORLDVIEWPROJECTION;
float3 LightDirection : DIRECTION <string Object="Light";>;
struct Result {float4 clip:POSITION0; float3 color:COLOR0;};
Result VS(float4 p:POSITION0) {
    Result o;
    p.x += index + OFFSET;
    o.clip=mul(p,WVP);
    o.color=LightDirection;
    return o;
}
float4 PS(float3 color:COLOR0):COLOR0 {return float4(color,1);}
technique Model <string MMDPass="object";
    string Script="LoopByCount=Copies; LoopGetIndex=index; Pass=P; LoopEnd=;";> {
    pass P {VertexShader=compile vs_3_0 VS(); PixelShader=compile ps_3_0 PS();}
}
"""
scene = bpy.context.scene
mesh = next(o for o in scene.objects if o.type == "MESH")
groups = set(bpy.data.node_groups)
with TemporaryDirectory() as folder:
    for offset, expected in (("p.y", False), ("LightDirection.x", True)):
        path = Path(folder) / f"test{expected}.fx"
        path.write_text(shader.replace("OFFSET", offset))
        assert deformation_requires_sun(path, [mesh], scene, 1.0) == expected, offset
        assert set(bpy.data.node_groups) == groups
    passthrough = Path(folder) / "passthrough.fx"
    passthrough.write_text(shader.replace("p.x += index + OFFSET;", "").replace(
        'string Script="LoopByCount=Copies; LoopGetIndex=index; Pass=P; LoopEnd=;";', ""))
    assert not deformation_requires_sun(passthrough, [mesh], scene, 1.0)
    assert set(bpy.data.node_groups) == groups

    # An external scale rig can supply a channel when the model lacks its optional offset.
    bpy.ops.object.armature_add()
    rig = bpy.context.object
    rig.pose.bones[0].name = "Scale"
    paired = Path(folder) / "paired.fx"
    paired.write_text("""
float3 Factor_Ctrl : CONTROLOBJECT <string name="Scale.pmx"; string item="Scale";>;
float3 Factor_Self : CONTROLOBJECT <string name="(self)"; string item="Scale";>;
""" + passthrough.read_text().replace("o.clip=", "p.x += Factor_Ctrl.x + Factor_Self.x; o.clip="))
    result = apply(mesh, str(paired), DEFORM, bindings={"Scale.pmx": rig})
    assert any("optional model offset" in warning for warning in result.warnings)
    remove(mesh, DEFORM)
    required = Path(folder) / "required.fx"
    required.write_text(paired.read_text().replace("Factor_Ctrl.x + ", ""))
    try:
        apply(mesh, str(required), DEFORM, bindings={"Scale.pmx": rig})
    except FxUnsupported as error:
        assert "no supported binding" in str(error), error
    else:
        raise AssertionError("An unpaired required bone must not silently become zero")
print("PASS deformation sun and optional controller offsets")
