"""Which server the clients use when FI_BASE_URL is missing, blank or set."""

from __future__ import annotations

import asyncio
import pickle
import socket

import httpx
import pytest
import requests
from fi import AsyncClient, Client, Sandboxes
from fi.annotations import Annotation
from fi.kb import KnowledgeBase
from fi.platform import APIConnectionError, FutureAGIError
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


# What an `except` line caught in 0.9.0, for a request of `fi.Client` (httpx) and of the older clients (requests).
HTTPX_ERRORS = (APIConnectionError, FutureAGIError, SDKException)
REQUESTS_ERRORS = (requests.exceptions.MissingSchema, requests.exceptions.RequestException, OSError, ValueError)


@pytest.mark.parametrize(
    ("call", "caught"),
    [
        (lambda: Client().datasets.list().to_list(), HTTPX_ERRORS),
        (lambda: Client().datasets.create(new_dataset_name="x"), HTTPX_ERRORS),
        (lambda: Client().request("GET", "/x/"), HTTPX_ERRORS),
        (lambda: Sandboxes().list(), HTTPX_ERRORS),
        (lambda: asyncio.run(_list_datasets_async()), HTTPX_ERRORS),
        (lambda: Prompt.get_template_by_name("x"), REQUESTS_ERRORS),
        (lambda: AnnotationQueue().list_queues(), REQUESTS_ERRORS),
        (lambda: Annotation().get_labels(), REQUESTS_ERRORS),
        (lambda: KnowledgeBase().create_kb("x"), (SDKException,)),
    ],
)
def test_a_request_with_a_blank_base_url_names_the_variable_and_is_not_sent(blank, call, caught):
    with pytest.raises(caught[0], match="^FI_BASE_URL is empty. Set it to the address of your server") as raised:
        call()
    assert [kind for kind in caught if not isinstance(raised.value, kind)] == []


def test_a_program_with_its_own_prompt_text_goes_on_with_a_blank_base_url(blank):
    try:
        text = Prompt.get_template_by_name("greeting").compile(who="you")
    except requests.exceptions.RequestException:
        text = "own text"
    assert text == "own text"


def test_the_error_of_the_older_clients_is_an_sdk_error_and_can_be_pickled(blank):
    with pytest.raises(EmptyBaseURLError) as raised:
        AnnotationQueue().list_queues()
    error = raised.value
    assert isinstance(error, SDKException) and error.request is None and error.response is None
    copy = pickle.loads(pickle.dumps(error))
    assert (type(copy), str(copy), copy.get_error_code()) == (type(error), str(error), "EMPTY_BASE_URL")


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
