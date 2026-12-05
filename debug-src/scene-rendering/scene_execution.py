"""Explicit scene FX execution with owner-scoped DefaultEffect offscreen passes."""
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from functools import partial
from math import isfinite
from pathlib import Path

import numpy as np

from ...accessories.materials import X_MATERIAL
from ...fx.annotations import fx_annotation
from ...fx.errors import FxUnsupported
from ...common.digest import file_digest
from ...fx.loader import fx_parse_file,fx_parse_file_uncached
from ...fx.techniques import fx_pass_script,fx_script_commands,fx_technique_pass_type,fx_technique_script
from ...fx.textures import FxImage, fx_resource_name, native_anisotropy_enabled
from .blender_raster import snapshot_geometry,make_state,make_self_shadow_camera,mmd_outline_scale,texture_loader
from .compiler import is_mmd_material
from .diagnostics import active_capture
from .native_capture import (MATERIAL_CAPTURE, MATERIAL_LIGHTING, drop_shadow_profile, material_capture,
                             material_lighting, nuke_smoke_profile, puni_engine_profile)
from .raster import ColorTarget,DepthTarget,RasterState
from .render_execution import FxRenderExecution


# Native ground shadow blending uses the 8-bit source color and alpha.
GROUND_STATE = RasterState(depth_func='LESS', blend=True, separate_alpha=True)
SCENE_COMPOSITE_STATE = RasterState(cull='NONE', blend=True, separate_alpha=True)
MODEL_STATE = RasterState(blend=True, separate_alpha=True, destination_alpha='ONE', alpha_op='MAX')
SELF_SHADOW_SIZE = 1024
SHARED_ATTACHMENTS = {'RENDERCOLORTARGET': 'targets', 'OFFSCREENRENDERTARGET': 'targets',
                      'RENDERDEPTHSTENCILTARGET': 'depths'}
ATTACHMENT_FIELDS = {'format', 'width', 'height', 'dimensions', 'viewportratio', 'miplevels', 'antialias'}
# Native MME on the reference D3D9 adapter allocates five-bit RGB for this request.
COLOR_FORMAT_FALLBACKS = {'R3G3B2': 'X1R5G5B5'}


def validate_elapsed_seconds(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise FxUnsupported('Elapsed time must be a finite, nonnegative number of seconds.') from error
    if not isfinite(seconds) or seconds < 0:
        raise FxUnsupported('Elapsed time must be a finite, nonnegative number of seconds.')
    return seconds


def scene_phase(program):
    if puni_engine_profile(program):
        # The consumer uses the positions the engine writes in the same scene update.
        return 'standard'
    for declaration in program.globals.values():
        if declaration.semantic != 'STANDARDSGLOBAL':
            continue
        kind = str(fx_annotation(declaration, 'ScriptClass', program, '')).casefold()
        order = str(fx_annotation(declaration, 'ScriptOrder', program, '')).casefold()
        if kind == 'scene' and order == 'preprocess':
            return 'preprocess'
        if kind in {'scene', 'sceneorobject'} and order == 'postprocess':
            return 'postprocess'
    return 'standard'


def _shared_attachments(program):
    for name, declaration in program.globals.items():
        kind = SHARED_ATTACHMENTS.get(declaration.semantic)
        if kind and 'shared' in declaration.quals:
            yield (name, declaration.type.casefold(), declaration.semantic), kind, declaration


def _declares_layout(declaration):
    return any(name.casefold() in ATTACHMENT_FIELDS for name in declaration.ann)


def _defines_shared_attachment(declaration):
    return _declares_layout(declaration) or (
        declaration.semantic == 'OFFSCREENRENDERTARGET'
        and any(name.casefold() == 'defaulteffect' for name in declaration.ann))


def _compatible_layout(declaration, local, shared):
    fields = {name.casefold() for name in declaration.ann}
    checks = [('width', 'width'), ('height', 'height'), ('dimensions', 'width'), ('dimensions', 'height'),
              ('viewportratio', 'width'), ('viewportratio', 'height')]
    if isinstance(local, ColorTarget):
        checks.extend((('format', 'format'), ('miplevels', 'mip_levels'), ('antialias', 'samples')))
    else:
        checks.extend((('format', 'bits'), ('format', 'has_stencil')))
    return all(getattr(local, prop) == getattr(shared, prop) for annotation, prop in checks if annotation in fields)


@dataclass(frozen=True)
class OffscreenAssignment:
    """An owner-specific mesh shader override, or a hidden mesh when fx is None."""
    target: str
    mesh: object
    fx: object = None


@dataclass(frozen=True)
class SceneMember:
    obj: object
    name: str
    fx: object = None
    owner: object = None
    main: bool = True
    bindings: object = None
    sampler_slots: object = None
    offscreen_assignments: tuple = ()

    @property
    def control(self):return self.owner if self.owner is not None else self.obj


def default_effect(program,declaration,member,owner):
    """Resolve the first matching native DefaultEffect rule, with explicit names."""
    text=fx_annotation(declaration,'DefaultEffect',program,'')
    for clause in text.split(';'):
        if not clause.strip():continue
        if '=' not in clause:raise FxUnsupported(f'Invalid DefaultEffect rule {clause!r}.')
        pattern,value=(part.strip() for part in clause.split('=',1))
        match=member.control==owner.control if pattern.lower()=='self' else fnmatchcase(member.name.casefold(),pattern.casefold())
        if not match:continue
        if value.casefold() == 'none':
            return MATERIAL_CAPTURE, clause.strip()
        if value.casefold() in ('hide', ''):
            return None, clause.strip()
        path=Path(value.replace('\\','/'))
        path=path if path.is_absolute() else Path(program.folder)/path
        if not path.is_file():raise FxUnsupported(f'DefaultEffect shader is missing: {path}.')
        return path.resolve(), clause.strip()
    if member.control != owner.control and drop_shadow_profile(program):
        return MATERIAL_CAPTURE, 'native material coverage'
    # The capture assignment and the main assignment are separate.
    return None, 'unassigned'


class FxSceneExecution:
    """One explicit render-update step, preserving effect resources between calls.

    The registry is the participating MMD scene, not every hidden diagnostic or
    Blender helper. Offscreen rules select its actual geometry and actual owner.
    A caller decides when a render update occurs; timeline replay/feedback policy
    is deliberately not inferred from frame numbers.
    """
    def __init__(self,scene,members,*,units=.08,light=None,reset_targets=False,ground_shadow_brightness=None,
                 self_shadow_mode=0,self_shadow_distance=8875,outline_width=0,outline_mode='PIXELS'):
        self.scene=scene;self.members=tuple(members);self.units=units;self.light=light
        self._capture, self._capture_pixels = active_capture.get() or (None, ())
        self._capture_generations = None
        self.reset_targets = reset_targets
        if ground_shadow_brightness is not None and (not isfinite(ground_shadow_brightness)
                                                      or not 0 <= ground_shadow_brightness <= 2):
            raise FxUnsupported('Ground shadow brightness must be between 0 and 2.')
        self.ground_shadow_brightness = ground_shadow_brightness
        if self_shadow_mode not in (0, 1, 2):
            raise FxUnsupported('Self shadow mode must be 0, 1 or 2.')
        if not isfinite(self_shadow_distance) or not 0 <= self_shadow_distance <= 10000:
            raise FxUnsupported('Self shadow distance must be between 0 and 10000.')
        self.self_shadow_mode = self_shadow_mode
        self.self_shadow_distance = self_shadow_distance
        if not isfinite(outline_width) or outline_width < 0:
            raise FxUnsupported('Outline width must be a finite nonnegative number of pixels.')
        if outline_mode not in ('PIXELS', 'MMD'):
            raise FxUnsupported('Outline mode must be PIXELS or MMD.')
        self.outline_width = outline_width
        self.outline_mode = outline_mode
        self.last_shadow_map = None
        if not self.members:raise FxUnsupported('A scene execution needs actual participating meshes.')
        participating_meshes = {member.obj for member in self.members}
        for member in self.members:
            if member.main and member.fx is None:
                raise FxUnsupported('Main scene members need an explicit FX; mark offscreen-only members with main=False.')
            if member.obj is None or member.obj.type!='MESH' or scene.objects.get(member.obj.name)!=member.obj:
                raise FxUnsupported('Every scene member must be an existing mesh in the source scene.')
            if scene.objects.get(member.control.name)!=member.control:
                raise FxUnsupported('A scene member owner is outside the source scene.')
            seen = set()
            for assignment in member.offscreen_assignments:
                key = assignment.target, assignment.mesh
                if not assignment.target or assignment.mesh not in participating_meshes:
                    raise FxUnsupported('An offscreen assignment needs a target name and a participating mesh.')
                if key in seen:
                    raise FxUnsupported(f'Duplicate assignment for offscreen target {assignment.target!r}.')
                seen.add(key)
        for member in self.members:
            for name,source in (member.bindings or {}).items():
                if source is None or scene.objects.get(source.name)!=source:
                    raise FxUnsupported(f'Controller {name!r} is outside the executing scene.')
        self.width=int(scene.render.resolution_x*scene.render.resolution_percentage/100)
        self.height=int(scene.render.resolution_y*scene.render.resolution_percentage/100)
        self.color=ColorTarget(self.width,self.height);self.depth=DepthTarget(self.width,self.height)
        self.executors={};self.programs={};self.last_trace=[];self.last_frame=None
        self._shared_targets = {}
        self._shared_resources = {}
        self.last_update = None
        self._elapsed_seconds = None

    def _make_state(self, *args, **kwargs):
        result = make_state(*args, **kwargs)
        if result is not None and self._elapsed_seconds is not None:
            result[0].elapsed = self._elapsed_seconds
        return result

    def _program(self, fx):
        if fx in (MATERIAL_CAPTURE, MATERIAL_LIGHTING):
            if fx not in self.programs:
                self.programs[fx] = material_capture() if fx == MATERIAL_CAPTURE else material_lighting()
            return self.programs[fx]
        path = Path(fx).resolve(strict=True)
        if path not in self.programs:
            program=fx_parse_file(str(path))
            signature=tuple((name,file_digest(name)) for name in program.files)
            if getattr(program,'_raster_source_signature',None)!=signature:
                program=fx_parse_file_uncached(str(path))
                signature=tuple((name,file_digest(name)) for name in program.files)
            program._raster_source_signature=signature
            self.programs[path]=program
        return self.programs[path]

    def _new_executor(self,fx,width,height,*,shared=None):
        program = self._program(fx)
        # The native reference uses MMD's antialiasing-off profile, which
        # takes priority over AntiAlias on the capture target.
        samples = 1 if drop_shadow_profile(program) else 4
        overrides = {declaration.name: shared[identity]
                     for identity, _, declaration in _shared_attachments(program)
                     if shared and identity in shared and not _declares_layout(declaration)}
        return FxRenderExecution(program,width,height,texture_loader,offscreen_samples=samples,
                                 nuke_smoke_defaults=nuke_smoke_profile(program), attachment_overrides=overrides,
                                 color_format_fallbacks=COLOR_FORMAT_FALLBACKS)

    def _executor(self,key,fx,width,height):
        if key not in self.executors:
            self.executors[key]=self._new_executor(fx,width,height,shared=self._shared_targets)
        runtime=self.executors[key]
        runtime.textures.shared_resources = self._shared_resources
        if (runtime.width,runtime.height)!=(width,height):raise FxUnsupported('Render dimensions changed; recreate the scene execution.')
        for identity, kind, declaration in _shared_attachments(runtime.program):
            if identity in self._shared_targets:
                targets = getattr(runtime, kind)
                name = declaration.name
                target = self._shared_targets[identity]
                if targets[name] is not target and not _compatible_layout(declaration, targets[name], target):
                    raise FxUnsupported(f'Shared render target {name!r} has conflicting storage declarations.')
                targets[name] = target
        return runtime

    def _prepare_main_draws(self, main):
        schedules = {phase: [] for phase in ('preprocess', 'standard', 'postprocess')}
        self._shared_targets = {}
        self._shared_resources = {}
        for key, member in main:
            program = self._program(member.fx)
            schedules[scene_phase(program)].append((key, member))
        preprocess, standard, postprocess = schedules.values()
        for key, member in postprocess[::-1] + preprocess + standard:
            program = self._program(member.fx)
            for declaration in program.globals.values():
                if ('shared' in declaration.quals and not declaration.semantic
                        and declaration.type.casefold().startswith('texture')):
                    resource = fx_resource_name(declaration, program)
                    if resource is not None:
                        identity = (declaration.name, declaration.type.casefold())
                        self._shared_resources.setdefault(identity, (program.folder, resource))
            declarations = [(identity, kind, declaration)
                            for identity, kind, declaration in _shared_attachments(program)
                            if _defines_shared_attachment(declaration)]
            if not declarations:
                continue
            runtime = self._executor(key, member.fx, self.width, self.height)
            for identity, kind, declaration in declarations:
                self._shared_targets.setdefault(identity, getattr(runtime, kind)[declaration.name])
        return preprocess, standard, postprocess

    def _geometry_for(self, obj):
        if obj not in self._geometry:
            self._geometry[obj] = snapshot_geometry(self.scene, obj, self.units,
                                                    include_edge_weights=self.outline_width > 0)
        return self._geometry[obj]

    def _trace_draw(self, key, member, slot, state, runtime, offscreen_owner=None, *, technique=None):
        self._trace.append(dict(key=list(key),member=member.name,slot=int(slot),
                                offscreen_owner=offscreen_owner.name if offscreen_owner else None,
                                technique=technique.name if technique is not None else None,
                                time=state.time, elapsed=state.elapsed, controls=state.controls,
                                control_bindings=state.control_bindings, passes=runtime.last_stats,
                                script_writes=[operation for operation in runtime.last_operations
                                               if operation['kind'] in ('clear_color', 'clear_depth',
                                                                        'clear_stencil', 'external')]))

    def _draw_observer(self, key, member, slot, state, technique, offscreen_owner=None):
        if self._capture is None:
            return None
        context = dict(frame=self.scene.frame_current, draw_key=list(key), member=member.name,
                       owner=offscreen_owner.name if offscreen_owner else member.control.name,
                       subset=int(slot), technique=technique.name, controls=state.controls,
                       control_bindings=state.control_bindings,
                       mmd_matrices=dict(world=state.world.tolist(), view=state.view.tolist(),
                                         projection=state.proj.tolist()),
                       time=state.time, elapsed=state.elapsed, light_direction=np.asarray(state.light_dir).tolist())
        return partial(self._observe, context)

    def _observe(self, context, event, colors, depth):
        self._capture({**context, **event}, colors, depth)

    def _external_color(self, key, command, attachments, depth, colors, depths, shadow_camera, shadow_image,
                        draw_scene=None):
        if command.casefold() != 'color' or set(attachments) != {0}:
            raise FxUnsupported('ScriptExternal supports scene color with one color attachment.')
        if drop_shadow_profile(self.executors[key].program):
            # Native readback leaves ScnMap clear here. The original passes
            # use the offscreen coverage and ScnMap2; ScnMap is never sampled.
            return
        # Scene members are in draw order. The owner composites the scene
        # drawn before it into the attachments selected by its script.
        shared = self._shared_targets
        temporary = {identity: colors.get(target, depths.get(target, target)) for identity, target in shared.items()}
        redirected = {target: shared[identity] for identity, target in temporary.items()
                      if target is not shared[identity]}
        if draw_scene is not None:
            for copies, target in ((colors, attachments[0]), (depths, depth)):
                redirected.update((copy, original) for original, copy in copies.items() if copy is target)
        try:
            self._shared_targets = temporary
            if draw_scene is not None:
                draw_scene(attachments[0], depth)
            else:
                # Legacy standard-phase external draws visit preceding standard members.
                for index, source in enumerate(self.members[:key[-2]]):
                    if source.main and scene_phase(self._program(source.fx)) == 'standard':
                        child = (*key, 'external', index, str(Path(source.fx).resolve()))
                        self._draw(child, source, source.fx, attachments[0], depth,
                                   self_shadow_camera=shadow_camera, self_shadow_image=shadow_image)
        finally:
            self._shared_targets = shared
            if redirected:
                for runtime in self.executors.values():
                    for resources in (runtime.targets, runtime.depths):
                        for name, target in resources.items():
                            if target in redirected:
                                resources[name] = redirected[target]

    def _draw(self,key,member,fx,color,depth,offscreen_owner=None,*,ground_coverage=None,
              self_shadow_camera=None,self_shadow_image=None,capture_route=None,draw_scene=None):
        ground_shadow = ground_coverage is not None
        program = self._program(fx)
        runtime = ground_runtime = None
        if not ground_shadow or any(fx_technique_pass_type(t, program) == 'shadow' for t in program.techniques):
            dimensions = (self.width, self.height) if len(key) == 3 and key[0] == 'main' else (color.width, color.height)
            runtime = self._executor(key, fx, *dimensions)
            self._offscreen(key,member,runtime,capture_route,self_shadow_camera,self_shadow_image)
            runtime.targets[''] = color
            runtime.depths[''] = depth
        sampler_slots = member.sampler_slots if fx != MATERIAL_CAPTURE and member.fx and Path(member.fx).resolve()==Path(fx).resolve() else None
        geometry = self._geometry_for(member.obj)
        pass_types = ('shadow',) if ground_shadow else ('object', 'object_ss')
        brightness = self.ground_shadow_brightness if ground_shadow else None
        default_material_capture = (fx == MATERIAL_CAPTURE and capture_route is not None
                                    and capture_route['rule'].partition('=')[2].strip().casefold() == 'none')
        external = None
        external_calls = 0
        if key[0] == 'main' and capture_route is None and not ground_shadow:
            def external(command, attachments, depth, colors, depths):
                nonlocal external_calls
                external_calls += 1
                if draw_scene is not None and external_calls > 1:
                    raise FxUnsupported('A scene postprocess requires one ScriptExternal=Color draw.')
                self._external_color(key, command, attachments, depth, colors, depths,
                                     self_shadow_camera, self_shadow_image, draw_scene)
        slots = sorted(set(geometry.subsets))
        if draw_scene is not None and not slots:
            slots = [0]
        for slot in slots:
            material = geometry.materials[slot]
            accessory_material = material is not None and X_MATERIAL in material
            use_shadow_map = not ground_shadow and self_shadow_image is not None and is_mmd_material(material)
            slot_pass_types = ('object_ss', 'object') if use_shadow_map else pass_types
            if ground_shadow:
                if not is_mmd_material(material) or not material.mmd_material.enabled_drop_shadow:
                    continue
            resolved = self._make_state(self.scene,member.obj,geometry,int(slot),program,self.units,
                owner=offscreen_owner,bindings=member.bindings,light=self.light,self_object=member.control,
                pass_types=slot_pass_types,ground_shadow_brightness=brightness,
                default_accessory_lighting=default_material_capture and accessory_material,
                self_shadow_camera=self_shadow_camera if use_shadow_map else None,
                self_shadow_image=self_shadow_image if use_shadow_map else None)
            draw_runtime = runtime
            if resolved is None and ground_shadow:
                if ground_runtime is None:
                    ground_runtime = FxRenderExecution(self._program(MATERIAL_CAPTURE),color.width,color.height,texture_loader)
                    ground_runtime.targets[''] = color
                    ground_runtime.depths[''] = depth
                resolved = self._make_state(self.scene,member.obj,geometry,int(slot),ground_runtime.program,self.units,
                    light=self.light,pass_types=('shadow',),ground_shadow_brightness=brightness)
                draw_runtime = ground_runtime
            if resolved is None:
                continue
            state, images, technique = resolved
            if ground_shadow:
                initial = GROUND_STATE
            elif fx != MATERIAL_CAPTURE and is_mmd_material(material):
                # MMD blends model RGB by source alpha and keeps the larger alpha.
                initial = MODEL_STATE
            else:
                initial = RasterState(cull='CCW' if accessory_material else 'NONE', blend=accessory_material)
            if external is not None:
                scripts = [fx_technique_script(technique, program)]
                scripts.extend(fx_pass_script(fx_pass, program) for fx_pass in technique.passes)
                if any(key == 'scriptexternal' and value.casefold() == 'color'
                       for script in scripts for key, value in fx_script_commands(script)):
                    initial = SCENE_COMPOSITE_STATE
                    if drop_shadow_profile(program):
                        initial = replace(initial, depth_test=False, depth_write=False)
            trace_key = ('ground', *key[1:]) if ground_shadow else key
            role = fx_technique_pass_type(technique, draw_runtime.program)
            material_program = None
            if role in ('object', 'object_ss'):
                material_program = self._program(MATERIAL_LIGHTING if is_mmd_material(material) else MATERIAL_CAPTURE)
            draw_runtime.execute(geometry.subset(slot),state,subset=int(slot),images=images,
                            initial_state=initial,technique=technique,written_pixels=ground_coverage,
                            external=external, sampler_slots=sampler_slots if draw_runtime is runtime else None,
                            observe=self._draw_observer(trace_key, member, slot, state, technique, offscreen_owner),
                            trace_pixels=self._capture_pixels, target_generations=self._capture_generations,
                            material_program=material_program)
            self._trace_draw(trace_key,member,slot,state,draw_runtime,offscreen_owner,technique=technique)
            if draw_scene is not None:
                break
        if draw_scene is not None:
            if external_calls != 1:
                raise FxUnsupported('A scene postprocess requires one ScriptExternal=Color draw.')
            return
        if self.outline_width and key[0] == 'main' and capture_route is None and not ground_shadow:
            self._draw_outlines(key, member, geometry, runtime, color, depth)

    def _draw_outlines(self, key, member, geometry, runtime, color, depth):
        fallback = None
        outline_width = self.outline_width
        model_space = self.outline_mode == 'MMD'
        if model_space:
            outline_width *= mmd_outline_scale(self.scene, member.obj, geometry.data_units, (color.width, color.height))
        for slot in sorted(set(geometry.subsets)):
            material = geometry.materials[slot]
            if not is_mmd_material(material):
                continue
            settings = material.mmd_material
            if not settings.enabled_toon_edge or settings.edge_weight <= 0 or settings.alpha <= 0:
                continue
            resolved = self._make_state(self.scene, member.obj, geometry, int(slot), runtime.program, self.units,
                                  bindings=member.bindings, light=self.light, self_object=member.control,
                                  pass_types=('edge',))
            draw_runtime = runtime
            if resolved is None:
                if fallback is None:
                    fallback = FxRenderExecution(self._program(MATERIAL_CAPTURE), color.width, color.height, texture_loader)
                    fallback.targets[''] = color
                    fallback.depths[''] = depth
                resolved = self._make_state(self.scene, member.obj, geometry, int(slot), fallback.program, self.units,
                                      light=self.light, pass_types=('edge',))
                draw_runtime = fallback
            state, images, technique = resolved
            stream = geometry.outline(slot, state, outline_width * settings.edge_weight, model_space=model_space)
            trace_key = ('edge', *key[1:])
            draw_runtime.execute(stream, state, subset=int(slot), images=images, technique=technique,
                                 initial_state=RasterState(cull='CW', depth_write=False, blend=True),
                                 sampler_slots=member.sampler_slots if draw_runtime is runtime else None,
                                 observe=self._draw_observer(trace_key, member, slot, state, technique),
                                 trace_pixels=self._capture_pixels, target_generations=self._capture_generations)
            self._trace_draw(trace_key, member, slot, state, draw_runtime, technique=technique)

    def _draw_self_shadow_map(self, main, camera):
        size = SELF_SHADOW_SIZE
        target = ColorTarget(size, size, 'R32F')
        target.clear((1,0,0,1))
        depth = DepthTarget(size, size)
        fallback = None
        for key, member in main:
            program = self._program(member.fx)
            geometry = self._geometry_for(member.obj)
            runtime = None
            for slot in sorted(set(geometry.subsets)):
                material = geometry.materials[slot]
                if not is_mmd_material(material) or not material.mmd_material.enabled_self_shadow_map:
                    continue
                resolved = self._make_state(self.scene,member.obj,geometry,int(slot),program,self.units,
                    bindings=member.bindings,light=self.light,self_object=member.control,
                    pass_types=('zplot',),self_shadow_camera=camera)
                if resolved is None:
                    if fallback is None:
                        fallback = FxRenderExecution(self._program(MATERIAL_CAPTURE),size,size,texture_loader)
                        fallback.targets[''] = target
                        fallback.depths[''] = depth
                    resolved = self._make_state(self.scene,member.obj,geometry,int(slot),fallback.program,self.units,
                        light=self.light,pass_types=('zplot',),self_shadow_camera=camera)
                    draw_runtime = fallback
                else:
                    if runtime is None:
                        runtime = FxRenderExecution(program,size,size,texture_loader)
                        runtime.targets[''] = target
                        runtime.depths[''] = depth
                    draw_runtime = runtime
                state, images, technique = resolved
                state.viewport = (size, size)
                initial = RasterState(cull='NONE' if material.mmd_material.is_double_sided else 'CCW')
                trace_key = ('zplot', *key[1:])
                draw_runtime.execute(geometry.subset(slot),state,subset=int(slot),images=images,
                                initial_state=initial,technique=technique,
                                observe=self._draw_observer(trace_key, member, slot, state, technique),
                                trace_pixels=self._capture_pixels, target_generations=self._capture_generations)
                self._trace_draw(trace_key,member,slot,state,draw_runtime,technique=technique)
        return FxImage(target.pixels, 'MME self shadow map')

    @staticmethod
    def _capture_assignments(member, program, fx):
        if not member.fx or Path(member.fx).resolve() != Path(fx):
            return {}
        declared = {name for name, declaration in program.globals.items()
                    if declaration.semantic == 'OFFSCREENRENDERTARGET'}
        assignments = {}
        for entry in member.offscreen_assignments:
            if entry.target not in declared:
                raise FxUnsupported(f'Unknown offscreen assignment target {entry.target!r} in {member.fx}.')
            assignments[entry.target, entry.mesh] = entry
        return assignments

    def _capture_participants(self, owner, program, declaration, assignments):
        for index, member in enumerate(self.members):
            explicit = assignments.get((declaration.name, member.obj))
            if explicit is None:
                fx, rule = default_effect(program, declaration, member, owner)
            else:
                fx = Path(explicit.fx).resolve(strict=True) if explicit.fx else None
                rule = 'explicit'
            yield index, member, fx, rule

    def effect_paths(self):
        """Find file-backed effects reachable through the scene's capture rules."""
        pending = [(index, Path(member.fx).resolve(strict=True)) for index, member in enumerate(self.members)
                   if member.main]
        visited = set()
        paths = set()
        while pending:
            index, fx = pending.pop()
            if (index, fx) in visited or fx == MATERIAL_CAPTURE:
                continue
            visited.add((index, fx))
            paths.add(fx)
            program = self._program(fx)
            member = self.members[index]
            assignments = self._capture_assignments(member, program, fx)
            for declaration in program.globals.values():
                if declaration.semantic == 'OFFSCREENRENDERTARGET':
                    routes = self._capture_participants(member, program, declaration, assignments)
                    pending.extend((child_index, child_fx) for child_index, _, child_fx, _rule in routes if child_fx)
        return paths

    def _offscreen(self,key,member,runtime,capture_route,shadow_camera,shadow_image):
        if key in self._drawn_targets:return
        cycle=(member.control,Path(runtime.program.folder),str(runtime.program.path) if hasattr(runtime.program,'path') else key[-1])
        frame = (f"owner {capture_route['owner']!r}, target {capture_route['target']!r}, "
                 f"rule {capture_route['rule']!r}" if capture_route else f"main owner {member.control.name!r}")
        frame += f", participant {member.name!r} ({member.obj.name!r}), FX {key[-1]!r}"
        if cycle in self._stack:
            raise FxUnsupported("Recursive offscreen DefaultEffect cycle.\n"
                                f"First active draw: {self._stack[cycle]}\nRepeated draw: {frame}")
        self._stack[cycle] = frame
        try:
            assignments = self._capture_assignments(member, runtime.program, key[-1])
            for name,g in runtime.program.globals.items():
                if g.semantic!='OFFSCREENRENDERTARGET':continue
                identity = name, g.type.casefold(), g.semantic
                if ('shared' in g.quals and identity in self._shared_targets and not _defines_shared_attachment(g)
                        and not any(target == name for target, _ in assignments)):
                    continue
                target=runtime.targets[name]
                target.clear(fx_annotation(g,'ClearColor',runtime.program,[0,0,0,1]))
                if self._capture_generations is not None:
                    self._capture_generations[target] = self._capture_generations.get(target, 0) + 1
                depth=DepthTarget(target.width,target.height,samples=target.samples)
                depth.clear(float(fx_annotation(g,'ClearDepth',runtime.program,1)))
                for index, source, fx, rule in self._capture_participants(member, runtime.program, g, assignments):
                    route = dict(owner=member.control.name, key=list(key), target=name, member=source.name,
                                 mesh=source.obj.name, order=index, rule=rule, fx=str(fx) if fx else None)
                    self._routes.append(route)
                    if fx is None:continue
                    child=(*key,'offscreen',name,index,str(fx))
                    self._draw(child,source,fx,target,depth,member.control,capture_route=route,
                               self_shadow_camera=shadow_camera,self_shadow_image=shadow_image)
                if self._capture is not None:
                    self._capture(dict(kind='offscreen-result', frame=self.scene.frame_current, draw_key=list(key),
                                       owner=member.control.name, target=name), {0: target}, depth)
            self._drawn_targets.add(key)
        finally:del self._stack[cycle]

    def render(self,frame,*,clear=(0,0,0,1),reason='explicit',elapsed_seconds=None):
        if elapsed_seconds is not None:
            elapsed_seconds = validate_elapsed_seconds(elapsed_seconds)
        if native_anisotropy_enabled():
            from ...fx.d3d9_sampling import sampling_session

            with sampling_session():
                return self._render(frame, clear=clear, reason=reason, elapsed_seconds=elapsed_seconds)
        return self._render(frame, clear=clear, reason=reason, elapsed_seconds=elapsed_seconds)

    def _render(self,frame,*,clear,reason,elapsed_seconds):
        # Capture old resources by identity because main/offscreen aliases share
        # targets. A failure in a later owner restores every earlier write.
        previous_executors = self.executors
        reused = {} if self.reset_targets else previous_executors
        saved={};depths={}
        old_maps = {key: (dict(runtime.targets), dict(runtime.depths), runtime.last_operations, runtime.last_stats)
                    for key, runtime in reused.items()}
        for runtime in reused.values():
            for target in runtime.targets.values():
                if target not in saved:
                    saved[target] = target.storage.copy()
            for depth in runtime.depths.values():
                if depth not in depths:
                    depths[depth] = depth.snapshot()
        if self.color not in saved:
            saved[self.color] = self.color.storage.copy()
        if self.depth not in depths:
            depths[self.depth] = self.depth.snapshot()
        old_frame, old_subframe = self.scene.frame_current, self.scene.frame_subframe
        elapsed = self.scene.render.fps_base / self.scene.render.fps if elapsed_seconds is None else elapsed_seconds
        capture_context = None
        if self._capture is not None:
            capture_context = dict(frame=frame, reason=reason, previous_committed_frame=self.last_frame,
                                   reset_targets=self.reset_targets, reused_executors=len(old_maps), elapsed=elapsed)
            self._capture_generations = {}
        self._geometry={};self._trace=[];self._routes=[];self._stack={};self._drawn_targets=set()
        try:
            self._elapsed_seconds = elapsed_seconds
            self.executors = reused
            self.scene.frame_set(frame)
            self.color.clear(clear);self.depth.clear(1)
            if self.depth.stencil_storage is not None:
                self.depth.clear_stencil()
            main = [(('main', index, str(Path(member.fx).resolve())), member)
                    for index, member in enumerate(self.members) if member.main and member.fx is not None]
            preprocess, main, postprocess = self._prepare_main_draws(main)
            shadow_camera = shadow_image = None
            def draw_base(color, depth):
                nonlocal shadow_camera, shadow_image
                for key, member in preprocess:
                    self._draw(key, member, member.fx, color, depth)
                if self.self_shadow_mode:
                    shadow_camera = make_self_shadow_camera(self.scene, self.units, self.light,
                                                            self.self_shadow_mode, self.self_shadow_distance)
                    shadow_image = self._draw_self_shadow_map(main, shadow_camera)
                if self.ground_shadow_brightness is not None:
                    ground_depth = DepthTarget(color.width, color.height)
                    # An overlapping caster must not darken a ground pixel twice.
                    ground_coverage = np.zeros((color.height, color.width), dtype=bool)
                    for key, member in main:
                        self._draw(key, member, member.fx, color, ground_depth, ground_coverage=ground_coverage,
                                   self_shadow_camera=shadow_camera, self_shadow_image=shadow_image)
                for key, member in main:
                    self._draw(key, member, member.fx, color, depth,
                               self_shadow_camera=shadow_camera,self_shadow_image=shadow_image)

            def draw_postprocess(index, color, depth):
                if index < 0:
                    draw_base(color, depth)
                    return
                key, member = postprocess[index]
                previous = partial(draw_postprocess, index - 1)
                self._draw(key, member, member.fx, color, depth, draw_scene=previous)

            draw_postprocess(len(postprocess) - 1, self.color, self.depth)
            if self._capture is not None:
                self._capture(dict(kind='frame-result', offscreen=self._routes, **capture_context),
                              {0: self.color}, self.depth)
            self.last_shadow_map = shadow_image.pixels[...,0] if shadow_image is not None else None
            self.last_frame=frame;self.last_trace=self._trace
            self.last_update = dict(frame=frame, time=frame*self.scene.render.fps_base/self.scene.render.fps,
                                    elapsed=elapsed, reason=reason, reset_targets=self.reset_targets, offscreen=self._routes)
            return self.color.pixels.copy()
        except Exception as error:
            self.executors = previous_executors
            for key, (colors, depth_targets, operations, stats) in old_maps.items():
                runtime = self.executors[key]
                runtime.targets, runtime.depths = colors, depth_targets
                runtime.last_operations, runtime.last_stats = operations, stats
            for target,pixels in saved.items():target.storage[:]=pixels
            for depth,values in depths.items():depth.restore(values)
            if not self.reset_targets:
                for key in self.executors.keys() - old_maps.keys():
                    del self.executors[key]
            if self._capture is not None:
                try:
                    self._capture(dict(kind='frame-rolled-back', offscreen=self._routes,
                                       error=str(error), **capture_context), {0: self.color}, self.depth)
                except Exception as capture_error:
                    error.add_note(f'Could not record restored frame buffers: {capture_error}')
            raise
        finally:
            self._elapsed_seconds = None
            self._geometry={};self._shared_targets={};self._shared_resources={}
            self._capture_generations = None
            self.scene.frame_set(old_frame, subframe=old_subframe)

    def image(self,name='MME scene execution'):
        """Publish the last successful frame as an owned numeric Blender image."""
        import bpy
        if self.last_frame is None:raise FxUnsupported('Render a successful scene frame before publishing it.')
        image=bpy.data.images.new(name,self.width,self.height,alpha=True,float_buffer=True)
        try:
            image.use_fake_user=True
            image.colorspace_settings.name='Non-Color';image.file_format='OPEN_EXR'
            image.pixels.foreach_set(self.color.pixels[::-1].reshape(-1));image.pack()
            image['ninesync_raster_frame']=self.last_frame
            return image
        except Exception:
            bpy.data.images.remove(image)
            raise
