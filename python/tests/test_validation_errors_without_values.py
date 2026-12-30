"""A refused ApiKey or RequestConfig says which field is wrong and why, without the value it was given."""

import copy
import json
import pickle
from typing import Any, Dict, List, Literal, Optional, Union

import pytest
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator
from pydantic_core import PydanticCustomError
from typing_extensions import Annotated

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
    # Strict JSON gives an enum as text.
    assert ApiKey.model_validate_json('{"provider": "openai"}', strict=True).provider is ModelProvider.OPENAI
    assert RequestConfig.model_validate_json('{"method": "GET", "url": "u"}', strict=True).method is HttpMethod.GET
    for refused in (lambda: ApiKey.model_validate({"provider": "openai"}, strict=True),
                    lambda: ApiKey.model_validate_json('{"provider": "' + SECRET + '"}', strict=True)):
        with pytest.raises(ValidationError) as caught:
            refused()
        assert SECRET not in repr(caught.value.errors())


def test_every_wrong_field_is_named():
    with pytest.raises(ValidationError) as caught:
        RequestConfig(method="FETCH", url=1, headers=SECRET)
    assert [found["loc"] for found in caught.value.errors()] == [("method",), ("url",), ("headers",)]
    assert SECRET not in str(caught.value.errors())


@pytest.mark.parametrize("create", [
    lambda model, values: model(**values),
    lambda model, values: model.model_validate(values),
    lambda model, values: model.model_validate_json(json.dumps(values)),
    lambda model, values: model.model_validate_strings(values),
], ids=["constructor", "model_validate", "model_validate_json", "model_validate_strings"])
def test_a_missing_field_does_not_show_the_others(create):
    with pytest.raises(ValidationError) as caught:
        create(RequestConfig, {"method": "GET", "headers": {"X-Api-Key": SECRET}})
    error = caught.value
    assert [(found["loc"], found["type"]) for found in error.errors()] == [(("url",), "missing")]
    assert error.__context__ is None and error.__cause__ is None
    for text in (str(error), repr(error.errors()), error.json()):
        assert SECRET not in text


class First(ApiKey):
    first: int = 0


class Second(ApiKey):
    second: int = 0


class Pair(BaseModel):
    user: str = ""
    word: str = ""


class Settings(BaseModel):
    login: Union[ApiKey, Pair]
    more: Dict[str, Union[First, Second]] = {}


@pytest.mark.parametrize(("members", "values", "chosen"), [
    (Union[ApiKey, Pair], {"user": "u", "word": "w"}, Pair),
    (Union[First, Second], {"key": "k", "second": 1}, Second),
    (Union[ApiKey, RequestConfig], {"method": "GET", "url": "u"}, RequestConfig),
    (Union[Pair, ApiKey], {"provider": "openai", "key": "k"}, ApiKey),
], ids=["another model", "subclasses", "both models", "second place"])
def test_a_union_gives_the_model_that_has_the_fields(members, values, chosen):
    """Must hold with the oldest and the newest supported pydantic, as they count the given fields differently."""
    for value in (TypeAdapter(members).validate_python(values), TypeAdapter(members).validate_json(json.dumps(values)),
                  TypeAdapter(List[members]).validate_python([values])[0]):
        assert type(value) is chosen
        assert value.model_fields_set == {"json_body" if name == "json" else name for name in values}


@pytest.mark.parametrize("strict", [None, True])
@pytest.mark.parametrize(("model", "values"), [
    (ApiKey, {"provider": "openai", "key": "k"}),
    (ApiKey, {"provider": "openai", "key": "k", "region": "eu"}),
    (RequestConfig, {"method": "GET", "url": "u"}),
    (RequestConfig, {"method": "GET", "url": "u", "retry_delay": 1, "region": "eu"}),
], ids=["key", "key and more", "request", "request and more"])
def test_a_union_from_json_picks_the_member_that_needs_no_conversion(model, values, strict):
    """``provider`` and ``method`` are text in JSON. A dictionary takes them as they are, and keeps every value."""
    for members in (Union[model, dict], Union[model, Dict[str, Any], None], Union[dict, model]):
        assert TypeAdapter(members).validate_json(json.dumps(values), strict=strict) == values
        assert TypeAdapter(List[members]).validate_json(json.dumps([values]), strict=strict) == [values]


def test_a_model_with_keys_inside_another_model():
    settings = Settings(login={"user": "u", "word": "w"}, more={"x": {"key": "k", "second": 1}})
    assert (type(settings.login), type(settings.more["x"])) == (Pair, Second)
    with pytest.raises(ValidationError) as caught:
        Settings(login={"key": [SECRET], "user": 6})
    assert [found["loc"] for found in caught.value.errors()] == [("login", "ApiKey", "key"), ("login", "Pair", "user")]


def test_an_assignment_that_is_refused_has_no_value_in_its_text():
    class MyKey(ApiKey):
        model_config = ConfigDict(validate_assignment=True)

    api_key = MyKey(key="k")
    with pytest.raises(ValidationError) as caught:
        api_key.key = [SECRET]
    assert SECRET not in str(caught.value) and api_key.key == "k"


def test_a_subclass_can_name_its_provider_in_a_discriminated_union():
    class OpenAI(ApiKey):
        provider: Literal["openai"] = "openai"

    class Azure(ApiKey):
        provider: Literal["azure"] = "azure"
        region: str = ""

    keys = TypeAdapter(Annotated[Union[OpenAI, Azure], Field(discriminator="provider")])
    assert type(keys.validate_python({"provider": "azure", "key": "k", "region": "eu"})) is Azure


def test_a_subclass_keeps_its_title_and_its_field_names():
    class MyKey(ApiKey):
        model_config = ConfigDict(title="My key")
        validate_: int = 0
        input_type: str = ""
        func: str = ""

    assert MyKey(key="k", input_type="t", func="f").model_dump() == {
        "provider": None, "key": "k", "validate_": 0, "input_type": "t", "func": "f"}
    for create in (lambda: MyKey(key=[SECRET]), lambda: MyKey.model_validate_json("{" + SECRET)):
        with pytest.raises(ValidationError) as caught:
            create()
        assert caught.value.title == "My key" and SECRET not in repr(caught.value.errors())


def test_right_values_are_kept():
    api_key = ApiKey(provider="openai", key=SECRET)
    assert (api_key.provider, api_key.key) == (ModelProvider.OPENAI, SECRET)
    assert ApiKey.model_validate(api_key) is api_key
    assert copy.deepcopy(api_key) == api_key == pickle.loads(pickle.dumps(api_key))
    config = RequestConfig(method="POST", url="u", json={"key": SECRET})
    assert (config.method, config.json) == (HttpMethod.POST, {"key": SECRET})
    assert RequestConfig(method="POST", url="u", json_body={"key": SECRET}).json == {"key": SECRET}
