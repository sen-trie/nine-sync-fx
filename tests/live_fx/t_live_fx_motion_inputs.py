"""Exercise live PMX values without requiring MMD Tools or a model file."""

from pathlib import Path
import sys

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import MaterialInputs
from ninesync_fx.runtime.live_fx import controllers, motion_inputs as motion
from ninesync_fx.runtime.live_fx.controllers import DriverSource, wire
from ninesync_fx.runtime.live_fx.compiler import LIGHT_COLOR_ATTRIBUTE, bind_light_attribute
from ninesync_fx.runtime.live_fx.interpolants import SHADER
from ninesync_fx.runtime.live_fx.vertex import VERTEX_OWNER


def check_control_groups():
    groups = bpy.data.node_groups
    first = groups.new("Controller A", "ShaderNodeTree")
    second = groups.new("Controller B", "ShaderNodeTree")

    def active():
        return list(controllers._control_groups(groups, frame=True))

    assert first not in active()
    controllers.store_controls(first, [["test"]])
    assert first in active() and first in active()
    # Replace a group without changing the collection size.
    groups.remove(first)
    replacement = groups.new("Controller C", "ShaderNodeTree")
    replacement[controllers.CONTROL_DATA] = '[["test"]]'
    assert replacement in active() and second not in active()
    replacement.name = "AAA Controller"
    assert replacement in active()
    second[controllers.CONTROL_DATA] = '[["test"]]'
    controllers.revive_invalid_controls()
    assert second in active()
    groups.remove(second)
    groups.remove(replacement)
    print("PASS controller discovery after binding, replacement, rename and edit")


def check_accessory_attributes():
    scene = bpy.context.scene
    obj = bpy.context.object
    group = bpy.data.node_groups.new("Accessory inputs", "ShaderNodeTree")
    source = bpy.data.objects.new("Fill.x", None)
    other = bpy.data.objects.new("Other.x", None)
    for control in (source, other):
        scene.collection.objects.link(control)
    source.location = (1, 2, 3)
    other.location = (4, 5, 6)
    group["ninesync_fx_units"] = 0.5
    group[controllers.CONTROL_REF + "fill"] = source
    nodes = [group.nodes.new("ShaderNodeValue") for _ in range(3)]
    consumer = group.nodes.new("ShaderNodeCombineXYZ")
    for i, node in enumerate(nodes):
        wire(node.outputs[0], DriverSource(source, axis="XYZ"[i]))
        group.links.new(node.outputs[0], consumer.inputs[i])
    controllers.store_controls(group, [["fill", source.name, "XYZ", 3, [n.name for n in nodes], "f", [3]]])
    keys = set()
    controllers.bind_accessory_attributes(obj, group, scene, keys)
    assert len(keys) == 3 and keys == controllers.accessory_attributes(group)
    assert not group.animation_data or not group.animation_data.drivers
    assert not controllers.binding_diagnostics(group, scene, obj=obj)

    def values():
        bpy.context.view_layer.update()
        return tuple(obj[s.links[0].from_node.attribute_name] for s in consumer.inputs)

    assert values() == (2, 6, 4)
    source.location.x = -2
    assert values() == (-4, 6, 4)
    controllers.retarget(group, scene, obj, source.name, other)
    assert values() == (8, 12, 10)
    controllers.remove_accessory_attributes(obj, keys)
    assert not keys.intersection(obj.keys())
    assert not any("nsfx_ctrl_" in f.data_path for f in obj.animation_data.drivers)
    bpy.data.node_groups.remove(group)
    for control in (source, other):
        bpy.data.objects.remove(control, do_unlink=True)


def check_colors():
    obj = bpy.data.objects.new("Light test", bpy.data.meshes.new("Light mesh"))
    bpy.context.scene.collection.objects.link(obj)
    lamp = bpy.data.objects.new("Lamp", bpy.data.lights.new("Lamp", "SUN"))
    bpy.context.scene.collection.objects.link(lamp)
    shader = bpy.data.node_groups.new("Shared inputs", "ShaderNodeTree")
    wrapper = bpy.data.node_groups.new("Stage", "GeometryNodeTree")
    obj.modifiers.new("Stage", "NODES").node_group = wrapper
    wrapper[VERTEX_OWNER], wrapper[SHADER] = obj, shader
    cores, nodes = [], []
    for i in range(3):
        core = bpy.data.node_groups.new("Light inputs", "ShaderNodeTree")
        core.nodes.new("ShaderNodeGroup").node_tree = shader
        node = core.nodes.new("ShaderNodeAttribute")
        node.attribute_type = "OBJECT"
        key = core[LIGHT_COLOR_ATTRIBUTE] = node.attribute_name = f"nsfx_light_color_{i:032x}"
        bind_light_attribute(obj, key, None, lamp)
        cores.append(core)
        nodes.append(node)
    motion.share_light_colors(obj, shader, cores)
    assert len(obj.animation_data.drivers) == 3
    assert len({n.attribute_name for n in nodes}) == 1
    bind_light_attribute(obj, cores[0][LIGHT_COLOR_ATTRIBUTE], None, None)
    assert len(obj.animation_data.drivers) == 6
    assert all(n.attribute_name == c[LIGHT_COLOR_ATTRIBUTE] for n, c in zip(nodes, cores))
    lamp.data.color = (0.2, 0.3, 0.4)
    bpy.context.view_layer.update()
    assert all(abs(a-b) < 1e-6 for n in nodes[1:] for a,b in zip(obj[n.attribute_name], lamp.data.color))
    assert abs(obj[nodes[0].attribute_name][0] - 154/255) < 1e-6
    print("PASS shared lamp curves split before an independent rebind")


def fixture(scene, index):
    obj = bpy.data.objects.new("Subject", bpy.data.meshes.new("Mesh"))
    scene.collection.objects.link(obj)
    material = bpy.data.materials.new("Source")
    obj.data.materials.append(material)
    for frame in (1, 4):
        material.mmd_material.alpha = (index + frame) / 10
        material.mmd_material.keyframe_insert("alpha", frame=frame)
    shader = bpy.data.node_groups.new("Interpolants", "ShaderNodeTree")
    shader.interface.new_socket(name="Alpha", in_out="INPUT", socket_type="NodeSocketFloat")
    core = bpy.data.node_groups.new("Core", "ShaderNodeTree")
    instance = core.nodes.new("ShaderNodeGroup")
    instance.node_tree = shader
    wire(instance.inputs[0], DriverSource(material, "mmd_material.alpha"))
    for name in ("diffuse_color", "ambient_color", "specular_color"):
        for axis in range(3):
            node = core.nodes.new("ShaderNodeValue")
            wire(node.outputs[0], DriverSource(material, "mmd_material." + name, index=axis))
    power = core.nodes.new("ShaderNodeValue")
    wire(power.outputs[0], DriverSource(material, "mmd_material.shininess"))
    consumer = core.nodes.new("ShaderNodeMath")
    core.links.new(power.outputs[0], consumer.inputs[0])
    for scale in (1.0, 1.0, 0.01):
        node = core.nodes.new("ShaderNodeValue")
        wire(node.outputs[0], DriverSource(scene, "render.resolution_percentage", scale=scale))
    motion.install(obj, shader, core, 1, instance.inputs[0])
    assert not core.animation_data.drivers
    assert instance.inputs[0].links[0].from_socket.name == "Alpha"
    assert consumer.inputs[0].links[0].from_socket.name == "Shininess"
    return obj, shader, core, consumer


def run():
    scene = bpy.context.scene
    pairs = [fixture(scene, i) for i in range(2)]
    definitions = [{n.node_tree for n in core.nodes if n.type == "GROUP" and n.node_tree != shader}
                   for obj, shader, core, consumer in pairs]
    assert definitions[0] == definitions[1] and len(definitions[0]) == 2
    assert sum(len(g.animation_data.drivers) for g in definitions[0] if g.animation_data) == 2
    for frame in (4, 1, 4):
        scene.frame_set(frame)
        graph = bpy.context.evaluated_depsgraph_get()
        for i, (obj, _, _, _) in enumerate(pairs):
            value = obj.evaluated_get(graph)["nsfx_pmx_1_3"][1]
            assert abs(value - (frame + i) / 10) < 1e-5
    for obj, shader, core, consumer in pairs:
        # Deleting a property can leave its FCurve behind. A different property
        # sharing the prefix belongs to the artist and must survive cleanup.
        del obj["nsfx_pmx_1_0"]
        obj["nsfx_pmx_artist"] = 3.0
        motion.restore(obj, shader, [core])
        assert obj["nsfx_pmx_artist"] == 3.0
        assert not any(key.startswith("nsfx_pmx_1_") for key in obj.keys())
        assert not obj.animation_data or not obj.animation_data.drivers
        assert len(core.animation_data.drivers) == 10
        assert consumer.inputs[0].links[0].from_node.type == "VALUE"
    print("PASS shared PMX inputs, independent keyframes, resolution expressions and restoration")


if __name__ == "__main__":
    register = not hasattr(bpy.types.Material, "mmd_material")
    if register:
        bpy.utils.register_class(MaterialInputs)
        bpy.types.Material.mmd_material = bpy.props.PointerProperty(type=MaterialInputs)
    try:
        check_control_groups()
        check_accessory_attributes()
        run()
        check_colors()
    finally:
        if register:
            del bpy.types.Material.mmd_material
            bpy.utils.unregister_class(MaterialInputs)
