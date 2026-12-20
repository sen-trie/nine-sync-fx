"""Isolated encoded texture views for the DX9 shader arithmetic profile."""

from array import array
from copy import copy
from contextvars import ContextVar
from hashlib import blake2b
import json
from pathlib import Path

import bpy
import numpy as np

from ...fx.errors import FxUnsupported
from ...fx.textures import FxImage
from ...nodes.library_store import mme_group_closure

ENCODED_SOURCE = "ninesync_fx_encoded_source"
ENCODED_DIGEST = "ninesync_fx_encoded_digest"
MIP_SOURCE = "ninesync_fx_mip_source"
MIP_DIGEST = "ninesync_fx_mip_digest"
MIP_LEVEL = "ninesync_fx_mip_level"
BUFFER_SOURCE = "ninesync_fx_buffer_source"
BUFFER_KEY = "ninesync_fx_buffer_key"
BUFFER_ALIASES = "ninesync_fx_buffer_aliases"
BUFFER_UPLOAD = "ninesync_fx_buffer_upload"
BUFFER_VERSION = 3
BUFFER_ATLAS = "ninesync_fx_buffer_mips"
BUFFER_VIEWPORT = "ninesync_fx_buffer_viewport"

# Only valid during one synchronous slot loop. Keep digests, never pixel
# buffers or generated IDs which can be freed when a slot rolls back.
batch_signatures = ContextVar("mme_batch_signatures", default=None)


def _pixels(image):
    pixels = array("f", [0.0]) * len(image.pixels)
    image.pixels.foreach_get(pixels)
    return pixels


def _packed_png(image):
    return (image.source == "FILE" and image.packed_file is not None and not image.is_dirty
            and not image.is_float and image.file_format == "PNG"
            and (image.alpha_mode == "STRAIGHT" or (image.alpha_mode == "NONE" and image.depth in {8, 24}))
            and not image.use_multiview)


def _signature(image, pixels=None):
    cache = batch_signatures.get()
    if cache is not None and image in cache:
        return cache[image]
    if _packed_png(image):
        data = image.packed_file.data
        kind = ("png", image.alpha_mode, image.colorspace_settings.name)
    else:
        data = _pixels(image) if pixels is None else pixels
        kind = "pixels"
    signature = blake2b(data, digest_size=32).hexdigest() + repr((kind, tuple(image.size)))
    if cache is not None:
        cache[image] = signature
    return signature


def encoded_image(image):
    # Blender's file image pixel API exposes the original encoded texels. A
    # separate Non-Color view makes interpolation happen before sRGB decoding,
    # matching MME's ordinary DX9 sampler rather than encoding a filtered result.
    packed = _packed_png(image)
    cache = batch_signatures.get()
    pixels = None if packed or (cache is not None and image in cache) else _pixels(image)
    signature = _signature(image, pixels)
    for candidate in bpy.data.images:
        if candidate.get(ENCODED_SOURCE) == image and candidate.get(ENCODED_DIGEST) == signature:
            return candidate
    name = "MME Encoded | " + image.name
    if packed:
        result = image.copy()
        result.name = name
        result.use_fake_user = False
    else:
        result = bpy.data.images.new(name, *image.size, alpha=True, float_buffer=image.is_float)
    result.colorspace_settings.name = "Non-Color"
    result.alpha_mode = "CHANNEL_PACKED"
    if not packed:
        result.pixels.foreach_set(_pixels(image) if pixels is None else pixels)
        result.update()
        # Generated buffers otherwise regenerate their blank initial state on reopen.
        result.file_format = "OPEN_EXR" if image.is_float else "PNG"
        result.pack()
    result[ENCODED_SOURCE] = image
    result[ENCODED_DIGEST] = signature
    return result


def mip_image(image, level, *, encoded):
    """Packed explicit mip view; the source image remains artist-owned."""
    pixels = _pixels(image)
    signature = _signature(image, pixels)
    for candidate in bpy.data.images:
        if (candidate.get(MIP_SOURCE) == image and candidate.get(MIP_DIGEST) == signature
                and candidate.get(MIP_LEVEL) == level and candidate.get("ninesync_fx_mip_encoded") == encoded):
            return candidate
    width, height = image.size
    chain = FxImage(np.asarray(pixels).reshape(height, width, 4), image.name).mip_chain()
    mip = chain[min(level, len(chain)-1)]
    result = bpy.data.images.new(f"MME Mip {level} | {image.name}", mip.width, mip.height,
                                 alpha=True, float_buffer=True)
    result.colorspace_settings.name = "Non-Color" if encoded else image.colorspace_settings.name
    result.alpha_mode = "CHANNEL_PACKED"
    result.pixels.foreach_set(mip.pixels.astype(np.float32).ravel())
    result.update()
    result.file_format = "OPEN_EXR"
    result.pack()
    result[MIP_SOURCE], result[MIP_DIGEST], result[MIP_LEVEL] = image, signature, level
    result["ninesync_fx_mip_encoded"] = encoded
    return result


def viewport_size(scene):
    render = scene.render
    return tuple(max(1, size * render.resolution_percentage // 100)
                 for size in (render.resolution_x, render.resolution_y))


def numeric_image(image, *, native_upload=False, material_texture=False):
    if image is None:return None
    width,height=image.size
    if not width or not height:
        path = bpy.path.abspath(image.filepath, library=image.library) if image.filepath else None
        detail = f' Source file: {path}' if path else ''
        raise FxUnsupported(f'Image {image.name!r} has no readable pixels.{detail}')
    pixels=np.empty(width*height*4,dtype=np.float32);image.pixels.foreach_get(pixels)
    texture = FxImage(pixels.reshape(height,width,4)[::-1].copy(),image.name)
    if native_upload and Path(image.filepath).suffix.lower() == '.png' and not image.is_float:
        return texture.d3dx_png_upload(material_texture=material_texture)
    return texture


def numeric_image(image, *, native_upload=False, material_texture=False):
    if image is None:return None
    width,height=image.size
    if not width or not height:
        path = bpy.path.abspath(image.filepath, library=image.library) if image.filepath else None
        detail = f' Source file: {path}' if path else ''
        raise FxUnsupported(f'Image {image.name!r} has no readable pixels.{detail}')
    pixels=np.empty(width*height*4,dtype=np.float32);image.pixels.foreach_get(pixels)
    texture = FxImage(pixels.reshape(height,width,4)[::-1].copy(),image.name)
    if native_upload and Path(image.filepath).suffix.lower() == '.png' and not image.is_float:
        return texture.d3dx_png_upload(material_texture=material_texture)
    return texture


def buffer_image(analysis, name, writer, texture_name, source, viewport):
    """Persist the base of a full-coverage, texture-only FX buffer pass."""
    from ...fx.semantics import FxSceneState, fx_is_render_target
    from .texture_pass import TexturePass

    signature = _signature(source)
    upload_kind = Path(source.filepath).suffix.lower(), source.is_float
    key = json.dumps([BUFFER_VERSION, analysis.signature, name, signature, viewport, upload_kind])
    candidates = [candidate for candidate in bpy.data.images if not candidate.get(BUFFER_ATLAS)
                  and candidate.get(BUFFER_SOURCE) == source
                  and candidate.get(BUFFER_KEY, '').startswith(f'[{BUFFER_VERSION},')]
    for candidate in candidates:
        if candidate.get(BUFFER_KEY) == key or key in json.loads(candidate.get(BUFFER_ALIASES, '[]')):
            return candidate

    program = copy(analysis.program)
    program.globals = {key: g for key, g in program.globals.items()
                       if not fx_is_render_target(g) or key == name}
    program.__dict__.pop("_const_values", None)
    state = FxSceneState()
    state.viewport = viewport
    images = {texture_name: numeric_image(source, native_upload=True, material_texture=True)}
    target = TexturePass(program, state, images).execute(name, writer, viewport)
    pixels = target.pixels[::-1].ravel()
    for candidate in candidates:
        if (candidate.get(ENCODED_DIGEST) == signature and candidate.get(BUFFER_UPLOAD) == repr(upload_kind)
                and tuple(candidate.get(BUFFER_VIEWPORT, ())) == tuple(viewport)
                and tuple(candidate.size) == (target.width, target.height)
                and candidate.packed_file and candidate.colorspace_settings.name == 'Non-Color'
                and candidate.alpha_mode == 'CHANNEL_PACKED'
                and np.array_equal(np.asarray(_pixels(candidate)), pixels)):
            aliases = json.loads(candidate.get(BUFFER_ALIASES, '[]'))
            aliases.append(key)
            candidate[BUFFER_ALIASES] = json.dumps(aliases)
            return candidate
    result = bpy.data.images.new("MME Buffer | " + name, target.width, target.height, alpha=True)
    try:
        result.colorspace_settings.name = "Non-Color"
        result.alpha_mode = "CHANNEL_PACKED"
        result.pixels.foreach_set(pixels)
        result.update()
        result.file_format = "PNG"
        result.pack()
        result[BUFFER_SOURCE] = source
        result[BUFFER_KEY] = key
        result[BUFFER_VIEWPORT] = viewport
        result[ENCODED_DIGEST] = signature
        result[BUFFER_UPLOAD] = repr(upload_kind)
    except Exception:
        bpy.data.images.remove(result)
        raise
    return result


def buffer_mip_atlas(image):
    """Arrange level images in contiguous rows with independent texel addressing."""
    from .raster import ColorTarget

    width, height = image.size
    levels = max(width, height).bit_length()
    rows = []
    offset = 0
    for level in range(levels):
        w, h = max(1, width >> level), max(1, height >> level)
        rows.append((w, h, offset))
        offset += h
    source = image[BUFFER_SOURCE]
    for candidate in bpy.data.images:
        if (candidate.get(BUFFER_ATLAS) and candidate.get(BUFFER_SOURCE) == source
                and candidate.get(BUFFER_KEY) == image[BUFFER_KEY]):
            return candidate, rows

    target = ColorTarget(width, height, mip_levels=levels)
    data = np.asarray(_pixels(image)).reshape(height, width, 4)[::-1]
    chain = FxImage(data, image.name, mip_levels=levels, reduce_mip=target.reduce_mip).mip_chain()
    pixels = np.zeros((offset, width, 4), dtype=np.float32)
    for level, (w, h, start) in zip(chain, rows):
        pixels[start:start+h, :w] = level.pixels
    atlas = bpy.data.images.new("MME Buffer Mips | " + image.name, width, offset, alpha=True)
    try:
        atlas.colorspace_settings.name = "Non-Color"
        atlas.alpha_mode = "CHANNEL_PACKED"
        atlas.pixels.foreach_set(pixels[::-1].ravel())
        atlas.update()
        atlas.file_format = "PNG"
        atlas.pack()
        for key in (BUFFER_SOURCE, BUFFER_KEY, BUFFER_VIEWPORT, ENCODED_DIGEST, BUFFER_UPLOAD):
            atlas[key] = image[key]
        atlas[BUFFER_ATLAS] = True
    except Exception:
        bpy.data.images.remove(atlas)
        raise
    return atlas, rows


def views_current(trees, scene=None, *, samplers=None):
    signatures = {}
    groups = mme_group_closure(trees)
    if samplers:
        groups.add(samplers)
    for tree in groups:
        for node in tree.nodes:
            if tree == samplers and not node.get("ninesync_fx_sampler"):
                continue
            image = node.image if node.type == "TEX_IMAGE" else (
                node.inputs["Image"].default_value if node.bl_idname == "GeometryNodeImageTexture" else None)
            if image and BUFFER_SOURCE in image:
                source_key, digest_key = BUFFER_SOURCE, ENCODED_DIGEST
                source = image.get(BUFFER_SOURCE)
                if (not source or not image.get(BUFFER_KEY, '').startswith(f'[{BUFFER_VERSION},')
                        or scene is not None and tuple(image[BUFFER_VIEWPORT]) != viewport_size(scene)
                        or image[BUFFER_UPLOAD] != repr((Path(source.filepath).suffix.lower(), source.is_float))):
                    return False
            else:
                source_key, digest_key = (MIP_SOURCE, MIP_DIGEST) if image and MIP_SOURCE in image else (ENCODED_SOURCE, ENCODED_DIGEST)
            source = image.get(source_key) if image else None
            if image and source_key in image and not source:
                return False
            if source:
                if source not in signatures:
                    signatures[source] = _signature(source)
                if image.get(digest_key) != signatures[source]:
                    return False
    return True


def discard_unused():
    for image in list(bpy.data.images):
        if (ENCODED_SOURCE in image or MIP_SOURCE in image or BUFFER_SOURCE in image) and image.users == 0:
            bpy.data.images.remove(image)
