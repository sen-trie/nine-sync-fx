"""Inspect the authored scripts for scene inputs and persistent render targets."""
from ...common.digest import file_digest
from ...fx.errors import FxUnsupported
from ...fx.loader import fx_parse_file
from ...fx.annotations import fx_annotation
from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_sampler_slot
from ...fx.techniques import fx_draw_kind, fx_named_passes, fx_pass_script, fx_script_commands, fx_technique_script


SCENE_RENDER_UNSUPPORTED = "This effect requires scene rendering, which is out of support for now."


def require_live_effect(path, *, program=None):
    if program is None:
        program = fx_parse_file(str(path))
    passes = [draw for technique in program.techniques for draw in technique.passes]
    if (any(scene_inputs(program)) or uses_history(program)
            or (passes and all(fx_draw_kind(draw, program) == "buffer" for draw in passes))):
        raise FxUnsupported(SCENE_RENDER_UNSUPPORTED)


def scene_inputs(program):
    def accepts_other_objects(target):
        rules = fx_annotation(target, "DefaultEffect", program, "")
        for rule in rules.split(";"):
            pattern, separator, effect = rule.partition("=")
            if not separator or pattern.strip().casefold() == "self":
                continue
            if effect.strip().casefold() != "hide":
                return True
            if pattern.strip() == "*":
                return False
        return True

    offscreen_targets = {g.name for g in program.globals.values()
                         if g.semantic == "OFFSCREENRENDERTARGET" and accepts_other_objects(g)}
    offscreen = False
    if offscreen_targets:
        samplers = {g.name for g in program.globals.values() if fx_sampler_slot(program, g) in offscreen_targets}
        offscreen = any(fx_vs_globals(program, tech.passes, stages=("vs", "ps")) & (samplers | offscreen_targets)
                        for tech in program.techniques)
    external = any(key == "scriptexternal" and value.casefold() == "color"
                   for tech in program.techniques
                   for script in (fx_technique_script(tech, program),
                                  *(fx_pass_script(draw, program) for draw in tech.passes))
                   for key, value in fx_script_commands(script))
    return offscreen, external


def uses_history(program):
    """Detect reads of internal color targets before that update initializes them."""
    # Stock Nuke2 initializes its smoke buffers in subset 0, then reads them in later subsets.
    if program.files and file_digest(program.files[0]) == "af3e1ae110af8981c2166bfd9b1d5c4d":
        return False
    scripts = (script for tech in program.techniques
               for script in (fx_technique_script(tech, program),
                              *(fx_pass_script(draw, program) for draw in tech.passes)))
    bound_targets = {value for script in scripts for key, value in fx_script_commands(script)
                     if key.startswith("rendercolortarget")}
    targets = {g.name for g in program.globals.values()
               if g.name in bound_targets and (g.semantic or "").startswith("RENDERCOLORTARGET")}
    if not targets:
        return False
    samplers = {g.name: target for g in program.globals.values()
                if (target := fx_sampler_slot(program, g)) in targets}
    for technique in program.techniques:
        passes = fx_named_passes(technique)
        bound = {}
        written = set()
        loops = []

        def scan(commands, draw=None):
            for key, value in commands:
                if key == "loopbycount":
                    loops.append((bound.copy(), written.copy()))
                elif key == "loopend" and loops:
                    # A controller can set the loop count to zero.
                    old_bound, old_written = loops.pop()
                    bound.clear()
                    bound.update(old_bound)
                    written.intersection_update(old_written)
                elif key.startswith("rendercolortarget"):
                    bound[key.removeprefix("rendercolortarget") or "0"] = value
                elif key == "clear" and value.casefold() == "color":
                    written.update(bound.values())
                elif key == "pass" and value in passes:
                    shader = passes[value]
                    script = fx_pass_script(shader, program)
                    if scan(fx_script_commands(script) if script is not None else (("draw", "geometry"),), shader):
                        return True
                elif key == "draw" and draw:
                    reads = fx_vs_globals(program, [draw], stages=("vs", "ps"))
                    if any(samplers.get(name, name) in targets - written for name in reads):
                        return True
                    if value.casefold() == "buffer":
                        written.update(bound.values())
            return False

        script = fx_technique_script(technique, program)
        commands = fx_script_commands(script) if script is not None else (("pass", name) for name in passes)
        if scan(commands):
            return True
    return False
