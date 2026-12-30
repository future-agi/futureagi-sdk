"""``ConnectionLostError``, apart from the other errors because it needs ``httpx``, which ``import fi.gateway`` does
not load."""

from __future__ import annotations

import httpx

from fi.gateway._exceptions import AgentCCError


class ConnectionLostError(AgentCCError, httpx.TransportError):
    """The connection failed after the request may have gone out, so the gateway may have run it, and charged for
    it. It is not an ``APIConnectionError``: code that treats that one as "not sent" must not treat this one so.
    Code that catches ``httpx.TransportError`` or ``httpx.HTTPError``, as raised by earlier releases, catches it."""
