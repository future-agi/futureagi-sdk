"""Explicit KB names passed to update_kb always resolve against current server state."""

from __future__ import annotations

import json
import socket
import uuid
from contextlib import ExitStack
from unittest.mock import patch

import pytest
import requests
from fi.kb.client import KnowledgeBase
from fi.kb.types import KnowledgeBaseConfig
from fi.utils.errors import SDKException

EXACT_ID = str(uuid.UUID("11111111-1111-1111-1111-111111111111"))
OTHER_ID = str(uuid.UUID("22222222-2222-2222-2222-222222222222"))


@pytest.fixture(autouse=True)
def no_egress(monkeypatch):
    def deny_network(*args, **kwargs):
        raise AssertionError("KB update resolution tests must not use the network")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)


def _list_payload(rows: list[tuple[str, str]]) -> dict:
    return {"result": {"table_data": [{"name": name, "id": kb_id} for name, kb_id in rows]}}


def _patch_response(payload: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.url = "https://example.test/model-hub/knowledge-base/"
    response.request = requests.Request("PATCH", response.url).prepare()
    response.encoding = "utf-8"
    response._content = json.dumps({"status": True, "result": payload}).encode("utf-8")
    return response


def _client_with_cached(name: str = "product_docs", kb_id: str = EXACT_ID) -> KnowledgeBase:
    client = KnowledgeBase(
        fi_api_key="synthetic-api",
        fi_secret_key="synthetic-secret",
        fi_base_url="https://example.test",
    )
    client.kb = KnowledgeBaseConfig(id=uuid.UUID(kb_id), name=name, files=[])
    return client


@pytest.mark.parametrize(
    "names",
    [[], ["product_docs_archive"], ["PRODUCT_DOCS"], ["product_docs", "product_docs"]],
    ids=["missing", "substring", "different_case", "ambiguous"],
)
def test_cached_update_rejects_nonunique_current_name(names):
    client = _client_with_cached()
    cached = client.kb
    rows = list(zip(names, [EXACT_ID, OTHER_ID]))

    try:
        with ExitStack() as stack:
            lookup = stack.enter_context(patch.object(client, "request", return_value=_list_payload(rows)))
            upload = stack.enter_context(patch.object(client, "_upload", return_value=_patch_response({})))
            with pytest.raises(SDKException, match="product_docs"):
                client.update_kb("product_docs", new_name="renamed")

        lookup.assert_called_once()
        assert lookup.call_args.kwargs["config"].params == {"search": "product_docs"}
        upload.assert_not_called()
        assert client.kb is cached
        assert (str(cached.id), cached.name) == (EXACT_ID, "product_docs")
    finally:
        client.close()


def test_cached_update_selects_current_owner_of_reused_name():
    client = _client_with_cached()
    cached = client.kb
    rows = [("product_docs_archive", EXACT_ID), ("product_docs", OTHER_ID)]

    try:
        with ExitStack() as stack:
            lookup = stack.enter_context(patch.object(client, "request", return_value=_list_payload(rows)))
            upload = stack.enter_context(
                patch.object(client, "_upload", return_value=_patch_response({"name": "renamed"}))
            )
            assert client.update_kb("product_docs", new_name="renamed") is client

        assert upload.call_args.args[3] == {"kb_id": OTHER_ID, "name": "renamed"}
        lookup.assert_called_once()
        assert lookup.call_args.kwargs["config"].params == {"search": "product_docs"}
        assert str(client.kb.id) == OTHER_ID
        assert client.kb.name == "renamed"
        assert (str(cached.id), cached.name) == (EXACT_ID, "product_docs")
    finally:
        client.close()
