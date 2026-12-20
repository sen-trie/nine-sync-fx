"""Identify model colors shared by an ordinary draw and a depth-free redraw."""

from copy import copy

from ...fx.entry import fx_entry
from ...fx.techniques import fx_pass_script, fx_technique_script
from .unshadowed import _expressions


def _plain(program, passes):
    return all(not fx_pass_script(p, program) and not p.ann for p in passes)


def _model(layer, enabled):
    return (layer.vs == ("compile", "vs_3_0", ("call", "vs_model", []))
            and layer.ps == ("compile", "ps_3_0", ("call", "ps_model", [("num", enabled, "b")])))


def _edge(layer, name):
    return (layer.states == {"cullmode": "cw"}
            and layer.vs == ("compile", "vs_3_0", ("call", name, []))
            and layer.ps == ("compile", "ps_3_0", ("call", "ps_edge", [])))


def optional_shadow_surface(program, technique):
    """Recognize the two-sided model with an explicit unshadowed lighting default."""
    if (not technique or len(technique.passes) != 2 or fx_technique_script(technique, program)
            or not _plain(program, technique.passes)):
        return None
    main, edge = technique.passes
    if (main.states != {"cullmode": "NONE"} or not _model(main, False) or not _edge(edge, "vs_edge")):
        return None
    ps, _ = fx_entry(program, main.ps)
    if not ps or not ps.body or len(ps.body[1]) < 2:
        return None
    init, guard = ps.body[1][:2]
    rate = ("call", "HgShadow_GetSelfShadowRate", [("member", ("id", "i"), "ppos")])
    if (init != ("decl", "float", [("comp", None, ("num", 1., "f"))], set())
            or guard != ("if", ("id", "HgShadow_Valid"),
                         ("block", [("expr", ("assign", "=", ("id", "comp"), rate))]), None)):
        return None
    return edge.name


def redraw_surface(program, draws):
    if len(draws) != 3 or any(d.kind != "geometry" or d.target or d.loops for d in draws):
        return None
    layers = [d.fx_pass for d in draws]
    if not _plain(program, layers):
        return None
    main, second, third = layers
    if main.states:
        return None
    ps, _ = fx_entry(program, main.ps)
    if not ps or not ps.body or not ps.body[1]:
        return None
    statements = ps.body[1]
    if (_model(main, False) and _model(second, True) and _edge(third, "edge_model")
            and second.states == {"zenable": "false", "cullmode": "ccw"}):
        # Only the second pass masks fragments. The first already covers both sets.
        flag = ("id", "Stencil_enable")
        z = ("member", ("member", ("id", "i"), "vertex"), "z")
        guard = ("if", ("bin", "&&", flag, ("bin", "<", z, ("num", 1., "i"))), ("discard",), None)
        if guard in statements and sum(n == flag for n in _expressions(statements)) == 1:
            return program, third.name, second.name
    if (main.vs != ("compile", "vs_3_0", ("call", "Basic_VS", [])) or third.vs != main.vs
            or main.ps != ("compile", "ps_3_0", ("call", "Basic_PS", [("num", 1., "b")]))
            or third.ps != ("compile", "ps_3_0", ("call", "Basic_PS", [("num", 0., "b")]))
            or third.states != {"zenable": "false"} or second.states != {"cullmode": "CW"}
            or second.vs != ("compile", "vs_3_0", ("call", "Edge_VS", []))
            or second.ps != ("compile", "ps_3_0", ("call", "Edge_PS", []))):
        return None

    def mask(value):
        blue = ("member", ("member", ("id", "IN"), "VColor"), "b")
        return ("block", [("if", ("bin", "==", blue, ("num", value, "i")), ("block", [("discard",)]), None)])

    # The two passes discard opposite vertex-color masks. Evaluate the shared
    # shading body once for their union without modifying the cached shader.
    flag = ("id", "Z_Enable")
    if (statements[0] != ("if", ("un", "!", flag), mask(0), mask(1))
            or any(n == flag for n in _expressions(statements[1:]))):
        return None
    surface = copy(program)
    surface.functions = program.functions.copy()
    replacement = copy(ps)
    replacement.body = ("block", statements[1:])
    surface.functions[ps.name] = [replacement if f is ps else f for f in program.functions[ps.name]]
    return surface, second.name, third.name
