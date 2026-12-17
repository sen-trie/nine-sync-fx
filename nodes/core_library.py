import bpy
import os
from contextlib import contextmanager
from contextvars import ContextVar

from ..common.constants import MME_KEY_PROP
from ..common.log import log
from ..common.state import (
    _mme_core,
    _mme_groups,
)
from .library_store import (
    mme_core_path,
    mme_library_sync,
)


# Names of the groups in the library, read once per file version (loading a library just to list names is
# slow). The modified time is part of the check because the file can be edited in a second Blender.
def mme_core_names():
    path = mme_core_path()
    stamp = (path, os.path.getmtime(path) if os.path.isfile(path) else None)
    if _mme_core["names"] is None or _mme_core["path"] != stamp:
        names = set()
        if os.path.isfile(path):
            try:
                with bpy.data.libraries.load(path, link=False) as (source, _target):
                    names = set(source.node_groups)
            except (OSError, RuntimeError) as error:
                log.warning("core library %s could not be read: %s", path, error)
        _mme_core["names"] = names
        _mme_core["path"] = stamp
    return _mme_core["names"]


# Groups commonly used together by one generated pass. Resolve the actual
# names from the library index, including versioned GN names. A prefetched
# group must still pass the content key and shape checks in mme_core_group.
_FAMILIES = (
    ("MME FX point row transform (GN)", "MME FX vector from transformed point",
     "MME FX normal row transform (GN)", "MME Half-vector specular",
     "MME Base texel address", "MME Bilinear RGBA", "MME Encoded FX surface",
     "MME Mip atlas address REPEAT"),
    ("MME mul(float3,float3x3) [GN] ", "MME mul(float4,float4x4) [GN] ",
     "MME mul(float3,float4x4) [GN] ", "MME Camera (MMD) [GN] ",
     "MME Blender to MMD matrix [GN] ", "MME Clip to object (MMD) [GN] "),
)
_prefetch = ContextVar("mme_prefetch", default=None)


@contextmanager
def group_batch():
    pending = {}
    token = _prefetch.set(pending)
    try:
        yield
    finally:
        _prefetch.reset(token)
        # The model compiler may already have discarded temporary helpers.
        unused = [g for g in bpy.data.node_groups if not g.users and pending.get(g.name) == g]
        if unused:
            bpy.data.batch_remove(unused)


def mme_core_append(name, key, validate=None):
    mme_library_sync()
    path = mme_core_path()
    if not os.path.isfile(path):
        return None
    stamp = (path, os.path.getmtime(path))
    names = _mme_core["names"] if _mme_core["path"] == stamp else None
    if names is not None and name not in names:
        return None
    pending = _prefetch.get()
    try:
        # On a cold miss, discover names and load groups in the same open.
        with bpy.data.libraries.load(path, link=False) as (source, target):
            if names is None:
                names = set(source.node_groups)
                _mme_core.update(names=names, path=stamp)
            if name not in names:
                return None
            blocking = bpy.data.node_groups.get(name)
            if blocking is not None and validate is None:
                blocking.name = name + " (stale)"
            extras = []
            if pending is not None:
                for family in _FAMILIES:
                    if name.startswith(family):
                        extras = sorted(n for n in names if n != name and n.startswith(family)
                                        and n not in bpy.data.node_groups)
                        break
            target.node_groups = [name, *extras]
        if extras:
            pending.update((g.name, g) for g in target.node_groups[1:] if g)
    except (OSError, RuntimeError) as error:
        log.warning("core library group %s could not be appended: %s", name, error)
        return None
    loaded = target.node_groups[0] if target.node_groups else None
    if loaded is None:
        return None
    if loaded.get(MME_KEY_PROP) != key or (validate is not None and not validate(loaded)):
        bpy.data.node_groups.remove(loaded)
        return None
    for group in bpy.data.node_groups:
        if group.get(MME_KEY_PROP) and group.library is None:
            _mme_groups.setdefault(group[MME_KEY_PROP], group.name)
    return loaded


# Single entry point for shared groups, looked up by content key: already used in this file, then appended
# from the library, then built with 'build'.
# The stats counters show which of the three happened.
def mme_core_group(name, tree_type, key, build, *, validate=None):
    def compatible(group):
        return (group is not None and group.get(MME_KEY_PROP) == key
                and group.bl_idname == tree_type and group.library is None
                and (validate is None or validate(group)))

    found = _mme_groups.get(key)
    group = bpy.data.node_groups.get(found) if found else None
    if compatible(group):
        return group
    for group in bpy.data.node_groups:
        if compatible(group):
            _mme_groups[key] = group.name
            _mme_core["stats"]["file"] += 1
            return group
    group = None if _mme_core.get("skip_library") else mme_core_append(name, key, validate)
    if group is not None and group.bl_idname == tree_type:
        _mme_groups[key] = group.name
        _mme_core["stats"]["library"] += 1
        return group
    group = bpy.data.node_groups.new(name, tree_type)
    group[MME_KEY_PROP] = key
    try:
        build(group)
    except Exception:
        bpy.data.node_groups.remove(group)
        raise
    _mme_groups[key] = group.name
    _mme_core["stats"]["built"] += 1
    return group


# Zeroes the built/file/library counters reported after an import.
def mme_group_stats_reset():
    _mme_core["stats"] = {"built": 0, "file": 0, "library": 0}
