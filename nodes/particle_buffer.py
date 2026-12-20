"""Point-domain evaluation of a particle buffer, including its depth index."""

import bpy

from ..fx.interp.executor import FxExec
from .backend_geo import MmeGeoBackend
from .socket import MmeSock


def sample_buffer(B, needs, plan, target, u, v):
    key = "buffer:" + target
    needs[key] = ("buffer", target)
    geometry = B.new_input(key, "NodeSocketGeometry", target)

    def axis(coord):
        return B.min(B.max(B.math("FLOOR", B.mul(coord, plan.size)), 0.), plan.size - 1.)

    index = B.add(axis(u), B.mul(axis(v), plan.size))
    values = []
    for channel in range(4):
        attr = B.new("GeometryNodeInputNamedAttribute")
        attr.data_type = "FLOAT"
        attr.inputs["Name"].default_value = f"{target}.{channel}"
        sample = B.new("GeometryNodeSampleIndex")
        sample.data_type = "FLOAT"
        sample.domain = "POINT"
        sample.label = f"{target}.{channel}"
        B.links.new(geometry.socket, sample.inputs["Geometry"])
        B.links.new(attr.outputs["Attribute"], sample.inputs["Value"])
        B.feed(sample.inputs["Index"], index)
        values.append(MmeSock(sample.outputs["Value"]))
    if plan.depth_matrix:
        for coord in (u, v):
            valid = B.mul(B.cmp(">=", coord, 0.), B.cmp("<", coord, 1.))
            values = [B.select(valid, c, 0.) for c in values]
    return values


def particle_fields(S, tree, env, plan):
    # The index field is evaluated on the buffer points, independent of the
    # number of vertices in the original accessory mesh.
    B = MmeGeoBackend(tree)
    index = MmeSock(B.new("GeometryNodeInputIndex").outputs[0])
    if plan.depth_matrix:
        # Stable sorting must choose the higher particle ID on depth ties.
        index = B.sub(plan.count - 1, index)
    uv = [B.div(B.add(c, .5), plan.size) for c in (B.imod(index, plan.size), B.idiv(index, plan.size))]
    outputs = plan.evaluate(FxExec(env.program, B, env), uv)
    channels = [(f"{target}.{i}", c, "NodeSocketFloat")
                for target, semantic in ((plan.data, "COLOR0"), (plan.order, "COLOR1"))
                for i, c in enumerate(outputs[semantic].c)]
    B.finish(channels)
    writer = S.node("GeometryNodeGroup", "Calculate particle buffer")
    writer.node_tree = tree
    for key in B.inputs:
        identifier = B.input_identifier(key)
        socket = next((s for s in writer.inputs if s.identifier == identifier), None)
        if socket is not None:
            value = S.provide(env.needs[key])
            if isinstance(value, (MmeSock, bpy.types.NodeSocket)):
                S.link(value, socket)
            else:
                S.B.feed(socket, value)
    points = S.node("GeometryNodePoints", "Particle buffer")
    points.inputs["Count"].default_value = plan.count
    # Evaluate the shader once for all outputs before storing them by channel.
    capture = S.node("GeometryNodeCaptureAttribute", "Particle buffer outputs", domain="POINT")
    S.link(points.outputs[0], capture.inputs[0])
    for name, _, _ in channels:
        item = capture.capture_items.new("FLOAT", name)
        S.link(writer.outputs[name], capture.inputs[item.name])
    geometry = capture.outputs[0]
    for name, _, _ in channels:
        store = S.node("GeometryNodeStoreNamedAttribute", name, data_type="FLOAT", domain="POINT")
        store.inputs["Name"].default_value = name
        S.link(geometry, store.inputs["Geometry"])
        S.link(capture.outputs[name], store.inputs["Value"])
        geometry = store.outputs[0]
    depth = S.node("GeometryNodeInputNamedAttribute", "Particle depth", data_type="FLOAT")
    depth.inputs["Name"].default_value = plan.order + ".0"
    sort = S.node("GeometryNodeSortElements", "Sort particles back to front", domain="POINT")
    S.link(geometry, sort.inputs["Geometry"])
    S.B.feed(sort.inputs["Sort Weight"], S.B.neg(MmeSock(depth.outputs["Attribute"])))
    if plan.depth_matrix:
        return {plan.data: sort.outputs["Geometry"]}
    return {plan.data: geometry, plan.order: sort.outputs["Geometry"]}
