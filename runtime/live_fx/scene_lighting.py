"""Recognize and build EEVEE scene lighting for the multiplicative toon profile."""

import bpy

from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_classify_global
from ...fx.techniques import fx_technique_pass_type
from ...fx.types import FxValue, fx_resolve_type
from ...nodes.socket import MmeSock
from .scene_inputs import shader_light_direction


USE_SCENE_LIGHTING = "ninesync_fx_use_scene_lighting"
SCENE_SURFACE = "Scene Lighting Surface"
SCENE_OUTPUT = "ninesync_fx_scene_lighting_output"


def supported(scene):
    return (bpy.app.version >= (5, 3, 0) and scene.render.engine == "BLENDER_EEVEE"
            and all(hasattr(bpy.types, name) for name in
                    ("ShaderNodeLightAccumulation", "ShaderNodeLightEvaluation", "ShaderNodeLightInfo")))


def _walk(node):
    if isinstance(node, (tuple, list)):
        if isinstance(node, tuple):
            yield node
        for child in node:
            yield from _walk(child)


def _product_factors(node):
    if node[:2] == ("bin", "*"):
        yield from _product_factors(node[2])
        yield from _product_factors(node[3])
    else:
        yield node


def toon_light(analysis, pixel, args, referenced):
    program = analysis.program
    if (analysis.texture_writers or analysis.loops
            or fx_technique_pass_type(analysis.technique, program) != "object"):
        return None
    statements = pixel.body[1]
    if len(statements) < 2 or statements[0][0] != "decl" or statements[-1][0] != "return":
        return None
    declarations = statements[0][2]
    if len(declarations) != 1:
        return None
    band, array, expression = declarations[0]
    if array is not None or not expression or expression[0] != "tern":
        return None
    _, comparison, lit, dark = expression
    if comparison[:2] != ("bin", ">=") or lit[:2] != ("num", 1.0) or dark[:2] != ("num", 0.25):
        return None
    dot = comparison[2]
    if dot[:2] != ("call", "dot") or len(dot[2]) != 2 or "dot" in program.functions:
        return None
    normal, ray = dot[2]
    if (normal[:2] != ("call", "normalize") or "normalize" in program.functions
            or ray[:2] != ("un", "-") or ray[2][0] != "id"):
        return None
    light = ray[2][1]
    global_ = program.globals.get(light)
    if (not global_ or fx_classify_global(global_, program) != ("direction", "light")
            or fx_resolve_type(global_.type, program) != ("f", (3,))
            or any(param.name == light for param in pixel.params)):
        return None
    result = statements[-1][1]
    if not result or result[:2] != ("ctor", "float4") or len(result[2]) != 2:
        return None
    band_ref = ("id", band)
    # The band must multiply the RGB output and have no other uses. This
    # leaves alpha, coverage and any other expressions independent of it.
    if band_ref not in _product_factors(result[2][0]):
        return None
    expressions = list(_walk(pixel.body))
    light_ref = ("id", light)
    if (expressions.count(band_ref) != 1 or expressions.count(light_ref) != 1
            or sum(node[:1] == ("return",) for node in expressions) != 1
            or light in fx_vs_globals(program, [analysis.shader_pass], stages=("vs",))):
        return None
    # Reject indirect dependencies on the replaced global, including helper
    # functions and global initializers, as well as other MMD light inputs.
    pending = [pixel.body, args, [param.default for param in pixel.params]]
    for name in referenced:
        g = program.globals.get(name)
        if not g or name == light:
            continue
        source = fx_classify_global(g, program)
        if source and (source[0] == "light_color"
                       or (source[0] in ("matrix", "direction", "position") and source[-1] == "light")):
            return None
        if g.init is not None:
            pending.append(g.init)
    seen = {pixel}
    while pending:
        body = pending.pop()
        for node in _walk(body):
            if body is not pixel.body and node == light_ref:
                return None
            if node[:1] == ("call",):
                for function in program.functions.get(node[1], ()):
                    if function not in seen:
                        seen.add(function)
                        pending.extend((function.body, [param.default for param in function.params]))
    return light


def light_inputs(B, world_shading):
    evaluation = B.new("ShaderNodeLightEvaluation")
    direction = shader_light_direction(B, evaluation.outputs["Direction"], world_shading)
    # FX DIRECTION describes the ray, in MMD axes. The PS negates it.
    ray = FxValue(("f", (3,)), [B.neg(lane) for lane in direction])
    return evaluation, ray


def accumulate(B, evaluation, rgb, alpha):
    info = B.new("ShaderNodeLightInfo")
    distance = MmeSock(evaluation.outputs["Distance"])
    mask = MmeSock(evaluation.outputs["Mask"])
    power = MmeSock(info.outputs["Power"])
    # Sun distance is 1. Local lights use inverse-square falloff and the
    # EEVEE cutoff/cone mask. The authored band supplies the angular term.
    weight = B.div(B.mul(power, mask), B.max(B.mul(distance, distance), 1e-6))
    tint = B.new("ShaderNodeSeparateColor")
    B.links.new(info.outputs["Color"], tint.inputs[0])
    color = B.new("ShaderNodeCombineColor")
    for socket, channel, tint_channel in zip(color.inputs, rgb, tint.outputs):
        B.feed(socket, B.mul(B.mul(channel, MmeSock(tint_channel)), weight))
    light = B.new("ShaderNodeLightAccumulation")
    B.links.new(color.outputs[0], light.inputs["Diffuse Light"])
    mix = B.new("ShaderNodeMixShader")
    B.feed(mix.inputs[0], alpha)
    B.links.new(B.new("ShaderNodeBsdfTransparent").outputs[0], mix.inputs[1])
    B.links.new(light.outputs[0], mix.inputs[2])
    return MmeSock(mix.outputs[0])


def sync_output(material, shader):
    tree = material.node_tree
    output = next((node for node in tree.nodes if node.get(SCENE_OUTPUT)), None)
    surface = shader.outputs.get(SCENE_SURFACE)
    if surface is not None and material.get(USE_SCENE_LIGHTING):
        if output is None:
            output = tree.nodes.new("ShaderNodeOutputMaterial")
            output.target = "EEVEE"
            output.label = "FX Scene Lighting"
            output.location = (290, -220)
            output[SCENE_OUTPUT] = True
        if not any(link.from_socket == surface for link in output.inputs["Surface"].links):
            tree.links.new(surface, output.inputs["Surface"])
    elif output is not None:
        tree.nodes.remove(output)
