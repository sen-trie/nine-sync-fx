"""Read sdPBR material parameters before the deferred lighting passes."""

from ...fx.entry import fx_entry, fx_norm_semantic
from ...fx.errors import FxUnsupported
from ...fx.program import FxFunction, FxParam
from ...fx.techniques import fx_pass_script
from ...fx.types import FxValue, fx_resolve_type
from ...nodes.socket import MmeSock
from .node_library import call, helper


_SCRIPT = [
    "rendercolortarget0=", "renderdepthstenciltarget=", "pass=drawobject",
    "renderdepthstenciltarget=sdpbr_gdepth0",
    *(f"rendercolortarget{i}=sdpbr_gbuffer{i}" for i in range(4)), "pass=drawgbuffer1",
    *(f"rendercolortarget{i}=sdpbr_gbuffer{i}a" for i in range(4)), "pass=drawgbuffer1a",
]


def material_entry(program, draws, commands):
    if commands != _SCRIPT or len(draws) != 3:
        return None
    if any(d.kind != "geometry" or d.loops or fx_pass_script(d.fx_pass, program) for d in draws):
        return None
    basic, opaque, alpha = (d.fx_pass for d in draws)
    if (basic.vs != ("compile", "vs_3_0", ("call", "Basic_VS", []))
            or basic.ps != ("compile", "ps_3_0", ("call", "Basic_PS", []))
            or opaque.vs != alpha.vs or opaque.states != alpha.states
            or opaque.vs != ("compile", "vs_3_0", ("call", "BufferShadow_VS", []))):
        return None
    ps, args = fx_entry(program, opaque.ps)
    other, transparent = fx_entry(program, alpha.ps)
    if (not ps or ps is not other or ps.name != "GBufferPS1" or ps.ret != "GB1_OUTPUT"
            or args != [("num", .98, "f"), ("num", 0., "b")]
            or transparent != [("num", 0., "i"), ("num", 1., "b")]
            or [p.name for p in ps.params] != ["IN", "face", "AlphaThre", "AlphaOnly", "vpos"]):
        return None
    # Retain the lower alpha cutoffs, the user callback and both map
    # resolvers. Only remove the split into opaque and translucent buffers.
    if (not ps.body or ps.body[0] != "block" or "VS_OUTPUT" not in program.structs
            or ps.params[0].type != "VS_OUTPUT" or ps.params[1].semantic != "VFACE"):
        return None
    body = ps.body[1]
    alpha_channel = ("member", ("id", "MMDColor"), "a")
    cutoff = ("if", ("id", "AlphaOnly"), ("expr", ("call", "clip", [
        ("bin", "-", ("num", .98, "f"), alpha_channel)])), None)
    if cutoff not in body:
        return None
    split = body.index(cutoff)
    visibility = ("expr", ("assign", "*=", ("member", ("id", "m"), "lightVisibility"),
                           ("member", ("id", "m"), "zzzMofuResult")))
    if split < 4 or body[split+1:-7] not in ([], [visibility]) or len(body) < split + 8:
        return None
    if [st[1][1] for st in body[split-4:split] if st and st[0] == "expr" and st[1][0] == "call"] != [
            "SetMaterialParam", "ResolveNormalMapping", "clip", "ResolveMaterialMapping"]:
        return None
    packed = ("call", "EncodeGBuffer", [("id", "CurrentShadingModelID"), ("id", "m"), ("id", "n"),
                                        ("call", "length", [("id", "Eye")]), alpha_channel])
    if body[-7] != ("decl", "float4x4", [("r", None, packed)], set()):
        return None
    params = ps.params[:2] + [FxParam(name, ty, None, {"out"}, None, None)
                              for name, ty in (("nsNormal", "float3"), ("nsAlpha", "float"))]
    statements = [("decl", "float", [("AlphaThre", None, ("num", 0., "f"))], set()), *body[:split],
                  ("expr", ("assign", "=", ("id", "nsNormal"), ("id", "n"))),
                  ("expr", ("assign", "=", ("id", "nsAlpha"), ("member", ("id", "MMDColor"), "a"))),
                  ("return", ("id", "m"))]
    return FxFunction(ps.name, "Material", None, params, ("block", statements))


def _surface(B, values):
    node = B.new("ShaderNodeBsdfPrincipled")
    for name, value in values.items():
        B.feed(node.inputs[name], value)
    return [("Surface", MmeSock(node.outputs[0]), "NodeSocketShader")]


def compile_material(ex, entry, read):
    B = ex.B
    vertex = ex.program.structs["VS_OUTPUT"]
    inputs = {name: read(fx_norm_semantic(semantic), fx_resolve_type(ty, ex.program))
              for name, ty, semantic, array in vertex.members if semantic and array is None}
    result, outs = ex.run_function(entry, [FxValue(vertex, inputs), read("VFACE", ("f", ())), None, None])
    fields = result.c
    for name, size in (("baseColor", 3), ("emissiveColor", 3), ("ambientVisibility", 2), ("clearcoatGloss", 0)):
        if name not in fields or fields[name].t != ("f", (size,) if size else ()):
            raise FxUnsupported(f"Unsupported sdPBR material field {name}.")
    values = {}
    for port, name in (("Metallic", "metallic"), ("Roughness", "roughness"), ("Specular IOR Level", "specular"),
                       ("Subsurface Weight", "subsurface"), ("Sheen Weight", "sheen"), ("Coat Weight", "clearcoat"),
                       ("Anisotropic", "anisotropic")):
        if name not in fields or fields[name].t != ("f", ()):
            raise FxUnsupported(f"Unsupported sdPBR material field {name}.")
        values[port] = fields[name].c[0]
    values["Coat Roughness"] = B.sub(1., fields["clearcoatGloss"].c[0])
    values["Alpha"] = B.mul(outs["nsAlpha"].c[0], B.sub(1., ex.discard))
    values["Emission Strength"] = 1.
    x, y, z = outs["nsNormal"].c
    visibility = fields["ambientVisibility"].c[0]
    vectors = {"Base Color": [B.mul(c, visibility) for c in fields["baseColor"].c],
               "Emission Color": fields["emissiveColor"].c,
               "Normal": (x, z, y)}
    values.update({name: B.vector_of(parts) for name, parts in vectors.items()})
    ports = tuple((k, "NodeSocketVector" if k in vectors else "NodeSocketFloat") for k in values)
    group = helper(type(B), "ShaderNodeTree", "sdPBR material surface", 1, ports, _surface)
    outputs = call(B, group, "sdPBR material surface", values)
    ex.env.warnings.add("Standalone sdPBR maps use Principled shading. Custom lighting and deferred passes are omitted.")
    B.finish([("Surface", MmeSock(outputs["Surface"]), "NodeSocketShader")])
