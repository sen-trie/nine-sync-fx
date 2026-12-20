"""Texture resolution for relocated MME packages."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import paths

paths.prepare()
from ninesync_fx.fx.loader import fx_parse_file
from ninesync_fx.fx.textures import FxTextureStore, fx_find_file
from ninesync_fx.fx.errors import FxUnsupported
from ninesync_fx.fx.types import FxSampler
from ninesync_fx.runtime.live_fx.compiler import ModelInputs


def check_sampler_errors(root):
    source = root / "samplers.fx"
    source.write_text("""
        texture2D Base : MATERIALTEXTURE;
        texture2D Depth : OFFSCREENRENDERTARGET;
        texture2D Bump < string ResourceName = "absent.png"; >;
        shared texture2D Lighting;
    """)
    inputs = ModelInputs.__new__(ModelInputs)
    inputs.program = fx_parse_file(source)
    inputs.stage = "ps"
    inputs.pass_context = inputs.image = inputs.material = None
    inputs.texture_writers = {}
    for name, expected in (("Depth", "OFFSCREENRENDERTARGET"), ("Base", "diffuse image"),
                           ("Bump", "absent.png"), ("Lighting", "shared texture"),
                           ("Undefined", "no resolved texture")):
        try:
            inputs.sample(None, FxSampler("TestSampler", name, {}, None), 0, 0, None)
        except FxUnsupported as error:
            assert "TestSampler" in str(error) and expected in str(error), error
        else:
            raise AssertionError(name)
    print("PASS missing image, render target, resource, shared texture and unresolved sampler diagnostics")


def check_relocation(root):
    shader = root / "shader"
    bundled = shader / "textures" / "normal.png"
    adjacent = root / "textures" / "normal.png"
    for path in (bundled, adjacent):
        path.parent.mkdir(parents=True)
    source = shader / "model.fx"
    source.write_text('texture2D Normal < string ResourceName = "Q:/creator/textures/normal.png"; >;')
    program = fx_parse_file(source)
    store = FxTextureStore(program, None)
    texture = program.globals["Normal"]
    (shader / "normal.png").touch()
    bundled.with_suffix(".bmp").touch()
    assert store.resource_path(texture) is None
    bundled.touch()
    assert Path(store.resource_path(texture)) == bundled
    assert Path(fx_find_file(shader, r"Q:\creator\textures\normal.png")) == bundled
    assert fx_find_file(shader, "Q:/creator/../textures/normal.png") is None
    adjacent.touch()
    assert store.resource_path(texture) is None
    assert Path(fx_find_file(shader, str(adjacent))) == adjacent
    bundled.unlink()
    assert Path(store.resource_path(texture)) == adjacent
    assert fx_find_file(shader, "textures/missing.png") is None
    print("PASS exact bundled path, adjacent directory, ambiguity and explicit resource priority")


def check_shared_cube(root):
    source = root / "object.fx"
    source.write_text("""
        shared textureCUBE Lighting;
        bool On : CONTROLOBJECT < string Name = "Lamp.x"; >;
        float4 Position : CONTROLOBJECT < string Name = "Lamp.x"; >;
        bool Other : CONTROLOBJECT < string Name = "Other.x"; >;
    """)
    program = fx_parse_file(source)
    texture = program.globals["Lighting"]
    store = FxTextureStore(program, None)
    (root / "Lamp.x").touch()
    (root / "Light.dds").touch()
    (root / "Lamp.fx").write_text('shared textureCUBE Lighting < string ResourceName = "Light.dds"; >;')
    assert Path(store.shared_cube_path(texture)) == root / "Light.dds"
    (root / "Other.x").touch()
    (root / "Other.dds").touch()
    other = root / "Other.fx"
    other.write_text('textureCUBE Lighting < string ResourceName = "Other.dds"; >;')
    assert Path(store.shared_cube_path(texture)) == root / "Light.dds"
    other.write_text('shared textureCUBE Lighting < string ResourceName = "Other.dds"; >;')
    assert store.shared_cube_path(texture) is None
    other.write_text('shared textureCUBE Lighting < string ResourceName = "../Other.dds"; >;')
    assert store.shared_cube_path(texture) is None
    print("PASS same-name shared cube, nonshared decoy, conflicting providers and path containment")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        check_relocation(Path(directory))
        check_shared_cube(Path(directory))
        check_sampler_errors(Path(directory))
