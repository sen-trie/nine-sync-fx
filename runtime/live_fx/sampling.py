"""Explicit filtering of packed RGBA8 render-target levels in material nodes."""

from contextvars import ContextVar
from os.path import basename

import bpy
import numpy as np

from ...nodes.socket import MmeSock
from .images import BUFFER_ATLAS, _pixels, buffer_mip_atlas
from .node_library import (BINDING, BINDING_CONFIG, BINDING_IMAGE, BINDING_SEAL, binding_seal,
                           call, discard_groups, helper, inputs, owned_children)

VECTOR = "NodeSocketVector"
COLOR = "NodeSocketColor"
FLOAT = "NodeSocketFloat"
sampler_templates = ContextVar("mme_sampler_templates", default=None)
TAPS = ("Top left", "Top right", "Bottom left", "Bottom right")
ADDRESS_INPUTS = tuple((name, VECTOR) for name in ("UV", "Mip size", "Mip origin", "Atlas scale"))
FILTER_INPUTS = tuple(field for tap in TAPS for field in ((tap, COLOR), (tap + " alpha", FLOAT)))
FILTER_INPUTS += (("Horizontal weight", FLOAT), ("Vertical weight", FLOAT))


def _texture_footprint(B, u, v, texture_size, viewport, *, screen=None):
    """Recover UV changes from height gradients in the screen basis."""
    geometry = B.new("ShaderNodeNewGeometry")
    normal = MmeSock(geometry.outputs["True Normal"])
    if screen is None:
        window = B.new("ShaderNodeTexCoord")
        screen_x, screen_y, _ = B.split_vector(MmeSock(window.outputs["Window"]))
    else:
        screen_x, screen_y = screen

    def vector(operation, a, b):
        node = B.new("ShaderNodeVectorMath")
        node.operation = operation
        B.feed(node.inputs[0], a)
        B.feed(node.inputs["Scale" if operation == "SCALE" else 1], b)
        return MmeSock(node.outputs["Value" if operation == "DOT_PRODUCT" else "Vector"])

    def dot(a, b):
        return vector("DOT_PRODUCT", a, b)

    def oriented_area(a, b):
        return dot(normal, vector("CROSS_PRODUCT", a, b))

    def gradient(height):
        bump = B.new("ShaderNodeBump")
        bump.label = "Surface derivative"
        bump.inputs["Distance"].default_value = 1.0
        bump.inputs["Filter Width"].default_value = 1.0
        B.feed(bump.inputs["Normal"], normal)
        B.feed(bump.inputs["Height"], height)
        perturbed = MmeSock(bump.outputs["Normal"])
        return vector("SUBTRACT", normal, vector("SCALE", perturbed, B.div(1.0, dot(normal, perturbed))))

    gu, gx, gy = map(gradient, (u, screen_x, screen_y))
    gv = gu if v is u else gradient(v)
    det = oriented_area(gx, gy)
    width, height = viewport
    tw, th = texture_size
    dx = [B.mul(size / width, B.div(oriented_area(grad, gy), det)) for grad, size in ((gu, tw), (gv, th))]
    dy = [B.mul(size / height, B.div(oriented_area(gx, grad), det)) for grad, size in ((gu, tw), (gv, th))]
    return dx, dy, B.cmp(">", B.unary("abs", det), 1e-12)


def surface_gradient(B, value, screen):
    """Change per unit window coordinate, with D3D's downward screen Y."""
    def emit(backend, ports):
        field = ports["Field"]
        dx, dy, valid = _texture_footprint(backend, field, field, (1, 1), (1, 1),
                                           screen=(ports["Screen X"], ports["Screen Y"]))
        return [("X", backend.select(valid, dx[0], 0.0), FLOAT),
                ("Y", backend.select(valid, backend.sub(0.0, dy[0]), 0.0), FLOAT)]

    values = {"Field": value, "Screen X": screen[0], "Screen Y": screen[1]}
    group = helper(type(B), "ShaderNodeTree", "Surface gradient", 2, tuple((k, FLOAT) for k in values), emit)
    outputs = call(B, group, "Surface gradient", values)
    return MmeSock(outputs["X"]), MmeSock(outputs["Y"])


def _atlas_row_offset(B, rows, level):
    if len(rows) == 1:
        return 0.0
    # Store row origins as two bytes so each channel survives a half-float GPU
    # lookup. Put the steps halfway between integer mip levels.
    divisor = 1 << (len(rows) - 1).bit_length()
    lookup = B.new("ShaderNodeValToRGB")
    lookup.label = "Mip row offsets"
    ramp = lookup.color_ramp
    ramp.interpolation = "CONSTANT"
    ramp.elements[0].color = (0.0, 0.0, 0.0, 1.0)
    ramp.elements.remove(ramp.elements[1])
    for index, (_, _, offset) in enumerate(rows[1:], 1):
        entry = ramp.elements.new((index - .5) / divisor)
        entry.color = ((offset >> 8) / 256, (offset & 255) / 256, 0.0, 1.0)
    B.feed(lookup.inputs["Fac"], B.mul(level, 1 / divisor))
    # Each product is an exact byte shift, and every valid row sums exactly.
    return B.vm("DOT_PRODUCT", "Decode mip row", MmeSock(lookup.outputs["Color"]),
                (65536.0, 256.0, 0.0), output="Value")


def _atlas_levels(B, rows, level):
    base_width, base_height, _ = rows[0]
    scale = B.pow(2.0, level)
    scaled = B.vm("DIVIDE", "Mip dimensions", (base_width, base_height, 1.0), scale)
    size = B.vm("MAXIMUM", "Mip size", B.vm("FLOOR", "Whole texels", scaled), (1.0, 1.0, 1.0))
    offset = _atlas_row_offset(B, rows, level)
    # Mip rows are contiguous. Once the lower rectangle is known, its height
    # determines the next row. At the last level, the size is already 1 by 1.
    next_size = B.vm("MAXIMUM", "Next mip size",
                     B.vm("FLOOR", "Whole texels", B.vm("SCALE", "Half mip", size, scale=.5)),
                     (1.0, 1.0, 1.0))
    _, height, _ = B.split_vector(size)
    next_offset = B.min(B.add(offset, height), float(rows[-1][2]))
    return (size, B.vector_of((0.0, offset, 0.0))), (next_size, B.vector_of((0.0, next_offset, 0.0)))


def _atlas_coordinates(B, mip, uv, scale, extension):
    size, origin = mip

    def address(index, length):
        if extension == "EXTEND":
            limit = B.vm("SUBTRACT", "Last texel", length, (1.0, 1.0, 1.0))
            return B.vm("MINIMUM", "Clamp UV", B.vm("MAXIMUM", "First texel", index, (0.0, 0.0, 0.0)), limit)
        period = B.vm("SCALE", "Mirror period", length, scale=2.0) if extension == "MIRROR" else length
        wrapped = B.vm("WRAP", "Wrap UV", index, period, c=(0.0, 0.0, 0.0))
        if extension == "MIRROR":
            end = B.vm("SUBTRACT", "Mirror end", period, (1.0, 1.0, 1.0))
            return B.vm("MINIMUM", "Mirror UV", wrapped, B.vm("SUBTRACT", "Reflected texel", end, wrapped))
        return wrapped

    texel = B.vm("MULTIPLY_ADD", "Texel space", uv, size, c=(-.5, -.5, 0.0))
    lo = B.vm("FLOOR", "First bilinear texel", texel)
    fx, fy, _ = B.split_vector(B.vm("FRACTION", "Bilinear weights", texel))

    origin_center = B.vm("ADD", "Atlas origin at texel center", origin, (.5, .5, 0.0))

    def coordinate(index):
        center = B.vm("ADD", "Atlas texel center", address(index, size), origin_center)
        return B.vm("MULTIPLY_ADD", "Atlas UV", center, scale, c=(0.0, 1.0, 0.0))

    # The address policies apply independently on each axis. Resolve the two
    # diagonal taps and pair their components for the other two.
    first = coordinate(lo)
    last = coordinate(B.vm("ADD", "Bilinear neighbor", lo, (1.0, 1.0, 0.0)))
    left, top, z = B.split_vector(first)
    right, bottom, _ = B.split_vector(last)
    return [first, B.vector_of((right, top, z)), B.vector_of((left, bottom, z)), last], fx, fy


def _sampler_helpers(backend_type, extension, opaque=False):
    def emit_address(B, values):
        coords, x, y = _atlas_coordinates(B, (values["Mip size"], values["Mip origin"]),
                                          values["UV"], values["Atlas scale"], extension)
        return [*((name, value, VECTOR) for name, value in zip(TAPS, coords)),
                ("Horizontal weight", x, FLOAT), ("Vertical weight", y, FLOAT)]

    address = helper(backend_type, "ShaderNodeTree", "Mip atlas address " + extension, 2, ADDRESS_INPUTS, emit_address)
    return address, _filter_group(backend_type, opaque)


def _filter_group(backend_type, opaque=False):
    def emit_filter(B, values):
        samples = [(values[tap], 1.0 if opaque else values[tap + " alpha"]) for tap in TAPS]
        color, alpha = bilinear(B, (samples[:2], samples[2:]), values["Horizontal weight"],
                                values["Vertical weight"])
        return [("Color", color, COLOR)] if opaque else [("Color", color, COLOR), ("Alpha", alpha, FLOAT)]

    if opaque:
        fields = tuple(field for field in FILTER_INPUTS if not field[0].endswith(" alpha"))
        return helper(backend_type, "ShaderNodeTree", "Bilinear RGB", 1, fields, emit_filter)
    return helper(backend_type, "ShaderNodeTree", "Bilinear RGBA", 1, FILTER_INPUTS, emit_filter)


def _atlas_bilinear(B, atlas, mip, uv, extension, helpers):
    width, height = atlas.size
    scale = (1 / width, -1 / height, 1.0)
    if helpers is None:
        coords, x, y = _atlas_coordinates(B, mip, uv, scale, extension)
        samples = [B.image_sample_vector(atlas, "Closest", "EXTEND", coord) for coord in coords]
        return bilinear(B, (samples[:2], samples[2:]), x, y)

    address, filter_rgba = helpers
    coordinates = call(B, address, "Address mip texels", {
        "UV": uv, "Mip size": mip[0], "Mip origin": mip[1], "Atlas scale": scale,
    })
    return _filter_taps(B, atlas, "EXTEND", coordinates, filter_rgba, "atlas")


def _filter_taps(B, image, extension, coordinates, filter_rgba, label):
    values = {name: MmeSock(coordinates[name]) for name in ("Horizontal weight", "Vertical weight")}
    opaque = "Alpha" not in filter_rgba.interface.items_tree
    for tap in TAPS:
        color, alpha = B.image_sample_vector(image, "Closest", extension, MmeSock(coordinates[tap]))
        node = color.socket.node
        node.label = f"{tap} {label} read"
        node.hide = True
        values[tap] = color
        if not opaque:
            values[tap + " alpha"] = alpha
    filtered = call(B, filter_rgba, f"Filter {label} texels", values)
    return MmeSock(filtered["Color"]), 1.0 if opaque else MmeSock(filtered["Alpha"])


def mix_sample(B, a, b, weight):
    color = B.native_node(
        "ShaderNodeMix", "Filter Color", {"data_type": "RGBA", "blend_type": "MIX", "clamp_factor": False},
        [("Factor_Float", weight), ("A_Color", a[0]), ("B_Color", b[0])], "Result_Color",
    )
    if B.known(a[1]) == B.known(b[1]) == 1.0:
        return color, 1.0
    alpha = B.native_node(
        "ShaderNodeMix", "Filter Alpha", {"data_type": "FLOAT", "clamp_factor": False},
        [("Factor_Float", weight), ("A_Float", a[1]), ("B_Float", b[1])], "Result_Float",
    )
    return color, alpha


def bilinear(B, samples, fx, fy):
    top, bottom = (mix_sample(B, a, b, fx) for a, b in samples)
    return mix_sample(B, top, bottom, fy)


def unpack_sample(B, sample):
    color, alpha = sample
    if color.socket.type == "VECTOR":
        return [*B.split_vector(color), alpha]
    split = B.new("ShaderNodeSeparateColor")
    B.feed(split.inputs[0], color)
    return [*[MmeSock(socket) for socket in split.outputs[:3]], alpha]


def _base_address_group(backend_type):
    fields = tuple((name, VECTOR) for name in ("UV", "Size", "Step", "Center", "Right", "Down"))

    def emit(B, values):
        texel = B.vm("MULTIPLY_ADD", "Texel space", values["UV"], values["Size"], c=(-.5, -.5, 0.0))
        lo = B.vm("FLOOR", "First bilinear texel", texel)
        fx, fy, _ = B.split_vector(B.vm("FRACTION", "Bilinear weights", texel))
        center = B.vm("MULTIPLY_ADD", "Base texel UV", lo, values["Step"], c=values["Center"])
        coords = [center] + [B.vm("ADD", "Bilinear neighbor", center, values[key])
                             for key in ("Right", "Down", "Step")]
        return [*((name, value, VECTOR) for name, value in zip(TAPS, coords)),
                ("Horizontal weight", fx, FLOAT), ("Vertical weight", fy, FLOAT)]

    return helper(backend_type, "ShaderNodeTree", "Base texel address", 1, fields, emit)


def base_texel_inputs(size):
    width, height = size
    dx, dy = 1 / width, -1 / height
    return {
        "Size": (width, height, 1.0),
        "Step": (dx, dy, 0.0), "Center": (.5 * dx, 1 + .5 * dy, 0.0),
        "Right": (dx, 0.0, 0.0), "Down": (0.0, dy, 0.0),
    }


def sample_base_linear(B, image, u, v, extension):
    # Only the math is shared. Texture bindings and wrap modes belong to the slot.
    coords = call(B, _base_address_group(type(B)), "Address base texels", {
        "UV": B.vector_of((u, v, 0.0)), **base_texel_inputs(image.size),
    })
    return unpack_sample(B, _filter_taps(B, image, extension, coords, _filter_group(type(B)), "base"))


def _anisotropic_footprint(B, dx, dy, texture_size, max_anisotropy):
    ux, vx = dx
    uy, vy = dy

    def square(x):
        return B.mul(x, x)

    # The eigenvectors of the texel-space footprint give its sampling direction.
    a, c = B.add(square(ux), square(uy)), B.add(square(vx), square(vy))
    b = B.add(B.mul(ux, vx), B.mul(uy, vy))
    discriminant = B.unary("sqrt", B.add(square(B.sub(a, c)), B.mul(4.0, square(b))))
    major_squared = B.mul(.5, B.add(B.add(a, c), discriminant))
    major = B.unary("sqrt", major_squared)
    area = B.unary("abs", B.sub(B.mul(ux, vy), B.mul(vx, uy)))
    minor = B.max(B.div(area, B.max(major, 1e-12)), B.div(major, max_anisotropy))
    ratio = B.div(major, B.max(minor, 1e-12))
    # Four samples cover up to 4:1. Blend to the engine over the next unit
    # so rotation across that limit does not switch abruptly.
    confidence = B.min(1.0, B.max(0.0, B.sub(5.0, ratio)))
    first_axis = B.cmp(">=", a, c)
    direction = (B.select(first_axis, B.sub(major_squared, c), b),
                 B.select(first_axis, b, B.sub(major_squared, a)))
    length = B.unary("sqrt", B.add(square(direction[0]), square(direction[1])))
    span = B.max(0.0, B.sub(major, minor))
    distance = B.div(span, B.max(length, 1e-12))
    shift = tuple(B.mul(value, B.div(distance, size)) for value, size in zip(direction, texture_size))
    return minor, shift, confidence


def _sample_buffer_mips(B, image, viewport, u, v, extension, max_anisotropy, helpers=None, *, engine_uv=None):
    atlas, rows = buffer_mip_atlas(image)
    dx, dy, valid = _texture_footprint(B, u, v, image.size, viewport)
    # The atlas taps use the same interface values locally, beyond the derivative graph.
    sample_uv = B.new("NodeGroupInput")
    sample_uv.label = "Atlas sample UV"
    uv = B.vector_of((MmeSock(sample_uv.outputs["U"]), MmeSock(sample_uv.outputs["V"]), 0.0))
    last = float(len(rows) - 1)
    if max_anisotropy > 1:
        footprint, shift, confidence = _anisotropic_footprint(B, dx, dy, image.size, max_anisotropy)
        level = B.min(last, B.unary("log2", B.max(1.0, footprint)))
        shift = B.vector_of((*shift, 0.0))
        locations = [B.vm("ADD", "Anisotropic tap", uv, B.vm("SCALE", "Sample offset", shift, scale=step))
                     for step in (-.375, -.125, .125, .375)]
        valid = B.mul(valid, confidence)
    else:
        widths = [B.add(B.mul(a, a), B.mul(b, b)) for a, b in (dx, dy)]
        level = B.min(last, B.mul(.5, B.unary("log2", B.max(1.0, B.max(*widths)))))
        locations = [uv]
    low = B.unary("floor", level)
    lower_mip, upper_mip = _atlas_levels(B, rows, low)
    weight = B.unary("frac", level)
    taps = [mix_sample(B, _atlas_bilinear(B, atlas, lower_mip, coordinate, extension, helpers),
                  _atlas_bilinear(B, atlas, upper_mip, coordinate, extension, helpers), weight)
            for coordinate in locations]
    explicit = taps[0]
    if len(taps) > 1:
        a, b, c, d = taps
        color = B.vm("ADD", "Sum taps", B.vm("ADD", "First pair", a[0], b[0]),
                     B.vm("ADD", "Second pair", c[0], d[0]))
        alpha = B.add(B.add(a[1], b[1]), B.add(c[1], d[1]))
        explicit = (B.vm("SCALE", "Average color", color, scale=.25), B.mul(.25, alpha))
    engine_u, engine_v = engine_uv or (u, v)
    engine = B.image_sample_vector(image, "Linear", extension, B.vector_of((engine_u, B.sub(1.0, engine_v), 0.0)))
    # The packed snapshot and its mip chain share the same opaque alpha.
    # Keep derivative and anisotropy work out of alpha-only shader passes.
    if helpers and "Alpha" not in helpers[1].interface.items_tree:
        engine = engine[0], 1.0
    return mix_sample(B, engine, explicit, valid)


def _copy_sampler(template, image):
    # The generated atlas dimensions and ramp depend only on the target size.
    # Copy the graph, never the old source or its mip chain.
    atlas, _ = buffer_mip_atlas(image)
    binding = template.copy()
    try:
        binding.name = "MME Buffered Sampler | " + image.name
        binding[BINDING] = binding.name
        binding[BINDING_IMAGE] = image
        for node in binding.nodes:
            if node.type == "TEX_IMAGE":
                if node.image.get(BUFFER_ATLAS):
                    node.image = atlas
                else:
                    node.image = image
                    node.label = basename(image.filepath or image.name)
        binding[BINDING_SEAL] = binding_seal(binding)
        return binding
    except Exception:
        bpy.data.node_groups.remove(binding)
        raise


def buffer_binding(backend_type, image, viewport, extension, max_anisotropy):
    config = repr((6, tuple(viewport), extension, max_anisotropy))
    binding = next((group for group in bpy.data.node_groups if group.get(BINDING) == group.name
                    and group.get(BINDING_IMAGE) == image and group.get(BINDING_CONFIG) == config
                    and group.get(BINDING_SEAL) and group[BINDING_SEAL] == binding_seal(group)), None)
    if binding is None:
        # Only packed, fully opaque targets with no border can omit alpha.
        opaque = (extension in {"REPEAT", "MIRROR", "EXTEND"} and
                  bool(np.all(np.asarray(_pixels(image))[3::4] == 1.0)))
        templates = sampler_templates.get()
        layout = backend_type, config, tuple(image.size), opaque
        if templates is not None and layout in templates:
            name, seal = templates[layout]
            template = bpy.data.node_groups.get(name)
            if (template and template.get(BINDING) == name and template.get(BINDING_CONFIG) == config
                    and template.get(BINDING_SEAL) == seal and binding_seal(template) == seal):
                return _copy_sampler(template, image)
        binding = bpy.data.node_groups.new("MME Buffered Sampler | " + image.name, "ShaderNodeTree")
        binding[BINDING] = binding.name
        sub = backend_type(binding)
        sub.compact_layout = True
        try:
            helpers = _sampler_helpers(backend_type, extension, opaque)
            uv = inputs(sub, (("U", FLOAT), ("V", FLOAT)))
            portal = sub.new("NodeGroupInput")
            portal.label = "Fallback UV"
            engine_uv = tuple(MmeSock(portal.outputs[name]) for name in ("U", "V"))
            color, alpha = _sample_buffer_mips(sub, image, viewport, uv["U"], uv["V"], extension,
                                               max_anisotropy, helpers, engine_uv=engine_uv)
            sub.finish([("Color", color, COLOR), ("Alpha", alpha, FLOAT)], refine_columns=True, align_ports=True)
            if seal := binding_seal(binding):
                binding[BINDING_IMAGE] = image
                binding[BINDING_CONFIG] = config
                binding[BINDING_SEAL] = seal
                if templates is not None:
                    templates[layout] = binding.name, seal
        except Exception:
            children = owned_children(binding)
            bpy.data.node_groups.remove(binding)
            discard_groups(children)
            raise
    return binding


def sample_buffer_mips(B, image, viewport, u, v, extension, max_anisotropy):
    key = ("buffer-mips", image, tuple(viewport), extension, max_anisotropy)
    if key not in B.cache:
        B.cache[key] = buffer_binding(type(B), image, viewport, extension, max_anisotropy)
    binding = B.cache[key]
    outputs = call(B, binding, "Sample buffered texture", {"U": u, "V": v})
    outputs["Color"].node["ninesync_fx_address"] = extension
    outputs["Color"].node["ninesync_fx_anisotropy"] = max_anisotropy
    return unpack_sample(B, (MmeSock(outputs["Color"]), MmeSock(outputs["Alpha"])))
