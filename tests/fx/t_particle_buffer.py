"""Synthetic two-by-two particle grid. Names deliberately differ from packaged effects."""

from pathlib import Path
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fx.loader import fx_parse_source
from fx.mme_inspect import inspect_program
from fx.params import fx_unsourced_reads, fx_vs_globals
from fx.particle_buffer import ParticleEnv, bind_particle_buffer, particle_buffer
from fx.semantics import FxSceneState
from fx.techniques import fx_plan_draws
from fx.types import FxSampler


def source():
    text = """
    float tick : TIME;
    int limit = 4;
    int steps[2] = {1,1};
    int iteration = 0;
    struct Quad { float4 clip:POSITION; float2 uv:TEXCOORD0; };
    struct Pair { float4 p:Color0; float4 key:Color1; };
    Quad Grid(float4 p:POSITION, float2 st:TEXCOORD0) {
        Quad q=(Quad)0;
        q.clip=p;
        q.uv=st.xy+float2(.5,.5)/2;
        return q;
    }
    Pair Spawn(Quad q) {
        Pair pair=(Pair)0;
        pair.p=float4(q.uv,tick,1);
        pair.key=float4(q.uv.y,q.uv.x,0,1);
        return pair;
    }
    int Offset(float2 uv,int n,float bias) {
        return (int)round(uv.x*n-bias)+n*(int)round(uv.y*n-bias);
    }
    float2 Center(int i,int n,float bias) {
        return (float2(i%n,i/n)+bias)/n;
    }
    float4 Merge(Quad q, uniform int stage, uniform int part, uniform sampler2D src):COLOR {
        float4 result=0;
        float2 uv=q.uv;
        int i=Offset(uv,2,.5);
        int span=pow(2,stage+1);
        int dir=((i/span)%2==1)?-1:1;
        int stride=(stage<part)?0:pow(2,stage-part);
        int side=((i/stride)%2==1)?-1:1;
        int j=i+side*stride;
        float2 other=Center(j,2,.5);
        float4 a=tex2D(src,uv);
        float4 b=tex2D(src,other);
        int signum=dir*side*1;
        result=a.x*signum>b.x*signum?a:b;
        return result;
    }
    """
    for name, fmt in (("Points","A32B32G32R32F"), ("Keys","G32R32F"), ("Work","G32R32F")):
        text += f"""
        texture2D {name}:RENDERCOLORTARGET < int2 Dimensions={{2,2}}; string Format="{fmt}"; >;
        sampler2D read{name}=sampler_state {{ Texture=<{name}>; Filter=NONE; AddressU=CLAMP; AddressV=CLAMP; }};
        """
    text += """
    Quad Draw(float4 pos:POSITION) {
        Quad q=(Quad)0;
        int rank=int(round(pos.z));
        float i=tex2Dlod(readKeys,float4(Center(rank,2,.5),0,1)).g;
        q.clip=tex2Dlod(readPoints,float4(Center(i,2,.5),0,1));
        q.clip.z+=(rank>limit*(1-0))?2:0;
        return q;
    }
    """
    script = "RenderColorTarget0=Points;RenderColorTarget1=Keys;Pass=Emit;RenderColorTarget1=;"
    passes = [("Emit", "Spawn()")]
    for level in range(2):
        script += f"LoopByCount=steps[{level}];LoopGetIndex=iteration;"
        for part, (target, sampler) in enumerate((("Work","Keys"), ("Keys","Work"))):
            name = f"Merge{level}{part}"
            script += f"RenderColorTarget0={target};Pass={name};"
            passes.append((name, f"Merge({level},2*iteration{'+1' if part else ''},read{sampler})"))
        script += "LoopEnd=;"
    script += "RenderColorTarget0=;Pass=Show;"
    text += f'technique Spark < string Script="{script}"; > {{'
    for name, ps in passes:
        text += f"""
        pass {name} < string Script="Draw=Buffer;"; > {{
            AlphaTestEnable=FALSE; AlphaBlendEnable=FALSE;
            VertexShader=compile vs_3_0 Grid();
            PixelShader=compile ps_3_0 {ps};
        }}
        """
    return text + "pass Show { VertexShader=compile vs_3_0 Draw(); } }"


def bind(text):
    program = fx_parse_source(text, "", [])
    draws = fx_plan_draws(program, 1)
    return program, draws, particle_buffer(program, draws)


def test_buffer():
    text = source()
    program, draws, plan = bind(text)
    assert plan and plan.count == 4
    assert bind(text.replace("limit = 4", "limit = 3"))[2].count == 4
    np.testing.assert_array_equal(plan.centers, [[.25,.75,.25,.75], [.25,.25,.75,.75]])
    assert {name for _, name, _ in fx_unsourced_reads(program, draws)} == {"Points", "Keys"}
    original = program
    program = bind_particle_buffer(original, draws)
    assert not hasattr(original, "particle_buffer")
    state = FxSceneState()
    state.time = 3.
    env = ParticleEnv(program, state, None)
    np.testing.assert_array_equal(env.channels["Points"][2], [3.] * 4)
    np.testing.assert_array_equal(env.order, [2, 3, 0, 1])
    assert not fx_unsourced_reads(program, draws)
    assert "tick" in fx_vs_globals(program, [plan.reader])
    report = {"warnings": [], "techniques": [], "semantics": {}}
    def ignore(*args):
        pass
    inspect_program(original, {"subsets": 1, "faces": 8, "format": "txt"}, report, ignore, ignore, ignore, None)
    assert report["particle_buffer"]["points"] == 4
    assert not report["skipped_draws"] and not report["partial"]
    for before, after in (("a.x*signum>", "a.x*signum<"), ("2*iteration+1", "2*iteration"),
                          ("i+side*stride", "i-side*stride"), ("tex2D(src,other)", "tex2D(src,uv)"),
                          ("limit = 4", "limit = 5"), ("q.uv,tick", "q.clip.xy,tick"),
                          ("RenderColorTarget1=Keys", "RenderColorTarget1=Work"),
                          ("Filter=NONE", "Filter=LINEAR"), ("round(pos.z)", "round(pos.x)"),
                          ("{1,1}", "{1,3}"), ("AlphaBlendEnable=FALSE", "AlphaBlendEnable=TRUE")):
        assert before in text
        assert bind(text.replace(before, after))[2] is None, before



def packed_source():
    text = """
    int high=1, total=2, level=0, step=0;
    float4x4 camera: VIEWPROJECTION;
    static float shift=.5f/(float)2;
    struct Quad { float4 p:POSITION; float2 uv:TEXCOORD0; float2 raw:TEXCOORD1; };
    Quad Grid(float4 p:POSITION, float2 uv:TEXCOORD0) {
        Quad q; q.p=p; q.uv=uv+shift; q.raw=uv; return q;
    }
    """
    for name in ("Points", "Work"):
        text += f"""
        texture {name}:RENDERCOLORTARGET<int Width=2; int Height=2; string Format="A32B32G32R32F";>;
        sampler read{name}=sampler_state {{
            Texture=<{name}>; Filter=NONE; AddressU=BORDER; AddressV=BORDER;
        }};
        """
    text += """
    int Rank(float2 uv) {
        float r; r=uv.x*2; r+=uv.y*2*2; r=floor(r+0.5); return r;
    }
    float2 Coord(int i) {
        float2 c; float n=i; c.x=n%2; c.y=n/2; c.x/=2; c.y/=2; return c;
    }
    float4 Read(int i) { return tex2D(readPoints,Coord(i)); }
    float4 Emit(float2 uv:TEXCOORD0,float2 raw:TEXCOORD1):COLOR0 {
        int rank=Rank(raw); float z=raw.x; float4 v=float4(uv,z,1); v.a=rank; return v;
    }
    float4 Merge(float2 uv:TEXCOORD0,float2 raw:TEXCOORD1,uniform int mode):COLOR0 {
        int rank=Rank(raw); float4 initial=Read(rank); float4 result=initial;
        if(step<=level || mode==0) {
            int k=level-step; if(mode==0){k=high-step;}
            int delta=pow(2,k); int span=pow(2,level+1);
            int upper=delta; upper=rank/upper%2; int dir=-1;
            if(upper!=0){delta*=-1;dir*=-1;}
            int flip=rank/span%2; if(flip*mode!=0){dir*=-1;}
            float4 a=initial; float4 b=Read(rank+delta);
            float x=mul(float4(a.xyz,1),camera).z;
            float y=mul(float4(b.xyz,1),camera).z;
            if(x==y) {
                if(dir>0) result=a.a<b.a?a:b; else result=a.a>b.a?a:b;
            } else {
                if(dir>0) result=x<y?a:b; else result=x>y?a:b;
            }
        }
        return result;
    }
    float4 Copy(float2 t:TEXCOORD):COLOR0 { float4 c; c=tex2D(readWork,t); return c; }
    float4 Lookup(int i) { return tex2Dlod(readPoints,float4(Coord(i),0,0)); }
    float4 Draw(float4 pos:POSITION):POSITION { return Lookup(pos.z); }
    technique Spark<string Script=
        "RenderColorTarget0=Points;Pass=Emit;"
        "LoopByCount=high;LoopGetIndex=level;LoopByCount=high;LoopGetIndex=step;"
        "RenderColorTarget0=Work;Pass=Stage;RenderColorTarget0=Points;Pass=Copy;LoopEnd=;LoopEnd=;"
        "LoopByCount=total;LoopGetIndex=step;"
        "RenderColorTarget0=Work;Pass=Final;RenderColorTarget0=Points;Pass=Copy;LoopEnd=;"
        "RenderColorTarget0=;Pass=Show;";> {
    """
    for name, ps in (("Emit", "Emit()"), ("Stage", "Merge(1)"), ("Final", "Merge(0)"), ("Copy", "Copy()")):
        text += f"""
        pass {name} < string Script="Draw=Buffer;"; > {{
            AlphaTestEnable=FALSE; AlphaBlendEnable=FALSE;
            VertexShader=compile vs_3_0 Grid();
            PixelShader=compile ps_3_0 {ps};
        }}
        """
    return text + "pass Show { VertexShader=compile vs_3_0 Draw(); } }"


def test_packed():
    text = packed_source()
    program, draws, plan = bind(text)
    assert plan and plan.depth_matrix == "camera"
    program = bind_particle_buffer(program, draws)
    assert "camera" in fx_vs_globals(program, [plan.reader])
    assert not fx_unsourced_reads(program, draws)
    env = ParticleEnv(program, FxSceneState(), None)
    np.testing.assert_array_equal(env.channels["Points"][3], [0, 1, 2, 3])
    np.testing.assert_array_equal(env.order, [3, 1, 2, 0])
    sampler = FxSampler("readPoints", "Points", {}, None)
    ids = env.sample(None, sampler, np.array([0., .5, 1., -.1]), 0., 0)[3]
    np.testing.assert_array_equal(ids, [3, 1, 0, 0])
    for old, new in (("total=2", "total=1"), ("rank+delta", "rank-delta"),
                     ("a.a>b.a", "a.a<b.a"), ("x>y", "x<y"), ("camera).z", "camera).w"),
                     ("readWork,t", "readPoints,t"), ("v.a=rank", "v.a=0"),
                     ("raw.x;", "Read(rank).x;"), ("Filter=NONE", "Filter=LINEAR")):
        assert old in text and bind(text.replace(old, new))[2] is None, old


if __name__ == "__main__":
    test_buffer()
    test_packed()
    print("PASS particle buffer recognition")
