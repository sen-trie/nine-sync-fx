# Tests

The add-on ships without test scripts and fixtures. The tests kept here cover the release runner and supported live FX conversions.

Run the headless suite with Blender 5.3 or newer.

```text
python tools/run_tests.py --blender <blender executable> [--fixtures DIR]
python tools/check_release.py
```

The runner reports missing external fixtures as skips. Use `--only` to run named checks. `tools/check_vendored.py` checks shared copies of vendored files against Core.

## Live FX checks

Run these scripts in Blender with `--factory-startup --offline-mode --python-exit-code 1`. Set `NINESYNC_FX` to this checkout and supply any asset paths printed by the script’s `--help` option after Blender’s `--` separator.

- `t_live_fx_converters.py`, `t_live_fx_undo.py`, and `t_live_fx_node_library.py` cover conversion, undo and redo, and shared node groups with bundled fixtures.
- `t_live_fx_import_setup.py` covers paired controller imports, shape-key bindings, and rejection of unsupported scene effects.
- `t_live_fx_pmx.py` checks toon conversion on a supplied PMX model, and `t_live_fx_pass_graphs.py` checks accessory pass rebuilds and bakes.
- `t_live_fx_scene_lighting.py` checks toon bands, colored fill, alpha and the saved lighting switch with Blender 5.3 EEVEE. It requires a GPU that supports EEVEE.

## Fixtures

`tests/fixtures` contains the repository’s synthetic meshes, shaders, and textures. Third-party Thunder assets and PMM samples are supplied locally.

| Variable | Purpose |
| --- | --- |
| `NINESYNC_FX` | FX checkout. |
| `NINESYNC_CORE` | Core checkout for integration tests. |
| `NINESYNC_FIXTURES` | Fixture folder. Put third-party Thunder assets under `Thunder/` and the Core sample at `meiling.pmm`. |
| `NINESYNC_THUNDER_LV2` | Optional folder for the original Thunder level 2 assets. |
