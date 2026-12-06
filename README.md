# NineSync: FX Importer

Import MikuMikuDance `.x` accessories and apply supported MME `.fx` effects in Blender. Use it on its own or alongside [NineSync: PMM Bridge](https://github.com/sen-trie/nine-sync-core) to bring accessories and effects into a synced MMD project.

This repository is part of the [combined NineSync extension](https://github.com/sen-trie/nine-sync-release).

## Requirements

- Blender 5.3+

For syncing accessories with MMD models, use PMM Bridge with [mmd_tools](https://extensions.blender.org/add-ons/mmd-tools/).

## Installation

1. Download the FX Importer extension ZIP from [Releases](https://github.com/sen-trie/nine-sync-fx/releases).
2. In Blender, open **Edit > Preferences > Get Extensions**, select **Install from Disk**, and choose the ZIP.

## Getting started

1. Go to **File > Import > MMD Accessory (.x)** and select your file. If a matching `.fx` file is in the same folder, NineSync can use it automatically; you can also select an effect yourself.
2. In the **3D Viewport**, press **N** and open the **NineSync** tab to manage accessories, effects and baking.
3. When used with **PMM Bridge**, click **Sync Now** in PMM Bridge to import or update accessories along with the project.

## Shipped MME compositor assets

NineSync FX automatically registers **NineSync MME Compositors** in Blender's Asset Browser when the add-on is enabled. The **NineSync** catalog collects the `NS_` compositor assets. The groups are stored in `mme_core.blend`, where the **Compositor** workspace sits alongside **Shader Nodes** and **Geometry Nodes**. Assets tagged **Sample Playback** contain packed demonstration frames.

**Enable Compositor Groups** in the add-on preferences controls whether the bundled groups appear in Blender's asset editors. It's on by default. Blender remembers pinned Asset Shelf tabs separately. To hide a pinned **NineSync** tab, open the Compositor Asset Shelf's catalog menu and uncheck **NineSync** while the library is enabled.

For **AutoLuminous Basic** or **Full**, connect a Color AOV or a separate image of the objects that should glow to **Emitter**. Full also accepts an optional previous-frame halo at **History**.

In **PostBorder**, set a visible border and enable **Multiply**, **Subtract**, or **Add** to use **Blur Screen Blend** and **Blur Zoom**. Connect a **Foreground Mask** to protect foreground objects from the border. **Foreground Depth** can refine that mask when **Use Depth** is enabled.

## Inspecting an MME package

To inspect an unpacked MME package from a source checkout, run the following from the repository root with Python and NumPy. The command prints JSON with the shaders, planned passes, controller references, missing resources and inferred target types.

```sh
python -m tools.mme "/path/to/effect-folder"
```

Add `--probe` to evaluate a sample vertex and pixel for eligible accessory shaders. The [compatibility matrix](tests/corpus/COMPATIBILITY_MATRIX.md) lists the fixtures exercised in Blender and the [taxonomy](tests/corpus/MME_EFFECT_TAXONOMY.md) explains the predictions.

## Reporting issues

Report bugs and request features in the [NineSync release tracker](https://github.com/sen-trie/nine-sync-release/issues/new/choose), which covers both the combined extension and the standalone add-ons.

## License

GPL-3.0-or-later. See `LICENSE`.
