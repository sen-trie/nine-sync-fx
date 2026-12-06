# Replicating known MME compositor effects in Blender 5.3

Research on `experiment/known-mme-adapter`, 2026-12-01. **Use one editable Scene Effect per recognized entrypoint or preset, and supply the same input images that the original pass consumed.** For DDLL this means the user’s lookup bitmap. For AutoLuminous4 it means the visible emitter contribution before blur. For SvDOF2 it means depth in the original focus convention. The generic converter can continue to supply geometry and materials for hybrid effects.

**Implemented on this branch.** Analyze and Apply create editable native stages for the 21 DDLL2.4 presets and the o_Tonemap v0.7 Default bitmap. The import dialog also sets up the AutoLuminous4 Full and Basic, SvDOF2 Standard and HQ, MultiEdge, and PostPointLight render-pass adaptations. Full includes an EXR afterglow bake.

## What changed in the Blender compositor

| Version | Change relevant to this branch | Consequence for a graph builder |
|---|---|---|
| 4.5 → 5.0 | The compositor tree became a node-group datablock. Group Output replaced the old Composite node. Several math and mix nodes share shader node types. Many former node properties moved to menu or value sockets. | Use a color interface socket on Group Output. Use `ShaderNodeMath` and `ShaderNodeMix` where supported. Inspect socket identifiers after setting the data type. File Output now has separate directory, filename and output items. |
| 5.0 → 5.3 | A scene can own an ordered stack of compositing effects. The default graph passes Group Input to Group Output. Each stage has independent preview and render flags. Render Layers can be used inside a group. | Read the previous stage from Group Input. Use an explicitly selected scene/view layer on Render Layers for depth, AOVs and masks. Reading its raw Image for the main color would discard earlier stages. |
| 5.3 evaluation | Interactive playback caching and a built-in Bloom asset are available. The viewport compositor exposes render-pass outputs with EEVEE. Cycles final rendering supplies passes even though its viewport compositor lacks those outputs. | Advertise preview and final-render capabilities separately. Frame caching accelerates playback. A temporal adapter still needs an addressable previous image and a reset policy. |

Sources: [Blender 5.0 compositor migration](https://developer.blender.org/docs/release_notes/5.0/migration/compositor_migration/), [5.3 compositor release notes](https://developer.blender.org/docs/release_notes/5.3/compositor/), [Scene Effects](https://docs.blender.org/manual/en/5.3/compositing/scene_effects.html), [Render Layers node and viewport limits](https://docs.blender.org/manual/en/5.3/compositing/types/input/scene/render_layers.html).

### Building a stage in the installed 5.3.0 API

The original adapter builder created a `CompositorNodeTree`, set `allow_usage_in_scene_compositor_effect`, added the Image interface sockets, and assigned the wrapper to `scene.compositor_effects.new(...).node_group`. Keep user controls and stable socket identifiers on that wrapper. Rebuild the inner graph when an implementation changes.

| Operation | Working node or API in build `02f0899d78e3` |
|---|---|
| Strength blend | Set `ShaderNodeMix.data_type = 'RGBA'`. Link `Factor_Float`, `A_Color`, `B_Color` and `Result_Color` by identifier. Multiple sockets share the displayed names Factor, A and B. |
| Glow, streaks, diffusion | Glare has Type, Threshold, Strength, Size and Quality inputs. Its Glare output isolates the contribution for additive mixing. Blur accepts a **two-component pixel size**. The Filter menu includes Sobel, Box Sharpen and Diamond Sharpen. |
| Lookup texture | Compositor Image node plus two Map UV nodes, Separate Color, Combine XYZ, Math and Mix. Map UV exposes interpolation and independent X/Y extension menus. Explicitly choose the image’s color space. |
| DOF and motion | Defocus has Image and Z inputs, with a scene, f-stop and Z-buffer mode. Vector Blur takes Image, Speed, Depth, Samples and Shutter. Inspect depth scale and vector orientation on a known motion before mapping controller values. |
| Mask | Material AOV Output in shader trees and matching Render Layers sockets, or Cryptomatte with the correct layer and material selection. Cycles integer IDs can drive ID Mask. Dilate/Erode grows or contracts the resulting coverage. |
| Export intermediate passes | On render image settings, select `media_type = 'MULTI_LAYER_IMAGE'` **before** `file_format = 'OPEN_EXR_MULTILAYER'`. Read every EXR part. The first part of our files contained only the composited image. |

## Render-pass experiment

Both engines rendered the same 256 × 160 scene at frame 2. It contained two equally emissive spheres, an opaque blocker over the tagged sphere, an animated metallic sphere, a transmissive surface, floor, light and a volume. One material wrote **EmitterRGB** as a Color AOV and **Weight** as a Value AOV. Cycles used 12 samples, EEVEE used 16, and pass alpha threshold was 0.5. We enabled the available pass switches on the view layer and engine settings, wrote 32-bit multipart EXRs, decoded the pixel planes, and inspected the contact sheet. This broad selection is for discovery. An adapter should enable only the passes its recipe reads. [Blender pass definitions](https://docs.blender.org/manual/en/latest/render/layers/passes.html)

| Passes tried | Observed result | Use in MME adapters |
|---|---|---|
| Combined, Depth, Mist, Normal, Position, Vector | Exported by both engines. Vector picked out the moving sphere. Depth and Mist produced visibly different gradients. | Use raw Depth for physical focus, Mist for a normalized distance blend, Position/Normal for spatial or edge effects. Transform normals into the source shader’s coordinate system. |
| UV, Object Index, Material Index | Exported by Cycles. These three were absent from the EEVEE EXR. The integer ID mask isolated the tagged surface with a hard boundary. | Use Cycles IDs for simple discrete selection. Use an AOV or Cryptomatte for EEVEE and for masks needing covered edges. |
| Cryptomatte Object, Material, Asset | Both engines exported 00–02 for each category at the tested depth. Cycles’ selected material matte had 13 gray levels on this fixture. Higher unused ranks were empty. | Use the Cryptomatte node and its matte output for identity-based selection. A color-producing MME subshader requires an additional value/color source. |
| Shader AOV Color and Value, plus Emission | Both engines exported both AOVs. Weight ranged from 0 to 0.75. Emission contained both bright spheres. EmitterRGB contained only the tagged one, cut out behind the blocker. Its Cycles red channel reached 2.0 in the float EXR. | Use a Color AOV for HDR emitter radiance. Use a Value AOV for coverage or a material parameter. Ordinary Emission alone cannot distinguish these equally bright materials. |
| Diffuse and glossy components; transmission | Cycles exported Direct, Indirect and Color for each family. EEVEE exported diffuse and glossy Direct/Color on this fixture. | Isolate contributions for diffusion and relighting. Direct lighting and reflectance have different meanings. Specify which the MME input expects. |
| Environment, Ambient Occlusion, shadow | Both exported Environment and AO. EEVEE exported Shadow and Transparent. Cycles exported Shadow Catcher, constant 1 here with no catcher assigned. EEVEE Transparent was zero on this fixture. | Use AO as a comparison input for HgSAO. ExcellentShadow and PostPointLight require the original receiver selection or light contribution. A globally available shadow socket is insufficient. |
| Volume and light groups | Cycles exported Volume Direct/Indirect, Scatter, Transmit and Majorant. Indirect was zero here. Assigning the key lamp to a Cycles light group produced a spatially varying `Combined_Key`. | A light group is a candidate producer for PostPointLight. Check its falloff and receiver behavior. Volume integrator passes need a comparison against sdPBR’s depth and scattering conventions. |
| Denoising, debug and Grease Pencil | Cycles exported denoising guides including motion, sample count and render time. EEVEE exported denoising depth, normal, roughness and albedos. Both advertised a Grease Pencil socket, but this scene had no GP objects and neither EXR contained a GP part. | Check a rendered plane for useful signal as well as checking RNA. Sample count, time and denoising guides are diagnostics unless a particular adapter consumes them. |

The files contain **48 Cycles and 31 EEVEE view-layer parts**, counting Combined, AOVs and individual Cryptomatte ranks, excluding the separate Composite part. In a second test a plane with alpha 0.35 sat at depth 4 in front of an opaque plane at depth 5. At alpha thresholds 0.1 and 0.5, Cycles’ central 18 × 18 region changed from uniform front depth/ID to median back depth/ID with some foreground samples. EEVEE with dithered material showed both depths and a median of 5 at both settings. For SvDOF2, capture a transparent edge explicitly and compare its depth target before tuning blur.

**Rendered node trials.** Thirteen Cycles graphs were rendered separately against a common baseline: selective AOV glow, brightness streaks, diffusion, mist fog, normal Sobel edges, integer material silhouette, expanded AOV mask, depth Defocus, chromatic dispersion, Vector Blur, antialiasing, box sharpening and Cryptomatte selection. All 13 changed pixels. The normal-edge image exposed mesh facets, and the Crypto/AOV images retained the foreground cutout. The screen diffusion trial produced a cyan highlight artifact in the HDR area. Clamp or normalize in the original effect’s intended color domain and check the highlighted pixels before adopting that mix. These trials exercise graph components; a named-effect comparison needs its original shader and matched inputs.

### Emitter and receiver inputs

Choose an **Emitter Material** in the AutoLuminous import dialog. The add-on creates a Color AOV and a writer in that material. The color and radiance fields set its contribution, and all visible objects using the chosen material contribute. Keep foreground blockers visible. Leaving the material blank lets a scene with a preexisting `NineSync_AL_Emitter` Color AOV reuse it. Render Layers supplies the emitter to the generated core. Group Input supplies the main image from the preceding stage.

MultiEdge can use a Value AOV when you choose an **Edge Material**. SvDOF2 enables Depth. PostPointLight binds the chosen point light's group in Cycles. In separate research setups, Cryptomatte can select receivers and a dedicated override render can supply custom material or light passes.

## DDLL2.4 worked example

All **21** installed presets use the same `ikClut.fx` bytes, but each preset supplies its own 1024 × 32 lookup bitmap. Treat a preset directory and map as part of its identity. For each input color in the original normalized display domain:

1. Clamp RGB to [0, 1]. Blue selects a location between 32 adjacent blue slices. Set `z = 31 B`, with slices `floor(z)` and `min(floor(z) + 1, 31)`.
2. For each slice `k`, sample the atlas at `u = (32 k + 31 R + 0.5) / 1024` and `v = 1 - (31 G + 0.5) / 32` in Blender UV coordinates. Use bilinear sampling. The half texel and flipped vertical convention matter.
3. Mix the samples by the fractional part of `z`, then mix the graded RGB with the incoming RGB by accessory Tr and carry the original alpha. For production, wrap the lookup with the proper transfer in both directions and handle premultiplied pixels explicitly.

**Direct MMD comparison.** The isolated MMD 9.32 instance displayed a seeded chart of 288 RGB swatches. Each original accessory was loaded at Tr 1 with previous presets hidden. Blender rendered the same chart with the graph above and its corresponding local bitmap. The numerical fixture used Non-Color images, Raw output and zero display dither to pass encoded values through unchanged. Every one of the **6,048 paired interior swatch samples** agreed within **1/255 in every RGB channel**. The worst preset’s mean absolute channel error was 0.042/255. An independent trilinear CPU sampler also agreed with every Blender preset within 1/255. This establishes the lookup and orientation on opaque full-strength swatches. HDR-to-display conversion, partial Tr, translucent edges, stack order and animated controllers still need end-to-end tests.

## How MMDX12 translates an effect

MMDX12 has two paths worth studying. Its compatibility renderer executes existing FX passes. Its native pack format asks an author to express an effect against a smaller screen/surface API. The latter is the closer model for an editable Blender adapter. We checked the upstream source at `7d809d53d907f4d01552e8ce2c74634d86ae9234`. [MME user guide](https://mmdx.codingbot.kr/en/docs/mme/) · [Native pack porting guide](https://mmdx.codingbot.kr/en/docs/shader-packs/porting-mme/)

| Compatibility renderer step | What NineSync can reuse conceptually |
|---|---|
| Parse the effect after preprocessing includes and macros. The intermediate representation records semantics, annotations, samplers, techniques, render states, shader entrypoints and scripts. | Start from the existing FX parser and classifier. For the selected technique, record what each pass reads, where it writes and which later pass samples that result. [Effect data model](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/src/asset/MmeEffect.h) |
| Generate per-pass shader wrappers, compile legacy HLSL through FXC to shader model 5, and reflect uniform layouts, textures and samplers. A runtime binder fills frame and effect semantics. | Translate the meaning of inputs into graph sockets, images, camera values and animated properties. Preserve sampler filtering, orientation, address mode and target precision. [Compiler](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/src/render/MmeCompiler.h) · [Semantic binder](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/src/render/MmeSemantics.h) |
| A CPU script interpreter issues target switches, clears, loop iterations, scene-input requests and buffer/geometry draws through a host interface. Its post host feeds the previous result into the current target and chains enabled effects through two RGBA8 targets. | Map ordered image operations to node links and stack order. Track intermediate downsampling and encoding explicitly. A control that fills the previous image, draws geometry or persists across frames needs its own producer. [Script VM](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/src/render/MmeScriptVM.h) · [Post host](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/src/render/PassMme.cpp) |
| Offscreen targets render matching models using ordered DefaultEffect rules and their selected sub-effects. The host can draw a model differently for an auxiliary target. | Use a material AOV for a value visible in the main view. Use a dedicated view layer or separate render when visibility, material evaluation or camera differs. An emitter hidden from the beauty pass can still have a different assignment in the original target. [Offscreen pass](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/src/render/PassMmeOffscreen.cpp) |

Native MMDX effect packs declare their stage, intermediate passes and optional history, and can consume depth, normal, motion and surface tags. This gives a practical Blender design: one parameterized recipe per known family, with an explicit list of pass producers. For a history effect, define frame advance, camera-cut reset, seeking and offline rendering before claiming animation parity. An EXR sequence plus a deterministic preprocessing step is a viable first experiment for TakenFrame, afterglow and eye adaptation. [Screen effect API](https://mmdx.codingbot.kr/en/docs/shader-packs/effects/) · [MME-to-pack semantic mapping](https://mmdx.codingbot.kr/en/docs/shader-packs/porting-mme/)

**Why MMD remains the visual reference.** MMDX12’s catalogue gives AutoLuminous4 a favorable grade on its pinned scene. In our earlier local MMDX12 3.4.0 lite fixture, the log reported an emitter-target draw but the displayed original FX scarcely changed the two patches. In the Nuke2 run a constant-buffer allocation failed and draws were skipped. The built-in material glow produced a visible halo in the same emitter fixture. Preserve the original MMD frame, the auxiliary target and the enabled/disabled result for every comparison. [Upstream compatibility table and test method](https://github.com/digital8150/MMDX12/blob/7d809d53d907f4d01552e8ce2c74634d86ae9234/docs/mme/compat_list.md)

## Remaining work for named adapters

1. **AutoLuminous4.** Full uses the source's 13-tap separable Gaussian at five scale levels, its per-band attenuation and additive weights. Basic uses the nine-sample prefilter, separable weighted spread and 15-tap blur. Blender approximates the mip footprint and uses the chosen material AOV for radiance. The MME target formats, optional glare and mask behavior, controller assignment and screen tone curve still need matched references. The offline Full bake applies the source's five-tap copy, decay and per-channel maximum at frame time. The earlier Nuke2 holdout still had peak error near 94/255 with a separate empirical fit.
2. **DDLL and o_Tonemap.** Test MMD controller animation, HDR input and translucency in real scenes. The installed stages blend in sRGB and preserve Blender alpha. In the earlier calibrated o_Tonemap Nuke2 replay at Tr 0.65, 478 of 589,824 pixels differed, mostly at translucent edges. The original o_Tonemap also supports accessory offsets and an opaque-output mode.
3. **SvDOF2, MultiEdge and PostPointLight.** SvDOF2 implements the asymmetric radius response around normalized focus using Blender Depth. The original transparent occluder selection, tap rejection and HQ passes still need parity tests. MultiEdge uses Sobel, depth and normals with optional material masking. Its original edge thresholds, growth and smoothing require matched buffers. Both PostPointLight variants use Cycles light-group radiance and Cycles visibility. Custom receiver assignments and the MME shadow variant's separate captures remain open.
4. **Remaining families.** Implement single-frame color and spatial effects first. For masks or G-buffers, bind the smallest producer set per engine. For sdSSR/SSGI, verify depth/normal coordinates, screen-edge behavior and roughness before matching filters. For reflections on a plane or fog using a light-space shadow map, a second view or light-space render is a dependency. For temporal families, test consecutive frames, repeated frames, reverse seeks and cuts. The inventory below identifies which variants share those costs.

**Acceptance for a named offer.** Compare original MMD off/on, Blender bypass/on, and the same pre-effect image through both pipelines where possible. Export float intermediate buffers and a display-referred comparison, then inspect a masked region, a transparent edge and a held-out scene. Report affected-pixel error, peak error and halo/edge profiles alongside the image. Test preview and final separately. Shared AOVs, view-layer toggles and edits to user materials need ownership tracking so rebuild, removal, undo and reopen preserve other effects’ inputs.

## Reproducing the local evidence

The research scripts, source captures and renders are under `D:/tmp/ninesync-adapter-evidence/blender53-pass-research` on the test workstation. The chart uses NumPy generator seed 53, 24 × 12 patches, with 8 × 8 Blender pixels per patch. The two engines used Blender 5.3.0 build `02f0899d78e3`. From that evidence folder, run Blender with `-b --factory-startup --python-exit-code 1 --python probe.py -- CYCLES`, then repeat with `BLENDER_EEVEE`. The same invocation accepts `cases.py` for the Cycles graphs, `alpha.py` for the threshold sweep and `lut.py` for the preset graph. `measure.py` reads all OpenEXR parts and independently evaluates the LUT. `compare_mmd.py` samples the saved MMD screenshots at positions established from the baseline. Local evidence files are external to the repository.

| Evidence folder | Files to open |
|---|---|
| `blender53-pass-research` | `pass-sheet.png`, `case-sheet.png`, `mmd-vs-lut.png`, `results.json`, `mmd-chart-metrics.json`, engine EXRs and raw screenshots |
| `compositor-parity` | `compositor-parity-report.txt`, `tonemap-parity-comparison.png`, `luminous-parity-comparison.png`, `svdof-parity-comparison.png` |
| `mmdx12-compare` | `mmdx12-emitter-fixture-comparison.png`, `mmdx12-fixture-luminous.log`, `mmdx12-native-luminous-live.log`, `autoluminous-nuke-comparison.png` |

## Installed compositor targets

The 2026-12-01 source survey covered 1,508 unpacked `.fx` files in MMD’s `UserFile/Effects`, including all 28 package folders in `Effects/BeamMan`. Paths below are relative to `Effects`. Selection used local includes, paired accessories, scene-color reads, render targets and pass consumers. Presets and bundled copies are grouped by implementation.

### First replication targets

| Local entrypoints | Behavior to reproduce | Test that exposes the difference |
|---|---|---|
| **AutoLuminous4** — `AutoLuminous4/AutoLuminous.fx` and `AutoLuminousBasic.fx` | Recover the visible emitter contribution, blur it at the original scales and mix it with scene color. Full has multiscale glare and an afterglow buffer. Basic has its own spread, blur and mix chain. Track `Options/LightSampling.fx` as an optional highlight input. | Render equally bright marked and unmarked patches, with a foreground blocker covering part of the emitter. Compare the untouched control, occluded emitter and halo falloff. Then compare a moving highlight and Nuke2 at frame 60. |
| **DDLL2.4** — `Luminance/*/ikClut.fx` (10 presets) and `RGB/*/ikClut.fx` (11) | A scene-color pass samples the selected preset’s lookup map. Resolve the map within the preset directory. | Reuse the o_Tonemap ramp and held-out swatches. Negative, Grayscale_X, AN_Cooling.Lrg and Tungsten provide distinct checks on lookup coordinates and blending. |
| **SvDOF2** — `SvDOF.fx`, `SvDOF_HQ.fx`, `ManualFocus.x` | Reproduce the captured depth, focus control and blur response separately for standard and HQ. | Put a transparent foreground edge in front of three focus planes, then move the focus through them. |
| **BeamMan MultiEdge** — `BeamMan/BeamMan2_2_Toon_MMM/Toon_MMM/MultiEdge_v_3_5_32_64_MMM/MultiEdge.fx`. Also `ToonDX/Toon/MultiEdge_v_0_2_5/MultiEdge.fx` | The BeamMan version uses depth, normals and a mask, then grows, blurs and mixes the edges. Capture each version independently. | Compare a silhouette, an internal crease, a flat color boundary and an excluded object. Check line width at two resolutions. |
| **BeamMan PostPointLight** — both `PostPointLight.fx` files under `BeamMan/BeamMan4_71_Mechanic_v6_3/Mechanic_v6_3/PostPointLight_v1.46` | Composite the light contribution from `PointLightRT`. The standard and shadow-enabled shaders differ. | Move the light past a blocker and compare falloff, shadowed pixels and overlap between two lights. |

AutoLuminous4 is one target family across several distributions. The main shader in SimpleMagic volumes 1–3 and Z_Particle is byte-identical to the standalone main shader. Volume 4 has a different main-shader digest and needs its own comparison. Those checks cover the entry file only. Resources, includes and presets also affect package identity.

### Additional targets outside sdPBR

| Local selection | Scope and evidence |
|---|---|
| `PowerShader v3.2` — `AutoLuminousP`, `LuminousP`, `SimpleLuminous`, `DiffusionP` | Four distinct highlight, spread or diffusion chains. Compare against each original before sharing a Blender graph. |
| `NCHLShader2/SoftLightA.fx` and `SoftLightB.fx` | Self-multiply and separable diffusion. Compare midtones and highlight spread on the same input. |
| `DropShadow_0_3/DropShadow.fx` and five sample variants | Dedicated shadow target, background texture and two-axis blur. Compare offset, softness and patterned backgrounds. |
| `msGradation ver.2.1` — `msGradation1`, `msGradation2`, `msGradation3` | Three controller-driven stages share a scene-color and depth compositor. Check depth range, reversal and strength. |
| `FunyaFunya_v004/FunyaFunya_Post.fx` | Scene-color distortion. Use a grid and straight silhouettes to track displacement over time. |
| `TakenFrame_v001/TakenFrame.fx` | Two backup frames and an update-time pass implement a frame hold. Compare motion across refresh boundaries and after a seek. |
| `NCHLShader2/HgSAO_v001/HgSAO.fx` | Normal/depth ambient obscurance with filtered mixing. Check contact shadows, creases and foreground edges. |
| `NCHLShader2/ExcellentShadow2/ExcellentShadow.fx` | Hybrid shadow target. Near/far shadow captures and a filtered screen-shadow map feed receiving materials. Compare receiver assignment and softness together. |
| `ikPolishShader Settings 170503/ikPolishShader_v018c` | Hybrid target. Isolate the reflection blur, specular combine and final antialias pass. The panel, point, sphere, spot and tube light effects and `SaveScreen` are related pass producers. |
| `Nuke2_64/Nuke2_64/Nuke2.fx` | Hybrid target. Add the final `Gaussian_X` and `Gaussian_Y` passes to the generic geometry result. Compare matched pre-blur images. The black Cycles smoke silhouette occurs upstream. |
| `SoftParticleEngine.fx` in SimpleMagic volumes 1–2 and Z_Particle | Depth-pass infrastructure for soft particle intersections. Validate using a consumer particle crossing a solid surface. The three installed entry files have different digests. |

### sdPBR 4.80

The 24 directories under `sdPBR480/posteffect` contain 69 paired `.x`/`.fx` selections. Each stem below identifies the accessory and its shader. The count includes presets, controls for comparing output, and a planar reflection receiver. It measures installed selections, not independent implementations.

| Directory | Installed selection stems | Replication scope |
|---|---|---|
| Accumulator | `sdAccumulator` | Accumulate a static image and reset on a camera cut. The source tracks camera and accumulation state. |
| Blur | `sdCCDSmear`, `sdCCDSmear_Horizontal`, `sdHashiri`, `sdHashiri_TwoSided`, `sdShiirare` | CCD smear, masked directional blur and radial sampling have distinct kernels. Hashiri reads an offscreen mask. |
| ChromaBlur | `sdChromaBlur` | Compare channel separation and blur against saturated edges. |
| ColorGrading | `sdColorGradingSDR`, `sdHistogram` | Apply the SDR grade downstream of tone mapping. Histogram is a display diagnostic. |
| CrossFilter | `sdCrossFilter`, `sdCrossFilterMono`, `sdCrossFilterTri` | Compare the number, direction, color and falloff of streaks from one bright point. |
| Diffusion | `sdDiffusion`, `sdDiffusionSkin`, `sdDiffusionStreak`, `sdDiffusionStreak1Sided`, `sdDiffusionStreakRadial`, `sdDiffusionStreakRadial1Sided`, `sdDiffusionTrail` | Reproduce each directional kernel. Skin uses a separate source and Trail carries history. |
| DoF | `sdCircularDoF`, `sdDoFAnamorphic`, `sdDoFAnamorphicChromatic`, `sdHexDoF`, `sdHexDoFChromatic`, `sdHexDoF_Omake_3bisi`, `sdHexDoF_Omake_3hole`, `sdHexDoF_Omake_apple`, `sdHexDoF_Omake_donut`, `sdHexDoF_Omake_goya`, `sdHexDoF_Omake_hex`, `sdHexDoF_Omake_nazo` | Match focus, depth response, chromatic variants and the seven shipped Omake aperture shapes. |
| ExpensiveLens | `sdExpensiveLens` | Controller-driven lens aberrations. Compare both the center and the corners. |
| EyeAdaptation | `sdEyeAdaptation`, `sdEyeAdaptation2` | Measure exposure over time after a cut from dark to bright. Version 2 computes a luminance histogram. |
| Fog | `sdFog`, `sdFogMie`, `sdFogVolumetric`, `sdFogVolumetricMie` | Depth, lighting and atmospheric scattering. Keep simple and volumetric references separate. |
| FXAA | `sdFXAA` | Luminance preparation and edge-aware antialiasing. Compare diagonal edges at native resolution. |
| GroundGlass | `sdGroundGlass` | Frosted glass driven by a glass selection and depth captures. |
| LensFlare | `sdLensFlareAnamorphic`, `sdLensFlareBoneAnamorphic`, `sdStreakAnamorphic` | Compare image streaks, source position and bone-controlled flares. |
| MosaicFragment | `sdMosaicCircular`, `sdMosaicOil`, `sdMosaicSand`, `sdMosaicSplat`, `sdMosaicSplatMono`, `sdMosaicVoronoi` | Masked fragment patterns. Oil explicitly stores history. Compare spatial patterns and moving masks. |
| Nebakkoi | `sdNebakkoi` | Offscreen selection, edge extraction and two-axis edge blur. |
| PlanarReflection | `sdPlanarReflection` | Hybrid mirror receiver. The shader draws the captured reflection onto geometry. |
| PostFractureSmoke | `sdPostFractureSmoke` | Composite smoke and light using the fracture effect’s output. |
| SSGI | `sdSSGI`, `sdSSGI2`, `sdSSGI3` | Screen-space indirect lighting and filtered auxiliary data. Version 3 also uses temporal passes. |
| SSR | `sdSSR`, `sdSSR2` | Screen-space reflections. Compare grazing angles, depth discontinuities and screen edges. |
| SSS | `sdSSSSS` | Selected-surface transport, separable blur and final mix. |
| TAA | `sdTAA` | Temporal accumulation. Check motion, newly revealed surfaces and camera cuts. |
| ToneMapper | `Hikakumode`, `sdGamutClipping`, `sdToneMapper`, `sdToneMapper_ACEScg`, `sdToneMapper_Hable2010`, `sdToneMapper_Hejl2015` | Compare curves and gamut handling on HDR values and saturated swatches. Hikakumode is a comparison mode. |
| UnsharpMask | `sdUnsharpMask` | Measure sharpening and overshoot at high-contrast edges. |
| VolumetricCloud | `sdTornado`, `sdVolumetricCloud`, `sdVolumetricCloudQ` | Cloud and tornado entrypoints with companion rendering shaders. Compare depth integration as well as the generated volume. |

Outside that directory, `sdPBR480/tool/sdEquirectanglar/sdEquirectangular.fx` assembles six captured faces into a panorama. `tool/sdScreenCaptor.fx` handles screen-texture transfer. The main `sdPBR.fx` also combines deferred lighting, screen-space directional occlusion and volumes. Those stages depend on their upstream renderer passes.

In BeamMan, grass, water particles, line/missile smoke, RingParticle and material mipmap generation also issue buffer draws. Their buffers feed simulation or object shading. Graze and the Z_Particle presets have similar internal passes. A buffer draw alone would incorrectly identify these as full-screen filters.

## Shipped compositor library

NineSync FX automatically registers the finished node groups as **NineSync MME Compositors** in Blender's Asset Browser.

### Earlier development workflow

These notes describe how the original stage implementations were reviewed.
- For DDLL2.4, select a preset's `ikClut.x` or `ikClut.fx` and use that preset directory as Package Root. For o_Tonemap v0.7, select `o_Tonemap.x` or `o_Tonemap.fx` in the original package directory. The stage packs the verified local map in the blend file. Set **Strength** to the accessory's Tr value. The color recipe assumes the default Blender linear Rec.709 working space and an sRGB reference.
- For **AutoLuminous4**, choose Full or Basic, pick the emitter material and set its color and radiance in the popup. For Full, use **Bake AutoLuminous Afterglow** on the applied stage, choose a cache folder and frame range, and click **Bake Afterglow**. The sequence starts empty, resets at camera markers, and supports repeated frames and reverse seeks. Keep the cache with the project and rebake after changing emitters, cameras, or resolution.
- For **SvDOF2**, choose Standard or HQ and set the focus distance in Blender scene units. For **MultiEdge**, choose a material to mask the detected edges or leave it blank for the whole view. The popup shows which Depth and Normal passes it will enable.
- For **PostPointLight**, switch the scene to Cycles and choose a point light in the popup. The stage adds an adjustable copy of its light-group radiance to the existing image.

EEVEE can preview these render-pass stages in rendered viewport shading with compositor processing enabled. Cycles supplies the passes in final renders. Rebuild preserves the bound Render Layers node. Remove releases generated material writers and light groups when the stage owns them. The built-in Depth and Normal pass settings are available to the rest of the scene.

Changing controls edits the native effect values immediately. A repeated apply returns the existing stage for the same adapter and source in the scene. **Disable** clears both preview and render toggles. **Rebuild Generated Core** replaces the inner generated graph after confirmation and keeps the outer group's controls, wiring and edits. A changed core interface or shared outer group requires user intervention. **Remove** detaches the selected stage and frees its groups when they have no other users.

### Recognition format

Schema 1 registry entries record the entrypoint, name, version, creator, evidence source, review status, role, features, adapter and raw file hashes. Lookup entries identify the local map through their `lookup` field. Files use exact, case-preserving, package-relative POSIX paths. Case-insensitive references are resolved to the actual inventory name. Ambiguous paths are rejected.

Each file digest is SHA-256 over its original bytes. For both the package and closure digests, serialize the array `[1, entrypoint, {relative-path: lowercase SHA-256}]` as JSON with sorted object keys, ASCII escaping and separators `,` and `:`, with no whitespace or trailing newline. Encode the JSON as ASCII and hash it with SHA-256. The package digest covers every regular file. The closure covers the selected shader, active transitive includes, selected paired .x and discovered direct resources or companions. A bare controller name can match a single package file in an options subfolder. Offscreen companion shaders and runtime model bindings are reported for inspection.

Exact registry matches require both the full package digest and the reviewed role and features. An edited source, renamed file, changed preset or extra file generally causes a different package digest. A missing file produces a diagnostic when the scanner can resolve a dependency or identify the registered entrypoint's original shader bytes. Family candidates use render structure only. The selected .x maps to its same-stem .fx, and a distinct shader in a multi-effect package has its own identity.

Scanning is local and read-only. It bounds package entries, individual files, aggregate bytes, source expansion and include nesting. Linked entries, absolute dependencies and escaping paths are rejected. Rejecting linked entries is a conservative choice for the prototype. The scanner expects the selected package directory to be stable during analysis.

### Specialized compositor repair validation

The 55 archived cases ran through Analyze and Apply in Blender 5.3.0 build `02f0899d78e3`. The o_Tonemap v0.7 opaque-input replay matched every native RGB and alpha byte. Apply returned a refusal for the other 54 cases. The RGBA report keeps their effect-fidelity metrics empty. The updated scanner replay covered all 407 downloaded and 330 installed compositor entries and retained all 29 exact installed matches.

For o_OpticalBlur v0.1, the original review bake sampled the upstream stage at its position in the stack. It models the gray clear color, the exponential 15-tap horizontal pass, the half-float intermediate, and the vertical pass that converts RGB back before blending with the captured input. `controls_at(frame)` returns accessory Si, X and Tr in that order. Keep the EXR cache with the blend file. The reviewed archive SHA-256 is `646f64c42367a3e96e725b0833a4cee7830ce6615c29e9111e96d9d66243fa39`.

On archived case 011, rendered alpha peaked at one 8-bit level of error. Mean RGB error was 0.414 levels across 56,320 opaque output pixels and 44.523 levels across 18,742 partially covered output pixels. Apply remains blocked pending an independent native capture that isolates the color target from MMD's PNG transparency export and exercises nondefault scale and overflow. Sun Flare Circle Bokeh 1 and Post Border Layer now report their scene inputs and the native captures still required for review.

### Archived validation

With Blender 5.3.0 build `02f0899d78e3`, renders from the installed branch matched 6,048 of 6,048 opaque DDLL swatches within 1/255 per RGB channel. The largest preset mean error was 0.041/255. o_Tonemap matched all RGB pixels on the opaque ramp and held-out chart at Tr 1, and stayed within 1/255 at Tr 0.65. On the opaque-input replay of Nuke2 at Tr 0.65, 203 of 589,824 pixels differed by more than 1/255, with a peak difference of 22/255. Independent tests covered partial alpha, HDR bypass, stack order, rebuilding, and rendering a packed map after its source file was removed.

Both AutoLuminous recipes left the equally bright unmarked control unchanged in Cycles and EEVEE final renders. The foreground blocker suppressed part of the emitter's halo. Render-pass tests cover generated material inputs, pass-enabled rebuilds, shared Cycles light groups, and removing the stages. Afterglow tests cover the fractional five-tap recurrence, decay, reverse seeking, camera-marker resets and reopening with the add-on disabled. The 32-script regression run passed with the original fixtures. The interactive run checked the Full stage, EEVEE viewport, rebuild, undo and redo.

### Cirno and Reisen render benchmark

The local Toho fixture contains the textured Cirno and Reisen PMX models with 98,164 faces total. It ran in Blender 5.3.0 at 768 × 576 on an RTX 4070 for EEVEE and a Ryzen 5 5600X for Cycles CPU. The EEVEE renders used 24 samples. Cycles used eight samples, denoising and eight render threads. Each row reports the median of five alternating on/off final renders after warm-up, with the same view-layer passes active in both states. PNG export is outside these timings.

| Stage | Engine | Bypassed | Enabled | Difference |
|---|---|---:|---:|---:|
| AutoLuminous Full | EEVEE | 264 ms | 302 ms | +38 ms |
| AutoLuminous Basic | EEVEE | 260 ms | 288 ms | +28 ms |
| Full with baked afterglow | EEVEE | 258 ms | 287 ms | +29 ms |
| SvDOF2 Standard | EEVEE | 249 ms | 274 ms | +25 ms |
| SvDOF2 HQ | EEVEE | 248 ms | 275 ms | +26 ms |
| MultiEdge | EEVEE | 248 ms | 269 ms | +20 ms |
| MultiEdge with material mask | EEVEE | 252 ms | 272 ms | +20 ms |
| PostPointLight | Cycles CPU | 2.832 s | 2.959 s | +127 ms |
| PostPointLight shadow entry | Cycles CPU | 2.960 s | 2.899 s | −61 ms |

The two point-light entries produced the same pixels on this fixture, and their timing differences varied across pairs. Baking four afterglow frames took 1.30 seconds including writes. Rendering the second frame again after seeking forward reproduced the same image. The local evidence is under `D:/tmp/ninesync-adapter-evidence/toho-adapters/final`, including the tuned before/after comparison sheet, afterglow close-up, and all timing samples in `benchmark.json`.

### Animated model-library renders

The animated matrix imported all 24 PMD and PMX files available under the local MMD Model directory. Four lineups contain 23 visible assets and 657,572 faces. The remaining file, `Dammy_Bone.pmd`, has no drawable faces. Twenty armatures showed pose changes between sampled frames after matching `FREE_mirror_mirror_tak_motion_v2.vmd` and `FREE_special_spell_mmd.vmd` to their joint names. All 23 visible assets received authored stage movement, including prop models. The directory's two other VMDs, `contact.vmd` and `ContactSpark.vmd`, hold frame-zero effect-control keys. They were imported on matching support rigs.

All 33 selectable effects produced a changed image in each of 19 render conditions. The first lineup was sampled at frames 12, 30 and 56 on cool and warm floors and a high-contrast checker set, plus one transparently rendered frame. The other lineups were sampled once per set, with the frame advanced for each set. MultiEdge 0.2.5 used a material mask and 3.5 used whole-view edges. Full afterglow added 24 samples across the four lineups, covering frames 13 and 17 after emitter shutoff, plus reverse-seek checks. The matrix contains 651 effect-on comparisons, 613 in EEVEE and 38 in Cycles. Both PostPointLight entries use Cycles.

The local evidence is in `D:/tmp/ninesync-adapter-evidence/animated-adapters`. Open `visual-index.md` for contact sheets and one moving-pose preview per tested effect. `moving-lineup.gif` shows 25 evenly spaced samples. The separate `authored-motion.blend` and GIF show a custom keyed arm and torso sequence on two characters alongside four characters using the library dances. `matrix.json` records the render engine, frame, background, bypass comparison, elapsed time and image path for each render. `render-timing-summary.json` summarizes those render-and-write times by effect. `models.json` records the imported assets and observed motion.

A separate MMD 9.32 holdout animated Cirno and Reisen with the two library dances and captured frames 12–17 on cool, warm, and checker backgrounds at 768 × 576. The MMD final-only halo and the Blender compositor's exact-kernel halo peaked at a two-code difference per channel. Mean absolute RGB error over pixels where either halo exceeded 2/255 ranged from 0.199 to 0.234 codes. The background changes the beauty composite while the isolated emitter stays the same. Both halos used the same captured emitter and the Blender graph bypassed the earlier fixed-shot color calibration. This measures the kernel on moving input. The independent full 3D scene has separate geometry, lighting, and color errors. The local `mmd-holdout` folder contains a four-panel contact sheet, an animated version, and all per-frame metrics.

The [node structure report](../node_structure/README.md) explains the costs of the sample chains, identifies shared structure, and links to machine-readable exports of every tested graph.

All 32 regression scripts passed in Blender 5.3.0. A separate five-script run with the installed DDLL, o_Tonemap, and AutoLuminous source packages also passed. The authored-motion scene, compact exact-kernel scene and optimized replay all reproduced their saved render pixels after reopening with factory settings.

### Six moving PMX characters in every effect render

A dedicated PMX-only test put Cirno, Reisen, Elise, Nefer, Rhinedottir, and Boney Egghead in the same shot. The two library dances drove all six rigs. Sampled vertices on every mesh stayed in frame and moved by an average of 4.8–9.8 pixels between the verification poses at 576 × 384.

Each of the 33 selectable effects ran independently at the same eight animation samples, frames 90–111, on the cool, warm, and checker backgrounds. The opposite mask setting for each MultiEdge release and the Full afterglow bake brought the matrix to 36 configurations and 864 effect-on renders. Both PostPointLight entries ran in Cycles, with EEVEE used for the remaining configurations. Every effect-on image differed from its same-frame bypass. The enabled-minus-bypass image also changed over the animation for all 108 configuration and background pairs. The afterglow test verified decaying peak intensity in the linear halo cache after emitter shutoff and exact frame reproduction after a backward seek on each background.

Open `index.html` or `pmx-index.md` in the local evidence folder at `D:/tmp/ninesync-adapter-evidence/pmx-compositors`. The gallery has a separate animated bypass and enabled comparison for each effect and configuration. The folder also contains the packed six-character Blender scene, the per-frame render report, and the mesh-motion measurements.

### Native MMD comparison on the six-character scene

MMD 9.32 with MME rendered the same six staged PMX characters and VMD tracks at 768 × 576. The Blender fixture used PMX bone-name mapping, per-model staging transforms, and an orthographic camera fitted from two native position passes. The camera fit had a median 0.0053-pixel projection residual on 22,051 native diagnostic pixels. Both renderers used the same three backdrop images. Materials, antialiasing and render-pass implementations still differed.

The comparison covered the 30 entries with native source packages, Full afterglow, both MultiEdge material masks, and two supplemental runs with adjusted native MultiEdge controller settings. Each configuration was measured on six frames, 90–95, on three backgrounds for 630 native and Blender render pairs. Afterglow used an eight-frame preroll. The synthetic Tonal fixture and the two generic NineSync effects have no original MME package.

The report measures the enabled images directly and also compares each enabled image minus its own bypass. The effect region is the union of pixels changed by more than two 8-bit levels by either effect. Subtracting the bypass removes the direct contribution of beauty differences. Those differences can still affect the passes the effect reads. An additional 198 comparisons feed the same MMD bypass pixels into Blender's 21 DDLL graphs and o_Tonemap to isolate their lookup math.

On identical inputs, o_Tonemap averaged 0.00049/255 in RGB error. The 21 DDLL presets averaged 0.016–0.161/255 per preset, and each preset kept more than 99.98% of pixels within one level per channel. For independent renders, mean RGB error in the effect region was 9.94–10.88/255 for SvDOF2, 8.39–9.36/255 for PostPointLight, 11.63/255 for Full, 29.07/255 for Basic, and 11.13/255 for afterglow. The Blender glow stage used Cirno’s ice material as its emitter. Both native MultiEdge packages changed fewer than 30 pixels on average at their controller defaults. With the native controller adjusted, whole-view effect error was 29.26–32.48/255. The 3.5 material mask had 0.878 average affected-pixel overlap by intersection over union. The 0.2.5 mask had 0.039 under the tested assignments.

The evidence is in `D:/tmp/ninesync-adapter-evidence/native-compositor-matrix`. Open `index.html` for the animated comparison with both bypasses, both enabled renders, and an error heatmap. `comparison-index.md` lists every clip and error measurement. `per-frame.json`, `summary.json`, and `shared-input-metrics.json` contain the numerical results.

### AutoLuminous emitter, filter, and blend diagnosis

Three six-character Touhou PMX lineups ran at 768 × 576 in MMD 9.32 and Blender EEVEE. The native and Blender fixtures used the same staged models and fixed poses on dark, near-white, and checker backgrounds. Test copies tagged a bright material per character with a native AutoLuminous specular-power flag and a matching Blender Color AOV writer. The original model files were left in place. Fifteen of the 18 character regions had a visible native emitter. The first material selections for Kanako, Tewi and Koakuma had little or no visible emission in the tested poses. The run captured 75 native reference and diagnostic images and 27 Blender bypass and enabled images.

**Basic.** On the same captured native emitter, the shipping kernel averaged 2.87–7.39 RGB levels of error in the affected region. The exact half-resolution kernel averaged 0.197–0.215 levels and peaked at five. It models the quantized intermediate writes and overexposure spill. The native isolated halo was identical between dark and near-white backdrops. Using that halo and the same native beauty, addition in display-encoded RGB averaged 1.28–2.18 levels of error, versus 2.79–16.08 when treating the captured halo values as linear radiance. This separates filter error from compositing error. The independent Blender AOV also supplies a constant tint per selected material, while the native emitter can vary across the texture.

**Full.** With the same measured input to the Gaussian filters, the shipping sum differed from the native isolated halo by 38.07–51.88 levels on the reconstructed HDR scale. Applying the native tone curve to the sum reduced that to 2.27–2.60 levels. Recreating the mip-selected input samples and smaller intermediate targets brought it to 1.98–2.07. The native HDR probes encoded one eighth of the stored signal for capture, so the small residual includes capture quantization. Raising the native Full accessory Y to 30 activated the beauty-highlight input on about 20,500 additional pixels on the dark backdrop and 424,700 on the near-white backdrop. This control affects both scene brightness and the signal entering the glow. A separate matched probe disabling overexposure spill changed 9,149–17,925 final pixels in the lifted bright setup.

**Graph organization.** An independent shared-band Full prototype exercised the advice in `docs/compositor/NineSync-specialized-converter.md`. In the equivalent diagnostic graphs, stored operational nodes dropped from 343 to 110. The unique horizontal and vertical filters and a wide-band definition are reused. The 120 shifted reads still execute logically. All six raw output EXR comparisons were identical at float32 precision. Median complete render time with CPU compositing was 323 ms for the expanded graph and 319 ms for the prototype across ten alternating timed pairs. The sample ranges overlap.

The local evidence is in `D:/tmp/ninesync-adapter-evidence/autoluminous-15`. The comparison folder contains the three lineup sheets, paired-kernel views, and a character contact sheet. `metrics.json` contains the per-character and per-condition results. The grouped diagnostic Blender file and its float-parity and timing results are in the same folder.

## Previous branch validation and attribution

The earlier test run with original fixtures passed 29 scripts with zero failures or skips. It verified strict recognition, default-off installation, idempotent apply, rebuild/undo/redo, bypass, removal and reopening native stages with the add-on disabled. The generic Nuke2 import produced 11 geometry passes. Those are historical regression results. The December research exercised the external render fixtures described above.

o_Tonemap v0.7 is by o_tamon, dated 2013-06-29. The reviewed original archive has SHA-256 `28c9a5d1fedb8fe5bfbfcb6d667c74eb27b276023d0a4c16d7c8dc1bb0549d48`. Its Japanese README permits use, modification and redistribution of the included effect and bitmaps and includes a liability disclaimer. The current implementation uses native controls and records identification metadata. The experiments read creator packages from the local installation. The o_Tonemap review applies only to that release. [Creator’s distribution page](https://okoneya.jp/mmd_files/#o_Tonemap)

Earlier catalogue leads outside the installed inventory include o_tamon’s o_Diffusion v0.5 and Soboro’s Diffusion7. Their listings identify highlight diffusion and image-mix behavior. Original packages and release terms for these two leads were not verified in that review. [o_Diffusion distribution](https://okoneya.jp/mmd_files/#o_Diffusion) · [Soboro’s catalogue](https://www.nicovideo.jp/watch/sm15369179)
