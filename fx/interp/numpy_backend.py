import numpy as np


def _power_of_two_mod(a, b):
    # Scaling by a power of two is exact for normal floats. For small
    # quotients truncation yields zero anyway. Preserve negative zero.
    if (isinstance(a, np.ndarray) and a.dtype == np.float32 and a.size >= 256
            and np.isscalar(b) and b in (2, 4, 8, 16, 32, 64, 128, 256, 512, 1024)):
        divisor = np.float32(b)
        rem = a / divisor
        np.trunc(rem, out=rem)
        rem *= divisor
        np.subtract(a, rem, out=rem)
        return np.copysign(rem, a, out=rem)


# Backend that computes with numpy arrays, one entry per vertex or pixel. It is the reference implementation
# and the fallback when nodes cannot express the shader.
# 'known' is only non-None for plain scalars, which lets the interpreter fold constants.
class FxNumpyBackend:
    vectorized = True
    wants_text = False

    def __init__(self, dtype=np.float64):
        self.dtype = dtype

    def statement(self, text):
        pass

    def const(self, x):
        return self.dtype(x)

    def known(self, x):
        if np.ndim(x) == 0:
            return float(x)
        return None

    def any_true(self, x):
        return bool(np.any(np.asarray(x) != 0))

    def add(self, a, b):
        return np.add(a, b, dtype=self.dtype)

    def sub(self, a, b):
        return np.subtract(a, b, dtype=self.dtype)

    def mul(self, a, b):
        return np.multiply(a, b, dtype=self.dtype)

    def mad(self, a, b, c):
        if self.dtype == np.float32:
            # A float32 product fits exactly in float64. Keep that precision
            # through the addition, as observed on the D3D9 reference device.
            a, b, c = (np.asarray(value, dtype=np.float32) for value in (a, b, c))
            return (np.multiply(a, b, dtype=np.float64) + c).astype(np.float32)
        return self.add(self.mul(a, b), c)

    def div(self, a, b):
        return np.divide(a, b, dtype=self.dtype)

    def neg(self, a):
        return np.negative(a, dtype=self.dtype)

    # numpy's float32 fmod is several times slower than its float64 one. fmod is exact, so widening the float32
    # operands, taking fmod in float64 and narrowing back gives the same bits for every input.
    def mod(self, a, b):
        if self.dtype == np.float32:
            result = _power_of_two_mod(a, b)
            if result is not None:
                return result
            wide = np.fmod(np.asarray(a, dtype=np.float32).astype(np.float64), np.asarray(b, dtype=np.float32).astype(np.float64))
            return wide.astype(np.float32)
        return np.fmod(a, b, dtype=self.dtype)

    def idiv(self, a, b):
        return np.trunc(np.divide(a, b, dtype=self.dtype))

    def pow(self, a, b):
        return np.power(a, b, dtype=self.dtype)

    def unary(self, name, a):
        return FX_NP_UNARY[name](np.asarray(a, dtype=self.dtype))

    def atan2(self, a, b):
        return np.arctan2(a, b, dtype=self.dtype)

    def min(self, a, b):
        return np.fmin(a, b, dtype=self.dtype)

    def max(self, a, b):
        return np.fmax(a, b, dtype=self.dtype)

    def cmp(self, op, a, b):
        return FX_NP_CMP[op](a, b).astype(self.dtype)

    def bitop(self, op, a, b):
        x = np.asarray(a).astype(np.int64)
        y = np.asarray(b).astype(np.int64)
        if op == "&":
            r = x & y
        elif op == "|":
            r = x | y
        elif op == "^":
            r = x ^ y
        elif op == "<<":
            r = x << np.clip(y, 0, 62)
        else:
            r = x >> np.clip(y, 0, 62)
        return r.astype(self.dtype)

    def bitnot(self, a):
        return (~np.asarray(a).astype(np.int64)).astype(self.dtype)

    def select(self, c, a, b):
        return np.where(np.asarray(c) != 0, a, b)

    def truth(self, a):
        return (np.asarray(a) != 0).astype(self.dtype)

    def land(self, a, b):
        return np.multiply(self.truth(a), self.truth(b))

    def lor(self, a, b):
        return np.maximum(self.truth(a), self.truth(b))

    def lnot(self, a):
        return 1.0 - self.truth(a)

    def imod(self, a, b):
        result = _power_of_two_mod(a, b)
        if result is not None and np.result_type(a, b) == np.float32:
            return result
        return np.fmod(a, b)

    def enter(self, name):
        pass

    def leave(self):
        pass

    def tag(self, x, label):
        pass


class FxD3D9PixelBackend(FxNumpyBackend):
    @staticmethod
    def _product(a, b, dtype):
        # The reference D3D9Ex device returns positive zero when either
        # operand is zero, including when the other is NaN or infinity.
        nonzero = np.logical_and(np.not_equal(a, 0), np.not_equal(b, 0))
        result = np.zeros(nonzero.shape, dtype=dtype)
        return np.multiply(a, b, dtype=dtype, out=result, where=nonzero)

    def mul(self, a, b):
        return self._product(a, b, self.dtype)

    def mad(self, a, b, c):
        if self.dtype != np.float32:
            return super().mad(a, b, c)
        a, b, c = (np.asarray(value, dtype=np.float32) for value in (a, b, c))
        return (self._product(a, b, np.float64) + c).astype(np.float32)

    def div(self, a, b):
        # Pixel shaders divide with reciprocal followed by MUL. A zero
        # numerator or the zero reciprocal of an infinity zeros the product.
        nonzero = np.logical_and(np.not_equal(a, 0), np.logical_not(np.isinf(b)))
        result = np.zeros(nonzero.shape, dtype=self.dtype)
        return np.divide(a, b, dtype=self.dtype, out=result, where=nonzero)

    def pixel_pow(self, base, exponent, constant_exponent):
        # D3D9 POW uses abs(base). The ps_3_0 compiler uses signed
        # multiplication or reciprocals for small literal integer powers.
        if constant_exponent and self.known(exponent) in range(-3, 7):
            return self.pow(base, exponent)
        return self.pow(np.abs(base), exponent)


def _same_operand(x, y):
    if x is y:
        return True
    if type(x) is not type(y) or isinstance(x, np.ndarray):
        return False
    if isinstance(x, np.generic):
        return x.tobytes() == y.tobytes()
    if isinstance(x, float):
        return x.hex() == y.hex()
    return x == y


def _probe_operation(fn):
    def evaluate(self, *args):
        self.index += 1
        saved = self.saved.get(self.index)
        if saved is not None:
            op, operands, result = saved
            if op is fn and all(_same_operand(x, y) for x, y in zip(operands, args)):
                return result
            del self.saved[self.index]
        result = fn(self, *args)
        if self.record and isinstance(result, np.ndarray) and result.ndim == 1:
            size = result.nbytes + sum(x.nbytes for x in args if isinstance(x, np.ndarray))
            if size <= self.remaining:
                self.remaining -= size
                self.saved[self.index] = (fn, args, result)
        return result
    return evaluate


class FxProbeBackend(FxNumpyBackend):
    # One fixed vertex subset only. Shader arithmetic never modifies its
    # operands. Hold references to the first probe's arrays, then discard a
    # slot as soon as its operation, scalar bits or array identities change.
    def __init__(self, dtype, budget):
        super().__init__(dtype)
        self.remaining = budget
        self.saved = {}
        self.index = 0
        self.record = True

    def rewind(self):
        self.index = 0
        self.record = False

    add = _probe_operation(FxNumpyBackend.add)
    sub = _probe_operation(FxNumpyBackend.sub)
    mul = _probe_operation(FxNumpyBackend.mul)
    div = _probe_operation(FxNumpyBackend.div)
    mad = _probe_operation(FxNumpyBackend.mad)
    idiv = _probe_operation(FxNumpyBackend.idiv)
    neg = _probe_operation(FxNumpyBackend.neg)
    mod = _probe_operation(FxNumpyBackend.mod)
    imod = _probe_operation(FxNumpyBackend.imod)
    unary = _probe_operation(FxNumpyBackend.unary)
    atan2 = _probe_operation(FxNumpyBackend.atan2)
    cmp = _probe_operation(FxNumpyBackend.cmp)
    pow = _probe_operation(FxNumpyBackend.pow)
    min = _probe_operation(FxNumpyBackend.min)
    max = _probe_operation(FxNumpyBackend.max)
    select = _probe_operation(FxNumpyBackend.select)
    truth = _probe_operation(FxNumpyBackend.truth)


FX_NP_UNARY = {
    "abs": np.abs,
    "sign": np.sign,
    "floor": np.floor,
    "ceil": np.ceil,
    "trunc": np.trunc,
    "round": np.round,
    "frac": lambda x: x - np.floor(x),
    "sqrt": lambda x: np.sqrt(x),
    "rsqrt": lambda x: 1.0 / np.sqrt(x),
    "exp": np.exp,
    "exp2": np.exp2,
    "log": np.log,
    "log2": np.log2,
    "log10": np.log10,
    "sin": np.sin,
    "cos": np.cos,
    "tan": np.tan,
    "asin": lambda x: np.arcsin(np.clip(x, -1, 1)),
    "acos": lambda x: np.arccos(np.clip(x, -1, 1)),
    "atan": np.arctan,
    "sinh": np.sinh,
    "cosh": np.cosh,
    "tanh": np.tanh,
}


FX_NP_CMP = {
    "<": np.less,
    "<=": np.less_equal,
    ">": np.greater,
    ">=": np.greater_equal,
    "==": np.equal,
    "!=": np.not_equal,
}
