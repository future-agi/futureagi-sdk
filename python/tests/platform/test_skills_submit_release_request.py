"""Offline wire regressions for Skills release-request packet submission."""

import asyncio

import httpx
from fi.platform import AsyncClient, Client
from fi.platform.models import SkillsContextReleasePacket

BASE = "https://skills.example.test"


def _packet() -> SkillsContextReleasePacket:
    return SkillsContextReleasePacket(
        schema_=1,
        subject_kind="skill",
        subject_id="skill-1",
        candidate_version_id="version-1",
        candidate_digest="digest-1",
        evidence=[],
    )


def test_submit_release_request_serializes_pydantic_packet_with_wire_alias():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"result": {"id": "request-1", "revision": 1, "status": "pending"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with Client(api_key="k", secret_key="s", base_url=BASE, http_client=http) as client:
            result = client.skills.submit_release_request(
                _packet(), expected_fingerprint="fp-1", recipient_ids=["reviewer-1"]
            )

    assert result.id == "request-1"
    body = seen[0].content
    assert b'"schema":1' in body
    assert b'"schema_"' not in body
    assert b'"candidate_version_id":"version-1"' in body


def test_submit_release_request_normalizes_dict_packet_schema_alias():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"result": {"id": "request-2", "revision": 1, "status": "pending"}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        with Client(api_key="k", secret_key="s", base_url=BASE, http_client=http) as client:
            client.skills.submit_release_request(
                {"schema_": 1, "subject_kind": "skill", "subject_id": "skill-1"},
                expected_fingerprint="fp-2",
                recipient_ids=["reviewer-1"],
            )

    assert b'"schema":1' in seen[0].content
    assert b'"schema_"' not in seen[0].content


def test_async_submit_release_request_accepts_pydantic_packet():
    seen = []

    async def _run():
        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"result": {"id": "request-3", "revision": 1, "status": "pending"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            async with AsyncClient(api_key="k", secret_key="s", base_url=BASE, http_client=http) as client:
                return await client.skills.submit_release_request(
                    _packet(), expected_fingerprint="fp-3", recipient_ids=["reviewer-1"]
                )

    result = asyncio.run(_run())
    assert result.id == "request-3"
    assert b'"schema":1' in seen[0].content
