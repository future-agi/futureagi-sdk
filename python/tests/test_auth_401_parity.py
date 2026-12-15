"""Tests for OME-96 HTTP 401 -> InvalidAuthError parity in Annotations and KnowledgeBase."""

from __future__ import annotations

import pandas as pd
import pytest
import requests
from fi.annotations.annotation import (
    Annotation,
    _AnnotationLabelsResponseHandler,
    _AnnotationResponseHandler,
    _ProjectsResponseHandler,
)
from fi.kb.client import KBResponseHandler, KnowledgeBase
from fi.utils.errors import InvalidAuthError


def _make_response(status_code: int, body: bytes = b'{"detail": "Authentication credentials were not provided."}') -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = body
    resp.encoding = "utf-8"
    resp.url = "https://api.futureagi.com/test/"
    resp.request = requests.Request("GET", resp.url).prepare()
    return resp


@pytest.mark.parametrize("status", [401, 403])
def test_annotation_response_handlers_raise_invalid_auth(status: int):
    resp = _make_response(status)
    for handler_cls in (_AnnotationResponseHandler, _AnnotationLabelsResponseHandler, _ProjectsResponseHandler):
        with pytest.raises(InvalidAuthError):
            handler_cls.parse(resp)


def test_annotations_client_methods_propagate_invalid_auth_on_401(monkeypatch):
    client = Annotation(
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url="https://api.futureagi.com",
    )
    monkeypatch.setattr(requests.sessions.Session, "request", lambda *a, **kw: _make_response(401))

    with pytest.raises(InvalidAuthError):
        client.get_labels()
    with pytest.raises(InvalidAuthError):
        client.list_projects()
    df = pd.DataFrame([{"context.span_id": "sp-1", "annotation.notes": "ok"}])
    with pytest.raises(InvalidAuthError):
        client.log_annotations(df)


@pytest.mark.parametrize("status", [401, 403])
def test_kb_response_handler_raises_invalid_auth(status: int):
    with pytest.raises(InvalidAuthError):
        KBResponseHandler.parse(_make_response(status))


def test_kb_name_lookup_propagates_invalid_auth_instead_of_not_found(monkeypatch):
    monkeypatch.setattr(
        requests.sessions.Session,
        "request",
        lambda *a, **kw: _make_response(401),
    )

    with pytest.raises(InvalidAuthError):
        KnowledgeBase(
            kb_name="my-kb",
            fi_api_key="k",
            fi_secret_key="s",
            fi_base_url="https://api.futureagi.com",
        )

    kb = KnowledgeBase(
        fi_api_key="k",
        fi_secret_key="s",
        fi_base_url="https://api.futureagi.com",
    )
    with pytest.raises(InvalidAuthError):
        kb.delete_kb(kb_names="my-kb")
    with pytest.raises(InvalidAuthError):
        kb.delete_files_from_kb(kb_name="my-kb", file_names=["a.txt"])
    with pytest.raises(InvalidAuthError):
        kb.update_kb(kb_name="my-kb", new_name="other")
