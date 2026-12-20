import os, sys, tempfile; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from harness_fx import FIX, Key, bpy, key_tr, mb, np, setup_scene
from unittest.mock import patch
from ninesync_fx.runtime import visibility
from ninesync_fx.nodes.stage_frames import mme_group_stage_frames
FX2 = (FIX + "/Synth/synth.fx"); X2 = (FIX + "/Synth/synth.x")
scene, col, root, cam = setup_scene()
bpy.data.objects.remove(root)
settings = scene.ninesync_fx
failed = []
class A2:
    name = "synth"; path = X2; index = 0; keys = [Key(0)]
controls = {"SelfM": {"kind": "self", "item": ""}, "SelfXYZ": {"kind": "self", "item": "XYZ"}, "SelfRx": {"kind": "self", "item": "Rx"}, "Tr": {"kind": "self", "item": "Tr"}, "Si": {"kind": "self", "item": "Si"}}
def check(ok, text):
    print(("ok   " if ok else "FAIL ") + text)
    if not ok:
        failed.append(text)
def build(key, split):
    settings.mme_particle_split = split
    r = bpy.data.objects.new("root_" + key, None); r["mmd_bridge_accessory"] = key; col.objects.link(r)
    mb.mme_build_effect(scene, col, settings, A2, r, X2, FX2, 1.0, controls)
    key_tr(r, [(0, 1.0), (40, 0.0)])
    return r
def passes(r):
    return {c.name.split("_", 1)[-1].split(".")[0]: c for c in r.children if c.get(mb.MME_PASS_KEY_PROP)}
def looped(r):
    return next(c for name, c in passes(r).items() if name.endswith("P0"))
def evaluate(obj):
    dg = bpy.context.evaluated_depsgraph_get(); ev = obj.evaluated_get(dg); me = ev.to_mesh(); n = len(me.vertices)
    co = np.empty(n * 3, np.float32); me.vertices.foreach_get("co", co)
    attrs = {}
    for a in me.attributes:
        if a.domain == "POINT" and a.data_type in ("FLOAT", "INT") and a.name.startswith("mme"):
            buf = np.empty(n, np.float32 if a.data_type == "FLOAT" else np.int32); a.data.foreach_get("value", buf); attrs[a.name] = buf
    ev.to_mesh_clear()
    return co.reshape(-1, 3), attrs
def stage_group(obj, stage):
    owner = "%s|%s" % (obj.parent.get("mmd_bridge_accessory"), obj.name.split(".")[0])
    return next((g for g in bpy.data.node_groups if g.get(mb.MME_STAGE_PROP) == owner + "|" + stage), None)
def insert(group, idname, **props):
    gin = next(n for n in group.nodes if n.bl_idname == "NodeGroupInput"); gout = next(n for n in group.nodes if n.bl_idname == "NodeGroupOutput")
    source = gout.inputs[0].links[0].from_socket
    node = group.nodes.new(idname)
    for k, v in props.items():
        setattr(node, k, v)
    group.links.new(source, node.inputs[0]); group.links.new(node.outputs[0], gout.inputs[0])
    return node
def outer_tree(obj):
    return next(m.node_group for m in obj.modifiers if m.type == "NODES" and m.node_group and "NineSync Frame source" in m.node_group.nodes)
def frame_insert(obj, key, idname, **props):
    tree = outer_tree(obj); end = tree.nodes["NineSync Frame %s out" % key]
    source = end.inputs[0].links[0].from_socket
    node = tree.nodes.new(idname); node.parent = tree.nodes["NineSync Frame " + key]
    for k, v in props.items():
        setattr(node, k, v)
    tree.links.new(source, node.inputs[0]); tree.links.new(node.outputs[0], end.inputs[0])
    return node
def frame_nodes(obj):
    tree = outer_tree(obj)
    return sorted(n.name for n in tree.nodes if n.parent and n.parent.name.startswith("NineSync Frame ") and n.bl_idname not in ("NodeReroute",))
def stage_count():
    return len([g for g in bpy.data.node_groups if g.get(mb.MME_STAGE_PROP)])

def check_vector_round_trip():
    tree = bpy.data.node_groups.new("Vector output fixture", "GeometryNodeTree")
    backend = mb.MmeGeoBackend(tree)
    vector = backend.new_input("Vector", "NodeSocketVector", "vector")
    scalar = backend.new_input("Scalar", "NodeSocketFloat", "scalar")
    lanes = [backend.new_input(axis, "NodeSocketFloat", axis) for axis in ("X", "Y", "Z")]
    integer = backend.new_input("Int", "NodeSocketInt", "integer")
    packed = backend.vector_of(lanes)
    mixed = backend.vector_of([lanes[0], integer, lanes[2]])
    unpacked = backend.split_vector(packed)
    narrowed = backend.vector_of([lanes[0], integer, scalar])
    mixed_y, mixed_z = backend.split_vector(mixed)[1:]
    narrowed_z = backend.split_vector(narrowed)[2]
    with_literal = backend.vector_of([lanes[0], -2.5, scalar])
    live_x, literal_y, _ = backend.split_vector(with_literal)
    math_result = backend.math("SUBTRACT", live_x, literal_y)
    interface_literal = backend.split_vector(backend.vector_of([scalar, 5.5, lanes[2]]))[1]
    backend.finish([
        ("Vector", backend.split_vector(vector), "NodeSocketVector"),
        ("Replicated", backend.split_vector(scalar), "NodeSocketVector"),
        ("Unpacked", unpacked[2], "NodeSocketFloat"),
        ("Mixed", mixed_z, "NodeSocketFloat"),
        ("Converted", mixed_y, "NodeSocketFloat"),
        ("Narrowed", narrowed_z, "NodeSocketFloat"),
        ("Math", math_result, "NodeSocketFloat"),
        ("Interface literal", interface_literal, "NodeSocketFloat"),
    ])
    output = next(node for node in tree.nodes if node.type == "GROUP_OUTPUT")
    check(output.inputs["Vector"].links[0].from_node.type == "GROUP_INPUT"
          and output.inputs["Replicated"].links[0].from_node.type == "COMBXYZ",
          "vector outputs bypass typed XYZ round trips and keep scalar coercion")
    check(output.inputs["Unpacked"].links[0].from_socket.name == "Z"
          and output.inputs["Unpacked"].links[0].from_node.type == "GROUP_INPUT"
          and output.inputs["Mixed"].links[0].from_node.type == "SEPXYZ"
          and output.inputs["Converted"].links[0].from_node.type == "SEPXYZ"
          and output.inputs["Narrowed"].links[0].from_socket.name == "scalar",
          "scalar outputs bypass float lanes and preserve live mixed input conversions")
    math_node = output.inputs["Math"].links[0].from_node
    check(math_node.inputs[0].links[0].from_socket.name == "X"
          and not math_node.inputs[1].is_linked and math_node.inputs[1].default_value == -2.5
          and output.inputs["Interface literal"].links[0].from_node.type == "SEPXYZ",
          "literal lanes use identical float math defaults and preserve the group interface")
    bpy.data.node_groups.remove(tree)


check_vector_round_trip()


def check_vector_arithmetic():
    tree = bpy.data.node_groups.new("Vector arithmetic fixture", "GeometryNodeTree")
    backend = mb.MmeGeoBackend(tree)
    vector = backend.new_input("Vector", "NodeSocketVector")
    a = backend.new_input("A")
    b = backend.new_input("B")
    integer = backend.new_input("Integer", "NodeSocketInt")
    lanes = backend.split_vector(vector)
    mixed = [backend.math("SUBTRACT", x, y) for x, y in zip((a, 2.0, b), lanes)]
    converted = [backend.math("ADD", x, y) for x, y in zip(lanes, (a, integer, b))]
    backend.finish([
        ("Mixed", mixed, "NodeSocketVector"),
        ("Converted", converted, "NodeSocketVector"),
    ])
    output = next(node for node in tree.nodes if node.type == "GROUP_OUTPUT")
    packed = output.inputs["Mixed"].links[0].from_node
    check(packed.bl_idname == "ShaderNodeVectorMath" and packed.operation == "SUBTRACT"
          and packed.inputs[0].links[0].from_node.type == "COMBXYZ"
          and packed.inputs[0].links[0].from_node.inputs[1].default_value == 2.0
          and packed.inputs[1].links[0].from_socket.name == "Vector",
          "lane arithmetic packs mixed float operands and preserves subtraction order")
    check(output.inputs["Converted"].links[0].from_node.type == "COMBXYZ",
          "lane arithmetic preserves implicit integer conversions")
    bpy.data.node_groups.remove(tree)


check_vector_arithmetic()
# Compare uneven visibility blocks against a fresh, single-block build below.
budget = visibility.mme_budget(None)
with patch.object(visibility, "mme_budget", return_value={**budget, "precull": 73}):
    split_root = build("synth_split", True)
precull = settings.mme_precull
settings.mme_precull = False
plain_root = build("synth_plain", False)
settings.mme_precull = precull
check(any(g.name.startswith("MME VS Particles") for g in bpy.data.node_groups), "the looped pass got a per-particle shader group")
sample_calls = [
    node for tree in bpy.data.node_groups if tree.name.startswith("MME Pass ")
    for node in tree.nodes if node.type == "GROUP" and node.node_tree
    and node.node_tree.get(mb.MME_KEY_PROP, "").startswith("core:named_sample:")
]
check(bool(sample_calls) and all(
    node.inputs["Name"].default_value and node.inputs["Geometry"].is_linked and node.inputs["Index"].is_linked
    for node in sample_calls
), "the per-particle reads expose the named attribute, geometry, and index")
for data_type, socket_type in mb.MME_SAMPLE_SOCKET_TYPES.items():
    point = mb.mme_named_sample_group(data_type, "POINT", False)
    face = mb.mme_named_sample_group(data_type, "FACE", True)
    sample = next(n for n in face.nodes if n.bl_idname == "GeometryNodeSampleIndex")
    check(
        point == mb.mme_named_sample_group(data_type, "POINT", False) and face != point
        and sample.data_type == data_type and sample.domain == "FACE" and sample.clamp
        and sample.outputs["Value"].bl_idname == socket_type,
        "named sample reuses the exact configuration for " + data_type,
    )
def check_particle_projection():
    from ninesync_fx.fx.techniques import fx_plan_draws
    from ninesync_fx.runtime.inputs.particle_projection import particle_projection
    source = """
    float4x4 camera : VIEWPROJECTION;
    texture Rows : RENDERCOLORTARGET < int Width=8; int Height=1; string Format="A32B32G32R32F"; >;
    float4 MatrixBufArray[8] : TEXTUREVALUE < string TextureName="Rows"; >;
    static float4x4 lastMatrix=float4x4(MatrixBufArray[0],MatrixBufArray[1],MatrixBufArray[2],MatrixBufArray[3]);
    float4 Save(float2 uv:TEXCOORD0):COLOR {
        int i=(int)(uv.x*8+.2);
        float4 value;
        if (i<4) { value=camera[(int)i]; } else { value=0; }
        return value;
    }
    technique T < string Script="RenderColorTarget=Rows;Pass=Write;"; > {
        pass Write < string Script="Draw=Buffer;"; > { PixelShader=compile ps_3_0 Save(); }
    }
    """
    def bind(text):
        program = mb.fx_parse_source(text, "", [])
        return program, particle_projection(program, fx_plan_draws(program, 1))

    for semantic in ("VIEWPROJECTION", "WORLDVIEWPROJECTION"):
        original, bound = bind(source.replace("VIEWPROJECTION", semantic))
        check(original.globals["lastMatrix"].init[0] == "ctor"
              and bound.globals["lastMatrix"].init == ("id", "camera"),
              "particle projection leaves the shared parser cache intact for " + semantic)
    for before, after in (("Width=8", "Width=4"), ("MatrixBufArray[2]", "MatrixBufArray[1]"),
                          ("VIEWPROJECTION", "WORLD"), ("camera[(int)i]", "camera[0]"),
                          ("RenderColorTarget=Rows", "RenderColorTarget=Other")):
        original, bound = bind(source.replace(before, after))
        check(original is bound, "reject unrelated texture readback " + after)


check_particle_projection()
loop_program = mb.fx_parse_source("""
    int index;
    float opacity : TIME;
    float repeatCount : TIME;
    texture Noise;
    sampler2D NoiseSampler = sampler_state { Texture = <Noise>; };
    struct Detail { float3 direction; };
    struct Result { Detail detail; float strength; };
    struct ArrayResult { float values[2]; };
    float ReadIndex() { return index * 2.0; }
    float NestedRead() { return ReadIndex() + 1.0; }
    float WriteIndex() { index++; return index; }
    float ShadowedRead() { if (index > 1) { int index = 8; return index; } return index; }
    float ConditionalDeclaration() { if (index > 1) int index = 8; return index; }
    Result BuildResult() {
        Result output;
        output.detail.direction = float3(1, 2, 3) * opacity;
        output.strength = ReadIndex() + opacity;
        return output;
    }
    ArrayResult BuildArray() { ArrayResult output; output.values[0] = opacity; return output; }
    float4 SampleNoise(float2 uv) { return tex2D(NoiseSampler, uv); }
    float4 ForwardNoise(float2 uv) { return SampleNoise(uv); }
    float SumOpacity() {
        float total = 0;
        for (int i = 0; i < repeatCount; i++) total += opacity;
        return total;
    }
    technique T < string Script = "LoopByCount=4; LoopGetIndex=index; Pass=P0; LoopEnd=;"; >
    { pass P0 {} }
""", FIX, ())
test_tree = bpy.data.node_groups.new("Loop capture regression", "GeometryNodeTree")
try:
    backend = mb.MmeGeoBackend(test_tree)
    executor = mb.FxExec(loop_program, backend, mb.MmeGroupEnv(loop_program))
    nested, = loop_program.functions["NestedRead"]
    check(backend.call_group(executor, nested, []) is None, "a loop helper needs a live loop binding")
    loop_socket = backend.new_input("Index", "NodeSocketInt")
    executor.overrides["index"] = mb.FxValue(("i", ()), [loop_socket])
    result = backend.call_group(executor, nested, [])
    check(result is not None and result.c[0].socket.node.inputs["LoopGetIndex index"].is_linked,
          "a nested helper passes the live counter through an explicit input")
    opacity_socket = backend.new_input("Opacity")
    executor.overrides["opacity"] = mb.FxValue(("f", ()), [opacity_socket])
    build_result, = loop_program.functions["BuildResult"]
    result = backend.call_group(executor, build_result, [])
    if result is not None:
        node = result.c["strength"].c[0].socket.node
        check(node.inputs["Global opacity"].is_linked and node.inputs["LoopGetIndex index"].is_linked,
              "a struct helper receives both the runtime global and the nested loop capture")
        check("return.detail.direction" in node.outputs and len(result.c["detail"].c["direction"].c) == 3,
              "nested numeric struct fields keep their names and types on the helper return")
    else:
        check(False, "the struct helper is shared")
    shadowed, = loop_program.functions["ShadowedRead"]
    result = backend.call_group(executor, shadowed, [])
    check(result is not None and result.c[0].socket.node.inputs["LoopGetIndex index"].is_linked,
          "block-local shadowing keeps the outer loop read linked")
    forward_noise, = loop_program.functions["ForwardNoise"]
    result = backend.call_group(executor, forward_noise, [mb.FxValue(("f", (2,)), [opacity_socket, 0.0])])
    if result is not None:
        parent = result.c[0].socket.node.node_tree
        sampler = next(node for node in parent.nodes if node.bl_idname == "GeometryNodeGroup")
        check(sampler.inputs["tex:Noise"].is_linked and
              sampler.inputs["tex:Noise"].links[0].from_socket.name == "tex:Noise",
              "the outer helper forwards its image socket into the nested sampler")
    else:
        check(False, "the texture forwarding helper is shared")
    executor.overrides["repeatCount"] = mb.FxValue(("f", ()), [2.0])
    sum_opacity, = loop_program.functions["SumOpacity"]
    check(backend.call_group(executor, sum_opacity, []) is None and
          backend.known(executor.run_function(sum_opacity, [])[0].c[0]) is None,
          "a constant loop bound remains available when the helper needs to run inline")
    for name in ("WriteIndex", "ConditionalDeclaration", "BuildArray"):
        function, = loop_program.functions[name]
        check(backend.call_group(executor, function, []) is None, name + " remains inline")
finally:
    bpy.data.node_groups.remove(test_tree)
for count, crossing in ((5, None), (5, 2), (10, 5)):
    tree = bpy.data.node_groups.new("Statement dependency regression", "GeometryNodeTree")
    tree.interface.new_socket("Result", in_out="OUTPUT", socket_type="NodeSocketFloat")
    output = tree.nodes.new("NodeGroupOutput")
    frame = tree.nodes.new("NodeFrame")
    chain = [tree.nodes.new("ShaderNodeMath") for _ in range(count)]
    for node in chain:
        node.operation = "ADD"
        node.parent = frame
    if crossing is not None:
        barrier = tree.nodes.new("ShaderNodeMapRange")
        chain.insert(crossing, barrier)
    for left, right in zip(chain, [*chain[1:], output]):
        tree.links.new(left.outputs[0], right.inputs[0])
    grouped = mme_group_stage_frames(tree)
    calls = [node for node in tree.nodes if node.type == "GROUP"]
    if crossing == 2:
        check(grouped == 0 and len(tree.links) == len(chain), "sparse regions around an external dependency stay inline")
    elif crossing is None:
        check(grouped == 1 and len(calls) == 1 and len(tree.nodes) == 2 and len(calls[0].node_tree.links) == 5,
              "a closed statement replaces five caller nodes with one connected group")
    else:
        before = barrier.inputs[0].links[0].from_node
        after = output.inputs[0].links[0].from_node
        check(grouped == 2 and before in calls and after in calls and before != after
              and after.inputs[0].links[0].from_node == barrier,
              "dense regions on either side of an external dependency become separate groups")
    for body in [call.node_tree for call in calls]:
        bpy.data.node_groups.remove(body)
    bpy.data.node_groups.remove(tree)
for f in (5, 17, 33):
    scene.frame_set(f)
    for name, a in passes(split_root).items():
        b = passes(plain_root)[name]
        ca, aa = evaluate(a); cb, ab = evaluate(b)
        same = ca.shape == cb.shape and np.array_equal(ca, cb) and set(aa) == set(ab) and all(np.array_equal(aa[k], ab[k]) for k in aa)
        check(same, "f%d %s: split and plain builds match bit for bit (%d vertices)" % (f, name, len(ca)))

obj = looped(split_root)
scene.frame_set(17)
base_co, base_attrs = evaluate(obj)
visible = base_attrs["mme_cull"] < 0.5
copies = int(base_attrs["mme_inst"].max()) + 1
check(stage_group(obj, "particles") is not None and "NineSync Frame source" in outer_tree(obj).nodes and "NineSync Frame final" in outer_tree(obj).nodes, "the pass has its source and final frames and a particle points group")
offset = insert(stage_group(obj, "particles"), "GeometryNodeSetPosition")
offset.inputs["Offset"].default_value = (0.0, 0.0, 1.0)
moved_co, _ = evaluate(obj)
check(np.allclose(moved_co[visible] - base_co[visible], (0.0, 0.0, 1.0), atol=1e-5), "moving the particle points offsets the shader result")
delete = insert(stage_group(obj, "particles"), "GeometryNodeDeleteGeometry", domain="POINT")
index = stage_group(obj, "particles").nodes.new("GeometryNodeInputIndex")
compare = stage_group(obj, "particles").nodes.new("FunctionNodeCompare"); compare.data_type = "INT"; compare.operation = "GREATER_EQUAL"
compare.inputs["B"].default_value = 1
stage_group(obj, "particles").links.new(index.outputs[0], compare.inputs["A"]); stage_group(obj, "particles").links.new(compare.outputs[0], delete.inputs["Selection"])
kept_co, kept_attrs = evaluate(obj)
first = base_attrs["mme_inst"] == 0
check(len(kept_co) * copies == len(base_co) and np.allclose(kept_co[kept_attrs["mme_cull"] < 0.5], base_co[first & visible] + (0.0, 0.0, 1.0), atol=1e-5), "deleting particle points keeps the others' per-particle values")
final = frame_insert(obj, "final", "GeometryNodeSetPosition")
final.inputs["Offset"].default_value = (0.0, 2.0, 0.0)
final_co, _ = evaluate(obj)
check(np.allclose(final_co - kept_co, (0.0, 2.0, 0.0), atol=1e-5), "the final stage edits the finished geometry")
source = frame_insert(obj, "source", "GeometryNodeTransform")
source.inputs["Translation"].default_value = (0.3, 0.0, 0.0)
source_co, _ = evaluate(obj)
check(not np.allclose(source_co, final_co, atol=1e-6), "moving the source mesh changes what the shader reads")
edited = source_co.copy()
groups_before = {"particles": stage_group(obj, "particles").as_pointer()}
nodes_before = frame_nodes(obj)
count = stage_count()

settings.mme_particle_split = True
bpy.ops.ninesync_fx.refresh_effects(root_name=split_root.name, force=True)
check(any(g.name.startswith("MME VS Particles") and g.users for g in bpy.data.node_groups), "the rebuilt pass is split")
obj = looped(split_root)
check(all(stage_group(obj, s).as_pointer() == groups_before[s] for s in groups_before), "a forced rebuild links the same particle points group back in")
check(frame_nodes(obj) == nodes_before and len(nodes_before) >= 2, "a forced rebuild carries the nodes in both frames over (%s vs %s)" % (nodes_before, frame_nodes(obj)))
check(abs(outer_tree(obj).nodes[nodes_before[0]].location.x) < 1e6, "carried nodes keep a location")
check(stage_count() == count, "a forced rebuild makes no new stage groups (%d)" % stage_count())
scene.frame_set(17)
again, _ = evaluate(obj)
check(again.shape == edited.shape and np.allclose(again, edited, atol=1e-6), "edits give the same result after the rebuild")

path = os.path.join(tempfile.mkdtemp(prefix="ns_stage_"), "stages.blend")
bpy.ops.wm.save_as_mainfile(filepath=path)
bpy.ops.wm.open_mainfile(filepath=path)
scene = bpy.context.scene
split_root = bpy.data.objects["root_synth_split"]
bpy.ops.ninesync_fx.refresh_effects(root_name=split_root.name, force=True)
obj = looped(split_root)
scene.frame_set(17)
reopened, _ = evaluate(obj)
check(reopened.shape == edited.shape and np.allclose(reopened, edited, atol=1e-6), "edits survive save, reopen and a forced rebuild")
check(stage_count() == count, "no duplicate stage groups after reopening (%d)" % stage_count())
print("FAILED:", "none" if not failed else failed)
assert not failed, failed
