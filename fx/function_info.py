import hashlib

from ..common.constants import MME_CORE_VERSION
from .errors import FxError
from .params import fx_script_values
from .semantics import fx_classify_global, fx_sampler_slot
from .types import fx_is_numeric, fx_resolve_type


# Deterministic text for an AST fragment (objects by type and name), used for hashing instead of repr().
def fx_stable(node):
    if isinstance(node, (tuple, list)):
        return "(" + ",".join(fx_stable(item) for item in node) + ")"
    if node is None or isinstance(node, (str, int, float, bool)):
        return repr(node)
    name = getattr(node, "name", None)
    return "<%s:%s>" % (type(node).__name__, name)


# Type as a Blender-facing name (float3, int, float4x4).
def fx_type_name(t):
    base = {"f": "float", "i": "int", "b": "bool"}.get(t[0], "float")
    dims = t[1]
    if not dims:
        return base
    if len(dims) == 1:
        return "%s%d" % (base, dims[0])
    return "%s%dx%d" % (base, dims[0], dims[1])


# Label for one component of a value (v.x, m[1][2]) in node names.
def fx_comp_label(name, t, k):
    dims = t[1]
    if not dims:
        return name
    if len(dims) == 2:
        return "%s[%d][%d]" % (name, k // dims[1], k % dims[1])
    if dims[0] <= 4:
        return "%s.%s" % (name, "xyzw"[k])
    return "%s[%d]" % (name, k)


# True when a global's value cannot change at run time (no semantic, not a loop counter, only constant
# dependencies); memoised.
def fx_global_constant(program, name, seen=None):
    if seen is None:
        cache = program.__dict__.setdefault("_global_constant", {})
        if name not in cache:
            cache[name] = fx_global_constant_walk(program, name, set())
        return cache[name]
    return fx_global_constant_walk(program, name, seen)


# Recursive part of fx_global_constant; 'seen' breaks cycles between globals.
def fx_global_constant_walk(program, name, seen):
    if name in seen:
        return True
    seen.add(name)
    g = program.globals.get(name)
    if g is None:
        return True
    if name in set(fx_script_values(program, "loopgetindex")):
        return False
    if fx_classify_global(g, program) is not None:
        return False
    ids = set()

    def walk(node):
        if isinstance(node, tuple) and node:
            if node[0] == "id" and len(node) > 1 and isinstance(node[1], str):
                ids.add(node[1])
            for item in node[1:]:
                walk(item)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(g.init)
    walk(g.array)
    return all(fx_global_constant_walk(program, other, seen) for other in ids if other in program.globals)


# Decides whether a function can become a shared node group and gives it a content hash. It is pure when it
# reads constants, textures and explicit runtime inputs, never writes globals or discards, and calls only
# pure functions. The hash covers the code, constants and the core
# version, so identical functions in different effects share one group.
def fx_function_info(program, function):
    cache = program.__dict__.setdefault("_fn_info", {})
    found = cache.get(id(function))
    if found is not None:
        return found
    info = {"pure": False, "hash": "", "slots": [], "loop_inputs": (), "global_inputs": ()}
    cache[id(function)] = info
    scopes = []
    ids, calls, flags, writes = set(), [], set(), set()
    struct_layouts = {}

    def is_local(name):
        return any(name in scope for scope in reversed(scopes))

    def walk(node):
        if isinstance(node, tuple) and node:
            kind = node[0]
            if not isinstance(kind, str):
                for item in node:
                    walk(item)
                return
            if kind in ("block", "for"):
                scopes.append(set())
                for item in node[1:]:
                    walk(item)
                scopes.pop()
                return
            if kind == "decl":
                walk(node[1])
                for name, array, init in node[2]:
                    walk(array)
                    walk(init)
                    scopes[-1].add(name)
                return
            if kind in ("if", "do"):
                branches = node[2:] if kind == "if" else node[1:2]
                for branch in branches:
                    if branch is not None and branch[0] == "decl":
                        # Unbraced declarations can conditionally change the interpreter's current scope.
                        flags.add("conditional declaration")
            elif kind == "id" and len(node) > 1 and isinstance(node[1], str):
                if not is_local(node[1]):
                    ids.add(node[1])
            elif kind == "call" and len(node) > 1 and isinstance(node[1], str):
                calls.append(node[1])
            elif kind == "discard":
                flags.add("discard")
            elif kind in ("assign", "pre", "post"):
                target = node[2]
                while target[0] in ("member", "index", "cast"):
                    target = target[2] if target[0] == "cast" else target[1]
                if target[0] == "id" and not is_local(target[1]):
                    writes.add(target[1])
            for item in node[1:]:
                walk(item)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str) and node in program.structs and node not in struct_layouts:
            members = program.structs[node].members
            struct_layouts[node] = members
            for _name, member_type, _semantic, array in members:
                walk(member_type)
                walk(array)

    walk(function.ret)
    for p in function.params:
        walk(p.type)
        walk(p.default)
    scopes.append({p.name for p in function.params})
    walk(function.body)
    # An out argument may update a global even with no assignment in this body.
    pure = not flags and not (writes & program.globals.keys())
    loop_names = set(fx_script_values(program, "loopgetindex"))
    loop_inputs = set()
    global_inputs = set()
    deps = []
    slots = []
    for name in sorted(ids):
        g = program.globals.get(name)
        if g is None:
            continue
        try:
            t = fx_resolve_type(g.type, program)
        except FxError:
            pure = False
            break
        if t == "sampler":
            slot = fx_sampler_slot(program, g)
            if slot is None:
                pure = False
                break
            slots.append(slot)
            deps.append(("sampler", name, fx_stable(g.init)))
        elif t == "texture":
            slots.append(name)
            deps.append(("texture", name))
        elif name in loop_names and g.array is None and isinstance(t, tuple) and t[1] == ():
            loop_inputs.add(name)
        elif name not in loop_names and g.array is None and fx_is_numeric(t) and fx_classify_global(g, program) is not None:
            global_inputs.add(name)
        elif fx_global_constant(program, name):
            deps.append(("const", name, fx_stable(g.type), fx_stable(g.init), fx_stable(g.array), fx_stable(g.quals)))
        else:
            pure = False
            break
    nested = []
    for cname in calls:
        if cname in {"sincos", "modf"}:
            pure = False
        for other in program.functions.get(cname, []):
            sub = fx_function_info(program, other)
            if not sub["pure"] or any({"out", "inout"} & set(p.quals) for p in other.params):
                pure = False
            nested.append(sub["hash"])
            slots.extend(sub["slots"])
            loop_inputs.update(sub["loop_inputs"])
            global_inputs.update(sub["global_inputs"])
    signature = (
        function.name,
        [(p.name, fx_stable(p.type), sorted(p.quals), fx_stable(p.array), fx_stable(p.default)) for p in function.params],
        fx_stable(function.ret),
        fx_stable(function.body),
        deps,
        sorted(nested),
        *([sorted(loop_inputs)] if loop_inputs else []),
        *([("runtime globals", sorted(global_inputs))] if global_inputs else []),
        *([("struct layouts", sorted(struct_layouts.items()))] if struct_layouts else []),
        MME_CORE_VERSION,
    )
    info["pure"] = pure
    info["hash"] = hashlib.md5(fx_stable(signature).encode("utf-8")).hexdigest()
    info["slots"] = sorted(set(slots))
    info["loop_inputs"] = tuple(sorted(loop_inputs))
    info["global_inputs"] = tuple(sorted(global_inputs))
    return info
