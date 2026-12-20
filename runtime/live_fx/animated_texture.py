"""Constant-rate animated material textures, stored as packed frame tiles."""

from math import ceil, sqrt
from pathlib import Path

import bpy
import numpy as np

from ...fx.annotations import fx_annotation
from ...fx.errors import FxUnsupported
from ...nodes.socket import MmeSock
from .node_library import call, helper

_MAX_PIXELS = 24 * 1024**2


def frame_atlas(path, *, wrap=False, color=False):
    path = Path(path).resolve()
    stamp = f"{path}:{path.stat().st_mtime_ns}"
    if color:
        stamp += ":rgba"
    if wrap:
        stamp += ":wrap"
    for image in bpy.data.images:
        if image.get("ninesync_animation") == stamp:
            return image
    try:
        from PIL import Image
    except ImportError as error:
        raise FxUnsupported("Animated material textures require Pillow in Blender.") from error
    with Image.open(path) as source:
        first = int(bool(source.info.get("default_image")))
        count = getattr(source, "n_frames", 1) - first
        w, h = source.width + 2, source.height + 2
        # Oversized opaque monochrome animations can store three frames
        # per tile without resampling. Validate every pixel before use.
        # Full-color accessory animations need four channels per frame.
        budget = 2 * _MAX_PIXELS if color else _MAX_PIXELS
        lanes = 3 if not color and w*h*count > budget else 1
        tiles = ceil(count / lanes)
        columns = min(tiles, ceil(sqrt(tiles*h/w)))
        rows = ceil(tiles/columns)
        # Fill Blender's bottom-up float upload buffer directly. This avoids
        # converting the complete atlas twice for 300-frame sdPBR packs.
        if w*h*columns*rows > budget or max(h*rows, w*columns) > 16384:
            raise FxUnsupported("Animated texture exceeds the packed frame budget.")
        pixels = np.zeros((h*rows, w*columns, 4), np.float32)
        if lanes > 1:
            pixels[..., 3] = 255
        duration = None
        for index in range(count):
            source.seek(first + index)
            delay = source.info.get("duration", 0)
            if (delay < 0 or (not delay and source.format != "GIF")
                    or duration is not None and delay != duration):
                raise FxUnsupported("Animated material textures require a constant positive frame duration.")
            duration = delay
            frame = np.asarray(source.convert("RGBA"))
            y, x = divmod(index // lanes, columns)
            tile = pixels[::-1][y*h:(y+1)*h, x*w:(x+1)*w]
            if lanes > 1:
                if not np.all(frame[..., 3] == 255) or not np.all(frame[..., :3] == frame[..., :1]):
                    raise FxUnsupported("Oversized animated textures require opaque grayscale frames.")
                channel = index % lanes
                tile, frame = tile[..., channel:channel+1], frame[..., :1]
            tile[:] = np.pad(frame, ((1, 1), (1, 1), (0, 0)), mode="wrap" if wrap else "edge")
    pixels /= 255
    image = bpy.data.images.new("MME Frames | " + path.name, w*columns, h*rows, alpha=True)
    image.colorspace_settings.name = "Non-Color"
    image.alpha_mode = "CHANNEL_PACKED"
    image.pixels.foreach_set(pixels.ravel())
    del tile, pixels
    image.update()
    image.file_format = "PNG"
    image.pack()
    image["ninesync_animation"] = stamp
    image["frame_grid"] = (columns, rows, count)
    image["frame_rate"] = 1000 / duration if duration else 0
    image["frame_lanes"] = lanes
    return image


def _address(B, inputs, packed=False):
    x, y, count = B.split_vector(inputs["Grid"])
    u, v, _ = B.split_vector(inputs["UV"])
    dx, dy, _ = B.split_vector(inputs["Texel"])
    index = B.unary("floor", inputs["Frame"])
    frame = B.sub(index, B.mul(B.unary("floor", B.div(index, count)), count))
    extra = []
    if packed:
        tile = B.unary("floor", B.div(frame, 3.0))
        channel = B.sub(frame, B.mul(tile, 3.0))
        mask = B.vector_of([B.cmp("==", channel, i) for i in range(3)])
        extra.append(("Mask", mask, "NodeSocketVector"))
        frame = tile
    row = B.unary("floor", B.div(frame, x))
    col = B.sub(frame, B.mul(row, x))

    def coordinate(value, tile, tiles, step):
        value = B.min(1.0, B.max(0.0, value))
        inner = B.sub(B.div(1.0, tiles), B.mul(2.0, step))
        return B.add(B.div(tile, tiles), B.add(step, B.mul(value, inner)))

    return [("U", coordinate(u, col, x, dx), "NodeSocketFloat"),
            ("V", coordinate(v, row, y, dy), "NodeSocketFloat"), *extra]


def frame_uv(env, texture, image, u, v):
    B = env.backend
    speed = float(fx_annotation(texture, "Speed", env.program, 1.0))
    offset = float(fx_annotation(texture, "Offset", env.program, 0.0))
    time = env.driven("Animation seconds", env.scene)
    if not image["frame_rate"]:
        env.warnings.add("GIF has no frame delays. Assuming 10 frames per second.")
    return timed_uv(B, image, u, v, time, speed, offset)


def timed_uv(B, image, u, v, time, speed, offset):
    frame = B.mul(B.add(B.mul(time, speed), offset), image["frame_rate"] or 10)
    fields = [(name, "NodeSocketVector") for name in ("Grid", "UV", "Texel")]
    fields.append(("Frame", "NodeSocketFloat"))
    packed = image.get("frame_lanes", 1) == 3
    label = "Grayscale animation address" if packed else "Animated texture address"
    group = helper(type(B), B.tree.bl_idname, label, 1, fields, lambda b, ports: _address(b, ports, packed))
    width, height = image.size
    outputs = call(B, group, label, {
        "Grid": tuple(image["frame_grid"]), "UV": B.vector_of((u, v, 0.0), force=True),
        "Texel": (1/width, 1/height, 0.0), "Frame": frame,
    })
    return MmeSock(outputs["U"]), MmeSock(outputs["V"]), MmeSock(outputs["Mask"]) if packed else None
