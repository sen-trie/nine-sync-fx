"""Static material cube maps. Keep the address math independent of the image."""

from pathlib import Path

import bpy
import numpy as np

from ...fx.dds import load_cube_faces
from ...nodes.socket import MmeSock
from .node_library import call, helper


def cube_image(path, level=0):
    path = Path(path).resolve()
    stamp = f"{path}:{path.stat().st_mtime_ns}"
    if level:
        stamp += f":mip{level}"
    for image in bpy.data.images:
        if image.get("ninesync_cube") == stamp:
            return image
    faces = load_cube_faces(path, level)
    # One replicated texel on each edge prevents bilinear taps crossing tiles.
    tiles = np.pad(faces, ((0, 0), (1, 1), (1, 1), (0, 0)), mode="edge")
    pixels = np.concatenate([np.concatenate(tiles[i::2], axis=1) for i in (0, 1)])
    h, w = pixels.shape[:2]
    image = bpy.data.images.new("MME Cube | " + path.name, w, h, alpha=True, float_buffer=True)
    image.colorspace_settings.name = "Non-Color"
    image.alpha_mode = "CHANNEL_PACKED"
    image.pixels.foreach_set(pixels[::-1].flatten())
    image.update()
    image.file_format = "OPEN_EXR"
    image.pack()
    image["ninesync_cube"] = stamp
    return image


def address(B, xyz, scale):
    x, y, z = xyz
    ax, ay, az = [B.unary("abs", a) for a in xyz]
    major = B.max(ax, B.max(ay, az))
    is_x, is_y = B.cmp(">=", ax, major), B.cmp(">=", ay, az)

    def axis(a, b, c):
        return B.select(is_x, a, B.select(is_y, b, c))

    negative = B.cmp("<", axis(x, y, z), 0.0)
    sign = B.select(negative, -1.0, 1.0)
    u = axis(B.neg(B.mul(sign, z)), x, B.mul(sign, x))
    v = axis(B.neg(y), B.mul(sign, z), B.neg(y))
    factor = B.div(B.mul(0.5, scale), B.max(major, 1e-20))
    return (B.div(B.add(axis(0.5, 1.5, 2.5), B.mul(u, factor)), 3.0),
            B.mul(B.add(B.add(negative, 0.5), B.mul(v, factor)), 0.5))


def cube_uv(B, direction, image):
    def emit(backend, inputs):
        u, v = address(backend, backend.split_vector(inputs["Direction"]), inputs["Scale"])
        return [("U", u, "NodeSocketFloat"), ("V", v, "NodeSocketFloat")]

    fields = (("Direction", "NodeSocketVector"), ("Scale", "NodeSocketFloat"))
    group = helper(type(B), B.tree.bl_idname, "Cube face address", 1, fields, emit)
    outputs = call(B, group, "Cube face address", {
        "Direction": B.vector_of(direction, force=True), "Scale": 1 - 6 / image.size[0],
    })
    return MmeSock(outputs["U"]), MmeSock(outputs["V"])
