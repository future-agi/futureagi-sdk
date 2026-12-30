"""What each kind of ``file`` uploads, and the filter of the file list."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import httpx
import pytest

from fi.gateway import AgentCC, AsyncAgentCC

BASE = "https://gateway.test"
STORED = {"id": "file-1", "object": "file", "bytes": 1, "created_at": 1, "filename": "f", "purpose": "batch"}


class _Gateway:
    """Keeps each request; answers the first ``busy`` of them with 429, which the client sends again."""

    def __init__(self, answer: dict[str, Any], busy: int = 0) -> None:
        self.answer = answer
        self.busy = busy
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) <= self.busy:
            return httpx.Response(429, json={"error": {"message": "busy"}}, headers={"retry-after": "0"})
        return httpx.Response(200, json=self.answer)


def _clients(gateway: _Gateway) -> tuple[AgentCC, AsyncAgentCC]:
    transport = httpx.MockTransport(gateway)
    key = {"api_key": "sk-agentcc-test", "base_url": BASE, "max_retries": 1}
    return (
        AgentCC(**key, http_client=httpx.Client(transport=transport)),
        AsyncAgentCC(**key, http_client=httpx.AsyncClient(transport=transport)),
    )


@pytest.fixture
def data(tmp_path: Path) -> Path:
    path = tmp_path / "data.jsonl"
    path.write_bytes(b'{"n": 1}\n')
    return path


async def test_path_object_uploads_the_file_each_time_it_is_sent(data: Path) -> None:
    gateway = _Gateway(STORED, busy=1)
    client, async_client = _clients(gateway)
    client.files.create(file=data, purpose="batch")
    await async_client.files.create(file=data, purpose="batch")
    assert len(gateway.requests) == 3
    for request in gateway.requests:
        assert b'filename="data.jsonl"' in request.content and b'{"n": 1}\n' in request.content


@pytest.mark.parametrize("resource", ["transcriptions", "translations"])
async def test_path_object_uploads_audio(data: Path, resource: str) -> None:
    gateway = _Gateway({"text": "hi"})
    client, async_client = _clients(gateway)
    getattr(client.audio, resource).create(file=data, model="whisper-1")
    await getattr(async_client.audio, resource).create(file=data, model="whisper-1")
    for request in gateway.requests:
        assert b'filename="data.jsonl"' in request.content and b'{"n": 1}\n' in request.content


async def test_text_that_is_the_path_of_a_file_is_refused_before_the_request(data: Path) -> None:
    gateway = _Gateway(STORED)
    client, async_client = _clients(gateway)
    with pytest.raises(ValueError, match="pathlib.Path"):
        client.files.create(file=str(data), purpose="batch")
    with pytest.raises(ValueError, match="pathlib.Path"):
        await async_client.files.create(file=str(data), purpose="batch")
    with pytest.raises(ValueError, match="pathlib.Path"):
        client.audio.transcriptions.create(file=str(data), model="whisper-1")
    assert gateway.requests == []


@pytest.mark.parametrize(
    "file, content",
    [
        ('{"n": 2}\n{"n": 3}\n', b'{"n": 2}\n{"n": 3}\n'),
        (b"bytes", b"bytes"),
        (io.BytesIO(b"stream"), b"stream"),
        (("a.jsonl", "named text"), b"named text"),
    ],
)
def test_content_is_uploaded_as_it_is(file: Any, content: bytes) -> None:
    gateway = _Gateway(STORED)
    _clients(gateway)[0].files.create(file=file, purpose="batch")
    assert content in gateway.requests[0].content


@pytest.mark.parametrize("purpose", ["batch", "a b&x=1", "50%", "日本"])
async def test_file_list_filters_by_the_exact_purpose(purpose: str) -> None:
    gateway = _Gateway({"object": "list", "data": []})
    client, async_client = _clients(gateway)
    client.files.list(purpose=purpose)
    await async_client.files.list(purpose=purpose)
    for request in gateway.requests:
        assert list(request.url.params.multi_items()) == [("purpose", purpose)]
