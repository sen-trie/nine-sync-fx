"""Windows D3D9Ex device, texture and shader calls for native sampling."""
from contextlib import ExitStack
import ctypes as ct

import numpy as np


P, U, I = ct.c_void_p, ct.c_uint32, ct.c_int32
FORMATS = {"A8R8G8B8": 21, "X8R8G8B8": 22, "X1R5G5B5": 24, "G16R16": 34, "A2R10G10B10": 35, "A16B16G16R16": 36,
           "A16B16G16R16F": 113,
           "R16F": 111, "G16R16F": 112, "R32F": 114, "G32R32F": 115, "A32B32G32R32F": 116}
LAYOUTS = {21: ("u1", 4, (2, 1, 0, 3)), 22: ("u1", 4, (2, 1, 0)), 24: ("<u2", 1, (0,)),
           34: ("<u2", 2, (0, 1)), 35: ("<u4", 1, (0,)), 36: ("<u2", 4, (0, 1, 2, 3)),
           111: ("<f2", 1, (0,)),
           112: ("<f2", 2, (0, 1)),
           113: ("<f2", 4, (0, 1, 2, 3)), 114: ("<f4", 1, (0,)),
           115: ("<f4", 2, (0, 1)), 116: ("<f4", 4, (0, 1, 2, 3))}


class Present(ct.Structure):
    _fields_ = [
        ("width", U), ("height", U), ("format", U), ("count", U),
        ("sample_type", U), ("sample_quality", U), ("swap_effect", U),
        ("window", P), ("windowed", I), ("enable_depth", I), ("depth_format", U),
        ("flags", U), ("refresh_rate", U), ("interval", U),
    ]


class AdapterIdentifier(ct.Structure):
    _fields_ = [("driver", ct.c_char * 512), ("description", ct.c_char * 512),
                ("device_name", ct.c_char * 32), ("driver_version", ct.c_int64),
                ("vendor_id", U), ("device_id", U), ("subsystem_id", U), ("revision", U),
                ("device_identifier", ct.c_ubyte * 16), ("whql_level", U)]


class LockedRect(ct.Structure):
    _fields_ = [("pitch", I), ("bits", P)]


class SurfaceDesc(ct.Structure):
    _fields_ = [(name, U) for name in ("format", "type", "usage", "pool", "multisample",
                                       "quality", "width", "height")]


def method(obj, index, returns, *types):
    table = ct.cast(obj, ct.POINTER(ct.POINTER(P))).contents
    return ct.WINFUNCTYPE(returns, P, *types)(table[index])


def checked(result, name):
    if result < 0:
        raise RuntimeError(f"{name} failed with HRESULT 0x{result & 0xffffffff:08x}")


def call(obj, index, name, types, *values):
    checked(method(obj, index, I, *types)(obj, *values), name)


def own(resources, obj):
    resources.callback(method(obj, 2, U), obj)
    return obj


def create_device(resources, adapter, *, hardware_vertex=False):
    """Create a probe device. Select hardware vertex processing for vertex texture fetches."""
    initialize = ct.WinDLL("d3d9").Direct3DCreate9Ex
    initialize.argtypes, initialize.restype = [U, ct.POINTER(P)], I
    d3d = P()
    checked(initialize(32, ct.byref(d3d)), "Direct3DCreate9Ex")
    own(resources, d3d)
    ident = AdapterIdentifier()
    call(d3d, 5, "GetAdapterIdentifier", (U, U, ct.POINTER(AdapterIdentifier)), adapter, 0, ct.byref(ident))
    desktop = ct.windll.user32.GetDesktopWindow
    desktop.restype = P
    window = desktop()
    present = Present(width=8, height=8, count=1, swap_effect=1, window=window, windowed=1)
    device = P()
    software_vertex_processing = 0x20
    hardware_vertex_processing = 0x40
    vertex_processing = hardware_vertex_processing if hardware_vertex else software_vertex_processing
    call(d3d, 16, "CreateDevice", (U, U, P, U, ct.POINTER(Present), ct.POINTER(P)),
         adapter, 1, window, vertex_processing, ct.byref(present), ct.byref(device))
    identity = {"index": adapter, "description": ident.description.decode("mbcs", errors="replace"),
                "vendor_id": f"{ident.vendor_id:04x}", "device_id": f"{ident.device_id:04x}",
                "driver_version": ".".join(str((ident.driver_version >> shift) & 0xffff)
                                           for shift in (48, 32, 16, 0))}
    return own(resources, device), identity


def pixel_shader(resources, device, source):
    compile_ = ct.WinDLL("d3dcompiler_47").D3DCompile
    compile_.argtypes = [ct.c_char_p, ct.c_size_t, ct.c_char_p, P, P, ct.c_char_p, ct.c_char_p,
                         U, U, ct.POINTER(P), ct.POINTER(P)]
    compile_.restype = I
    blob, errors = P(), P()
    with ExitStack() as temporary:
        result = compile_(source, len(source), None, None, None, b"main", b"ps_3_0", 0, 0,
                          ct.byref(blob), ct.byref(errors))
        if errors:
            own(temporary, errors)
            if result < 0:
                message = method(errors, 3, P)(errors)
                raise RuntimeError(ct.string_at(message).decode("utf-8", errors="replace"))
        checked(result, "D3DCompile")
        own(temporary, blob)
        shader = P()
        call(device, 106, "CreatePixelShader", (P, ct.POINTER(P)),
             method(blob, 3, P)(blob), ct.byref(shader))
    return own(resources, shader)


def texture(resources, device, width, height, format, levels, autogen=False):
    obj, surface = P(), P()
    call(device, 23, "CreateTexture", (U, U, U, U, U, U, ct.POINTER(P), P),
         width, height, levels, 0x401 if autogen else 1, format, 0, ct.byref(obj), None)
    own(resources, obj)
    call(obj, 18, "GetSurfaceLevel", (U, ct.POINTER(P)), 0, ct.byref(surface))
    return obj, own(resources, surface)


def image_levels(path):
    """Read an 8-bit D3DX texture upload and its generated mip levels."""
    create = ct.WinDLL("d3dx9_43").D3DXCreateTextureFromFileExW
    create.argtypes = (P, ct.c_wchar_p, U, U, U, U, U, U, U, U, U, P, P, ct.POINTER(P))
    create.restype = I
    with ExitStack() as resources:
        device, _ = create_device(resources, 0)
        source = P()
        default = 0xffffffff
        # System memory supports CPU readback on D3D9Ex. Keep the file loader's
        # default dimensions, format and filters.
        checked(create(device, str(path), default, default, default, 0, 0, 2,
                       default, default, 0, None, None, ct.byref(source)), "D3DXCreateTextureFromFileExW")
        own(resources, source)
        levels = []
        count = method(source, 13, U)(source)
        if not count:
            raise ValueError("D3DX texture has no levels")
        for level in range(count):
            desc = SurfaceDesc()
            call(source, 17, "GetLevelDesc", (U, ct.POINTER(SurfaceDesc)), level, ct.byref(desc))
            if desc.format not in (FORMATS["A8R8G8B8"], FORMATS["X8R8G8B8"]):
                raise ValueError(f"Unexpected D3DX texture format {desc.format}")
            locked = LockedRect()
            call(source, 19, "LockRect", (U, ct.POINTER(LockedRect), P, U), level, ct.byref(locked), None, 16)
            try:
                data = ct.string_at(locked.bits, locked.pitch * desc.height)
                bgra = np.ndarray((desc.height, desc.width, 4), np.uint8, data, strides=(locked.pitch, 4, 1))
                rgba = bgra[..., [2, 1, 0, 3]].astype(np.float32) / 255
                if desc.format == FORMATS["X8R8G8B8"]:
                    rgba[..., 3] = 1
                levels.append(rgba)
            finally:
                call(source, 20, "UnlockRect", (U,), level)
        format_name = "X8R8G8B8" if desc.format == FORMATS["X8R8G8B8"] else "A8R8G8B8"
        return format_name, levels


def render(device, surface, shader, width, height, value, *, bind_target=True):
    if bind_target:
        call(device, 37, "SetRenderTarget", (U, P), 0, surface)
    call(device, 107, "SetPixelShader", (P,), shader)
    constant = (ct.c_float * 4)(value, 0, 0, 0)
    call(device, 109, "SetPixelShaderConstantF", (U, P, U), 0, constant, 1)
    vertices = (ct.c_float * 24)(
        -.5, -.5, 0, 1, 0, 0, width-.5, -.5, 0, 1, 1, 0,
        -.5, height-.5, 0, 1, 0, 1, width-.5, height-.5, 0, 1, 1, 1,
    )
    call(device, 41, "BeginScene", ())
    try:
        call(device, 83, "DrawPrimitiveUP", (U, U, P, U), 5, 2, vertices, 24)
    finally:
        call(device, 42, "EndScene", ())


def readback(device, target, width, height, format):
    layout, channels, order = LAYOUTS[format]
    dtype = np.dtype(layout)
    with ExitStack() as resources:
        staging = P()
        call(device, 36, "CreateOffscreenPlainSurface", (U, U, U, U, ct.POINTER(P), P),
             width, height, format, 2, ct.byref(staging), None)
        own(resources, staging)
        call(device, 32, "GetRenderTargetData", (P, P), target, staging)
        locked = LockedRect()
        call(staging, 13, "LockRect", (ct.POINTER(LockedRect), P, U), ct.byref(locked), None, 16)
        try:
            data = ct.string_at(locked.bits, locked.pitch * height)
            view = np.ndarray((height, width, channels), dtype, data,
                              strides=(locked.pitch, dtype.itemsize * channels, dtype.itemsize))
            return view[..., list(order)].copy()
        finally:
            call(staging, 14, "UnlockRect", ())
