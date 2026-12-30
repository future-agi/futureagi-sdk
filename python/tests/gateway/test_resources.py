"""Tests for data-plane resources — Models, Batches."""

from __future__ import annotations

import json
import re
import uuid

import httpx
import pytest
import respx

from fi.gateway._client import AsyncAgentCC, AgentCC
from fi.gateway._exceptions import APIStatusError, APITimeoutError, BadGatewayError
from fi.gateway.types import BatchCancelResponse

# --- Response fixtures ---

MODELS_LIST_RESPONSE = {
    "object": "list",
    "data": [
        {"id": "gpt-4o", "object": "model", "created": 1700000000, "owned_by": "openai"},
        {"id": "claude-3-opus", "object": "model", "created": 1700000001, "owned_by": "anthropic"},
    ],
}

MODEL_RESPONSE = {
    "id": "gpt-4o",
    "object": "model",
    "created": 1700000000,
    "owned_by": "openai",
}

ADMIN_TOKEN = "admin-token-test"
BATCH_REQUESTS = [{"model": "stub-model", "messages": [{"role": "user", "content": "Hi"}]}]


class _BatchGateway:
    """The gateway's batch routes as the gateway registers them, not as the SDK calls them: an
    admin-only ``/-/batches`` API whose create answers 202 with an ID the gateway picks, and whose
    cancel answers with the ID and status only. The stub model never finishes, so a batch stays in
    progress until it is cancelled. Any other path gets the router's 404. The synthetic admin is
    the client's key as the SDK sends it. `first` is how the first create ends: "stored-502" and
    "stored-timeout" start the batch and lose the answer."""

    def __init__(self, first: str | None = None) -> None:
        self.first = first
        self.batches: dict[str, dict] = {}
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(f"{request.method} {path}")
        match = re.fullmatch(r"/-/batches(?:/([^/]+)(/cancel)?)?", path)
        known = match and (
            (request.method == "POST" and match.group(1) is None)
            or (request.method == "GET" and match.group(1) and not match.group(2))
            or (request.method == "POST" and match.group(2))
        )
        if not known:
            return httpx.Response(404, json={"error": {"message": "Unknown endpoint: " + path}})
        if request.headers.get("authorization") != f"Bearer {ADMIN_TOKEN}":
            return httpx.Response(401, json={"error": {"message": "admin token required"}})
        if match.group(1) is None:
            body = json.loads(request.content)
            batch_id = f"batch_{uuid.uuid4().hex}"
            self.batches[batch_id] = {"batch_id": batch_id, "status": "processing", "total": len(body["requests"])}
            if len(self.batches) == 1 and self.first == "stored-502":
                return httpx.Response(502, json={"error": {"message": "upstream reset"}}, headers={"retry-after": "0"})
            if len(self.batches) == 1 and self.first == "stored-timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            return httpx.Response(202, json=self.batches[batch_id])
        batch = self.batches.get(match.group(1))
        if batch is None:
            return httpx.Response(404, json={"error": {"message": "batch not found"}})
        if match.group(2):
            batch["status"] = "cancelled"
            return httpx.Response(200, json={"batch_id": batch["batch_id"], "status": batch["status"]})
        return httpx.Response(200, json=batch)


class TestPropertyAccess:
    def test_models_property(self) -> None:
        client = AgentCC(api_key="sk-test", base_url="http://localhost:8080")
        assert type(client.models).__qualname__ == "Models"

    def test_models_cached(self) -> None:
        client = AgentCC(api_key="sk-test", base_url="http://localhost:8080")
        assert client.models is client.models

    def test_batches_property(self) -> None:
        client = AgentCC(api_key="sk-test", base_url="http://localhost:8080")
        assert type(client.batches).__qualname__ == "Batches"

    def test_async_models_property(self) -> None:
        client = AsyncAgentCC(api_key="sk-test", base_url="http://localhost:8080")
        assert type(client.models).__qualname__ == "AsyncModels"

    def test_async_batches_property(self) -> None:
        client = AsyncAgentCC(api_key="sk-test", base_url="http://localhost:8080")
        assert type(client.batches).__qualname__ == "AsyncBatches"


class TestModels:
    @respx.mock
    def test_list_models(self) -> None:
        respx.get("http://gateway.test/v1/models").respond(200, json=MODELS_LIST_RESPONSE)
        client = AgentCC(api_key="sk-test", base_url="http://gateway.test")
        result = client.models.list()
        assert type(result).__qualname__ == "ModelList"
        assert len(result.data) == 2
        assert result.data[0].id == "gpt-4o"

    @respx.mock
    def test_retrieve_model(self) -> None:
        respx.get("http://gateway.test/v1/models/gpt-4o").respond(200, json=MODEL_RESPONSE)
        client = AgentCC(api_key="sk-test", base_url="http://gateway.test")
        result = client.models.retrieve("gpt-4o")
        assert type(result).__qualname__ == "Model"
        assert result.id == "gpt-4o"


class TestBatches:
    def test_create_retrieve_and_cancel_one_batch(self) -> None:
        gateway = _BatchGateway()
        http = httpx.Client(transport=httpx.MockTransport(gateway))
        client = AgentCC(api_key=ADMIN_TOKEN, base_url="http://gateway.test", max_retries=0, http_client=http)
        created = client.batches.create(requests=BATCH_REQUESTS)
        assert created.agentcc.http_response.status_code == 202
        assert created.batch_id in gateway.batches and created.total == 1
        retrieved = client.batches.retrieve(created.batch_id)
        assert retrieved.batch_id == created.batch_id and retrieved.status == "processing"
        cancelled = client.batches.cancel(created.batch_id)
        assert isinstance(cancelled, BatchCancelResponse)
        assert cancelled.batch_id == created.batch_id and cancelled.status == "cancelled"
        assert gateway.batches[created.batch_id]["status"] == "cancelled"
        assert gateway.paths == [
            "POST /-/batches",
            f"GET /-/batches/{created.batch_id}",
            f"POST /-/batches/{created.batch_id}/cancel",
        ]

    @respx.mock
    def test_create_and_retrieve_require_total(self) -> None:
        base = "https://gateway.test"
        body = {"batch_id": "batch-1", "status": "processing"}
        respx.post(f"{base}/-/batches").respond(202, json=body)
        respx.get(f"{base}/-/batches/batch-1").respond(200, json=body)
        client = AgentCC(api_key=ADMIN_TOKEN, base_url=base)
        with pytest.raises(APIStatusError, match="total: Field required"):
            client.batches.create(requests=BATCH_REQUESTS)
        with pytest.raises(APIStatusError, match="total: Field required"):
            client.batches.retrieve("batch-1")

    @pytest.mark.parametrize("first, error", [("stored-502", BadGatewayError), ("stored-timeout", APITimeoutError)])
    def test_create_whose_answer_is_lost_starts_one_batch(self, first: str, error: type) -> None:
        gateway = _BatchGateway(first)
        http = httpx.Client(transport=httpx.MockTransport(gateway))
        client = AgentCC(api_key=ADMIN_TOKEN, base_url="http://gateway.test", max_retries=2, http_client=http)
        with pytest.raises(error):  # the gateway may have started it before the answer was lost
            client.batches.create(requests=BATCH_REQUESTS)
        assert len(gateway.batches) == 1
        assert gateway.paths == ["POST /-/batches"]


class TestAsyncBatches:
    @pytest.mark.anyio
    async def test_async_create_retrieve_and_cancel_one_batch(self) -> None:
        gateway = _BatchGateway()
        http = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
        client = AsyncAgentCC(api_key=ADMIN_TOKEN, base_url="http://gateway.test", max_retries=0, http_client=http)
        created = await client.batches.create(requests=BATCH_REQUESTS)
        assert created.agentcc.http_response.status_code == 202
        assert created.batch_id in gateway.batches and created.total == 1
        retrieved = await client.batches.retrieve(created.batch_id)
        assert retrieved.batch_id == created.batch_id and retrieved.status == "processing"
        cancelled = await client.batches.cancel(created.batch_id)
        assert isinstance(cancelled, BatchCancelResponse)
        assert cancelled.batch_id == created.batch_id and cancelled.status == "cancelled"
        assert gateway.batches[created.batch_id]["status"] == "cancelled"
        assert gateway.paths == [
            "POST /-/batches",
            f"GET /-/batches/{created.batch_id}",
            f"POST /-/batches/{created.batch_id}/cancel",
        ]

    @pytest.mark.parametrize("first, error", [("stored-502", BadGatewayError), ("stored-timeout", APITimeoutError)])
    @pytest.mark.anyio
    async def test_async_create_whose_answer_is_lost_starts_one_batch(self, first: str, error: type) -> None:
        gateway = _BatchGateway(first)
        http = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
        client = AsyncAgentCC(api_key=ADMIN_TOKEN, base_url="http://gateway.test", max_retries=2, http_client=http)
        with pytest.raises(error):  # the gateway may have started it before the answer was lost
            await client.batches.create(requests=BATCH_REQUESTS)
        assert len(gateway.batches) == 1
        assert gateway.paths == ["POST /-/batches"]


class TestAsyncModels:
    @respx.mock
    @pytest.mark.anyio
    async def test_async_list_models(self) -> None:
        respx.get("http://gateway.test/v1/models").respond(200, json=MODELS_LIST_RESPONSE)
        client = AsyncAgentCC(api_key="sk-test", base_url="http://gateway.test")
        result = await client.models.list()
        assert len(result.data) == 2

    @respx.mock
    @pytest.mark.anyio
    async def test_async_retrieve_model(self) -> None:
        respx.get("http://gateway.test/v1/models/gpt-4o").respond(200, json=MODEL_RESPONSE)
        client = AsyncAgentCC(api_key="sk-test", base_url="http://gateway.test")
        result = await client.models.retrieve("gpt-4o")
        assert result.id == "gpt-4o"
