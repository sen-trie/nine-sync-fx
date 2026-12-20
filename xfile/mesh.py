from .model import (
    UNASSIGNED_X_MATERIAL,
    XError,
    XMaterial,
    XMesh,
)
from .parser import UNSUPPORTED_BLOCKS


# Row-vector convention (as in DirectX): the child's local matrix goes on the left of the parent's.
def x_mat_mul(a, b):
    return [
        sum(a[r * 4 + k] * b[k * 4 + c] for k in range(4))
        for r in range(4)
        for c in range(4)
    ]


X_IDENTITY = [
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
]


# Collects named top-level Materials so a mesh can refer to them by { name } reference.
def x_collect_materials(root):
    found = {}

    def walk(block):
        for child in block.children:
            if child.kind == "Material" and child.name:
                found[child.name] = child
            walk(child)

    walk(root)
    return found


# Material layout: 4 diffuse, power, 3 specular, 3 emissive, plus an optional TextureFilename child.
def x_read_material(block, name):
    d = block.data
    if len(d) < 11:
        raise XError("short Material block")
    texture = ""
    for child in block.children:
        if child.kind == "TextureFilename" and child.data:
            texture = str(child.data[0])
    return XMaterial(
        name or "Material",
        (d[0], d[1], d[2], d[3]),
        d[4],
        (d[5], d[6], d[7]),
        (d[8], d[9], d[10]),
        texture,
    )


# Reads one Mesh block: positions (with the frame matrix applied), faces, UVs, material list, per-corner
# normals and vertex colours.
# A material list with a single index applies to every face; missing materials are padded with a grey default.
def x_read_mesh(block, matrix, named_materials):
    d = block.data
    mesh = XMesh()
    pos = 0
    count = int(d[pos])
    pos += 1
    raw = d[pos : pos + count * 3]
    pos += count * 3
    if matrix == X_IDENTITY and len(raw) == count * 3:
        mesh.vertices = list(zip(raw[::3], raw[1::3], raw[2::3]))
    for k in range(len(mesh.vertices), count):
        x, y, z = raw[k * 3 : k * 3 + 3]
        m = matrix
        mesh.vertices.append(
            (
                x * m[0] + y * m[4] + z * m[8] + m[12],
                x * m[1] + y * m[5] + z * m[9] + m[13],
                x * m[2] + y * m[6] + z * m[10] + m[14],
            )
        )
    face_count = int(d[pos])
    pos += 1
    # Text .x files often contain hundreds of thousands of triangles.
    # Check every record boundary before using a fixed stride.
    triangles = (face_count > 0 and len(d) >= pos + 4 * face_count
                 and all(n == 3 for n in d[pos:pos + 4 * face_count:4]))
    if triangles:
        end = pos + 4 * face_count
        mesh.faces = list(zip(*(map(int, d[pos + i:end:4]) for i in (1, 2, 3))))
    for _ in range(len(mesh.faces), face_count):
        n = int(d[pos])
        pos += 1
        mesh.faces.append(tuple(int(v) for v in d[pos : pos + n]))
        pos += n
    for child in block.children:
        cd = child.data
        if child.kind == "MeshTextureCoords" and cd:
            n = int(cd[0])
            if n > 0 and len(cd) >= 1 + n * 2:
                mesh.uvs = list(zip(cd[1:1 + n * 2:2], cd[2:1 + n * 2:2]))
            else:
                mesh.uvs = [(cd[1 + k * 2], cd[2 + k * 2]) for k in range(n)]
        elif child.kind == "MeshMaterialList" and len(cd) >= 2:
            n_mat = int(cd[0])
            n_idx = int(cd[1])
            if n_mat < 0 or n_mat - len(child.children) > 65536:
                raise XError("invalid unassigned .x material count")
            indexes = [int(v) for v in cd[2 : 2 + n_idx]]
            if n_idx == 1 and face_count > 1:
                indexes = indexes * face_count
            mesh.face_materials = indexes
            for sub in child.children:
                if sub.kind == "Material":
                    mesh.materials.append(x_read_material(sub, sub.name))
                elif sub.kind == "__ref__":
                    target = named_materials.get(sub.name)
                    if target is not None:
                        mesh.materials.append(x_read_material(target, target.name))
            if n_mat and len(mesh.materials) < n_mat:
                while len(mesh.materials) < n_mat:
                    mesh.materials.append(UNASSIGNED_X_MATERIAL)
        elif child.kind == "MeshNormals" and cd:
            count = int(cd[0])
            m = matrix
            listed = []
            if m == X_IDENTITY and count > 0 and len(cd) >= 1 + count * 3:
                listed = list(zip(*(cd[i:1 + count * 3:3] for i in (1, 2, 3))))
            for k in range(len(listed), count):
                nx, ny, nz = cd[1 + k * 3 : 4 + k * 3]
                listed.append(
                    (
                        nx * m[0] + ny * m[4] + nz * m[8],
                        nx * m[1] + ny * m[5] + nz * m[9],
                        nx * m[2] + ny * m[6] + nz * m[10],
                    )
                )
            pos = 1 + count * 3
            if pos < len(cd):
                face_count_n = int(cd[pos])
                pos += 1
                if (triangles and face_count_n == face_count
                        and cd[pos:pos + 4 * face_count] == d[end - 4 * face_count:end]):
                    mesh.normals = {v: listed[v] for face in mesh.faces for v in face if 0 <= v < count}
                    continue
                for index in range(face_count_n):
                    if pos >= len(cd):
                        break
                    n = int(cd[pos])
                    pos += 1
                    corners = [int(v) for v in cd[pos : pos + n]]
                    pos += n
                    if index < len(mesh.faces):
                        for vertex, normal in zip(mesh.faces[index], corners):
                            if 0 <= normal < len(listed):
                                mesh.normals[vertex] = listed[normal]
        elif child.kind == "MeshVertexColors" and cd:
            n = int(cd[0])
            for k in range(n):
                base = 1 + k * 5
                mesh.colors[int(cd[base])] = (
                    cd[base + 1],
                    cd[base + 2],
                    cd[base + 3],
                    cd[base + 4],
                )
    return mesh


# Depth-first walk that multiplies Frame transforms down to each Mesh so meshes come out in accessory space.
def x_walk(block, matrix, scene, named_materials):
    for child in block.children:
        if child.kind == "Frame":
            local = list(X_IDENTITY)
            for sub in child.children:
                if sub.kind == "FrameTransformMatrix" and len(sub.data) >= 16:
                    local = [float(v) for v in sub.data[:16]]
            x_walk(child, x_mat_mul(local, matrix), scene, named_materials)
        elif child.kind == "Mesh":
            scene.meshes.append(x_read_mesh(child, matrix, named_materials))
            for sub in child.children:
                if sub.kind in UNSUPPORTED_BLOCKS:
                    note = (
                        "%s ignored (skinned/animated .x is not supported)" % sub.kind
                    )
                    if note not in scene.warnings:
                        scene.warnings.append(note)
        elif child.kind in UNSUPPORTED_BLOCKS:
            note = "%s ignored (skinned/animated .x is not supported)" % child.kind
            if note not in scene.warnings:
                scene.warnings.append(note)
