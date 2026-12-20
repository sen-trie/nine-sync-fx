"""Load the FX add-on from the checkout containing the tests."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os
import sys


HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FIXTURES = Path(HERE) / 'fixtures'


def prepare():
    name = "ninesync_fx"
    if name in sys.modules:
        return sys.modules[name]
    spec = spec_from_file_location(name, os.path.join(REPO, "__init__.py"), submodule_search_locations=[REPO])
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
