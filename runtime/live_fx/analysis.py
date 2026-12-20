"""Analyze supported FX destinations for an existing model."""

from dataclasses import dataclass
from copy import copy
from pathlib import Path

from ...common.digest import digest, file_digest
from ...fx.annotations import fx_annotation
from ...fx.entry import fx_entry, fx_norm_semantic
from ...fx.errors import FxUnsupported
from ...fx.loader import fx_parse_file, fx_parse_file_uncached
from ...fx.params import fx_vs_globals
from ...fx.program import FxPass
from ...fx.semantics import fx_classify_global, fx_is_render_target, fx_sampler_slot
from ...fx.techniques import (
    fx_pass_script,
    fx_pick_technique,
    fx_plan_draws,
    fx_technique_pass_type,
    fx_technique_script,
    fx_technique_subset,
    fx_subset_matches,
)

MATERIAL = "MODEL_MATERIAL"
DEFORM = "MESH_DEFORM"


@dataclass(frozen=True)
class Analysis:
    path: Path
    program: object
    signature: str
    technique: object
    shader_pass: object
    targets: tuple
    controller_refs: tuple
    local_position: str | None
    problems: tuple
    texture_writers: tuple = ()
    loops: tuple = ()
    camera_inputs: tuple = ()
    uses_light_object: bool = False
    omitted_outline: str | None = None
    neutral_visibility: tuple = ()
    outside_shadow: bool = False
    omitted_hair_passes: tuple = ()
    material_entry: object = None
    hidden_surface: bool = False
    paper_surface: bool = False
    depth_redraw: str | None = None
    optional_shadow: bool = False
    hair_shells: bool = False


def _paper_surface(program, draws, commands):
    """Identify the independent, textured front of a flattened paper model."""
    if commands != ["pass=drawpaneledge", "pass=drawmask", "pass=drawobject"] or len(draws) != 3:
        return False
    if any(d.kind != "geometry" or d.target or d.loops or fx_pass_script(d.fx_pass, program) for d in draws):
        return False
    off = ("num", 0., "b")
    for d, edge in zip(draws, (("num", 1., "b"), off)):
        layer = d.fx_pass
        if (layer.states != {"cullmode": "None"}
                or layer.vs != ("compile", "vs_3_0", ("call", "Panel_VS", [off, edge]))
                or layer.ps != ("compile", "ps_3_0", ("call", "Panel_PS", [("id", "use_toon"), off]))):
            return False
    front = draws[-1].fx_pass
    args = [("id", "use_texture"), ("id", "use_spheremap"), ("id", "use_toon"), off]
    return (not front.states and front.vs == ("compile", "vs_3_0", ("call", "Object_VS", args))
            and front.ps == ("compile", "ps_3_0", ("call", "Object_PS", args))
            and "flatten" in program.functions and "CalcModelProjPosition" in program.functions)


def _explicit_hide(program):
    """MME hide effects suppress all object and shadow draws, including self-shadow mode."""
    if program.functions or any(t.passes or {k.lower() for k in t.ann} != {"mmdpass"}
                                for t in program.techniques):
        return False
    roles = {fx_technique_pass_type(t, program) for t in program.techniques}
    if not {"object", "object_ss", "edge", "shadow"} <= roles <= {"object", "object_ss", "edge", "shadow", "zplot"}:
        return False
    # Some controllers reserve MMD's three standard samplers but never sample them.
    return all(g.type.lower() == "sampler" and not g.semantic and not g.init and not g.ann
               and (g.register or "").lower() in ("s0", "s1", "s2") for g in program.globals.values())


def _commands(script):
    return [part.strip().lower().replace(" ", "") for part in (script or "").split(";") if part.strip()]


_MODEL_STATES = {
    "alphatestenable": {"true", "1", "false", "0"},
    "alphablendenable": {"true", "1", "false", "0"},
    "cullmode": {"none", "1", "ccw", "3"}, "fillmode": {"solid", "3", "wireframe", "2", "point", "1"},
    "zenable": {"true", "1"}, "zwriteenable": {"true", "1"}, "zfunc": {"lessequal"},
    "srcblend": {"srcalpha"}, "destblend": {"invsrcalpha"}, "blendop": {"add"},
    "colorwriteenable": {"15", "0xf", "0x0000000f"},
    "srgbwriteenable": {"false", "0"},
    "stencilenable": {"false", "0"},
}
_STENCIL_FIELDS = {
    "stencilfunc", "stencilref", "stencilmask", "stencilwritemask",
    "stencilfail", "stencilzfail", "stencilpass",
}


def transparent_pass(states):
    return (str(states.get("zwriteenable", "true")).strip().lower() in ("false", "0")
            and str(states.get("alphablendenable", "true")).strip().lower() in ("true", "1"))


def writes_stencil_only(states):
    # An unconditional receiver tag affects later passes, never this surface.
    return (str(states.get("stencilenable", "")).lower() in ("true", "1")
            and str(states.get("stencilfunc", "")).lower() == "always"
            and str(states.get("stencilpass", "")).lower() == "replace"
            and str(states.get("stencilfail", "")).lower() == "keep"
            and str(states.get("stencilzfail", "")).lower() == "keep")


def strict_depth_test(states):
    return str(states.get("zfunc", "")).strip().lower() in ("less", "2")


def depth_disabled(states):
    return str(states.get("zenable", "")).strip().lower() in ("false", "0")


def _unsupported_model_states(states, *, standalone=False):
    # Some model variants explicitly disable stencil while retaining the
    # reference, masks and operations from a shared pass declaration.
    disabled = str(states.get("stencilenable", "")).strip().lower() in ("false", "0")
    write_only = standalone and writes_stencil_only(states)
    blended = transparent_pass(states)
    additive = blended and str(states.get("destblend", "")).strip().lower() == "one"
    return [key for key, value in states.items()
            if not (write_only and (key == "stencilenable" or key in _STENCIL_FIELDS))
            and not (standalone and key == "zenable" and depth_disabled(states))
            and not (standalone and key == "zfunc" and strict_depth_test(states))
            and not (disabled and key in _STENCIL_FIELDS)
            and not (blended and key == "zwriteenable")
            and not (additive and key in ("srcblend", "destblend") and str(value).strip().lower() == "one")
            and str(value).strip().lower() not in _MODEL_STATES.get(key, ())]


def _separate_outline(program, effect_pass):
    name = (effect_pass.name or "").lower()
    if name in ("edge", "drawedge", "outline", "drawoutline"):
        return True
    # Only separate screen-space rims fed by an external depth pass.
    # Ordinary material rim lighting stays part of the surface.
    if not name.endswith("screenrim"):
        return False
    return _target_rim(program, effect_pass)


def _target_rim(program, effect_pass):
    if _unsupported_model_states(effect_pass.states):
        return False
    required = {"alphablendenable": "true", "zwriteenable": "false",
                "srcblend": "one", "destblend": "one", "blendop": "add"}
    if any(str(effect_pass.states.get(k, "")).lower() != v for k, v in required.items()):
        return False
    reads = fx_vs_globals(program, [effect_pass], stages=("ps",))
    textures = (fx_sampler_slot(program, program.globals.get(key)) for key in reads)
    return any(fx_is_render_target(program.globals.get(name)) for name in textures if name)


def _hair_surface(program, draws):
    """Separate the projected face decal and screen-dependent hair rim."""
    names = tuple(draw.fx_pass.name for draw in draws)
    if names not in (("DrawObject", "DrawHairRim"), ("DrawHairFaceShadow", "DrawObject", "DrawHairRim")):
        return ()
    if any(draw.loops or draw.target or draw.kind != "geometry"
           or _commands(fx_pass_script(draw.fx_pass, program)) not in ([], ["draw=geometry"]) for draw in draws):
        return ()
    base, rim = (draw.fx_pass for draw in draws[-2:])
    if (str(base.states.get("alphablendenable")).lower() != "false"
            or str(base.states.get("zwriteenable")).lower() != "true"
            or not _target_rim(program, rim)):
        return ()
    if len(draws) == 3:
        states = draws[0].fx_pass.states
        # The decal tests a face tag and flips a separate stencil bit.
        # The hair surface must not depend on the resulting mask.
        required = {"stencilenable": "true", "stencilfunc": "equal", "stencilpass": "invert",
                    "zwriteenable": "false", "alphablendenable": "true",
                    "srcblend": "srcalpha", "destblend": "invsrcalpha"}
        if any(str(states.get(k)).lower() != v for k, v in required.items()):
            return ()
        if not writes_stencil_only(base.states):
            return ()
    return names[:-2] + names[-1:]


def _material_visibility(program, draws):
    # NCHL's two single-channel visibility masks multiply the surface lighting.
    # Only the unshadowed object material can use their identity value.
    if len(draws) != 1 or draws[0].target or draws[0].kind != "geometry" or draws[0].loops:
        return ()
    shader = draws[0].fx_pass
    ps, _ = fx_entry(program, shader.ps)
    if not ps or ps.name != "BufferShadow_PS":
        return ()
    pixel = fx_vs_globals(program, [shader], stages=("ps",))
    vertex = fx_vs_globals(program, [shader], stages=("vs",))
    masks = {"ScreenShadowMapProcessedSamp": "ScreenShadowMapProcessed", "SSAOSamp": "SSAO_Tex3"}
    for name, target in masks.items():
        texture = program.globals.get(target)
        if (name not in pixel or name in vertex or target in vertex
                or fx_sampler_slot(program, program.globals.get(name)) != target
                or not texture or texture.type.lower() != "texture2d"
                or texture.semantic != "RENDERCOLORTARGET" or "shared" not in texture.quals
                or fx_annotation(texture, "Format", program) != "D3DFMT_R16F"):
            return ()
    return tuple(masks.items())


def _standalone_object_ss(program, draws, visibility, outside_shadow, optional_shadow=False):
    """Some authors label ordinary materials object_ss without using a shadow map."""
    if len(draws) != 1 or draws[0].kind != "geometry" or draws[0].target or draws[0].loops:
        return False
    used = fx_vs_globals(program, [draws[0].fx_pass], stages=("vs", "ps"))
    for key in used & program.globals.keys():
        g = program.globals[key]
        source = fx_classify_global(g, program)
        if (key == "use_selfshadow" or fx_is_render_target(g)
                # Some shaders write an unused light-space varying. Live consumers
                # are still rejected by the vertex interpolation compiler.
                or (not (visibility or outside_shadow) and source and source[0] == "matrix" and source[-1] == "light")):
            return False
        if g.type.lower().startswith("sampler"):
            if any(key == name for name, _ in visibility):
                continue
            texture = program.globals.get(fx_sampler_slot(program, g))
            if outside_shadow and texture and texture.semantic == "RENDERCOLORTARGET":
                from .unshadowed import guarded_light_sample
                if guarded_light_sample(program, draws[0].fx_pass, key, texture):
                    continue
            if (optional_shadow and key == "HgShadow_ViewportMapSamp" and texture
                    and texture.name == "HgShadow_ViewportMap2" and "shared" in texture.quals
                    and texture.semantic == "RENDERCOLORTARGET"):
                # The authored validity guard skips this sample without HgShadow.
                # Active reads still go through the compiler's target checks.
                continue
            if texture is None or texture.semantic not in (
                    None, "", "TEXTURE", "MATERIALTEXTURE", "MATERIALSPHEREMAP", "MATERIALTOONTEXTURE"):
                return False
    return True


def _camera_surface(program, basic, subset, flags):
    """Use MMD's camera-mode pass only when its surface can run without a shadow map."""
    from ...fx.params import fx_pass_reads
    from ...fx.textures import fx_find_file, fx_resource_name
    from .unshadowed import outside_shadow_map

    def simple(t):
        return (len(t.passes) == 1 and not t.passes[0].states
                and not fx_technique_script(t, program) and not fx_pass_script(t.passes[0], program))

    if fx_technique_pass_type(basic, program) != "object" or not simple(basic):
        return basic
    candidate = next((t for t in program.techniques if fx_technique_pass_type(t, program) == "object_ss"
                      and fx_subset_matches(fx_technique_subset(t, program), subset)
                      and all(fx_annotation(t, k, program, v) == v for k, v in flags.items())), None)
    if not candidate or not simple(candidate) or not candidate.passes[0].ps:
        return basic
    shader = candidate.passes[0]
    surface = outside_shadow_map(program, shader)
    selected = copy(surface)
    selected.techniques = [candidate]
    draws = [d for d in fx_plan_draws(selected, subset + 1) if d.subset == subset]
    if not _standalone_object_ss(surface, draws, (), surface is not program):
        return basic
    maps = [fx_resource_name(surface.globals[k], surface) for k in fx_pass_reads(surface, shader)
            if surface.globals[k].type.lower().startswith("texture")]
    return candidate if all(fx_find_file(program.folder, name) for name in maps if name) else basic


def analyze(path, subset=0, material_flags=None, *, pass_type=None, pass_context=None, destination=None,
            mmd_camera=False):
    if destination not in (None, MATERIAL, DEFORM):
        raise FxUnsupported(f"Unsupported node destination: {destination!r}.")
    vertex_only = destination == DEFORM
    if pass_type not in (None, "object", "object_ss"):
        raise FxUnsupported(f"Unsupported existing-model pass selection: {pass_type!r}.")
    roles = (pass_type,) if pass_type else ("object", "object_ss")
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() != ".fx":
        raise FxUnsupported("Select an .fx source file.")
    program = fx_parse_file(str(path))
    files = tuple((name, file_digest(name)) for name in program.files)
    signature = digest(files)
    # The shared loader uses file stamps. Also check bytes before reusing an FX conversion.
    if getattr(program, "_fx_source_signature", signature) != signature:
        program = fx_parse_file_uncached(str(path))
        signature = digest(tuple((name, file_digest(name)) for name in program.files))
    program._fx_source_signature = signature
    technique = fx_pick_technique(program, subset, pass_types=roles)
    if material_flags is not None:
        technique = next((candidate for role in roles for candidate in program.techniques
                          if fx_technique_pass_type(candidate, program) == role
                          and fx_subset_matches(fx_technique_subset(candidate, program), subset)
                          and all(fx_annotation(candidate, name, program, value) == value
                                  for name, value in material_flags.items())), None)
    if technique and not pass_context and not vertex_only and _explicit_hide(program):
        # Keep empty raster defaults for the material wrapper and its template key.
        return Analysis(path, program, signature, technique, FxPass("Hide", {}), (MATERIAL,), (), None, (),
                        hidden_surface=True)
    shader_pass = None
    omitted_outline = None
    redraw = None
    optional_shadow = False
    hair_shells = False
    omitted_hair_passes = ()
    entry = None
    paper = False
    visibility = ()
    outside_shadow = False
    writers, loops = [], ()
    targets, problems = [], []
    if path.with_suffix(".x").is_file() and any(draw.kind == "geometry" for draw in fx_plan_draws(program, subset + 1)):
        targets.append("ACCESSORY")
    if technique is None:
        problems.append(f"No object technique for subset {subset}.")
    else:
        if (not pass_type and not pass_context and not vertex_only and not technique.passes
                and not fx_technique_script(technique, program)
                and fx_technique_pass_type(technique, program) == "object"):
            from .toon_surface import optional_shadow_surface
            candidate = fx_pick_technique(program, subset, pass_types=("object_ss",))
            if candidate and (material_flags is None or all(
                    fx_annotation(candidate, k, program, v) == v for k, v in material_flags.items())):
                omitted_outline = optional_shadow_surface(program, candidate)
                if omitted_outline:
                    technique = candidate
                    optional_shadow = True
        if mmd_camera and not pass_type and not pass_context and not vertex_only:
            technique = _camera_surface(program, technique, subset, material_flags or {})
        selected_role = fx_technique_pass_type(technique, program)
        selected = copy(program)
        selected.techniques = [technique]
        draws = [draw for draw in fx_plan_draws(selected, subset + 1) if draw.subset == subset]
        if optional_shadow:
            draws = draws[:1]
        commands = _commands(fx_technique_script(technique, program))
        if (not pass_context and not vertex_only and not pass_type and selected_role == "object_ss"
                and len(draws) == 4):
            from .hair_shells import combine
            merged = combine(program, draws, commands)
            if merged:
                hair_shells = True
                program = merged
                draws = draws[:1]
                commands = ["pass=drawobject"]
        if selected_role == "object_ss" and roles != ("object_ss",):
            if not pass_context and not vertex_only:
                visibility = _material_visibility(program, draws)
                if not visibility and len(draws) == 1 and draws[0].kind == "geometry" and not draws[0].target:
                    from .unshadowed import outside_shadow_map
                    surface_program = outside_shadow_map(program, draws[0].fx_pass)
                    outside_shadow = surface_program is not program
                    program = surface_program
            if ((hair_shells and not outside_shadow)
                    or not _standalone_object_ss(program, draws, visibility, outside_shadow, optional_shadow)):
                problems.append("object_ss requires an unverified self-shadow profile.")
        screen = bool(pass_context and pass_context.screen)
        if (not pass_context and not vertex_only and selected_role in ("object", "object_ss") and len(draws) == 1
                and "rendercolortarget2=pppmaterialmaprt" in commands):
            from .ikpolish_material import material_entry
            entry = material_entry(program, draws[0], commands)
            if entry:
                commands = ["pass=drawobject"]
        elif not pass_context and selected_role == "object" and _paper_surface(program, draws, commands):
            paper = True
            draws = draws[-1:]
            commands = ["pass=drawobject"]
        elif not pass_context and not vertex_only and selected_role == "object" and len(draws) == 3:
            from .sdpbr_material import material_entry
            from .toon_surface import redraw_surface
            entry = material_entry(program, draws, commands)
            if entry:
                draw = copy(draws[1])
                draw.target = ""
                draws = [draw]
                commands = ["pass=drawgbuffer1"]
            elif not commands and (surface_info := redraw_surface(program, draws)):
                program, omitted_outline, redraw = surface_info
                draws = draws[:1]
        elif (not pass_context and not vertex_only and selected_role == "object"
              and (len(draws) == 2 or (len(draws) == 1 and draws[0].target == "Gbuffer5RT"))):
            from .ray_material import material_entry
            entry = material_entry(program, draws, commands)
            if entry:
                draw = copy(draws[0])
                if len(draws) == 2 and draw.target:
                    # Crystal's first draw supplies only the disabled back-face
                    # contribution. Track dependencies of the surviving shader.
                    draw = copy(draws[1])
                    program = copy(program)
                    program.functions = {**program.functions, entry.name: [entry]}
                    commands = ["pass=drawalphaobject"]
                else:
                    commands = ["pass=drawobject"]
                draw.target = ""
                draws = [draw]
        surface = [draw for draw in draws if draw.kind == ("buffer" if screen else "geometry") and not draw.target]
        if not pass_context and not vertex_only and len(draws) == len(surface):
            omitted_hair_passes = _hair_surface(program, draws)
            if omitted_hair_passes:
                draws = surface = surface[-2:-1]
        # A trailing inverted hull is independent of the model surface. Keep
        # screen passes, masked compositing and additional lighting draws strict.
        if (not pass_context and len(draws) == len(surface) == 2
                and not any(draw.loops for draw in draws)
                and _separate_outline(program, surface[1].fx_pass)
                and _commands(fx_pass_script(surface[1].fx_pass, program)) in ([], ["draw=geometry"])
                and not any(key.startswith("stencil") for key in surface[1].fx_pass.states)):
            omitted_outline = surface[1].fx_pass.name
            draws = surface = surface[:1]
        if len(surface) != 1 or any(draw.loops for draw in draws if draw.kind != "geometry" or draw.target):
            problems.append("Existing-model conversion requires one object draw; buffer/target instance loops need renderer integration.")
        else:
            shader_pass = surface[0].fx_pass
            loops = tuple(surface[0].loops)
            if hair_shells:
                loops = (("INTPH", 1, "Hair_Layer_Multiplication"),)
            writers = [(draw.target, draw.fx_pass) for draw in draws
                       if draw.kind == "buffer" and draw.target and draw.order < surface[0].order]
            if any(draw.order > surface[0].order or (draw.kind == "buffer" and not draw.target and draw != surface[0])
                   for draw in draws):
                problems.append("Live FX cannot apply additional screen draws.")
        supported = ("pass=", "rendercolortarget0=", "rendercolortarget=", "renderdepthstenciltarget=",
                     "clearsetcolor=", "clearsetdepth=", "clear=", "loopbycount=", "loopgetindex=", "loopindex=", "loopend=")
        if any(not cmd.startswith(supported) for cmd in commands):
            problems.append("Unsupported technique script: " + ", ".join(commands))
        # The shared draw planner does not model clears. Only pre-write clears are safe
        # when replacing full-screen render targets with shader functions.
        target, written = "", set()
        pass_names = {p.name.lower() for p in technique.passes}
        for command in commands:
            key, _, value = command.partition("=")
            if key in ("rendercolortarget", "rendercolortarget0"):
                target = value
            elif key == "pass":
                if value not in pass_names:
                    problems.append("Technique script references an unknown pass: " + value)
                if target:
                    written.add(target)
            elif key == "clear" and value == "color" and target in written:
                problems.append("Clearing a written render target requires temporal pass evaluation.")
        if any(draw.kind == "geometry" and draw.target for draw in draws):
            problems.append("Live FX cannot read targets rendered from scene geometry.")
        prior_targets = set()
        for name, writer in writers:
            reads = fx_vs_globals(program, [writer], stages=("vs", "ps"))
            unavailable = {g.name for g in program.globals.values()
                           if fx_is_render_target(g) and g.name in reads} - prior_targets
            if unavailable:
                problems.append("Buffer pass needs prior render targets: " + ", ".join(sorted(unavailable)))
            prior_targets.add(name)
        if len(writers) != len({name for name, _writer in writers}):
            problems.append("Repeated render-target writes require temporal pass evaluation.")
        for _name, writer in writers:
            if _commands(fx_pass_script(writer, program)) != ["draw=buffer"]:
                problems.append(f"Buffer pass {writer.name} has an unsupported pass script.")
            if any(key not in ("alphablendenable", "alphatestenable", "zenable", "zwriteenable")
                   or str(value).strip().lower() not in ("false", "0")
                   for key, value in writer.states.items()):
                problems.append(f"Buffer pass {writer.name} has raster state that requires a rendered target.")
        if shader_pass:
            commands = _commands(fx_pass_script(shader_pass, program))
            if commands and commands != ["draw=buffer" if screen else "draw=geometry"]:
                problems.append("Unsupported pass script: " + ", ".join(commands))
            screen_states = {"zenable": {"false", "0"}, "zwriteenable": {"false", "0"},
                             "alphablendenable": {"false", "0"}, "srcblend": {"one"}, "destblend": {"zero"}}
            if screen and any(str(shader_pass.states.get(key, "")).strip().lower() not in ("false", "0")
                              for key in ("zenable", "zwriteenable", "alphablendenable")):
                problems.append("The fullscreen subset requires explicit disabled depth test/write and blending.")
            if not vertex_only:
                unsupported = ([key for key, value in shader_pass.states.items()
                                if str(value).strip().lower() not in screen_states.get(key, ())]
                               if screen else _unsupported_model_states(
                                   shader_pass.states, standalone=pass_context is None and len(draws) == 1))
                if unsupported:
                    problems.append("Unsupported pass states: " + ", ".join(sorted(unsupported)))
    selected_passes = [shader_pass] if shader_pass else []
    stages = ("vs",) if vertex_only else ("vs", "ps")
    used = fx_vs_globals(program, selected_passes, stages=stages,
                         global_names=(item[2] for item in loops) if vertex_only else ())
    if vertex_only:
        # Explicit deformation skips pixel rendering. Resolve indirect reads
        # through sampler bindings, including the instance count expression.
        used.update({fx_sampler_slot(program, program.globals.get(name)) for name in used})
    targets_read = {g.name for g in program.globals.values() if fx_is_render_target(g) and g.name in used}
    unknown_targets = targets_read - {name for name, _writer in writers} - set(pass_context.images if pass_context else ())
    if unknown_targets:
        targets.append("SCREEN")
        problems.append("Screen/render-target dependencies: " + ", ".join(sorted(unknown_targets)))
    if not shader_pass and any("draw=buffer" in _commands(fx_pass_script(p, program))
                               for tech in program.techniques for p in tech.passes):
        targets.append("SCREEN")
        problems.append("Screen/render-target dependencies require an object draw destination.")
    if any(fx_annotation(g, "ScriptExternal", program) is not None
           or "scriptexternal" in str(fx_annotation(g, "Script", program, "")).lower()
           for g in program.globals.values()):
        problems.append("ScriptExternal is unavailable for live FX.")
    refs = []
    passes = ([writer for _name, writer in writers] + [shader_pass] if shader_pass
              else [p for tech in program.techniques for p in tech.passes])
    names = fx_vs_globals(program, passes, stages=stages, global_names=(item[2] for item in loops))
    camera_inputs = set()
    uses_light_object = False
    for g in program.globals.values():
        if g.name not in names:
            continue
        source = fx_classify_global(g, program)
        if not source:
            continue
        if source[0] == "control":
            refs.append((g.name, source[1], source[2], g.type))
        elif source == ("position", "camera"):
            camera_inputs.add("POSITION")
        elif source == ("direction", "camera"):
            camera_inputs.add("DIRECTION")
        elif (source[0] == "matrix" and source[-1] == "camera"
              and source[1] in ("VIEW", "WORLDVIEW", "WORLDVIEWPROJECTION", "VIEWPROJECTION", "PROJECTION")):
            camera_inputs.add("VIEW" if source[1] == "WORLDVIEW" else source[1])
        elif source[0] == "matrix" and source[1] == "VIEW" and source[-1] == "light":
            uses_light_object = True
        elif source == ("direction", "light") or (source[0] == "light_color" and source[1] != "DIFFUSE"):
            uses_light_object = True
    if refs:
        targets.append("CONTROLLER")
    local_position = None
    if technique and shader_pass and not problems:
        vs, _ = fx_entry(program, shader_pass.vs)
        ps, _ = fx_entry(program, shader_pass.ps)
        if ps and not vertex_only:
            targets.append(MATERIAL)
        local = fx_annotation(technique, "NineSyncLocalPosition", program)
        if vs and fx_technique_subset(technique, program) is None:
            local_position = fx_norm_semantic(local) if isinstance(local, str) else None
            targets.append(DEFORM)
    return Analysis(path, program, signature, technique, shader_pass, tuple(targets), tuple(refs),
                    local_position, tuple(problems), tuple(writers), loops, tuple(sorted(camera_inputs)),
                    uses_light_object, omitted_outline, visibility, outside_shadow, omitted_hair_passes, entry,
                    paper_surface=paper, depth_redraw=redraw, optional_shadow=optional_shadow, hair_shells=hair_shells)
