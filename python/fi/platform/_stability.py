from __future__ import annotations

import warnings


class BetaWarning(UserWarning):
    """Raised (as a warning) when calling a beta method."""


def _unused_arguments(op_id: str, instead: str, **arguments: object) -> None:
    """Say which arguments of an older release the server does not read. None and NOT_GIVEN ask for nothing."""
    if given := " and ".join(name for name, value in arguments.items() if value):
        warnings.warn(f"{op_id}: the server never used {given}. {instead}", UserWarning, stacklevel=3)


_warned: set[str] = set()


def _stability(op_id: str, stability: str) -> None:
    if op_id in _warned:
        return
    _warned.add(op_id)
    if stability == "beta":
        warnings.warn(f"{op_id} is in beta and may change without notice.", BetaWarning, stacklevel=3)
    elif stability == "deprecated":
        warnings.warn(f"{op_id} is deprecated.", DeprecationWarning, stacklevel=3)
