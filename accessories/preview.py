"""Read-only PMM inspection and the matching post-confirmation settings."""
from pathlib import Path
from types import SimpleNamespace

from ..common.scene_utils import accessory_key
from ..fx.errors import FxUnsupported
from ..fx.loader import fx_parse_file
from ..fx.params import fx_unsourced_reads
from ..fx.particle_buffer import bind_particle_buffer
from ..fx.probe import probe_geometry
from ..fx.techniques import fx_plan_draws
from ..runtime.effect_files import mme_effect_lookup
from ..runtime.live_fx.render_policy import require_live_effect
from ..xfile.cache import X_EFFECT_MODES, parse_x_bytes
from .entries import refresh_accessories
from .files import find_accessory_file


def probe_effect(source, mesh):
    program = fx_parse_file(source)
    subsets = sum(max(1, len(m.materials)) for m in mesh.meshes)
    draws = fx_plan_draws(program, max(1, subsets))
    try:
        require_live_effect(source, program=program)
    except FxUnsupported as error:
        names = dict.fromkeys(d.label for d in draws)
        return False, [str(error), *("Skipped " + name for name in names)]
    if mesh.mode not in X_EFFECT_MODES or not any(len(m.faces) for m in mesh.meshes):
        return False, ["No drawable .x geometry"]
    program = bind_particle_buffer(program, draws)
    blocked = {id(d): name for d, name, _ in fx_unsourced_reads(program, draws)}
    warnings = []
    ready = False
    tested = set()
    for draw in draws:
        if draw.kind == "buffer":
            if not getattr(program, "particle_buffer", None):
                warnings.append(f"{draw.label} (full-screen)")
        elif draw.target:
            continue  # Intermediate geometry can supply other passes.
        elif draw.fx_pass.vs is None:
            warnings.append(f"{draw.label} (fixed function)")
        elif id(draw) in blocked:
            warnings.append(f"{draw.label} (missing input {blocked[id(draw)]})")
        elif draw.fx_pass not in tested:
            tested.add(draw.fx_pass)
            try:
                probe_geometry(program, [draw])
                ready = True
            except Exception as error:
                warnings.append(f"{draw.label} ({error})")
    if not ready and not warnings:
        warnings.append("No output geometry passes")
    return ready, list(dict.fromkeys(warnings))


def preview_project(scene, project, path):
    settings = scene.ninesync_fx
    lookup = SimpleNamespace(filepath=path, accessory_dir=settings.accessory_dir)
    entries = {e.key: e for e in settings.accessories if not e.standalone}
    for acc in project.accessories:
        key = accessory_key(acc)
        entry = entries.get(key)
        x = find_accessory_file(acc, lookup)
        issue = "Missing .x" if not x else "No keys" if not acc.keys else ""
        row = dict(key=key, issue=issue, effect="", ready=False, warnings=[])
        try:
            choice = mme_effect_lookup(acc, x or acc.path, lookup, entry, project)
            if choice.path or choice.source in {"emm-missing", "chosen"}:
                row["effect"] = Path(choice.path or choice.value).name
                if issue or not choice.path:
                    row["warnings"] = [issue or "Missing effect file"]
                else:
                    mesh = parse_x_bytes(Path(x).read_bytes())
                    row["ready"], row["warnings"] = probe_effect(choice.path, mesh)
                    if choice.subsets:
                        row["warnings"].append("Per-material assignments are skipped")
        except Exception as error:
            row["effect"] = row["effect"] or acc.name
            row["warnings"] = [str(error) or type(error).__name__]
        yield row


def apply_selection(scene, project, accessories, effects):
    settings = scene.ninesync_fx
    refresh_accessories(settings, project)
    if accessories:
        settings.sync_accessories = True
    for entry in settings.accessories:
        if not entry.standalone:
            entry.enabled = entry.key in accessories
            if entry.enabled:
                entry.effect_checked = True
                entry.use_effect = entry.key in effects
