import os

from ..fx.errors import FxUnsupported
from .backend_base import MmeTreeBackend
from .socket import MmeSock


# Shader-node (material) backend. Texture reads become Image Texture nodes; image slots inside shared
# functions are not supported.
class MmePsBackend(MmeTreeBackend):
    separate_color = "ShaderNodeSeparateColor"
    tree_tag = "SH"
    group_idname = "ShaderNodeGroup"
    image_inputs = False

    def image_slot(self, slot, interpolation, extension, u, v):
        raise FxUnsupported("texture inside a shared shader function")

    # Vertex-shader outputs and uniforms reach the material through attributes; the kind (geometry or object)
    # is remembered to wire them up later.
    def attribute(self, name, kind="GEOMETRY"):
        found = self.inputs.get(name)
        if found is None:
            found = self.new_input(name)
            self.kinds[name] = kind
        return found

    def __init__(self, tree):
        super().__init__(tree)
        self.kinds = {}

    def arithmetic3(self, op, a, b):
        operation = {"+": "ADD", "-": "SUBTRACT", "*": "MULTIPLY"}.get(op)
        if operation is None or all(self.known(value) is not None for value in (*a, *b)):
            return None
        left_uniform = all(self.key(value) == self.key(a[0]) for value in a[1:])
        right_uniform = all(self.key(value) == self.key(b[0]) for value in b[1:])
        if left_uniform and right_uniform:
            return None
        if op == "*" and (left_uniform or right_uniform):
            vector, scalar = (b, a[0]) if left_uniform else (a, b[0])
            if self.known(scalar) in (0.0, 1.0):
                return None
            return self.split_vector(self.vm("SCALE", "Scale vector", self.vector_of(vector), scale=scalar))
        if left_uniform or right_uniform:
            return None
        return self.split_vector(self.vm(operation, "Vector " + op, self.vector_of(a), self.vector_of(b)))

    # Image Texture sample with v flipped (HLSL texture space starts at the top, Blender's at the bottom);
    # results are cached per image and coordinate.
    def image_sample(self, image, interpolation, extension, u, v):
        key = ("img", image.name, interpolation, extension, self.key(u), self.key(v))
        found = self.cache.get(key)
        if found is not None:
            return found
        coordinates = self.vector_of((u, self.sub(1.0, v), 0.0))
        color, alpha = self.image_sample_vector(image, interpolation, extension, coordinates)
        separate = self.new(self.separate_color)
        self.feed(separate.inputs[0], color)
        result = [MmeSock(separate.outputs[k]) for k in range(3)] + [alpha]
        self.cache[key] = result
        self.keep.extend(result)
        return result

    def image_sample_vector(self, image, interpolation, extension, coordinates):
        """Read native Blender UV coordinates and keep the color packed."""
        if not isinstance(coordinates, MmeSock):
            # An unlinked Image Texture vector uses the mesh UV layer even
            # when the socket's default contains explicit coordinates.
            coordinates = self.vector_of(coordinates, force=True)
        texture = self.new("ShaderNodeTexImage")
        texture.image = image
        texture.interpolation = interpolation
        texture.extension = extension
        texture.label = os.path.basename(image.filepath or image.name)
        self.feed(texture.inputs["Vector"], coordinates)
        return MmeSock(texture.outputs["Color"]), MmeSock(texture.outputs["Alpha"])
