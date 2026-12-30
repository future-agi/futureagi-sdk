"""Which server the clients use when FI_BASE_URL is missing, blank or set."""

from __future__ import annotations

import asyncio
import socket

import httpx
import pytest
from fi import AsyncClient, Client
from fi.kb import KnowledgeBase
from fi.platform import APIConnectionError
from fi.prompt import Prompt, PromptTemplate, UserMessage
from fi.queues import AnnotationQueue
from fi.utils.errors import EmptyBaseURLError, SDKException

KEYS = {"FI_API_KEY": "k", "FI_SECRET_KEY": "s"}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)


@pytest.fixture(params=["", "  "])
def blank(monkeypatch, request):
    """FI_BASE_URL is blank, and a lookup of any server fails the test."""

    def refuse(host, *args, **kwargs):
        pytest.fail(f"asked for the address of {host}")

    monkeypatch.setenv("FI_BASE_URL", request.param)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


async def _list_datasets_async():
    async with AsyncClient() as client:
        await client.datasets.list().to_list()


@pytest.mark.parametrize(
    ("call", "error"),
    [
        (lambda: Client().datasets.list().to_list(), APIConnectionError),
        (lambda: Client().datasets.create(new_dataset_name="x"), APIConnectionError),
        (lambda: asyncio.run(_list_datasets_async()), APIConnectionError),
        (lambda: AnnotationQueue().list_queues(), EmptyBaseURLError),
        (lambda: KnowledgeBase().create_kb("x"), EmptyBaseURLError),
    ],
)
def test_a_request_with_a_blank_base_url_names_the_variable_and_is_not_sent(blank, call, error):
    with pytest.raises(error, match="^FI_BASE_URL is empty. Set it to the address of your server"):
        call()
    assert issubclass(EmptyBaseURLError, SDKException) and issubclass(EmptyBaseURLError, ValueError)


def test_what_needs_no_server_works_with_a_blank_base_url(blank):
    prompt = Prompt(template=PromptTemplate(name="greeting", messages=[UserMessage(content="hi {{who}}")]))
    assert prompt.compile(who="you") == [{"role": "user", "content": "hi you"}]


def test_a_blank_base_url_leaves_the_address_of_the_callers_http_client(monkeypatch):
    monkeypatch.setenv("FI_BASE_URL", "")
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"status": True, "result": {}})

    with httpx.Client(base_url="https://own.example.test", transport=httpx.MockTransport(answer)) as http:
        Client(http_client=http).request("GET", "/x/")
    assert seen == ["https://own.example.test/x/"]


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
