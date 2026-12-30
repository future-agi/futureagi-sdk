"""A refused ApiKey or RequestConfig says which field is wrong and why, without the value it was given."""

import copy
import json
import pickle
from typing import Optional

import pytest
from pydantic import BaseModel, ValidationError, field_validator
from pydantic_core import PydanticCustomError

from fi.api.types import ApiKey, HttpMethod, ModelProvider, RequestConfig

SECRET = "synthetic-secret-value"


@pytest.mark.parametrize(("model", "values", "field", "rule"), [
    (ApiKey, {"provider": "azure", "key": {"api_key": SECRET, "api_base": "x"}}, "key", "valid string"),
    (ApiKey, {"provider": "azure", "key": SECRET.encode() + b"\xff"}, "key", "valid"),
    (ApiKey, {"provider": SECRET, "key": "openai"}, "provider", "'openai'"),
    (RequestConfig, {"method": "POST", "url": "u", "json": [{"key": SECRET}]}, "json", "valid dictionary"),
    (RequestConfig, {"method": "GET", "url": "u", "headers": {"X-Api-Key": {"value": SECRET}}}, "headers", "valid string"),
    (RequestConfig, {"method": "GET", "url": "u", "data": SECRET}, "data", "valid dictionary"),
])
@pytest.mark.parametrize("create", [lambda model, values: model(**values), lambda model, values: model.model_validate(values)],
                         ids=["constructor", "model_validate"])
def test_a_validation_error_names_the_field_and_not_the_value(create, model, values, field, rule):
    with pytest.raises(ValidationError) as caught:
        create(model, values)
    error = caught.value
    assert error.title == model.__name__ and error.error_count() == 1
    (found,) = error.errors()
    assert found["loc"][0] == field and rule in found["msg"]
    assert field in str(error) and rule in str(error)
    for text in (str(error), repr(error), repr(error.errors()), error.json()):
        assert SECRET not in text


@pytest.mark.parametrize("rule", [
    PydanticCustomError("my_rule", "keys start with {prefix}", {"prefix": "sk-"}),
    PydanticCustomError("my_rule", "no {braces}"),
    PydanticCustomError("value_error", "a name that pydantic has too"),
    ValueError("no such key"),
    AssertionError("no such key"),
], ids=["custom", "custom without context", "custom with a pydantic name", "value", "assert"])
def test_a_rule_of_a_subclass_reads_as_in_any_pydantic_model(rule):
    class Rule(BaseModel):
        key: Optional[str] = None

        @field_validator("key")
        @classmethod
        def refuse(cls, value):
            raise rule

    class MyKey(Rule, ApiKey):
        pass

    with pytest.raises(ValidationError) as plain:
        Rule(key=SECRET)
    with pytest.raises(ValidationError) as caught:
        MyKey(key=SECRET)
    assert caught.value.errors(include_input=False) == plain.value.errors(include_input=False)
    assert SECRET in repr(plain.value.errors()) and SECRET not in repr(caught.value.errors())


def test_a_rule_of_pydantic_reads_as_in_any_pydantic_model():
    class Plain(BaseModel):
        key: Optional[str] = None

    for create in (lambda model: model(key=[SECRET]), lambda model: model.model_validate_json(json.dumps({"key": [SECRET]}))):
        with pytest.raises(ValidationError) as plain:
            create(Plain)
        with pytest.raises(ValidationError) as caught:
            create(ApiKey)
        assert caught.value.errors(include_input=False) == plain.value.errors(include_input=False)


@pytest.mark.parametrize(("text", "rule"), [
    ('{"key": "' + SECRET, "json_invalid"), (('{"key": "' + SECRET).encode(), "json_invalid"), ({"key": SECRET}, "json_type"),
], ids=["text", "bytes", "no text"])
@pytest.mark.parametrize("model", [ApiKey, RequestConfig])
def test_input_that_is_not_json_is_not_repeated(model, text, rule):
    with pytest.raises(ValidationError) as caught:
        model.model_validate_json(text)
    error = caught.value
    assert error.title == model.__name__ and [found["type"] for found in error.errors()] == [rule]
    assert "JSON" in str(error)
    for shown in (str(error), repr(error.errors()), error.json()):
        assert SECRET not in shown


def test_json_is_read_with_the_options_of_pydantic():
    assert ApiKey.model_validate_json('{"provider": "openai", "key": "k"}', strict=False).provider is ModelProvider.OPENAI
    with pytest.raises(ValidationError):
        RequestConfig.model_validate_json('{"method": "GET", "url": "u", "timeout": "5"}', strict=True)
    assert RequestConfig.model_validate_json('{"method": "GET", "url": "u", "timeout": "5"}').timeout == 5


def test_every_wrong_field_is_named():
    with pytest.raises(ValidationError) as caught:
        RequestConfig(method="FETCH", url=1, headers=SECRET)
    assert [found["loc"] for found in caught.value.errors()] == [("method",), ("url",), ("headers",)]
    assert SECRET not in str(caught.value.errors())


def test_right_values_are_kept():
    api_key = ApiKey(provider="openai", key=SECRET)
    assert (api_key.provider, api_key.key) == (ModelProvider.OPENAI, SECRET)
    assert ApiKey.model_validate(api_key) is api_key
    assert copy.deepcopy(api_key) == api_key == pickle.loads(pickle.dumps(api_key))
    config = RequestConfig(method="POST", url="u", json={"key": SECRET})
    assert (config.method, config.json) == (HttpMethod.POST, {"key": SECRET})
    assert RequestConfig(method="POST", url="u", json_body={"key": SECRET}).json == {"key": SECRET}
