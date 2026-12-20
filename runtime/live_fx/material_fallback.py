"""Show the source material when Blender skips the material vertex stage."""

from .vertex import VERTEX_CORE, VERTEX_OWNER, VERTEX_NODE

_STATE = "ninesync_fx_suspended_slots"
_TOKEN = "ninesync_fx_token"
_ORIGINAL = "ninesync_fx_original"


def _vertex(mat):
    # A pixel-only FX can coexist with vertex FX on the same mesh.
    if not mat.node_tree:
        return None
    token = mat.get(_TOKEN)
    groups = [n for n in mat.node_tree.nodes if n.get("ninesync_fx_core_node") == token]
    if len(groups) != 1:
        return None
    core = getattr(groups[0], "node_tree", None)
    if core and core.get(_TOKEN) == token:
        vertex = core.get(VERTEX_CORE)
        if vertex and vertex.get(_TOKEN) == token:
            return vertex
    return None


def _writers(wrapper):
    original = wrapper.get("ninesync_fx_original_stage") or wrapper
    return {n[VERTEX_NODE]: getattr(n, "node_tree", None) for n in original.nodes if n.get(VERTEX_NODE)}


def _suspend(obj, wrapper):
    # Keep object-linked overrides in Blender's per-slot storage when possible.
    # This follows native slot moves even if several slots use the same material.
    writers = _writers(wrapper) if wrapper else None
    saved = {}
    for i, slot in enumerate(obj.material_slots):
        mat = slot.material
        if not mat or slot.link != "OBJECT" or not mat.get(_TOKEN):
            continue
        source = mat.get(_ORIGINAL)
        if not source or mat.get("ninesync_fx_owner") != obj:
            continue
        vertex = _vertex(mat)
        if not vertex or (writers is not None and writers.get(mat[_TOKEN]) != vertex):
            continue
        if mat.get("ninesync_fx_original_link") == "DATA" and obj.data.materials[i] == source:
            saved[f"data{i}"] = mat
            slot.link = "DATA"
        else:
            saved[f"object{i}"] = mat
            slot.material = source
    if saved:
        obj[_STATE] = saved


def resume(obj, wrapper):
    saved = obj.get(_STATE)
    if not saved:
        return
    # Reapplying after deletion can create an entirely different stage.
    writers = _writers(wrapper)
    matches_stage = {key: mat for key, mat in saved.items()
                     if mat and mat.get("ninesync_fx_owner") == obj and writers.get(mat.get(_TOKEN))
                     and writers[mat[_TOKEN]] == _vertex(mat)}
    hidden = {mat for key, mat in matches_stage.items() if key.startswith("data")}
    sources = {mat.get(_ORIGINAL) for mat in hidden}
    slots = list(obj.material_slots)
    for slot in slots:
        if slot.link != "DATA" or slot.material not in sources:
            continue
        source = slot.material
        slot.link = "OBJECT"
        if slot.material not in hidden or slot.material.get(_ORIGINAL) != source:
            slot.link = "DATA"
    for key, mat in matches_stage.items():
        if not key.startswith("object"):
            continue
        source = mat.get(_ORIGINAL)
        if not source:
            continue
        index = int(key[6:])
        matches = [i for i, slot in enumerate(slots) if slot.link == "OBJECT" and slot.material == source]
        if index in matches:
            slots[index].material = mat
        elif len(matches) == 1:
            slots[matches[0]].material = mat
    del obj[_STATE]


def sync(obj, *, render=False, check_missing=True):
    """Return whether normal FX slot reconciliation must wait for reactivation."""
    for mod in obj.modifiers:
        if mod.type != "NODES" or not mod.node_group or mod.node_group.get(VERTEX_OWNER) != obj:
            continue
        if not (mod.show_render if render else mod.show_viewport):
            if _STATE not in obj:
                _suspend(obj, mod.node_group)
            return True
        if _STATE in obj:
            resume(obj, mod.node_group)
        break
    else:
        if check_missing and _STATE not in obj:
            _suspend(obj, None)
    return False
