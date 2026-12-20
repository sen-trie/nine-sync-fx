"""Lower a stateless particle writer and a bitonic sort to point fields."""

from copy import copy
from dataclasses import dataclass
from functools import cached_property

import numpy as np

from .entry import fx_entry, fx_run_entry
from .interp.executor import FxExec
from .interp.intrinsics import fx_dot_comps
from .interp.numpy_backend import FxNumpyBackend
from .textures import FxNumpyEnv, fx_sampler_texture_global
from .params import fx_pass_reads, fx_vs_globals
from .semantics import fx_sampler_slot
from .techniques import fx_script_commands, fx_technique_script
from .types import FxValue


@dataclass(frozen=True)
class ParticleBuffer:
    writer: object
    reader: object
    data: str
    order: str
    size: int
    depth_matrix: str = ""

    @property
    def count(self):
        return self.size ** 2

    def evaluate(self, ex, uv):
        function, args = fx_entry(ex.program, self.writer.ps)

        def inputs(semantic, t):
            if semantic == "TEXCOORD0":
                return FxValue(t, uv)
            if semantic == "TEXCOORD1" and self.depth_matrix:
                return FxValue(t, [ex.B.sub(c, .5 / self.size) for c in uv])
            return ex.zero(t)

        outputs = fx_run_entry(ex, function, args, inputs)
        if self.depth_matrix:
            xyz = outputs["COLOR0"].c[:3]
            matrix = ex.global_value(self.depth_matrix)
            depth = fx_dot_comps(ex.B, [*xyz, 1.], matrix.c[2::4])
            outputs["COLOR1"] = FxValue(("f", ()), [depth])
        return outputs

    @cached_property
    def centers(self):
        index = np.arange(self.count)
        return [(index % self.size + .5) / self.size, (index // self.size + .5) / self.size]


class ParticleEnv(FxNumpyEnv):
    """Evaluate the same two point grids for preflight and Python playback."""

    def __init__(self, program, state, textures, *args, dtype=np.float64):
        super().__init__(program, state, textures, *args)
        plan = self.plan = program.particle_buffer
        writer = FxExec(program, FxNumpyBackend(dtype), FxNumpyEnv(program, state, textures))
        with np.errstate(all="ignore"):
            outputs = plan.evaluate(writer, plan.centers)
        self.reads.update(writer.env.reads)
        self.channels = {
            name: [np.broadcast_to(c, (plan.count,)) for c in outputs[semantic].c]
            for name, semantic in ((plan.data, "COLOR0"), (plan.order, "COLOR1"))
        }
        depth = self.channels[plan.order][0]
        # The packed comparator breaks equal depths by descending particle ID.
        if plan.depth_matrix:
            self.order = plan.count - 1 - np.argsort(-depth[::-1], kind="stable")
        else:
            self.order = np.argsort(-depth, kind="stable")

    def sample(self, ex, info, u, v, lod):
        target = fx_sampler_texture_global(self.program, info)
        if target is None or target.name not in self.channels:
            return super().sample(ex, info, u, v, lod)
        size = self.plan.size

        def axis(coord):
            return np.clip(np.floor(coord * size), 0, size - 1).astype(np.int64)

        index = axis(u) + size * axis(v)
        if self.plan.depth_matrix:
            valid = (u >= 0) & (u < 1) & (v >= 0) & (v < 1)
            return [np.where(valid, c[self.order[index]], 0.) for c in self.channels[target.name]]
        if target.name == self.plan.order:
            index = self.order[index]
        return [channel[index] for channel in self.channels[target.name]]


def bind_particle_buffer(program, draws):
    """Keep the cached source program independent of the selected draw plan."""
    plan = particle_buffer(program, draws)
    if plan:
        program = copy(program)
        program.particle_buffer = plan
    return program


def _grid(program, draw, size):
    """A pass-through quad with a half-texel offset produces pixel-center UVs."""
    vs, args = fx_entry(program, draw.fx_pass.vs)
    if not vs or args or not vs.body or len(vs.params) != 2:
        return False
    match vs.body:
        case ('block', [_, ('expr', ('assign', '=', ('member', ('id', out), pos), ('id', src))),
                       ('expr', ('assign', '=', ('member', ('id', dst), uv),
                                 ('bin', '+', ('member', ('id', tex), 'xy'),
                                  ('bin', '/', ('ctor', 'float2', [('num', .5, _), ('num', .5, _)]),
                                   ('num', width, _))))), ('return', ('id', result))]):
            struct = program.structs.get(vs.ret)
            return (struct is not None and out == dst == result and width == size
                    and src == vs.params[0].name and tex == vs.params[1].name
                    and struct.members == [(pos, 'float4', 'POSITION', None), (uv, 'float2', 'TEXCOORD0', None)])
    return False


def _descending_sort(function, size):
    # Compare-exchange of two samples by X, alternating directions for each
    # merge width and distance. Do not substitute arbitrary ping-pong filters.
    if not function or not function.body or function.body[0] != 'block' or len(function.params) != 4:
        return False
    statements = function.body[1]
    if len(statements) != 14:
        return False
    match statements[-5:]:
        case [('decl', 'float4', [(a, None, ('call', 'tex2D', [('id', s), ('id', lhs)]))], _),
              ('decl', 'float4', [(b, None, ('call', 'tex2D', [('id', t), ('id', rhs)]))], _),
              ('decl', 'int', [(direction, None, ('bin', '*', ('bin', '*', ('id', order), ('id', swap)),
                                                  ('num', 1, _)))], _),
              ('expr', ('assign', '=', ('id', dest), ('tern', ('bin', '>',
                  ('bin', '*', ('member', ('id', x), 'x'), ('id', d)),
                  ('bin', '*', ('member', ('id', y), 'x'), ('id', e))), ('id', yes), ('id', no)))),
              ('return', ('id', result))]:
            if not (a == x == yes and b == y == no and s == t == function.params[-1].name
                    and direction == d == e and dest == result):
                return False
        case _:
            return False
    match statements[1:3] + statements[7:9]:
        case [('decl', 'float2', [(uv, None, ('member', ('id', src), _))], _),
              ('decl', 'int', [(i, None, ('call', _, [('id', coord), ('num', width, _), ('num', .5, _)]))], _),
              ('decl', 'int', [(j, None, ('bin', '+', ('id', base),
                                           ('bin', '*', ('id', side), ('id', distance))))], _),
              ('decl', 'float2', [(partner, None, ('call', _, [('id', other_index), ('num', height, _),
                                                                ('num', .5, _)]))], _)]:
            if not (src == function.params[0].name and uv == coord == lhs and partner == rhs
                    and width == height == size and i == base and j == other_index and side == swap):
                return False
        case _:
            return False
    level, step = [p.name for p in function.params[1:3]]
    match statements[3:7]:
        case [('decl', 'int', [(width, None, ('call', 'pow', [('num', 2, _),
                  ('bin', '+', ('id', l), ('num', 1, _))]))], _),
              ('decl', 'int', [(first, None, expr)], _),
              ('decl', 'int', [(stride, None, ('tern', ('bin', '<', ('id', m), ('id', n)), ('num', 0, _),
                  ('call', 'pow', [('num', 2, _), ('bin', '-', ('id', u), ('id', v))])))], _),
              ('decl', 'int', [(second, None, other)], _)]:
            def parity(node, divisor):
                match node:
                    case ('tern', ('bin', '==', ('bin', '%', ('bin', '/', ('id', idx), ('id', div)),
                                   ('num', 2, _)), ('num', 1, _)), ('un', '-', ('num', 1, _)), ('num', 1, _)) if div == divisor:
                        return idx
            index = parity(expr, width)
            return (l == m == u == level and n == v == step and order == first and swap == second
                    and distance == stride and i == index == parity(other, stride))
    return False


def _ranked_reader(program, reader, size):
    # Padding in the .x mesh is safe to remove only when POSITION.z is
    # explicitly a rank and the shader limits that rank to the buffer size.
    vs, args = fx_entry(program, reader.fx_pass.vs)
    if not vs or args or not vs.body or vs.body[0] != 'block':
        return False
    rank = None
    for stmt in vs.body[1]:
        match stmt:
            case ('decl', 'int', [(name, None, ('ctor', 'int', [('call', 'round', [
                    ('member', ('id', src), 'z')])]))], _) if any(
                        p.name == src and p.semantic == 'POSITION' for p in vs.params):
                rank = name
            case ('expr', ('assign', '+=', ('member', _, 'z'), ('tern',
                  ('bin', '>', ('id', idx), ('bin', '*', ('id', limit), ('bin', '-', ('num', 1, _), _))),
                  ('num', 2, _), ('num', 0, _)))) if idx == rank:
                count = program.globals.get(limit)
                # A partially occupied grid still sorts every texel.
                return (count is not None and count.init and count.init[0] == 'num'
                        and count.init[2] == 'i' and 0 < count.init[1] <= size * size)
    return False


def _uses_position(node, source, position):
    if isinstance(node, tuple) and node[:2] == ('member', ('id', source)):
        return node[2] == position
    if isinstance(node, (tuple, list)):
        return any(_uses_position(child, source, position) for child in node)
    return False


def particle_buffer(program, draws):
    """Recognize a single grid writer, complete sort network and indexed draw."""
    if len(draws) < 4 or draws[0].kind != 'buffer' or draws[-1].kind != 'geometry':
        return None
    writer, *sorts, reader = draws
    if reader.target or reader.loops or writer.loops or any(d.technique is not writer.technique for d in draws):
        return None
    data = writer.target
    target = program.globals.get(data)
    if not target:
        return None
    if len(sorts) == 4 and "Width" in target.ann:
        from .packed_particles import packed_buffer
        return packed_buffer(program, writer, sorts, reader)
    match target.ann.get('Dimensions'):
        case ('init', [('num', width, 'i'), ('num', height, 'i')]) if width == height:
            size = int(width)
        case _:
            return None
    if not 2 <= size <= 256 or size & (size - 1) or len(sorts) != 4 * (size.bit_length() - 1):
        return None
    order, scratch = sorts[-1].target, sorts[0].target
    if len({data, order, scratch}) != 3:
        return None
    for name, fmt in ((data, 'A32B32G32R32F'), (order, 'G32R32F'), (scratch, 'G32R32F')):
        g = program.globals.get(name)
        if (not g or g.semantic != 'RENDERCOLORTARGET' or g.ann.get('Format') != ('str', fmt)
                or g.ann.get('Dimensions') != target.ann['Dimensions']):
            return None
    second = ''
    for command, value in fx_script_commands(fx_technique_script(writer.technique, program)):
        if command == 'rendercolortarget1':
            second = value
        if command == 'pass':
            break
    if any(d.fx_pass.states != {'alphatestenable': 'FALSE', 'alphablendenable': 'FALSE'}
           for d in draws[:-1]):
        return None
    if second != order or not _grid(program, writer, size) or not _ranked_reader(program, reader, size):
        return None
    ps, args = fx_entry(program, writer.fx_pass.ps)
    if not ps or args or len(ps.params) != 1 or ps.ret not in program.structs:
        return None
    inputs = program.structs.get(ps.params[0].type)
    if not inputs or [(t, sem) for _, t, sem, _ in inputs.members] != [('float4', 'POSITION'), ('float2', 'TEXCOORD0')]:
        return None
    if _uses_position(ps.body, ps.params[0].name, inputs.members[0][0]):
        return None
    if [(t, sem) for _, t, sem, _ in program.structs[ps.ret].members] != [('float4', 'Color0'), ('float4', 'Color1')]:
        return None
    if any(program.globals[n].semantic in ('RENDERCOLORTARGET', 'OFFSCREENRENDERTARGET')
           for n in fx_pass_reads(program, writer.fx_pass)):
        return None
    kernel, _ = fx_entry(program, sorts[0].fx_pass.ps)
    if not _descending_sort(kernel, size) or not _grid(program, sorts[0], size):
        return None
    for i, draw in enumerate(sorts):
        level, substep = divmod(i, 2)
        if (draw.kind != 'buffer' or draw.target != (order if substep else scratch)
                or len(draw.loops) != 1
                or draw.fx_pass.vs != sorts[0].fx_pass.vs):
            return None
        # The generic planner falls back to one for indexed LoopByCount.
        array, _, suffix = (draw.loops[0][2] or '').partition('[')
        counts = program.globals.get(array)
        if (suffix != f'{level}]' or not counts or not counts.init or counts.init[0] != 'init'
                or len(counts.init[1]) <= level or counts.init[1][level] != ('num', level // 2 + 1, 'i')):
            return None
        func, args = fx_entry(program, draw.fx_pass.ps)
        step = ('bin', '*', ('num', 2, 'i'), ('id', draw.loops[0][0]))
        if substep:
            step = ('bin', '+', step, ('num', 1, 'i'))
        if func is not kernel or len(args) != 3 or args[:2] != [('num', level, 'i'), step] or args[2][0] != 'id':
            return None
        sampler = program.globals.get(args[2][1])
        if not sampler or fx_sampler_slot(program, sampler) != (scratch if substep else order):
            return None
    reads = fx_vs_globals(program, [reader.fx_pass])
    slots = set()
    pixel_reads = fx_vs_globals(program, [reader.fx_pass], stages=("ps",))
    for name in (reads | pixel_reads) & program.globals.keys():
        sampler = program.globals[name]
        slot = fx_sampler_slot(program, sampler)
        if slot == scratch or (slot in (data, order) and name in pixel_reads):
            return None
        if slot in (data, order):
            states = sampler.init[1]
            if any(states.get(k) != ['CLAMP'] for k in ('addressu', 'addressv')) or states.get('filter') != ['NONE']:
                return None
            slots.add(slot)
    if slots != {data, order}:
        return None
    return ParticleBuffer(writer.fx_pass, reader.fx_pass, data, order, size)
