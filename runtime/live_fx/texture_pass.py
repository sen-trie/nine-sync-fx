"""Evaluate texture-only FX buffer passes through the NumPy interpreter."""
from types import SimpleNamespace

import numpy as np

from ...fx.annotations import fx_annotation, fx_const_value
from ...fx.entry import fx_entry, fx_run_entry
from ...fx.errors import FxUnsupported
from ...fx.interp.executor import FxExec
from ...fx.interp.numpy_backend import FxD3D9PixelBackend, FxNumpyBackend
from ...fx.params import fx_vs_globals
from ...fx.semantics import fx_is_render_target, fx_sampler_texture_global, fx_value_from_list
from ...fx.textures import FxNumpyEnv, FxTextureStore, fx_border_color
from ...fx.types import FxMissingInput, FxValue, fx_count, fx_is_numeric
from ...fx.volume import FxVolume

from .raster import ColorTarget, DepthTarget, MIP_FORMATS, RasterInputs, RasterState, Rasterizer


def columns(value, count):
    if not fx_is_numeric(value.t):
        raise FxUnsupported('Raster streams require numeric shader outputs.')
    return np.column_stack([np.broadcast_to(np.asarray(channel, dtype=np.float32), (count,))
                            for channel in value.c])


class RasterEnvironment(FxNumpyEnv):
    def __init__(self, program, state, textures, images=None):
        super().__init__(program,state,textures)
        self.images = images or {}
        self.fragment_lanes = None
        self.stage = "vs"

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
        return super().global_value(ex, g)

    def screen_derivative(self, value, axis, *, coarse=False):
        if self.fragment_lanes is None:
            return np.float32(0)
        if axis == "width":
            return (np.abs(self.screen_derivative(value, "x", coarse=coarse))
                    + np.abs(self.screen_derivative(value, "y", coarse=coarse)))
        count, signs = self.fragment_lanes
        if signs is None:
            tl, tr, bl, br = np.broadcast_to(value, (count,)).reshape(4, -1)
            if axis == "x":
                a, b = tr - tl, br - bl
                lanes = (a, a, b, b)
            else:
                a, b = bl - tl, br - tr
                lanes = (a, b, a, b)
            return np.tile(a.astype(np.float64), 4) if coarse else np.concatenate(lanes).astype(np.float32)
        x_sign, y_sign = signs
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
        return output

    def _derivatives(self,u,v,lod,w=None):
        if lod is not None or self.fragment_lanes is None:
            return None
        # Native implicit LOD uses the top row and left column of a quad.
        values = (u, v) if w is None else (u, v, w)
        return tuple(self.screen_derivative(value, axis, coarse=True)
                     for axis in ("x", "y") for value in values)

    def _read_image(self, image, info, u, v, lod):
        border = (fx_border_color(self.program, info)
                  if info and 'BORDER' in (info.state('addressu'), info.state('addressv')) else (0.,) * 4)
        return image.sample_filtered(u, v, info, lod, self._derivatives(u, v, lod),
                                     dtype=np.float32, stage=self.stage, border_color=border)

    def sample_volume(self, ex, info, u, v, w, lod):
        return self.sample(ex, info, u, v, lod, w=w)

    def _read_volume(self, image, info, u, v, w, lod):
        derivatives = self._derivatives(u, v, lod, w)
        gradients = (derivatives[:3], derivatives[3:]) if derivatives is not None else None
        border = (fx_border_color(self.program, info)
                  if any(info.state('address' + axis) == 'BORDER' for axis in 'uvw') else (0.,) * 4)
        return image.sample_filtered((u, v, w), info, lod, gradients, stage=self.stage, border_color=border)

    def sample(self,ex,info,u,v,lod,*,w=None):
        texture = fx_sampler_texture_global(self.program, info)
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
                raise FxUnsupported(f'Cannot read texture {requested!r} for sampler {info.name!r}: {cause}') from cause
        if callable(image):
            image = image()
        if w is not None:
            if not isinstance(image, FxVolume):
                raise FxUnsupported(f'Volume sampling requires a loaded DDS volume for {info.name!r}.')
            return self._read_volume(image, info, u, v, w, lod)
        if isinstance(image, FxVolume):
            raise FxUnsupported(f'DDS volume {image.path!r} requires a volume texture sample.')
        if image is None:
            return [ex.B.const(0.)]*4
        return self._read_image(image, info, u, v, lod)


def _color_target(program, name, viewport):
    target = program.globals[name]
    fields = {key.casefold() for key in target.ann}
    width, height = viewport
    ratio = fx_annotation(target, 'ViewPortRatio', program, None)
    if 'dimensions' in fields:
        dimensions = fx_annotation(target, 'Dimensions', program)
        if isinstance(dimensions, (int, float)):
            dimensions = [dimensions, dimensions]
        if not isinstance(dimensions, list) or len(dimensions) != 2 or any(
                not np.isfinite(size) or size <= 0 or size % 1 for size in dimensions):
            raise FxUnsupported(f'Render target {name!r} requires two positive integer Dimensions.')
        if fields & {'width', 'height', 'depth', 'viewportratio'}:
            raise FxUnsupported(f'Render target {name!r} mixes Dimensions with another size annotation.')
        width, height = map(int, dimensions)
    elif ratio is not None:
        x, y = (ratio, ratio) if np.ndim(ratio) == 0 else ratio
        width, height = max(1, int(width * x)), max(1, int(height * y))
    else:
        width = int(fx_annotation(target, 'Width', program, width))
        height = int(fx_annotation(target, 'Height', program, height))
    if fx_annotation(target, 'AntiAlias', program, False):
        raise FxUnsupported(f'Texture buffer {name!r} requires a single-sample target.')
    format_ = str(fx_annotation(target, 'Format', program, 'A8R8G8B8')).upper().removeprefix('D3DFMT_')
    levels = next((fx_const_value(program, node) for key, node in target.ann.items()
                   if key.casefold() == 'miplevels'), 1)
    if not isinstance(levels, (int, float)) or not np.isfinite(levels) or levels < 0 or levels % 1:
        raise FxUnsupported(f'Render target {name!r} needs a nonnegative integer MipLevels annotation.')
    maximum = max(width, height).bit_length()
    levels = int(levels) or maximum
    if levels > maximum:
        raise FxUnsupported(f'Render target {name!r} requests {levels} mip levels. {width}x{height} supports at most {maximum}.')
    if levels > 1 and format_ not in MIP_FORMATS:
        raise FxUnsupported(f'Render target {name!r} uses unverified mip generation for {format_}.')
    return ColorTarget(width, height, format_, levels)


def _uv_axis(start, end, size):
    """Accept only planes whose float32 rounding is unambiguous."""
    if not 0 <= start <= end <= 2:
        return None
    values = float(start) + np.arange(size, dtype=np.float64) * ((float(end) - float(start)) / size)
    rounded = values.astype(np.float32)
    # The general path interpolates in float64 before the shader reads float32.
    # Avoid half-way cases where changing the operation order could flip a bit.
    adjacent = np.nextafter(rounded, np.where(values < rounded, -np.inf, np.inf).astype(np.float32))
    midpoint = (rounded.astype(np.float64) + adjacent) * .5
    if np.any((values != 0) & (np.abs(values - midpoint) < 1e-13)):
        return None
    return rounded


class _QuadRasterizer(Rasterizer):
    """Shade each 2x2 buffer quad once, including all four derivative lanes."""

    def fragments(self, positions, varyings, indices, state, sample_offset=(0, 0), *, trace_pixels=()):
        w, h = self.width, self.height
        uv = varyings.get("TEXCOORD0")
        if (not trace_pixels and sample_offset == (0, 0) and not (w % 2 or h % 2)
                and w * h <= 2**40 and (w & (w - 1) or h & (h - 1))
                and state.fill == "SOLID" and state.cull == "NONE"
                and not state.depth_bias and not state.slope_bias
                and np.array_equal(positions, [[-1, 1, 0, 1], [1, 1, 0, 1], [1, -1, 0, 1], [-1, -1, 0, 1]])
                and np.array_equal(indices, [[0, 1, 2], [0, 2, 3]])
                and len(varyings) == 1 and uv is not None and uv.shape == (4, 2)
                and np.array_equal(uv[[0, 1], 0], uv[[3, 2], 0])
                and np.array_equal(uv[[0, 3], 1], uv[[1, 2], 1])):
            u = _uv_axis(uv[0, 0], uv[1, 0], w)
            v = _uv_axis(uv[0, 1], uv[3, 1], h)
            if u is not None and v is not None:
                yield from self._tiles(u, v)
                return
        yield from super().fragments(positions, varyings, indices, state, sample_offset, trace_pixels=trace_pixels)

    def _tiles(self, u, v):
        self.stats["input_triangles"] += 2
        self.stats["clipped_triangles"] += 2
        w, h = self.width, self.height
        # Lane-major TL, TR, BL, BR. Shader input and render-target writes
        # retain their normal semantics, including alpha/depth/discard tests.
        rows = max(2, (self.fragment_batch // w) & ~1)
        for first in range(0, h, rows):
            x, y = np.meshgrid(np.arange(0, w, 2), np.arange(first, min(first + rows, h), 2))
            x, y = x.ravel(), y.ravel()
            x = np.concatenate((x, x + 1, x, x + 1))
            y = np.concatenate((y, y, y + 1, y + 1))
            pos = np.empty((len(x), 4), dtype=np.float32)
            pos[:, 0], pos[:, 1], pos[:, 2], pos[:, 3] = x, y, 0, 1
            inputs = RasterInputs(TEXCOORD0=np.column_stack((u[x], v[y])), POSITION0=pos,
                                  VPOS=pos, VFACE=np.ones((len(x), 1), dtype=np.float32))
            inputs.fragment_count = len(x)
            inputs.derivative_signs = None
            inputs.packed_quads = True
            inputs.trace_hits = {}
            yield x, y, pos[:, 2], inputs


class TexturePass:
    def __init__(self, program, state, images):
        self.env = RasterEnvironment(program, state, FxTextureStore(program, self._missing_image), images)

    @staticmethod
    def _missing_image(path):
        raise FxUnsupported(f'No texture was supplied for {path!r}.')

    def execute(self, name, writer, viewport):
        target = _color_target(self.env.program, name, viewport)
        state = RasterState(depth_test=False, depth_write=False).apply(writer.states)
        # Integer-position buffer UVs come from the viewport mapping.
        inputs = {
            'POSITION0': np.array([[-1, 1, 0, 1], [1, 1, 0, 1], [1, -1, 0, 1], [-1, -1, 0, 1]], dtype=np.float32),
            'TEXCOORD0': np.array([[0, 0], [1, 0], [1, 1], [0, 1]], dtype=np.float32),
        }
        triangles = np.array([[0, 1, 2], [0, 2, 3]])
        self.env.stage = 'vs'
        positions, varyings = self._run_vertex(writer.vs, inputs)

        def shade(inputs):
            count = inputs.fragment_count
            lanes = len(next(iter(inputs.values())))
            if inputs.derivative_signs is not None or getattr(inputs, "packed_quads", False):
                self.env.fragment_lanes = (count, inputs.derivative_signs)
            self.env.stage = 'ps'
            try:
                outputs, discard = self._run_shader(writer.ps, inputs)
            finally:
                self.env.fragment_lanes = None
            colors = {int(key[5:]): columns(value, lanes)[:count] for key, value in outputs.items()
                      if key.startswith('COLOR') and key[5:].isdigit()}
            depth = outputs.get('DEPTH', outputs.get('DEPTH0'))
            pixel_depth = np.broadcast_to(depth.c[0], (lanes,))[:count] if depth is not None else None
            return colors, np.broadcast_to(discard, (lanes,))[:count], pixel_depth

        raster = _QuadRasterizer(target.width, target.height, derivatives=True, buffer=True)
        raster.draw(positions, varyings, triangles, shade, {0: target}, DepthTarget(target.width, target.height), state)
        if raster.stats["passing_fragments"] != target.width * target.height:
            raise FxUnsupported(f"Buffer pass {writer.name} changes the full-screen raster coverage.")
        return target

    def _run_shader(self, compiled, inputs):
        env = self.env
        program = env.program
        function, args = fx_entry(program, compiled)
        if function is None:
            raise FxUnsupported('A texture buffer pass requires an explicit shader entry point.')
        # Explicit registers remain reserved even when unused. Automatic samplers
        # are allocated for this shader, rather than for every pass in the effect.
        env.sampler_names = fx_vs_globals(program, [SimpleNamespace(vs=compiled)], stages=("vs",))
        profile = compiled[1].lower()
        backend_type = FxD3D9PixelBackend if profile.startswith(('ps_2_', 'ps_3_')) else FxNumpyBackend
        ex = FxExec(program, backend_type(np.float32), env)

        def input_error(message, width):
            available = ", ".join(f"{name}[{values.shape[1]}]" for name, values in sorted(inputs.items()))
            return FxUnsupported(f"{message}\n{compiled[1]} {function.name} requested {width} components. "
                                 f"Available streams: {available or '(none)'}")

        def read(semantic, t):
            width = fx_count(t[1])
            if semantic not in inputs:
                return FxMissingInput(t, lambda: input_error(f'Raster shader input {semantic!r} is unavailable.', width))
            array = np.asarray(inputs[semantic], dtype=np.float32)
            if array.shape[1] < width:
                # Direct3D 9 fills unused components in a present register
                # with 0,0,0,1. Entirely absent registers remain unresolved.
                if not profile.startswith(('vs_', 'ps_2_', 'ps_3_')) or width > 4:
                    return FxMissingInput(t, lambda: input_error(f'Raster input {semantic} has insufficient components.', width))
                padded = np.zeros((len(array), width), dtype=np.float32)
                if width == 4:
                    padded[:, 3] = 1
                padded[:, :array.shape[1]] = array
                array = padded
            return FxValue(('f', (array.shape[1],)), [array[:, i] for i in range(array.shape[1])])
        outputs = fx_run_entry(ex, function, args, read)
        return outputs, ex.discard

    def _run_vertex(self, compiled, inputs):
        vertex, discard = self._run_shader(compiled, inputs)
        if np.any(discard):
            raise FxUnsupported('A vertex-stage discard has no defined D3D9 raster meaning.')
        if 'POSITION0' not in vertex:
            raise FxUnsupported('The vertex shader must output POSITION0.')
        count = len(inputs['POSITION0'])
        positions = columns(vertex.pop('POSITION0'), count)
        if positions.shape[1] != 4:
            raise FxUnsupported('Raster POSITION0 must have four components.')
        return positions, {name: columns(value, count) for name, value in vertex.items()}
