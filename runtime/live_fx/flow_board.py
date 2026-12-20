"""FlowBoard's scalar playback buffer and uniform cubic B-spline traversal."""

from hashlib import sha256

from ...fx.function_info import fx_stable
from ...fx.types import FxValue, fx_array_type
from ...nodes.socket import MmeSock
from .node_library import call, helper


def matches(ex):
    if ex.B.tree_tag != "GN":
        return False
    if hasattr(ex, "_flow_board"):
        return ex._flow_board
    ex._flow_board = _profile(ex.program, ex.env.analysis.texture_writers)
    return ex._flow_board


def _profile(program, writers):
    # Only the single-channel feedback pass is replaceable. Edited shaders
    # with different sampling, interpolation or loop bodies must fall through.
    if len(writers) != 1 or writers[0][0] != "TimeTex":
        return False
    writer = writers[0][1]
    if writer.name != "UpdateTime" or writer.ps != ("compile", "ps_3_0", ("call", "Time_PS", [])):
        return False
    g = program.globals
    if not {"TimeTexArray", "TimeTex", "TimeSmp", "Dt", "DivCount"} <= g.keys():
        return False
    array, tex = g["TimeTexArray"], g["TimeTex"]
    one = ("num", 1.0, "i")
    if (array.type != "float4" or array.array != one or array.semantic != "TEXTUREVALUE"
            or array.ann.get("TextureName") != ("str", "TimeTex")
            or tex.semantic != "RENDERCOLORTARGET"
            or tex.ann != {"Width": one, "Height": one, "Format": ("str", "D3DFMT_R32F")}
            or not g["TimeSmp"].init or g["TimeSmp"].init[0] != "sampler_state"
            or g["TimeSmp"].init[1].get("texture") != ["<", "TimeTex", ">"]
            or g["DivCount"].init != ("num", 20.0, "i")
            or g["Dt"].init != ("bin", "*", ("id", "elapsed_time"),
                                ("call", "step", [("id", "MorphStop"), ("num", 0.5, "f")]))):
        return False
    names = ("Time_PS", "CalcSplineLength", "Spline3L", "Spline3", "Spline1", "Obj_VS")
    if any(len(program.functions.get(n, ())) != 1 for n in names):
        return False
    bodies = fx_stable([program.functions[n][0].body for n in names])
    return sha256(bodies.encode()).hexdigest() == "b79b6394ca04656977edc8f278bd91b03b3d63e673e9cef3ba41840111523f47"


def _clock(B, inputs):
    start = B.new("GeometryNodeSimulationInput")
    end = B.new("GeometryNodeSimulationOutput")
    start.pair_with_output(end)
    end.state_items.clear()
    end.state_items.new("FLOAT", "Seconds")
    dt = B.mul(MmeSock(start.outputs["Delta Time"]), B.cmp("<=", inputs["Pause"], 0.5))
    elapsed = B.add(MmeSock(start.outputs["Seconds"]), dt)
    active = B.mul(B.cmp(">=", inputs["Time"], 0.01), B.cmp(">=", inputs["Play"], 0.5))
    B.feed(end.inputs["Seconds"], B.mul(active, elapsed))
    return [("Seconds", MmeSock(end.outputs["Seconds"]), "NodeSocketFloat")]


def playback(ex):
    values = {label: ex.global_value(name).c[0] for label, name in
              (("Time", "time"), ("Play", "MorphON"), ("Pause", "MorphStop"))}
    group = helper(type(ex.B), "GeometryNodeTree", "Board playback", 1,
                   [(name, "NodeSocketFloat") for name in values], _clock)
    seconds = call(ex.B, group, "Board playback", values)["Seconds"]
    color = FxValue(("f", (4,)), [MmeSock(seconds), 0.0, 0.0, 1.0])
    return FxValue(fx_array_type(color.t, 1), [color])


def _arc(B, inputs):
    p, q, r, s = (inputs[f"P{i}"] for i in range(4))

    def point(u):
        u2 = B.mul(u, u)
        u3 = B.mul(u2, u)
        v = B.sub(1.0, u)
        weights = (B.mul(v, B.mul(v, v)), B.add(4., B.sub(B.mul(3., u3), B.mul(6., u2))),
                   B.add(1., B.mul(3., B.sub(B.add(u, u2), u3))), u3)
        terms = [B.vm("SCALE", "Weighted control", a, scale=B.div(w, 6.))
                 for a, w in zip((p, q, r, s), weights)]
        return B.vm("ADD", "Point", B.vm("ADD", "First pair", *terms[:2]),
                    B.vm("ADD", "Last pair", *terms[2:]))

    start = B.new("GeometryNodeRepeatInput")
    end = B.new("GeometryNodeRepeatOutput")
    start.pair_with_output(end)
    end.repeat_items.clear()
    for kind, label in (("VECTOR", "Previous"), ("FLOAT", "Length"), ("FLOAT", "Factor")):
        end.repeat_items.new(kind, label)
    start.inputs["Iterations"].default_value = 20
    B.feed(start.inputs["Previous"], point(0.))
    current = point(B.div(B.add(MmeSock(start.outputs["Iteration"]), 1.), 20.))
    distance = B.vm("DISTANCE", "Step", current, MmeSock(start.outputs["Previous"]), output="Value")
    length = MmeSock(start.outputs["Length"])
    # Sum complete steps and the fraction of the step containing the target.
    # Invisible boards beyond the last segment stay at the endpoint.
    fraction = B.div(B.sub(inputs["Distance"], length), distance)
    factor = B.add(MmeSock(start.outputs["Factor"]), B.div(B.min(1., B.max(0., fraction)), 20.))
    B.feed(end.inputs["Previous"], current)
    B.feed(end.inputs["Length"], B.add(length, distance))
    B.feed(end.inputs["Factor"], factor)
    u = MmeSock(end.outputs["Factor"])
    return [("Length", MmeSock(end.outputs["Length"]), "NodeSocketFloat"),
            ("Factor", u, "NodeSocketFloat"), ("Point", point(u), "NodeSocketVector")]


def segment(ex, args):
    fields = [(f"P{i}", "NodeSocketVector") for i in range(4)] + [("Distance", "NodeSocketFloat")]
    group = helper(type(ex.B), "GeometryNodeTree", "Cubic spline arc", 2, fields, _arc)
    values = {f"P{i}": ex.B.vector_of(a.c) for i, a in enumerate(args[:4])}
    values["Distance"] = args[4].c[0] if len(args) == 5 else 0.
    outputs = call(ex.B, group, "Cubic spline arc", values)
    if len(args) == 4:
        return ex.scalar(MmeSock(outputs["Length"]))
    u = MmeSock(outputs["Factor"])
    return FxValue(("f", (4,)), [*ex.B.split_vector(MmeSock(outputs["Point"])), u])
