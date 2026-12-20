"""Recognize a four-row camera transform read back through MME TEXTUREVALUE."""

from copy import copy

from ...fx.annotations import fx_annotation
from ...fx.entry import fx_entry


def _projection_writer(program, draw):
    if draw.kind != "buffer" or draw.loops:
        return None
    ps, args = fx_entry(program, draw.fx_pass.ps)
    if (not ps or args or ps.ret != "float4" or not ps.body or ps.body[0] != "block"
            or len(ps.params) != 1 or ps.params[0].type != "float2" or ps.params[0].semantic != "TEXCOORD0"):
        return None
    # Eight columns, with the first four storing unmodified matrix rows.
    match ps.body[1]:
        case [
            ("decl", "int", [(idx, None, ("cast", "int", ("bin", "+",
                ("bin", "*", ("member", ("id", uv), "x"), ("num", 8, "i")), ("num", .2, "f"))))], _),
            ("decl", "float4", [(color, None, None)], _),
            ("if", ("bin", "<", ("id", test), ("num", 4, "i")),
             ("block", [("expr", ("assign", "=", ("id", dest),
                         ("index", ("id", matrix), ("cast", "int", ("id", row)))))]), _),
            ("return", ("id", result)),
        ] if idx == test == row and color == dest == result and uv == ps.params[0].name:
            source = program.globals.get(matrix)
            if (source and source.type == "float4x4" and source.array is None
                    and source.semantic in ("WORLDVIEWPROJECTION", "VIEWPROJECTION")):
                return matrix
    return None


def particle_projection(program, draws):
    """Use the live projection for both shutter samples on a stateless accessory graph."""
    last = program.globals.get("lastMatrix")
    if not last or last.type != "float4x4" or last.array is not None:
        return program
    rows = [("index", ("id", "MatrixBufArray"), ("num", i, "i")) for i in range(4)]
    if last.init != ("ctor", "float4x4", rows):
        return program
    array = program.globals.get("MatrixBufArray")
    if (not array or array.semantic != "TEXTUREVALUE" or array.type != "float4"
            or array.array != ("num", 8, "i")):
        return program
    name = fx_annotation(array, "TextureName", program)
    target = program.globals.get(name)
    if (not target or target.semantic != "RENDERCOLORTARGET"
            or fx_annotation(target, "Width", program) != 8 or fx_annotation(target, "Height", program) != 1
            or fx_annotation(target, "Format", program) != "A32B32G32R32F"):
        return program
    writers = {_projection_writer(program, d) for d in draws if d.target == name}
    if len(writers) != 1 or None in writers:
        return program
    # Never change the loader's shared program or its memoized dependency sets.
    bound = copy(program)
    bound.__dict__ = {k: v for k, v in vars(program).items() if not k.startswith("_")}
    bound.globals = program.globals.copy()
    bound.globals[last.name] = copy(last)
    bound.particle_projection = writers.pop()
    bound.globals[last.name].init = ("id", bound.particle_projection)
    return bound
