from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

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


@pytest.fixture
def client():
    _require_backend()
    from fi.platform import Client

    # strict: a response that does not match the contract fails the test instead of warning
    with Client(strict_responses=True) as client:
        yield client


def pytest_collection_modifyitems(items):
    """The paired backend is current, so a field that only older servers leave out fails a strict live test too."""
    for item in items:
        if "client" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.filterwarnings("error:.*the server did not send:fi.platform.ResponseShapeWarning"))


# --------------------------------------------------------------------------- #
# Skills routes: derive required coverage from the paired product contract and
# the running stack's effective consumption setting. The live route probe is
# intentionally not used to decide whether a case runs.
# --------------------------------------------------------------------------- #

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the shared helper, under any import mode
from _skills_routes import SkillsConfigurationError, load_skills_decision  # noqa: E402

_SKILLS_DECISION: list[str] = []


@pytest.fixture(scope="session")
def skills_config():
    """The Skills decision. A developer run without inputs gets a not-required decision
    (the Skills cases skip with the reason; the rest of the coverage check still runs)."""
    try:
        decision = load_skills_decision()
    except SkillsConfigurationError as exc:
        pytest.fail(str(exc), pytrace=False)
    _SKILLS_DECISION.append(decision.summary())
    return decision


def pytest_terminal_summary(terminalreporter):
    for line in _SKILLS_DECISION[:1]:
        terminalreporter.write_line(line)


@pytest.fixture
def requires_skills(client, skills_config):
    if not skills_config.base_required:
        pytest.skip(skills_config.base_reason)
    return skills_config


@pytest.fixture
def requires_skills_consumption(client, skills_config):
    if not skills_config.consumption_required:
        pytest.skip(skills_config.consumption_reason)
    return skills_config


# --------------------------------------------------------------------------- #
# Coverage: which catalog operations did the live tests actually call?
# --------------------------------------------------------------------------- #

CALLED: dict[str, list[str]] = {}  # op id -> outcomes ("ok" or the HTTP status of an APIError)


@pytest.fixture(scope="session", autouse=True)
def record_calls():
    from fi.platform import APIError
    from fi.platform._transport import AsyncTransport, SyncTransport

    sync_request, async_request = SyncTransport.request, AsyncTransport.request

    def record(op, outcome):
        if not op.id.startswith("raw:"):  # client.request() / resource .raw() calls are not catalog ops
            CALLED.setdefault(op.id, []).append(outcome)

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
    yield CALLED
    SyncTransport.request, AsyncTransport.request = sync_request, async_request
