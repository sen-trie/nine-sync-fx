"""Exercise packaged helper identity, editing, and independent packed samplers."""

import argparse
import importlib
from pathlib import Path
import sys
from unittest.mock import patch

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import prepare


def render_bindings(built, output):
    bpy.ops.object.select_all(action="SELECT")
    bpy.ops.object.delete()
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x, scene.render.resolution_y = (80, 40)
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "OPEN_EXR"
    scene.view_settings.view_transform = "Standard"
    bpy.ops.object.camera_add(location=(0, 0, 5))
    scene.camera = bpy.context.object
    scene.camera.data.type = "ORTHO"
    scene.camera.data.ortho_scale = 4
    materials = []
    bpy.ops.mesh.primitive_plane_add(size=1.8, location=(-1., 0, 0))
    first = bpy.context.object
    sibling = first.copy()
    scene.collection.objects.link(sibling)
    sibling.location.x = 1.
    for obj, (tree, _, _) in zip((first, sibling), built):
        material = bpy.data.materials.new(tree.name)
        materials.append(material)
        nodes = material.node_tree.nodes
        links = material.node_tree.links
        nodes.clear()
        group = nodes.new("ShaderNodeGroup")
        group.node_tree = tree
        color = nodes.new("ShaderNodeCombineColor")
        for index, name in enumerate("RGB"):
            links.new(group.outputs[name], color.inputs[index])
        emission = nodes.new("ShaderNodeEmission")
        links.new(color.outputs[0], emission.inputs["Color"])
        surface = nodes.new("ShaderNodeOutputMaterial")
        links.new(emission.outputs[0], surface.inputs["Surface"])
        if not obj.material_slots:
            obj.data.materials.append(material)
        obj.material_slots[0].link = "OBJECT"
        obj.material_slots[0].material = material

    def pixels(name):
        path = output / (name + ".exr")
        scene.render.filepath = str(path)
        bpy.ops.render.render(write_still=True)
        image = bpy.data.images.load(str(path), check_existing=False)
        buffer = np.empty(80 * 40 * 4, dtype=np.float32)
        image.pixels.foreach_get(buffer)
        bpy.data.images.remove(image)
        return buffer.reshape(40, 80, 4)

    baseline = pixels("distinct-bindings")
    _, binding, atlas = built[0]
    _, other_binding, other_atlas = built[1]
    other_image = next(node.image for node in other_binding.nodes if node.type == "TEX_IMAGE" and node.image != other_atlas)
    original_images = {}
    for node in binding.nodes:
        if node.type == "TEX_IMAGE":
            original_images[node] = node.image
            node.image = other_atlas if node.image == atlas else other_image
    changed = pixels("changed-first-binding")
    assert np.max(np.abs(changed[10:30, 10:30] - baseline[10:30, 10:30])) > .1
    np.testing.assert_array_equal(changed[10:30, 50:70], baseline[10:30, 50:70])
    for node, image in original_images.items():
        node.image = image
    for material in materials:
        bpy.data.materials.remove(material, do_unlink=True)


def run(package, output):
    if package == "ninesync_fx":
        prepare(package)
    addon = importlib.import_module(package)
    load = lambda name: importlib.import_module(f"{addon.__name__}.{name}")
    store = load("nodes.library_store")
    core = load("nodes.core_library")
    layout = load("nodes.layout")
    sampling = load("runtime.live_fx.sampling")
    library = load("runtime.live_fx.node_library")
    images = load("runtime.live_fx.images")
    backend = load("nodes.backend_ps").MmePsBackend
    geo = load("nodes.backend_geo").MmeGeoBackend
    spatial = load("runtime.live_fx.node_math")
    socket = load("nodes.socket").MmeSock
    key = load("common.constants").MME_KEY_PROP
    state = load("common.state")._mme_core

    positions = [(0, 10), (0, 80), (250, 30), (250, 100), (120, 55)]
    widths, heights = [60] * 5, [30] * 5
    edges = [(0, 3, .5, 6), (1, 2, 2, 0), (3, 0, 0, 0)]
    score = layout._vertical_wire_scorer(positions, widths, heights, edges)
    for candidate in (positions, [*positions[:4], (120, 140)]):
        assert score(candidate) == layout.mme_wire_score(candidate, widths, heights, edges)

    assert Path(store.mme_bundled_path()).is_file()
    source = store.mme_library_read(store.mme_bundled_path())
    helpers = {name for name, value in source.names.items() if value and value.startswith(("core:ShaderNodeTree:", "core:GeometryNodeTree:"))}
    assert len(helpers) == 16, helpers
    output.mkdir(parents=True, exist_ok=True)
    fx_path = output / "texture_buffer.fx"
    fx_path.write_text('''
texture BaseMap;
texture Buffer : RENDERCOLORTARGET < int Width = 6; int Height = 4; >;
sampler2D BaseSampler = sampler_state {
    Texture = <BaseMap>;
    MinFilter = POINT;
    MagFilter = POINT;
    MipFilter = NONE;
};
struct Varyings { float4 pos : POSITION0; float2 uv : TEXCOORD0; };
Varyings VS(float4 pos : POSITION0, float2 uv : TEXCOORD0) {
    Varyings result;
    result.pos = pos;
    result.uv = uv;
    return result;
}
float4 PS(float2 uv : TEXCOORD0) : COLOR0 { return tex2D(BaseSampler, uv); }
technique TextureBuffer {
    pass BufferPass < string Script = "Draw=Buffer;"; > {
        VertexShader = compile vs_3_0 VS();
        PixelShader = compile ps_3_0 PS();
    }
}
''', encoding="utf-8")
    analysis = load("runtime.live_fx.analysis").analyze(fx_path)
    source_image = bpy.data.images.new("Texture buffer input", 2, 2, alpha=True)
    source_image.colorspace_settings.name = "Non-Color"
    source_image.alpha_mode = "CHANNEL_PACKED"
    color = (0.2, 0.6, 0.8, 1.0)
    source_image.pixels.foreach_set(color * 4)
    source_image.update()
    writer = analysis.program.techniques[0].passes[0]
    buffer = images.buffer_image(analysis, "Buffer", writer, "BaseMap", source_image, (8, 8))
    assert tuple(buffer.size) == (6, 4)
    np.testing.assert_allclose(np.asarray(buffer.pixels[:]).reshape(-1, 4), [color] * 24, atol=1 / 255)
    assert images.buffer_image(analysis, "Buffer", writer, "BaseMap", source_image, (8, 8)) == buffer
    bpy.data.images.remove(buffer)
    bpy.data.images.remove(source_image)
    blocker = bpy.data.node_groups.new("MME Bilinear RGBA", "ShaderNodeTree")
    address, edited = sampling._sampler_helpers(backend, "REPEAT")
    assert blocker.name == "MME Bilinear RGBA" and blocker != edited and library.sealed(edited)
    assert state["stats"]["library"] == 2
    artist = bpy.data.materials.new("Artist")
    artist_node = artist.node_tree.nodes.new("ShaderNodeGroup")
    artist_node.node_tree = edited
    edited.nodes["Mix"].clamp_factor = True
    assert not library.sealed(edited)
    reused, clean = sampling._sampler_helpers(backend, "REPEAT")
    assert reused == address and clean != edited and library.sealed(clean)
    assert artist_node.node_tree == edited
    clean.nodes["Mix"].location = (111, -222)
    assert sampling._sampler_helpers(backend, "REPEAT")[1] == clean

    bad_library = output / "corrupt.blend"
    bad_library.write_bytes(b"invalid blend")
    with patch.object(core, "mme_core_path", return_value=str(bad_library)):
        state["names"] = None
        mirror, still_clean = sampling._sampler_helpers(backend, "MIRROR")
    assert library.sealed(mirror) and still_clean == clean
    assert state["stats"]["built"] == 1
    bpy.data.node_groups.remove(mirror)

    appended = state["stats"]["library"]
    for lower, tree_type in ((backend, "ShaderNodeTree"), (geo, "GeometryNodeTree")):
        group = spatial.normal_row_group(lower, tree_type)
        assert group.name in helpers and library.sealed(group)
        assert spatial.normal_row_group(lower, tree_type) == group
    eye = spatial.point_difference_group(geo)
    assert eye.name in helpers and library.sealed(eye) and spatial.point_difference_group(geo) == eye
    specular = spatial.half_specular_group(backend)
    assert specular.name in helpers and library.sealed(specular) and spatial.half_specular_group(backend) == specular
    assert {item.name for item in specular.interface.items_tree
            if item.item_type == "SOCKET" and item.in_out == "OUTPUT"} == {"Facing", "Result"}
    assert state["stats"]["library"] == appended + 4 and state["stats"]["built"] == 1

    vector_value = load("fx.types").FxValue
    for backend_type, tree_type in ((backend, "ShaderNodeTree"), (geo, "GeometryNodeTree")):
        tree = bpy.data.node_groups.new("Direction and normal probe", tree_type)
        lower = backend_type(tree)
        values = library.inputs(lower, spatial.ROW_FIELDS)
        direction = spatial.resolved_intrinsic(lower, "mul", (
            vector_value(spatial.FLOAT3, lower.split_vector(values["Source"])),
            vector_value(("f", (3, 3)), [lane for name in spatial.ROW_NAMES
                                        for lane in lower.split_vector(values[name])]),
        ))
        normal = spatial.resolved_intrinsic(lower, "normalize", (direction,))
        u = spatial.resolved_spatial_math(lower, "ADD", (lower.mul(direction.c[0], .5), .5))
        lower.finish([("Direction", lower.vector_of(direction.c), spatial.VECTOR),
                      ("Normal", lower.vector_of(normal.c), spatial.VECTOR), ("U", u, spatial.FLOAT)])
        call, = [node for node in tree.nodes if node.type == "GROUP"]
        assert call.node_tree == spatial.normal_row_group(backend_type, tree_type)
        assert call.outputs["Direction"].is_linked and call.outputs["Normal"].is_linked
        assert call.outputs["Direction U"].is_linked
        assert all(call.inputs["View " + name].hide for name in spatial.ROW_NAMES)
        bpy.data.node_groups.remove(tree)

    def sampler_parent(name, image):
        tree = bpy.data.node_groups.new(name, "ShaderNodeTree")
        lower = backend(tree)
        coords = lower.new("ShaderNodeTexCoord")
        u, v, _ = lower.split_vector(socket(coords.outputs["UV"]))
        rgba = sampling.sample_buffer_mips(lower, image, (96, 72), u, v, "REPEAT", 4)
        lower.finish([(name, value, "NodeSocketFloat") for name, value in zip("RGBA", rgba)])
        binding, = [node.node_tree for node in tree.nodes if node.type == "GROUP"]
        return tree, binding

    built = []
    for number, color in enumerate(((1., .2, 0., .4), (0., .3, 1., .8))):
        image = bpy.data.images.new(f"Binding {number}", 7, 5, alpha=True)
        image.colorspace_settings.name = "Non-Color"
        image.alpha_mode = "CHANNEL_PACKED"
        image.pixels.foreach_set(color * 35)
        image.update()
        image.pack()
        image[images.BUFFER_SOURCE] = image
        image[images.BUFFER_KEY] = f"fixture-{number}"
        image[images.BUFFER_VIEWPORT] = (96, 72)
        image[images.ENCODED_DIGEST] = f"fixture-{number}"
        image[images.BUFFER_UPLOAD] = "fixture"
        tree, binding = sampler_parent(f"Parent {number}", image)
        children = library.owned_children(binding)
        assert children == {address, clean}
        reads = [node for node in binding.nodes if node.type == "TEX_IMAGE"]
        atlas, = {node.image for node in reads if node.image.get(images.BUFFER_ATLAS)}
        assert sum(node.image == atlas for node in reads) == 32
        assert all(node.hide == (node.image == atlas) for node in reads)
        assert len({node.inputs["Vector"].links[0].from_socket for node in reads if node.image == atlas}) == 32
        assert {node.image for node in reads} == {image, atlas}
        built.append((tree, binding, atlas))

    assert built[0][1] != built[1][1] and built[0][2] != built[1][2]
    assert address.users >= 16 and clean.users >= 16
    render_bindings(built, output)
    _, binding, atlas = built[0]
    ramp_node = next(node for node in binding.nodes if node.type == 'VALTORGB')
    moved_x = ramp_node.location.x - 20
    ramp_node.location.x = moved_x
    duplicate, shared = sampler_parent("Same source", binding[library.BINDING_IMAGE])
    assert shared == binding and ramp_node.location.x == moved_x
    bpy.data.node_groups.remove(duplicate)
    seal = binding[library.BINDING_SEAL]
    point = ramp_node.color_ramp.elements[1]
    original_color = tuple(point.color)
    point.color = (0, 0, 1, 1)
    assert library.binding_seal(binding) != seal
    regenerated, replacement = sampler_parent("After mip row edit", binding[library.BINDING_IMAGE])
    assert replacement != binding and tuple(point.color) == (0, 0, 1, 1)
    cleanup = library.owned_children(regenerated)
    bpy.data.node_groups.remove(regenerated)
    library.discard_groups(cleanup)
    point.color = original_color
    bump = next(node for node in binding.nodes if node.type == 'BUMP')
    bump.invert = True
    assert library.binding_seal(binding) != seal
    bump.invert = False
    assert library.binding_seal(binding) == seal
    reader = next(node for node in binding.nodes if node.type == 'TEX_IMAGE' and node.image == atlas)
    reader.interpolation = 'Linear'
    regenerated, replacement = sampler_parent("After sampler edit", binding[library.BINDING_IMAGE])
    assert replacement != binding and reader.interpolation == 'Linear'
    cleanup = library.owned_children(regenerated)
    bpy.data.node_groups.remove(regenerated)
    library.discard_groups(cleanup)
    reader.interpolation = 'Closest'
    for index, (tree, binding, atlas) in enumerate(built):
        binding_name = binding.name
        group_children = library.owned_children(tree)
        bpy.data.node_groups.remove(tree)
        library.discard_groups(group_children)
        assert binding_name not in bpy.data.node_groups
        assert atlas.users == 0
        if index == 0:
            assert address.users >= 8 and clean.users >= 8
    assert artist_node.node_tree == edited and blocker.name == "MME Bilinear RGBA"
    print(f"PASS FX_NODE_LIBRARY {len(helpers)} packaged helpers, shared IDs, independent atlas taps and edit isolation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--package", default="ninesync_fx")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    run(args.package, args.output)
