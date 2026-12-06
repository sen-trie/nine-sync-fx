# NineSync FX · Specialized converter

## Archived implementation

The original builder produced the grouped Full and Basic graphs. Full uses 100 stored core nodes, with 13 at the top level and six processing groups in the main chain. Its four-node Scene Effect wrapper binds the named emitter AOV and preserves the incoming stack image. The same core supplies the afterglow bake and applies the history image. Both glow recipes retain their original logical sample counts. Full guards vector Power for signed RGB on the GPU and preserves odd-integer exponents.

The implemented Full overview and its wide-band definition were inspected in the Blender 5.3 node editor after Blender drew the sockets. The overview shows the five-band halo chain and all local emitter wires without crossings. Inside the wide band, spacing flows forward to both Gaussian passes and the original alpha runs beneath the RGB path into Set Alpha. Some secondary control wires still cross in the nested view.

DDLL uses 27 stored core nodes and a four-node wrapper with the packed atlas. Each preset keeps its own atlas and Strength while sharing one DDLL definition. o_Tonemap uses the same straight-alpha and sRGB conversion recipe with its three channel-curve lookups. MultiEdge and PostPointLight share a definition within each family, and both SvDOF qualities share their depth-to-radius group. Rebuilding a common core refreshes the generated wrappers that use it and retains their individual input connections.

The study grouped saved replay and exact-kernel scenes. It preserved the four quantized writes and highlight spill, kept each Map UV attached to its original intermediate, and retained all 18 replay images. The 17 response intervals share one definition. [Node graph records](../node_structure/README.md)

Blender 5.3 full-precision comparisons against the previous adapter graphs matched exactly with both CPU and GPU compositor settings. The run compared Full Image and Halo on six fixtures through 1920 × 1080, including a wholly negative emitter, Basic on three fixtures, DDLL at strengths 0, 0.5 and 1, and o_Tonemap at partial strength. The installed-package test exercised all 21 DDLL presets and the original o_Tonemap and AutoLuminous packages. A separate test applied all 21 DDLL presets together, checked the packed bytes against their registry hashes, and rebuilt the shared core with all 21 wrappers still connected.

The grouped optimized replay and all three exact-kernel study variants matched their source renders at float32 precision. Grouping the original replay changed 215 float channel values by at most 0.0000000596, with identical 8-bit output.

## Coverage

The supplied index lists 33 selectable entries, including 21 DDLL presets, and four indexed AutoLuminous study files. The archive contains 17 structure exports with 36 graph records. I inspected every supplied structure. Entries can point to the same export. The per-entry table below identifies which implementation had a new Blender comparison.

The Full tests use a reconstructed compositor core. The DDLL tests use a synthetic atlas. Original preset textures, native MMD shot comparisons and GPU output remain unverified in this pass. The public experiment/known-mme-adapter checkout at 50d8cd8 exposes the earlier Tonal/Bloom implementation. The supplied JSON records describe the later effects reviewed here.

## Editable graph

Use the five AutoLuminous bands as the editable boundary. Open AutoLuminous-Full.blend, frame the nodes with Home, select AutoLuminous Full, press Tab, then Home. Follow the halo across the top row. Each band's emitter comes in locally from below. Open Band 2 to edit the definition shared by all four wider bands. The example scene feeds its beauty into both inputs for convenience. In the add-on, keep the incoming Scene Effect image and bind Emitter to the actual AOV.

| Unit | Expanded baseline | Prototype | What the count measures |
|---|---:|---:|---|
| Full core | 348 | 125 | All stored nodes in the core and each reachable definition once, including local Group Input nodes |
| Full core when first opened | 348 | 15 | Visible nodes. Six processing nodes form the main chain |
| Full with existing four-node wrapper | 352 | 129 | Projected integration total. The prototype tests the core independently |
| Wide Gaussian translated reads | 120 | 120 | Logical shifted reads across ten passes |
| DDLL core | 30 | 28 | Conservative tested variant. Including its wrapper gives 33 → 31 |

For Full, a band exposes its footprint, spacing multiplier, exponent, and contribution. Four instances share one wide-band definition. The base band skips prefilter and attenuation. A horizontal and a vertical Gaussian definition reuse an axis-specific weighted tap group. Center weight, signed tap order, bilinear interpolation, Extend, band-add order, raw Halo, history Lighten, and incoming image coverage are all retained. Multiplication by the power-of-two band spacing moves ahead of the tap index. The four attenuation blocks each used Separate + three Power + three Minimum + Combine. The replacement uses Vector Power with a broadcast exponent, Vector Minimum, separate alpha, and Set Alpha. This removes four expanded operations per wide band. The local offset calculation trades some shared scalar offsets for shorter connections. There is no render-time benchmark establishing a speedup.

[Editable Full prototype](https://chatgpt.com/library?file_id=libfile_ae80586a4524819196163b4c0b38bcbf&account_id=374703ce-d7da-448c-a286-c3405ad1d03e) · [Blender editor overview](https://chatgpt.com/library?file_id=libfile_36755afbc0fc819196a63c040e1af506&account_id=374703ce-d7da-448c-a286-c3405ad1d03e)

## Blender 5.3 tests

- **Full.** I reconstructed the reference core from exported socket identifiers, links, node settings and defaults. I compared scene-linear 32-bit RGBA EXRs from the CPU compositor, full precision, for both Image and Halo. Six image sizes were 71×53, 39×31, 61×47, 25×33, 321×241, and 1920×1080. Strengths were 0.7, 1, 0.45, 0, 0.8, and 1 respectively. Fixtures included independent emitter/history inputs, random color and alpha, zero coverage, a corner highlight, HDR values and a signed-input case. All twelve comparisons had zero differing channel values. This verifies these fixtures against the exported core. The native MMD frames, creator textures, animated AOV bindings, GPU compositor and baked history sequence were outside that comparison.

- **DDLL.** Random 1024×32 atlas, finite scene-linear input with out-of-range values, transparent/partial coverage, a ramp and endpoints. Strength 0, 0.5 and 1. Remove n13's cap on the second slice, retaining the original multiply-add evaluation order. At blue slice 31 the interpolation fraction is zero. Replace n22/n23 with Set Alpha in Replace mode and take alpha from n4. All three EXRs matched. Computing the second UV as the first UV plus (1/32,0,0) removes two additional nodes, but changed 18 channel values at full strength, maximum 0.00003773. Keep the conservative variant in the matching path.

- **Spatial alternatives.** I tried Blender Convolve with a one-row kernel that distributes every fractional tap weight over adjacent integer texels. On the 65×47 fixture at pitch 1, maximum RGB difference was 0.864 in the interior and 1.294 across the image. Pairing adjacent weights into one bilinear Translate also differed, with maximum RGB difference 0.298 across the image at pitch 1. These are specific failed substitutions. Their errors alone do not identify the cause or establish a limit on future implementations. Keep image-domain placement, resampling, borders and alpha explicit in any follow-up.

- **Visual inspection.** I opened the editable scene in the actual Blender 5.3 node editor, inspected the overview and nested groups, moved the alpha path and ordered local inputs to eliminate visible crossovers. The screenshots in the evidence archive are editor captures. The final overview has no visible wire crossings at the captured settings. Large-corpus layout metrics below are structural diagnostics, not pixel-level crossing counts.

## Shared operations by family

| Family | Verified common structure and recommended boundary |
|---|---|
| Full / afterglow | Their entire exported g1 records compare equal. Share the Full core directly. Keep frame-range validation, history image and timeline binding in the afterglow wrapper. The raw halo comes before history |
| Basic | Four 15-tap wide passes use two different reducers. Build Weighted Max X/Y for spread and Weighted Sum X/Y for Gaussian. Keep the already factored prefilter. Its 60 Translate nodes comprise 56 wide-pass reads and four prefilter translates. The weighted maximum prevents using a linear convolution for the spread |
| DDLL ×21 / o_Tonemap | Pass the preset atlas from a wrapper Image node into one DDLL group. Share the straight-alpha and sRGB transfer helpers where their order agrees. DDLL uses two blue slices and an atlas Y inversion. Tonemap makes three independent channel-curve reads. Preserve DDLL's encoded-space Strength and exact zero-strength bypass |
| MultiEdge / material mask | The exported g1 records compare equal, including links and defaults. Share the core. Only the wrapper needs the optional material mask binding. Expose edge width/threshold controls already supported by the recipe |
| PostPointLight / Shadow | Exported cores differ only in graph name. Reuse one additive core; retain the actual scene/view-layer/light-group binding per instance |
| SvDOF Standard / HQ | Same core topology. The exported Defocus blur_max values are 12 and 24. Share the signed depth-to-radius arithmetic. Keep quality-specific node properties on separate definitions if Blender does not expose them as inputs |
| Tonal / Bloom | Small cores already use native operations. Their wrappers maintain incoming-image stack semantics. Preserve the upstream beauty when stacking effects |
| Replay / exact-kernel studies | Group UV coordinate generation separately from sampling an intermediate. Keep all four quantized writes and preserve highlight spill. Cache a Map UV result only when both image and coordinates, sampling modes and domain match. The 18 replay images encode a fixed shot. Extract the per-interval response as a reusable definition; select fewer lookups only after verifying per-channel interval selection. Replacing all 18 with a global RGB curve would discard spatially varying calibration |

The compact 275-node study JSON referenced by the supplied README is absent from the archive. The included study-exact-kernel-optimized.json reports 507 operational nodes and still has the inactive stage. The 275 count and native frame comparisons are prior project evidence, not independent measurements from this pass.

## Layout and image sampling

Keep the main image chain horizontal. Place the emitter, mask, pass or history reader beside its receiving group and expose only the sockets used there. In the Full group the five bands share an accumulator lane. Inside a wide band, route original alpha below the RGB Power/Minimum nodes and join it at Set Alpha. Validate the resulting curves after Blender has drawn the sockets.

Blender 5.3 accepted Convolve and Vector Math in compositor trees. The Repeat Input node that worked in the shader and geometry trees could not be instantiated in the compositor test. Preserve image domain, interpolation, border handling and alpha when evaluating a spatial replacement. [Blender image kernels](https://docs.blender.org/manual/en/5.3/compositing/image_kernels.html) · [Compositor domains](https://docs.blender.org/manual/en/5.3/compositing/compositor_system.html)

## Per-entry coverage

| Selectable effect | Version | Export | New verification |
|---|---|---|---|
| Synthetic Tonal | 1 | tonal.json | Structure reviewed |
| o_Tonemap | 0.7 | tonemap_lut.json | Structure reviewed |
| DDLL Alt_Process | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL AN_DOT5.Lrg | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Clarity | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Grayscale_X | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Lift_Shadow | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Low_Curve | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Matte | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Moody_Creator | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Negative | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Strong_Curve | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL AN_Cooling.Lrg | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL AN_Warming.Lrg | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Cinematic | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Corrupted | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL DD_Color | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL DD_Color_0X611B | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL DD_Optics | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL FTC | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Japan | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Sera | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| DDLL Tungsten | 2.4 | ddll.json | Shared core tested with synthetic atlas |
| AutoLuminous Full | 4 | luminous_full.json | Image and Halo compared on six fixtures |
| AutoLuminous Basic | 4 | luminous_basic.json | Structure reviewed |
| SvDOF | 2 | svdof.json | Structure reviewed |
| SvDOF HQ | 2 | svdof_hq.json | Structure reviewed |
| MultiEdge | 3.5 | multiedge.json | Structure reviewed |
| MultiEdge | 0.2.5 | multiedge.json | Structure reviewed |
| PostPointLight | 1.46 | point_light.json | Structure reviewed |
| PostPointLight (shadow) | 1.46 | point_light_shadow.json | Structure reviewed |
| NineSync Tonal |  | tonal.json | Structure reviewed |
| NineSync Bloom |  | bloom.json | Structure reviewed |

## Variants and studies

afterglow.json and multiedge_masked.json were also inspected. Their core records match luminous_full.json and multiedge.json respectively. The history-file and mask bindings were reviewed structurally.

- AutoLuminous4-Basic-Toho-exact-kernel.blend → study-exact-kernel.json · structure reviewed
- AutoLuminous4-Basic-Toho-exact-kernel-optimized.blend → study-exact-kernel-optimized.json · structure reviewed
- AutoLuminous4-Basic-Toho-replay.blend → study-replay.json · structure reviewed
- AutoLuminous4-Basic-Toho-replay-optimized.blend → study-replay-optimized.json · structure reviewed

The verification archive includes the compositor test scripts and logs. Run full.py for Full, ddll_strict.py for the conservative DDLL change and ddll.py for the more aggressive UV shortcut. [Verification archive](https://chatgpt.com/library?file_id=libfile_c70e28acc8d4819195f7f3004cbb6c75&account_id=374703ce-d7da-448c-a286-c3405ad1d03e)
