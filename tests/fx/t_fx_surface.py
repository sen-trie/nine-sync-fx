"""Compare the generated RGB transfer function against the scalar shader in Cycles."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import render, set_scene
from ninesync_fx.nodes.backend_ps import MmePsBackend
from ninesync_fx.runtime.live_fx.compiler import decode_srgb
from ninesync_fx.runtime.live_fx.node_library import inputs
from ninesync_fx.runtime.live_fx.node_math import SURFACE_FIELDS, surface_group


def run(directory):
    scene = set_scene()
    bpy.ops.mesh.primitive_plane_add(size=4)
    mat = bpy.data.materials.new("Transfer test")
    mat.use_nodes = True
    bpy.context.object.data.materials.append(mat)
    tree = mat.node_tree
    tree.nodes.clear()
    coords = tree.nodes.new("ShaderNodeTexCoord")
    split = tree.nodes.new("ShaderNodeSeparateXYZ")
    tree.links.new(coords.outputs["Generated"], split.inputs[0])
    group = tree.nodes.new("ShaderNodeGroup")
    output = tree.nodes.new("ShaderNodeOutputMaterial")
    packed = surface_group(MmePsBackend, True)
    assert len(packed.nodes) <= 22
    reference = bpy.data.node_groups.new("Scalar reference", "ShaderNodeTree")
    backend = MmePsBackend(reference)
    values = inputs(backend, SURFACE_FIELDS)
    rgb = [decode_srgb(backend, backend.min(backend.max(values[c], 0.0), 1.0)) for c in "RGB"]
    backend.finish([("Color", rgb, "NodeSocketColor")])
    emission = tree.nodes.new("ShaderNodeEmission")

    def sample(shader, blue):
        group.node_tree = shader
        tree.links.new(split.outputs[0], group.inputs["R"])
        tree.links.new(split.outputs[1], group.inputs["G"])
        group.inputs["B"].default_value = blue
        if shader == reference:
            tree.links.new(group.outputs[0], emission.inputs[0])
            surface = emission.outputs[0]
        else:
            group.inputs["Alpha"].default_value = 1.0
            surface = group.outputs[0]
        tree.links.new(surface, output.inputs["Surface"])
        return render(scene, directory / "transfer.exr", 1)

    for blue in (-1.0, 0.04045, 0.040451, 1.5):
        expected = sample(reference, blue)
        actual = sample(packed, blue)
        assert np.ptp(expected[:, :, 0]) > 0.8
        np.testing.assert_allclose(actual, expected, atol=2e-7, rtol=1e-6)
    print(f"PASS scalar and packed sRGB Cycles renders, {len(packed.nodes)} nodes")


if __name__ == "__main__":
    with TemporaryDirectory() as work:
        run(Path(work))
