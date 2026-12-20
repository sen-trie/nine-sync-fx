"""Live model and camera inputs expressed through the existing scalar node backend."""

from ...fx.errors import FxUnsupported
from ...nodes.socket import MmeSock
from .controllers import DriverSource

SWAP = (0, 2, 1)
LIGHT_TRANSFORM = "ninesync_mme_light_transform"
LIGHT_AUTO, LIGHT_ROTATION, LIGHT_LOCATION = range(3)


class SceneCameraRequired(FxUnsupported):
    def __init__(self, semantic):
        self.semantic = semantic
        super().__init__(f"This effect requires an active scene camera for {semantic}. Set one in Scene Properties > Camera.")


def light_uses_rotation(obj, mode=LIGHT_AUTO):
    return mode == LIGHT_ROTATION or (mode == LIGHT_AUTO and obj.type == "LIGHT")


def light_world_direction(obj, mode=LIGHT_AUTO):
    matrix = obj.matrix_world
    return -(matrix.col[2].to_3d() if light_uses_rotation(obj, mode) else matrix.translation)


def light_direction_source(obj, index, mode=LIGHT_AUTO):
    if light_uses_rotation(obj, mode):
        return DriverSource(obj, "matrix_world[2]", index=index, scale=-1.0)
    return DriverSource(obj, axis="XYZ"[index], scale=-1.0)


def world_matrix(env, obj):
    parts = []
    for row in range(4):
        for col in range(4):
            if col == 3:
                parts.append(float(row == 3))
            else:
                # Driver RNA matrix paths index columns before rows.
                column = 3 if row == 3 else SWAP[row]
                value = env.driven(f"{obj.name} world {row},{col}",
                                   DriverSource(obj, f"matrix_world[{column}]", index=SWAP[col]))
                parts.append(env.backend.div(value, env.units) if row == 3 else value)
    return parts


def camera_position(env):
    if env.scene.camera is None:
        raise SceneCameraRequired("POSITION")
    # A PMM sync can replace the active camera. Resolve the evaluated world
    # transform through the scene so a parented camera rig stays live too.
    return [env.driven(f"Camera position {axis}",
                       DriverSource(env.scene, "camera.matrix_world[3]", index=index, scale=1/env.units))
            for axis, index in zip("XZY", SWAP)]


def camera_direction(env):
    """Normalized world forward vector in MMD axis order."""
    if env.scene.camera is None:
        raise SceneCameraRequired("DIRECTION")
    raw = [env.driven(f"Camera direction {axis}",
                      DriverSource(env.scene, "camera.matrix_world[2]", index=index, scale=-1.0))
           for axis, index in zip("XZY", SWAP)]
    B = env.backend
    normal = B.new("ShaderNodeVectorMath")
    normal.operation = "NORMALIZE"
    B.links.new(B.vector_of(raw, force=True).socket, normal.inputs[0])
    return list(B.split_vector(MmeSock(normal.outputs["Vector"])))


def view_matrix(env):
    camera = env.scene.camera
    if camera is None:
        raise SceneCameraRequired("VIEW")
    B = env.backend
    position = camera_position(env)
    rows = []
    basis = []
    for row in range(3):
        basis.append([
            B.mul(env.driven(f"Camera view {row},{col}",
                            DriverSource(env.scene, f"camera.matrix_world[{col}]", index=SWAP[row])),
                  -1.0 if col == 2 else 1.0)
            for col in range(3)])
        rows.extend(basis[-1] + [0.0])
    for col in range(3):
        term = 0.0
        for row in range(3):
            term = B.add(term, B.mul(position[row], basis[row][col]))
        rows.append(B.neg(term))
    return rows + [1.0]


def model_view(env, light=False):
    """Compose row-vector MME matrices using Blender's column-vector nodes."""
    from ...nodes.geo_scene import MmeGeoSceneCore
    B = env.backend
    builder = MmeGeoSceneCore(B.tree, None, env.units, env.scene, None, {}, env.program)
    builder.B = B
    if light:
        parts = [env.material_light_value(f"Light view {axis}", "direction", i)
                 if env.light_material is not None else
                 env.driven(f"Light view {axis}", light_direction_source(env.light, i))
                 for axis, i in zip("XYZ", SWAP)]
        direction = B.vector_of(parts, force=True).socket
        matrix = builder.light_impl(direction)["view"]
    else:
        matrix = builder.mat_mul(B.matrix_of(view_matrix(env)).socket,
                                 B.matrix_of(world_matrix(env, env.obj)).socket)
    split = B.new("FunctionNodeSeparateMatrix")
    B.links.new(matrix, split.inputs[0])
    # Both model and view are affine. Preserve their homogeneous column
    # through the native matrix multiply so position recovery can prove W.
    return [float(i == 15) if i % 4 == 3 else MmeSock(socket)
            for i, socket in enumerate(split.outputs[:16])]


def camera_projection(env, *, semantic="WORLDVIEWPROJECTION"):
    """Reuse the generic accessory path's live MMD camera projection backend."""
    from ...nodes.geo_scene import MmeGeoSceneCore
    if env.scene.camera is None:
        raise SceneCameraRequired("WORLDVIEWPROJECTION")
    if env.scene.camera.data.type not in ("PERSP", "ORTHO"):
        raise FxUnsupported("Camera projection requires a perspective or orthographic camera.")
    cache_key = {"WORLDVIEWPROJECTION": "camera_wvp", "VIEWPROJECTION": "camera_vp", "PROJECTION": "camera_p"}[semantic]
    cached = getattr(env, cache_key, None)
    if cached is not None:
        return cached
    if semantic == "WORLDVIEWPROJECTION" and env.vertex_fields and getattr(env, "defer_projection", False):
        # Position recovery typically strips the whole camera transform.
        # Keep distinct symbolic lanes until we know which outputs survive.
        env.projection_node = env.backend.new("FunctionNodeSeparateMatrix")
        env.camera_wvp = [MmeSock(socket) for socket in env.projection_node.outputs[:16]]
        return env.camera_wvp
    builder = MmeGeoSceneCore(env.backend.tree, None, env.units, env.scene, None, {}, env.program)
    builder.B = env.backend
    camera = builder.camera_impl()
    B = env.backend
    # Preserve Blender's off-axis lens shift while retaining the generic MMD depth convention.
    native = next(node for node in builder.B.nodes if node.bl_idname == "FunctionNodeSeparateMatrix"
                  and node.label == "Blender projection")
    depth = B.new("FunctionNodeSeparateMatrix")
    B.links.new(camera["proj"], depth.inputs[0])
    components = [MmeSock(socket) for socket in depth.outputs[:16]]
    for index in (8, 9):
        components[index] = B.select(camera["ortho"], 0.0, B.neg(MmeSock(native.outputs[index])))
    for index in (12, 13):
        components[index] = B.select(camera["ortho"], MmeSock(native.outputs[index]), 0.0)
    if semantic == "PROJECTION":
        env.camera_p = components
        return components
    matrices = [B.matrix_of(components).socket, camera["view"]]
    if semantic == "WORLDVIEWPROJECTION":
        matrices.append(B.matrix_of(world_matrix(env, env.obj)).socket)
    matrix = builder.mat_mul(*matrices)
    split = env.backend.new("FunctionNodeSeparateMatrix")
    env.backend.links.new(matrix, split.inputs[0])
    values = [MmeSock(socket) for socket in split.outputs[:16]]
    setattr(env, cache_key, values)
    return values
