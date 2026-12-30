"""Which server the clients use when FI_BASE_URL is missing, blank or set."""

from __future__ import annotations

import httpx
import pytest
from fi import AsyncClient, Client
from fi.datasets import Dataset
from fi.queues import AnnotationQueue
from fi.utils.errors import SDKException

KEYS = {"FI_API_KEY": "k", "FI_SECRET_KEY": "s"}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("blank", ["", "  "])
@pytest.mark.parametrize("client", [Client, AsyncClient, Dataset, AnnotationQueue])
def test_blank_base_url_is_refused_before_anything_is_sent(monkeypatch, client, blank):
    monkeypatch.setenv("FI_BASE_URL", blank)
    with pytest.raises(ValueError, match="FI_BASE_URL is empty") as caught:
        client()
    assert isinstance(caught.value, SDKException)


def test_missing_base_url_is_the_cloud(monkeypatch):
    monkeypatch.delenv("FI_BASE_URL", raising=False)
    assert Client()._transport.config.base_url == "https://api.futureagi.com"
    assert AnnotationQueue()._base_url == "https://api.futureagi.com"


def test_an_address_in_the_code_wins_over_a_blank_variable(monkeypatch):
    monkeypatch.setenv("FI_BASE_URL", "")
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, json={"status": True, "result": {}})

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        Client(base_url="https://own.example.test", http_client=http).request("POST", "/x/", body={})
    assert seen == ["own.example.test"]
    assert AnnotationQueue(fi_base_url="https://own.example.test")._base_url == "https://own.example.test"
