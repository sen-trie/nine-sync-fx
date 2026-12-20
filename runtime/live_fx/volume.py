"""Static DDS volume sampling using a tiled, packed Blender image."""

from math import isqrt
from pathlib import Path

import bpy
import numpy as np

from ...fx.errors import FxUnsupported
from ...fx.volume import load_dds_volume
from ...nodes.socket import MmeSock
from .node_library import call, helper


def volume_image(path):
    path = Path(path).resolve()
    stamp = f"{path}:{path.stat().st_mtime_ns}"
    for image in bpy.data.images:
        if image.get("ninesync_volume") == stamp:
            return image
    volume = load_dds_volume(path)
    if volume is None or len(volume.levels) != 1:
        raise FxUnsupported("Live volume sampling requires a single-level DDS volume.")
    cols = isqrt(volume.depth - 1) + 1
    rows = (volume.depth + cols - 1) // cols
    width, height = volume.width + 2, volume.height + 2
    # Direct bottom-up upload keeps the staging buffer and float image
    # within the previous three-buffer peak even for 300-slice packs.
    if cols * rows * width * height > 24 * 1024**2 or max(cols * width, rows * height) > 16384:
        raise FxUnsupported("DDS volume exceeds the packed atlas budget.")
    # Opposite-edge gutters keep wrapped bilinear taps inside the tile.
    pixels = np.zeros((rows * height, cols * width, 4), dtype=np.float32)
    for index, plane in enumerate(volume.levels[0]):
        y, x = divmod(index, cols)
        tile = pixels[::-1][y * height:(y + 1) * height, x * width:(x + 1) * width]
        tile[:] = np.pad(plane[..., [2, 1, 0, 3]], ((1, 1), (1, 1), (0, 0)), mode="wrap")
    pixels /= 255
    if not volume.alpha:
        pixels[..., 3] = 1
    image = bpy.data.images.new("MME Volume | " + path.name, cols * width, rows * height,
                                alpha=True, float_buffer=True)
    image.colorspace_settings.name = "Non-Color"
    image.alpha_mode = "CHANNEL_PACKED"
    image.pixels.foreach_set(pixels.ravel())
    del tile, pixels
    image.update()
    image.file_format = "OPEN_EXR"
    image.pack()
    image["volume_grid"] = (cols, rows, volume.depth)
    image["ninesync_volume"] = stamp
    return image


def sample_volume(env, image, uvw):
    def emit(B, fields):
        cols, rows, depth = B.split_vector(fields["Grid"])
        dx, dy, _ = B.split_vector(fields["Gutter"])
        u, v, w = B.split_vector(fields["UVW"])

        def inset(coord, pad):
            return B.mad(B.unary("frac", coord), B.sub(1., B.mul(2., pad)), pad)

        x, y = inset(u, dx), inset(v, dy)
        z = B.sub(B.mul(B.unary("frac", w), depth), .5)
        low = B.unary("floor", z)
        outputs = []
        for suffix, index in (("0", low), ("1", B.add(low, 1.))):
            index = B.select(B.cmp("<", index, 0.), B.sub(depth, 1.),
                             B.select(B.cmp(">=", index, depth), 0., index))
            row = B.unary("floor", B.div(index, cols))
            col = B.sub(index, B.mul(row, cols))
            outputs.extend([("U" + suffix, B.div(B.add(col, x), cols), "NodeSocketFloat"),
                            ("V" + suffix, B.div(B.add(row, y), rows), "NodeSocketFloat")])
        return outputs + [("Weight", B.unary("frac", z), "NodeSocketFloat")]

    B = env.backend
    fields = tuple((key, "NodeSocketVector") for key in ("UVW", "Grid", "Gutter"))
    group = helper(type(B), B.tree.bl_idname, "Volume slice address", 1, fields, emit)
    cols, rows, depth = image["volume_grid"]
    coords = call(B, group, "Volume slice address", {
        "UVW": B.vector_of(uvw, force=True), "Grid": (cols, rows, depth),
        "Gutter": (cols / image.size[0], rows / image.size[1], 0.),
    })

    def read(suffix):
        u, v = MmeSock(coords["U" + suffix]), MmeSock(coords["V" + suffix])
        if env.stage == "ps":
            return env.sample_base_linear(image, u, v, "EXTEND")
        return env.sample_image(image, u, v, "Linear", "EXTEND")

    weight = MmeSock(coords["Weight"])
    return [B.mad(B.sub(b, a), weight, a) for a, b in zip(read("0"), read("1"))]
