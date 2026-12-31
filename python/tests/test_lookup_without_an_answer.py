"""A lookup by name that gets no answer raises the error of the connection. It does not say that the name was not found."""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pandas as pd
import pytest
import requests
from fi.annotations import Annotation
from fi.api import auth
from fi.datasets import Dataset, dataset
from fi.datasets.types import DatasetConfig
from fi.kb import KnowledgeBase
from fi.prompt import Prompt
from fi.prompt.types import PromptTemplate
from fi.queues import AnnotationQueue
from fi.utils.errors import SDKException

KEYS = {"fi_api_key": "synthetic-key", "fi_secret_key": "synthetic-secret"}
DATASET = {"id": "00000000-0000-4000-8000-000000000003", "name": "d", "model_type": "GenerativeLLM"}
ANNOTATIONS = pd.DataFrame([{"context.span_id": "s", "annotation.quality.text": "good"}])


@pytest.fixture(autouse=True)
def retries_follow_at_once(monkeypatch):
    for module in (auth, dataset):
        monkeypatch.setattr(module, "time", SimpleNamespace(**{**vars(time), "sleep": lambda _seconds: None}))


@pytest.fixture
def closed_url():
    """An address that refuses connections: the port is taken, and nothing listens on it."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        yield f"http://127.0.0.1:{taken.getsockname()[1]}"


@pytest.fixture
def serve():
    """Start a server that answers a GET with what ``answer(path)`` returns, or closes the connection for ``None``."""
    servers = []

    def start(answer):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = answer(self.path.split("?")[0])
                if body is None:
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _prompt(**options) -> Prompt:
    prompt = Prompt(**options)
    prompt.template = PromptTemplate(id=DATASET["id"], name="t", version="v1")
    return prompt


KNOWLEDGE_BASE_LOOKUPS = {
    "knowledge-base": lambda **options: KnowledgeBase("k", **options),
    "knowledge-base-update": lambda **options: KnowledgeBase(**options).update_kb("k", new_name="n"),
}
OTHER_LOOKUPS = {
    "prompt": lambda **options: Prompt.get_template_by_name("t", ttl_sec=0, **options),
    "prompt-create": lambda **options: Prompt(PromptTemplate(name="t"), **options).create(),
    "prompt-delete": lambda **options: Prompt.delete_template_by_name("t", **options),
    "prompt-label": lambda **options: Prompt(**options).get_label_by_name("production"),
    "prompt-label-of-a-version": lambda **options: _prompt(**options).remove_label("production", version="v1"),
    "prompt-label-by-names": lambda **options: Prompt.assign_label_to_template_version(
        template_name="t", version="v1", label="production", **options
    ),
    "queue": lambda **options: AnnotationQueue(**options)._get_queue_id_from_name("q"),
    "queue-label": lambda **options: AnnotationQueue(**options)._get_label_id_from_name("l"),
    "annotation-label": lambda **options: Annotation(**options).log_annotations(ANNOTATIONS),
    "annotation-project": lambda **options: Annotation(**options).log_annotations(ANNOTATIONS, project_name="p"),
    "dataset-column": lambda **options: Dataset(DatasetConfig(**DATASET), **options).get_column_id("c"),
}
CONNECTION_LOOKUPS = {**KNOWLEDGE_BASE_LOOKUPS, **OTHER_LOOKUPS}


@pytest.mark.parametrize("lookup", CONNECTION_LOOKUPS.values(), ids=CONNECTION_LOOKUPS)
def test_a_refused_connection_is_raised_as_it_is(closed_url, lookup):
    with pytest.raises(requests.ConnectionError) as raised:
        lookup(fi_base_url=closed_url, **KEYS)
    assert not isinstance(raised.value, SDKException)


@pytest.mark.parametrize("lookup", KNOWLEDGE_BASE_LOOKUPS.values(), ids=KNOWLEDGE_BASE_LOOKUPS)
def test_a_knowledge_base_lookup_that_is_cut_off_is_raised_as_it_is(serve, lookup):
    with pytest.raises(requests.ConnectionError):
        lookup(fi_base_url=serve(lambda path: None), **KEYS)


@pytest.mark.parametrize("lookup", KNOWLEDGE_BASE_LOOKUPS.values(), ids=KNOWLEDGE_BASE_LOOKUPS)
@pytest.mark.parametrize("body", [b"<html>Sign in</html>", b"{}", b"[]"], ids=["page", "no-result", "list"])
def test_an_answer_that_is_no_list_of_knowledge_bases_is_not_read_as_not_found(serve, lookup, body):
    with pytest.raises(SDKException, match="Could not look up the Knowledge Base 'k'") as raised:
        lookup(fi_base_url=serve(lambda path: body), **KEYS)
    assert raised.value.__cause__ is not None
    assert "not found" not in str(raised.value)


@pytest.mark.parametrize("lookup", KNOWLEDGE_BASE_LOOKUPS.values(), ids=KNOWLEDGE_BASE_LOOKUPS)
def test_a_knowledge_base_the_server_does_not_have_is_not_found(serve, lookup):
    empty = json.dumps({"status": True, "result": {"table_data": []}}).encode()
    with pytest.raises(SDKException, match="Knowledge Base with name 'k' not found"):
        lookup(fi_base_url=serve(lambda path: empty), **KEYS)


def test_a_dataset_lookup_wraps_the_error_and_does_not_say_not_found(closed_url):
    with pytest.raises(dataset.DatasetError) as raised:
        Dataset.get_dataset_config("d", fi_base_url=closed_url, **KEYS)
    assert not isinstance(raised.value, dataset.DatasetNotFoundError)
    assert isinstance(raised.value.__context__, requests.ConnectionError)


@pytest.mark.parametrize("evaluations", [None, b'{"result": []}'], ids=["no-answer", "none"])
def test_an_optimization_tells_no_answer_from_no_evaluations(serve, evaluations):
    column = {"id": "00000000-0000-4000-8000-000000000005", "name": "c", "data_type": "text", "is_visible": True}
    table = {"column_config": [column], "table": []}

    def answer(path):
        return json.dumps({"result": table}).encode() if "get-dataset-table" in path else evaluations

    client = Dataset(DatasetConfig(**DATASET), fi_base_url=serve(answer), **KEYS)
    with pytest.raises(Exception) as raised:
        client.add_optimization("o", "c")
    if evaluations is None:
        assert isinstance(raised.value, requests.ConnectionError)
    else:
        assert type(raised.value) is dataset.DatasetError
        assert "found for optimization in dataset 'd'" in str(raised.value)
