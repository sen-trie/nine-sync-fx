"""Expose a paired effect's shape-key inputs on its accessory."""

from hashlib import sha256
from pathlib import Path

import bpy

from ...common.animation import iter_fcurves
from ...fx.errors import FxUnsupported
from ...fx.loader import fx_parse_file
from ...fx.semantics import fx_classify_global
from ...fx.types import fx_resolve_type
from .controllers import DriverSource, resolve


MORPH_CONTROLS = "ninesync_middle_morph_controls"
MORPH_MODEL = "ninesync_middle_morph_model"
_VARIABLE = "ninesync_morph"


def effect_shape_keys(scene, model, path):
    program = fx_parse_file(str(path))
    keys = {}
    for declaration in program.globals.values():
        ref = fx_classify_global(declaration, program)
        if (not ref or ref[0] != "control" or ref[1].lower() != "(self)" or not ref[2]
                or declaration.array or fx_resolve_type(declaration.type, program) != ("f", ())):
            continue
        try:
            _, (source,) = resolve(scene, model, ref[1], ref[2], 1, {}, 1.0)
        except FxUnsupported:
            continue
        if isinstance(source, DriverSource) and isinstance(source.id, bpy.types.Key):
            key = source.id.key_blocks.get(ref[2])
            if key and source.id.use_relative and key != source.id.reference_key:
                keys[key.name] = key
    return keys


def _driver(key):
    anim = key.id_data.animation_data
    return anim.drivers.find(key.path_from_id("value")) if anim else None


def _nla_actions(strips):
    for strip in strips:
        if strip.action:
            yield strip.action
        yield from _nla_actions(strip.strips)


def can_bind(key):
    if not key.id_data.is_editable or key.id_data.override_library or _driver(key):
        return False
    anim = key.id_data.animation_data
    if anim is None:
        return True
    path = key.path_from_id("value")
    actions = [anim.action]
    for track in anim.nla_tracks:
        actions.extend(_nla_actions(track.strips))
    return not any(curve.data_path == path for action in actions if action for curve in iter_fcurves(action))


def _property_name(accessory, name):
    label = f"Morph {name}"
    if len(label.encode("utf-8")) <= 63 and label not in accessory:
        return label
    return "Morph " + sha256(name.encode("utf-8")).hexdigest()[:24]


def bind_morphs(accessory, keys):
    """Drive unanimated shape keys from keyframeable accessory properties."""
    added = []
    try:
        for name, key in keys.items():
            if not can_bind(key):
                continue
            prop = _property_name(accessory, name)
            accessory[prop] = key.value
            added.append((key, prop, False))
            accessory.id_properties_ui(prop).update(min=key.slider_min, max=key.slider_max,
                                                    default=key.value, description=name)
            driver = key.driver_add("value").driver
            added[-1] = key, prop, True
            driver.type = "AVERAGE"
            var = driver.variables.new()
            var.name = _VARIABLE
            target = var.targets[0]
            target.id = accessory
            target.data_path = f'["{bpy.utils.escape_identifier(prop)}"]'
    except (TypeError, RuntimeError, ValueError):
        for key, prop, driven in reversed(added):
            if driven:
                key.driver_remove("value")
            del accessory[prop]
        raise


def save_morph_controls(model, accessory, path, keys):
    if keys:
        model[MORPH_CONTROLS] = dict(source=str(Path(path).resolve()), accessory=accessory,
                                     keys=[dict(owner=key.id_data, name=name) for name, key in keys.items()])
        accessory[MORPH_MODEL] = model
    elif MORPH_CONTROLS in model:
        del model[MORPH_CONTROLS]


def accessory_slider(key, scene):
    curve = _driver(key)
    if curve and curve.driver.type == "AVERAGE" and len(curve.driver.variables) == 1:
        var = curve.driver.variables[0]
        if var.name == _VARIABLE and var.type == "SINGLE_PROP":
            target = var.targets[0]
            owner = target.id
            if isinstance(owner, bpy.types.Object) and scene.objects.get(owner.name) == owner:
                try:
                    owner.path_resolve(target.data_path)
                except ValueError:
                    return None
                return owner, target.data_path
    return None
