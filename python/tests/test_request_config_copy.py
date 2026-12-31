"""A copied RequestConfig sends the body that its `update` names, as `json` or as `json_body`."""

import json
from unittest.mock import patch

import pytest
from requests import Response
from requests_futures.sessions import FuturesSession

from fi.api.auth import HttpClient
from fi.api.types import HttpMethod, RequestConfig

URL = "https://example.invalid/items"
OLD, NEW = {"v": "old"}, {"v": "new"}


def _sent(config: RequestConfig) -> object:
    with FuturesSession() as session, patch.object(session, "send", return_value=Response()) as send:
        session.trust_env = False
        HttpClient(base_url=URL, session=session).request(config)
    body = send.call_args.args[0].body
    return json.loads(body) if body else None


@pytest.mark.parametrize("name", ["json", "json_body"])
@pytest.mark.parametrize(
    "copied",
    [
        lambda config, update: config.model_copy(update=update),
        lambda config, update: config.model_copy(update=update, deep=True),
        pytest.param(lambda config, update: config.copy(update=update), marks=pytest.mark.filterwarnings("ignore:The `copy` method")),
    ],
    ids=["model_copy", "deep", "copy"],
)
def test_a_copy_sends_the_new_body(copied, name):
    config = RequestConfig(method=HttpMethod.POST, url=URL, json=OLD)
    changed = copied(config, {name: NEW, "timeout": 5})
    assert _sent(changed) == NEW
    assert (changed.json, changed.timeout) == (NEW, 5)
    assert changed.model_dump()["json"] == NEW
    assert _sent(config) == OLD


def test_a_copy_without_a_new_body_keeps_the_old_one():
    config = RequestConfig(method=HttpMethod.POST, url=URL, json=OLD)
    assert _sent(config.model_copy()) == OLD
    assert _sent(config.model_copy(update={"timeout": 5})) == OLD


def test_a_copy_can_remove_the_body():
    config = RequestConfig(method=HttpMethod.GET, url=URL, json=OLD)
    assert _sent(config.model_copy(update={"json": None})) is None
