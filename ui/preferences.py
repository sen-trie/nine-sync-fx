import bpy
from bpy.props import BoolProperty, IntProperty, StringProperty
from bpy.types import AddonPreferences

from ..common.compositor_assets import set_compositor_assets_enabled
from ..common.constants import ADDON_PACKAGE, MME_BAKE_STORE_LIMIT, MME_CACHE_LIMIT, MME_KEY_PROP
from ..common.scene_utils import redraw_all, short_text
from ..nodes.core_library import mme_core_names
from ..nodes.library_store import mme_core_path, mme_library_fallback
from .helpers import draw_wrapped


def update_compositor_visibility(preferences, _context):
    set_compositor_assets_enabled(preferences.show_compositor_groups)
    redraw_all()


# Both the standalone and the bundled add-on read the same two settings, so pointing them at one folder makes them share
# a cache; the default (empty) keeps each in its own user folder.
class NineSyncFXPreferences(AddonPreferences):
    bl_idname = ADDON_PACKAGE

    cache_dir: StringProperty(
        name="Cache Folder",
        description="Where parsed .x geometry, pre-cull results and strip results are kept. Leave empty for this add-on's own user folder; set the same folder in the standalone and the bundled add-on to share it",
        default="",
        subtype="DIR_PATH",
    )
    cache_limit_mb: IntProperty(
        name="Cache Limit (MB)",
        description="The least recently used cache files are deleted when the folder grows past this size",
        default=MME_CACHE_LIMIT >> 20,
        min=16,
        soft_max=16384,
    )

    bake_limit_mb: IntProperty(
        name="Shared Bake Limit (MB)",
        description="The least recently used shared bakes are deleted when the shared bake store grows past this size",
        default=MME_BAKE_STORE_LIMIT >> 20,
        min=64,
        soft_max=131072,
    )

    show_compositor_groups: BoolProperty(
        name="Enable Compositor Groups",
        description="Show the bundled NineSync compositor catalog in the Asset Browser and Compositor Asset Shelf",
        default=True,
        update=update_compositor_visibility,
    )

    def draw(self, context):
        self.layout.prop(self, "cache_dir")
        self.layout.prop(self, "cache_limit_mb")
        self.layout.prop(self, "bake_limit_mb")
        self.layout.prop(self, "show_compositor_groups")
        draw_node_library(self.layout)


def draw_node_library(layout):
    box = layout.box()
    box.label(text="Node Library")
    box.label(text=short_text(mme_core_path(), 85))
    names = mme_core_names()
    local = [group for group in bpy.data.node_groups if group.get(MME_KEY_PROP)]
    missing = sum(group.name not in names for group in local)
    box.label(text=f"{len(names)} shared groups in the library")
    box.label(text=f"{len(local)} shared groups in this file ({missing} not in the library)")
    reason = mme_library_fallback()
    if reason:
        warning = box.box()
        warning.alert = True
        draw_wrapped(warning, f"Using the bundled library until Blender restarts: {reason}")
    row = box.row(align=True)
    row.operator("ninesync_fx.open_core_library", icon="FILE_FOLDER")
    rebuild = row.row(align=True)
    rebuild.enabled = not reason
    rebuild.operator("ninesync_fx.rebuild_core_library", text="Rebuild Standard", icon="FILE_REFRESH")

