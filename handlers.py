import bpy
from . import hooks

from .common.constants import (
    MME_BAKED_PROP,
    MME_PARAMS_PROP,
    MME_PASS_KEY_PROP,
    MME_REBUILD_DELAY,
)
from .common.controls import mme_effect_roots
from .common.log import log
from .common.scene_utils import redraw_all
from .common.state import (
    _mme_runtimes,
    _mme_state,
)
from .nodes.library_store import mme_library_sync
from .runtime.build.build_effect import (
    mme_rebuild_needed,
    mme_run_rebuilds,
)
from .runtime.bake.runner import mme_queue_bake_check
from .runtime.inputs.drivers import mme_revive_drivers
from .runtime.effect_files import (
    mme_missing_files,
    mme_missing_text,
)
from .runtime.progress import mme_progress_tick
from .runtime.cache.sample_cache import mme_sample_cache
from .runtime.update import mme_update_scene
from .ui.hook_entry import (
    clean_hook,
    post_sync_hook,
    report_hook,
)
from .ui.relink import (
    schedule_relink,
    settings_outdated,
)

_scene_cameras = {}
_active_fx_scene = None


def _scene_bindings(scene, *, force=False, migrate=False):
    global _active_fx_scene
    key = (scene.session_uid, len(bpy.data.scenes))
    if force or migrate or key != _active_fx_scene:
        from .runtime.live_fx.material_scenes import refresh_scene
        _active_fx_scene = key
        refresh_scene(scene, migrate=migrate)


def _refresh_camera_inputs(scene, depsgraph):
    # Switching stationary cameras changes RNA path resolution without
    # necessarily invalidating drivers that read camera.matrix_world.
    if not depsgraph.id_type_updated("SCENE"):
        return
    camera = scene.camera
    current = camera.session_uid if camera else None
    previous = _scene_cameras.get(scene.session_uid)
    _scene_cameras[scene.session_uid] = current
    if previous == current:
        return
    bound = False
    for tree in bpy.data.node_groups:
        if tree.library or tree.get("ninesync_fx_scene") != scene:
            continue
        bound = True
        # Full Copy builds its dependency graph before the first frame
        # callback. Keep the current camera reachable through the FX core.
        if camera and tree.get("ninesync_fx_camera") != camera:
            tree["ninesync_fx_camera"] = camera
        elif not camera and "ninesync_fx_camera" in tree:
            del tree["ninesync_fx_camera"]
    if camera and bound:
        camera.update_tag(refresh={"OBJECT"})


# Frame-change handler. A busy flag stops an update from re-entering itself, and during a bake the depsgraph
# is updated so the bake sees the new geometry.
@bpy.app.handlers.persistent
def mme_frame_handler(scene, depsgraph=None):
    if _mme_state.get("progress") is not None:
        mme_progress_tick(scene.frame_current)
    if _mme_state["busy"]:
        return
    if _mme_state.get("only") is None and int(hooks.registry()["shared"].get("internal_frames") or 0) > 0:
        return
    _mme_state["busy"] = True
    try:
        _scene_bindings(scene)
        # frame_set can consume a modifier toggle before depsgraph_update_post
        # sees it. Only check meshes updated in this viewport evaluation.
        if depsgraph is not None and depsgraph.mode == 'VIEWPORT' and not bpy.app.is_job_running("RENDER"):
            from .runtime.live_fx.material_fallback import sync
            for update in depsgraph.updates:
                if not update.is_updated_geometry or not isinstance(update.id, bpy.types.Object):
                    continue
                obj = update.id.original
                if (obj.type == 'MESH' and obj.mode == 'OBJECT' and not obj.library
                        and not obj.override_library and obj.modifiers):
                    # Modifier deletion is handled by slot reconciliation.
                    # Avoid scanning unrelated meshes' materials every frame.
                    sync(obj, check_missing=False)
        from .runtime.live_fx.controllers import revive_invalid_controls
        revive_invalid_controls(scene, frame=True)
        updated = mme_update_scene(scene, depsgraph)
        if updated and depsgraph is not None and _mme_state.get("only") is not None:
            depsgraph.update()
    finally:
        _mme_state["busy"] = False


# Registers FX's callbacks with the hook registry; core, if installed, calls them.
def register_hooks():
    hooks.add("post_sync", hooks.FX_OWNER, post_sync_hook)
    hooks.add("clean", hooks.FX_OWNER, clean_hook)
    hooks.add("report", hooks.FX_OWNER, report_hook)


# After a file load: re-registers hooks, clears per-session caches, revives drivers Blender invalidated and
# relinks outdated settings.
@bpy.app.handlers.persistent
def mme_load_handler(*_args):
    _scene_cameras.clear()
    for scene in bpy.data.scenes:
        _scene_bindings(scene, migrate=True)
    from .runtime.live_fx.targets import reconcile_slots
    reconcile_slots(bpy.data.objects)
    register_hooks()
    _mme_runtimes.clear()
    mme_sample_cache.clear()
    _mme_state["errors"].clear()
    from .runtime.live_fx.controllers import revive_invalid_controls
    from .ui.panels.fx_materials import initialize_shared_passes
    revive_invalid_controls()
    initialize_shared_passes(bpy.context)
    try:
        for root in mme_effect_roots(bpy.context.scene):
            missing = mme_missing_files(root)
            if missing:
                log.warning("effect files are missing, it cannot be rebuilt or baked until they are back: %s", mme_missing_text(root, missing))
    except (AttributeError, RuntimeError):
        pass
    try:
        revived = mme_revive_drivers(
            [c for root in mme_effect_roots(bpy.context.scene) for c in root.children]
        )
        if revived:
            log.info(
                "reset %d effect driver(s) that Blender had marked invalid", revived
            )
    except (AttributeError, RuntimeError):
        pass
    try:
        if settings_outdated(bpy.context.scene):
            schedule_relink()
    except AttributeError:
        pass


@bpy.app.handlers.persistent
def mme_render_slots(scene, *_args):
    from .runtime.live_fx.targets import reconcile_slots
    _scene_bindings(scene, force=True)
    reconcile_slots(scene.objects, render=True)


@bpy.app.handlers.persistent
def mme_viewport_slots(scene, *_args):
    from .runtime.live_fx.material_fallback import sync
    for obj in scene.objects:
        if obj.type == "MESH" and not obj.library and not obj.override_library and obj.mode == "OBJECT":
            sync(obj)


# Depsgraph handler that notices edited effect parameters. A rebuild is queued (debounced by a timer) only
# when a structural parameter changed;
# with auto rebuild off the effect is only marked stale. It stays out of the way during playback, renders and
# bakes.
@bpy.app.handlers.persistent
def mme_param_watch(scene, depsgraph=None):
    if _mme_state["busy"] or _mme_state.get("only") is not None or depsgraph is None:
        return
    if bpy.app.is_job_running("RENDER"):
        return
    _refresh_camera_inputs(scene, depsgraph)
    _scene_bindings(scene, force=depsgraph.id_type_updated("COLLECTION"))
    objects = [update.id.original for update in depsgraph.updates
               if isinstance(update.id, bpy.types.Object) and update.id.type == "MESH"]
    screen = getattr(bpy.context, "screen", None)
    if screen is not None and screen.is_animation_playing:
        from .runtime.live_fx.material_fallback import sync
        for obj in objects:
            if not obj.library and not obj.override_library and obj.mode == "OBJECT":
                sync(obj)
        return
    from .runtime.live_fx.targets import reconcile_slots
    reconcile_slots(objects)
    # A native bone rename can update only the affected node-tree paths,
    # without an armature update in this callback. Retry owned invalid drivers
    # after any update; valid drivers and unresolved sources are left alone.
    from .runtime.live_fx.controllers import revive_invalid_controls
    revive_invalid_controls(scene)
    for update in depsgraph.updates:
        obj = update.id.original if isinstance(update.id, bpy.types.Object) else None
        if obj is not None and obj.get(MME_PASS_KEY_PROP) and obj.get(MME_BAKED_PROP) and obj.parent is not None:
            mme_queue_bake_check(obj.parent)
        if obj is None or not obj.get(MME_PARAMS_PROP):
            continue
        if any(child.get(MME_BAKED_PROP) for child in obj.children):
            mme_queue_bake_check(obj)
        if obj.name in _mme_state["rebuild"]:
            continue
        if mme_rebuild_needed(obj):
            settings = getattr(scene, "ninesync_fx", None)
            if settings is not None and not settings.mme_auto_rebuild:
                if obj.name not in _mme_state["stale"]:
                    _mme_state["stale"].add(obj.name)
                    redraw_all()
                continue
            _mme_state["rebuild"].add(obj.name)
            if bpy.app.timers.is_registered(mme_run_rebuilds):
                bpy.app.timers.unregister(mme_run_rebuilds)
            bpy.app.timers.register(mme_run_rebuilds, first_interval=MME_REBUILD_DELAY)


# Removes this add-on's handlers by function name, so a reload never leaves duplicates from an older copy.
def remove_handlers():
    global _active_fx_scene
    _active_fx_scene = None
    _scene_cameras.clear()
    for handlers, name in (
        (bpy.app.handlers.frame_change_post, "mme_frame_handler"),
        (bpy.app.handlers.load_post, "mme_load_handler"),
        (bpy.app.handlers.render_pre, "mme_render_slots"),
        (bpy.app.handlers.render_complete, "mme_viewport_slots"),
        (bpy.app.handlers.render_cancel, "mme_viewport_slots"),
        (bpy.app.handlers.depsgraph_update_post, "mme_param_watch"),
    ):
        for handler in [h for h in handlers if getattr(h, "__name__", "") == name]:
            handlers.remove(handler)


# One-shot timer after registration: update the shared library, then relink if the scene still has outdated
# settings.
def startup_check():
    from .runtime.live_fx.targets import reconcile_slots
    from .ui.panels.fx_materials import initialize_shared_passes, route_mmd_material_panels

    for scene in bpy.data.scenes:
        _scene_bindings(scene, migrate=True)
    reconcile_slots(bpy.data.objects)
    route_mmd_material_panels()
    initialize_shared_passes(bpy.context)
    mme_library_sync()
    try:
        scene = bpy.context.scene
    except AttributeError:
        return None
    if scene is not None and settings_outdated(scene):
        schedule_relink()
    return None
