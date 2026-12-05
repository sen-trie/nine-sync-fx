# Any problem reading or running an effect; callers catch it to fall back to a simpler material or backend.
class FxError(Exception):
    pass


class FxUnknownLocalType(FxError):
    def __init__(self, name, token):
        super().__init__("unknown local type '%s' (token %d)" % (name, token))
        self.name = name
        self.token = token


# The effect is valid HLSL but uses something this interpreter cannot express (data-dependent loop on the node
# backend, bit operations, ...).
# The build catches it and switches to another backend.
class FxUnsupported(FxError):
    pass
