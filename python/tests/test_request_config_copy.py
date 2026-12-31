"""The body of a RequestConfig is its field `json`: for a copy, for a dump and for what a dump leaves out."""

import json
import subprocess
import sys
from unittest.mock import patch

import pytest
from pydantic import BaseModel
from requests import Response
from requests_futures.sessions import FuturesSession

from fi.api.auth import HttpClient
from fi.api.types import HttpMethod, RequestConfig

URL = "https://example.invalid/items"
OLD, NEW = {"v": "old"}, {"v": "new"}

pytestmark = pytest.mark.filterwarnings("ignore:The `(copy|dict)` method")


def _config(**kwargs) -> RequestConfig:
    return RequestConfig(method=HttpMethod.POST, url=URL, **{"json": OLD, **kwargs})


def _sent(config: RequestConfig) -> object:
    with FuturesSession() as session, patch.object(session, "send", return_value=Response()) as send:
        session.trust_env = False
        HttpClient(base_url=URL, session=session).request(config)
    body = send.call_args.args[0].body
    return json.loads(body) if body else None


@pytest.mark.parametrize(
    "copied",
    [
        lambda config, update: config.model_copy(update=update),
        lambda config, update: config.model_copy(update=update, deep=True),
        lambda config, update: config.copy(update=update),
    ],
    ids=["model_copy", "deep", "copy"],
)
def test_a_copy_sends_the_new_body(copied):
    config = _config()
    changed = copied(config, {"json": NEW, "timeout": 5})
    assert _sent(changed) == NEW
    assert (changed.json, changed.timeout) == (NEW, 5)
    assert changed.model_dump()["json"] == NEW
    assert _sent(config) == OLD


def test_a_copy_without_a_new_body_keeps_the_old_one():
    assert _sent(_config().model_copy()) == OLD
    assert _sent(_config().model_copy(update={"timeout": 5})) == OLD


def test_a_copy_can_remove_the_body():
    config = RequestConfig(method=HttpMethod.GET, url=URL, json=OLD)
    assert _sent(config.model_copy(update={"json": None})) is None


class _Job(BaseModel):
    request: RequestConfig


WITHOUT_BODY = {
    "model_dump": lambda config: config.model_dump(exclude={"json"}),
    "model_dump, by_alias=False": lambda config: config.model_dump(exclude={"json"}, by_alias=False),
    "model_dump, a part of the body": lambda config: config.model_dump(exclude={"json": {"v"}}),
    "model_dump, include": lambda config: config.model_dump(include={"url", "timeout"}),
    "model_dump_json": lambda config: config.model_dump_json(exclude={"json"}),
    "dict": lambda config: config.dict(exclude={"json"}),
    "copy": lambda config: config.copy(exclude={"json"}).model_dump(),
    "pairs": lambda config: {name: value for name, value in config if name != "json"},
    "inside another model": lambda config: _Job(request=config).model_dump(exclude={"request": {"json"}}),
}


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
@pytest.mark.parametrize("dump", WITHOUT_BODY.values(), ids=WITHOUT_BODY)
def test_the_body_can_be_left_out(dump):
    text = str(dump(_config(json={"v": "private"}, retry_attempts=7)))
    assert URL in text and "private" not in text


def test_the_body_has_one_name_everywhere():
    config = _config()
    names = ["method", "url", "headers", "params", "files", "data", "json", "timeout", "retry_attempts", "retry_delay"]
    assert [name for name in RequestConfig.model_fields if name in names] == names
    for dumped in (config.model_dump(), config.model_dump(by_alias=False), config.dict(), dict(config), _Job(request=config).model_dump()["request"]):
        assert dumped["json"] == OLD and "json_body" not in dumped
    assert config.model_dump(include={"json"}) == {"json": OLD}
    assert json.loads(config.model_dump_json(include={"json"})) == {"json": OLD}
    assert "json" in config.model_fields_set and "json" not in RequestConfig(method=HttpMethod.GET, url=URL).model_fields_set
    assert RequestConfig(method=HttpMethod.GET, url=URL).json == {}


def test_the_class_is_made_without_a_warning():
    code = "import warnings; warnings.simplefilter('error'); import fi.api.types as t; assert t.RequestConfig.model_fields['json']"
    subprocess.run([sys.executable, "-W", "error", "-c", code], check=True)
