"""Tests for HTTP 401/403 -> InvalidAuthError parity and credential redaction checks."""

from __future__ import annotations

import json
from types import SimpleNamespace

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
from fi.prompt import Prompt
from fi.prompt.client import PromptResponseHandler, SimpleJsonResponseHandler
from fi.utils.errors import InvalidAuthError

API_KEY_SENTINEL = "fi_api_key_sentinel_9911"
SECRET_KEY_SENTINEL = "fi_secret_key_sentinel_8822"
BEARER_SENTINEL = "tok_sentinel_7733"
FORBIDDEN_KEY_SUBSTRINGS = (
    API_KEY_SENTINEL,
    SECRET_KEY_SENTINEL,
    BEARER_SENTINEL,
    "sentinel_9911",
    "sentinel_8822",
    "sentinel_7733",
)


def _echoed_auth_body() -> bytes:
    """Simulated auth failure body attempting to reflect caller credentials."""
    return json.dumps(
        {
            "detail": f"Invalid credentials {API_KEY_SENTINEL} / {SECRET_KEY_SENTINEL}",
            "message": f"Rejected Authorization Bearer {BEARER_SENTINEL}",
            "error": f"apiKey={API_KEY_SENTINEL}, secretKey={SECRET_KEY_SENTINEL}",
            "result": f"Bad key: {API_KEY_SENTINEL}",
        }
    ).encode("utf-8")


def _make_response(status_code: int, body: bytes | None = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = _echoed_auth_body() if body is None else body
    resp.encoding = "utf-8"
    resp.url = "https://api.futureagi.com/test/"
    resp.request = requests.Request("POST", resp.url).prepare()
    return resp


def _assert_zero_key_bytes(exc: InvalidAuthError) -> None:
    """Verify the raised InvalidAuthError contains zero credential or token bytes."""
    rendered = [str(exc), repr(exc), exc.get_message(), str(getattr(exc, "custom_message", "") or "")]
    for surface in rendered:
        for secret in FORBIDDEN_KEY_SUBSTRINGS:
            assert secret not in surface, f"unexpected credential fragment {secret!r} in {surface!r}"


def _make_prompt(monkeypatch: pytest.MonkeyPatch, status_code: int) -> Prompt:
    monkeypatch.setattr(requests.sessions.Session, "request", lambda *a, **kw: _make_response(status_code))
    template = SimpleNamespace(
        id="tmpl-1",
        name="my-template",
        version="v1",
        metadata=None,
        variable_names={},
        evaluation_configs=None,
        placeholders={},
        model_configuration=SimpleNamespace(
            model_name="m",
            temperature=0,
            max_tokens=None,
            top_p=0,
            frequency_penalty=0,
            presence_penalty=0,
        ),
    )
    prompt = Prompt(
        template=template,
        fi_api_key=API_KEY_SENTINEL,
        fi_secret_key=SECRET_KEY_SENTINEL,
        fi_base_url="https://api.futureagi.com",
        timeout=2,
    )
    monkeypatch.setattr(prompt, "_current_version_is_draft", lambda: True)
    monkeypatch.setattr(prompt, "_prepare_messages_and_placeholders", lambda: ([], {}))
    return prompt


_SIXTEEN_AUTH_CASES = [
    ("01-annotation-bulk-handler-401", 401, lambda _m: _AnnotationResponseHandler.parse(_make_response(401))),
    ("02-annotation-bulk-handler-403", 403, lambda _m: _AnnotationResponseHandler.parse(_make_response(403))),
    (
        "03-annotation-get-labels-401",
        401,
        lambda _m: Annotation(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).get_labels(),
    ),
    (
        "04-annotation-get-labels-403",
        403,
        lambda _m: Annotation(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).get_labels(),
    ),
    (
        "05-annotation-list-projects-401",
        401,
        lambda _m: Annotation(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).list_projects(),
    ),
    (
        "06-annotation-list-projects-403",
        403,
        lambda _m: Annotation(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).list_projects(),
    ),
    (
        "07-annotation-log-401",
        401,
        lambda _m: Annotation(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).log_annotations(pd.DataFrame([{"context.span_id": "sp-1", "annotation.notes": "ok"}])),
    ),
    (
        "08-annotation-log-403",
        403,
        lambda _m: Annotation(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).log_annotations(pd.DataFrame([{"context.span_id": "sp-1", "annotation.notes": "ok"}])),
    ),
    ("09-kb-handler-401", 401, lambda _m: KBResponseHandler.parse(_make_response(401))),
    ("10-kb-handler-403", 403, lambda _m: KBResponseHandler.parse(_make_response(403))),
    (
        "11-kb-init-lookup-401",
        401,
        lambda _m: KnowledgeBase(
            kb_name="my-kb",
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ),
    ),
    (
        "12-kb-delete-name-403",
        403,
        lambda _m: KnowledgeBase(
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
        ).delete_kb(kb_names="my-kb"),
    ),
    (
        "13-prompt-get-by-name-401",
        401,
        lambda _m: Prompt.get_template_by_name(
            "my-template",
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
            ttl_sec=0,
        ),
    ),
    (
        "14-prompt-get-by-name-403",
        403,
        lambda _m: Prompt.get_template_by_name(
            "my-template",
            fi_api_key=API_KEY_SENTINEL,
            fi_secret_key=SECRET_KEY_SENTINEL,
            fi_base_url="https://api.futureagi.com",
            ttl_sec=0,
        ),
    ),
    ("15-prompt-commit-401", 401, lambda m: _make_prompt(m, 401).commit_current_version("msg")),
    ("16-prompt-save-draft-403", 403, lambda m: _make_prompt(m, 403).save_current_draft()),
]


@pytest.mark.parametrize("case_name,status,invoke", _SIXTEEN_AUTH_CASES, ids=[c[0] for c in _SIXTEEN_AUTH_CASES])
def test_16_case_invalid_auth_parity_zero_key_bytes(monkeypatch: pytest.MonkeyPatch, case_name: str, status: int, invoke):
    """All 16 auth failure paths raise InvalidAuthError with 0 key bytes echoed."""
    monkeypatch.setattr(requests.sessions.Session, "request", lambda *a, **kw: _make_response(status))
    with pytest.raises(InvalidAuthError) as exc_info:
        invoke(monkeypatch)
    _assert_zero_key_bytes(exc_info.value)


@pytest.mark.parametrize("status", [401, 403])
def test_annotation_and_prompt_handlers_raise_invalid_auth(status: int):
    resp = _make_response(status)
    for handler_cls in (
        _AnnotationResponseHandler,
        _AnnotationLabelsResponseHandler,
        _ProjectsResponseHandler,
        KBResponseHandler,
        PromptResponseHandler,
        SimpleJsonResponseHandler,
    ):
        with pytest.raises(InvalidAuthError) as exc_info:
            handler_cls.parse(resp)
        _assert_zero_key_bytes(exc_info.value)


def test_kb_mutation_methods_propagate_invalid_auth_instead_of_not_found(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        requests.sessions.Session,
        "request",
        lambda *a, **kw: _make_response(401),
    )
    kb = KnowledgeBase(
        fi_api_key=API_KEY_SENTINEL,
        fi_secret_key=SECRET_KEY_SENTINEL,
        fi_base_url="https://api.futureagi.com",
    )
    with pytest.raises(InvalidAuthError) as e1:
        kb.delete_kb(kb_names="my-kb")
    with pytest.raises(InvalidAuthError) as e2:
        kb.delete_files_from_kb(kb_name="my-kb", file_names=["a.txt"])
    with pytest.raises(InvalidAuthError) as e3:
        kb.update_kb(kb_name="my-kb", new_name="other")
    for err in (e1.value, e2.value, e3.value):
        _assert_zero_key_bytes(err)
