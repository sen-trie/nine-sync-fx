import json

import bpy
from bpy.app.translations import pgettext_iface as iface_
from bpy.types import Panel

from ...common.constants import MME_UNSUPPORTED_PROP, NINESYNC_CATEGORY
from ...fx.errors import FxError
from ...fx.loader import fx_parse_file
from ...fx.techniques import fx_draw_kind
from ...runtime.effect_files import mme_resolved_path
from ...runtime.middle.morph_controls import MORPH_CONTROLS, MORPH_MODEL, accessory_slider
from ...runtime.middle.raster_targets import CONFIG
from ...runtime.middle.targets import CORE_NODE, OWNER, SOURCE, TOKEN
from ..helpers import (
    draw_wrapped,
    fx_effect_root,
)
from ..relink import settings_outdated
from .effect_info import draw_fx_selected


_DISMISSED = "ninesync_skipped_pass_notice_dismissed"


def _draw_paired_morphs(layout, context, active):
    if active is None:
        return False
    model = active.get(MORPH_MODEL)
    if model is None and active.parent:
        model = active.parent.get(MORPH_MODEL)
    if model is None:
        model = active
    controls = model.get(MORPH_CONTROLS)
    if not controls or context.scene.objects.get(model.name) != model:
        return False
    accessory = controls.get("accessory")
    if active not in (model, accessory) and active.parent != accessory:
        return False
    source = controls["source"]
    config = model.get(CONFIG)
    rendered = config and any(row["obj"] == model and row["main"] and row["fx"] == source
                              for row in config["members"].values())
    deformers = (mod.node_group for mod in model.modifiers if mod.type == "NODES")
    materials = (slot.material for slot in model.material_slots)
    live = any(node.get(CORE_NODE) == owner.get(TOKEN) and node.get(CORE_NODE)
               and node.node_tree and node.node_tree.get(SOURCE) == source
               for owner in (*deformers, *materials) if owner and owner.get(OWNER) == model
               for node in (owner.node_tree if isinstance(owner, bpy.types.Material) else owner).nodes)
    if not (rendered or live):
        return False
    layout.label(text=bpy.path.basename(source), icon="SHADERFX")
    if rendered:
        layout.label(text="Scene rendering is out of support.", icon="INFO")
        if not live:
            return True
    else:
        layout.label(text="Live viewport controls.", icon="GEOMETRY_NODES")
    box = layout.box()
    box.label(text="Shape Keys")
    for record in controls["keys"]:
        owner = record.get("owner")
        key = owner.key_blocks.get(record["name"]) if owner else None
        if key is None:
            continue
        slider = accessory_slider(key, context.scene)
        if slider:
            box.prop(*slider, text=key.name, slider=True)
        else:
            box.prop(key, "value", text=key.name, slider=True)
    return True


def _legacy_pass_types(root):
    path = mme_resolved_path(root.get("mme_fx", ""))
    if not path:
        return {}
    try:
        program = fx_parse_file(path)
    except (FxError, OSError):
        return {}
    types = {}
    for technique in program.techniques:
        for draw in technique.passes:
            name = f"{technique.name or 'tech'}.{draw.name or 'pass'}"
            if fx_draw_kind(draw, program) == "buffer":
                types[name] = "Fullscreen effect"
            elif draw.vs is None:
                types[name] = "Fixed-function pass"
    return types


def draw_skipped_pass_notice(layout, context):
    root = fx_effect_root(context.active_object)
    if not root or root.get(_DISMISSED):
        return
    try:
        skipped = json.loads(root.get(MME_UNSUPPORTED_PROP, "[]"))
    except (TypeError, ValueError):
        return
    if skipped:
        box = layout.box()
        row = box.row(align=True)
        row.label(text=f"{len(skipped)} FX pass(es) skipped", icon="ERROR")
        row.operator("ninesync_fx.dismiss_skipped_pass_notice", text="", icon="X")
        groups = {}
        legacy = _legacy_pass_types(root) if any("(" not in detail for detail in skipped) else {}
        for detail in skipped:
            if detail.endswith(" (full-screen draw)"):
                groups.setdefault("Fullscreen effect", []).append(detail.removesuffix(" (full-screen draw)"))
            elif detail.endswith(" (fixed-function draw)"):
                groups.setdefault("Fixed-function pass", []).append(detail.removesuffix(" (fixed-function draw)"))
            else:
                groups.setdefault(legacy.get(detail, "Other skipped passes"), []).append(detail)
        for label, passes in groups.items():
            box.label(text=f"({label})")
            box.label(text=", ".join(passes))


class NINESYNC_FX_OT_dismiss_skipped_pass_notice(bpy.types.Operator):
    bl_idname = "ninesync_fx.dismiss_skipped_pass_notice"
    bl_label = "Dismiss Skipped Pass Warning"
    bl_description = "Hide this warning for this accessory. Pass details remain available"
    bl_options = {"UNDO", "INTERNAL"}

    def execute(self, context):
        root = fx_effect_root(context.active_object)
        if root is None:
            return {"CANCELLED"}
        root[_DISMISSED] = True
        return {"FINISHED"}


class NINESYNC_FX_PT_selected(Panel):
    bl_label = "Selected Effect"
    bl_idname = "NINESYNC_FX_PT_selected"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = NINESYNC_CATEGORY
    bl_parent_id = "NINESYNC_FX_PT_main"

    @classmethod
    def poll(cls, context):
        return not settings_outdated(context.scene)

    def draw(self, context):
        active = context.active_object
        if _draw_paired_morphs(self.layout, context, active):
            return
        root = fx_effect_root(active)
        if root is None:
            draw_wrapped(self.layout, iface_("Select an effect mesh, accessory, or pass to see its settings here."))
            return
        draw_fx_selected(self.layout, context, root, active)
