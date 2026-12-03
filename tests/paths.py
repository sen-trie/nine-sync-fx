from importlib.abc import MetaPathFinder
from importlib.util import spec_from_file_location
import os
import sys
import tempfile


HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

LAYOUT = {
    "ninesync": ("NINESYNC_CORE", ("nine-sync-core", "ninesync-core", "ninesync")),
    "ninesync_fx": ("NINESYNC_FX", ("nine-sync-fx", "ninesync-fx", "ninesync_fx")),
}


def locate(module, repo=REPO, environ=os.environ):
    env, folders = LAYOUT[module]
    explicit = environ.get(env)
    if explicit:
        return os.path.abspath(explicit)
    if os.path.basename(repo) in folders or os.path.basename(repo) == module:
        return repo
    for folder in folders:
        sibling = os.path.join(os.path.dirname(repo), folder)
        if os.path.isfile(os.path.join(sibling, "__init__.py")):
            return sibling
    return None


class _CheckoutFinder(MetaPathFinder):
    def __init__(self, checkouts):
        self.checkouts = checkouts

    def find_spec(self, fullname, path=None, target=None):
        source = self.checkouts.get(fullname)
        if source is not None:
            return spec_from_file_location(fullname, os.path.join(source, "__init__.py"),
                                           submodule_search_locations=[source])
        return None


def _prepare(modules, required):
    root = tempfile.mkdtemp(prefix="ninesync_pkgs_")
    aliases = {}
    for module in modules:
        source = locate(module)
        if source is None:
            if required:
                raise RuntimeError("set %s to the %s folder" % (LAYOUT[module][0], module))
            continue
        try:
            os.symlink(source, os.path.join(root, module))
        except PermissionError:
            # Windows can deny symbolic links to an ordinary test process.
            aliases[module] = source
    if aliases:
        sys.meta_path.insert(0, _CheckoutFinder(aliases))
    sys.path.insert(0, root)
    return root


def prepare(*modules):
    return _prepare(modules, required=True)


def prepare_available(*modules):
    return _prepare(modules, required=False)


def fixtures():
    return os.environ.get("NINESYNC_FIXTURES", os.path.join(HERE, "fixtures"))
