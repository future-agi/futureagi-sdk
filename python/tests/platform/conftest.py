from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from . import _live_operation_ledger

ENV_FILE = Path(__file__).resolve().parents[3] / ".env.local"


def _load_env_file() -> None:
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text().splitlines():
        key, _, value = line.partition("=")
        if key and value:
            os.environ.setdefault(key.strip(), value.strip())


_load_env_file()


def _require_backend() -> None:
    if not (os.environ.get("FI_API_KEY") and os.environ.get("FI_SECRET_KEY") and os.environ.get("FI_BASE_URL")):
        message = "no backend configured: run sdkgen/local_api_key.py (writes .env.local)"
        if os.environ.get("FI_E2E_REQUIRED"):  # CI: a missing account is a failure, not a skip
            pytest.fail(message)
        pytest.skip(message)


def pytest_configure(config):
    _live_operation_ledger.install(config)


@pytest.fixture
def client(request):
    _require_backend()
    # A catalog live module reached the backend: check coverage when the session ends.
    _live_operation_ledger.recording_ledger(request.config, request.node)
    from fi.platform import Client

    # strict: a response that does not match the contract fails the test instead of warning
    with Client(strict_responses=True) as client:
        yield client


# --------------------------------------------------------------------------- #
# Skills routes: a product release from before Skills serves none of them.
# --------------------------------------------------------------------------- #

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the shared helper, under any import mode
from _skills_routes import SKILLS_PROBE, skills_served  # noqa: E402

# The extended live module shares these fixture objects (same scope and teardown).
from .test_all_operations_live import code_template as code_template  # noqa: E402
from .test_all_operations_live import dataset as dataset  # noqa: E402
from .test_all_operations_live import prompt as prompt  # noqa: E402


@pytest.fixture
def requires_skills(client):
    if not skills_served(client):
        pytest.skip(f"SKILLS NOT SERVED: GET {SKILLS_PROBE} answered Django's 404 page; this product "
                    "release has no Skills routes, so the Skills operations are not exercised")


# --------------------------------------------------------------------------- #
# Coverage: which catalog operations did the live tests actually call?
# --------------------------------------------------------------------------- #

_LIVE_TEST = {"running": False}


@pytest.fixture(autouse=True)
def _count_live_module_calls_only(request):
    # Only the catalog live modules (with their fixtures) count toward coverage; tests that
    # answer from a mock transport in the same session do not.
    _LIVE_TEST["running"] = Path(str(request.node.fspath)).name in _live_operation_ledger.OPERATION_MODULES
    yield
    _LIVE_TEST["running"] = False


@pytest.fixture(scope="session", autouse=True)
def record_calls(request):
    # op id -> outcomes ("ok" or the HTTP status of an APIError), shared by both live modules
    called = _live_operation_ledger.install(request.config).calls
    from fi.platform import APIError
    from fi.platform._transport import AsyncTransport, SyncTransport

    sync_request, async_request = SyncTransport.request, AsyncTransport.request

    def record(op, outcome):
        if _LIVE_TEST["running"] and not op.id.startswith("raw:"):  # raw calls are not catalog ops
            called.setdefault(op.id, []).append(outcome)

    def request(self, op, **kwargs):
        try:
            result = sync_request(self, op, **kwargs)
        except APIError as exc:
            record(op, str(exc.status_code))
            raise
        record(op, "ok")
        return result

    async def arequest(self, op, **kwargs):
        try:
            result = await async_request(self, op, **kwargs)
        except APIError as exc:
            record(op, str(exc.status_code))
            raise
        record(op, "ok")
        return result

    SyncTransport.request, AsyncTransport.request = request, arequest
    yield called
    SyncTransport.request, AsyncTransport.request = sync_request, async_request
