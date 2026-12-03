"""Decode legacy floating-point 2D DDS resources without color conversion."""

from pathlib import Path
from struct import unpack_from

import numpy as np

from .errors import FxUnsupported
from .textures import FxImage


_FLOAT_FORMATS = {
    111: ('R16F', '<f2', 1),
    112: ('G16R16F', '<f2', 2),
    113: ('A16B16G16R16F', '<f2', 4),
    114: ('R32F', '<f4', 1),
    115: ('G32R32F', '<f4', 2),
    116: ('A32B32G32R32F', '<f4', 4),
}


def load_float_dds(path):
    """Return None for unrelated DDS formats, leaving the existing loader in charge."""
    path = Path(path)
    with path.open('rb') as stream:
        header = stream.read(128)
        if len(header) < 128 or header[:4] != b'DDS ':
            return None
        pf_size, pf_flags, fourcc = unpack_from('<3I', header, 76)
        if not pf_flags & 4 or fourcc not in _FLOAT_FORMATS:
            return None
        size, flags, height, width, pitch, depth, count = unpack_from('<7I', header, 4)
        caps2, = unpack_from('<I', header, 112)
        if caps2 & (0x200 | 0x200000):
            return None
        if (size, pf_size) != (124, 32) or min(width, height) < 1 or depth > 1:
            raise FxUnsupported(f'Invalid floating-point DDS header in {path.name!r}.')
        name, dtype, channels = _FLOAT_FORMATS[fourcc]
        pixel_bytes = np.dtype(dtype).itemsize * channels
        count = (count or 1) if flags & 0x20000 else 1
        if count > max(width, height).bit_length() or (flags & 8 and pitch != width * pixel_bytes):
            raise FxUnsupported(f'Unsupported floating-point DDS layout in {path.name!r}.')
        remaining = path.stat().st_size - len(header)
        levels = []
        for _ in range(count):
            length = width * height * pixel_bytes
            if length > remaining:
                raise FxUnsupported(f'Truncated floating-point DDS {path.name!r}.')
            data = stream.read(length)
            if len(data) != length:
                raise FxUnsupported(f'Truncated floating-point DDS {path.name!r}.')
            decoded = np.frombuffer(data, dtype=dtype).reshape(height, width, channels)
            pixels = np.zeros((height, width, 4), dtype=np.float32)
            pixels[..., 3] = 1.
            pixels[..., :channels] = decoded
            levels.append(FxImage(pixels, path.name, mip_levels=count, d3d9_format=name))
            width, height = max(1, width // 2), max(1, height // 2)
            remaining -= length
    levels[0].mips = levels
    return levels[0]
