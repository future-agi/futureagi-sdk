"""A refused ApiKey or RequestConfig says which field is wrong and why, without the value it was given."""

import copy
import pickle

import pytest
from pydantic import ValidationError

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
