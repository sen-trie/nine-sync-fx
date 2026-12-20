from ..common.constants import MME_TR_UNIFORM, MME_UNIFORM_PREFIX
from ..fx.annotations import fx_annotation
from ..fx.errors import FxUnsupported
from ..fx.textures import fx_find_file
from ..fx.semantics import (
    fx_sampler_texture_global,
    FX_ACCESSORY_TR,
    fx_classify_global,
    fx_source_is_runtime,
    fx_value_from_list,
)
from ..fx.types import (
    FxValue,
    fx_is_numeric,
    fx_resolve_type,
)
from .images import mme_node_sample
from .names import (
    mme_prop_name,
    mme_varying_name,
)


# Environment for pixel shaders. Per-frame scene values become object uniforms, which the drivers keep up to
# date; constants are baked in.
class MmeNodeEnv:
    def __init__(self, program, state, textures, controls_runtime):
        self.program = program
        self.state = state
        self.textures = textures
        self.controls_runtime = controls_runtime
        self.uniforms = {}
        self.rt_lookup = None

    # Values that change over time become attributes named by mme_prop_name (recorded in 'uniforms'); controls
    # that are not animated are treated as constants.
    def global_value(self, ex, g):
        source = fx_classify_global(g, self.program)
        if source is None:
            return None
        t = fx_resolve_type(g.type, self.program)
        if not fx_is_numeric(t):
            return None
        if source == ("material", "DIFFUSE"):
            comps = list(self.state.material["diffuse"])
            self.uniforms[MME_TR_UNIFORM] = (FX_ACCESSORY_TR, 0)
            opacity = ex.B.attribute(MME_TR_UNIFORM, "OBJECT")
            comps[3] = ex.B.mul(comps[3], opacity)
            return ex.convert(FxValue(("f", (4,)), comps), t)
        values = self.state.values(source, g)
        runtime = fx_source_is_runtime(source)
        if source[0] == "control" and g.name not in self.controls_runtime:
            runtime = False
        if not runtime:
            return fx_value_from_list(ex, values, t)
        comps = []
        for index in range(len(values)):
            prop = mme_prop_name(MME_UNIFORM_PREFIX, g.name, index)
            self.uniforms[prop] = (g.name, index)
            comps.append(ex.B.attribute(prop, "OBJECT"))
        dims = (4, 4) if len(comps) == 16 else (() if len(comps) == 1 else (len(comps),))
        return ex.convert(FxValue(("f", dims), comps), t)

    def sample(self, ex, info, u, v, lod):
        texture = fx_sampler_texture_global(self.program, info)
        if texture and texture.semantic == "ANIMATEDTEXTURE":
            return self.animated_sample(ex, info, texture, u, v, lod)
        return mme_node_sample(self, ex, info, u, v)

    def animated_sample(self, ex, info, texture, u, v, lod):
        from ..runtime.live_fx.animated_texture import frame_atlas, timed_uv

        def annotation(name, default=None):
            return fx_annotation(texture, name, self.program, default)

        seek = self.program.globals.get(annotation("SeekVariable"))
        if not seek or seek.semantic != "TIME" or seek.type != "float":
            raise FxUnsupported("Animated accessory texture requires a scalar TIME seek variable.")
        modes = {info.state(k, "WRAP") for k in ("addressu", "addressv")}
        if modes not in ({"CLAMP"}, {"WRAP"}) or lod is not None:
            raise FxUnsupported("Animated texture requires matching wrap or clamp without explicit LOD.")
        name = annotation("ResourceName")
        path = fx_find_file(self.program.folder, name) if isinstance(name, str) and name else None
        if not path:
            raise FxUnsupported(f"Missing animated texture {texture.name!r}.")
        wrap = "WRAP" in modes
        image = frame_atlas(path, wrap=wrap, color=True)
        B = ex.B
        if wrap:
            u, v = (B.sub(c, B.unary("floor", c)) for c in (u, v))
        time = self.global_value(ex, seek).c[0]
        u, v, _ = timed_uv(B, image, u, v, time, float(annotation("Speed", 1.)), float(annotation("Offset", 0.)))
        return B.image_sample(image, "Closest" if info.point() else "Linear", "EXTEND", u, v)


# Pixel-shader inputs: vertex-shader outputs come in as attributes written by the geometry tree; VFACE is
# always front-facing.
def mme_ps_inputs(vs_outputs):
    def provide(ex):
        def get(semantic, t):
            if semantic in vs_outputs:
                count = vs_outputs[semantic]
                comps = [ex.B.attribute(mme_varying_name(semantic, k)) for k in range(count)]
            elif semantic == "VFACE":
                comps = [1.0]
            else:
                comps = [0.0, 0.0, 0.0, 0.0]
            dims = () if len(comps) == 1 else (len(comps),)
            return FxValue(("f", dims), comps)

        return get

    return provide


# Maps the pass's DirectX blend states to the six modes the material setup knows. Anything unrecognised falls
# back to normal alpha blending.
def mme_blend_mode(states):
    def state(name, default):
        value = states.get(name)
        if value is None:
            return default
        return str(value).replace(" ", "").upper()

    if state("alphablendenable", "TRUE") in ("FALSE", "0"):
        return "OPAQUE"
    src = state("srcblend", "SRCALPHA")
    dst = state("destblend", "INVSRCALPHA")
    op = state("blendop", "ADD")
    if op not in ("ADD", "1"):
        return "ALPHA"
    if dst == "ONE":
        return "ADD_ALPHA" if src == "SRCALPHA" else "ADD"
    if src == "ZERO" and dst == "SRCCOLOR" or src == "DESTCOLOR" and dst == "ZERO":
        return "MULTIPLY"
    if src == "ONE" and dst == "INVSRCALPHA":
        return "PREMULTIPLIED"
    if src == "ONE" and dst == "ZERO":
        return "OPAQUE"
    return "ALPHA"


MME_MODE_LABELS = {
    "OPAQUE": "Opaque",
    "ALPHA": "Alpha blend (SRCALPHA, INVSRCALPHA)",
    "ADD": "Additive (ONE, ONE)",
    "ADD_ALPHA": "Additive (SRCALPHA, ONE)",
    "PREMULTIPLIED": "Premultiplied (ONE, INVSRCALPHA)",
    "MULTIPLY": "Multiply",
}
