"""Headless checks for the binary DirectX mesh reader and effect geometry cache."""

from pathlib import Path
from struct import pack
import sys
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import harness_fx as h
from ninesync_fx.runtime.cache import geometry_cache
from ninesync_fx.xfile.cache import XError, parse_x_bytes


def string(value, token=1):
    raw = value.encode("cp932")
    return pack("<HI", token, len(raw)) + raw


def numbers(kind, code, *values):
    return pack(f"<HI{len(values)}{code}", kind, len(values), *values)


def compressed(body):
    result = bytearray(pack("<I", len(body) + 16))
    # Force cross-block dictionary references and tokens spanning block boundaries.
    for start in range(0, len(body), 97):
        chunk = body[start:start + 97]
        stream = zlib.compressobj(wbits=-15, zdict=body[max(0, start - 32768):start])
        packed = b"CK" + stream.compress(chunk) + stream.flush()
        result.extend(pack("<HH", len(chunk), len(packed)) + packed)
    return bytes(result)


def triangle(code):
    left, right = pack("<H", 10), pack("<H", 11)
    return b"".join((
        pack("<H", 31), string("Mesh"), left, pack("<H", 5), bytes(16), right,
        string("Mesh"), string("sample"), left, pack("<HI", 3, 3),
        numbers(7, code, 0, 0, 0, 1, 0, 0, 0, 1, 0), numbers(6, "I", 1, 3, 0, 1, 2),
        string("MeshTextureCoords"), left, numbers(6, "I", 3),
        numbers(7, code, 0, 0, 1, 0, 0, 1), right,
        string("MeshMaterialList"), left, numbers(6, "I", 1, 1, 0),
        string("Material"), left, numbers(7, code, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0),
        string("TextureFilename"), left, string("星.png", 2), pack("<H", 20), right, right, right, right,
    ))


body = triangle("f")
packed = b"xof 0303bzip0032" + compressed(body)
for raw, mode in ((packed, "bzip"), (b"xof 0303bin 0032" + body, "bin"),
                  (b"xof 0303bin 0064" + triangle("d"), "bin")):
    scene = parse_x_bytes(raw)
    assert scene.mode == mode
    mesh, = scene.meshes
    assert mesh.vertices == [(0, 0, 0), (1, 0, 0), (0, 1, 0)]
    assert mesh.faces == [(0, 1, 2)] and mesh.uvs == [(0, 0), (1, 0), (0, 1)]
    assert mesh.materials[0].texture == "星.png" and mesh.face_materials == [0]

text = b"Mesh { 3; 0;0;0;, 1;0;0;, 0;1;0;; 1; 3;0,1,2;; }"
for raw in (b"xof 0303txt 0032" + text, b"xof 0303tzip0032" + compressed(text)):
    assert parse_x_bytes(raw).meshes[0].faces == mesh.faces

for bad in (packed[:-1], packed[:24] + b"XX" + packed[26:], packed[:16] + bytes(4) + packed[20:],
            b"xof 0303bin 0032" + body[:-2], b"xof 0303bin 0032" + pack("<HI", 7, 0xffffffff)):
    try:
        parse_x_bytes(bad)
    except XError:
        pass
    else:
        raise AssertionError("Invalid .x accepted")

path = Path(h.library_folder) / "triangle.x"
path.write_bytes(packed)
mode, geometry = geometry_cache.mme_x_effect_geometry(str(path))
assert mode == "bzip" and geometry[3] == mesh.faces
assert Path(geometry_cache.mme_geometry_cache_file(str(path))[1]).exists()
mode, cached = geometry_cache.mme_x_effect_geometry(str(path))
assert mode == "bzip" and cached[3] == mesh.faces and cached[5][0].texture == "星.png"
print("PASS DirectX binary and MSZIP meshes, malformed data rejection, geometry cache reload")
