import numpy as np

from .model import UNASSIGNED_X_MATERIAL


# Merges all meshes of the file into one list with offset face and material indices, so the importer and
# effects see a single mesh.
# UV and colour arrays are padded to one entry per vertex.
def merge_x_meshes(xscene):
    vertices = []
    faces = []
    face_materials = []
    uvs = []
    colors = []
    materials = []
    has_colors = False
    for mesh in xscene.meshes:
        vertex_offset = len(vertices)
        material_offset = len(materials)
        vertices.extend(mesh.vertices)
        size = len(mesh.vertices)
        uvs.extend(mesh.uvs[:size])
        uvs.extend([(0.0, 0.0)] * (size - len(mesh.uvs)))
        white = (1.0, 1.0, 1.0, 1.0)
        if mesh.colors:
            colors.extend(mesh.colors.get(k, white) for k in range(size))
        else:
            colors.extend([white] * size)
        has_colors = has_colors or bool(mesh.colors)
        local_materials = list(mesh.materials) or [UNASSIGNED_X_MATERIAL]
        materials.extend(local_materials)
        if vertex_offset:
            faces.extend(tuple(v + vertex_offset for v in face) for face in mesh.faces)
        else:
            faces.extend(mesh.faces)
        if len(local_materials) == 1:
            face_materials.extend([material_offset] * len(mesh.faces))
            continue
        for index in range(len(mesh.faces)):
            local = (
                mesh.face_materials[index] if index < len(mesh.face_materials) else 0
            )
            face_materials.append(
                material_offset + min(max(local, 0), len(local_materials) - 1)
            )
    return (
        vertices,
        faces,
        face_materials,
        uvs,
        colors if has_colors else None,
        materials,
    )


# Geometry for effect passes: numpy arrays plus a normal per vertex. Vertices without a file normal get an
# area-weighted average of their faces' normals.
def x_effect_geometry(xscene):
    vertices, faces, face_materials, uvs, _colors, materials = merge_x_meshes(xscene)
    normals = []
    for mesh in xscene.meshes:
        for k in range(len(mesh.vertices)):
            normals.append(mesh.normals.get(k))
    positions = np.array(vertices, dtype=np.float64).reshape(-1, 3)
    uv_array = np.array(uvs, dtype=np.float64).reshape(-1, 2)
    normal_array = np.zeros_like(positions)
    missing = np.ones(len(positions), dtype=bool)
    for index, value in enumerate(normals):
        if value is not None:
            normal_array[index] = value
            missing[index] = False
    if missing.any() and faces:
        accum = np.zeros_like(positions)
        for face in faces:
            if len(face) < 3:
                continue
            a, b, c = positions[face[0]], positions[face[1]], positions[face[2]]
            n = np.cross(b - a, c - a)
            for vertex in face:
                accum[vertex] += n
        lengths = np.linalg.norm(accum, axis=1, keepdims=True)
        accum = np.where(lengths > 1e-12, accum / np.maximum(lengths, 1e-12), 0.0)
        normal_array[missing] = accum[missing]
    return positions, normal_array, uv_array, faces, np.array(face_materials, dtype=np.int64), materials
