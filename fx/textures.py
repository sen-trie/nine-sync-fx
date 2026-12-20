import ntpath
import os
import re
from pathlib import Path, PureWindowsPath

import numpy as np

from .errors import FxError, FxUnsupported
from .annotations import fx_annotation, fx_const_value
from .lexer import fx_tokenize
from .parser import FxParser
from .semantics import (
    fx_classify_global,
    fx_is_render_target,
    fx_sampler_texture_global,
    fx_value_from_list,
)
from .types import (
    fx_is_numeric,
    fx_resolve_type,
)


def native_anisotropy_enabled():
    return os.name == 'nt' and os.environ.get('NINESYNC_D3D9_ANISOTROPY') == '1'


def _d3d9_linear_footprint(du_dx, dv_dx, du_dy, dv_dy):
    # Approximate the measured isotropic sampler footprint in texels. It checks
    # both screen axes and the sum and difference of their gradient vectors.
    def length(x, y):
        x, y = np.abs(x), np.abs(y)
        return np.maximum(x, y) + (11 / 32) * np.minimum(x, y)

    axes = np.maximum(length(du_dx, dv_dx), length(du_dy, dv_dy))
    diagonals = np.maximum(length(du_dx + du_dy, dv_dx + dv_dy), length(du_dx - du_dy, dv_dx - dv_dy))
    return np.maximum(axes, (11 / 16) * diagonals)


def address_index(i, n, mode):
    if mode == "BORDER":
        return np.clip(i, 0, n - 1), (i < 0) | (i >= n)
    if mode == "CLAMP":
        return np.clip(i, 0, n - 1), False
    if mode == "MIRROR":
        period = np.mod(i, 2 * n)
        return np.where(period >= n, 2 * n - 1 - period, period), False
    if n & (n - 1) == 0:
        return np.bitwise_and(i, n - 1), False
    return np.mod(i, n), False


def fx_border_color(program, sampler):
    tokens = sampler.states.get('bordercolor')
    if tokens is None:
        return (0., 0., 0., 0.)
    key = tuple(tokens) if isinstance(tokens, list) else (str(tokens),)
    cache = program.__dict__.setdefault('_sampler_border_colors', {})
    if key not in cache:
        try:
            parser = FxParser(fx_tokenize(' '.join(key)), program)
            value = fx_const_value(program, parser.parse_assign())
            if parser.kind != 'eof' or not isinstance(value, (float, list)) or not np.isfinite(value).all():
                raise ValueError('expected a finite constant')
            if isinstance(value, list):
                if len(value) != 4:
                    raise ValueError('expected four components')
                # D3DX9 converts vector BorderColor through its first component,
                # truncated to an integer and clamped to red in [0, 1].
                code = min(1, max(0, int(value[0]))) * 0x00ff0000
            else:
                code = int(value) & 0xffffffff
        except (FxError, ValueError) as error:
            raise FxUnsupported(f'Invalid BorderColor for sampler {sampler.name!r}: {error}.') from error
        cache[key] = tuple(((code >> shift) & 255) / 255 for shift in (16, 8, 0, 24))
    return cache[key]


# Float RGBA pixels with HLSL-style point/bilinear sampling and texture addressing.
class FxImage:
    __slots__ = ("pixels", "width", "height", "path", "single", "mips",
                 "mip_levels", "reduce_mip", "d3d9_format")

    def __init__(self, pixels, path, *, mip_levels=None, reduce_mip=None, d3d9_format=None):
        self.pixels = pixels
        self.height, self.width = pixels.shape[:2]
        self.path = path
        self.single = None
        self.mips = [self]
        self.mip_levels = mip_levels
        self.reduce_mip = reduce_mip
        self.d3d9_format = d3d9_format

    # Vectorised over u/v arrays; bilinear uses texel centres (the -0.5 offset) like the GPU does. Coordinates
    # are always worked out in float64. A float32 caller gets point samples from a float32 copy of the
    # pixels, the same values its next operation would have cast them to.
    def sample(self, u, v, point, address, dtype=np.float64, *, border_color=(0., 0., 0., 0.)):
        u = np.array(u, dtype=np.float64)
        v = np.array(v, dtype=np.float64)
        np.nan_to_num(u, copy=False)
        np.nan_to_num(v, copy=False)
        shape = np.broadcast(u, v).shape
        u = np.broadcast_to(u, shape)
        v = np.broadcast_to(v, shape)
        w, h = self.width, self.height

        address_u, address_v = (address, address) if isinstance(address, str) else address
        border_u, border_v = address_u == 'BORDER', address_v == 'BORDER'
        if border_u:
            u = np.clip(u, -1, 2)
        if border_v:
            v = np.clip(v, -1, 2)

        def tap(pixels, x, y):
            xi, outside_x = x
            yi, outside_y = y
            value = pixels[yi, xi]
            if not (border_u or border_v):
                return value
            outside = outside_x | outside_y
            return np.where(outside[..., None], np.asarray(border_color, dtype=pixels.dtype), value)

        if point:
            x = address_index(np.floor(u * w).astype(np.int64), w, address_u)
            y = address_index(np.floor(v * h).astype(np.int64), h, address_v)
            if dtype == np.float32:
                if self.single is None:
                    self.single = self.pixels.astype(np.float32)
                texel = tap(self.single, x, y)
                if texel.ndim == 1:
                    return [np.float32(texel[k]) for k in range(4)]
                return [texel[..., k] for k in range(4)]
            texel = tap(self.pixels, x, y)
        else:
            fx = u * w - 0.5
            fy = v * h - 0.5
            x0 = np.floor(fx)
            y0 = np.floor(fy)
            tx = (fx - x0)[..., None]
            ty = (fy - y0)[..., None]
            x0 = x0.astype(np.int64)
            y0 = y0.astype(np.int64)
            xa, xb = address_index(x0, w, address_u), address_index(x0 + 1, w, address_u)
            ya, yb = address_index(y0, h, address_v), address_index(y0 + 1, h, address_v)
            p = self.pixels
            upper = tap(p, xa, ya) * (1 - tx) + tap(p, xb, ya) * tx
            lower = tap(p, xa, yb) * (1 - tx) + tap(p, xb, yb) * tx
            texel = upper * (1 - ty) + lower * ty
        texel = np.asarray(texel, dtype=np.float64)
        if texel.ndim == 1:
            return [np.float64(texel[k]) for k in range(4)]
        return [texel[..., k] for k in range(4)]


    def d3dx_png_upload(self, *, material_texture=False):
        """Create the native-sized base and byte-quantized PNG mip chain."""
        rounding = 1 if material_texture else 2

        def reduce_mip(pixels):
            # Source bytes and power-of-two extents give exact quarter-byte
            # sums. Material uploads mostly round half ties down in native
            # captures, while effect resources round them up.
            quarters = np.rint(FxImage._area_mip(pixels) * 1020)
            return (np.floor((quarters + rounding) / 4) / 255).astype(np.float32)

        target_width = 1 << (self.width - 1).bit_length()
        target_height = 1 << (self.height - 1).bit_length()
        if (target_width, target_height) == (self.width, self.height):
            return FxImage(self.pixels, self.path, reduce_mip=reduce_mip, d3d9_format="A8R8G8B8")
        pixels = np.asarray(self.pixels, dtype=np.float32)
        for axis, size in ((1, target_width), (0, target_height)):
            original = pixels.shape[axis]
            if original == size:
                continue
            position = (np.arange(size, dtype=np.float32) + .5) * (original / size) - .5
            left = np.floor(position).astype(np.intp)
            shape = [1] * pixels.ndim
            shape[axis] = size
            fraction = (position - left).astype(np.float32).reshape(shape)
            lower = np.take(pixels, left.clip(0, original - 1), axis=axis)
            upper = np.take(pixels, (left + 1).clip(0, original - 1), axis=axis)
            pixels = lower + fraction * (upper - lower)
        # Native upload stores its resampled base in an 8-bit texture. The
        # device's triangle filter and dither still leave small byte residuals.
        pixels = np.floor(pixels * 255 + .5) / 255
        return FxImage(pixels, self.path, reduce_mip=reduce_mip, d3d9_format="A8R8G8B8")

    # Area averaging retains odd-size edges and signed numeric channels in encoded space.
    def mip_chain(self):
        if len(self.mips) > 1 or max(self.width, self.height) == 1:
            return self.mips
        pixels = self.pixels
        level_count = self.mip_levels or max(self.width, self.height).bit_length()
        reduce = self.reduce_mip or self._area_mip
        while len(self.mips) < level_count:
            pixels = reduce(pixels)
            self.mips.append(FxImage(pixels, self.path))
        return self.mips

    @staticmethod
    def _area_mip(pixels):
        for axis in (0, 1):
            size = pixels.shape[axis]
            if size == 1:
                continue
            count = size // 2
            scale = size / count
            start = np.arange(count) * scale
            first = np.floor(start).astype(np.int64)
            shape = [1] * pixels.ndim
            shape[axis] = count
            reduced = None
            for offset in range(int(np.ceil(scale)) + 1):
                indices = first + offset
                weights = np.maximum(0, np.minimum(start + scale, indices + 1) - np.maximum(start, indices)) / scale
                values = np.take(pixels, np.minimum(indices, size - 1), axis=axis) * weights.reshape(shape)
                reduced = values if reduced is None else reduced + values
            pixels = reduced
        return pixels

    # Explicit LOD bypasses footprint selection; implicit magnification keeps the MAG filter.
    def sample_filtered(self, u, v, info, lod=None, derivatives=None, dtype=np.float64, *, stage="ps", observe=None,
                        border_color=(0., 0., 0., 0.)):
        state = info.state if info else lambda key, default='': default
        default_filter, default_mip = info.defaults(stage) if info else (('POINT', 'NONE') if stage == 'vs' else ('LINEAR', 'LINEAR'))
        # Explicit pixel LOD has no footprint for anisotropic filtering. Native
        # readouts of initialized slots use linear spatial filtering here.
        if default_filter is None and lod is not None and info.native_slot in ("MMD", "MMD_NONZERO", 0, 1, 2):
            default_filter = 'LINEAR'
        mip = state('mipfilter', state('filter', default_mip))
        if mip is None:
            raise FxUnsupported(f'Sampler {info.name!r} has an ambiguous native register; specify its mip filter explicitly.')
        single_level = self.mip_levels == 1 or max(self.width, self.height) == 1
        # Native D3D9Ex pixel readbacks used the same mip interpolation for
        # LINEAR and ANISOTROPIC with each tested spatial filter. Spatial
        # anisotropy still requires its own verified footprint.
        if stage == 'ps' and mip == 'ANISOTROPIC':
            mip = 'NONE' if single_level else 'LINEAR'
        if mip not in ('NONE', 'POINT', 'LINEAR'):
            raise FxUnsupported(f'Unimplemented numeric mip filter {mip!r}.')
        filters = [state(key, state('filter', default_filter)) for key in ('minfilter', 'magfilter')]
        # A native pixel sampler explicitly limited to one tap uses the
        # same spatial taps as linear filtering.
        if stage == 'ps' and state('maxanisotropy') == '1':
            filters = ['LINEAR' if mode == 'ANISOTROPIC' else mode for mode in filters]
        native_filters = tuple(filters)
        native_anisotropy = ('ANISOTROPIC' in native_filters and self.d3d9_format
                             and all(mode in ('NONE', 'POINT', 'LINEAR', 'ANISOTROPIC') for mode in native_filters)
                             and stage == 'ps' and (lod is not None or derivatives is not None)
                             and native_anisotropy_enabled())
        # D3D9Ex readbacks of explicit pixel LOD at or below zero use the
        # same magnification taps for anisotropic and linear filter states.
        # Keep the footprint-dependent and positive-LOD cases separate.
        if stage == 'ps' and lod is not None and state('maxmiplevel', '0') == '0' and filters[1] == 'ANISOTROPIC':
            filters[1] = 'LINEAR'
        if lod is None:
            if derivatives is None:
                level = np.asarray(0.)
            else:
                texel_gradients = tuple(gradient * extent for gradient, extent in
                                        zip(derivatives, (self.width, self.height) * 2))
                if (stage == 'ps' and self.d3d9_format and not single_level and
                        mip == 'LINEAR' and filters == ['LINEAR', 'LINEAR']):
                    rho = _d3d9_linear_footprint(*texel_gradients)
                else:
                    du_dx, dv_dx, du_dy, dv_dy = texel_gradients
                    rho = np.maximum(np.hypot(du_dx, dv_dx), np.hypot(du_dy, dv_dy))
                # The smallest normal float64 rounds to zero in float32
                # shader lanes, so clamp in the footprint's precision.
                level = np.log2(np.maximum(rho, np.finfo(rho.dtype).tiny))
            level = level + float(state('mipmaplodbias', '0'))
        else:
            level = np.asarray(lod, dtype=float)
        invalid_level = not np.isfinite(level).all()
        if invalid_level and (not native_anisotropy or lod is not None):
            raise FxUnsupported('Nonfinite texture level of detail.')
        u, v, level = np.broadcast_arrays(u, v, level)
        shape = u.shape
        magnify = (level <= 0).ravel()
        if (stage == 'ps' and lod is None and derivatives is not None and not invalid_level
                and filters[1] == 'ANISOTROPIC' and magnify.any()
                and float(state('mipmaplodbias', '0')) == 0 and int(state('maxmiplevel', '0')) == 0):
            # Native implicit base-level magnification pairs within one texel
            # used the linear taps with or without a physical mip chain.
            # The longest axis of a transformed unit circle is the largest
            # singular value of the UV Jacobian in texels. Skew can make it
            # exceed one even when both screen-axis derivatives fit.
            a, b, c, d = (np.asarray(value, dtype=np.float64) * size
                          for value, size in zip(derivatives, (self.width, self.height) * 2))
            major_axis = (np.hypot(a + d, b - c) + np.hypot(a - d, b + c)) * .5
            if np.all(np.broadcast_to(major_axis, shape).ravel()[magnify] <= 1):
                filters[1] = 'LINEAR'
        # A capture can establish the filter for one footprint class at a time.
        active = [(filter_mode, mask) for filter_mode, mask in zip(filters, (~magnify, magnify)) if mask.any()]
        if any(filter_mode is None for filter_mode, _ in active):
            raise FxUnsupported(f'Sampler {info.name!r} has an unverified native spatial-filter binding; specify min/mag filters explicitly.')
        point_modes = ('NONE', 'POINT')
        unsupported_spatial = any(filter_mode not in (*point_modes, 'LINEAR') for filter_mode, _ in active)
        if unsupported_spatial and not native_anisotropy:
            raise FxUnsupported(f'Unimplemented numeric spatial filters {filters!r}.')
        default_address = info.default_address(stage) if info else 'WRAP'
        address = [state('addressu', default_address), state('addressv', default_address)]
        if all(filter_mode in point_modes for filter_mode, _ in active):
            # A point tap inside the image is identical for every address mode.
            for axis, coordinates in enumerate((u, v)):
                if address[axis] is None and np.all((coordinates >= 0) & (coordinates < 1)):
                    address[axis] = 'CLAMP'
        if any(mode is None for mode in address):
            raise FxUnsupported(f'Sampler {info.name!r} has ambiguous native addressing; specify U/V address modes explicitly.')
        if any(mode not in ('WRAP', 'MIRROR', 'CLAMP', 'BORDER') for mode in address):
            raise FxUnsupported(f'Unimplemented numeric address modes {address!r}.')
        address = tuple(address)
        minimum = int(state('maxmiplevel', '0'))
        if minimum < 0:
            raise FxUnsupported('MAXMIPLEVEL must be nonnegative.')
        if unsupported_spatial:
            if 'BORDER' not in address and not minimum and float(state('mipmaplodbias', '0')) == 0:
                from .d3d9_sampling import sample_texture

                coords = np.stack((u.ravel(), v.ravel()), axis=1).astype(np.float32, copy=False)
                gradients = (np.stack([np.broadcast_to(lane, shape).ravel() for lane in derivatives],
                                      axis=1).astype(np.float32, copy=False) if lod is None else None)
                explicit = level.ravel().astype(np.float32, copy=False) if lod is not None else None
                # The device resolves implicit UVs and gradients in its own
                # address and filter modes, including nonfinite components.
                if explicit is None or (np.isfinite(coords).all() and np.isfinite(explicit).all()):
                    try:
                        rgba = sample_texture(self.mip_chain() if mip != 'NONE' else [self], coords, gradients,
                                          lod=explicit, address=address,
                                          max_anisotropy=int(state('maxanisotropy', '1')),
                                          mip_filter=mip, source_format=self.d3d9_format,
                                          spatial_filters=native_filters).astype(dtype, copy=False)
                    except (OSError, RuntimeError, ValueError) as error:
                        raise FxUnsupported(f'Native D3D9Ex anisotropic sample failed: {error}') from error
                    if observe is not None:
                        observe(u, v, None, None, None, None, address, rgba, mip, filters, magnify)
                    return [rgba[:, channel].reshape(shape) for channel in range(4)]
            raise FxUnsupported(f'Unimplemented numeric spatial filters {filters!r}.')
        chain = self.mip_chain() if mip != 'NONE' and (minimum or np.any(level > 0)) else [self]
        level = np.clip(level, min(minimum, len(chain)-1), len(chain)-1) if mip != 'NONE' else np.zeros(shape)
        lower = np.floor(level + .5).astype(int) if mip == 'POINT' else np.floor(level).astype(int)
        upper = np.minimum(lower + 1, len(chain)-1) if mip == 'LINEAR' else lower
        fraction = level - lower if mip == 'LINEAR' else np.zeros(shape)
        result = np.empty((u.size, 4), dtype=dtype)
        uf, vf = u.ravel(), v.ravel()
        for filter_mode, mask in active:
            point = filter_mode in point_modes
            for index in np.unique(lower.ravel()[mask]):
                selected = mask & (lower.ravel() == index)
                sampled = np.stack(chain[index].sample(uf[selected], vf[selected], point, address, dtype,
                                                      border_color=border_color), axis=-1)
                result[selected] = sampled
            if mip == 'LINEAR':
                for index in np.unique(upper.ravel()[mask]):
                    selected = mask & (upper.ravel() == index)
                    sampled = np.stack(chain[index].sample(uf[selected], vf[selected], point, address, dtype,
                                                          border_color=border_color), axis=-1)
                    blend = fraction.ravel()[selected, None]
                    result[selected] = result[selected] * (1-blend) + sampled * blend
        if observe is not None:
            observe(u, v, level, lower, upper, fraction, address, result, mip, filters, magnify)
        return [result[:, channel].reshape(shape) for channel in range(4)]


def fx_resource_name(g, program):
    if g is None or g.semantic == 'MATERIALTEXTURE':
        return None
    if g.semantic and g.semantic.startswith(('RENDERCOLORTARGET', 'RENDERDEPTHSTENCILTARGET',
                                            'OFFSCREENRENDERTARGET', 'ANIMATEDTEXTURE',
                                            'MATERIALSPHEREMAP', 'MATERIALTOONTEXTURE')):
        return None
    resource = fx_annotation(g, 'ResourceName', program, None)
    return resource if isinstance(resource, str) and resource else None


# Resolves effect textures to image files (ResourceName annotation) and caches loaded images, including
# failures.
class FxTextureStore:
    def __init__(self, program, loader):
        self.program = program
        self.loader = loader
        self.images = {}
        self.shared_resources = {}

    def texture_global(self, info):
        if info is None:
            return None
        name = info.texture
        if not name:
            return None
        return self.program.globals.get(name)

    # Material, toon, sphere and render-target textures are supplied by MMD at draw time, so only plain
    # ResourceName textures resolve to files.
    def resource_path(self, g, material_texture=""):
        if g is None or g.semantic == "MATERIALTEXTURE":
            return material_texture or None
        folder, resource = self._resource_binding(g)
        if not resource:
            return None
        path = fx_find_file(folder, resource)
        if path is not None or "\\" not in resource or resource.startswith("/") or ntpath.splitdrive(resource)[0]:
            return path
        # D3DX drops the backslash on unrecognized string escapes. Preserve
        # literal paths first, as packages also use plain Windows separators.
        # Decoding control or numeric escapes is unnecessary for this fallback.
        parts = re.split(r"\\(.)", resource)
        if any(char in "abfnrtv01234567x" for char in parts[1::2]):
            return None
        decoded = "".join(parts)
        return fx_find_file(folder, decoded) if decoded != resource else None

    def resource_name(self, g):
        return self._resource_binding(g)[1]

    def shared_cube_path(self, g):
        """Find a static shared cube declared by a named accessory in the same package."""
        from .loader import fx_parse_file

        if (g.type.casefold() != "texturecube" or "shared" not in g.quals or g.semantic
                or self.resource_name(g) is not None):
            return None
        controls = set()
        for item in self.program.globals.values():
            if item.semantic == "CONTROLOBJECT":
                name = fx_annotation(item, "Name", self.program)
                if isinstance(name, str) and ntpath.basename(name) == name and name.lower().endswith(".x"):
                    controls.add(name)
        matches = set()
        folder = Path(self.program.folder).resolve()
        for name in controls:
            accessory = folder / name
            provider = accessory.with_suffix(".fx")
            if not accessory.is_file() or not provider.is_file() or provider.resolve().parent != folder:
                continue
            try:
                program = fx_parse_file(str(provider))
            except (FxError, OSError):
                return None
            cube = program.globals.get(g.name)
            if (cube is None or cube.semantic or "shared" not in cube.quals
                    or cube.type.casefold() != "texturecube"):
                continue
            resource = fx_resource_name(cube, program)
            if not resource:
                continue
            filename = PureWindowsPath(resource)
            if filename.anchor or ".." in filename.parts or filename.suffix.casefold() != ".dds":
                return None
            path = provider.parent.joinpath(*filename.parts)
            if not path.is_file() or not path.resolve().is_relative_to(folder):
                return None
            matches.add(path)
        return str(matches.pop()) if len(matches) == 1 else None

    def _resource_binding(self, g):
        resource = fx_resource_name(g, self.program)
        if resource is None and g is not None and 'shared' in g.quals and not g.semantic:
            binding = self.shared_resources.get((g.name, g.type.casefold()))
            if binding is not None:
                return binding
        return self.program.folder, resource

    def image(self, path, *, required=False):
        if path is None:
            return None
        if path not in self.images:
            try:
                self.images[path] = self.loader(path)
            except Exception:
                if required:
                    raise
                self.images[path] = None
        return self.images[path]


def _relocated_texture(folder, name):
    """Recover a stale drive-qualified ResourceName from a bundled texture folder."""
    source = PureWindowsPath(name)
    if (not source.is_absolute() or len(source.drive) != 2 or len(source.parts) < 3
            or ".." in source.parts or any(":" in part for part in source.parts[1:])):
        return None
    # Packages often ship a texture directory beside the FX or beside its
    # shader directory. Never guess by basename, extension or directory order.
    base = Path(folder)
    matches = set()
    for root in (base, base.parent):
        candidate = root.joinpath(*source.parts[-2:])
        if candidate.is_file() and candidate.resolve().is_relative_to(root.resolve()):
            matches.add(candidate)
    if len(matches) == 1:
        return str(matches.pop())
    return None


# Case-insensitive lookup, then a match ignoring the extension (effects often name a different image format
# than the file on disk).
def fx_find_file(folder, name):
    name = name.replace("\\", "/")
    if name.startswith("/") and not name.startswith("//"):
        name = name.lstrip("/")
    candidate = os.path.join(folder, name)
    if os.path.isfile(candidate):
        return candidate
    parent = os.path.dirname(candidate)
    base = os.path.basename(candidate).lower()
    stem = os.path.splitext(base)[0]
    if os.path.isdir(parent):
        entries = os.listdir(parent)
        for entry in entries:
            if entry.lower() == base:
                return os.path.join(parent, entry)
        for entry in entries:
            if os.path.splitext(entry)[0].lower() == stem:
                return os.path.join(parent, entry)
    if ntpath.splitdrive(name)[0]:
        return _relocated_texture(folder, name)
    return None


# Environment for the numpy backend: globals come from FxSceneState, textures from the store. It records which
# globals were read. With a memo (one per pass analysis) texture samples are reused across probe states; lanes
# names the analysed vertices of this run within that pass, parent the previous run's lanes and where this
# run's vertices sit in them.
class FxNumpyEnv:
    def __init__(self, program, state, textures, memo=None, lanes=None, parent=None):
        self.program = program
        self.state = state
        self.textures = textures
        self.sources = {}
        self.reads = set()
        self.memo = memo
        self.lanes = lanes
        self.parent = parent

    def source(self, g):
        if g.name not in self.sources:
            self.sources[g.name] = fx_classify_global(g, self.program)
        return self.sources[g.name]

    def global_value(self, ex, g):
        source = self.source(g)
        if source is None:
            return None
        self.reads.add(g.name)
        t = fx_resolve_type(g.type, self.program)
        if not fx_is_numeric(t):
            return None
        return fx_value_from_list(ex, self.state.values(source, g), t)

    # Unresolvable textures and render targets sample as transparent black rather than failing the whole pass.
    def sample(self, ex, info, u, v, lod):
        g = fx_sampler_texture_global(self.program, info)
        if fx_is_render_target(g):
            return [ex.B.const(0.0)] * 4
        material_texture = self.state.material.get("texture", "")
        if g is None and info is not None and info.texture is None:
            path = material_texture if (info.register or "").lower().replace(" ", "") in ("s0", "") else None
        else:
            path = self.textures.resource_path(g, material_texture)
        image = self.textures.image(path)
        if image is None:
            return [ex.B.const(0.0)] * 4
        point = info.point() if info else False
        address = info.address() if info else "WRAP"
        dtype = getattr(ex.B, "dtype", np.float64)
        if self.memo is None:
            return image.sample(u, v, point, address, dtype)
        key = (path, point, address, dtype, tuple(ex.trace))
        u = np.asarray(u)
        v = np.asarray(v)
        found = fx_memo_lookup(self.memo.get(key), self.lanes, u, v, self.parent)
        if found is None:
            found = image.sample(u, v, point, address, dtype)
        for array in [u, v] + list(found):
            if isinstance(array, np.ndarray) and array.ndim:
                array.flags.writeable = False
        self.memo[key] = (self.lanes, u, v, found)
        return found


# Lanes of an earlier run that the current lanes occupy, or None when they are not a subset. None lanes mean
# every vertex of the pass.
def fx_memo_positions(old, new, parent=None):
    if old is new:
        return slice(None)
    if parent is not None and parent[0] is old:
        return parent[1]
    if new is None:
        return slice(None) if old is None else None
    if old is None:
        return new
    if len(new) > len(old):
        return None
    at = np.searchsorted(old, new)
    if len(at) and (at[-1] >= len(old) or not np.array_equal(old[np.minimum(at, len(old) - 1)], new)):
        return None
    return at


def fx_memo_take(value, at):
    if not isinstance(value, np.ndarray) or value.ndim == 0 or isinstance(at, slice):
        return value
    return value[at]


# A sample is a pure function of the image, filter, address mode and coordinates, so an earlier result at the
# same place in the shader is reused when the coordinates of the vertices still analysed are identical.
def fx_memo_lookup(entry, lanes, u, v, parent=None):
    if entry is None:
        return None
    old_lanes, old_u, old_v, result = entry
    at = fx_memo_positions(old_lanes, lanes, parent)
    if at is None:
        return None
    for old, new in ((old_u, u), (old_v, v)):
        picked = fx_memo_take(old, at)
        if np.shape(picked) != np.shape(new) or not np.array_equal(picked, new, equal_nan=True):
            return None
    return [fx_memo_take(comp, at) for comp in result]


# Pillow is imported on use so the add-on loads without it.
def fx_pil_loader(path):
    from PIL import Image

    with Image.open(path) as handle:
        rgba = handle.convert("RGBA")
        data = np.asarray(rgba, dtype=np.float64) / 255.0
    return FxImage(data, path)
