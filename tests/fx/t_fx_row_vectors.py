"""Headless Blender regression for the packed live FX row transforms."""

from pathlib import Path
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paths

paths.prepare()

from ninesync_fx.common.constants import MME_KEY_PROP
from ninesync_fx.nodes.backend_geo import MmeGeoBackend
from ninesync_fx.nodes.backend_ps import MmePsBackend
from ninesync_fx.runtime.live_fx import interpolants, node_math as rows


def check_view_lanes():
    # Only sphere UVs may ignore the changed third component. A second
    # consumer that reads Z must keep the entire original calculation.
    for read_z in (False, True):
        tree = bpy.data.node_groups.new("View lanes", "ShaderNodeTree")
        tree.interface.new_socket(name="Row", in_out="INPUT", socket_type="NodeSocketVector")
        row = tree.nodes.new("NodeGroupInput").outputs[0]
        combine = tree.nodes.new("ShaderNodeCombineXYZ")
        for i in range(2):
            split = tree.nodes.new("ShaderNodeSeparateXYZ")
            tree.links.new(row, split.inputs[0])
            tree.links.new(split.outputs[i], combine.inputs[i])
        combine.inputs[2].default_value = 42
        scale = tree.nodes.new("ShaderNodeVectorMath")
        scale.operation = "SCALE"
        tree.links.new(combine.outputs[0], scale.inputs[0])
        result = tree.nodes.new("ShaderNodeSeparateXYZ")
        tree.links.new(scale.outputs[0], result.inputs[0])
        output = tree.nodes.new("NodeGroupOutput")
        for i in range(3 if read_z else 2):
            tree.interface.new_socket(name="XYZ"[i], in_out="OUTPUT", socket_type="NodeSocketFloat")
            tree.links.new(result.outputs[i], output.inputs[i])
        interpolants._compact_vectors(tree, [])
        assert scale.inputs[0].links[0].from_node.type == ("COMBXYZ" if read_z else "GROUP_INPUT")
        assert sum(n.type == "SEPXYZ" for n in tree.nodes) == (2 if read_z else 1)


def run():
    check_view_lanes()
    normal = rows.normal_row_group(MmeGeoBackend, "GeometryNodeTree")
    point = rows.point_row_group(MmeGeoBackend, "GeometryNodeTree")
    delta = rows.point_difference_group(MmeGeoBackend)
    assert normal[MME_KEY_PROP].startswith(interpolants.NORMAL)
    assert delta[MME_KEY_PROP].startswith(interpolants.POINT)
    assert len(normal.nodes) <= 21 and len(point.nodes) <= 9 and len(delta.nodes) <= 10
    assert len(rows.normal_row_group(MmePsBackend, "ShaderNodeTree").nodes) <= 21
    assert len(rows.point_row_group(MmePsBackend, "ShaderNodeTree").nodes) <= 9

    count = 4096
    mesh = bpy.data.meshes.new("Row tests")
    mesh.from_pydata([(0, 0, 0)] * count, [], [])
    obj = bpy.data.objects.new("Row tests", mesh)
    bpy.context.collection.objects.link(obj)
    tree = bpy.data.node_groups.new("Evaluate rows", "GeometryNodeTree")
    obj.modifiers.new("Evaluate", "NODES").node_group = tree
    for direction in ("INPUT", "OUTPUT"):
        tree.interface.new_socket(name="Geometry", in_out=direction, socket_type="NodeSocketGeometry")
    geometry = tree.nodes.new("NodeGroupInput").outputs[0]
    rng = np.random.default_rng(7251)
    values = {}
    outputs = {}
    for group in (normal, point, delta):
        node = tree.nodes.new("GeometryNodeGroup")
        node.node_tree = group
        for socket in node.inputs:
            name = socket.name
            if name not in values:
                data = rng.uniform(-4, 4, (count, 3)).astype(np.float32)
                if name == "Source":
                    data[0] = 0
                    data[1] = 1
                if name in rows.ROW_NAMES:
                    # Catastrophic cancellation detects a changed addition order.
                    data[1] = (1e8, -1e8, 1)[rows.ROW_NAMES.index(name)]
                values[name] = data
                attr = mesh.attributes.new(name, "FLOAT_VECTOR", "POINT")
                attr.data.foreach_set("vector", data.ravel())
            reader = tree.nodes.new("GeometryNodeInputNamedAttribute")
            reader.data_type = "FLOAT_VECTOR"
            reader.inputs["Name"].default_value = name
            tree.links.new(reader.outputs["Attribute"], socket)
        for socket in node.outputs:
            name = "Delta" if group == delta else socket.name
            store = tree.nodes.new("GeometryNodeStoreNamedAttribute")
            store.data_type = "FLOAT_VECTOR" if socket.type == "VECTOR" else "FLOAT"
            store.inputs["Name"].default_value = name
            tree.links.new(geometry, store.inputs["Geometry"])
            tree.links.new(socket, store.inputs["Value"])
            geometry = store.outputs["Geometry"]
            outputs[name] = np.empty((count, 3) if socket.type == "VECTOR" else count, dtype=np.float32)
    tree.links.new(geometry, tree.nodes.new("NodeGroupOutput").inputs[0])
    evaluated = obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).data
    for name, result in outputs.items():
        evaluated.attributes[name].data.foreach_get("vector" if result.ndim == 2 else "value", result.ravel())

    def project(source, prefix=""):
        x, y, z = [source[:, i:i+1] * values[prefix + name] for i, name in enumerate(rows.ROW_NAMES)]
        return (x + y) + z

    direction = project(values["Source"])
    translated = direction + values["Translation"]
    np.testing.assert_array_equal(outputs["Direction"], direction)
    np.testing.assert_array_equal(outputs["Result"], translated)
    np.testing.assert_array_equal(outputs["Delta"], values["Target"] - translated)
    lengths = np.linalg.norm(direction, axis=1, keepdims=True)
    unit = np.divide(direction, lengths, out=np.zeros_like(direction), where=lengths != 0)
    np.testing.assert_allclose(outputs["Normal"], unit, atol=2e-7)
    for prefix, xyz in (("Direction ", direction), ("", project(outputs["Normal"], "View "))):
        np.testing.assert_array_equal(outputs[prefix + "U"], xyz[:, 0] * .5 + .5)
        np.testing.assert_array_equal(outputs[prefix + "V"], xyz[:, 1] * -.5 + .5)
    print(f"PASS {count} row transforms, all eight outputs")


if __name__ == "__main__":
    run()
