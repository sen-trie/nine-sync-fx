"""Recognize packed world-position grids with a two-phase bitonic depth sort."""

from functools import lru_cache

from .entry import fx_entry
from .params import fx_pass_reads, fx_vs_globals
from .semantics import fx_sampler_slot
from .techniques import fx_script_commands, fx_technique_script


# Match parsed operations, including stride, direction and tie breaking.
# Underscored identifiers bind to shader symbols, independently of spelling.
@lru_cache(maxsize=8)
def _pattern(size):
    from .loader import fx_parse_source
    source = """
    int grid(float2 _uv) {
        float _n;
        _n = _uv.x * SIZE;
        _n += _uv.y * SIZE * SIZE;
        _n = floor(_n + 0.5);
        return _n;
    }
    float2 coords(int _id) {
        float2 _t;
        float _f = _id;
        _t.x = _f % SIZE;
        _t.y = _f / SIZE;
        _t.x /= SIZE;
        _t.y /= SIZE;
        return _t;
    }
    float4 fetch(int _id) { return tex2D(_data, _coords(_id)); }
    float4 copyGrid(float2 _uv:TEXCOORD): COLOR0 {
        float4 _c;
        _c = tex2D(_scratch, _uv);
        return _c;
    }
    float4 sortGrid(float2 _uv:TEXCOORD0, float2 _corner:TEXCOORD1, uniform int _mode): COLOR0 {
        int _i = _grid(_corner);
        float4 _current = _fetch(_i);
        float4 _out = _current;
        if (_inner <= _outer || _mode == 0) {
            int _power = _outer - _inner;
            if (_mode == 0) { _power = _max - _inner; }
            int _stride = pow(2, _power);
            int _width = pow(2, _outer + 1);
            int _bit = _stride;
            _bit = (_i / _bit) % 2;
            int _sign = -1;
            if (_bit != 0) { _stride *= -1; _sign *= -1; }
            int _odd = _i / _width % 2;
            if (_odd * _mode != 0) { _sign *= -1; }
            float4 _a = _current;
            float4 _b = _fetch(_i + _stride);
            float _x = mul(float4(_a.xyz, 1), _matrix).z;
            float _y = mul(float4(_b.xyz, 1), _matrix).z;
            if (_x == _y) {
                if (_sign > 0) _out = _a.a < _b.a ? _a : _b;
                else _out = _a.a > _b.a ? _a : _b;
            } else {
                if (_sign > 0) _out = _x < _y ? _a : _b;
                else _out = _x > _y ? _a : _b;
            }
        }
        return _out;
    }
    """
    return fx_parse_source(source.replace("SIZE", str(size)), "", []).functions


def _matches(pattern, function, symbols):
    bindings = dict(symbols)

    def same(a, b):
        if isinstance(a, str) and a.startswith("_"):
            return isinstance(b, str) and bindings.setdefault(a, b) == b
        if isinstance(a, (list, tuple)):
            return (type(a) is type(b) and len(a) == len(b)
                    and all(same(x, y) for x, y in zip(a, b)))
        return a == b

    if (not function or pattern.ret != function.ret or pattern.semantic != function.semantic
            or len(pattern.params) != len(function.params)):
        return False
    for a, b in zip(pattern.params, function.params):
        if (a.type, a.semantic, a.quals) != (b.type, b.semantic, b.quals) or not same(a.name, b.name):
            return False
    if not same(pattern.body, function.body):
        return False
    for key in ("_grid", "_coords", "_fetch", "_matrix", "_data", "_scratch"):
        if key in bindings:
            symbols[key] = bindings[key]
    return True


def packed_buffer(program, writer, passes, reader):
    from .particle_buffer import ParticleBuffer
    data, scratch = writer.target, passes[0].target
    width = program.globals[data].ann["Width"]
    if width[0] != "num" or not 2 <= width[1] <= 256 or data == scratch:
        return None
    size = int(width[1])
    if size & (size - 1) or width != ("num", size, "i"):
        return None
    commands = fx_script_commands(fx_technique_script(writer.technique, program))
    if any(k.startswith("rendercolortarget") and k != "rendercolortarget0" and v for k, v in commands):
        return None
    for name in (data, scratch):
        g = program.globals.get(name)
        if (not g or g.semantic != "RENDERCOLORTARGET" or g.ann.get("Height") != width
                or g.ann.get("Width") != width or g.ann.get("Format") != ("str", "A32B32G32R32F")):
            return None
    first, copy, merge, final = passes
    if len(first.loops) != 2 or len(merge.loops) != 1:
        return None
    (outer, count, limit), (inner, steps, bound) = first.loops
    if len({outer, inner, limit}) != 3 or any(
            n not in program.globals or program.globals[n].type != "int" for n in (outer, inner, limit)):
        return None
    bits = (size * size).bit_length() - 1
    if (count != bits - 1 or steps != count or bound != limit or merge.loops[0][:2] != (inner, bits)
            or copy.loops != first.loops or final.loops != merge.loops):
        return None
    for draw, target in zip([writer, *passes], (data, scratch, data, scratch, data)):
        if (draw.kind != "buffer" or draw.target != target or draw.fx_pass.vs != writer.fx_pass.vs
                or draw.fx_pass.states != {"alphablendenable": "FALSE", "alphatestenable": "FALSE"}):
            return None
    vs, args = fx_entry(program, writer.fx_pass.vs)
    if (not vs or args or vs.ret not in program.structs
            or [(p.type, p.semantic) for p in vs.params] != [("float4", "POSITION"), ("float2", "TEXCOORD0")]):
        return None
    match vs.body:
        case ("block", [("decl", typ, [(out, None, None)], _),
                       ("expr", ("assign", "=", ("member", ("id", a), pos), ("id", src))),
                       ("expr", ("assign", "=", ("member", ("id", b), uv), ("bin", "+", ("id", t), ("id", offset)))),
                       ("expr", ("assign", "=", ("member", ("id", c), corner), ("id", u))),
                       ("return", ("id", result))]):
            shift = program.globals.get(offset)
            if not (out == a == b == c == result and typ == vs.ret and src == vs.params[0].name
                    and t == u == vs.params[1].name and shift
                    and shift.init == ("bin", "/", ("num", .5, "f"), ("cast", "float", width))
                    and program.structs[typ].members == [(pos, "float4", "POSITION", None),
                        (uv, "float2", "TEXCOORD0", None), (corner, "float2", "TEXCOORD1", None)]):
                return None
        case _:
            return None
    kernel, args = fx_entry(program, first.fx_pass.ps)
    copier, extra = fx_entry(program, copy.fx_pass.ps)
    if (args != [("num", 1, "i")] or extra or final.fx_pass.ps != copy.fx_pass.ps
            or fx_entry(program, merge.fx_pass.ps) != (kernel, [("num", 0, "i")])):
        return None
    symbols = {"_inner": inner, "_outer": outer, "_max": limit}
    patterns = _pattern(size)
    if not (_matches(patterns["sortGrid"][0], kernel, symbols)
            and _matches(patterns["copyGrid"][0], copier, symbols)):
        return None
    for key in ("grid", "fetch", "coords"):
        funcs = program.functions.get(symbols["_" + key], [])
        if len(funcs) != 1 or not _matches(patterns[key][0], funcs[0], symbols):
            return None
    matrix = program.globals.get(symbols["_matrix"])
    if not matrix or matrix.semantic != "VIEWPROJECTION":
        return None
    ps, args = fx_entry(program, writer.fx_pass.ps)
    if (not ps or args or ps.ret != "float4" or ps.semantic != "COLOR0"
            or [(q.type, q.semantic) for q in ps.params] != [("float2", "TEXCOORD0"), ("float2", "TEXCOORD1")]):
        return None
    match ps.body:
        case ("block", [("decl", "int", [(idx, None, ("call", grid, [("id", coord)]))], _),
                        ("decl", "float", _, _), ("decl", "float4", [(value, None, _)], _),
                        ("expr", ("assign", "=", ("member", ("id", dst), "a"), ("id", i))),
                        ("return", ("id", ret))]):
            if not (grid == symbols["_grid"] and coord == ps.params[1].name and idx == i and value == dst == ret):
                return None
        case _:
            return None
    if any(program.globals[n].semantic in ("RENDERCOLORTARGET", "OFFSCREENRENDERTARGET")
           for n in fx_pass_reads(program, writer.fx_pass)):
        return None
    for key, slot in (("_data", data), ("_scratch", scratch)):
        sampler = program.globals.get(symbols[key])
        if not sampler or fx_sampler_slot(program, sampler) != slot:
            return None
        states = sampler.init[1]
        if (set(states) != {"texture", "filter", "addressu", "addressv"}
                or states["filter"] != ["NONE"] or states["addressu"] != ["BORDER"]
                or states["addressv"] != ["BORDER"]):
            return None
    reads = fx_vs_globals(program, [reader.fx_pass])
    pixels = fx_vs_globals(program, [reader.fx_pass], stages=("ps",))
    if symbols["_data"] not in reads:
        return None
    for name in (reads | pixels) & program.globals.keys():
        slot = fx_sampler_slot(program, program.globals[name])
        if slot == scratch or (slot == data and (name in pixels or name != symbols["_data"])):
            return None
    return ParticleBuffer(writer.fx_pass, reader.fx_pass, data, data + ".depth", size, matrix.name)
