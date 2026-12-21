"""Large rigid clone loops must stay instanced even with a moving rotation pivot."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_fx import bpy
from ninesync_fx.runtime.live_fx.targets import apply, remove, DEFORM
from ninesync_fx.fx.errors import FxUnsupported

source = """
int Copies = 2000;
int index = 0;
float4x4 WVP : WORLDVIEWPROJECTION;
float4 VS(float4 p:POSITION0) : POSITION0 {
    float angle = index * 0.5;
    float4x4 rot = {
        {cos(angle),0,-sin(angle),0},
        {0,1,0,0},
        {sin(angle),0,cos(angle),0},
        {0,0,0,1}
    };
    p.x -= 2;
    p = mul(p,rot);
    p.x += 2 + index;
    return mul(p,WVP);
}
float4 PS():COLOR0 { return 1; }
technique Model <string MMDPass="object";
    string Script="LoopByCount=Copies; LoopGetIndex=index; Pass=P; LoopEnd=;";> {
    pass P {VertexShader=compile vs_3_0 VS(); PixelShader=compile ps_3_0 PS();}
}
"""
bpy.ops.mesh.primitive_uv_sphere_add(segments=40, ring_count=18)
mesh = bpy.context.object
with TemporaryDirectory() as folder:
    path = Path(folder) / "rotation.fx"
    path.write_text(source)
    result = apply(mesh, str(path), DEFORM)
    assert not any(n.bl_idname == "GeometryNodeRealizeInstances" for n in result.core.nodes)
    dg = bpy.context.evaluated_depsgraph_get()
    transforms = [i.matrix_world.copy() for i in dg.object_instances if i.is_instance]
    assert len(transforms) == 2000
    remove(mesh, DEFORM)
    path.write_text(source.replace("2000", "3"))
    apply(mesh, str(path), DEFORM)
    bpy.context.view_layer.update()
    verts = mesh.evaluated_get(dg).data.vertices
    assert len(verts) == 3 * len(mesh.data.vertices)
    for i in range(3):
        for j, v in enumerate(mesh.data.vertices):
            assert (transforms[i] @ v.co - verts[i * len(mesh.data.vertices) + j].co).length < 1e-4
    remove(mesh, DEFORM)
    path.write_text(source.replace("2000", "30000").replace("p.x -= 2;", "p.x *= p.x;"))
    try:
        apply(mesh, str(path), DEFORM)
    except FxUnsupported as error:
        assert "Realizing" in str(error), error
    else:
        raise AssertionError("Unsafe full-mesh duplication")
print("PASS rigid clone instances")
