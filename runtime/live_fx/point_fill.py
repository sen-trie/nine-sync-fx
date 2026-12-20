"""One camera-facing pixel per vertex for D3D point-fill model passes."""

from ...nodes.socket import MmeSock
from .controllers import DriverSource
from .node_library import call, helper
from .scene_inputs import SceneCameraRequired


def _emit(B, inputs):
    camera = B.new("GeometryNodeInputActiveCamera")
    info = B.new("GeometryNodeCameraInfo")
    relative = B.new("GeometryNodeObjectInfo")
    relative.transform_space = "RELATIVE"
    B.links.new(camera.outputs[0], info.inputs["Camera"])
    B.links.new(camera.outputs[0], relative.inputs["Object"])
    projection = B.new("FunctionNodeSeparateMatrix")
    B.links.new(info.outputs["Projection Matrix"], projection.inputs[0])
    view = B.new("FunctionNodeInvertMatrix")
    B.links.new(relative.outputs["Transform"], view.inputs[0])
    point = B.new("FunctionNodeTransformPoint")
    B.links.new(view.outputs[0], point.inputs["Transform"])
    B.links.new(B.new("GeometryNodeInputPosition").outputs[0], point.inputs[0])
    z = B.split_vector(MmeSock(point.outputs[0]))[2]
    depth = B.select(MmeSock(info.outputs["Is Orthographic"]), 1.0, B.neg(z))

    def axis(name, index, direction):
        transform = B.new("FunctionNodeTransformDirection")
        transform.inputs["Direction"].default_value = direction
        B.links.new(relative.outputs["Transform"], transform.inputs["Transform"])
        span = B.mul(inputs[name], MmeSock(projection.outputs[index]))
        return B.vm("SCALE", name, MmeSock(transform.outputs[0]), scale=B.div(B.mul(2.0, depth), span))

    dx = axis("Width", 0, (1, 0, 0))
    dy = axis("Height", 5, (0, 1, 0))
    start = B.vm("SCALE", "Center pixel", B.vm("ADD", "Diagonal", dx, dy), scale=-0.5)
    # Keep the original mesh's material table and point attributes throughout.
    capture = B.new("GeometryNodeCaptureAttribute")
    capture.domain = "POINT"
    capture.capture_items.new("INT", "Slot")
    B.links.new(inputs["Mesh"].socket, capture.inputs["Geometry"])
    B.links.new(B.new("GeometryNodeInputMaterialIndex").outputs[0], capture.inputs["Slot"])
    drop = B.new("GeometryNodeDeleteGeometry")
    drop.domain, drop.mode = "EDGE", "EDGE_FACE"
    B.links.new(capture.outputs["Geometry"], drop.inputs["Geometry"])
    origin = B.new("GeometryNodeSetPosition")
    B.links.new(drop.outputs[0], origin.inputs["Geometry"])
    B.links.new(start.socket, origin.inputs["Offset"])
    mesh = origin.outputs[0]
    for mode, offset in (("VERTICES", dx), ("EDGES", dy)):
        extrude = B.new("GeometryNodeExtrudeMesh")
        extrude.mode = mode
        B.links.new(mesh, extrude.inputs["Mesh"])
        B.links.new(offset.socket, extrude.inputs["Offset"])
        mesh = extrude.outputs["Mesh"]
    assign = B.new("GeometryNodeSetMaterialIndex")
    B.links.new(mesh, assign.inputs["Geometry"])
    B.links.new(capture.outputs["Slot"], assign.inputs["Material Index"])
    return [("Pixels", MmeSock(assign.outputs[0]), "NodeSocketGeometry")]


def point_fill(env, mesh):
    if not env.scene.camera:
        raise SceneCameraRequired("point fill")
    B = env.backend
    label = "Point fill"
    group = helper(type(B), B.tree.bl_idname, label, 1,
                   [("Mesh", "NodeSocketGeometry"), ("Width", "NodeSocketFloat"),
                    ("Height", "NodeSocketFloat")], _emit)
    percentage = env.driven("Pixel scale", DriverSource(env.scene, "render.resolution_percentage"))
    values = {"Mesh": mesh}
    for axis, dimension in zip("xy", ("Width", "Height")):
        size = env.driven(dimension, DriverSource(env.scene, f"render.resolution_{axis}"))
        pixels = B.div(B.mul(size, percentage), 100.0)
        values[dimension] = B.max(1.0, B.unary("floor", B.add(pixels, 0.001)))
    env.warnings.add("Point fill uses camera-facing quads sized to one render pixel.")
    return MmeSock(call(B, group, label, values)["Pixels"])
