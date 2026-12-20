"""Extract the shared surface calculation before Ray-MMD packs its geometry buffers."""

from copy import copy

import bpy

from ...fx.entry import fx_entry
from ...fx.errors import FxUnsupported
from ...fx.function_info import fx_function_info
from ...fx.interp.executor import FxExec
from ...fx.program import FxFunction
from ...fx.techniques import fx_pass_script
from ...fx.types import FxValue, fx_resolve_type
from ...nodes.socket import MmeSock
from .node_library import BINDING, BINDING_SEAL, binding_seal, call, discard_groups, helper, inputs, owned_children


_SCRIPT = [
    "rendercolortarget0=", "rendercolortarget1=gbuffer2rt", "rendercolortarget2=gbuffer3rt",
    "rendercolortarget3=gbuffer4rt", "pass=drawobject", "rendercolortarget0=gbuffer5rt",
    "rendercolortarget1=gbuffer6rt", "rendercolortarget2=gbuffer7rt",
    "rendercolortarget3=gbuffer8rt", "pass=drawalphaobject",
]


def _water_entry(program, draw):
    """Keep the animated wave and parallax calculations before the glass pass packs them."""
    shader = draw.fx_pass
    if (draw.kind != "geometry" or draw.loops or draw.target != "Gbuffer5RT"
            or fx_pass_script(shader, program) or shader.vs != ("compile", "vs_3_0", ("call", "MaterialVS", []))
            or {k: str(v).lower() for k, v in shader.states.items()} != {
                "alphablendenable": "false", "alphatestenable": "false"}):
        return None
    ps, args = fx_entry(program, shader.ps)
    if (args or not ps or ps.name != "MaterialPS" or ps.ret != "GbufferParam"
            or not ps.body or ps.body[0] != "block" or "MaterialParam" not in program.structs
            or [(p.name, p.type, p.semantic) for p in ps.params] != [
                ("normal", "float3", "TEXCOORD0"), ("coord", "float2", "TEXCOORD1"),
                ("worldPos", "float4", "TEXCOORD2"), ("viewdir", "float4", "TEXCOORD3")]
            or any(p.array is not None or "out" in p.quals or "inout" in p.quals for p in ps.params)):
        return None
    body = ps.body[1]
    material = ("id", "material")
    view = ("id", "viewdir")
    wave = ("call", "GetWaveNormal", [("id", "coord"), ("id", "normal"),
            ("call", "normalize", [("member", view, "xyz")]), ("id", "worldPos")])
    assignments = [
        ("albedo", ("id", "scatteringLow")), ("normal", wave), ("smoothness", ("id", "smoothness")),
        ("specular", ("id", "smoothnessBaseSpecular")), ("customDataA", ("num", 0., "i")),
        ("customDataB", ("id", "scatteringHigh")), ("emissive", ("num", 0., "f")),
        ("emissiveIntensity", ("num", 0., "f")), ("visibility", ("num", 0., "f")),
        ("lightModel", ("num", 4., "i")), ("alpha", ("member", ("id", "MaterialDiffuse"), "a")),
    ]
    if (body[1:-1] != [("expr", ("assign", "=", ("member", material, k), v)) for k, v in assignments]
            or body[0] != ("decl", "MaterialParam", [("material", None, ("cast", "MaterialParam", ("num", 0., "i")))], set())
            or body[-1] != ("return", ("call", "EncodeGbuffer", [material, ("member", view, "w")]))):
        return None
    return FxFunction(ps.name, "MaterialParam", None, ps.params, ("block", body[:-1] + [("return", material)]))


def _crystal_entry(program, ps):
    """Remove the back-face lookup only when its sole contribution is disabled."""
    factor = "revese_surface_factor"  # spelling in the source
    weight = program.globals.get(factor)
    if (not weight or "const" not in weight.quals or weight.semantic or weight.ann
            or weight.init != ("num", 0., "f") or not ps or ps.ret != "GbufferParam"
            or not ps.body or ps.body[0] != "block" or "MaterialParam" not in program.structs
            or [(p.name, p.type, p.semantic) for p in ps.params] != [
                ("vpos", "float2", "VPOS"), ("normal", "float3", "TEXCOORD0"),
                ("coord", "float2", "TEXCOORD1"), ("worldPos", "float4", "TEXCOORD2"),
                ("eye", "float3", "TEXCOORD3")]
            or any(p.array is not None or p.quals - {"in"} for p in ps.params)):
        return None
    body = ps.body[1]
    decoders = program.functions.get("ADecodeGbuffer", ())
    if len(decoders) != 1:
        return None
    decoder = decoders[0]
    if (not decoder.body or decoder.body[0] != "block"
            or not fx_function_info(program, decoder)["pure"]
            or any(stmt[0] != "expr" or stmt[1][:2] != ("assign", "=")
                   or stmt[1][2][:2] != ("member", ("id", "material")) for stmt in decoder.body[1])):
        return None
    material = ("id", "material")
    uv = ("bin", "/", ("bin", "+", ("id", "vpos"), ("num", .5, "f")), ("id", "ScreenSize"))
    lookup = [("decl", "float2", [("tcoord", None, uv)], set())]
    coords = ("ctor", "float4", [("id", "tcoord"), ("num", 0., "i"), ("num", 0., "i")])
    for i in (5, 8):
        sample = ("call", "tex2Dlod", [("id", f"Gbuffer{i}Map"), coords])
        lookup.append(("decl", "float4", [(f"MRT{i}", None, sample)], set()))
    lookup += [("decl", "AMaterialParam", [("p_material", None, None)], set()),
               ("expr", ("call", "ADecodeGbuffer", [("id", k) for k in ("MRT5", "MRT8", "p_material")]))]
    reverse = ("bin", "+", ("member", ("id", "p_material"), "albedo"),
               ("bin", "*", ("num", .15, "f"), ("id", "div_factor")))
    adjust = ("call", "max", [("bin", "-", ("id", factor), reverse), ("num", 0., "i")])
    correction = ("expr", ("assign", "-=", ("member", material, "albedo"), ("bin", "*", ("id", factor), adjust)))
    packed = ("return", ("call", "EncodeGbuffer", [material, ("member", ("id", "worldPos"), "w")]))
    if (not body or body[-1] != packed or lookup[0] not in body or correction not in body):
        return None
    start = body.index(lookup[0])
    end = start + len(lookup)
    index = body.index(correction)
    if body[start:end] != lookup or index < end:
        return None
    kept = body[:start] + body[end:index] + body[index + 1:-1]

    def needs_buffer(node):
        if not isinstance(node, (tuple, list)):
            return False
        if node and node[0] == "id":
            return node[1] in ("vpos", "tcoord", "MRT5", "MRT8", "p_material", "Gbuffer5Map", "Gbuffer8Map")
        if node and node[0] == "decl" and any(name == factor for name, _, _ in node[2]):
            return True
        return any(needs_buffer(item) for item in node)

    if needs_buffer(kept):
        return None
    return FxFunction(ps.name, "MaterialParam", None, ps.params[1:], ("block", kept + [("return", material)]))


def material_entry(program, draws, commands):
    if len(draws) == 1 and commands == [*_SCRIPT[5:9], "pass=drawobject"]:
        return _water_entry(program, draws[0])
    crystal = commands == ["rendercolortarget0=gbuffer5rt", "rendercolortarget1=gbuffer8rt",
                           "pass=drawobject", *_SCRIPT[5:]]
    if (not crystal and commands != _SCRIPT) or len(draws) != 2:
        return None
    if any(d.kind != "geometry" or d.loops or fx_pass_script(d.fx_pass, program) for d in draws):
        return None
    main, alpha = (d.fx_pass for d in draws)
    if (main.vs != alpha.vs or main.states != alpha.states or (draws[0].target or "") != ("Gbuffer5RT" if crystal else "")
            or {k: str(v).lower() for k, v in main.states.items()} != {
                "alphablendenable": "false", "alphatestenable": "false"}
            or draws[1].target != "Gbuffer5RT"):
        return None
    opaque, args = fx_entry(program, main.ps)
    transparent, other = fx_entry(program, alpha.ps)
    if crystal:
        if (args or other or not opaque or opaque.name != "MaterialPS" or opaque.ret != "AGbufferParam"
                or not transparent or transparent.name != "Material2PS"):
            return None
        return _crystal_entry(program, transparent)
    if (args or other or not opaque or not transparent or opaque.name != "MaterialPS"
            or transparent.name != "Material2PS" or opaque.ret != "GbufferParam"
            or transparent.ret != opaque.ret or not opaque.body or not transparent.body
            or opaque.body[0] != "block" or transparent.body[0] != "block"
            or "MaterialParam" not in program.structs):
        return None
    a, b = opaque.body[1], transparent.body[1]
    # Require identical material math on both sides of the opacity split.
    # The lower clip threshold remains active, with the upper region opaque.
    if len(a) != len(b) or len(a) < 7 or a[:2] != b[:2]:
        return None
    # Some programmable materials adjust the surface after the opacity
    # assignment. Preserve the hook on both paths and reject mismatched math.
    after = ("expr", ("call", "onFetchDataAfter", [("id", k) for k in ("material", "normal", "coord", "worldPos")]))
    split = -3 if a[-2] == after else -2
    if a[3:split] != b[3:split] or a[split + 1:] != b[split + 1:]:
        return None

    def cutoff(value):
        return ("expr", ("call", "clip", [("bin", "-", ("id", "alpha"), ("num", value, "f"))]))

    material = ("id", "material")

    def opacity(value):
        return ("expr", ("assign", "=", ("member", material, "alpha"), value))

    high = ("bin", ">", ("id", "alpha"), ("num", .999, "f"))
    depth = ("member", ("id", "worldPos"), "w")
    if not any(name == "metalness" for name, *_ in program.structs["MaterialParam"].members):
        # The legacy dielectric variant has already folded metalness into
        # albedo and specular. Only accept a proven zero metal contribution.
        metal = program.functions.get("GetMetalness", ())
        if (len(metal) != 1 or metal[0].body != ("block", [("return", ("num", 0., "f"))])
                or [(p.name, p.type, p.semantic) for p in opaque.params] != [
                    ("normal", "float3", "TEXCOORD0"), ("coord", "float3", "TEXCOORD1"),
                    ("worldPos", "float3", "TEXCOORD2")]):
            return None
        depth = ("member", ("id", "coord"), "z")
    packed = ("return", ("call", "EncodeGbuffer", [material, depth]))
    if (a[2] != cutoff(.999) or b[2] != cutoff(.01) or a[-1] != packed or b[-1] != packed
            or a[split] != opacity(("num", 1., "i"))
            or b[split] != opacity(("tern", high, ("num", 0., "i"), ("id", "alpha")))):
        return None
    def signature(fn):
        return [(p.name, p.type, p.semantic, p.quals) for p in fn.params]

    if signature(opaque) != signature(transparent) or any(
            not p.semantic or p.array is not None or "out" in p.quals for p in transparent.params):
        return None
    body = b[:-1] + [("return", material)]
    body[split] = opacity(("tern", high, ("num", 1., "f"), ("id", "alpha")))
    return FxFunction(transparent.name, "MaterialParam", None, transparent.params, ("block", body))


def water_height(ex, function, args):
    """Compile one image-bound height field for all ten finite difference samples."""
    if (ex.env.analysis.material_entry.name != "MaterialPS" or function.ret != "float"
            or len(function.params) != 1 or function.params[0].type != "float2"
            or function.params[0].array is not None or {"out", "inout"} & set(function.params[0].quals)
            or len(args) != 1 or args[0].t != ("f", (2,))):
        return None
    info = fx_function_info(ex.program, function)
    texture = ex.program.globals.get("WaveNoiseMap")
    if (not info["pure"] or info["loop_inputs"] or info["global_inputs"] != ("time",)
            or info["slots"] != ["WaveNoiseMap"] or not texture or texture.semantic):
        return None
    time = ex.global_value("time")
    if time.t != ("f", ()):
        return None
    B = ex.B
    key = ("wave height", id(function))
    if key not in B.cache:
        group = bpy.data.node_groups.new("MME Wave height", "ShaderNodeTree")
        try:
            sub = type(B)(group)
            sub.vector_arithmetic = sub.compact_layout = True
            sub.use_shared_groups = False
            env = copy(ex.env)
            env.backend = sub
            inner = FxExec(ex.program, sub, env)
            ports = inputs(sub, [(name, "NodeSocketFloat") for name in ("U", "V", "Seconds")])
            inner.overrides["time"] = FxValue(time.t, [ports["Seconds"]])
            uv = FxValue(args[0].t, [ports["U"], ports["V"]])
            height, _ = inner.run_function(function, [uv])
            if sub.known(inner.discard) != 0.0 or sub.inputs:
                raise FxUnsupported("Wave height needs a standalone noise texture and time input.")
            sub.finish([("Height", height.c[0], "NodeSocketFloat")])
            group[BINDING] = group.name
            if seal := binding_seal(group):
                group[BINDING_SEAL] = seal
            B.cache[key] = group
        except Exception:
            children = owned_children(group)
            bpy.data.node_groups.remove(group)
            discard_groups(children)
            raise
    u, v = args[0].c
    outputs = call(B, B.cache[key], "Wave height", {"U": u, "V": v, "Seconds": time.c[0]})
    return FxValue(("f", ()), [MmeSock(outputs["Height"])])


def _water_surface(B, ports):
    node = B.new("ShaderNodeBsdfPrincipled")
    for name in ("Base Color", "Normal", "Alpha"):
        B.feed(node.inputs[name], ports[name])
    node.inputs["Transmission Weight"].default_value = 1.0
    # Invert the normal-incidence dielectric Fresnel equation.
    root = B.unary("sqrt", B.min(.99, B.max(0., ports["Reflectance"])))
    B.feed(node.inputs["IOR"], B.div(B.add(1., root), B.sub(1., root)))
    B.feed(node.inputs["Roughness"], B.sub(1., ports["Smoothness"]))
    return [("Surface", MmeSock(node.outputs[0]), "NodeSocketShader")]


def _surface(B, ports):
    node = B.new("ShaderNodeBsdfPrincipled")
    transform = B.new("ShaderNodeVectorTransform")
    transform.vector_type = "NORMAL"
    transform.convert_from, transform.convert_to = "OBJECT", "WORLD"
    B.feed(transform.inputs[0], ports["Normal"])
    B.links.new(transform.outputs[0], node.inputs["Normal"])
    for key in ("Base Color", "Alpha", "Metallic", "Emission Color", "Emission Strength"):
        B.feed(node.inputs[key], ports[key])
    B.feed(node.inputs["Roughness"], B.sub(1., ports["Smoothness"]))
    B.feed(node.inputs["Specular IOR Level"], B.mul(12.5, ports["Reflectance"]))
    return [("Surface", MmeSock(node.outputs[0]), "NodeSocketShader")]


def compile_material(ex, entry, read):
    B = ex.B
    inputs = [read(p.semantic, fx_resolve_type(p.type, ex.program)) for p in entry.params]
    result, _ = ex.run_function(entry, inputs)
    fields = result.c

    def channel(name, count=1):
        if name not in fields or fields[name].t != ("f", (count,) if count > 1 else ()):
            raise FxUnsupported(f"Unsupported Ray material field {name}.")
        return fields[name].c if count > 1 else fields[name].c[0]

    x, y, z = channel("normal", 3)
    r, g, b = channel("specular", 3)
    water = entry.name == "MaterialPS"
    visibility = 1.0 if water else channel("visibility")
    values = {
        "Base Color": B.vector_of([B.mul(c, visibility) for c in channel("albedo", 3)]),
        "Normal": B.vector_of([x, z, y]),
        "Smoothness": channel("smoothness"),
        **({} if water else {"Metallic": channel("metalness") if "metalness" in fields else 0.}),
        "Reflectance": B.mul(B.add(B.add(r, g), b), 1 / 3),
    }
    if water:
        label = "Ray water surface"
        ex.env.warnings.add("Standalone water uses the wave normal and low scattering tint with Principled "
                            "transmission. Ray depth-dependent scattering and deferred lighting are omitted.")
    else:
        label = "Ray material surface"
        values.update({"Emission Color": B.vector_of(channel("emissive", 3)),
                       "Emission Strength": channel("emissiveIntensity")})
        ex.env.warnings.add("Standalone Principled surface uses averaged specular reflectance and baked occlusion. "
                            "Ray lighting, custom shading models and deferred compositing are omitted.")
    values["Alpha"] = B.mul(channel("alpha"), B.sub(1., ex.discard))
    vectors = {"Normal", "Base Color", "Emission Color"}
    ports = tuple((k, "NodeSocketVector" if k in vectors else "NodeSocketFloat") for k in values)
    group = helper(type(B), "ShaderNodeTree", label, 1, ports, _water_surface if water else _surface)
    outputs = call(B, group, label, values)
    B.finish([("Surface", MmeSock(outputs["Surface"]), "NodeSocketShader")])
