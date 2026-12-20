"""DirectX binary tokens and the MSZIP container used by compressed .x files."""

from array import array
from struct import unpack_from
import sys
import zlib

from .model import XError
from .tokenizer import XRun, x_decode


def x_uncompress(raw):
    # The total includes the original 16-byte .x header. Each raw Deflate
    # stream uses the last 32 KiB of preceding output as its dictionary.
    if len(raw) < 20:
        raise XError("truncated MSZIP header")
    size = unpack_from("<I", raw, 16)[0] - 16
    if size < 0 or size > 256 * 1024 * 1024:
        raise XError("invalid or oversized MSZIP .x payload")
    body = bytearray()
    offset = 20
    while offset < len(raw):
        if offset + 6 > len(raw) or raw[offset + 4:offset + 6] != b"CK":
            raise XError("invalid MSZIP block header")
        length, packed = unpack_from("<HH", raw, offset)
        end = offset + 4 + packed
        if not 0 < length <= 32768 or len(body) + length > size or packed <= 2 or end > len(raw):
            raise XError("invalid MSZIP block length")
        try:
            stream = zlib.decompressobj(-15, zdict=body[-32768:])
            chunk = stream.decompress(raw[offset + 6:end], length + 1)
        except zlib.error as error:
            raise XError("corrupt MSZIP block") from error
        if len(chunk) != length or not stream.eof or stream.unused_data:
            raise XError("invalid MSZIP block data")
        body.extend(chunk)
        offset = end
    if len(body) != size:
        raise XError("truncated MSZIP .x payload")
    return body


def x_binary_tokens(body, precision):
    """Decode numeric lists in bulk for the same block reader used by text .x."""
    if precision not in (b"0032", b"0064"):
        raise XError("unsupported binary .x float width")
    offset = depth = 0
    data = memoryview(body)

    def take(n):
        nonlocal offset
        offset += n
        if offset > len(data):
            raise XError("truncated binary .x token")
        return data[offset - n:offset]

    tokens = []
    while offset < len(data):
        kind = unpack_from("<H", take(2))[0]
        if kind in (1, 2):  # NAME, STRING
            length = unpack_from("<I", take(4))[0]
            word = x_decode(bytes(take(length)))
            tokens.append(word if kind == 1 else '"' + word + '"')
        elif kind == 3:  # INTEGER
            tokens.append(str(unpack_from("<I", take(4))[0]))
        elif kind == 5:  # GUID
            tokens.append("<" + take(16).hex() + ">")
        elif kind in (6, 7):  # INTEGER_LIST, FLOAT_LIST
            count = unpack_from("<I", take(4))[0]
            values = array("I" if kind == 6 else "f" if precision == b"0032" else "d")
            values.frombytes(take(count * values.itemsize))
            if sys.byteorder != "little":
                values.byteswap()
            tokens.append(XRun("", values))
        elif kind in (10, 11):
            depth += 1 if kind == 10 else -1
            if not 0 <= depth <= 256:
                raise XError("invalid binary .x nesting")
            tokens.append("{" if kind == 10 else "}")
        elif kind == 31:
            tokens.append("template")
        elif kind in (19, 20):
            tokens.append("," if kind == 19 else ";")
        elif not (12 <= kind <= 18 or 40 <= kind <= 52):
            raise XError(f"unsupported binary .x token {kind}")
        # Template punctuation and type declarations carry no instance data.
    if depth:
        raise XError("unbalanced binary .x braces")
    return tokens
