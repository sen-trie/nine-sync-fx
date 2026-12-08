import bpy
import time
import traceback
from bpy.app.translations import pgettext_rpt as rpt_
from bpy.props import BoolProperty, StringProperty
from bpy.types import Operator

from ...common.controls import mme_effect_passes
from ...common.log import log
from ...common.scene_utils import redraw_all
from ...runtime.bake.runner import (
    mme_bake_pass,
    mme_clear_bake,
)
from ...runtime.bake.bake_store import (
    mme_store_batch_begin,
    mme_store_batch_end,
)
from ...runtime.effect_files import (
    mme_missing_files,
)
from ...runtime.progress import (
    mme_progress_begin,
    mme_progress_end,
    mme_progress_step,
    mme_target_roots,
)
from ..helpers import missing_files_report
from ..relink import refuse_if_outdated


class NINESYNC_FX_OT_bake_effects(Operator):
    bl_idname = "ninesync_fx.bake_effects"
    bl_label = "Bake Effects"
    bl_description = "Bake effect geometry over the scene frame range so playback and rendering read stored geometry instead of running shaders. Passes whose inputs and stored bake are unchanged are skipped; Ctrl-click Force Rebake All to redo every pass"

    root_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    clear: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})
    force: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, context):
        if refuse_if_outdated(self, context):
            return {"CANCELLED"}
        scene = context.scene
        settings = scene.ninesync_fx
        roots = mme_target_roots(scene, self.root_name)
        if not self.clear:
            lost = [(root, mme_missing_files(root)) for root in roots]
            lost = [(root, missing) for root, missing in lost if missing]
            if lost:
                self.report({"ERROR"}, rpt_("Not baked, %s") % "; ".join(missing_files_report(root, missing) for root, missing in lost))
                return {"CANCELLED"}
        passes = [p for root in roots for p in mme_effect_passes(root)]
        if not passes:
            if self.clear:
                self.report({"WARNING"}, rpt_("No effect passes to clear"))
            else:
                self.report({"WARNING"}, rpt_("No effect passes to bake"))
            return {"CANCELLED"}
        if settings.mme_bake_target == "DISK" and not bpy.data.filepath and settings.mme_bake_dir.startswith("//"):
            self.report({"ERROR"}, "Save the .blend first, or pick an absolute Bake Folder")
            return {"CANCELLED"}
        frame = scene.frame_current
        done = 0
        counts = {"baked": 0, "skipped": 0, "shared": 0, "failed": 0}
        started = time.time()
        if not self.clear:
            mme_progress_begin(context, "NineSync baking", len(passes), scene.frame_start, scene.frame_end)
        mme_store_batch_begin()
        try:
            for index, obj in enumerate(passes):
                mme_progress_step(index, obj.name)
                try:
                    if self.clear:
                        done += mme_clear_bake(context, obj)
                    else:
                        counts[mme_bake_pass(context, obj, scene.frame_start, scene.frame_end, settings, self.force)] += 1
                except Exception as error:
                    counts["failed"] += 1
                    log.error("bake of '%s' failed: %s\n%s", obj.name, error, traceback.format_exc())
        finally:
            mme_progress_end()
            mme_store_batch_end()
        scene.frame_set(frame)
        if self.clear:
            self.report({"INFO"}, rpt_("Cleared %d effect bake(s)") % done)
        else:
            log.info(
                "[NineSync FX] bake summary: %d pass(es); bake reused=%d shared=%d rebaked=%d failed=%d; frames %d-%d; elapsed=%.1fs",
                len(passes),
                counts["skipped"],
                counts["shared"],
                counts["baked"],
                counts["failed"],
                scene.frame_start,
                scene.frame_end,
                time.time() - started,
            )
            self.report(
                {"WARNING" if counts["failed"] else "INFO"},
                rpt_("Baked %d, reused %d, shared %d, failed %d of %d effect pass(es), frames %d-%d, in %.1fs")
                % (counts["baked"], counts["skipped"], counts["shared"], counts["failed"], len(passes), scene.frame_start, scene.frame_end, time.time() - started),
            )
        redraw_all()
        return {"FINISHED"}
