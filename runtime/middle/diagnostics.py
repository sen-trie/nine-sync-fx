"""Opt-in observation of the normal ordered raster path."""
from contextlib import contextmanager
from contextvars import ContextVar

import numpy as np


active_capture = ContextVar("middle_render_capture", default=None)
trace_divisions = ContextVar("middle_trace_divisions", default=False)


@contextmanager
def capture_render(capture, *, pixels=(), divisions=False):
    """Observe operations as (metadata, color slots, depth target).

    The callback borrows buffers for the duration of the call. The render
    may still roll back after an observed pass.
    """
    token = active_capture.set((capture, tuple(dict.fromkeys(map(tuple, pixels)))))
    numeric_token = trace_divisions.set(divisions)
    try:
        yield
    finally:
        trace_divisions.reset(numeric_token)
        active_capture.reset(token)


def trace_first_division(ex, inputs, profile, result):
    """Record a zero-divisor witness and return the original IEEE result."""
    div = ex.B.div
    count = len(next(iter(inputs.values())))

    def emit(a, b):
        if result:
            return div(a, b)
        try:
            with np.errstate(divide="raise", invalid="raise"):
                return div(a, b)
        except FloatingPointError:
            with np.errstate(divide="ignore", invalid="ignore"):
                value = div(a, b)
            numerator, denominator = np.broadcast_arrays(a, b)
            lanes = np.flatnonzero((denominator == 0) & ~np.isfinite(value))
            if len(lanes) and count:
                lane = int(lanes[0])
                active = np.broadcast_to(ex.active(), (count,))
                result.update(profile=profile, lane=lane, numerator=float(numerator.flat[lane]),
                              denominator=float(denominator.flat[lane]), value=str(value.flat[lane]),
                              scalar=not denominator.ndim, branch_active=bool(active[lane]),
                              raster_lane=lane < getattr(inputs, "fragment_count", count),
                              inputs={name: parts[lane].tolist() for name, parts in inputs.items()})
            return value

    ex.B.div = emit


def trace_division_output(result, outputs, discard):
    lane = result["lane"]

    def at_lane(value):
        sample = np.asarray(value)
        return sample.flat[lane if sample.ndim else 0]

    result["discarded"] = bool(at_lane(discard))
    result["outputs"] = {name: [str(at_lane(value)) for value in output.c]
                         for name, output in outputs.items()}
