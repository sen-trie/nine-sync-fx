"""Expose native MMD image samplers without changing FX texture coordinates."""
import bpy

from ...nodes.layout import mme_compact_layout
from .images import ENCODED_SOURCE, encoded_image
from .node_library import BINDING, BINDING_SEAL, binding_seal
from .sampling import TAPS, base_texel_inputs

ROLE = "ninesync_fx_sampler"
_ROLES = ("Base", "Sphere", "Toon")
_NAMES = ("mmd_base_tex", "mmd_sphere_tex", "mmd_toon_tex")


def _signature(node):
    node.define_signature = True
    node.input_items.new("VECTOR", "UV")
    node.output_items.new("RGBA", "Color")
    node.output_items.new("FLOAT", "Alpha")


def _port(role):
    return role + " texture"


def _images(material, base):
    nodes = material.node_tree.nodes if material and material.node_tree else {}
    return (base, *(getattr(nodes.get(key), "image", None) for key in _NAMES[1:]))


def _bilinear(address, blend):
    """A single image-independent definition for the four exact mip-zero taps."""
    name = "MME FX Bilinear sample"
    group = bpy.data.node_groups.get(name)
    if (group and not group.library and group.get(BINDING_SEAL)
            and binding_seal(group) == group[BINDING_SEAL]
            and [n.node_tree for n in group.nodes if n.type == 'GROUP'] == [address, blend]):
        return group
    group = bpy.data.node_groups.new(name, "ShaderNodeTree")
    group[BINDING] = group.name
    group.interface.new_socket(name="Texture", in_out="INPUT", socket_type="NodeSocketClosure")
    for item in address.interface.items_tree:
        if item.in_out == "INPUT":
            group.interface.new_socket(name=item.name, in_out="INPUT", socket_type=item.socket_type)
    uv = group.nodes.new("NodeGroupInput")
    tex = group.nodes.new("NodeGroupInput")
    coords = group.nodes.new("ShaderNodeGroup")
    coords.node_tree = address
    mix = group.nodes.new("ShaderNodeGroup")
    mix.node_tree = blend
    for socket in coords.inputs:
        group.links.new(uv.outputs[socket.name], socket)
    for tap in TAPS:
        call = group.nodes.new("NodeEvaluateClosure")
        _signature(call)
        call.label = tap
        group.links.new(tex.outputs["Texture"], call.inputs["Closure"])
        group.links.new(coords.outputs[tap], call.inputs["UV"])
        group.links.new(call.outputs["Color"], mix.inputs[tap])
        group.links.new(call.outputs["Alpha"], mix.inputs[tap + " alpha"])
    for weight in ("Horizontal weight", "Vertical weight"):
        group.links.new(coords.outputs[weight], mix.inputs[weight])
    result = group.nodes.new("NodeGroupOutput")
    for port in blend.interface.items_tree:
        if port.in_out == 'OUTPUT':
            group.interface.new_socket(name=port.name, in_out="OUTPUT", socket_type=port.socket_type)
            group.links.new(mix.outputs[port.name], result.inputs[port.name])
    layout(group)
    seal = binding_seal(group)
    if seal:
        group[BINDING_SEAL] = seal
    return group


def _combine(core, nodes, source):
    # Match only the complete pattern emitted by sampling.sample_base_linear.
    if len(nodes) != 4:
        return None
    addresses = {n.inputs[0].links[0].from_node for n in nodes}
    filters = {l.to_node for n in nodes for s in n.outputs for l in s.links}
    if len(addresses) != 1 or len(filters) != 1:
        return None
    address, blend = addresses.pop(), filters.pop()
    if (address.label != "Address base texels" or blend.label != "Filter base texels"
            or not address.inputs["UV"].is_linked
            or any(l.to_node not in (*nodes, blend) for s in address.outputs for l in s.links)):
        return None
    call = core.nodes.new("ShaderNodeGroup")
    call.node_tree = _bilinear(address.node_tree, blend.node_tree)
    core.links.new(source, call.inputs["Texture"])
    core.links.new(address.inputs["UV"].links[0].from_socket, call.inputs["UV"])
    for s in list(address.inputs)[1:]:
        call.inputs[s.name].default_value = s.default_value
        call.inputs[s.name].hide = True
    for socket in blend.outputs:
        for link in list(socket.links):
            core.links.new(call.outputs[socket.name], link.to_socket)
    for n in [address, blend, *nodes]:
        core.nodes.remove(n)
    return call


def _tag(call, role, sampler):
    image, interpolation, extension = sampler
    call[ROLE] = role
    call["encoded"] = bool(image.get(ENCODED_SOURCE))
    call["interpolation"] = interpolation
    call["extension"] = extension


def prepare(core, material, base):
    """Replace reads of each matching image with calls to one closure per sampler."""
    images = _images(material, base)
    reads = {}
    samplers = {}
    for node in core.nodes:
        if node.get(ROLE) and "encoded" in node:
            # A copied template already has the closure inputs.
            role = node[ROLE]
            if role not in samplers:
                image = images[_ROLES.index(role)]
                samplers[role] = (encoded_image(image) if node["encoded"] else image,
                                  node["interpolation"], node["extension"])
            if node.type == 'GROUP':
                for field, value in base_texel_inputs(images[_ROLES.index(role)].size).items():
                    node.inputs[field].default_value = value
            continue
        if node.type != "TEX_IMAGE" or not node.image or node.projection != "FLAT":
            continue
        image = node.image.get(ENCODED_SOURCE) or node.image
        if image not in images or not node.inputs["Vector"].is_linked:
            continue
        role = _ROLES[images.index(image)]
        reads.setdefault(role, []).append(node)
    for role in _ROLES:
        if role not in reads:
            continue
        nodes = reads[role]
        configs = {(n.image, n.interpolation, n.extension) for n in nodes}
        if len(configs) != 1:
            continue
        samplers[role] = configs.pop()
        port = _port(role)
        core.interface.new_socket(name=port, in_out="INPUT", socket_type="NodeSocketClosure")
        source = core.nodes.new("NodeGroupInput")
        source[ROLE] = role
        grouped = _combine(core, nodes, source.outputs[port])
        if grouped:
            grouped.label = role + " · Bilinear"
            _tag(grouped, role, samplers[role])
            continue
        for old in nodes:
            call = core.nodes.new("NodeEvaluateClosure")
            _signature(call)
            call.label = role + (" · " + old.label.removesuffix(" base read") if len(nodes) > 1 else " sample")
            _tag(call, role, samplers[role])
            core.links.new(source.outputs[port], call.inputs["Closure"])
            core.links.new(old.inputs["Vector"].links[0].from_socket, call.inputs["UV"])
            for socket in old.outputs:
                for link in list(socket.links):
                    core.links.new(call.outputs[socket.name], link.to_socket)
            core.nodes.remove(old)
    return samplers


def attach(tree, instance, samplers):
    """Keep the material wrapper editable. The generated core supplies each UV."""
    previous = {(n.get(ROLE), n.bl_idname): n for n in tree.nodes if n.get(ROLE)}
    for (role, _), node in previous.items():
        if role not in samplers:
            tree.nodes.remove(node)
    top = instance.location.y + (len(samplers) - 1) * 175
    left = instance.location.x - 950
    for role in _ROLES:
        if role not in samplers:
            continue
        image, interpolation, extension = samplers[role]
        tex = previous.get((role, "ShaderNodeTexImage"))
        end = previous.get((role, "NodeClosureOutput"))
        start = previous.get((role, "NodeClosureInput"))
        if not (tex and end and start):
            for old in (tex, start, end):
                if old:
                    tree.nodes.remove(old)
            end = tree.nodes.new("NodeClosureOutput")
            start = tree.nodes.new("NodeClosureInput")
            start.pair_with_output(end)
            _signature(end)
            tex = tree.nodes.new("ShaderNodeTexImage")
            tex.name = _NAMES[_ROLES.index(role)]
            start.label, end.label = role + " UV", role + " sampler"
            for n, x, width in ((start, 0, 155), (tex, 210, 280), (end, 545, 160)):
                n[ROLE] = role
                n.width = width
                n.select = False
                n.location = left + x, top - (180 if n == start else 0)
            tree.links.new(start.outputs["UV"], tex.inputs["Vector"])
            for name in ("Color", "Alpha"):
                tree.links.new(tex.outputs[name], end.inputs[name])
        # Preserve an artist's replacement image when regenerating the core.
        if "generated_image" not in tex or (tex.image and tex.image.name == tex["generated_image"]):
            tex.image = image
            tex["generated_image"] = image.name
            tex.interpolation = interpolation
            tex.extension = extension
            tex.label = role + "  ·  " + (image.get(ENCODED_SOURCE) or image).name
        if not instance.inputs[_port(role)].is_linked:
            tree.links.new(end.outputs["Closure"], instance.inputs[_port(role)])
        top -= 365
    if samplers:
        instance.width = 220


def layout(core):
    inputs = next((n for n in core.nodes if n.get("ninesync_fx_motion_inputs")
                   and n.node_tree.name.startswith("MME FX Material inputs")), None)
    lighting = next((n for n in core.nodes if n.type == "GROUP" and n.label == "Pixel lighting"), None)
    if inputs:
        inputs.width = 220
    pair = None
    if (inputs and lighting and any(l.from_node == inputs and l.to_node == lighting for l in core.links)
            and all(l.to_node.type == 'GROUP_OUTPUT' for l in core.links if l.from_node == lighting)):
        pair = inputs, lighting
    mme_compact_layout(core, {}, {}, refine_columns=True, align_ports=True, parallel=pair)
