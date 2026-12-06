from pathlib import Path

import bpy

from .constants import MME_CORE_FILE
from .log import log


ASSET_DIR = Path(__file__).resolve().parents[1] / "data"
LIBRARY_NAME = "NineSync MME Compositors"
_managed_name = None


def _library_path(library):
    if library and library.path:
        return Path(bpy.path.abspath(library.path)).resolve()
    return None


def set_compositor_assets_enabled(enabled):
    global _managed_name
    try:
        libraries = bpy.context.preferences.filepaths.asset_libraries
        library = libraries.get(_managed_name or LIBRARY_NAME)
        path = _library_path(library)
        if path not in (ASSET_DIR, ASSET_DIR / "compositor"):
            for item in libraries:
                if _library_path(item) != ASSET_DIR:
                    continue
                # Blender adds a numeric suffix when the preferred name is taken.
                base, _, suffix = item.name.rpartition(".")
                if item.name != LIBRARY_NAME and (base != LIBRARY_NAME or not suffix.isdecimal()):
                    return
                library = item
                break
            else:
                if not enabled:
                    return
                if not (ASSET_DIR / MME_CORE_FILE).is_file():
                    log.warning("The bundled compositor asset library is missing")
                    return
                library = libraries.new(name=LIBRARY_NAME, directory=str(ASSET_DIR))
                library.import_method = "APPEND"
        elif path != ASSET_DIR:
            library.path = str(ASSET_DIR)
        _managed_name = library.name
        # Keep Blender's library reference intact when the preference is toggled.
        if library.enabled != enabled:
            library.enabled = enabled
    except (OSError, RuntimeError, ValueError) as error:
        log.warning("Could not update the compositor asset library: %s", error)


def unregister_compositor_assets():
    global _managed_name
    if _managed_name is None:
        return
    libraries = bpy.context.preferences.filepaths.asset_libraries
    library = libraries.get(_managed_name)
    _managed_name = None
    if _library_path(library) == ASSET_DIR:
        libraries.remove(library)
