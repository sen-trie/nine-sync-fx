"""Direct homogeneous rasterization for FX outputs that mesh modifiers cannot represent.

Coordinates follow D3D9: z in [0,w], a downward viewport Y axis and integer
pixel centers. The FX parser/interpreter remains responsible for both shaders.
This CPU execution path is intentionally independent of Blender's rasterizer.
"""
from dataclasses import dataclass, replace

import numpy as np

from ...fx.errors import FxUnsupported


UNORM8_FORMATS = {"A8R8G8B8", "X8R8G8B8"}
UNORM8_SHADER_FORMATS = UNORM8_FORMATS | {"X1R5G5B5"}
UNORM16_FORMATS = {"G16R16", "A16B16G16R16"}
PACKED_UNORM_LEVELS = {"A2R10G10B10": np.array([1023, 1023, 1023, 3], dtype=np.float32),
                       "R3G3B2": np.array([7, 7, 3, 1], dtype=np.float32)}
FLOAT16_FORMATS = {"R16F", "G16R16F", "A16B16G16R16F"}
FLOAT32_FORMATS = {"R32F", "G32R32F", "A32B32G32R32F"}
MIP_FORMATS = UNORM8_FORMATS | UNORM16_FORMATS | FLOAT16_FORMATS | {"R32F", "G32R32F", "A2R10G10B10"}
FORMATS = MIP_FORMATS | FLOAT32_FORMATS | PACKED_UNORM_LEVELS.keys() | {"X1R5G5B5"}
STORED_CHANNELS = {"R16F": 1, "R32F": 1, "G16R16": 2, "G16R16F": 2, "G32R32F": 2,
                   "X8R8G8B8": 3, "X1R5G5B5": 3, "R3G3B2": 3}
# Offsets are relative to the D3D9 integer pixel center.
SAMPLE_OFFSETS = {1: ((0, 0),), 4: ((-.125, -.375), (.375, -.125), (-.375, .125), (.125, .375))}
COMPARE = {"NEVER": np.zeros_like, "LESS": np.less, "EQUAL": np.equal,
           "LESSEQUAL": np.less_equal, "GREATER": np.greater, "NOTEQUAL": np.not_equal,
           "GREATEREQUAL": np.greater_equal, "ALWAYS": np.ones_like}


def compare(function, source, destination):
    function = function.upper().replace("D3DCMP_", "").replace("LEQUAL", "LESSEQUAL").replace("GEQUAL", "GREATEREQUAL")
    if function not in COMPARE:
        raise FxUnsupported(f"Unimplemented comparison function {function!r}.")
    if function == "ALWAYS":
        return np.ones(np.broadcast(source, destination).shape, dtype=bool)
    if function == "NEVER":
        return np.zeros(np.broadcast(source, destination).shape, dtype=bool)
    return COMPARE[function](source, destination)


def _quantize_unorm(values, levels):
    return np.floor(np.clip(values, 0, 1) * levels + .5) / levels


def _reference_unorm8_codes(values):
    # D3D9Ex reference shader writes truncate to a 12-bit fixed-point intermediate.
    values = np.asarray(values, dtype=np.float32)
    fixed = (np.clip(values, 0, 1) * 4096).astype(np.int32)
    return (fixed - (fixed >> 8) + 7) >> 4


def _decode_unorm8_write(codes, format):
    if format == "X1R5G5B5":
        # Store the high five bits and replicate them on a texture read.
        high = codes >> 3
        codes = (high << 3) | (high >> 2)
    values = codes.astype(np.float32) / 255
    if format != "A8R8G8B8":
        values[..., 3] = 1
    return values


def quantize_color(values, format, *, half_toward_zero=False):
    values = np.asarray(values, dtype=np.float32)
    if format in UNORM8_FORMATS:
        values = _quantize_unorm(values, 255)
    elif format == "X1R5G5B5":
        return _decode_unorm8_write(_reference_unorm8_codes(values), format)
    elif format in UNORM16_FORMATS:
        # Keep code thresholds in float64. The native UNORM16 midpoint at .5
        # goes to the lower word, while ordinary samples round to nearest.
        scaled = np.clip(values.astype(np.float64), 0, 1) * 65535
        values = (np.ceil(scaled - .5) / 65535).astype(np.float32)
    elif format in PACKED_UNORM_LEVELS:
        values = _quantize_unorm(values, PACKED_UNORM_LEVELS[format])
    elif format in FLOAT16_FORMATS:
        half = values.astype(np.float16)
        if half_toward_zero:
            overshot = np.abs(half.astype(np.float32)) > np.abs(values)
            half[overshot] = np.nextafter(half[overshot], np.float16(0))
        values = half.astype(np.float32)
    elif format not in FLOAT32_FORMATS:
        raise FxUnsupported(f"Unimplemented color format {format!r}.")
    channels = STORED_CHANNELS.get(format, 4)
    if channels < 4:
        values = values.copy()
        values[..., channels:3] = 0
        values[..., 3] = 1
    return values


class ColorTarget:
    def __init__(self, width, height, format="A8R8G8B8", mip_levels=1, samples=1, *, half_toward_zero=False):
        format = format.upper().removeprefix("D3DFMT_")
        if format not in FORMATS or width < 1 or height < 1:
            raise FxUnsupported(f"Invalid color target {width}x{height} / {format}.")
        self.width, self.height, self.format = int(width), int(height), format
        self.mip_levels = mip_levels
        self.samples = samples
        self.half_toward_zero = half_toward_zero
        self.storage = np.zeros((samples, self.height, self.width, 4), dtype=np.float32)
        self.channels = STORED_CHANNELS.get(format, 4)
        if self.channels < 4:
            self.storage[..., 3] = 1

    @property
    def pixels(self):
        if self.samples == 1:
            return self.storage[0]
        return self.quantize(self.storage.mean(axis=0))

    def quantize(self, values):
        return quantize_color(values, self.format, half_toward_zero=self.half_toward_zero)

    def clear(self, value):
        # MME passes a packed D3DCOLOR to Device.Clear, even for floating targets.
        value = np.floor(np.clip(np.asarray(value, dtype=np.float64), 0, 1) * 255) / 255
        self.storage[:] = quantize_color(value, self.format,
                                         half_toward_zero=self.half_toward_zero or self.format in FLOAT16_FORMATS)

    def reduce_mip(self, pixels):
        height, width = pixels.shape[:2]
        if (height == 1 or height % 2 == 0) and (width == 1 or width % 2 == 0):
            if height > 1:
                pixels = (pixels[0::2] + pixels[1::2]) * .5
            if width > 1:
                pixels = (pixels[:, 0::2] + pixels[:, 1::2]) * .5
            return self.quantize(pixels)

        def taps(size, one_row=False):
            if size == 1:
                return [(np.array([0]), np.array([0]))]
            count = size // 2
            index = np.arange(count)
            if size % 2 == 0:
                return [(2 * index, np.full(count, 128))]
            phase = (index + .5) / count
            if one_row:
                # D3D9Ex uses a single linear tap for a one-row texture.
                center = (index + .5) * (size / count) - .5
                left = np.floor(center).astype(np.intp)
                return [(left, np.rint((center - left) * 256).astype(np.intp))]
            left_fraction = np.rint(256 * phase * (1 + 1 / size)).astype(np.intp)
            right_fraction = np.rint(512 * (index + 1) / size).astype(np.intp)
            return [(2 * index, left_fraction), (2 * index + 1, right_fraction)]

        xs, ys = taps(width, height == 1), taps(height)
        reduced = np.zeros((max(1, height // 2), max(1, width // 2), 4), dtype=np.float64)
        for y, v in ys:
            y = y[:, None]
            y_next = np.minimum(y + 1, height - 1)
            v = v[:, None]
            for x, u in xs:
                x_next = np.minimum(x + 1, width - 1)
                # Round the top-left tap to 1/256, then preserve both axes'
                # weights when distributing the other three taps.
                top_left = ((256 - u) * (256 - v) + 128) // 256
                reduced += (pixels[y, x] * top_left[..., None]
                            + pixels[y, x_next] * (256 - v - top_left)[..., None]
                            + pixels[y_next, x] * (256 - u - top_left)[..., None]
                            + pixels[y_next, x_next] * (u + v - 256 + top_left)[..., None])
        return self.quantize(reduced / (256 * len(xs) * len(ys)))

    def copy(self):
        other = ColorTarget(self.width, self.height, self.format, self.mip_levels, self.samples,
                            half_toward_zero=self.half_toward_zero)
        other.storage[:] = self.storage
        return other


class DepthTarget:
    def __init__(self, width, height, bits=24, samples=1, stencil=None):
        self.width, self.height, self.bits = int(width), int(height), bits
        self.samples = samples
        self.storage = np.ones((samples, self.height, self.width), dtype=np.float64)
        self.has_stencil = bits == 24 if stencil is None else stencil
        self.stencil_storage = None

    @property
    def values(self):
        return self.storage[0] if self.samples == 1 else self.storage

    def quantize(self, values):
        # Integer depth codes are rounded after clipping. Float32 arithmetic
        # here can round the largest 24-bit code plus .5 up to 2**24.
        values = np.clip(np.asarray(values, dtype=np.float64), 0, 1)
        if self.bits == 32:
            return values.astype(np.float32).astype(np.float64)
        maximum = (1 << self.bits) - 1
        return np.floor(values * maximum + .5) / maximum

    def clear(self, value=1):
        self.values[:] = self.quantize(np.asarray(value))

    def stencil_plane(self):
        if not self.has_stencil:
            raise FxUnsupported("The bound depth target has no stencil channel.")
        if self.stencil_storage is None:
            self.stencil_storage = np.zeros(self.storage.shape, dtype=np.uint8)
        return self.stencil_storage

    def clear_stencil(self, value=0):
        self.stencil_plane().fill(value & 255)

    def snapshot(self):
        stencil = self.stencil_storage
        return self.storage.copy(), stencil.copy() if stencil is not None else None

    def restore(self, snapshot):
        self.storage[:] = snapshot[0]
        self.stencil_storage = snapshot[1]

    def copy(self):
        other = DepthTarget(self.width, self.height, self.bits, self.samples, self.has_stencil)
        other.storage[:] = self.storage
        if self.stencil_storage is not None:
            other.stencil_storage = self.stencil_storage.copy()
        return other


STENCIL_OPERATIONS = {
    "KEEP": lambda value, ref: value,
    "ZERO": lambda value, ref: 0,
    "REPLACE": lambda value, ref: ref,
    "INCRSAT": lambda value, ref: np.minimum(value.astype(np.uint16) + 1, 255),
    "DECRSAT": lambda value, ref: np.maximum(value.astype(np.int16) - 1, 0),
    "INVERT": lambda value, ref: ~value,
    "INCR": lambda value, ref: value + np.uint8(1),
    "DECR": lambda value, ref: value - np.uint8(1),
}


@dataclass(frozen=True)
class RasterState:
    depth_test: bool = True
    depth_write: bool = True
    depth_func: str = "LESSEQUAL"
    cull: str = "NONE"
    fill: str = "SOLID"
    alpha_test: bool = False
    alpha_func: str = "GREATER"
    alpha_ref: int = 0
    blend: bool = False
    source_blend: str = "SRCALPHA"
    destination_blend: str = "INVSRCALPHA"
    blend_op: str = "ADD"
    separate_alpha: bool = False
    source_alpha: str = "ONE"
    destination_alpha: str = "ZERO"
    alpha_op: str = "ADD"
    color_mask: int = 15
    depth_bias: float = 0
    slope_bias: float = 0
    color_mask1: int = 15
    color_mask2: int = 15
    color_mask3: int = 15
    stencil_test: bool = False
    stencil_func: str = "ALWAYS"
    stencil_ref: int = 0
    stencil_mask: int = 255
    stencil_write_mask: int = 255
    stencil_fail: str = "KEEP"
    stencil_depth_fail: str = "KEEP"
    stencil_pass: str = "KEEP"

    def apply(self, states):
        fields = {
            "zenable": ("depth_test", bool_value), "zwriteenable": ("depth_write", bool_value),
            "zfunc": ("depth_func", enum_value), "cullmode": ("cull", enum_value),
            "fillmode": ("fill", enum_value),
            "alphatestenable": ("alpha_test", bool_value), "alphafunc": ("alpha_func", enum_value),
            "alpharef": ("alpha_ref", integer_value), "alphablendenable": ("blend", bool_value),
            "srcblend": ("source_blend", enum_value), "destblend": ("destination_blend", enum_value),
            "blendop": ("blend_op", enum_value), "separatealphablendenable": ("separate_alpha", bool_value),
            "srcblendalpha": ("source_alpha", enum_value), "destblendalpha": ("destination_alpha", enum_value),
            "blendopalpha": ("alpha_op", enum_value),
            "colorwriteenable": ("color_mask", integer_value),
            "colorwriteenable1": ("color_mask1", integer_value),
            "colorwriteenable2": ("color_mask2", integer_value),
            "colorwriteenable3": ("color_mask3", integer_value),
            "depthbias": ("depth_bias", float), "slopescaledepthbias": ("slope_bias", float),
            "stencilenable": ("stencil_test", bool_value), "stencilfunc": ("stencil_func", enum_value),
            "stencilref": ("stencil_ref", integer_value), "stencilmask": ("stencil_mask", integer_value),
            "stencilwritemask": ("stencil_write_mask", integer_value),
            "stencilfail": ("stencil_fail", enum_value), "stencilzfail": ("stencil_depth_fail", enum_value),
            "stencilpass": ("stencil_pass", enum_value),
        }
        updates = {}
        for key, value in states.items():
            state = key.lower()
            if state == "twosidedstencilmode":
                if bool_value(value):
                    raise FxUnsupported("Two-sided stencil raster state is unsupported.")
                continue
            if state not in fields:
                raise FxUnsupported(f"Unimplemented raster state {key!r}.")
            name, parse = fields[state]
            updates[name] = parse(value)
        result = replace(self, **updates)
        if result.fill not in ("SOLID", "POINT"):
            raise FxUnsupported(f"Unimplemented fill mode {result.fill!r}.")
        if result.cull not in ("CW", "CCW", "NONE") or not 0 <= result.alpha_ref <= 255:
            raise FxUnsupported("Invalid culling or alpha reference.")
        if any(not 0 <= mask <= 15 for mask in (result.color_mask, result.color_mask1,
                                               result.color_mask2, result.color_mask3)):
            raise FxUnsupported("Color-write masks must be between 0 and 15.")
        compare(result.depth_func, 0, 0)
        compare(result.alpha_func, 0, 0)
        if result.stencil_test:
            compare(result.stencil_func, 0, 0)
            for operation in (result.stencil_fail, result.stencil_depth_fail, result.stencil_pass):
                if operation not in STENCIL_OPERATIONS:
                    raise FxUnsupported(f"Unimplemented stencil operation {operation!r}.")
        return result


def bool_value(value):
    text = str(value).upper().strip()
    if text not in ("FALSE", "TRUE", "0", "1"):
        raise FxUnsupported(f"Expected an explicit raster-state boolean, got {value!r}.")
    return text in ("TRUE", "1")


def enum_value(value):
    return str(value).upper().strip().removeprefix("D3DBLEND_").removeprefix("D3DBLENDOP_").removeprefix(
        "D3DCULL_").removeprefix("D3DSTENCILOP_").removeprefix("D3DFILL_")


def integer_value(value):
    text = str(value).strip().lower()
    if text in ("false", "true"):
        return int(text == "true")
    try:
        return int(text, 0)
    except ValueError as error:
        raise FxUnsupported(f"Expected a raster-state integer, got {value!r}.") from error


def blend_factor(name, source, destination, *, half_precision=False):
    name = enum_value(name)
    if name in ('INVSRCCOLOR', 'INVDESTCOLOR', 'INVSRCALPHA', 'INVDESTALPHA'):
        operand = source if name.startswith('INVSRC') else destination
        if name.endswith('ALPHA'):
            operand = operand[:, 3:4]
        factor = 1 - operand
        if half_precision:
            factor = factor.astype(np.float16).astype(np.float32)
        return np.broadcast_to(factor, source.shape)
    if name == "ZERO": return np.zeros_like(source)
    if name == "ONE": return np.ones_like(source)
    if name == "SRCCOLOR": return source
    if name == "DESTCOLOR": return destination
    if name == "SRCALPHA": return np.broadcast_to(source[:, 3:4], source.shape)
    if name == "DESTALPHA": return np.broadcast_to(destination[:, 3:4], source.shape)
    if name == "SRCALPHASAT":
        result = np.broadcast_to(np.minimum(source[:, 3:4], 1-destination[:, 3:4]), source.shape).copy()
        result[:, 3] = 1
        return result
    raise FxUnsupported(f"Unimplemented blend factor {name!r}.")


def blend_operation(name, a, b):
    if name == "ADD": return a+b
    if name == "SUBTRACT": return a-b
    if name == "REVSUBTRACT": return b-a
    if name == "MIN": return np.minimum(a, b)
    if name == "MAX": return np.maximum(a, b)
    raise FxUnsupported(f"Unimplemented blend operation {name!r}.")


def blend_factors(state, source, destination, half_precision, ignore_minmax_factors=False):
    def factor(name, operation):
        if ignore_minmax_factors and operation in ("MIN", "MAX"):
            name = "ONE"
        return blend_factor(name, source, destination, half_precision=half_precision)

    sf = factor(state.source_blend, state.blend_op)
    df = factor(state.destination_blend, state.blend_op)
    if state.separate_alpha:
        sf, df = sf.copy(), df.copy()
        sf[:, 3] = factor(state.source_alpha, state.alpha_op)[:, 3]
        df[:, 3] = factor(state.destination_alpha, state.alpha_op)[:, 3]
    return sf, df


def blend_color(state, source, destination, *, half_precision=False, ignore_minmax_factors=False):
    if not state.blend:
        return source
    sf, df = blend_factors(state, source, destination, half_precision, ignore_minmax_factors)
    a, b = source * sf, destination * df
    output = blend_operation(state.blend_op, a, b)
    if state.separate_alpha and state.alpha_op != state.blend_op:
        output[:, 3] = blend_operation(state.alpha_op, a[:, 3], b[:, 3])
    return output


def traced_blend(state, source, destination, *, half_precision=False, ignore_minmax_factors=False):
    if not state.blend:
        return {"enabled": False}
    sf, df = blend_factors(state, source, destination, half_precision, ignore_minmax_factors)
    return dict(enabled=True, source_factor=sf[0].tolist(), destination_factor=df[0].tolist(),
                operation=state.blend_op, alpha_operation=state.alpha_op if state.separate_alpha else state.blend_op)


def potentially_visible(positions, indices):
    w = positions[indices, 3]
    return ~np.all(np.isfinite(w) & (w < 0), axis=1)


def clipped_triangles(positions, attributes, indices):
    """Sutherland-Hodgman clipping in homogeneous space, carrying all varyings."""
    primitive_ids = range(len(indices))
    if not np.isfinite(positions).all():
        # A primitive with all three W values behind the eye cannot intersect
        # the clip volume. Some native shaders mark inactive geometry this way.
        visible = potentially_visible(positions, indices)
        primitive_ids = np.flatnonzero(visible)
        indices = indices[visible]
        if not np.isfinite(positions[indices]).all():
            raise FxUnsupported("Nonfinite clip-space vertex positions have undefined raster behavior.")
    # Clip the six D3D half-spaces, and exclude the undefined all-zero w vertex.
    planes = np.array([[1,0,0,1],[-1,0,0,1],[0,1,0,1],[0,-1,0,1],[0,0,1,0],[0,0,-1,1],[0,0,0,1]], dtype=float)
    triangles = positions[indices]
    distances = triangles @ planes.T
    distances[..., -1] -= 1e-10
    rejected = np.any(np.all(distances < 0, axis=1), axis=1)
    accepted = np.all(distances >= 0, axis=(1,2))
    for row, (primitive, corners) in enumerate(zip(primitive_ids, indices)):
        if rejected[row]: continue
        p = triangles[row]
        a = attributes[corners]
        if not accepted[row]:
            polygon = [(v.copy(), x.copy()) for v,x in zip(p,a)]
            for plane_index, plane in enumerate(planes):
                output = []
                if not polygon: break
                previous, previous_attribute = polygon[-1]
                previous_distance = previous @ plane - (1e-10 if plane_index==6 else 0)
                for current, current_attribute in polygon:
                    distance = current @ plane - (1e-10 if plane_index==6 else 0)
                    if (distance >= 0) != (previous_distance >= 0):
                        t = previous_distance/(previous_distance-distance)
                        output.append((previous+(current-previous)*t, previous_attribute+(current_attribute-previous_attribute)*t))
                    if distance >= 0: output.append((current,current_attribute))
                    previous,previous_attribute,previous_distance = current,current_attribute,distance
                polygon = output
            for i in range(1,len(polygon)-1):
                chosen = [polygon[0],polygon[i],polygon[i+1]]
                yield np.array([v[0] for v in chosen]),np.array([v[1] for v in chosen]),int(primitive)
        else:
            yield p,a,int(primitive)


def edge(a, b, x, y):
    return (b[0]-a[0])*(y-a[1])-(b[1]-a[1])*(x-a[0])


def _clip_point_depth(polygon, far):
    if not polygon:
        return [], 0

    def distance(position):
        return position[3] - position[2] if far else position[2]

    clipped = []
    last_retained = 0
    previous, previous_value = polygon[-1]
    prior = distance(previous)
    for current, current_value in polygon:
        depth = distance(current)
        if (prior >= 0) != (depth >= 0):
            t = prior / (prior - depth)
            position = previous + t * (current - previous)
            if not far and previous[2] == previous[3] and current[2] == current[3]:
                # Intersecting the far-plane edge with the near plane gives
                # W = Z = 0. Keep that exact through floating-point rounding.
                position[3] = 0
            position[2] = position[3] if far else 0
            clipped.append((position, previous_value + t * (current_value - previous_value)))
        if depth >= 0:
            last_retained = len(clipped)
            clipped.append((current, current_value))
        previous, previous_value, prior = current, current_value, depth
    return clipped, last_retained


def _point_depth_triangles(positions, values, near, far):
    """Clip the polygon before triangulating to preserve native point counts."""
    two_planes = near and far
    polygon = list(zip(positions, values))
    if two_planes:
        # The native two-plane fan uses the far-clipped ring advanced by one
        # vertex, then starts three vertices before the end of the near ring.
        polygon, _ = _clip_point_depth(polygon, far=True)
        polygon, _ = _clip_point_depth(polygon[1:] + polygon[:1], far=False)
        pivot = len(polygon) - 3
    else:
        # A one-plane fan repeats the last retained input vertex.
        polygon, pivot = _clip_point_depth(polygon, far)
    if len(polygon) < 3:
        return
    if any(position[3] <= 0 for position, _ in polygon):
        raise FxUnsupported("Point-filled triangles with a surviving vertex on the eye plane are unsupported.")
    polygon = polygon[pivot:] + polygon[:pivot]
    last = len(polygon) - 2
    indices = range(1, last + 1)
    # The native ordering matters when several corners round to the same
    # pixel. Each clipping path has one quad case submitted back to front.
    last_outside = positions[-1, 2] > positions[-1, 3] if far else positions[-1, 2] < 0
    reverse_quad = last_outside
    if two_planes:
        reverse_quad = positions[0, 2] < 0 and positions[1, 2] > positions[1, 3]
    reverse = last == 2 and reverse_quad
    if reverse:
        indices = reversed(indices)
    rotate_last = not reverse and (two_planes or last > 1 or not last_outside)
    for index in indices:
        if index == last and rotate_last:
            chosen = (polygon[index], polygon[index + 1], polygon[0])
        else:
            chosen = (polygon[0], polygon[index], polygon[index + 1])
        yield np.array([p for p, _ in chosen]), np.array([v for _, v in chosen])


def top_left(a, b):
    delta = b-a
    return delta[1] < 0 or delta[1] == 0 and delta[0] > 0


class RasterInputs(dict):
    pass


class Rasterizer:
    def __init__(self, width, height, fragment_batch=262144, subpixel_bits=8, derivatives=False, *, buffer=False):
        self.width,self.height = int(width),int(height)
        self.derivatives = derivatives
        self.buffer = buffer
        self.fragment_batch,self.subpixel_bits = fragment_batch,subpixel_bits
        self.stats = dict(input_triangles=0,clipped_triangles=0,shaded_fragments=0,passing_fragments=0)
        self.nonfinite = None

    def _buffer_gradient_delta(self, clip, screen, values, area):
        # Native fullscreen UV readouts show a reduced reciprocal of the
        # power-of-two triangle area. Keep analytic pixel inputs and constant
        # varyings exact, and use the same plane for derivative helper lanes.
        if (not self.buffer or self.width & (self.width - 1) or self.height & (self.height - 1)
                or not np.all(clip[:, 3] == 1)
                or not np.all((screen == 0) | (screen == [self.width, self.height]))):
            return None
        gradients = np.linalg.solve(np.column_stack([screen, np.ones(3)]), values)[:2]
        inverse = np.float32(1 / area)
        ratio = float(np.nextafter(inverse, np.float32(0))) * area
        return gradients * (ratio - 1)

    def _point_fragments(self, positions, varyings, indices, state, trace_pixels):
        """Rasterize the unit-size points of a D3D9 triangle-list point fill."""
        names = list(varyings)
        widths = [varyings[name].shape[1] for name in names]
        attributes = np.concatenate(list(varyings.values()), axis=1) if names else np.empty((len(positions), 0))
        viewport = np.array([self.width, self.height])
        scale = 1 << self.subpixel_bits
        batch = max(1, self.fragment_batch // 3)
        for start in range(0, len(indices), batch):
            triangles = indices[start:start + batch]
            clip = positions[triangles]
            active = ~np.all(np.isfinite(clip[..., 3]) & (clip[..., 3] < 0), axis=1)
            if not np.isfinite(clip[active]).all():
                raise FxUnsupported("Nonfinite clip-space vertex positions have undefined raster behavior.")
            xy, homogeneous_w = clip[..., :2], clip[..., 3:4]
            # The input primitive's side-plane rejection precedes clipping
            # and pixel rounding. Keep the generated fan intact otherwise.
            active &= ~np.any(np.all(xy < -homogeneous_w, axis=1) | np.all(xy > homogeneous_w, axis=1), axis=1)
            w, z = clip[..., 3], clip[..., 2]
            near = z < 0
            far = z > w
            active &= ~(near.all(axis=1) | far.all(axis=1))
            near_clip, far_clip = near.any(axis=1), far.any(axis=1)
            if np.any(active & ~(near_clip | far_clip) & (w <= 0).any(axis=1)):
                raise FxUnsupported("Point-filled triangles with a surviving vertex on the eye plane are unsupported.")
            primitive = start + np.flatnonzero(active)
            clip, triangles = clip[active], triangles[active]
            values = attributes[triangles]
            crossing = (near_clip | far_clip)[active]
            if crossing.any():
                expanded = []
                for p, a, index, crosses_near, crosses_far in zip(
                    clip, values, primitive, near_clip[active], far_clip[active]
                ):
                    if crosses_near or crosses_far:
                        expanded.extend((pos, attrs, index)
                                        for pos, attrs in _point_depth_triangles(p, a, crosses_near, crosses_far))
                    else:
                        expanded.append((p, a, index))
                if not expanded:
                    continue
                clip, values, primitive = map(np.asarray, zip(*expanded))
            screen = (clip[..., :2] / clip[..., 3:4] * [.5, -.5] + .5) * viewport
            grid = np.rint(screen * scale)
            cw = edge(grid[:, 0].T, grid[:, 1].T, *grid[:, 2].T) > 0
            if state.cull != "NONE":
                keep = cw != (state.cull == "CW")
                clip, values, screen, grid, cw, primitive = (
                    value[keep] for value in (clip, values, screen, grid, cw, primitive)
                )
            self.stats["clipped_triangles"] += len(clip)
            # Half-pixel points belong to the pixel on the upper or left side.
            xy = np.ceil(grid / scale - .5)
            rows, corners = np.nonzero(np.all((xy >= 0) & (xy < viewport), axis=-1))
            if not len(rows):
                continue
            x, y = xy[rows, corners].astype(int).T
            reciprocal = 1 / clip[rows, corners, 3]
            depth = clip[rows, corners, 2] * reciprocal
            vpos = np.column_stack((x, y, depth, reciprocal))
            values = values[rows, corners]
            hits = {}
            for px, py in trace_pixels:
                for index in np.flatnonzero((x == px) & (y == py)):
                    row, corner = rows[index], corners[index]
                    hits[index] = dict(xy=[px, py], primitive=int(primitive[row]),
                                       winding="CW" if cw[row] else "CCW", clip_w=clip[row, :, 3].tolist(),
                                       interpolated_clip_w=float(clip[row, corner, 3]), clip_vertices=clip[row].tolist(),
                                       screen_vertices=screen[row].tolist(), screen_barycentric=np.eye(3)[corner].tolist(),
                                       samples=[])
            chunk = x, y, depth + state.depth_bias, values, vpos, np.where(cw[rows], 1., -1.)
            yield self._pack((chunk,), names, widths, hits)

    def fragments(self, positions, varyings, indices, state, sample_offset=(0, 0), *, trace_pixels=()):
        self.stats['input_triangles'] += len(indices)
        if state.fill == "POINT":
            yield from self._point_fragments(positions, varyings, indices, state, trace_pixels)
            return
        names = list(varyings)
        widths = [varyings[name].shape[1] for name in names]
        attributes = np.concatenate([varyings[name] for name in names], axis=1) if names else np.empty((len(positions),0))
        pending = []
        hits = {}
        count = 0
        for clip, values, primitive in clipped_triangles(positions,attributes,indices):
            screen = clip[:, :2]/clip[:, 3:4]
            screen = (screen*np.array([.5,-.5])+.5)*np.array([self.width,self.height])
            grid = np.rint(screen*(1<<self.subpixel_bits)).astype(np.int64)
            area = edge(grid[0],grid[1],grid[2,0],grid[2,1])
            if not area or state.cull == ('CW' if area>0 else 'CCW'): continue
            face = 1.0 if area>0 else -1.0
            self.stats['clipped_triangles'] += 1
            if area<0:
                order=[0,2,1];clip,values,screen,grid=clip[order],values[order],screen[order],grid[order]
                area=-area
            scale = 1 << self.subpixel_bits
            lo=np.maximum(np.ceil(grid.min(axis=0)/scale-sample_offset).astype(int),0)
            hi=np.minimum(np.floor(grid.max(axis=0)/scale-sample_offset).astype(int),[self.width-1,self.height-1])
            if np.any(hi<lo): continue
            x,y=np.meshgrid(np.arange(lo[0],hi[0]+1),np.arange(lo[1],hi[1]+1));x,y=x.ravel(),y.ravel()
            qx,qy=x*scale+round(sample_offset[0]*scale),y*scale+round(sample_offset[1]*scale)
            edges=[edge(grid[a],grid[b],qx,qy) for a,b in ((1,2),(2,0),(0,1))]
            inside=np.ones(len(x),dtype=bool)
            for e,(a,b) in zip(edges,((1,2),(2,0),(0,1))): inside &= (e>0)|((e==0)&top_left(grid[a],grid[b]))
            x,y=x[inside],y[inside]
            if not len(x): continue
            # Unsapped screen planes supply interpolation; fixed subpixels decide coverage.
            float_area=edge(screen[0],screen[1],screen[2,0],screen[2,1])
            if abs(float_area)<1e-20: continue
            weights=np.column_stack([edge(screen[a],screen[b],x,y)/float_area for a,b in ((1,2),(2,0),(0,1))])
            depth=weights @ (clip[:,2]/clip[:,3])
            perspective=weights/clip[:,3]
            perspective/=perspective.sum(axis=1,keepdims=True)
            interpolated=perspective @ values
            delta = self._buffer_gradient_delta(clip, screen, values, float_area)
            if delta is not None:
                interpolated += np.column_stack([x + .5, y + .5]) @ delta
            vpos=np.column_stack([x,y,depth,weights @ (1/clip[:,3])])
            if self.derivatives:
                samples=[interpolated];locations=[vpos]
                dx = np.where(x % 2 == 0, 1, -1)
                dy = np.where(y % 2 == 0, 1, -1)
                for offset_x, offset_y in ((dx, 0), (0, dy), (dx, dy)):
                    hx, hy = x + offset_x, y + offset_y
                    helper=np.column_stack([edge(screen[a],screen[b],hx,hy)/float_area for a,b in ((1,2),(2,0),(0,1))])
                    reciprocal=helper @ (1/clip[:,3])
                    interpolated_helper = (helper / clip[:, 3]) @ values / reciprocal[:, None]
                    if delta is not None:
                        interpolated_helper += np.column_stack([hx + .5, hy + .5]) @ delta
                    samples.append(interpolated_helper)
                    locations.append(np.column_stack([hx,hy,helper @ (clip[:,2]/clip[:,3]),reciprocal]))
                interpolated=np.stack(samples,axis=1)
                vpos=np.stack(locations,axis=1)
            if sample_offset != (0, 0) or state.depth_bias or state.slope_bias:
                slopes=np.linalg.solve(np.column_stack([screen,np.ones(3)]),clip[:,2]/clip[:,3])
                depth=depth + slopes[:2] @ sample_offset + state.depth_bias + state.slope_bias*np.abs(slopes[:2]).max()
            for px, py in trace_pixels:
                for lane in np.flatnonzero((x == px) & (y == py)):
                    hits[count + int(lane)] = dict(xy=[px, py], primitive=primitive, winding='CW' if face > 0 else 'CCW',
                                                   clip_w=clip[:, 3].tolist(), interpolated_clip_w=float(1 / (weights[lane] @ (1 / clip[:, 3]))),
                                                   clip_vertices=clip.tolist(), screen_vertices=screen.tolist(),
                                                   screen_barycentric=weights[lane].tolist(),
                                                   samples=[])
            pending.append((x,y,depth,interpolated,vpos,np.full(len(x),face)))
            count+=len(x)
            if count>=self.fragment_batch:
                yield self._pack(pending,names,widths,hits);pending=[];count=0;hits={}
        if pending: yield self._pack(pending,names,widths,hits)

    @staticmethod
    def _pack(parts,names,widths,hits):
        x,y,z,values,vpos,face=[np.concatenate([p[i] for p in parts]) for i in range(6)]
        count=len(x)
        helpers=values.ndim==3
        if helpers:
            lanes = values.shape[1]
            values = values.transpose(1, 0, 2).reshape(lanes * count, values.shape[-1])
            vpos = vpos.transpose(1, 0, 2).reshape(lanes * count, vpos.shape[-1])
            face = np.tile(face, lanes)
        channels=np.split(values,np.cumsum(widths)[:-1],axis=1) if names else []
        varyings=RasterInputs(zip(names,channels));varyings['VPOS']=vpos;varyings['VFACE']=face[:,None]
        varyings.fragment_count=count
        varyings.trace_hits=hits
        varyings.derivative_signs=(np.where(x%2==0,1,-1),np.where(y%2==0,1,-1)) if helpers else None
        # This also supplies the raster position for SV_Position-normalized
        # entry structs. Legacy DX9 shaders commonly declare an unused Pos.
        varyings['POSITION0']=vpos
        return x,y,z,varyings

    def draw(self, positions, varyings, indices, shader, targets, depth, state=RasterState(), *, written_pixels=None,
             trace_pixels=(), fragments=None, coverage=None):
        self.nonfinite = None
        if not targets: raise FxUnsupported('A raster draw needs a bound color target.')
        if any((t.width,t.height)!=(self.width,self.height) for t in targets.values()):
            raise FxUnsupported('All bound color targets must match the raster viewport.')
        depth_stencil_active = state.depth_test or state.stencil_test
        if depth_stencil_active and depth is not None and (depth.width<self.width or depth.height<self.height):
            raise FxUnsupported('The depth target must cover the raster viewport. '
                                f'Depth is {depth.width}x{depth.height}, viewport is {self.width}x{self.height}.')
        if depth_stencil_active and depth is None: raise FxUnsupported('Depth or stencil testing needs a bound depth target.')
        samples = next(iter(targets.values())).samples
        if samples not in SAMPLE_OFFSETS or any(target.samples != samples for target in targets.values()):
            raise FxUnsupported('Bound color targets must share a supported sample count.')
        if depth_stencil_active and depth.samples != samples:
            raise FxUnsupported('Color and depth targets must have the same sample count.')
        if state.fill == "POINT" and (samples != 1 or "PSIZE" in varyings or "PSIZE0" in varyings or state.slope_bias):
            raise FxUnsupported("Point fill requires a single sample, unit point size and zero slope bias.")
        if state.stencil_test:
            depth.stencil_plane()
        if written_pixels is not None and samples != 1:
            raise FxUnsupported('A shared pixel coverage mask requires a single-sample target.')
        for sample, offset in enumerate(SAMPLE_OFFSETS[samples]):
            self._draw_sample(positions, varyings, indices, shader, targets, depth, state, written_pixels, sample, offset,
                              trace_pixels, fragments, coverage)

    @staticmethod
    def _test_stencil(lane, x, y, z, sample, depth, state, hits, written_pixels):
        coords = sample, y[lane], x[lane]
        plane = depth.stencil_storage
        before = plane[coords]
        mask, write_mask, ref = state.stencil_mask & 255, state.stencil_write_mask & 255, state.stencil_ref & 255
        stencil_pass = compare(state.stencil_func, ref & mask, before & mask)
        depth_before = depth.storage[coords]
        depth_pass = compare(state.depth_func, z[lane], depth_before) if state.depth_test else np.ones_like(stencil_pass)
        passed = stencil_pass & depth_pass
        eligible = True if written_pixels is None else ~written_pixels[y[lane], x[lane]]
        after = before.copy()
        tests = ((~stencil_pass, state.stencil_fail), (stencil_pass & ~depth_pass, state.stencil_depth_fail),
                 (passed, state.stencil_pass))
        for test, operation in tests:
            if operation != "KEEP" and write_mask:
                selected = test & eligible
                previous = before[selected]
                updated = STENCIL_OPERATIONS[operation](previous, ref)
                after[selected] = (previous & (255 ^ write_mask)) | (updated & write_mask)
        plane[coords] = after
        if hits:
            for row, index in enumerate(lane):
                if index in hits:
                    hits[index].update(stencil_pass=bool(stencil_pass[row]), stencil_before=int(before[row]),
                                       stencil_after=int(after[row]))
                    if stencil_pass[row] and state.depth_test:
                        hits[index].update(depth_pass=bool(depth_pass[row]), depth_before=float(depth_before[row]))
        return lane[passed]

    def _draw_sample(self, positions, varyings, indices, shader, targets, depth, state, written_pixels, sample, offset,
                     trace_pixels, fragments, coverage):
        masks = (state.color_mask, state.color_mask1, state.color_mask2, state.color_mask3)
        primary = targets.get(0)
        normalized_alpha_test = primary is not None and primary.format in UNORM8_SHADER_FORMATS
        for x,y,z,inputs in self.fragments(positions,varyings,indices,state,offset,trace_pixels=trace_pixels):
            hits = inputs.trace_hits
            watched = tuple(hits)
            self.stats['shaded_fragments']+=len(x)
            if coverage is not None:
                coverage["rasterized"][sample, y, x] = True
            for index, hit in hits.items():
                hit.update(sample=sample, inputs={name: value[index].tolist() for name, value in inputs.items()})
                fragments.append(hit)
            colors,discard,pixel_depth=shader(inputs)
            colors={slot:np.broadcast_to(value,(len(x),4)) for slot,value in colors.items()}
            alive=np.broadcast_to(np.asarray(discard)==0,(len(x),)).copy()
            alpha = None
            if state.alpha_test:
                if 0 not in colors: raise FxUnsupported('Alpha testing requires COLOR0.')
                source_alpha = colors[0][:, 3]
                alpha = compare(state.alpha_func, source_alpha, state.alpha_ref / 255)
                if normalized_alpha_test:
                    finite = np.isfinite(source_alpha)
                    alpha[finite] = compare(state.alpha_func, _reference_unorm8_codes(source_alpha[finite]),
                                            state.alpha_ref)
                alive &= alpha
            if pixel_depth is not None: z=np.broadcast_to(pixel_depth,(len(x),))
            if depth is not None: z=depth.quantize(z)
            alive &= np.isfinite(z)
            for index, hit in hits.items():
                hit.update(shader_rgba={slot: value[index].tolist() for slot, value in colors.items()},
                           discard=bool(np.broadcast_to(discard, (len(x),))[index]), depth=float(z[index]),
                           alpha_pass=None if alpha is None else bool(alpha[index]), survives_shader=bool(alive[index]),
                           depth_pass=None, coverage_pass=None, writes={})
            selected=np.flatnonzero(alive)
            pixel=y*self.width+x
            order=selected[np.argsort(pixel[selected],kind='stable')]
            starts=np.r_[0,np.flatnonzero(np.diff(pixel[order]))+1]
            if not len(order): continue
            ends=np.r_[starts[1:],len(order)]
            # One unique fragment per pixel per iteration preserves primitive
            # order for blend/depth interactions without a Python pixel loop.
            for layer in range(int((ends-starts).max())):
                active=starts+layer;active=active[active<ends]
                lane=order[active]
                if state.stencil_test:
                    lane = self._test_stencil(lane, x, y, z, sample, depth, state, hits, written_pixels)
                elif state.depth_test:
                    previous_depth = depth.storage[sample, y[lane], x[lane]]
                    depth_pass = compare(state.depth_func, z[lane], previous_depth)
                    if hits:
                        for i in np.flatnonzero(np.isin(lane, watched)):
                            hits[lane[i]].update(depth_pass=bool(depth_pass[i]), depth_before=float(previous_depth[i]))
                    lane = lane[depth_pass]
                if written_pixels is not None:
                    if hits:
                        for index in lane[np.isin(lane, watched)]:
                            hits[index]['coverage_pass'] = not bool(written_pixels[y[index], x[index]])
                    lane = lane[~written_pixels[y[lane], x[lane]]]
                if not len(lane): continue
                traced_rows = np.flatnonzero(np.isin(lane, watched)) if hits else ()
                self.stats['passing_fragments']+=len(lane)
                if coverage is not None:
                    coverage["passed"][sample, y[lane], x[lane]] = True
                for slot,target in targets.items():
                    if slot not in colors or not masks[slot]:
                        continue
                    mask = masks[slot]
                    source=colors[slot][lane]
                    finite = np.isfinite(source)
                    if not finite.all():
                        row, component = np.argwhere(~finite)[0]
                        fragment = lane[row]
                        self.nonfinite = dict(
                            stage='ps', xy=[int(x[fragment]), int(y[fragment])], sample=sample,
                            slot=slot, component=int(component), rgba=source[row].tolist(),
                            inputs={name: value[fragment].tolist() for name, value in inputs.items()})
                        raise FxUnsupported('Nonfinite pixel colors have undefined raster behavior.')
                    half_precision = target.format in FLOAT16_FORMATS
                    unorm8_write = target.format in UNORM8_SHADER_FORMATS
                    if half_precision:
                        # Native half-float writes truncate the shader output
                        # before blending. Source alpha still controls the
                        # blend when the attachment stores only R or RG.
                        source = quantize_color(source, 'A16B16G16R16F', half_toward_zero=True)
                    destination=target.storage[sample,y[lane],x[lane]]
                    if unorm8_write:
                        codes = _reference_unorm8_codes(source)
                        if state.blend:
                            source = codes.astype(np.float32) / 255
                            blended = blend_color(state, source, destination, ignore_minmax_factors=True)
                            codes = np.floor(np.clip(blended, 0, 1) * 255 + .5).astype(np.int32)
                        result = _decode_unorm8_write(codes, target.format)
                    else:
                        result = target.quantize(blend_color(state, source, destination, half_precision=half_precision))
                    for channel in range(4):
                        if mask & (1<<channel): target.storage[sample,y[lane],x[lane],channel]=result[:,channel]
                    if coverage is not None:
                        coverage[f"write_{slot}"][sample, y[lane], x[lane]] = True
                    for i in traced_rows:
                        index = lane[i]
                        hits[index]['writes'][slot] = dict(
                            before=destination[i].tolist(), source=source[i].tolist(), mask=mask,
                            after=target.storage[sample,y[index],x[index]].tolist(),
                            blend=traced_blend(state, source[i:i+1], destination[i:i+1], half_precision=half_precision,
                                               ignore_minmax_factors=unorm8_write))
                if state.depth_test and state.depth_write: depth.storage[sample,y[lane],x[lane]]=z[lane]
                if state.depth_test:
                    for i in traced_rows:
                        index = lane[i]
                        hits[index]['depth_after'] = float(depth.storage[sample,y[index],x[index]])
                if written_pixels is not None:
                    written_pixels[y[lane], x[lane]] = True
