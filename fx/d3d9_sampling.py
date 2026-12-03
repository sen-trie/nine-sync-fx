"""Read independent UV and gradient pairs in one native pixel shader draw."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import ctypes as ct

import numpy as np

from .d3d9_device import (
    FORMATS, LockedRect, P, U, call, create_device, own, pixel_shader, readback, render, texture,
)

BYTE_TEXTURE_FORMATS = {"A8R8G8B8", "X8R8G8B8"}


def upload_texture(resources, device, levels, format_name):
    """Upload a tightly packed RGBA mip chain without native mip generation."""
    if format_name in BYTE_TEXTURE_FORMATS:
        levels = [np.ascontiguousarray(level[..., [2, 1, 0, 3]], dtype=np.uint8) for level in levels]
    elif format_name == "A16B16G16R16F":
        levels = [np.ascontiguousarray(level, dtype=np.float16) for level in levels]
    elif format_name == "A32B32G32R32F":
        levels = [np.ascontiguousarray(level, dtype=np.float32) for level in levels]
    else:
        raise ValueError(f"Unsupported gradient texture format {format_name!r}")
    height, width = levels[0].shape[:2]
    format_code = FORMATS[format_name]

    def create(stack, pool):
        item = P()
        call(device, 23, "CreateTexture", (U, U, U, U, U, U, ct.POINTER(P), P),
             width, height, len(levels), 0, format_code, pool, ct.byref(item), None)
        return own(stack, item)

    target = create(resources, 0)
    with ExitStack() as temporary:
        staging = create(temporary, 2)
        for index, level in enumerate(levels):
            locked = LockedRect()
            call(staging, 19, "LockRect", (U, ct.POINTER(LockedRect), P, U),
                 index, ct.byref(locked), None, 0)
            try:
                row_bytes = level.strides[0]
                if locked.pitch == row_bytes:
                    ct.memmove(locked.bits, level.ctypes.data, level.nbytes)
                else:
                    for row in range(level.shape[0]):
                        ct.memmove(locked.bits + row * locked.pitch, level.ctypes.data + row * row_bytes, row_bytes)
            finally:
                call(staging, 20, "UnlockRect", (U,), index)
        call(device, 31, "UpdateTexture", (P, P), staging, target)
    return target


BATCH = b"""
sampler2D Source : register(s0);
sampler2D Horizontal : register(s1);
sampler2D Vertical : register(s2);
float4 main(float2 pixel:VPOS):COLOR {
    float4 index = float4((pixel + .5) * INVERSE_SIZE, 0, 0);
    float4 request = tex2Dlod(Horizontal, index);
    float2 vertical = tex2Dlod(Vertical, index).xy;
    return tex2Dgrad(Source, request.xy, request.zw, vertical);
}
"""
EXPLICIT_BATCH = b"""
sampler2D Source : register(s0);
sampler2D Requests : register(s1);
float4 main(float2 pixel:VPOS):COLOR {
    float4 index = float4((pixel + .5) * INVERSE_SIZE, 0, 0);
    float3 request = tex2Dlod(Requests, index).xyz;
    return tex2Dlod(Source, float4(request.xy, 0, request.z));
}
"""


def _sample_batch(resources, device, source, uv, gradients, *, lod, address, max_anisotropy, mip_filter,
                  spatial_filters):
    """Sample a native texture with independent lane requests, in input order."""
    count = len(uv)
    if uv.shape != (count, 2) or not count:
        raise ValueError("Expected nonempty N×2 UV arrays")
    if (lod is None and (gradients is None or gradients.shape != (count, 4))
            or lod is not None and lod.shape != (count,)):
        raise ValueError("Expected one gradient pair or explicit LOD per UV")
    width = min(count, 256)
    height = (count + width - 1) // width
    horizontal = np.zeros((height, width, 4), dtype=np.float32)
    horizontal.reshape(-1, 4)[:count, :2] = uv
    requests = [horizontal]
    if lod is None:
        vertical = np.zeros_like(horizontal)
        horizontal.reshape(-1, 4)[:count, 2:] = gradients[:, :2]
        vertical.reshape(-1, 4)[:count, :2] = gradients[:, 2:]
        requests.append(vertical)
    else:
        horizontal.reshape(-1, 4)[:count, 2] = lod
    float_format = "A32B32G32R32F"
    # Power-of-two data textures avoid the D3D9 restrictions on nonpower-of-two
    # sampling. Their extra rows are outside the output rectangle.
    data_width, data_height = 1 << (width - 1).bit_length(), 1 << (height - 1).bit_length()
    words = []
    for data in requests:
        padded = np.zeros((data_height, data_width, 4), dtype=np.float32)
        padded[:height, :width] = data
        words.append(upload_texture(resources, device, [padded], float_format))
    output_format = FORMATS[float_format]
    _, output = texture(resources, device, width, height, output_format, 1)
    call(device, 37, "SetRenderTarget", (U, P), 0, output)
    for slot, image in enumerate((source, *words)):
        call(device, 65, "SetTexture", (U, P), slot, image)
        states = ((1, address[0]), (2, address[1]), (5, spatial_filters[1]), (6, spatial_filters[0]),
                  (7, mip_filter), (10, max_anisotropy))
        if slot:
            states = ((1, 3), (2, 3), (5, 1), (6, 1), (7, 0), (10, 1))
        for key, value in states:
            call(device, 69, "SetSamplerState", (U, U, U), slot, key, value)
    inverse_size = f"float2({1 / data_width:.9g},{1 / data_height:.9g})".encode("ascii")
    expression = BATCH if lod is None else EXPLICIT_BATCH
    shader = pixel_shader(resources, device, expression.replace(b"INVERSE_SIZE", inverse_size))
    render(device, output, shader, width, height, 0, bind_target=False)
    result = readback(device, output, width, height, output_format).reshape(-1, 4)[:count]
    for slot in range(len(words) + 1):
        call(device, 65, "SetTexture", (U, P), slot, None)
    return result


def sample_batch(resources, device, source_levels, uv, gradients=None, *, lod=None, address, max_anisotropy,
                 mip_filter=2, source_format="A8R8G8B8", spatial_filters=(3, 3)):
    source = upload_texture(resources, device, source_levels, source_format)
    return _sample_source(device, source, uv, gradients, lod=lod, address=address,
                          max_anisotropy=max_anisotropy, mip_filter=mip_filter, spatial_filters=spatial_filters)


def _sample_source(device, source, uv, gradients, *, lod, address, max_anisotropy, mip_filter, spatial_filters):
    result = np.empty((len(uv), 4), dtype=np.float32)
    # A bounded scratch surface works on devices with smaller texture limits.
    batch_size = 256 * 1024
    for start in range(0, len(uv), batch_size):
        region = slice(start, start + batch_size)
        with ExitStack() as scratch:
            result[region] = _sample_batch(scratch, device, source, uv[region],
                                           gradients[region] if gradients is not None else None,
                                           lod=lod[region] if lod is not None else None, address=address,
                                           max_anisotropy=max_anisotropy, mip_filter=mip_filter,
                                           spatial_filters=spatial_filters)
    return result


ADDRESS_CODES = {"WRAP": 1, "MIRROR": 2, "CLAMP": 3}
MIP_CODES = {"NONE": 0, "POINT": 1, "LINEAR": 2}
SPATIAL_CODES = {"NONE": 1, "POINT": 1, "LINEAR": 2, "ANISOTROPIC": 3}


class _Sampler:
    def __init__(self, resources):
        self.resources = resources
        self.device = None
        self.sources = {}

    def sample(self, levels, uv, gradients, *, lod, address, max_anisotropy, mip_filter, source_format,
               spatial_filters):
        if self.device is None:
            self.device, _ = create_device(self.resources, 0)
            call(self.device, 89, "SetFVF", (U,), 0x104)
            for key, value in ((7, 0), (14, 0), (22, 1), (27, 0)):
                call(self.device, 57, "SetRenderState", (U, U), key, value)
        key = levels[0], len(levels), source_format
        source = self.sources.get(key)
        if source is None:
            stored = ([np.rint(level.pixels * 255).astype(np.uint8) for level in levels]
                      if source_format in BYTE_TEXTURE_FORMATS else [level.pixels for level in levels])
            source = self.sources[key] = upload_texture(self.resources, self.device, stored, source_format)
        return _sample_source(self.device, source, uv, gradients, lod=lod,
                              address=tuple(ADDRESS_CODES[axis] for axis in address),
                              max_anisotropy=max_anisotropy, mip_filter=MIP_CODES[mip_filter],
                              spatial_filters=tuple(SPATIAL_CODES[mode] for mode in spatial_filters))


_session = ContextVar("middle_d3d9_sampling", default=None)


@contextmanager
def sampling_session():
    """Keep uploads alive for one scene update, including nested captures."""
    with ExitStack() as resources:
        sampler = _Sampler(resources)
        token = _session.set(sampler)
        try:
            yield sampler
        finally:
            _session.reset(token)


def sample_texture(levels, uv, gradients, *, lod, address, max_anisotropy, mip_filter, source_format,
                   spatial_filters=("ANISOTROPIC", "ANISOTROPIC")):
    """Read already quantized texture levels using the current Windows device."""
    sampler = _session.get()
    options = dict(lod=lod, address=address, max_anisotropy=max_anisotropy,
                   mip_filter=mip_filter, source_format=source_format, spatial_filters=spatial_filters)
    if sampler is not None:
        return sampler.sample(levels, uv, gradients, **options)
    with sampling_session() as sampler:
        return sampler.sample(levels, uv, gradients, **options)
