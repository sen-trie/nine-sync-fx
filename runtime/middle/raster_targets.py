import base64
from dataclasses import replace
from io import BytesIO
import json
from operator import index
from pathlib import Path

import bpy
import numpy as np

from ...common.digest import file_digest
from ...fx.errors import FxUnsupported
from ...fx.execution_plan import fx_script_inputs
from ...fx.loader import fx_parse_file_uncached
from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_classify_global
from ...fx.textures import native_anisotropy_enabled
from .native_capture import initial_target_colors, puni_engine_profile
from .raster import ColorTarget, DepthTarget
from .render_policy import uses_history
from .scene_execution import (FxSceneExecution, OffscreenAssignment, SceneMember, _shared_attachments,
                              scene_phase, validate_elapsed_seconds)


RENDER = 'SCENE_RENDER'
CONFIG = 'ninesync_middle_render'
OWNER = 'ninesync_middle_render_owner'


def _member_data(member):
    data = dict(obj=member.obj, name=member.name, main=member.main,
                fx=str(Path(member.fx).resolve()) if member.fx else '',
                bindings=dict(member.bindings or {}))
    if member.owner is not None:
        data['owner'] = member.owner
    if member.sampler_slots:
        data['sampler_slots'] = member.sampler_slots
    if member.offscreen_assignments:
        data['offscreen_assignments'] = {
            str(i): dict(target=entry.target, mesh=entry.mesh,
                         fx=str(Path(entry.fx).resolve()) if entry.fx else '')
            for i, entry in enumerate(member.offscreen_assignments)}
    return data


def _members(data):
    return tuple(SceneMember(row['obj'], row['name'], row['fx'] or None,
                             row.get('owner'), bool(row['main']), dict(row.get('bindings', {})),
                             row['sampler_slots'].to_dict() if 'sampler_slots' in row else None,
                             tuple(OffscreenAssignment(entry['target'], entry['mesh'], entry['fx'] or None)
                                   for entry in row.get('offscreen_assignments', {}).values()))
                 for row in (data[key] for key in sorted(data,key=int)))


def _identity(members, units, light):
    config = dict(units=units, light=light.name_full if light else None, raster_version=9,
        members=[dict(obj=m.obj.name_full, name=m.name, fx=str(Path(m.fx).resolve()) if m.fx else '',
                      owner=m.control.name_full, main=m.main,
                      bindings={name:obj.name_full for name,obj in (m.bindings or {}).items()},
                      **({'offscreen_assignments': [(entry.target, entry.mesh.name_full,
                                                      str(Path(entry.fx).resolve()) if entry.fx else '')
                                                     for entry in m.offscreen_assignments]}
                         if m.offscreen_assignments else {}),
                      **({'sampler_slots':m.sampler_slots} if m.sampler_slots else {}))
                 for m in members])
    if native_anisotropy_enabled():
        config['sampler_backend'] = 'D3D9Ex'
    return json.dumps(config, sort_keys=True)


# Every target alias is recorded once, including exact float64 depth values.
def _encode(engine):
    colors = {}; depths = {}; arrays = {}; resources = {}; depth_resources = {}
    def color(target):
        key = colors.setdefault(id(target), 'c'+str(len(colors)))
        if key not in arrays:
            arrays[key] = target.storage if target.samples > 1 else target.pixels
            resources[key] = dict(width=target.width, height=target.height,
                                  format=target.format, mip_levels=target.mip_levels)
            if target.samples > 1:
                resources[key]['samples'] = target.samples
            if target.half_toward_zero:
                resources[key]['half_toward_zero'] = True
        return key
    def depth(target):
        key = depths.setdefault(id(target), 'd'+str(len(depths)))
        if key not in arrays:
            arrays[key] = target.values
            depth_resources[key] = dict(width=target.width, height=target.height, bits=target.bits)
            if target.samples > 1:
                depth_resources[key]['samples'] = target.samples
            if target.bits == 24 and not target.has_stencil:
                depth_resources[key]['stencil'] = False
            if target.stencil_storage is not None:
                arrays[key + '_stencil'] = target.stencil_storage
        return key
    main_color = color(engine.color); main_depth = depth(engine.depth)
    executions = [dict(key=list(key), width=runtime.width, height=runtime.height,
                       colors={name:color(value) for name,value in runtime.targets.items()},
                       depths={name:depth(value) for name,value in runtime.depths.items()},
                       initial_colors=initial_target_colors(runtime.program),
                       water_puddle_defaults=runtime.water_puddle_defaults,
                       scene_postprocess=len(key) == 3 and key[0] == 'main' and scene_phase(runtime.program) == 'postprocess',
                       operations=runtime.last_operations, stats=runtime.last_stats)
                  for key,runtime in engine.executors.items()]
    files = {name:file_digest(name) for program in engine.programs.values() for name in program.files}
    files.update({name: file_digest(name) for runtime in engine.executors.values()
                  for name in runtime.textures.images if name not in files})
    version = 2 if any('samples' in settings for settings in (*resources.values(), *depth_resources.values())) else 1
    if any(key.endswith('_stencil') for key in arrays) or any('stencil' in row for row in depth_resources.values()):
        version = 3
    metadata = dict(version=version, width=engine.width, height=engine.height,
                    color=main_color, depth=main_depth, colors=resources, depths=depth_resources,
                    executions=executions, files=files, frame=engine.last_frame, trace=engine.last_trace,
                    update=engine.last_update)
    arrays['metadata'] = np.frombuffer(json.dumps(metadata).encode('utf-8'), dtype=np.uint8)
    stream = BytesIO(); np.savez_compressed(stream, **arrays)
    return base64.encodebytes(stream.getvalue()).decode('ascii')


def _restore(engine, text):
    with np.load(BytesIO(base64.b64decode(''.join(text.as_string().split()), validate=True)), allow_pickle=False) as saved:
        metadata = json.loads(saved['metadata'].tobytes())
        if metadata['version'] not in (1, 2, 3) or (metadata['width'], metadata['height']) != (engine.width, engine.height):
            return False
        if any(not Path(name).is_file() or file_digest(name)!=signature for name,signature in metadata['files'].items()):
            return False
        colors = {}; depths = {}
        for key,settings in metadata['colors'].items():
            target = ColorTarget(**settings)
            view = target.storage if target.samples > 1 else target.pixels
            pixels = saved[key]
            if pixels.shape != view.shape or pixels.dtype != view.dtype:
                return False
            view[:] = pixels
            colors[key] = target
        for key,settings in metadata['depths'].items():
            target = DepthTarget(**settings)
            values = saved[key]
            if values.shape != target.values.shape or values.dtype != target.values.dtype:
                return False
            target.values[:] = values
            stencil_key = key + '_stencil'
            if stencil_key in saved:
                stencil = saved[stencil_key]
                if not target.has_stencil or stencil.shape != target.storage.shape or stencil.dtype != np.uint8:
                    return False
                target.stencil_storage = stencil
            depths[key] = target
        executors = {}
        for row in metadata['executions']:
            key = tuple(row['key'])
            saved_targets = {name:colors[value] for name,value in row['colors'].items()}
            saved_depths = {name:depths[value] for name,value in row['depths'].items()}
            attachments = {'targets': saved_targets, 'depths': saved_depths}
            program = engine._program(key[-1])
            postprocess = len(key) == 3 and key[0] == 'main' and scene_phase(program) == 'postprocess'
            if row.get('scene_postprocess', False) != postprocess:
                return False
            stored_initial_colors = {name: tuple(color) for name, color in row.get('initial_colors', {}).items()}
            if stored_initial_colors != initial_target_colors(program):
                return False
            shared = {identity: attachments[kind][declaration.name]
                      for identity, kind, declaration in _shared_attachments(program)
                      if declaration.name in attachments[kind]}
            runtime = engine._new_executor(key[-1], row['width'], row['height'], shared=shared)
            if row.get('water_puddle_defaults', False) != runtime.water_puddle_defaults:
                return False
            if any(name and (name not in saved_targets or saved_targets[name].samples != target.samples
                             or saved_targets[name].half_toward_zero != target.half_toward_zero)
                   for name, target in runtime.targets.items()):
                return False
            runtime.targets = saved_targets
            for name, target in runtime.depths.items():
                saved_target = saved_depths.get(name)
                if name and saved_target is None:
                    return False
                if name and target.has_stencil != saved_target.has_stencil:
                    if metadata['version'] >= 3:
                        return False
                    saved_target.has_stencil = target.has_stencil
            runtime.depths = saved_depths
            runtime.last_operations = row['operations']; runtime.last_stats = row['stats']
            executors[key] = runtime
        engine.color = colors[metadata['color']]; engine.depth = depths[metadata['depth']]
        engine.executors = executors
        engine.last_frame = metadata['frame']; engine.last_trace = metadata['trace']
        engine.last_update = metadata.get('update')
    return True


def _discard(block, collection, obj):
    if block is not None and block.get(OWNER)==obj:
        block.use_fake_user = False
        if not block.users:
            collection.remove(block)


def _history_start(paths, scene, frame, *, puni_warm_start=False):
    start = min(scene.frame_start, frame)
    prefix = ()
    # The original ParticleEX2 initializes over two one-second warm-up updates.
    if any(file_digest(path) == "bea768a24f11c170b9b03c71e5bc8603" for path in paths):
        second = max(1, round(scene.render.fps / scene.render.fps_base))
        prefix = (start - 2 * second, start - second)
    # A second frame-zero update publishes PuniEngine's first deformed pose.
    if puni_warm_start and start == 0:
        prefix += (0,)
    return prefix


def apply_render(obj, path, *, scene, units, light=None, members=None, owner=None, bindings=None,
                 force_rebuild=False, reset_targets=None, ground_shadows=None, ground_shadow_brightness=None,
                 self_shadow_mode=None, self_shadow_distance=None, replay_frames=None, progress=None,
                 automatic_history=False, outline_width=None, outline_mode=None, replay_elapsed_seconds=None):
    from .targets import Result
    previous = obj.get(CONFIG)
    if replay_frames is not None:
        try:
            replay_frames = tuple(index(frame) for frame in replay_frames)
        except TypeError as error:
            raise FxUnsupported('Replay needs an explicit sequence of integer frames.') from error
        if not replay_frames or replay_frames[-1] != scene.frame_current:
            raise FxUnsupported('Replay must end at the current Blender frame.')
        if reset_targets:
            raise FxUnsupported('Replay requires retaining targets between its updates.')
        reset_targets = False
    if replay_elapsed_seconds is not None:
        if replay_frames is None or isinstance(replay_elapsed_seconds, (str, bytes)):
            raise FxUnsupported('Replay needs one elapsed duration in seconds per frame update.')
        try:
            replay_elapsed_seconds = tuple(validate_elapsed_seconds(value) for value in replay_elapsed_seconds)
        except TypeError as error:
            raise FxUnsupported('Replay needs one elapsed duration in seconds per frame update.') from error
        if len(replay_elapsed_seconds) != len(replay_frames):
            raise FxUnsupported('Replay needs one elapsed duration in seconds per frame update.')
    if reset_targets is None:
        reset_targets = bool(previous.get('reset_targets', False)) if previous else False
    if ground_shadows is None:
        ground_shadows = bool(previous.get('ground_shadows', False)) if previous else False
    if ground_shadow_brightness is None:
        ground_shadow_brightness = float(previous.get('ground_shadow_brightness', 1.0)) if previous else 1.0
    if self_shadow_mode is None:
        self_shadow_mode = int(previous.get('self_shadow_mode', 0)) if previous else 0
    if self_shadow_distance is None:
        self_shadow_distance = float(previous.get('self_shadow_distance', 8875)) if previous else 8875.0
    if outline_width is None:
        outline_width = float(previous.get('outline_width', 0)) if previous else 0.0
    if outline_mode is None:
        outline_mode = previous.get('outline_mode', 'PIXELS') if previous else 'PIXELS'
    old_image = previous.get('image') if previous else None
    old_state = previous.get('state') if previous else None
    path = Path(path).resolve(strict=True)
    if members is None:
        if previous:
            members = list(_members(previous['members']))
            members = [replace(m, fx=path, owner=owner if owner is not None else m.owner,
                               bindings=bindings if bindings is not None else m.bindings,
                               sampler_slots=m.sampler_slots if m.fx and Path(m.fx).resolve()==path else None,
                               offscreen_assignments=m.offscreen_assignments if m.fx and Path(m.fx).resolve()==path else ())
                       if m.obj==obj else m for m in members]
        else:
            members = [SceneMember(obj, path.with_suffix('.x').name if path.with_suffix('.x').is_file() else obj.name,
                                   path, owner, True, bindings)]
    members = tuple(members)
    selected = [m for m in members if m.obj==obj and m.main]
    if len(selected)!=1 or not selected[0].fx or Path(selected[0].fx).resolve()!=path:
        raise FxUnsupported('The render assignment must include the selected mesh once with this FX as a main draw.')
    current = scene.frame_current
    frame_policy = None
    engine = FxSceneExecution(scene, members, units=units, light=light,
                              reset_targets=reset_targets,
                              ground_shadow_brightness=ground_shadow_brightness if ground_shadows else None,
                              self_shadow_mode=self_shadow_mode,self_shadow_distance=self_shadow_distance,
                              outline_width=outline_width, outline_mode=outline_mode)
    if automatic_history and replay_frames is None:
        paths = engine.effect_paths()
        programs = tuple(engine._program(effect) for effect in paths)
        reset_targets = engine.reset_targets = not any(uses_history(program) for program in programs)
        puni_warm_start = any(puni_engine_profile(program) for program in programs)
        policy = [scene.frame_start, scene.render.fps, scene.render.fps_base, ground_shadows,
                  ground_shadow_brightness, self_shadow_mode, self_shadow_distance, outline_width, outline_mode]
        if puni_warm_start:
            policy.append('puni-warm-start')
        frame_policy = json.dumps(policy)
        continued = (previous and previous.get('frame_policy') == frame_policy
                     and old_image and old_image.get('ninesync_raster_frame') == current - 1)
    identity = _identity(members, units, light)
    restored = False
    if (replay_frames is None and not reset_targets and not force_rebuild and previous
            and (frame_policy is None or continued)
            and previous.get('scene') == scene and previous['identity'] == identity):
        state = previous.get('state')
        if state is not None and state.get(OWNER)==obj:
            restored = _restore(engine, state)
    if frame_policy is not None and not reset_targets and not restored:
        start = min(scene.frame_start, current)
        replay_frames = (*_history_start(paths, scene, current, puni_warm_start=puni_warm_start),
                         *range(start, current + 1))
    if replay_frames is None:
        if progress:
            progress(0, current, 1)
        engine.render(scene.frame_current, reason='carry' if restored else 'reset')
    else:
        for step, frame in enumerate(replay_frames):
            if progress:
                progress(step, frame, len(replay_frames))
            elapsed = replay_elapsed_seconds[step] if replay_elapsed_seconds is not None else None
            engine.render(frame, reason='replay', elapsed_seconds=elapsed)
    image = None; state = None
    try:
        image = engine.image('MME rendered scene | '+obj.name)
        image[OWNER] = obj
        state = bpy.data.texts.new('MME render state | '+obj.name)
        state[OWNER] = obj
        state.from_string(_encode(engine))
        data = dict(scene=scene, image=image, state=state, units=units, identity=identity,
                    reset_targets=reset_targets, ground_shadows=ground_shadows,
                    ground_shadow_brightness=ground_shadow_brightness, self_shadow_mode=self_shadow_mode,
                    self_shadow_distance=self_shadow_distance, outline_width=outline_width, outline_mode=outline_mode,
                    members={str(i):_member_data(m) for i,m in enumerate(members)})
        if light is not None:
            data['light'] = light
        if frame_policy is not None:
            data['frame_policy'] = frame_policy
        if previous and previous.get('participants'):
            data['participants'] = previous['participants']
        obj[CONFIG] = data
    except Exception:
        _discard(image, bpy.data.images, obj); _discard(state, bpy.data.texts, obj)
        raise
    if previous:
        _discard(old_image, bpy.data.images, obj)
        _discard(old_state, bpy.data.texts, obj)
    if replay_frames is not None:
        update = f'Replayed {len(replay_frames)} explicit scene updates from fresh targets.'
    else:
        update = ('Rendered one explicit scene update with saved target history.' if restored else
                  'Rendered one explicit scene update with fresh targets.')
    return Result(image, engine, 'EXECUTED', (update,), True)


def remove_render(obj):
    previous = obj.get(CONFIG)
    if previous is None:
        raise FxUnsupported('The selected mesh has no owned rendered scene.')
    image = previous.get('image'); state = previous.get('state')
    del obj[CONFIG]
    _discard(image, bpy.data.images, obj); _discard(state, bpy.data.texts, obj)


def retarget_render(obj, name, replacement, scene):
    previous = obj.get(CONFIG)
    if previous is None or replacement is None or scene.objects.get(replacement.name)!=replacement:
        raise FxUnsupported('Choose an existing scene object for the rendered scene controller.')
    paths={m.fx for m in _members(previous['members']) if m.fx}
    state=previous.get('state')
    if state is not None:
        with np.load(BytesIO(base64.b64decode(''.join(state.as_string().split()),validate=True)),allow_pickle=False) as saved:
            metadata=json.loads(saved['metadata'].tobytes())
            paths.update(row['key'][-1] for row in metadata['executions'])
    found=False
    for path in paths:
        program=fx_parse_file_uncached(str(path))
        script_inputs = {name for technique in program.techniques for name in fx_script_inputs(program, technique)}
        used=fx_vs_globals(program,stages=('vs','ps'),global_names=script_inputs)
        for g in program.globals.values():
            source=fx_classify_global(g,program)
            if g.name in used and source and source[0]=='control' and source[1]==name:
                found=True
    if not found or name.startswith('('):
        raise FxUnsupported(f'No retargetable executed shader input reads controller {name!r}.')
    members = tuple(replace(m, bindings={**(m.bindings or {}), name:replacement}) for m in _members(previous['members']))
    own = next(m for m in members if m.obj==obj and m.main)
    return apply_render(obj, own.fx, scene=scene, units=previous['units'], light=previous.get('light'), members=members)
