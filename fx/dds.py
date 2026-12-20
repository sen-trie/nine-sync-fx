"""Decode legacy numeric 2D DDS resources without color conversion."""

from pathlib import Path
from struct import unpack_from

import numpy as np

from .errors import FxUnsupported
from .textures import FxImage


_FORMATS = {
    36: ('A16B16G16R16', '<u2', 4),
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
        # Some legacy BGRA writers leave DX10 in the unused FourCC field.
        # With RGB|ALPHAPIXELS and no DDPF_FOURCC, pixels start at byte 128.
        bgra = (pf_flags == 0x41 and header[84:88] == b'DX10'
                and unpack_from('<5I', header, 88) == (32, 0xff0000, 0xff00, 0xff, 0xff000000))
        if not bgra and (not pf_flags & 4 or fourcc not in _FORMATS):
            return None
        size, flags, height, width, pitch, depth, count = unpack_from('<7I', header, 4)
        caps2, = unpack_from('<I', header, 112)
        if caps2 & (0x200 | 0x200000):
            return None
        if (size, pf_size) != (124, 32) or min(width, height) < 1 or depth > 1:
            raise FxUnsupported(f'Invalid floating-point DDS header in {path.name!r}.')
        name, dtype, channels = ('A8R8G8B8', 'u1', 4) if bgra else _FORMATS[fourcc]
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
            pixels[..., :channels] = decoded[..., [2, 1, 0, 3]] if bgra else decoded
            if bgra:
                pixels /= 255.0
            if fourcc == 36:
                pixels /= 65535.0
            levels.append(FxImage(pixels, path.name, mip_levels=count, d3d9_format=name))
            width, height = max(1, width // 2), max(1, height // 2)
            remaining -= length
    levels[0].mips = levels
    return levels[0]


def _block_face(stream, size, bc3):
    """BC1 and BC3 share two RGB565 endpoints and 16 two-bit selectors."""
    side = (size + 3) // 4
    fields = [("alpha", "<u8")] if bc3 else []
    fields.extend([("colors", "<u2", 2), ("indices", "<u4")])
    blocks = np.fromfile(stream, dtype=fields, count=side**2)
    colors = blocks["colors"]
    palette = np.ones((len(blocks), 4, 4), np.float32)
    for i, shift, mask in ((0, 11, 31), (1, 5, 63), (2, 0, 31)):
        palette[:, :2, i] = ((colors >> shift) & mask) / mask
    a, b = palette[:, 0], palette[:, 1]
    palette[:, 2] = (2*a + b) / 3
    palette[:, 3] = (a + 2*b) / 3
    if not bc3:
        transparent = colors[:, 0] <= colors[:, 1]
        palette[transparent, 2] = (a[transparent] + b[transparent]) / 2
        palette[transparent, 3] = 0
    indices = (blocks["indices"][:, None] >> np.arange(0, 32, 2, dtype=np.uint32)) & 3
    pixels = palette[np.arange(len(blocks))[:, None], indices]
    if bc3:
        alpha = blocks["alpha"][:, None]
        lo, hi = (alpha & 255) / 255., ((alpha >> 8) & 255) / 255.
        index = ((alpha >> np.arange(16, 64, 3, dtype=np.uint64)) & 7).astype(np.int32)
        step = (hi - lo) / np.where(lo > hi, 7, 5)
        values = np.where(index == 0, lo, np.where(index == 1, hi, lo + step * (index - 1)))
        pixels[..., 3] = np.where((lo <= hi) & (index >= 6), index - 6, values)
    rows = pixels.reshape(side, side, 4, 4, 4).transpose(0, 2, 1, 3, 4)
    return rows.reshape(4*side, 4*side, 4)[:size, :size]


def load_cube_faces(path, level=0):
    """Read the six D3D faces (+X, -X, +Y, -Y, +Z, -Z), top row first."""
    with Path(path).open("rb") as stream:
        header = stream.read(128)
        if len(header) != 128 or header[:4] != b"DDS ":
            raise FxUnsupported("Expected a DDS cube map.")
        size, flags, height, width, pitch, depth, levels = unpack_from("<7I", header, 4)
        pf, mode, code, bits, red, green, blue, alpha = unpack_from("<8I", header, 76)
        caps, = unpack_from("<I", header, 112)
        if ((size, pf) != (124, 32) or caps & 0xfe00 != 0xfe00 or depth > 1 or
                width != height or not 0 < width <= 4096 or levels > width.bit_length()):
            raise FxUnsupported("Expected six complete square DDS cube faces.")
        compressed = mode & 4 and header[84:88] in (b"DXT1", b"DXT5")
        bc3 = header[84:88] == b"DXT5"
        if compressed:
            dtype, channels = "u1", 16 if bc3 else 8
        elif mode & 4 and code in _FORMATS:
            _, dtype, channels = _FORMATS[code]
        elif mode & 0x20000 and bits == 8 and red == 255:
            dtype, channels = "u1", 1
        elif (mode & 64 or code == 20) and bits in (24, 32) and (red, green, blue) in (
                (0xff0000, 0xff00, 0xff), (0xff, 0xff00, 0xff0000)):
            dtype, channels = "u1", bits // 8
        else:
            raise FxUnsupported(f"Unsupported DDS cube pixel format in {Path(path).name}.")
        stride = np.dtype(dtype).itemsize * channels
        if not compressed and flags & 8 and pitch != width * stride:
            raise FxUnsupported("Padded DDS cube rows require a different layout.")
        block = 4 if compressed else 1
        sizes = [((max(1, width >> i) + block - 1) // block)**2 * stride for i in range(levels or 1)]
        face_bytes = sum(sizes)
        if Path(path).stat().st_size < 128 + 6 * face_bytes:
            raise FxUnsupported("Truncated DDS cube map.")
        level = min(max(level, 0), len(sizes) - 1)
        offset = sum(sizes[:level])
        height = width = max(1, width >> level)
        faces = np.zeros((6, height, width, 4), dtype=np.float32)
        for i, face in enumerate(faces):
            stream.seek(128 + face_bytes * i + offset)
            if compressed:
                face[:] = _block_face(stream, width, bc3)
                continue
            pixels = np.fromfile(stream, dtype, width * height * channels).reshape(height, width, channels)
            face[..., 3] = 1
            if dtype == "u1":
                face[..., :3] = (pixels[..., :3] if red == 255 else pixels[..., 2::-1]) / 255.0
                if channels == 4 and alpha == 0xff000000:
                    face[..., 3] = pixels[..., 3] / 255.0
            else:
                face[..., :channels] = pixels
                if code == 36:
                    face /= 65535.0
        return faces
