"""Compare live material tex3D with the numeric DDS sampler."""

from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_helpers import SOURCE, MATERIAL, apply, assert_near, make_model, render, set_scene, swatch
import ninesync_fx
from ninesync_fx.fx.types import FxSampler
from ninesync_fx.fx.errors import FxUnsupported
from ninesync_fx.fx.volume import load_dds_volume


def run(directory):
    scene = set_scene()
    obj, _, _, _ = make_model(scene)
    header = bytearray(128)
    struct.pack_into("<4s7I", header, 0, b"DDS ", 124, 0x801007, 2, 2, 0, 3, 0)
    struct.pack_into("<5I", header, 76, 32, 0x20000, 0, 8, 255)
    struct.pack_into("<2I", header, 108, 0x1000, 0x200000)
    path = directory / "noise.dds"
    path.write_bytes(header + bytes(range(0, 240, 20)))
    volume = load_dds_volume(path)
    sampler = FxSampler("Noise", "Field", {"filter": "LINEAR"}, None)
    shader = directory / "volume.fx"
    source = """
texture3D Field < string ResourceName = "noise.dds"; >;
sampler Noise = sampler_state {
    Texture = <Field>; MinFilter = LINEAR; MagFilter = LINEAR;
    AddressU = WRAP; AddressV = WRAP; AddressW = WRAP;
};
""" + SOURCE.replace("CULL_STATE", "")
    for index, uvw in enumerate(((.25, .75, .5), (0., 0., 0.), (-.15, 1.3, .96))):
        shader.write_text(source.replace("float4(1, 0, 0, 1)", f"tex3D(Noise, float3{uvw})"))
        result = apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
        assert all(link.is_valid for link in result.core.links)
        expected = volume.sample_filtered(uvw, sampler, None, None, stage="ps", border_color=(0.,)*4)
        assert_near(swatch(render(scene, directory / f"sample{index}.exr", 1)), expected[:3])
    assert len([image for image in bpy.data.images if image.get("ninesync_volume")]) == 1
    shader.write_text(shader.read_text().replace("AddressW = WRAP", "AddressW = CLAMP"))
    try:
        apply(obj, shader, MATERIAL, slot=1, force_rebuild=True, interpolate_vertices=True)
    except FxUnsupported as error:
        assert "WRAP" in str(error), error
    else:
        raise AssertionError("Unsupported volume addressing accepted")
    print("PASS L8 volume sampling, wrapped seams, fractional depth and atlas reuse")


if __name__ == "__main__":
    ninesync_fx.register()
    try:
        with TemporaryDirectory() as tmp:
            run(Path(tmp))
    finally:
        ninesync_fx.unregister()
