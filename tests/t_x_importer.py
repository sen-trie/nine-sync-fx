import os, sys; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness_fx import *
import types

mesh_mod = sys.modules[pkg.__name__ + ".accessories.mesh"]
bundled_name = pkg.__name__ + ".x_importer_bundled"
from ninesync_fx.accessories.standalone_import import import_plain_accessory
from ninesync_fx.runtime.progress import mme_progress_begin, mme_progress_end
from ninesync_fx.common.state import _mme_state

for nested in (False, True):
    if nested:
        assert mme_progress_begin(bpy.context, "Outer import", 2)
    owner = _mme_state.get("progress")
    try:
        import_plain_accessory(bpy.context, os.path.join(FIX, "missing_file.x"), 1.0)
        raise AssertionError("A missing accessory must fail")
    except FileNotFoundError:
        assert _mme_state.get("progress") is owner
    finally:
        if nested:
            mme_progress_end()

real_names = mesh_mod.loaded_addon_names
calls = []

def fake_module(name, label):
    module = types.ModuleType(name)
    def import_x(context, filepath, **options):
        calls.append((label, filepath, options))
        return {"FINISHED"}
    module.import_x = import_x
    sys.modules[name] = module
    return module

def drop(*names):
    for name in names:
        sys.modules.pop(name, None)

addon_key = "bl_ext.fake_repo.io_directx_x"
mesh_mod.loaded_addon_names = lambda modules: []
assert mesh_mod.x_importer_function() is None
assert mesh_mod.x_importer_operator() is None and not mesh_mod.x_importer_available()

fake_module(addon_key + ".importer", "addon")
sys.modules[addon_key] = types.ModuleType(addon_key)
mesh_mod.loaded_addon_names = lambda modules: [addon_key]
fn = mesh_mod.x_importer_function()
calls.clear()
if fn is not None:
    fn(bpy.context, filepath="x")
assert [c[0] for c in calls] == ["addon"]

fake_module(bundled_name, "bundled")
fn = mesh_mod.x_importer_function()
calls.clear()
if fn is not None:
    fn(bpy.context, filepath="x")
assert [c[0] for c in calls] == ["bundled"]
assert mesh_mod.x_importer_available()

target = os.path.join(FIX, "Synth", "synth.x")
calls.clear()
mesh_mod.import_x_with_addon(target)
label, path, options = calls[0]
assert label == "bundled" and path == target
assert {"use_import_collection", "import_animation", "use_apply_transform", "global_scale"} <= options.keys()

drop(bundled_name)
calls.clear()
mesh_mod.import_x_with_addon(target)
assert [c[0] for c in calls] == ["addon"]

def boom(context, filepath, **options):
    bpy.data.objects.new("half", None)
    bpy.data.collections.new("half_col")
    raise ValueError("bad file")
sys.modules[addon_key + ".importer"].import_x = boom
objects_before = len(bpy.data.objects); collections_before = len(bpy.data.collections)
try:
    mesh_mod.import_x_with_addon(target)
except RuntimeError as error:
    assert "bad file" in str(error)
else:
    raise AssertionError("Importer errors must surface as RuntimeError")
assert (len(bpy.data.objects), len(bpy.data.collections)) == (objects_before, collections_before)

drop(addon_key, addon_key + ".importer")
mesh_mod.loaded_addon_names = real_names
assert mesh_mod.x_importer_function() is None and mesh_mod.x_importer_operator() is None
