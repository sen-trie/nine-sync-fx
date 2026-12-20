"""Read ikPolish's surface channels before packing its three render targets."""

from ...fx.entry import fx_entry, fx_run_entry
from ...fx.program import FxFunction
from ...fx.techniques import fx_pass_script
from ...nodes.socket import MmeSock
from .node_library import call, helper


_SCRIPT = ["rendercolortarget0=", "rendercolortarget1=pppnormalmaprt", "rendercolortarget2=pppmaterialmaprt",
           "renderdepthstenciltarget=", "pass=drawobject"]
_LEGACY = [*_SCRIPT, "rendercolortarget1=", "rendercolortarget2="]


def material_entry(program, draw, commands):
    shader = draw.fx_pass
    if (commands not in (_SCRIPT, _LEGACY) or draw.kind != "geometry" or draw.target or draw.loops
            or fx_pass_script(shader, program) or shader.name != "DrawObject"
            or {k: str(v).lower() for k, v in shader.states.items()} != {
                "alphatestenable": "false", "alphablendenable": "false"}):
        return None
    vs, vertex_args = fx_entry(program, shader.vs)
    ps, args = fx_entry(program, shader.ps)
    output = program.structs.get("PS_OUT_MRT")
    if (not vs or vs.name != "Basic_VS" or vs.ret != "VS_OUTPUT"
            or not ps or ps.ret != "PS_OUT_MRT" or not ps.body or ps.body[0] != "block"
            or not ps.params or ps.params[0].type != "VS_OUTPUT" or len(ps.params) != len(args)+1
            or any(p.array is not None or {"out", "inout"} & set(p.quals) for p in ps.params)
            or any("uniform" not in p.quals for p in ps.params[1:])
            or not output or output.members != [(key, "float4", f"COLOR{i}", None)
                                                 for i, key in enumerate(("Color", "Normal", "Material"))]):
        return None
    multi = commands == _LEGACY and ps.name in ("Basic_PS00", "Basic_PS0V")
    if multi:
        if vertex_args or [p.type for p in ps.params[1:]] != (["float4"] if ps.name == "Basic_PS0V" else []):
            return None
    elif ps.name != "Basic_PS" or vertex_args != args or [p.type for p in ps.params[1:]] != ["bool", "bool"]:
        return None
    body = ps.body[1]
    out, params = ("id", "Out"), ("id", "params")

    def store(key, value):
        return ("expr", ("assign", "=", ("member", out, key), value))

    declaration = ("decl", "PS_OUT_MRT", [("Out", None, None)], set())
    if len(body) < 9 or body[-1] != ("return", out):
        return None
    if commands == _SCRIPT:
        # In this version Color.a is a shadow selector, not opacity.
        color = ("id", "albedo")
        if (body[-5] != declaration or body[-4][0] != "expr"
                or body[-4][1][:3] != ("assign", "=", ("member", out, "Color"))
                or body[-3] != store("Normal", ("ctor", "float4", [("id", "N"), ("id", "depth")]))
                or body[-2] != store("Material", ("call", "PackMaterial", [params]))):
            return None
        packed = body[-4][1][3]
        if (packed[:2] != ("ctor", "float4") or len(packed[2]) != 2
                or packed[2][0] != ("member", color, "rgb") or packed[2][1][0] != "num"):
            return None
        statements = body[:-4]
        channels = ("ctor", "float4", [("member", params, name)
                                       for name in ("metalness", "smoothness", "intensity", "sssValue")])
        reflectance = ("member", params, "f0")
    else:
        # Older versions overwrite the diffuse color with specular reflectance.
        # Preserve the linear diffuse term while keeping the author's metal tint.
        color = ("id", "Color")
        rgb = ("member", color, "rgb")
        reflectance = ("id", "NonmetalF0")
        tint = ("id", "specularColor" if multi else "spColor")
        blend = ("call", "lerp", [reflectance, tint, ("id", "metalness")])
        if (body[-8] != declaration or body[-7] != store("Material", params)
                or body[-6] != store("Normal", ("ctor", "float4", [("id", "N"), ("member", ("id", "IN"), "Distance")]))
                or body[-3] != ("expr", ("assign", "=", rgb, blend)) or body[-2] != store("Color", color)):
            return None
        linear = ("bin", "*", rgb, rgb)
        mix = ("call", "lerp", [linear, tint, ("id", "metalness")])
        statements = body[:-7] + body[-5:-3] + [("expr", ("assign", "=", rgb, mix))]
        channels = params
    normal = ("ctor", "float4", [("id", "N"), reflectance])
    statements += [store("Color", color), store("Normal", normal), store("Material", channels), ("return", out)]
    return FxFunction(ps.name, ps.ret, None, ps.params, ("block", statements))


def _surface(B, ports):
    node = B.new("ShaderNodeBsdfPrincipled")
    for key in ("Base Color", "Normal", "Alpha", "Metallic", "Subsurface Weight"):
        B.feed(node.inputs[key], ports[key])
    smooth = ports["Smoothness"]
    B.feed(node.inputs["Roughness"], B.sub(1., B.mul(smooth, smooth)))
    level = B.mul(12.5, B.mul(ports["Reflectance"], ports["Intensity"]))
    B.feed(node.inputs["Specular IOR Level"], level)
    return [("Surface", MmeSock(node.outputs[0]), "NodeSocketShader")]


def compile_material(ex, entry, read):
    B = ex.B
    _, args = fx_entry(ex.program, ex.env.analysis.shader_pass.ps)
    outputs = fx_run_entry(ex, entry, args, read)
    r, g, b, alpha = outputs["COLOR0"].c
    x, y, z, reflectance = outputs["COLOR1"].c
    metal, smooth, intensity, sss = outputs["COLOR2"].c
    values = {"Base Color": B.vector_of([r, g, b]), "Normal": B.vector_of([x, z, y]),
              "Alpha": B.mul(alpha, B.sub(1., ex.discard)), "Metallic": metal, "Smoothness": smooth,
              "Reflectance": reflectance, "Intensity": intensity, "Subsurface Weight": sss}
    fields = [(k, "NodeSocketVector" if k in ("Base Color", "Normal") else "NodeSocketFloat") for k in values]
    label = "ikPolish material surface"
    group = helper(type(B), "ShaderNodeTree", label, 1, fields, _surface)
    result = call(B, group, label, values)
    ex.env.warnings.add("Standalone ikPolish uses Principled reflection and subsurface shading. "
                        "Deferred lighting, shadow selection and screen reflections are omitted.")
    B.finish([("Surface", MmeSock(result["Surface"]), "NodeSocketShader")])
