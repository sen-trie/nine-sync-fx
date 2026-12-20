"""Blender regression check for paired particle FX and textured model FX.

Run with --factory-startup -b -P tests/live_fx/check_fixture_inputs.py --
followed by --particles or --materials and the paths to the local FX files.
"""
from pathlib import Path
from types import SimpleNamespace
import argparse
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harness_fx as h
from live_helpers import make_model
from ninesync_fx.fx.loader import fx_parse_file
from ninesync_fx.runtime.inputs.controls_resolve import mme_resolve_controls
from ninesync_fx.runtime.live_fx.targets import MATERIAL, apply


def particles(path, scene, collection, root):
    source = str(path.with_suffix(".x"))
    acc = SimpleNamespace(name=path.stem, index=0, path=source, keys=[h.Key(0)])
    project = SimpleNamespace(models=[], accessories=[acc])
    settings = scene.ninesync_fx
    program = fx_parse_file(str(path))
    controls, _ = mme_resolve_controls(program, project, settings, acc, root)
    # Zero particle counts make every face disappear during visibility sampling.
    # Supply only unresolved fixture inputs. Real controller bindings take priority.
    for name in ("morph_Num", "count_e", "ParticleSize_e", "morph_MinWidth", "morph_MaxWidth", "morph_Height"):
        desc = controls.get(name)
        if desc and desc["kind"] == "const":
            desc["values"] = [0.1]
    children, *_ = h.mb.mme_build_effect(scene, collection, settings, acc, root, source, str(path), 1., controls)
    return [child for child in children if child.type == "MESH"]


def material(path, scene):
    obj, _, materials, _ = make_model(scene)
    # Subset zero is the only eligible subset for some effects.
    node = materials[0].node_tree.nodes.new("ShaderNodeTexImage")
    node.name = "mmd_base_tex"
    node.image = materials[1].node_tree.nodes["mmd_base_tex"].image
    sun = bpy.data.objects.new("Sun", bpy.data.lights.new("Sun", "SUN"))
    scene.collection.objects.link(sun)
    result = apply(obj, path, MATERIAL, slot=0, light=sun, interpolate_vertices=True)
    assert result.rebuilt and result.core is not None
    return [obj]


def check(path, accessory):
    scene, collection, root, _ = h.setup_scene()
    scene.frame_set(1)
    objects = particles(path, scene, collection, root) if accessory else material(path, scene)
    assert objects, f"No mesh for {path}"
    trees = [mod.node_group for obj in objects for mod in obj.modifiers if mod.type == "NODES"]
    if accessory:
        assert trees, f"No geometry nodes for {path}"
    trees.extend(slot.material.node_tree for obj in objects for slot in obj.material_slots if slot.material)
    seen = set()
    while trees:
        tree = trees.pop()
        if not tree or tree in seen:
            continue
        seen.add(tree)
        assert all(link.is_valid for link in tree.links), tree.name
        trees.extend(n.node_tree for n in tree.nodes if n.type == "GROUP")
    buffered = any(n.bl_idname == "GeometryNodeSortElements" and n.label == "Sort particles back to front"
                   for tree in seen for n in tree.nodes)
    initial = {}
    for frame in ((1, 12, 1) if buffered else (1, 2)):
        scene.frame_set(frame)
        bpy.context.view_layer.update()
        graph = bpy.context.evaluated_depsgraph_get()
        for obj in objects:
            mesh = obj.evaluated_get(graph).data
            coords = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
            assert coords.size, (path, frame)
            mesh.vertices.foreach_get("co", coords)
            assert np.isfinite(coords).all(), (path, frame)
            if buffered:
                if obj not in initial:
                    initial[obj] = coords
                elif frame == 12:
                    assert not np.allclose(coords, initial[obj]), "Particle geometry did not animate"
                else:
                    np.testing.assert_allclose(coords, initial[obj], atol=1e-5)
    print("PASS", path.name, len(seen), "trees")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--particles", nargs="+", type=Path, default=[])
    parser.add_argument("--materials", nargs="+", type=Path, default=[])
    args = parser.parse_args(sys.argv[sys.argv.index("--") + 1:])
    if not args.particles and not args.materials:
        parser.error("Provide at least one effect path")
    for path in args.particles + args.materials:
        check(path.resolve(strict=True), path in args.particles)
