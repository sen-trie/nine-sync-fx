import hashlib
import json
import numpy as np
import os

from ...common.constants import MME_CORE_VERSION
from ...common.digest import file_digest
from ...common.log import log
from ...xfile.cache import X_EFFECT_MODES, parse_x_bytes
from ...xfile.geometry import x_effect_geometry
from ...xfile.model import XMaterial
from .cache_store import (
    mme_cache_count,
    mme_cache_folder,
    mme_cache_touch,
    mme_cache_trim,
)


# Cache location keyed by the file's content and the core version, so a changed .x or a new add-on version never reads
# stale data, while a copy of the same .x in another folder or project reuses it.
def mme_geometry_cache_file(x_path):
    text = "%s|%d" % (file_digest(x_path), MME_CORE_VERSION)
    folder = mme_cache_folder()
    return folder, os.path.join(folder, "x_" + hashlib.md5(text.encode("utf-8")).hexdigest() + ".npz")


# Merged effect geometry for an .x file, from the on-disk cache when present. Parsing and merging a large .x
# is slow and every session repeats it.
# Returns the original format and the geometry, or None for an unsupported format.
def mme_x_effect_geometry(x_path):
    folder, cache = mme_geometry_cache_file(x_path)
    if os.path.isfile(cache):
        try:
            with np.load(cache, allow_pickle=False) as data:
                sizes = data["face_sizes"]
                flat = data["face_flat"].tolist()
                faces = []
                at = 0
                for size in sizes.tolist():
                    faces.append(tuple(flat[at:at + size]))
                    at += size
                materials = [XMaterial(**m) for m in json.loads(str(data["materials"]))]
                mme_cache_touch(cache)
                mme_cache_count("x", True)
                mode = str(data["mode"]) if "mode" in data else "txt"
                return mode, (
                    data["positions"].copy(),
                    data["normals"].copy(),
                    data["uvs"].copy(),
                    faces,
                    data["face_subsets"].copy(),
                    materials,
                )
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.debug("geometry cache %s unreadable: %s", cache, error)
    mme_cache_count("x", False)
    with open(x_path, "rb") as handle:
        xscene = parse_x_bytes(handle.read())
    if xscene.mode not in X_EFFECT_MODES:
        return xscene.mode, None
    geometry = x_effect_geometry(xscene)
    positions, normals, uvs, faces, face_subsets, materials = geometry
    try:
        os.makedirs(folder, exist_ok=True)
        np.savez(
            cache,
            mode=xscene.mode,
            positions=positions,
            normals=normals,
            uvs=uvs,
            face_sizes=np.array([len(f) for f in faces], dtype=np.int64),
            face_flat=np.array([v for f in faces for v in f], dtype=np.int64),
            face_subsets=np.asarray(face_subsets, dtype=np.int64),
            materials=np.array(json.dumps([dict(m._asdict()) for m in materials])),
        )
        mme_cache_trim()
    except OSError as error:
        log.debug("geometry cache %s not written: %s", cache, error)
    return xscene.mode, geometry
