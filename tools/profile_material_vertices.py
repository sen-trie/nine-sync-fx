"""Profile selected FX meshes in a disposable session using the viewport depsgraph.

Run in background on a copy with required material extensions enabled. The
benchmark changes transforms and modifier visibility in memory and never saves.
"""

from pathlib import Path
import sys
from time import perf_counter

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
import paths

addon = paths.prepare()
from ninesync_fx.runtime.live_fx import vertex_batch as batch


def measure(objects, mode, samples=20):
    times, modifier_times = [], []
    for i in range(samples + 5):
        start = perf_counter()
        for obj in objects:
            obj.location.z = i * 0.017
            obj.update_tag(refresh={"DATA"})
        bpy.context.view_layer.update()
        graph = bpy.context.evaluated_depsgraph_get()
        assert graph.mode == "VIEWPORT"
        elapsed = (perf_counter() - start) * 1000
        if i >= 5:
            times.append(elapsed)
            modifier_times.append([obj.evaluated_get(graph).modifiers[mod.name].execution_time * 1000
                                   for obj, mod in objects.items()])
    attrs = {}
    for obj in objects:
        mesh = obj.evaluated_get(graph).data
        for attr in mesh.attributes:
            if attr.name.startswith("nsfx_") and attr.data_type == "FLOAT_VECTOR":
                data = np.empty(len(attr.data) * 3, dtype="f")
                attr.data.foreach_get("vector", data)
                attrs[obj.name, attr.name] = data
            if attr.name.startswith("nsfx_") and attr.data_type == "FLOAT_COLOR":
                data = np.empty(len(attr.data) * 4, dtype="f")
                attr.data.foreach_get("color", data)
                attrs[obj.name, attr.name] = data
    print("PROFILE", mode, "median and p95 ms", np.percentile(times, [50, 95]),
          "modifier medians", np.median(modifier_times, axis=0), flush=True)
    return times, attrs


def run():
    assert bpy.app.background
    addon.register()
    objects = {obj: mod for obj in bpy.context.selected_objects if obj.type == "MESH"
               and (mod := batch.stage(obj))}
    assert objects
    times = {mode: [] for mode in ("disabled", "individual", "shared")}
    references = {}
    for mode in ("disabled", "individual", "shared", "shared", "individual",
                 "disabled", "shared", "disabled", "individual"):
        for obj, mod in objects.items():
            batch.material_fallback.resume(obj)
            batch.restore(mod)
            mod.show_viewport = mode != "disabled"
            if mode == "shared":
                assert batch.optimize(obj), obj.name
        values, attrs = measure(objects, mode)
        times[mode].extend(values)
        if mode == "disabled":
            assert not attrs
            continue
        reference = references.setdefault(mode, attrs)
        assert attrs and attrs.keys() == reference.keys()
        for key, data in attrs.items():
            np.testing.assert_array_equal(data, reference[key], err_msg=str(key))
    original = references["individual"]
    for (obj, name), data in references["shared"].items():
        if name.endswith("_normal"):
            # ToonDX TEXCOORD2 spans two original RGBA attributes.
            prefix = name.removesuffix("normal")
            a = original[obj, prefix + "v0"].reshape(-1, 4)
            b = original[obj, prefix + "v1"].reshape(-1, 4)
            expected = np.column_stack((a[:, 2:], b[:, 0]))
            active = np.any(expected != 0, axis=1)
            assert active.any()
            np.testing.assert_array_equal(data.reshape(-1, 3)[active], expected[active])
        else:
            np.testing.assert_array_equal(data, original[obj, name])
    for mode, values in times.items():
        print("TOTAL", mode, len(values), np.percentile(values, [50, 95]), flush=True)


if __name__ == "__main__":
    run()
