import bpy
import json
import os
import time
import traceback
import types

from ...common.constants import (
    ACCESSORY_UNIT,
    MME_BACKEND_PROP,
    MME_BAKED_PROP,
    MME_CORE_FILE,
    MME_DRAW_PROP,
    MME_EDIT_OBJECT_PROP,
    MME_LIVE_OBJECT_PROP,
    MME_PARAM_BUILT_PROP,
    MME_PASS_KEY_PROP,
    MME_PRUNED_PROP,
    MME_RUNTIME_VALUES_PROP,
    MME_UNSOURCED_PROP,
    MME_UNSUPPORTED_PROP,
)
from ...common.controls import (
    mme_ensure_use_props,
    mme_load_controls,
    mme_load_controls_raw,
)
from ...common.log import log
from ...common.scene_utils import (
    accessory_collection,
    redraw_all,
    short_name,
)
from ...common.state import (
    _mme_core,
    _mme_runtimes,
    _mme_state,
)
from ...fx.errors import FxError
from ...fx.loader import fx_parse_file
from ...fx.params import (
    fx_overridden_params,
    fx_structural_params,
    fx_unsourced_reads,
)
from ...nodes.stage_bodies import mme_group_effect_frames
from ...nodes.user_frames import mme_clear_stash, mme_stash_pass, mme_unstash_pass
from .build_pass import mme_build_pass
from ..bake.bake_paths import mme_drop_pass_bake
from ..cleanup import remove_accessory_children_single
from ..inputs.controls_resolve import mme_apply_manual_controls
from ..effect_files import (
    mme_missing_files,
    mme_missing_text,
    mme_resolved_path,
    mme_stored_path,
)
from ..steps import run_steps
from ..frame_state import mme_frame_state
from ..manifest import (
    mme_build_decision,
    mme_build_inputs,
    mme_log_action,
    mme_pass_by_key,
    mme_pass_key,
    mme_record_build,
    mme_read_manifest,
    mme_shared_inputs,
    mme_sig,
)
from ..inputs.params import (
    mme_built_values,
    mme_param_signature,
    mme_param_values,
    mme_sync_params,
)
from ..progress import (
    mme_progress_begin,
    mme_progress_end,
    mme_progress_step,
    mme_progress_within,
)
from ..runtime import MmeRuntime
from ..inputs.variants import mme_build_variants
from ..visibility import (
    mme_capture_pass,
    mme_capture_visibility,
    mme_link_visibility,
    mme_restore_visibility,
)
from ..vs_eval import mme_self_tr_globals



# Builds a whole effect on a root: syncs parameters and controls, samples keyed variants, then reconciles every
# geometry draw without a render target with the pass objects in 'existing' (by logical pass key). A pass whose
# build signature is unchanged keeps its object, node tree and bake; a changed one is replaced alone; a draw that
# is gone loses its object. Without 'existing' (or with force) every pass is built.
# Passes that fail are skipped. The runtime's build_report lists reused, built, removed and failed passes.
# Returns the pass objects, the uncovered material subsets and the number of draws.
def mme_build_effect(*args, **kwargs):
    return run_steps(mme_build_effect_steps(*args, **kwargs))


# The same build as a generator: it yields (fraction, text) before each pass, between passes, where every pass is either its
# old self or its finished replacement, so a caller can report progress and stop cleanly.
# A replaced pass is removed only after its replacement was built; when the replacement fails the working pass stays and the
# failure is counted in the report.
# A pass that is replaced hands its wrapper tree to the replacement (mme_stash_pass), so the user's nodes in it stay.
# The stale and queued-rebuild marks are cleared after the built values are recorded: scene updates during the build
# compare against the old values and would mark the effect stale again.
def mme_build_effect_steps(scene, collection, settings, acc, root, x_path, fx_path, unit, controls, existing=None, force=False):
    from ..live_fx.render_policy import require_live_effect

    program = fx_parse_file(fx_path)
    require_live_effect(fx_path, program=program)
    _mme_runtimes.pop(root.name, None)
    mme_sync_params(root, program)
    values = mme_param_values(root, program)
    root["mme_controls"] = json.dumps(controls)
    mme_ensure_use_props(root, controls)
    variants, combos, highs = mme_build_variants(scene, root, types.SimpleNamespace(program=program), mme_self_tr_globals(program, root))
    for name, high in highs.items():
        if name in values:
            values[name] = [max(a, b) for a, b in zip(values[name], high)] + values[name][len(high):]
    runtime = MmeRuntime(fx_path, x_path, values)
    runtime.build_variants = (variants, combos)
    root[MME_RUNTIME_VALUES_PROP] = json.dumps(values)
    root["mme_fx"] = mme_stored_path(fx_path, bool(root.get("mme_fx_chosen")))
    root["mme_x"] = mme_stored_path(x_path)
    root["mme_unit"] = unit
    runtime.controls_runtime = {name for name, desc in mme_load_controls(root).items() if desc.get("kind") != "const"}
    if acc is not None:
        root["mme_acc_name"] = acc.name
        root["mme_tr"] = float(acc.keys[0].opacity) if acc.keys else 1.0
        root["mme_si"] = float(acc.keys[0].scale) if acc.keys else 1.0
    else:
        for name in ("mme_tr", "mme_si"):
            if name not in root:
                root[name] = 1.0
    for name, desc in controls.items():
        if desc.get("kind") == "prop" and desc["prop"] not in root:
            root[desc["prop"]] = 0.0
    depsgraph = bpy.context.evaluated_depsgraph_get()
    state = mme_frame_state(scene, depsgraph, root, runtime, unit)
    density = settings.mme_density
    backend = settings.mme_backend
    built_before = _mme_core["stats"]["built"]
    library_before = _mme_core["stats"]["library"]
    file_before = _mme_core["stats"]["file"]
    children = []
    report = {"reused": [], "built": [], "removed": 0, "failed": 0, "empty": 0, "kept": [], "errors": []}
    runtime.build_report = report
    existing = {} if existing is None else existing
    scene_controls = mme_load_controls(root)
    shared = mme_shared_inputs(runtime, root, settings, backend, unit, scene_controls, [variants, combos, highs])
    try:
        empties = json.loads(root.get("mme_empty_passes", "{}"))
    except (TypeError, ValueError):
        empties = {}
    empties_now = {}
    seen = {}
    produced = set()
    analysis_seconds = 0.0
    detail = bool(getattr(settings, "mme_log_detail", False))
    effect_started = time.time()
    base = short_name(root.get("mme_acc_name", acc.name if acc is not None else root.name), 24)
    emitted = [d for d in runtime.draws if d.target == "" and d.kind == "geometry"]
    owns = mme_progress_begin(bpy.context, "NineSync building %s" % base, len(emitted), accessory=True)
    try:
        for index, draw in enumerate(emitted):
            label = "%s_%s_%s" % (base, draw.technique.name or "tech", draw.fx_pass.name or str(draw.order))
            yield index / max(len(emitted), 1), "%s: %s" % (base, draw.fx_pass.name or label)
            if owns:
                mme_progress_step(index, draw.fx_pass.name or label)
            key = mme_pass_key(root, draw, seen)
            if draw.fx_pass.vs is None:
                log.info("effect pass %s uses fixed-function drawing; skipped", label)
                continue
            analysis_started = time.time()
            inputs, _reads = mme_build_inputs(shared, runtime, draw, root, scene_controls)
            sig = mme_sig(inputs)
            old = existing.get(key)
            action, reason, changes = mme_build_decision(old, sig, inputs, force)
            if action == "BUILD" and old is None and not force and empties.get(key) == sig:
                action, reason = "SKIP BUILD", "build signature unchanged; pass is known to draw nothing"
            analysis_seconds += time.time() - analysis_started
            if action == "SKIP BUILD":
                if old is not None:
                    children.append(old)
                    report["reused"].append(old)
                    produced.add(key)
                else:
                    empties_now[key] = sig
                    report["empty"] += 1
                mme_log_action(action, label, reason, old.get(MME_BACKEND_PROP, "") if old is not None else "", changes=changes, detail=detail)
                continue
            if getattr(runtime.program, "particle_buffer", None):
                yield index / len(emitted), "Precalculating particle buffer"
            own = mme_capture_pass(old) if old is not None else None
            started = time.time()
            if old is not None:
                mme_stash_pass(old)
            try:
                density_pass = None
                if (old is not None and not force and not old.get(MME_BAKED_PROP)
                        and old.get(MME_BACKEND_PROP) == "GEO"
                        and [name for name, _, _ in changes] == ["density"]):
                    build = mme_read_manifest(old)["build"]
                    prior = build["inputs"]["density"]
                    if mme_sig(dict(inputs, density=prior)) == build["sig"]:
                        density_pass = old
                obj = mme_build_pass(runtime, draw, state, root, collection, unit, density, label, backend, scene,
                                     pass_key=key, density_pass=density_pass)
            except Exception as error:
                if old is not None:
                    mme_unstash_pass(old)
                if old is None and not isinstance(error, FxError):
                    raise
                if isinstance(error, FxError):
                    log.warning("effect pass %s skipped: %s", label, error)
                else:
                    log.error("effect pass %s failed: %s\n%s", label, error, traceback.format_exc())
                mme_log_action("FAILED", label, str(error), backend)
                report["failed"] += 1
                report["errors"].append("%s: %s" % (label, error))
                if old is not None:
                    children.append(old)
                    produced.add(key)
                    report["kept"].append(old)
                    log.warning("effect pass %s: the previous build is kept", label)
                continue
            if old is not None:
                if obj is not None and obj.get(MME_BACKEND_PROP) == "GEO":
                    mme_unstash_pass(old)
                if obj == old:
                    mme_drop_pass_bake(old)
                    mme_record_build(old, key, sig, inputs, "GEO")
                    existing.pop(key, None)
                    children.append(old)
                    produced.add(key)
                    report["reused"].append(old)
                    mme_log_action("SKIP BUILD", label, "density updated in place", "GEO", changes=changes, detail=detail)
                    continue
                names = (old.name, old.data.name if old.data is not None else "")
                carried = (bool(getattr(old, MME_EDIT_OBJECT_PROP, False)), bool(getattr(old, MME_LIVE_OBJECT_PROP, False)))
                mme_drop_pass_bake(old)
                remove_accessory_children_single(old)
                existing.pop(key, None)
                if obj is not None:
                    try:
                        obj.name = names[0]
                        if names[1] and obj.data is not None:
                            obj.data.name = names[1]
                    except (RuntimeError, ReferenceError):
                        pass
                    setattr(obj, MME_EDIT_OBJECT_PROP, carried[0])
                    setattr(obj, MME_LIVE_OBJECT_PROP, carried[1])
            if obj is None:
                empties_now[key] = sig
                report["empty"] += 1
                mme_log_action("BUILD", label, "%s; draws nothing visible" % reason, backend, time.time() - started, changes, detail)
                continue
            # Show finished passes at their final scale between redraws.
            obj.scale = (ACCESSORY_UNIT * unit,) * 3
            mme_record_build(obj, key, sig, inputs, obj.get(MME_BACKEND_PROP, backend))
            children.append(obj)
            produced.add(key)
            report["built"].append((obj, own))
            mme_log_action("BUILD", label, reason, obj.get(MME_BACKEND_PROP, backend), time.time() - started, changes, detail)
        for key, old in list(existing.items()):
            if key not in produced:
                mme_stash_pass(old)
                mme_log_action("REMOVE", old.name, "draw is no longer planned or draws nothing", old.get(MME_BACKEND_PROP, ""))
                mme_drop_pass_bake(old)
                remove_accessory_children_single(old)
                report["removed"] += 1
        mme_group_effect_frames(runtime)
        if owns:
            mme_progress_within(1.0, "%d built, %d reused, %d failed" % (
                len(report["built"]), len(report["reused"]), report["failed"]), force=True)
    finally:
        runtime.subset_geometry = None
        runtime.build_digests = None
        if owns:
            mme_progress_end()
    root["mme_empty_passes"] = json.dumps(empties_now)
    root["mme_structural"] = json.dumps(fx_structural_params(runtime.program))
    root["mme_overrides"] = json.dumps(fx_overridden_params(runtime.program))
    root.update_tag()
    root[MME_PARAM_BUILT_PROP] = json.dumps(mme_param_signature(root))
    _mme_state["stale"].discard(root.name)
    _mme_state["rebuild"].discard(root.name)
    stats = dict(_mme_core["stats"])
    log.info(
        "shared node groups: %d built, %d appended from %s, %d reused from this file",
        stats["built"] - built_before,
        stats["library"] - library_before,
        MME_CORE_FILE,
        stats["file"] - file_before,
    )
    covered = {d.subset for d in runtime.draws}
    uncovered = [s for s in range(len(runtime.materials)) if s not in covered]
    offscreen = sorted({d.target for d in runtime.draws if d.target})
    buffer = getattr(runtime.program, "particle_buffer", None)
    fullscreen = [] if buffer else [d.label for d in runtime.draws if d.kind == "buffer"]
    skipped = [*(f"{label} (full-screen draw)" for label in fullscreen),
               *(f"{d.label} (fixed-function draw)" for d in emitted if d.fx_pass.vs is None),
               *report["errors"]]
    skipped = list(dict.fromkeys(skipped))
    if getattr(runtime.program, "particle_projection", None):
        skipped.append("Particle blur uses the current projection for both samples. Camera and object motion are omitted.")
    if offscreen and not buffer:
        log.info(
            "effect '%s': offscreen targets %s are emulated by drawing their source shading directly",
            os.path.basename(fx_path),
            offscreen,
        )
    root[MME_UNSUPPORTED_PROP] = json.dumps(skipped)
    unsourced = sorted({"%s: %s" % (d.label, name) for d, name, _ in fx_unsourced_reads(runtime.program, runtime.draws)})
    root[MME_UNSOURCED_PROP] = json.dumps(unsourced)
    if unsourced:
        log.warning(
            "effect '%s': %d pass input(s) come from MMD-only rendering (buffer passes or scene captures) and read as zero: %s",
            os.path.basename(fx_path),
            len(unsourced),
            unsourced,
        )
    if fullscreen:
        log.info(
            "effect '%s': skipped %d full-screen pass(es), which this add-on does not support: %s",
            os.path.basename(fx_path),
            len(fullscreen),
            fullscreen,
        )
    stage = {name: sum(t.get(name, 0.0) for t in runtime.timing.values()) for name in ("analysis", "alpha", "precull", "strips", "graph")}
    log.info(
        "[NineSync FX] effect %s: %d draw(s); build reused=%d rebuilt=%d removed=%d failed=%d empty=%d; elapsed=%.1fs (dependency analysis %.2fs, pass analysis %.2fs, alpha gates %.2fs, pre-cull %.2fs, strips %.2fs, graph/material %.2fs)",
        base,
        len(emitted),
        len(report["reused"]),
        len(report["built"]),
        report["removed"],
        report["failed"],
        report["empty"],
        time.time() - effect_started,
        analysis_seconds,
        stage["analysis"],
        stage["alpha"],
        stage["precull"],
        stage["strips"],
        stage["graph"],
    )
    _mme_runtimes[root.name] = runtime
    return children, uncovered, None, len(emitted)


# Rebuilds an existing effect in place from the values stored on its root. Only passes whose build signature changed
# are rebuilt (all of them with force); the others keep their objects, node trees, visibility, keys and bakes. Passes
# removed up front keep their Edit Particle Instances and live editing toggles, matched by pass key. Pass
# objects from before manifests existed are replaced once.
def mme_rebuild_effect(scene, root, force=False):
    _mme_state["stale"].discard(root.name)
    settings = scene.ninesync_fx
    collection = next((c for c in root.users_collection), None) or accessory_collection(scene, True)
    fx_path, x_path = mme_resolved_path(root.get("mme_fx", "")), mme_resolved_path(root.get("mme_x", ""))
    missing = mme_missing_files(root)
    if missing:
        log.warning("effect %s not rebuilt, a file is missing: %s", root.name, mme_missing_text(root, missing))
    if collection is None or not (os.path.isfile(fx_path) and os.path.isfile(x_path)):
        return 0
    unit = float(root.get("mme_unit", 1.0)) or 1.0
    passes = [c for c in root.children if c.get(MME_DRAW_PROP)]
    mme_link_visibility(root)
    captured = mme_capture_visibility(root)
    keyed = {} if force else mme_pass_by_key(root)
    toggles = {
        child.get(MME_PASS_KEY_PROP): (bool(getattr(child, MME_EDIT_OBJECT_PROP, False)), bool(getattr(child, MME_LIVE_OBJECT_PROP, False)))
        for child in passes if child not in keyed.values()
    }
    for child in passes:
        if child not in keyed.values():
            mme_stash_pass(child)
            mme_drop_pass_bake(child)
            remove_accessory_children_single(child)
    started = time.time()
    children, _uncovered, _tracks, total = mme_build_effect(
        scene, collection, settings, None, root, x_path, fx_path, unit, mme_apply_manual_controls(root, mme_load_controls_raw(root)), keyed, force
    )
    mme_clear_stash()
    report = getattr(_mme_runtimes.get(root.name), "build_report", {"built": [], "reused": []})
    for child, own in report["built"]:
        child.scale = (ACCESSORY_UNIT * unit,) * 3
        mme_restore_visibility([child], own or captured)
        flags = toggles.get(child.get(MME_PASS_KEY_PROP))
        if flags is not None:
            setattr(child, MME_EDIT_OBJECT_PROP, flags[0])
            setattr(child, MME_LIVE_OBJECT_PROP, flags[1])
    root.update_tag()
    log.info(
        "effect '%s' rebuilt in %.1fs: %d of %d pass(es) present, %d rebuilt, %d reused",
        root.name,
        time.time() - started,
        len(children),
        total,
        len(report["built"]),
        len(report["reused"]),
    )
    return len(children)


# A rebuild is needed only if a structural parameter changed and a pass that is pruned or on the Python
# backend reads it;
# Geometry Nodes passes pick up other changes through drivers.
def mme_rebuild_needed(root):
    current = mme_param_signature(root)
    built = mme_built_values(root)
    if current == built:
        return False
    changed = {k for k in set(current) | set(built) if current.get(k) != built.get(k)}
    for child in root.children:
        if not child.get(MME_DRAW_PROP):
            continue
        if not (child.get(MME_PRUNED_PROP) or child.get(MME_BACKEND_PROP, "PYTHON") == "PYTHON"):
            continue
        try:
            reads = set(json.loads(child.get("mme_vs_params", "null")) or current)
        except (TypeError, ValueError):
            reads = set(current)
        if changed & reads:
            return True
    root[MME_PARAM_BUILT_PROP] = json.dumps(current)
    return False


# Timer callback that runs the queued rebuilds after parameter edits settle.
def mme_run_rebuilds():
    names = list(_mme_state["rebuild"])
    _mme_state["rebuild"].clear()
    try:
        scene = bpy.context.scene
    except AttributeError:
        return None
    for name in names:
        root = bpy.data.objects.get(name)
        if root is None or not root.get("mme_fx"):
            continue
        try:
            if mme_rebuild_needed(root):
                mme_rebuild_effect(scene, root)
        except Exception as error:
            log.error("effect '%s' rebuild failed: %s\n%s", name, error, traceback.format_exc())
    redraw_all()
    return None
