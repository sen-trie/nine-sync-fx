import bpy
import os
import tempfile

from ...common.constants import (
    ADDON_PACKAGE,
    MME_BAKE_STORE_LIMIT,
    MME_CACHE_FOLDER,
    MME_CACHE_LIMIT,
    MME_CACHE_LEGACY_FOLDER,
)
from ...common.log import log
from ...nodes.library_store import mme_user_folder


# The add-on's preferences: standalone this is FX's own class under its own id; in the combined build it is the one class the
# bundle registers on its id (Core's properties plus FX's under FX's names). The package and its parents are tried, nearest
# the root id first, and the first object that carries FX's properties wins, so neither layout needs the other's naming.
def _preferences():
    parts = (__package__ or "").split(".")
    names = [ADDON_PACKAGE] + [".".join(parts[:count]) for count in range(len(parts), 0, -1)]
    try:
        addons = bpy.context.preferences.addons
    except (AttributeError, RuntimeError):
        return None
    for name in dict.fromkeys(names):
        entry = addons.get(name)
        prefs = entry.preferences if entry is not None else None
        if prefs is not None and hasattr(prefs, "cache_dir"):
            return prefs
    return None


# Pre-cull, strip and geometry caches live in the folder set in the add-on preferences (so the standalone and the bundled
# add-on can share one), otherwise beside the user's node library, so a temp clean-up does not bring back cold builds; the
# system temp folder is the fallback without one.
def mme_cache_folder():
    prefs = _preferences()
    custom = getattr(prefs, "cache_dir", "") if prefs is not None else ""
    if custom:
        return os.path.normpath(bpy.path.abspath(custom))
    base = mme_user_folder()
    if base:
        return os.path.join(base, MME_CACHE_FOLDER)
    return os.path.join(tempfile.gettempdir(), MME_CACHE_LEGACY_FOLDER)


def mme_cache_limit():
    prefs = _preferences()
    megabytes = getattr(prefs, "cache_limit_mb", 0) if prefs is not None else 0
    return megabytes << 20 if megabytes else MME_CACHE_LIMIT


def mme_bake_limit():
    prefs = _preferences()
    megabytes = getattr(prefs, "bake_limit_mb", 0) if prefs is not None else 0
    return megabytes << 20 if megabytes else MME_BAKE_STORE_LIMIT


# Hits and misses per cache kind this session, for the benchmark and the log.
CACHE_STATS = {}


def mme_cache_count(kind, hit):
    entry = CACHE_STATS.setdefault(kind, [0, 0])
    entry[0 if hit else 1] += 1


def mme_cache_path(name):
    return os.path.join(mme_cache_folder(), name)


# The temp folder older versions used; only Clear reads it.
def mme_legacy_cache_folder():
    return os.path.join(tempfile.gettempdir(), MME_CACHE_LEGACY_FOLDER)


def mme_cache_entries(folder):
    found = []
    try:
        names = os.listdir(folder)
    except OSError:
        return found
    for name in names:
        path = os.path.join(folder, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        if os.path.isfile(path):
            found.append((st.st_mtime, st.st_size, path))
    return found


# A cache hit counts as a use, so the size limit removes what was used least recently.
def mme_cache_touch(path):
    try:
        os.utime(path, None)
    except OSError:
        pass


# Keeps the cache folder under MME_CACHE_LIMIT bytes by deleting the least recently used files.
def mme_cache_trim(limit=None):
    limit = mme_cache_limit() if limit is None else limit
    entries = sorted(mme_cache_entries(mme_cache_folder()))
    total = sum(size for _time, size, _path in entries)
    removed = 0
    for _time, size, path in entries:
        if total <= limit:
            break
        try:
            os.remove(path)
        except OSError:
            continue
        total -= size
        removed += 1
    if removed:
        log.info("effect cache: removed %d old file(s) to stay under %d MB", removed, limit // (1024 * 1024))
    return removed


# Deletes every cache file (pre-cull, strip and geometry), here and in the temp folder older versions used.
def mme_cache_clear():
    removed = 0
    folders = {mme_cache_folder(), mme_legacy_cache_folder()}
    for folder in folders:
        for _time, _size, path in mme_cache_entries(folder):
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed
