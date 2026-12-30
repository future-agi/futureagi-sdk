"""Annotation.log_annotations sends every cell or says why not, and queue lists end."""

import json

import numpy as np
import pandas as pd
import pytest
import requests

from fi.annotations import Annotation, AnnotationLabel
from fi.annotations import annotation as annotation_module
from fi.annotations.types import BulkAnnotationResponse, Project
from fi.queues import AnnotationQueue

KEYS = {"fi_api_key": "k", "fi_secret_key": "s", "fi_base_url": "https://api.example.test"}
LABELS = [
    AnnotationLabel(id="l-text", name="quality", type="text"),
    AnnotationLabel(id="l-cat", name="category", type="categorical"),
    AnnotationLabel(id="l-star", name="tone.v1.2", type="star"),
    AnnotationLabel(id="l-thumb", name="helpful", type="thumbs_up_down"),
]


@pytest.fixture
def client(monkeypatch):
    client = Annotation(**KEYS)
    client.sent = []
    client.label_requests = []

    def request(config, response_handler=None):
        client.sent.extend(config.json["records"])
        counts = dict.fromkeys(
            ["annotations_created", "annotations_updated", "notes_created", "succeeded_count", "errors_count", "warnings_count"], 0
        )
        return BulkAnnotationResponse(message="ok", **counts)

    def get_labels(*, project_id=None, timeout=None):
        client.label_requests.append(project_id)
        return LABELS

    monkeypatch.setattr(client, "request", request)
    monkeypatch.setattr(client, "get_labels", get_labels)
    return client


def _frame(**columns):
    return pd.DataFrame({"context.span_id": ["s1", "s2"], **{name.replace("__", "."): value for name, value in columns.items()}})


def test_a_categorical_annotation_takes_one_or_several_options(client):
    client.log_annotations(_frame(annotation__category__label=["good", ["good", "short"]]))
    assert [record["annotations"][0]["value_str_list"] for record in client.sent] == [["good"], ["good", "short"]]


def test_a_label_name_may_contain_dots(client):
    frame = _frame()
    frame["annotation.tone.v1.2.rating"] = [4, 5]
    client.log_annotations(frame)
    assert client.sent[0]["annotations"] == [{"annotation_label_id": "l-star", "value_float": 4.0}]


def test_each_label_is_looked_up_once(client):
    client.log_annotations(_frame(annotation__quality__text=["a", "b"], annotation__category__label=["x", "y"]))
    assert len(client.label_requests) == 2


@pytest.mark.parametrize(
    ("values", "expected"),
    [([True, False], [True, False]), (["up", "down"], [True, False]), (["True", "False"], [True, False]), ([np.bool_(True), np.bool_(False)], [True, False]), (["1", "0"], [True, False]), (["Yes", "No"], [True, False]), ([1, 0], [True, False])],
    ids=["bool", "up-down", "text", "numpy", "digits", "yes-no", "numbers"],
)
def test_thumbs_down_is_never_sent_as_up(client, values, expected):
    client.log_annotations(_frame(annotation__helpful__thumbs=values))
    assert [record["annotations"][0]["value_bool"] for record in client.sent] == expected


@pytest.mark.parametrize(
    ("frame", "message"),
    [
        (_frame(annotation__quality__txt=["a", "b"]), "Unknown annotation column 'annotation.quality.txt'"),
        (_frame(annotation__helpful__thumbs=["yes!", "no"]), "'yes', 'no', '1' or '0', not 'yes!'"),
        (_frame(annotation__missing__text=["a", "b"]), "No annotation label found for name 'missing'"),
    ],
    ids=["unknown-type", "unknown-thumb", "unknown-label"],
)
def test_a_frame_that_cannot_be_logged_is_refused_before_anything_is_sent(client, frame, message):
    with pytest.raises(ValueError) as error:
        client.log_annotations(frame)
    assert message in str(error.value)
    assert client.sent == []


def test_a_project_is_found_by_its_exact_name(client, monkeypatch):
    names = [*(f"checkout-{i}" for i in range(100)), "checkout"]
    projects = [Project(id=f"p-{name}", name=name) for name in names]
    monkeypatch.setattr(
        client, "list_projects",
        lambda *, name, page_number, page_size: projects[page_number * page_size : (page_number + 1) * page_size],
    )
    client.log_annotations(_frame(annotation__quality__text=["a", None]), project_name="checkout")
    assert client.label_requests == ["p-checkout"]


@pytest.mark.parametrize(
    ("names", "wanted", "found"),
    [
        (["My Project"], "my project", "My Project"),
        (["My Project", "My Project 2"], "my project", "My Project"),
        (["Checkout (prod)"], "checkout", "Checkout (prod)"),
        (["Demo", "demo"], "demo", "demo"),
        ([], "demo", "Project 'demo' not found"),
        (["Demo", "DEMO"], "demo", "Multiple projects found for 'demo'"),
        (["demo-1", "demo-2"], "demo", "Multiple projects found for 'demo'"),
    ],
)
def test_a_project_name_may_differ_in_case_or_be_a_unique_part(client, monkeypatch, names, wanted, found):
    # As the server: every project whose name contains the text, in any case.
    monkeypatch.setattr(
        client, "list_projects",
        lambda *, name, page_number, page_size: [Project(id=f"p-{n}", name=n) for n in names if name.lower() in n.lower()],
    )
    frame = _frame(annotation__quality__text=["a", None])
    if found in names:
        client.log_annotations(frame, project_name=wanted)
        assert client.label_requests == [f"p-{found}"]
    else:
        with pytest.raises(ValueError, match=found):
            client.log_annotations(frame, project_name=wanted)


@pytest.fixture
def warnings(monkeypatch):
    found = []
    monkeypatch.setattr(annotation_module.logger, "warning", lambda message, *args: found.append(message % args))
    return found


@pytest.mark.parametrize(
    ("column", "values"),
    [
        ("annotation.reviewer", ["ana", "bo"]),
        ("annotation.quality", ["a", "b"]),
        ("annotation.updated.at.utc", ["2026-01-01", None]),
        ("annotation.updated.at.text", ["2026-01-01", "2026-01-02"]),
        ("annotation.quality.txt", [None, None]),
    ],
)
def test_a_column_that_is_not_one_of_a_label_is_left_out_with_a_warning(client, warnings, column, values):
    frame = _frame(annotation__quality__text=["a", "b"])
    frame[column] = values
    client.log_annotations(frame)
    assert [record["annotations"] for record in client.sent] == [
        [{"annotation_label_id": "l-text", "value": value}] for value in ("a", "b")
    ]
    assert len(warnings) == 1 and warnings[0].startswith(f"Not sent: {column}. ")


@pytest.mark.parametrize(
    ("frame", "warned"),
    [
        (pd.DataFrame(), False),
        (pd.DataFrame([]), False),
        (pd.DataFrame(columns=["context.span_id", "annotation.quality.text"]), False),
        (pd.DataFrame({"span": ["s1"], "annotation.quality.text": ["a"]}), True),
    ],
    ids=["empty", "empty-list", "no-rows", "no-span-column"],
)
def test_a_frame_without_spans_logs_nothing(client, warnings, frame, warned):
    result = client.log_annotations(frame)
    assert (result.annotations_created, result.errors_count, client.sent) == (0, 0, [])
    assert bool(warnings) is warned


def test_notes_of_one_label_are_left_out_with_a_warning(client, warnings):
    client.log_annotations(_frame(annotation__quality__text=["a", "b"], annotation__quality__notes=["n", None]))
    assert [record["annotations"][0]["value"] for record in client.sent] == ["a", "b"]
    assert warnings == ["Not sent: annotation.quality.notes. Notes go in the column 'annotation.notes'."]


def test_a_categorical_cell_may_be_an_array(client):
    client.log_annotations(_frame(annotation__category__label=[np.array(["x", "y"]), "z"]))
    assert [record["annotations"][0]["value_str_list"] for record in client.sent] == [["x", "y"], ["z"]]


# ----------------------------------------------------------------- queues


@pytest.fixture
def queue(monkeypatch):
    """A queue client; ``queue.answer(status, body)`` sets the server's answer."""
    client = AnnotationQueue(**KEYS)
    client.requests = []

    def answer(status, body):
        def send(self, method, url, headers, params, payload, data, files, timeout):
            request = requests.Request(method, url, params=params).prepare()
            client.requests.append(request)
            response = requests.Response()
            response.status_code, response.url, response.request = status, request.url, request
            response._content = b"" if body is None else json.dumps(body).encode()
            return response

        monkeypatch.setattr("fi.api.auth.HttpClient._send", send)

    client.answer = answer
    return client


def test_delete_label_accepts_an_answer_without_a_body(queue):
    queue.answer(204, None)
    assert queue.delete_label("l-1") == {"deleted": True}


@pytest.mark.parametrize("read", [lambda queue, page: queue.list_items("q-1", page=page), lambda queue, page: queue.list_queues(page=page)])
def test_a_page_past_the_last_one_is_empty(queue, read):
    # The server answers with its last page instead.
    queue.answer(200, {"results": [{"id": "i-1", "name": "n"}], "total_pages": 1, "current_page": 1})
    assert len(read(queue, 1)) == 1
    assert read(queue, 2) == []


def test_list_labels_asks_for_the_largest_page(queue):
    queue.answer(200, {"results": [{"id": "l-1", "name": "n", "type": "text"}]})
    assert [label.id for label in queue.list_labels(project_id="p-1")] == ["l-1"]
    assert "limit=500" in queue.requests[0].url and "project_id=p-1" in queue.requests[0].url
