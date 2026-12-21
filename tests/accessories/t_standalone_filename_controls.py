"""A standalone accessory can read its own opacity by filename."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness_fx import bpy
from ninesync_fx.accessories.standalone_import import standalone_accessory, standalone_project
from ninesync_fx.fx.loader import fx_parse_file
from ninesync_fx.runtime.inputs.controls_resolve import (
    ACCESSORY_SOURCE_PROP, mme_apply_manual_controls, mme_resolve_controls, mme_manual_set,
)

with TemporaryDirectory() as folder:
    path = Path(folder) / "Stars.fx"
    path.write_text("""
float Tr : CONTROLOBJECT < string name="STARS.x"; string item="Tr"; >;
float Si : CONTROLOBJECT < string name="Stars1000.x"; string item="Si"; >;
""")
    program = fx_parse_file(str(path))
    acc = standalone_accessory(str(path.with_suffix(".x")), "x:Stars.x:2")
    root = bpy.data.objects.new("Stars.002", None)
    controls, _ = mme_resolve_controls(program, standalone_project(), SimpleNamespace(targets=[]), acc, root)
    assert controls["Tr"]["kind"] == "self" and controls["Tr"]["item"] == "Tr"
    assert controls["Si"]["kind"] == "const"
    root[ACCESSORY_SOURCE_PROP] = acc.path
    legacy = dict(controls["Tr"], kind="const", values=[0.0])
    assert mme_apply_manual_controls(root, {"Tr": legacy})["Tr"]["kind"] == "self"
    other = bpy.data.objects.new("Override", None)
    mme_manual_set(root, "Tr", other)
    assert mme_apply_manual_controls(root, {"Tr": legacy})["Tr"]["object"] == other.name
print("PASS standalone filename controls")
