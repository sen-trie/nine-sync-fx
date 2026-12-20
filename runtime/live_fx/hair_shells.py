"""Collapse three normal-offset hair draws and the base into a single instance stream."""

from copy import copy

from ...fx.entry import fx_entry
from .unshadowed import _expressions


def _scale(count, index):
    zero, one = ("num", 0, "i"), ("num", 1, "i")
    # Index zero is the base. LoopGetIndex is AFTER the draw in each
    # loop, so the draw sees the preceding iteration's index, initially 0.
    slot = ("bin", "-", index, one)
    previous = ("bin", "%", ("bin", "-", slot, one), ("call", "max", [count, one]))
    previous = ("tern", ("bin", "<=", slot, zero), zero, previous)
    height = ("bin", "+", ("bin", "-", count, previous), one)
    fraction = ("tern", ("bin", "<", slot, count), ("num", 1., "f"),
                ("tern", ("bin", "<", slot, ("bin", "+", count, count)),
                 ("num", .5, "f"), ("num", .25, "f")))
    return ("tern", ("bin", "==", index, zero), ("num", 0., "f"), ("bin", "*", height, fraction))


def combine(program, draws, commands):
    expected = ["pass=drawobject"]
    for suffix in ("i", "ii", "iii"):
        expected.extend(("loopbycount=hair_layer_multiplication", "pass=hairp" + suffix,
                         "loopgetindex=intph", "loopend="))
    if commands != expected or len(draws) != 4 or any(
            d.target or d.kind != "geometry" or d.fx_pass.ann for d in draws):
        return None
    count, index = ("id", "Hair_Layer_Multiplication"), ("id", "INTPH")
    if any(key not in program.globals or program.globals[key].type != "int"
           or program.globals[key].array is not None for key in (count[1], index[1])):
        return None
    if program.globals[index[1]].init is not None or count[1] not in program.params:
        return None
    base = draws[0].fx_pass
    blend = {"srcblend": "SrcAlpha", "destblend": "INVSrcAlpha"}
    if (base.states != blend or draws[0].loops
            or base.vs != ("compile", "vs_3_0", ("call", "BufferShadow_VS", []))
            or base.ps != ("compile", "ps_3_0", ("call", "BufferShadow_PS", []))):
        return None
    vs, _ = fx_entry(program, base.vs)
    ps, _ = fx_entry(program, base.ps)
    if (not vs or not ps or not vs.body or not ps.body
            or len(vs.params) != 1 or vs.params[0].name != "IN" or len(ps.params) != 1):
        return None
    body = vs.body[1]
    normal = ("call", "normalize", [("member", ("id", "IN"), "Normal")])
    offset = ("bin", "*", normal, ("id", "Hair_Height"))
    xyz = ("member", ("member", ("id", "IN"), "Pos"), "xyz")
    arg = ("bin", "+", ("bin", "-", count, index), ("num", 1., "i"))
    for draw, suffix, scale in zip(draws[1:], ("II", "III", "IIII"), (1., .5, .25)):
        layer = draw.fx_pass
        if (layer.states != dict(blend, zwriteenable="FALSE")
                or layer.vs != ("compile", "vs_3_0", ("call", "BufferShadow_VS" + suffix, [arg]))
                or layer.ps != ("compile", "ps_3_0", ("call", "BufferShadow_PSII", []))):
            return None
        vertex, _ = fx_entry(program, layer.vs)
        delta = ("bin", "*", offset, ("id", "HairMath"))
        if scale != 1.:
            delta = ("bin", "*", delta, ("ctor", "float", [("num", scale, "f")]))
        move = ("expr", ("assign", "+=", xyz, delta))
        if (not vertex or vertex.ret != vs.ret or not vertex.body
                or [(p.name, p.type) for p in vertex.params] != [("IN", vs.params[0].type), ("HairMath", "int")]
                or vertex.body[1] != body[:3] + [move] + body[3:]):
            return None
    shell, _ = fx_entry(program, draws[1].fx_pass.ps)
    if (not shell or not shell.body or shell.ret != ps.ret or len(shell.params) != 1
            or shell.params[0].type != ps.params[0].type or shell.params[0].name != ps.params[0].name):
        return None
    main, hair = ps.body[1], shell.body[1]
    # Both shaders share lighting and the complete shadow-map test. Only
    # their final alpha calculations differ before that test.
    if (len(main) < 8 or len(hair) < 9 or main[:-8] != hair[:-9] or main[-5:] != hair[-5:]
            or main[-8][:2] != ("if", ("id", "ART_Valid"))
            or ("id", "Alpha_Mask_L_Sampler") not in _expressions(hair[-9:-5])
            or index in _expressions([body, main, hair])):
        return None
    surface = copy(program)
    surface.functions = program.functions.copy()
    move = ("expr", ("assign", "+=", xyz, ("bin", "*", offset, _scale(count, index))))
    alpha = ("if", ("bin", "==", index, ("num", 0., "i")),
             ("block", main[-8:-5]), ("block", hair[-9:-5]))
    for f, statements in ((vs, body[:3] + [move] + body[3:]), (ps, main[:-8] + [alpha] + main[-5:])):
        replacement = copy(f)
        replacement.body = ("block", statements)
        surface.functions[f.name] = [replacement if item is f else item for item in program.functions[f.name]]
    return surface
