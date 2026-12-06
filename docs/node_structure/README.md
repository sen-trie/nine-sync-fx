# Scene Effect node structures

The [index](index.json) lists the 23 editable single-image effects.

## Single-image Scene Effects

Each JSON starts at the Scene Effect wrapper and includes every nested group, its interface sockets, the nodes and their settings, and the socket-level links. Image nodes list their packed resources. The exports cover the implemented single-frame image entries in the [MMDX12 findings](../compositor/mmdx12-compositor-findings.md#disposition-by-upstream-rank).

| Effect | Compositor tree |
|---|---|
| Diffusion7 | [Diffusion.fx](soboro_diffusion.json) |
| o_DLAA | [o_DLAA.fx](otamon_dlaa.json) |
| ScreenTex | [ScreenTex.fx](harigane_screen_tex.json) |
| GaussianPlus | [PowerGaussian](power_gaussian.json), [MipGaussian](mip_gaussian.json) |
| o_OpticalBlur | [Editable tree](optical_blur.json) |
| o_disAlphaBlend | [o_disAlphaBlend.fx](otamon_dis_alpha_blend.json) |
| o_Tonemap | [o_Tonemap.fx](tonemap_lut.json) |
| o_Vignette | [Standard](otamon_vignette.json), [HQ](otamon_vignette_hq.json) |
| o_SelfOverlay | [Standard](otamon_selfoverlay.json), [Soft](otamon_selfoverlay_soft.json) |
| o_ShadowFrame | [Standard](otamon_shadowframe.json), [CC](otamon_shadowframe_cc.json) |
| o_RayleighFilter | [Afterglow](otamon_afterglow.json), [Yoyami](otamon_yoyami.json) |
| o_SurplusFilter | [Bleach-bypass](otamon_bleach_bypass.json), [LikeHDR](otamon_likehdr.json), [SimplePixelBlur](otamon_simple_pixel_blur.json), [PixelEdgeBlur](otamon_pixel_edge_blur.json), [ProcColor](otamon_process_color.json), [PaleProcColor](otamon_pale_process_color.json), [ProfileColor](otamon_profile_color.json) |
