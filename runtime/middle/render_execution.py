"""Execute complete ordered FX draws through the shared NumPy interpreter."""
from copy import copy as shallow_copy
from dataclasses import asdict, dataclass, replace
from types import SimpleNamespace

import numpy as np

from ...fx.annotations import fx_annotation,fx_const_value
from ...fx.entry import fx_entry,fx_run_entry,pass_sampler_key
from ...fx.errors import FxError, FxUnsupported
from ...fx.execution_plan import fx_plan_operations
from ...fx.interp.executor import FxExec
from ...fx.interp.numpy_backend import FxD3D9PixelBackend, FxNumpyBackend
from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_classify_global,fx_is_render_target,fx_sampler_texture_global,fx_value_from_list
from ...fx.textures import FxNumpyEnv,FxTextureStore,FxImage,fx_border_color
from ...fx.types import FxMissingInput,FxSampler,FxValue,fx_resolve_type,fx_count,fx_is_numeric
from ...fx.volume import FxVolume
from .diagnostics import trace_divisions, trace_division_output, trace_first_division
from .native_capture import feedback_profile, initial_target_colors, water_puddle_profile
from .raster import ColorTarget,DepthTarget,FLOAT16_FORMATS,MIP_FORMATS,RasterState,Rasterizer,potentially_visible,quantize_color


def columns(value,count):
    if not fx_is_numeric(value.t):raise FxUnsupported('Raster streams require numeric shader outputs.')
    return np.column_stack([np.broadcast_to(np.asarray(c,dtype=np.float32),(count,)) for c in value.c])


def target_image(target, name, *, snapshot=False):
    pixels = target.pixels
    format_ = target.format if target.format in ('A8R8G8B8', 'A16B16G16R16F') else None
    return FxImage(pixels.copy() if snapshot else pixels, name, mip_levels=target.mip_levels,
                   reduce_mip=target.reduce_mip, d3d9_format=format_)


@dataclass
class GeometryStream:
    inputs: dict
    triangles: object

    def validate(self):
        positions=self.inputs.get('POSITION0')
        if positions is None or positions.ndim!=2 or positions.shape[1]!=4:
            raise FxUnsupported('Geometry streams require an N x 4 POSITION0 input.')
        count=len(positions)
        if any(value.ndim!=2 or len(value)!=count for value in self.inputs.values()):
            raise FxUnsupported('Every geometry input must have the same vertex count.')
        indices=np.asarray(self.triangles)
        if indices.ndim!=2 or indices.shape[1]!=3 or indices.dtype.kind not in 'iu':
            raise FxUnsupported('Geometry streams require integer triangle indices.')
        if indices.size and (indices.min()<0 or indices.max()>=count):
            raise FxUnsupported('A triangle references a missing stream vertex.')


class RasterEnvironment(FxNumpyEnv):
    def __init__(self,program,state,textures,targets,images=None,sampler_slots=None):
        super().__init__(program,state,textures)
        self.targets,self.images=targets,images or {}
        self.bound_targets={}
        self.feedback_images={}
        self.dead_sampler_reads = ()
        self.target_images={}
        self.sampled_targets={}
        self.fragment_lanes=None
        self.trace_hits=None
        self.capture_sample_failures = False
        self.failed_sample = None
        self.sample_positions = None
        self.target_generations=None
        self.divisions = False
        self.division_witness = None
        self.stage="vs"
        self.sampler_slots = sampler_slots or {}
        self.shader_sampler_slots = {}
        self.pass_sampler_slots = {}

    def global_value(self,ex,g):
        if (g.name == 'EgColor' and g.type == 'float4' and not g.semantic and g.init is None
                and g.array is None and 'static' not in g.quals
                and (host_color := getattr(self.state, 'eg_color', None)) is not None):
            return fx_value_from_list(ex, host_color(), ('f', (4,)))
        source=self.source(g)
        if source and source[0]=='param' and source[1] not in self.state.params:
            return None # Keep the original declaration's initializer.
        if source and source[0]=='control' and g.name not in self.state.controls:
            raise FxUnsupported(f'Unbound raster controller {g.name!r}: {source[1:]!r}.')
        value = super().global_value(ex,g)
        if self.trace_hits and source == ('light_color', 'AMBIENT') and value is not None:
            for fragment in self.trace_hits.values():
                fragment.setdefault('globals', {})[g.name] = [float(lane) for lane in value.c]
        return value

    def screen_derivative(self, value, axis, *, coarse=False, record=True):
        if self.fragment_lanes is None:
            return np.float32(0)
        if axis == "width":
            return (np.abs(self.screen_derivative(value, "x", coarse=coarse))
                    + np.abs(self.screen_derivative(value, "y", coarse=coarse)))
        count, (x_sign, y_sign) = self.fragment_lanes
        # The first lane is the shaded pixel. The other lanes are its
        # horizontal, vertical, and diagonal neighbors within the same quad.
        center, horizontal, vertical, diagonal = np.broadcast_to(value, (4 * count,)).reshape(4, count)
        if axis == "x":
            current, other, sign = horizontal - center, diagonal - vertical, x_sign
            top_or_left = y_sign
            lanes = (current, current, other, other)
        else:
            current, other, sign = vertical - center, diagonal - horizontal, y_sign
            top_or_left = x_sign
            lanes = (current, other, current, other)
        if coarse:
            output = np.tile(np.where(top_or_left > 0, current, other) * sign, 4)
        else:
            output = (np.stack(lanes) * sign).reshape(-1).astype(np.float32)
        if record and self.trace_hits:
            for index, fragment in self.trace_hits.items():
                fragment.setdefault('derivatives', []).append(dict(
                    axis=axis, coarse=coarse, result=float(output[index]),
                    quad=[float(lane[index]) for lane in (center, horizontal, vertical, diagonal)],
                    offset=[int(x_sign[index]), int(y_sign[index])]))
        return output

    def _derivatives(self,u,v,lod,w=None):
        if lod is not None or self.fragment_lanes is None:
            return None
        # Native implicit LOD uses the top row and left column of a quad.
        values = (u, v) if w is None else (u, v, w)
        return tuple(self.screen_derivative(value, axis, coarse=True, record=False)
                     for axis in ("x", "y") for value in values)

    def _trace_sample_failure(self, image, info, u, v, lod, error, generation, derivatives=None, size=None,
                              *, write_slots=(), w=None):
        if not self.trace_hits and not self.capture_sample_failures:
            return
        arguments = (lod,) if lod is not None else (derivatives or ())
        uvw = (u, v) if w is None else (u, v, w)
        coordinates = np.broadcast_arrays(*uvw, *arguments)
        u_data, v_data = coordinates[:2]
        def witness(lane):
            sample = dict(
                stage=self.stage, texture_size=size,
                lane=lane,
                image=image, sampler=info.name if info else None,
                register=(info.register or info.native_slot) if info else None,
                target_generation=generation,
                uv=[float(u_data.flat[lane]), float(v_data.flat[lane])],
                requested_lod=None if lod is None else float(coordinates[len(uvw)].flat[lane]),
                gradients=[float(value.flat[lane]) for value in coordinates[len(uvw):]] if derivatives is not None else None,
                sampler_states=info.states if info else {}, error=str(error))
            if w is not None:
                sample['uvw'] = [*sample['uv'], float(coordinates[2].flat[lane])]
            if self.sample_positions is not None and lane < len(self.sample_positions):
                sample['pixel'] = self.sample_positions[lane, :2].tolist()
            if write_slots:
                sample['write_slots'] = list(write_slots)
            return sample

        if self.capture_sample_failures:
            invalid = np.flatnonzero(np.logical_or.reduce([~np.isfinite(value) for value in coordinates]))
            self.failed_sample = witness(int(invalid[0]) if len(invalid) else 0)
        for index, hit in (self.trace_hits or {}).items():
            hit['samples'].append(witness(index if u_data.size > 1 else 0))

    def _read_image(self, image, info, u, v, lod, *, stored_channels=4, generation=None, target_format=None):
        observe = None
        border_color = (0., 0., 0., 0.)
        use_border = info and 'BORDER' in (info.state('addressu'), info.state('addressv'))
        if self.trace_hits:
            def observe(u_data, v_data, level, lower, upper, fraction, address, rgba, mip, filters, magnify):
                for index, fragment in self.trace_hits.items():
                    lane = index if len(rgba) > 1 else 0
                    pixel = rgba[lane].copy()
                    pixel[stored_channels:] = 1
                    sample = dict(
                        image=image.path, sampler=info.name if info else None,
                        target_generation=generation,
                        register=(info.register or info.native_slot) if info else None,
                        uv=[float(u_data.flat[lane]), float(v_data.flat[lane])],
                        lod=float(level.flat[lane]) if level is not None else None,
                        lower=int(lower.flat[lane]) if lower is not None else None,
                        upper=int(upper.flat[lane]) if upper is not None else None,
                        fraction=float(fraction.flat[lane]) if fraction is not None else None,
                        explicit_lod=lod is not None, address=address, mip_filter=mip,
                        spatial_filter=filters[int(magnify[lane])], sampler_states=info.states if info else {},
                        rgba=pixel.tolist())
                    if level is None:
                        sample['backend'] = 'D3D9Ex'
                        sample['spatial_filter'] = 'ANISOTROPIC'
                        if lod is not None:
                            sample['requested_lod'] = float(np.broadcast_to(lod, u_data.shape).flat[lane])
                    if use_border:
                        sample['border_color'] = list(border_color)
                    fragment['samples'].append(sample)
        derivatives = self._derivatives(u, v, lod)
        try:
            if use_border:
                border_color = fx_border_color(self.program, info)
                if target_format in FLOAT16_FORMATS:
                    border_color = quantize_color(border_color, target_format, half_toward_zero=True).tolist()
            channels = image.sample_filtered(u, v, info, lod, derivatives,
                                             dtype=np.float32, stage=self.stage, observe=observe,
                                             border_color=border_color)
        except FxUnsupported as error:
            self._trace_sample_failure(image.path, info, u, v, lod, error, generation, derivatives,
                                       (image.width, image.height))
            raise
        channels[stored_channels:] = [np.ones_like(channels[0])] * (4 - stored_channels)
        return channels

    def sample_volume(self, ex, info, u, v, w, lod):
        return self.sample(ex, info, u, v, lod, w=w)

    def _read_volume(self, image, info, u, v, w, lod):
        derivatives = self._derivatives(u, v, lod, w)
        gradients = (derivatives[:3], derivatives[3:]) if derivatives is not None else None
        size = (image.width, image.height, image.depth)
        try:
            border = (fx_border_color(self.program, info)
                      if any(info.state('address' + axis) == 'BORDER' for axis in 'uvw') else (0.,) * 4)
            rgba = image.sample_filtered((u, v, w), info, lod, gradients, stage=self.stage, border_color=border)
        except FxUnsupported as error:
            self._trace_sample_failure(image.path, info, u, v, lod, error, None, derivatives, size, w=w)
            raise
        for index, fragment in (self.trace_hits or {}).items():
            values = np.broadcast_arrays(u, v, w, *rgba)
            lane = index if values[0].size > 1 else 0
            coordinates = [float(value.flat[lane]) for value in values[:3]]
            fragment['samples'].append(dict(image=image.path, sampler=info.name, uv=coordinates[:2],
                                            uvw=coordinates, texture_size=size,
                                            rgba=[float(value.flat[lane]) for value in values[3:]]))
        return rgba

    def sample(self,ex,info,u,v,lod,*,w=None):
        if info and (self.stage, info.name) in self.dead_sampler_reads:
            return (np.float32(0),) * 4
        if info and not info.register and info.name in self.shader_sampler_slots:
            binding = self.shader_sampler_slots[info.name]
            slot = binding.get('slot') if isinstance(binding, dict) else binding
            limit = 4 if self.stage == 'vs' else 16
            if type(slot) is not int or not 0 <= slot < limit:
                raise FxUnsupported(f'Invalid compiled sampler register for {info.name!r}: {slot!r}.')
            states = info.states
            if isinstance(binding, dict):
                if binding.keys() - {'slot', 'minfilter', 'magfilter', 'maxanisotropy'}:
                    raise FxUnsupported(f'Invalid captured filter state for sampler {info.name!r}.')
                inherited = {key: value for key, value in binding.items() if key != 'slot'}
                if 'filter' in states:
                    inherited.pop('minfilter', None)
                    inherited.pop('magfilter', None)
                states = {**inherited, **states}
            info = FxSampler(info.name, info.texture, states, info.register, slot)
        shadow = getattr(self.state, 'self_shadow_image', None)
        if (w is None and shadow is not None and self.stage == 'ps' and info and not info.texture
                and (info.register or '').lower().replace(' ', '') == 's0'):
            states = dict(info.states)
            if 'filter' not in states:
                states.setdefault('minfilter', ['LINEAR'])
                states.setdefault('magfilter', ['LINEAR'])
            states.setdefault('mipfilter', ['NONE'])
            states.setdefault('addressu', ['CLAMP'])
            states.setdefault('addressv', ['CLAMP'])
            sampler = FxSampler(info.name, None, states, info.register)
            return self._read_image(shadow, sampler, u, v, lod, stored_channels=1)
        texture=fx_sampler_texture_global(self.program,info)
        target=self.targets.get(texture.name) if texture else None
        if target is not None:
            if w is not None:
                raise FxUnsupported(f'Volume sampling requires a volume resource, got target {texture.name!r}.')
            generation = self.target_generations.get(target, 0) if self.target_generations is not None else None
            feedback = self.feedback_images.get((self.stage, info.name, info.native_slot, texture.name))
            if target in self.bound_targets.values() and feedback is None:
                error = FxUnsupported(f'Sampling an actively written target is undefined: {texture.name}. Use distinct history targets.')
                if self.trace_hits or self.capture_sample_failures:
                    write_slots = [slot for slot, attachment in self.bound_targets.items() if attachment is target]
                    self._trace_sample_failure(texture.name, info, u, v, lod, error, generation,
                                               self._derivatives(u, v, lod), (target.width, target.height),
                                               write_slots=write_slots)
                raise error
            key = (self.stage, info.name)
            if key not in self.sampled_targets:
                self.sampled_targets[key] = dict(stage=self.stage, sampler=info.name, target=texture.name,
                    register=info.register or (info.native_slot if isinstance(info.native_slot, int) else None),
                    width=target.width, height=target.height, format=target.format, target_generation=generation)
            image = feedback if feedback is not None else self.target_images.get(target)
            if image is None:
                image = target_image(target, texture.name)
                self.target_images[target]=image
            # D3D9 texture lookup fills absent components with one.
            return self._read_image(image, info, u, v, lod, stored_channels=target.channels,
                                    generation=generation, target_format=target.format)
        requested = None
        if texture and texture.name in self.images:
            image=self.images[texture.name]
        else:
            if texture and fx_is_render_target(texture):
                raise FxUnsupported(f'Render target {texture.name!r} is not bound to this execution context.')
            material_texture=self.state.material.get('texture','')
            material_binding = texture is not None and texture.semantic == 'MATERIALTEXTURE'
            if texture is None and info is not None and info.texture is None:
                material_binding = (info.register or '').lower().replace(' ', '') in ('s0', '')
                path = material_texture if material_binding else None
            else:
                requested = self.textures.resource_name(texture)
                path = self.textures.resource_path(texture, material_texture)
            image = self.state.material.get('image') if material_binding else None
            if image is None and requested is None:
                image = self.textures.image(path)
        if requested is not None:
            try:
                if path is None:
                    raise FxUnsupported(f'Texture {requested!r} was not found under "{self.program.folder}".')
                image = self.textures.image(path, required=True)
                if image is None:
                    raise FxUnsupported(f'Texture "{path}" has no readable pixels.')
            except (FxUnsupported, OSError, RuntimeError, ValueError) as cause:
                error = FxUnsupported(f'Cannot read texture {requested!r} for sampler {info.name!r}: {cause}')
                self._trace_sample_failure(path or requested, info, u, v, lod, error, None,
                                           self._derivatives(u, v, lod, w), w=w)
                raise error from cause
        if callable(image):
            try:
                image = image()
            except FxUnsupported as error:
                name = texture.name if texture else self.state.material.get('texture')
                self._trace_sample_failure(name, info, u, v, lod, error, None,
                                           self._derivatives(u, v, lod, w), w=w)
                raise
        if w is not None:
            if not isinstance(image, FxVolume):
                raise FxUnsupported(f'Volume sampling requires a loaded DDS volume for {info.name!r}.')
            return self._read_volume(image, info, u, v, w, lod)
        if isinstance(image, FxVolume):
            raise FxUnsupported(f'DDS volume {image.path!r} requires a volume texture sample.')
        if image is None:
            for hit in (self.trace_hits or {}).values():
                hit['samples'].append(dict(image=None, sampler=info.name if info else None, rgba=[0] * 4))
            return [ex.B.const(0.)]*4
        return self._read_image(image, info, u, v, lod)


class FxRenderExecution:
    """Persistent render resources, with atomic publication per execution.

    Mesh streams are evaluated inputs, not replacements for artist meshes.
    The returned main target is directly rasterized; no inverse projection or
    Blender surface interpolation is used for arbitrary shader clip outputs.
    """
    def __init__(self,program,width,height,texture_loader=None,*,offscreen_samples=4,nuke_smoke_defaults=False,
                 attachment_overrides=None,color_format_fallbacks=None):
        self.program=program;self.width=int(width);self.height=int(height)
        self.targets={'':ColorTarget(width,height)}
        self.depths={'':DepthTarget(width,height)}
        self.textures=FxTextureStore(program,texture_loader or self._missing_image)
        self.last_operations=[];self.last_stats=[]
        self.nuke_smoke_defaults = nuke_smoke_defaults
        self.water_puddle_defaults = water_puddle_profile(program)
        initial_colors = initial_target_colors(program)
        for name,g in program.globals.items():
            if not fx_is_render_target(g):continue
            if attachment_overrides and name in attachment_overrides:
                target = attachment_overrides[name]
                attachments = self.depths if isinstance(target, DepthTarget) else self.targets
                attachments[name] = target
                continue
            fields = {key.casefold() for key in g.ann}
            ratio=fx_annotation(g,'ViewPortRatio',program,None)
            if 'dimensions' in fields:
                dimensions = fx_annotation(g, 'Dimensions', program)
                if isinstance(dimensions, (int, float)):
                    dimensions = [dimensions, dimensions]
                if not isinstance(dimensions, list) or len(dimensions) != 2 or any(
                        not np.isfinite(size) or size <= 0 or size % 1 for size in dimensions):
                    raise FxUnsupported(f'Render target {name!r} requires two positive integer Dimensions.')
                if fields & {'width', 'height', 'depth', 'viewportratio'}:
                    raise FxUnsupported(f'Render target {name!r} mixes Dimensions with another size annotation.')
                w, h = map(int, dimensions)
            elif ratio is not None:
                ratio=[ratio,ratio] if np.ndim(ratio)==0 else ratio
                w,h=max(1,int(width*ratio[0])),max(1,int(height*ratio[1]))
            else:
                w=int(fx_annotation(g,'Width',program,width));h=int(fx_annotation(g,'Height',program,height))
            default_format='D24S8' if 'DEPTH' in (g.semantic or '') else 'A8R8G8B8'
            format=str(fx_annotation(g,'Format',program,default_format)).upper().removeprefix('D3DFMT_')
            if 'DEPTH' in (g.semantic or ''):
                if format not in ('D16','D24S8','D24X8','D32'):
                    raise FxUnsupported(f'Unimplemented depth target format {format!r}.')
                self.depths[name]=DepthTarget(w,h,16 if format=='D16' else 32 if format=='D32' else 24,
                                              stencil=format=='D24S8')
            else:
                if color_format_fallbacks:
                    format = color_format_fallbacks.get(format, format)
                antialias = fx_annotation(g,'AntiAlias',program,False)
                if antialias and g.semantic != 'OFFSCREENRENDERTARGET':
                    raise FxUnsupported('Multisampling is supported for offscreen scene targets.')
                levels=next((fx_const_value(program,node) for key,node in g.ann.items()
                             if key.casefold()=='miplevels'),1)
                if not isinstance(levels,(float,int)) or not np.isfinite(levels) or levels<0 or levels%1:
                    raise FxUnsupported(f'Render target {name!r} needs a nonnegative integer MipLevels annotation.')
                maximum=max(w,h).bit_length()
                levels=int(levels) or maximum
                if levels>maximum:
                    raise FxUnsupported(f'Render target {name!r} requests {levels} mip levels. {w}x{h} supports at most {maximum}.')
                if levels>1 and format not in MIP_FORMATS:
                    raise FxUnsupported(f'Render target {name!r} uses unverified mip generation for {format}.')
                target = ColorTarget(w, h, format, levels, samples=offscreen_samples if antialias else 1,
                                     half_toward_zero=nuke_smoke_defaults and name in ('ScnMap', 'ScnMap2'))
                if name in initial_colors:
                    target.clear(initial_colors[name])
                self.targets[name] = target

    @staticmethod
    def _missing_image(path):
        raise FxUnsupported(f'No raster texture loader was supplied for {path!r}.')

    def _run_shader(self,compiled,env,inputs,overrides):
        program = env.program
        function,args=fx_entry(program,compiled)
        if function is None:raise FxUnsupported('A raster pass requires an explicit shader entry point.')
        # Explicit registers remain reserved even when unused. Automatic samplers
        # are allocated for this shader, rather than for every pass in the effect.
        env.sampler_names=fx_vs_globals(program,[SimpleNamespace(vs=compiled)],stages=("vs",))
        bindings = env.sampler_slots.get(f'{compiled[1].lower()}:{function.name}', {})
        specific = env.pass_sampler_slots.get(env.stage, {})
        if specific:
            bindings = dict(bindings)
            for name, register in specific.items():
                previous = bindings.get(name)
                if not isinstance(previous, dict) or previous.get("slot") != register:
                    bindings[name] = register
        env.shader_sampler_slots = bindings
        profile = compiled[1].lower()
        backend_type = FxD3D9PixelBackend if profile.startswith(('ps_2_', 'ps_3_')) else FxNumpyBackend
        ex = FxExec(program, backend_type(np.float32), env)
        if env.capture_sample_failures:
            env.sample_positions = inputs.get('VPOS')
        witness = {} if env.divisions and not env.division_witness else None
        if witness is not None:
            trace_first_division(ex, inputs, f"{profile} {function.name}", witness)
        for name,value in overrides.items():
            g=program.globals[name]
            ex.overrides[name]=fx_value_from_list(ex,[value],fx_resolve_type(g.type,program))

        def input_error(message, width):
            available = ", ".join(f"{name}[{values.shape[1]}]" for name, values in sorted(inputs.items()))
            return FxUnsupported(f"{message}\n{compiled[1]} {function.name} requested {width} components. "
                                 f"Available streams: {available or '(none)'}")

        def read(semantic,t):
            width = fx_count(t[1])
            if semantic not in inputs:
                # Native MME supplies zeroes for absent additional UVs on X and PMX draws.
                if (profile.startswith('vs_') and semantic in {'TEXCOORD1', 'TEXCOORD2', 'TEXCOORD3', 'TEXCOORD4'}
                        and getattr(env.state, 'native_extra_uv_defaults', False)):
                    return fx_value_from_list(ex, [0.] * width, t)
                return FxMissingInput(t, lambda: input_error(f'Raster shader input {semantic!r} is unavailable.', width))
            array=np.asarray(inputs[semantic],dtype=np.float32)
            if array.shape[1]<width:
                # Direct3D 9 fills unused components in a present register
                # with 0,0,0,1. Entirely absent registers remain unresolved.
                if not profile.startswith(('vs_', 'ps_2_', 'ps_3_')) or width>4:
                    return FxMissingInput(t, lambda: input_error(f'Raster input {semantic} has insufficient components.', width))
                padded=np.zeros((len(array),width),dtype=np.float32)
                if padded.shape[1]==4:padded[:,3]=1
                padded[:,:array.shape[1]]=array;array=padded
            return FxValue(('f',(array.shape[1],)),[array[:,i] for i in range(array.shape[1])])
        outputs = fx_run_entry(ex, function, args, read)
        if witness:
            trace_division_output(witness, outputs, ex.discard)
            env.division_witness = witness
        return outputs, ex.discard

    def _run_vertex(self, compiled, env, stream, overrides):
        vertex, discard = self._run_shader(compiled, env, stream.inputs, overrides)
        if np.any(discard):
            raise FxUnsupported('A vertex-stage discard has no defined D3D9 raster meaning.')
        if 'POSITION0' not in vertex:
            raise FxUnsupported('The vertex shader must output POSITION0.')
        count = len(stream.inputs['POSITION0'])
        positions = columns(vertex.pop('POSITION0'), count)
        if positions.shape[1] != 4:
            raise FxUnsupported('Raster POSITION0 must have four components.')
        return positions, {name: columns(value, count) for name, value in vertex.items()}

    def execute(self,geometry,state,subset=0,images=None,initial_state=RasterState(),external=None,technique=None,
                *,written_pixels=None,sampler_slots=None,observe=None,trace_pixels=(),target_generations=None,
                material_program=None):
        geometry.validate()
        pending_coverage = written_pixels.copy() if written_pixels is not None else None
        copies={}
        for target in self.targets.values():
            if target not in copies:
                copies[target]=target.copy()
        colors={name:copies[target] for name,target in self.targets.items()}
        depth_copies={}
        for target in self.depths.values():
            if target not in depth_copies:
                depth_copies[target]=target.copy()
        depths={name:depth_copies[target] for name,target in self.depths.items()}
        feedback, reflected, dead_reads = feedback_profile(self.program)
        slots = dict(reflected)
        for key, authored in (sampler_slots or {}).items():
            slots[key] = {**slots.get(key, {}), **authored}
        env=RasterEnvironment(self.program,state,self.textures,colors,images,slots)
        env.capture_sample_failures = observe is not None
        pass_profiles = any(key.startswith("pass:") for key in env.sampler_slots)
        env.divisions = observe is not None and trace_divisions.get()
        starting_generations = None
        generations = None
        if target_generations is not None:
            starting_generations = {copy: target_generations.get(target, 0) for target, copy in copies.items()}
            generations = starting_generations.copy()
        elif observe is not None or trace_pixels:
            generations = {}
        env.target_generations = generations
        target_names={0:''};depth_name='';clear_color=[0,0,0,0];clear_depth=1;clear_stencil=0
        raster_state=initial_state;trace=[];stats=[]
        blend_authored = False
        values={**state.params,**state.controls}
        for operation in fx_plan_operations(self.program,subset,values,technique=technique):
            trace.append(dict(kind=operation.kind,value=operation.value if operation.kind!='states' else dict(operation.value),
                              pass_name=operation.draw.fx_pass.name if operation.draw else operation.pass_name or None,
                              loop_values=dict(operation.loop_values)))
            if operation.kind=='states':
                try:raster_state=raster_state.apply(operation.value)
                except FxUnsupported as error:
                    raise FxUnsupported(f'Pass {operation.pass_name!r}: {error}') from error
                blend_authored |= 'alphablendenable' in operation.value
            elif operation.kind=='color_target':
                slot,name=operation.value
                if name not in colors:raise FxUnsupported(f'Unknown color target {name!r}.')
                if slot and not name:target_names.pop(slot,None)
                else:target_names[slot]=name
            elif operation.kind=='depth_target':
                depth_name=operation.value
                if depth_name not in depths:raise FxUnsupported(f'Unknown depth target {depth_name!r}.')
            elif operation.kind in ('clearsetcolor','clearsetdepth','clearsetstencil'):
                backend=FxNumpyBackend(np.float32);ex=FxExec(self.program,backend,env)
                value=ex.global_value(operation.value)
                if operation.kind=='clearsetcolor':
                    if fx_count(value.t[1])!=4:raise FxUnsupported('ClearSetColor requires a float4 global.')
                    clear_color=[float(v) for v in value.c]
                elif operation.kind=='clearsetdepth':clear_depth=float(value.c[0])
                else:
                    if not fx_is_numeric(value.t) or fx_count(value.t[1]) != 1 or not np.isfinite(value.c[0]):
                        raise FxUnsupported('ClearSetStencil requires a finite scalar global.')
                    clear_stencil=int(value.c[0]) & 255
            elif operation.kind=='clear_color':
                trace[-1]['color'] = clear_color
                trace[-1]['targets'] = dict(target_names)
                for name in target_names.values():
                    target=colors[name]
                    target.clear(clear_color)
                    env.target_images.pop(target,None)
            elif operation.kind=='clear_depth':
                trace[-1]['depth'] = clear_depth
                trace[-1]['target'] = depth_name
                depths[depth_name].clear(clear_depth)
            elif operation.kind=='clear_stencil':
                trace[-1]['stencil'] = clear_stencil
                trace[-1]['target'] = depth_name
                depths[depth_name].clear_stencil(clear_stencil)
            elif operation.kind=='external':
                if external is None:raise FxUnsupported('ScriptExternal needs an actual scene-draw callback.')
                attachments={slot:colors[name] for slot,name in target_names.items()}
                external(operation.value, attachments, depths[depth_name], copies, depth_copies)
                env.target_images.clear()
            elif operation.kind=='draw':
                draw=operation.draw;target=colors[target_names[0]]
                if pass_profiles or feedback or dead_reads:
                    technique_index = self.program.techniques.index(draw.technique)
                    pass_index = draw.technique.passes.index(draw.fx_pass)
                    env.dead_sampler_reads = dead_reads.get((technique_index, pass_index), ())
                if pass_profiles:
                    env.pass_sampler_slots = {
                        stage: env.sampler_slots.get(pass_sampler_key(technique_index, pass_index, stage), {})
                        for stage in ("vs", "ps")
                    }
                draw_state = raster_state
                if self.nuke_smoke_defaults and draw.fx_pass.name == 'Gaussian_Y' and target_names[0] == 'ScnMap':
                    # The original vertical pass inherits this native alpha test.
                    draw_state = replace(raster_state, alpha_test=True, alpha_func='GREATER', alpha_ref=1)
                if self.water_puddle_defaults and not target_names[0]:
                    if draw.fx_pass.name == 'MirrorTest':
                        # Native MME discards the stock pass's transparent output.
                        draw_state = replace(raster_state, alpha_test=True, alpha_func='GREATER', alpha_ref=0)
                    elif draw.technique.name == 'WaterTec' and draw.fx_pass.name == 'MainPass':
                        # The native ordinary pass uses scene depth and keeps the greater alpha.
                        draw_state = replace(raster_state, depth_test=initial_state.depth_test,
                                             depth_write=initial_state.depth_write, depth_func=initial_state.depth_func,
                                             blend=True, source_blend='SRCALPHA', destination_blend='INVSRCALPHA', blend_op='ADD',
                                             separate_alpha=True, source_alpha='ONE', destination_alpha='ONE', alpha_op='MAX')
                overrides=dict(operation.loop_values)
                if draw.kind=='buffer':
                    # Integer-position native buffer UVs are produced by the
                    # viewport mapping; shader half-texel offsets remain live.
                    inputs={'POSITION0':np.array([[-1,1,0,1],[1,1,0,1],[1,-1,0,1],[-1,-1,0,1]],dtype=np.float32),
                            'TEXCOORD0':np.array([[0,0],[1,0],[1,1],[0,1]],dtype=np.float32)}
                    stream=GeometryStream(inputs,np.array([[0,1,2],[0,2,3]]))
                else:stream=geometry
                attachments = {slot: colors[name] for slot, name in target_names.items()}
                env.bound_targets=attachments
                env.feedback_images.clear()
                if feedback:
                    for stage, sampler, register, name, slot in feedback.get((technique_index, pass_index), ()):
                        source = colors[name]
                        if attachments.get(slot) is source:
                            env.feedback_images[stage, sampler, register, name] = target_image(
                                source, name, snapshot=True)
                env.sampled_targets.clear()
                env.failed_sample = None
                env.stage="vs"
                vertex_shader, pixel_shader = operation.shader_entries
                draw_details = None
                if observe is not None:
                    draw_details = dict(vertex_shader=vertex_shader, pixel_shader=pixel_shader,
                                        vertex_layout={name: list(value.shape) for name, value in stream.inputs.items()},
                                        input_triangles=len(stream.triangles))
                fixed_function = vertex_shader is None and pixel_shader is None
                draw_env = env
                draw_overrides = overrides
                try:
                    if fixed_function:
                        if (material_program is None or draw.kind != 'geometry' or set(attachments) != {0}
                                or draw.fx_pass.vs_set or draw.fx_pass.ps_set):
                            raise FxUnsupported(f'Pass {draw.fx_pass.name!r} in technique {draw.technique.name!r} '
                                                f'requires a fixed-function {draw.kind} draw.')
                        if not blend_authored and not raster_state.blend:
                            # The base draw supplies blend enable when the effect leaves it unset.
                            raster_state = draw_state = replace(raster_state, blend=True)
                        image = state.material.get('image')
                        toon = state.material.get('toon_image')
                        accessory_lighting = state.material.get('accessory_lighting', False)
                        fallback = next(t for t in material_program.techniques
                                        if fx_annotation(t, 'UseTexture', material_program) == (image is not None)
                                        and fx_annotation(t, 'UseToon', material_program, False) == (toon is not None)
                                        and fx_annotation(t, 'UseAccessoryLighting', material_program, False)
                                        == accessory_lighting)
                        vertex_shader, pixel_shader = fallback.passes[0].vs, fallback.passes[0].ps
                        draw_state_values = shallow_copy(state)
                        draw_state_values.light_dir = state.material.get('world_light_ray', state.light_dir)
                        fallback_images = {name: value for name, value in (('BaseMap', image), ('ToonMap', toon))
                                           if value is not None}
                        draw_env = RasterEnvironment(material_program, draw_state_values, self.textures, {},
                                                     fallback_images)
                        draw_env.bound_targets = attachments
                        draw_env.target_generations = generations
                        draw_env.capture_sample_failures = env.capture_sample_failures
                        draw_overrides = {}
                        if draw_details is not None:
                            draw_details['material_fallback'] = fallback.name
                    positions, varyings = self._run_vertex(vertex_shader, draw_env, stream, draw_overrides)
                except FxError as error:
                    if observe is not None:
                        if draw_env.failed_sample is not None:
                            draw_details['failed_sample'] = draw_env.failed_sample
                        observe(dict(trace[-1], kind='draw-failed', stage='fixed' if fixed_function else 'vs',
                                     operation_index=len(trace) - 1, bindings=dict(target_names),
                                     depth_target=depth_name, raster_state=asdict(draw_state),
                                     error=str(error), error_type=type(error).__name__, **draw_details),
                                attachments, depths[depth_name])
                    raise
                if draw_details is not None:
                    draw_details['varying_layout'] = {name: list(value.shape) for name, value in varyings.items()}
                def shade(inputs):
                    n=len(next(iter(inputs.values())))
                    count=inputs.fragment_count
                    draw_env.fragment_lanes=(count,inputs.derivative_signs) if inputs.derivative_signs is not None else None
                    draw_env.stage="ps"
                    draw_env.trace_hits=inputs.trace_hits
                    try:outputs,discard=self._run_shader(pixel_shader,draw_env,inputs,draw_overrides)
                    finally:
                        draw_env.fragment_lanes=None
                        draw_env.trace_hits=None
                    result={int(name[5:]):columns(value,n)[:count] for name,value in outputs.items() if name.startswith('COLOR') and name[5:].isdigit()}
                    depth_value=outputs.get('DEPTH',outputs.get('DEPTH0'))
                    pixel_depth=np.broadcast_to(depth_value.c[0],(n,))[:count] if depth_value is not None else None
                    return result,np.broadcast_to(discard,(n,))[:count],pixel_depth
                raster=Rasterizer(target.width,target.height,derivatives=True,buffer=draw.kind=='buffer')
                fragments = [] if trace_pixels else None
                coverage = None
                if observe is not None:
                    shape = (target.samples, target.height, target.width)
                    coverage = {name: np.zeros(shape, dtype=bool)
                                for name in ("rasterized", "passed", *(f"write_{slot}" for slot in attachments))}
                try:
                    raster.draw(positions,varyings,stream.triangles,shade,attachments,
                                depths[depth_name],draw_state,
                                written_pixels=pending_coverage if not target_names[0] else None,
                                trace_pixels=trace_pixels, fragments=fragments, coverage=coverage)
                except FxError as error:
                    if observe is not None:
                        event = dict(trace[-1], kind='draw-failed', operation_index=len(trace) - 1,
                                     bindings=dict(target_names), depth_target=depth_name,
                                     raster_state=asdict(draw_state), stats=raster.stats,
                                     fragments=fragments, coverage=coverage, error=str(error),
                                     error_type=type(error).__name__, **draw_details)
                        if draw_env.failed_sample is not None:
                            event['failed_sample'] = draw_env.failed_sample
                        if raster.nonfinite is not None:
                            event['nonfinite'] = raster.nonfinite
                        elif not np.isfinite(positions).all():
                            visible = potentially_visible(positions, stream.triangles)
                            indices = np.unique(stream.triangles[visible])
                            nonfinite = np.argwhere(~np.isfinite(positions[indices]))
                            if len(nonfinite):
                                row, component = nonfinite[0]
                                vertex = indices[row]
                                event['nonfinite'] = dict(
                                    stage='vs', vertex=int(vertex), component=int(component),
                                    position=positions[vertex].tolist(),
                                    inputs={name: value[vertex].tolist() for name, value in stream.inputs.items()})
                        observe(event, attachments, depths[depth_name])
                    raise
                for written in attachments.values():
                    env.target_images.pop(written,None)
                stats.append(dict(pass_name=draw.fx_pass.name,kind=draw.kind,target=target_names[0],
                                  viewport=(target.width,target.height),format=target.format,
                                  depth_target=depth_name,bindings=dict(target_names),
                                  sampled_targets=list(draw_env.sampled_targets.values()),
                                  loop_values=overrides,**raster.stats))
            if generations is not None and operation.kind in ('draw', 'clear_color', 'external'):
                for attachment in {colors[name] for name in target_names.values()}:
                    generations[attachment] = generations.get(attachment, 0) + 1
            if observe is not None and operation.kind in ('draw', 'clear_color', 'clear_depth', 'clear_stencil', 'external'):
                event = dict(trace[-1], operation_index=len(trace) - 1, bindings=dict(target_names),
                             depth_target=depth_name,
                             color_generations={slot: generations.get(colors[name], 0) for slot, name in target_names.items()})
                if operation.kind == 'draw':
                    event.update(draw_details)
                    event['raster_state'] = asdict(draw_state)
                    event['stats'] = stats[-1]
                    event['coverage'] = coverage
                    if env.division_witness is not None:
                        event['division_witness'] = env.division_witness
                        # Retain the first witness for this execution without publishing it on later passes.
                        env.divisions = False
                        env.division_witness = None
                    if trace_pixels:
                        triangles = np.asarray(stream.triangles)
                        for hit in fragments:
                            corners = triangles[hit['primitive']]
                            hit['source_positions'] = stream.inputs['POSITION0'][corners].tolist()
                            if '_INDEX' in stream.inputs:
                                hit['source_vertex_indices'] = stream.inputs['_INDEX'][corners].reshape(-1).tolist()
                        covered = {tuple(hit['xy']) for hit in fragments}
                        event['pixels'] = [dict(xy=[x, y], covered=(x, y) in covered,
                                                inside=0 <= x < target.width and 0 <= y < target.height)
                                           for x, y in trace_pixels]
                        event['fragments'] = fragments
                observe(event, {slot: colors[name] for slot, name in target_names.items()}, depths[depth_name])
        # Commit only when every shader/state/resource operation succeeds.
        for target,copy in copies.items():target.storage[:]=copy.storage
        if target_generations is not None:
            for target, copy in copies.items():
                writes = generations[copy] - starting_generations[copy]
                if writes:
                    target_generations[target] = target_generations.get(target, 0) + writes
        for target,copy in depth_copies.items():target.restore((copy.storage,copy.stencil_storage))
        if written_pixels is not None:
            written_pixels[:] = pending_coverage
        self.last_operations,self.last_stats=trace,stats
        return self.targets['']
