"""Select a surface shader's authored outside-shadow-map return path."""

from copy import copy

from ...fx.entry import fx_entry
from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_classify_global


def hg_shadow_mask(program, function):
    valid = program.globals.get("HgShadow_Valid")
    if (not valid or valid.type != "bool"
            or fx_classify_global(valid, program) != ("control", "HgShadow.x", "")):
        return False
    # Recognize comp = 1 - tex2Dlod(...).r. Other shadow encodings need
    # their real target and must not receive a guessed depth or visibility.
    for statement in function.body[1]:
        if not statement or statement[:2] != ("decl", "float"):
            continue
        for _, _, expr in statement[2]:
            if expr and expr[:3] == ("bin", "-", ("num", 1., "f")):
                channel = expr[3]
                if (channel[0] == "member" and channel[2] == "r" and channel[1][:2] == ("call", "tex2Dlod")
                        and channel[1][2][0] == ("id", "HgShadow_ViewportMapSamp")):
                    return True
    return False


def _expressions(node):
    if isinstance(node, (tuple, list)):
        yield node
        for child in node:
            yield from _expressions(child)


def guarded_light_sample(program, shader, sampler, texture):
    """Allow optional lighting only when every direct read is behind its presence test."""
    if not texture or texture.semantic != "RENDERCOLORTARGET":
        return False
    if texture.name in {"IBLRT", "SpecularRT", "IrradianceRT"}:
        flag, owner = "IBLRT_Valid", "IBL.x"
    elif texture.name == "PointLight":
        flag, owner = "PLRT_Valid", "PointLight.x"
    elif texture.name == "AlphaMaskRT":
        flag, owner = "ART_Valid", "AlphaRT.x"
    else:
        return False
    valid = program.globals.get(flag)
    if not valid or valid.type != "bool" or fx_classify_global(valid, program) != ("control", owner, ""):
        return False
    ps, _ = fx_entry(program, shader.ps)
    sample = ("id", sampler)
    found = False
    for statement in ps.body[1]:
        if sample not in _expressions(statement):
            continue
        if flag == "ART_Valid":
            # Only the base hair surface can query the optional alpha pass.
            if (statement[:2] != ("if", ("bin", "==", ("id", "INTPH"), ("num", 0., "i")))
                    or statement[2][0] != "block" or not statement[2][1]
                    or sample in _expressions(statement[2][1][1:]) or sample in _expressions(statement[3])):
                return False
            statement = statement[2][1][0]
        if statement[:2] != ("if", ("id", flag)) or sample in _expressions(statement[3]):
            return False
        found = True
    return found


def outside_shadow_map(program, shader):
    vs, _ = fx_entry(program, shader.vs)
    ps, _ = fx_entry(program, shader.ps)
    if (not vs or not ps or not vs.params or not ps.params or not vs.body or not ps.body
            or vs.body[0] != "block" or ps.body[0] != "block" or not vs.body[1] or len(ps.body[1]) < 5):
        return program
    # Match the final divide, viewport mapping and out-of-bounds test as
    # one unit. A clamp test alone could just as easily be a decal mask.
    divide, declaration, x, y, branch = ps.body[1][-5:]
    if (not branch or branch[0] != "if" or not branch[3] or not declaration or declaration[:2] != ("decl", "float2")
            or len(declaration[2]) != 1 or declaration[2][0][1:] != (None, None)):
        return program
    uv = ("id", declaration[2][0][0])
    if branch[1] != ("call", "any", [("bin", "!=", ("call", "saturate", [uv]), uv)]):
        return program
    if not divide or divide[0] != "expr" or divide[1][:2] != ("assign", "/="):
        return program
    clip = divide[1][2]
    if (clip[:2] != ("member", ("id", ps.params[0].name))
            or divide[1][3] != ("member", clip, "w")):
        return program
    for statement, axis, op in ((x, "x", "+"), (y, "y", "-")):
        ndc = ("bin", op, ("num", 1., "f"), ("member", clip, axis))
        mapped = ("bin", "*", ndc, ("num", .5, "f"))
        if statement != ("expr", ("assign", "=", ("member", uv, axis), mapped)):
            return program
    outside, inside = branch[2:]
    if not outside or outside[0] != "block" or not outside[1] or outside[1][-1][0] != "return":
        return program
    # Require a depth comparison against the native s0 shadow sampler.
    depth = ("member", clip, "z")
    used = fx_vs_globals(program, [shader], stages=("ps",))
    samplers = [g.name for g in program.globals.values() if g.name in used and g.type.lower().startswith("sampler")
                and g.init is None and (g.register or "").lower() == "s0"]
    if len(samplers) != 1:
        return program
    center = ("bin", "+", uv, ("ctor", "float2", [("num", 0., "i"), ("num", 0., "i")]))
    comparisons = [("bin", "-", depth, ("member", ("call", "tex2D", [("id", samplers[0]), coord]), "r"))
                   for coord in (uv, center)]
    if not any(expr in comparisons for expr in _expressions(inside)):
        return program
    statements = ps.body[1][:-5] + [outside]
    if clip in _expressions(statements):
        return program
    # Verify the varying comes from the light projection. Leave the VS
    # unchanged so the compiler still checks any other consumers.
    matrices = [g.name for g in program.globals.values()
                if fx_classify_global(g, program) == ("matrix", "WORLDVIEWPROJECTION", "", "light")]
    if len(matrices) != 1 or vs.ret != ps.params[0].type:
        return program
    end = vs.body[1][-1]
    if not end or end[0] != "return" or not end[1] or end[1][0] != "id":
        return program
    position = ("id", vs.params[0].name)
    layout = program.structs.get(vs.params[0].type)
    if layout:
        fields = [name for name, ty, semantic, array in layout.members
                  if ty == "float4" and semantic in ("POSITION", "POSITION0") and array is None]
        if len(fields) != 1:
            return program
        position = ("member", position, fields[0])
    mul = ("call", "mul", [position, ("id", matrices[0])])
    varying = ("member", end[1], clip[2])
    if (("expr", ("assign", "=", varying, mul)) not in vs.body[1]
            or sum(node == varying for node in _expressions(vs.body)) != 1):
        return program
    # Never mutate the parsed program shared with explicit pass requests.
    surface = copy(program)
    surface.functions = program.functions.copy()
    replacement = copy(ps)
    replacement.body = ("block", statements)
    surface.functions[ps.name] = [replacement if f is ps else f for f in program.functions[ps.name]]
    if samplers[0] in fx_vs_globals(surface, [shader], stages=("vs", "ps")):
        return program
    return surface
