# Tests

The add-on ships without test scripts and fixtures. The tests kept here cover the release runner and supported live Middle conversions.

Run the headless suite with Blender 5.3 or newer.

```text
python tools/run_tests.py --blender <blender executable> [--fixtures DIR]
python tools/check_release.py
```

The runner reports missing external fixtures as skips. Use `--only` to run named checks. `tools/check_vendored.py` checks shared copies of vendored files against Core. `tools/build_middle_node_library.py` rebuilds the shipped Middle node helpers from Blender and preserves unrelated library groups.

## Live Middle checks

Run these scripts in Blender with `--factory-startup --offline-mode --python-exit-code 1`. Set `NINESYNC_FX` to this checkout and supply any asset paths printed by the script’s `--help` option after Blender’s `--` separator.

- `t_middle_import_setup.py` covers paired controller imports, shape-key bindings, and unsupported scene-effect import handling.
- `t_middle_converters.py`, `t_middle_pmx.py`, `t_middle_beamcharge.py`, `t_middle_instances.py`, `t_middle_vertex.py`, and `t_middle_undo.py` cover conversion and editing of existing meshes and materials.
- `t_middle_companions.py` checks companion effect selection and controller bindings.
- `t_middle_pass_graphs.py`, `t_middle_node_library.py`, and `t_wrapper_reuse.py` cover live accessory passes, shared node helpers, and reuse after edits.

## Fixtures

`tests/fixtures` contains the repository’s synthetic meshes, shaders, and textures. Third-party Thunder assets and PMM samples are supplied locally.

| Variable | Purpose |
| --- | --- |
| `NINESYNC_FX` | FX checkout. |
| `NINESYNC_CORE` | Core checkout for integration tests. |
| `NINESYNC_FIXTURES` | Fixture folder. Put third-party Thunder assets under `Thunder/` and the Core sample at `meiling.pmm`. |
| `NINESYNC_THUNDER_LV2` | Optional folder for the original Thunder level 2 assets. |
