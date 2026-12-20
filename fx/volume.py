"""Legacy uncompressed DDS volume resources and numeric tex3D sampling."""
from pathlib import Path
import struct

import numpy as np

from .errors import FxUnsupported
from .textures import address_index


def load_dds_volume(path):
    """Return None for ordinary DDS images so their existing loader can run."""
    path = Path(path)
    with path.open('rb') as stream:
        header = stream.read(128)
        if (len(header) < 128 or header[:4] != b'DDS '
                or not struct.unpack_from('<I', header, 112)[0] & 0x200000):
            return None
        size, flags, height, width, pitch, depth, count = struct.unpack_from('<7I', header, 4)
        pf_size, pf_flags, _, bits, r, g, b, a = struct.unpack_from('<8I', header, 76)
        if (size, pf_size) != (124, 32) or min(width, height, depth) < 1:
            raise FxUnsupported(f'Invalid DDS volume header in {path.name!r}.')
        luminance = (pf_flags, bits, r, g, b, a) == (0x20000, 8, 0xff, 0, 0, 0)
        if not luminance and (pf_flags & 0x44 != 0x40 or bits != 32 or (r, g, b) != (0xff0000, 0xff00, 0xff)
                or a not in (0, 0xff000000)):
            raise FxUnsupported(f'Unsupported DDS volume pixel format in {path.name!r}.')
        count = (count or 1) if flags & 0x20000 else 1
        stride = bits // 8
        if count > max(width, height, depth).bit_length() or (flags & 8 and pitch != width * stride):
            raise FxUnsupported(f'Unsupported DDS volume layout in {path.name!r}.')
        levels = []
        remaining = path.stat().st_size - len(header)
        for _ in range(count):
            length = width * height * depth * stride
            if length > remaining:
                raise FxUnsupported(f'Truncated DDS volume {path.name!r}.')
            data = stream.read(length)
            if len(data) != length:
                raise FxUnsupported(f'Truncated DDS volume {path.name!r}.')
            pixels = np.frombuffer(data, dtype=np.uint8).reshape(depth, height, width, stride)
            # L8 replicates luminance into RGB. Both readers supply opaque alpha.
            levels.append(np.broadcast_to(pixels, (depth, height, width, 4)) if luminance else pixels)
            remaining -= length
            width, height, depth = (max(1, edge // 2) for edge in (width, height, depth))
    return FxVolume(path.name, levels, bool(pf_flags & 1 and a))


class FxVolume:
    def __init__(self, path, levels, alpha):
        self.path = path
        self.levels = levels
        self.width, self.height, self.depth = levels[0].shape[2::-1]
        self.alpha = alpha

    def _sample_level(self, index, coordinates, point, addresses, border):
        data = self.levels[index]
        sizes = data.shape[2::-1]
        coordinates = [np.clip(uv, -1, 2) if mode == 'BORDER' else uv
                       for uv, mode in zip(coordinates, addresses)]
        positions = [uv * size - (0 if point else .5) for uv, size in zip(coordinates, sizes)]
        lows = [np.floor(position) for position in positions]
        taps = [address_index(low.astype(np.int64), size, mode)
                for low, size, mode in zip(lows, sizes, addresses)]

        def lookup(x, y, z):
            (xi, xb), (yi, yb), (zi, zb) = x, y, z
            rgba = data[zi, yi, xi][..., [2, 1, 0, 3]].astype(np.float32) / 255
            if not self.alpha:
                rgba[..., 3] = 1
            if 'BORDER' in addresses:
                rgba = np.where(np.asarray(xb | yb | zb)[..., None], border, rgba)
            return rgba

        if point:
            return lookup(*taps)
        uppers = [address_index(low.astype(np.int64) + 1, size, mode)
                  for low, size, mode in zip(lows, sizes, addresses)]
        tx, ty, tz = [(position - low)[..., None] for position, low in zip(positions, lows)]
        x0, y0, z0 = taps
        x1, y1, z1 = uppers

        def lerp(a, b, t):
            return a + (b - a) * t

        def bilinear(z):
            return lerp(lerp(lookup(x0, y0, z), lookup(x1, y0, z), tx),
                        lerp(lookup(x0, y1, z), lookup(x1, y1, z), tx), ty)

        return lerp(bilinear(z0), bilinear(z1), tz)

    def sample_filtered(self, coordinates, info, lod, derivatives, *, stage, border_color):
        coordinates = tuple(np.asarray(value, dtype=np.float64) for value in coordinates)
        default_filter, default_mip = info.defaults(stage)
        mip = info.state('mipfilter', info.state('filter', default_mip))
        if mip not in ('NONE', 'POINT', 'LINEAR'):
            raise FxUnsupported(f'Unsupported volume mip filter {mip!r} for {info.name!r}.')
        filters = tuple(info.state(key, info.state('filter', default_filter)) for key in ('minfilter', 'magfilter'))
        addresses = tuple(info.state('address' + axis, info.default_address(stage) if axis != 'w' else 'WRAP')
                          for axis in 'uvw')
        if any(mode not in ('WRAP', 'MIRROR', 'CLAMP', 'BORDER') for mode in addresses):
            raise FxUnsupported(f'Unresolved volume addressing for {info.name!r}.')
        minimum = int(info.state('maxmiplevel', '0'))
        if minimum < 0:
            raise FxUnsupported('MAXMIPLEVEL must be nonnegative.')
        if lod is None:
            lod = 0.
            if derivatives is not None:
                size = (self.width, self.height, self.depth)
                x, y = (np.sqrt(sum((np.asarray(d, dtype=np.float64) * edge) ** 2
                                   for d, edge in zip(axis, size))) for axis in derivatives)
                lod = np.log2(np.maximum(np.maximum(x, y), np.finfo(np.float64).tiny))
            lod = lod + float(info.state('mipmaplodbias', '0'))
        if not np.isfinite(lod).all():
            raise FxUnsupported('Nonfinite volume texture level of detail.')
        *uvw, lod = np.broadcast_arrays(*coordinates, lod)
        shape = lod.shape
        uvw = [np.nan_to_num(axis.ravel(), nan=0., posinf=0., neginf=0.) for axis in uvw]
        magnify = lod.ravel() <= 0
        max_level = len(self.levels) - 1
        levels = np.clip(lod.ravel(), min(minimum, max_level), max_level) if mip != 'NONE' else np.zeros(lod.size)
        lower = np.floor(levels + (.5 if mip == 'POINT' else 0)).astype(int)
        upper = np.minimum(lower + 1, max_level) if mip == 'LINEAR' else lower
        fraction = levels - lower
        result = np.empty((lod.size, 4), dtype=np.float32)
        for filter_, active in zip(filters, (~magnify, magnify)):
            if not active.any():
                continue
            if filter_ not in ('NONE', 'POINT', 'LINEAR'):
                raise FxUnsupported(f'Unsupported volume spatial filter {filter_!r} for {info.name!r}.')
            point = filter_ != 'LINEAR'
            for index in np.unique(lower[active]):
                selected = active & (lower == index)
                result[selected] = self._sample_level(index, [axis[selected] for axis in uvw], point, addresses, border_color)
            for index in np.unique(upper[active & (lower != upper)]):
                selected = active & (upper == index) & (lower != upper)
                next_level = self._sample_level(index, [axis[selected] for axis in uvw], point, addresses, border_color)
                result[selected] += (next_level - result[selected]) * fraction[selected, None]
        return [result[:, channel].reshape(shape) for channel in range(4)]
