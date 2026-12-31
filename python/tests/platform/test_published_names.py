"""Names, arguments and types of futureagi 0.9.0 that programs still use with the generated client."""

from __future__ import annotations

import abc
import asyncio
import subprocess
import sys
import warnings
from typing import Any, Protocol, get_args

import httpx
import pytest
from fi.platform import AsyncClient, Client, models
from pydantic import BaseModel

ID = "11111111-1111-4111-8111-111111111111"
KEYS = dict(api_key="k", secret_key="s", base_url="https://api.example")


def _client(answer: Any, seen: list[httpx.Request] | None = None) -> Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=answer)

    return Client(**KEYS, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _result(value: Any) -> dict:
    return {"status": True, "result": value}


GROUP = {"id": ID, "name": "G", "description": None}
MEMBER = {"eval_template_id": ID, "name": "toxicity"}
EVIDENCE = {"path": "a.py", "line": 3}
ERROR = {"error": "no", "source_id": ID, "code": "not_found"}
ADDED = {"added": 1, "duplicates": 0, "queue_status": "active", "total_matching": 2, "has_more": False}


def _group():
    return _client(_result({"eval_group": GROUP, "members": [MEMBER], "models": [], "required_keys": []})).evals.groups.get(ID)


def _added(answer: dict):
    return _client(_result(answer)).annotation_queues.items.add(ID, items=[{"source_type": "trace", "source_id": ID}])


READS = {
    "experiments.create": (
        {"id": ID, "experiment_id": ID, "name": "n", "status": "NotStarted", "new_field": 1},
        lambda sent: _client(_result(sent)).experiments.create(name="n", dataset_id=ID, prompt_config=[], user_eval_metrics=[]),
    ),
    "models.list row": (
        {"model_name": "m", "providers": "openai", "is_available": True},
        lambda sent: _client({"count": 1, "next": None, "previous": None, "results": [sent]}).models.list().results[0],
    ),
    "models.list connection": (
        {"model_name": "m", "provider": "typesafe", "label": "L", "is_available": True},
        lambda sent: _client({"count": 1, "results": [{"model_name": "m", "connections": [sent]}]}).models.list().results[0]["connections"][0],
    ),
    "annotation_queues.delete": (
        {"deleted": True, "archived": True, "queue_id": ID},
        lambda sent: _client(_result(sent)).annotation_queues.delete(ID),
    ),
    "evals.groups.get group": (GROUP, lambda sent: _group().eval_group),
    "evals.groups.get member": (MEMBER, lambda sent: _group().members[0]),
    "items.add": (ADDED, _added),
    "items.add error": (ERROR, lambda sent: _added({**ADDED, "errors": [sent]})["errors"][0]),
    "blocking_input": (
        {"title": "T", "kind": "question", "options": [{"id": 1}]},
        lambda sent: models.HarnessConversationRead.model_validate({"blocking_input": sent}).blocking_input,
    ),
    "blocking_input evidence": (
        EVIDENCE,
        lambda sent: models.HarnessConversationRead.model_validate({"blocking_input": {"evidence": [sent]}}).blocking_input["evidence"][0],
    ),
}


@pytest.mark.parametrize("name", READS)
def test_an_answer_that_was_a_dict_still_reads_as_one(name):
    sent, read = READS[name]
    answer = read(sent)
    assert {key: answer[key] for key in sent} == sent
    assert dict(answer) == dict(answer.items()) == dict(zip(answer.keys(), answer.values())) == sent
    first = next(iter(sent))
    assert first in answer and answer.get(first) == getattr(answer, first) == sent[first]
    # A field the server did not send is not there, as in a dict, also when the contract knows it.
    unsent = [field for field in type(answer).model_fields if field not in sent]
    for missing in (*unsent, "no_such_field"):
        assert missing not in answer and answer.get(missing) is None and answer.get(missing, 7) == 7
        with pytest.raises(KeyError):
            answer[missing]


def _inside(annotation: Any) -> set[type]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {annotation}
    return set().union(*map(_inside, get_args(annotation)))


def test_every_part_of_an_answer_that_was_a_dict_reads_as_one():
    dicts = [model for model in vars(models).values() if isinstance(model, type) and issubclass(model, models._DictModel)]
    assert len(dicts) > 9
    plain = {f"{model.__name__}.{name}" for model in dicts for name, field in model.model_fields.items()
             for part in _inside(field.annotation) if not issubclass(part, models._DictModel)}
    assert plain == set()


def test_the_fields_of_a_group_are_none_on_the_answer_around_it():
    group = _group()
    for name in ("id", "name", "organization", "workspace", "created_at", "updated_at", "description", "created_by", "is_sample"):
        assert getattr(group, name) is None  # as in 0.9.0
    assert (group.eval_group.id, group.eval_group.name) == (ID, "G")
    # A value that a server does send there is not hidden.
    assert _client(_result({"id": "sent", "eval_group": GROUP})).evals.groups.get(ID).id == "sent"


@pytest.mark.parametrize("sent", ["42", 42, "9223372036854775807"])
def test_the_seed_of_an_environment_is_a_number(sent):
    seed = _client({"id": ID, "settings": {"seed": sent}}).simulation.environments.get(ID).settings.seed
    assert seed == int(sent) and type(seed) is int


def test_an_environment_without_a_seed_has_none():
    assert _client({"id": ID, "settings": {"seed": None}}).simulation.environments.get(ID).settings.seed is None


def test_the_older_name_of_the_model_list_can_be_imported():
    from fi.platform.models import ModelHubPaginatedResponse

    assert isinstance(_client({"count": 0, "results": []}).models.list(), ModelHubPaginatedResponse)
    assert "ModelHubPaginatedResponse" in models.__all__


def test_the_usage_overview_sends_a_workspace():
    seen: list[httpx.Request] = []
    client = _client(_result({}), seen)
    client.usage.overview(workspace_id="w1", period="2026-12")
    client.usage.overview(period="2026-12")
    client.usage.overview(extra_query={"workspace_id": "w2"})
    assert [dict(request.url.params) for request in seen] == [
        {"workspace_id": "w1", "period": "2026-12"}, {"period": "2026-12"}, {"workspace_id": "w2"},
    ]


TASK = dict(project=ID, name="n", sampling_rate=1.0, run_type="historical", evals=[])


def test_a_task_takes_start_and_end_time_and_says_that_they_are_not_used():
    seen: list[httpx.Request] = []
    client = _client(_result({"id": ID}), seen)
    with pytest.warns(UserWarning, match=r"never used start_time and end_time\. .*date_range") as caught:
        client.evals.tasks.create(**TASK, start_time="2026-01-01T00:00:00Z", end_time="2026-01-02T00:00:00Z")
    assert [warning.filename for warning in caught] == [__file__]
    with pytest.warns(UserWarning, match=r"never used end_time\. "):
        client.evals.tasks.create(**TASK, end_time="2026-01-02T00:00:00Z")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        client.evals.tasks.create(**TASK, start_time=None)
        client.evals.tasks.create(**TASK)
    assert len(seen) == 4 and not any(b"_time" in request.content for request in seen)


def test_the_async_client_takes_the_same_arguments():
    seen: list[httpx.Request] = []

    async def scenario() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=_result({"id": ID}))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncClient(**KEYS, http_client=http)
            await client.usage.overview(workspace_id="w1")
            with pytest.warns(UserWarning, match="never used start_time") as caught:
                await client.evals.tasks.create(**TASK, start_time="2026-01-01T00:00:00Z")
            assert [warning.filename for warning in caught] == [__file__]

    asyncio.run(scenario())
    assert dict(seen[0].url.params) == {"workspace_id": "w1"} and b"_time" not in seen[1].content


def test_a_client_is_an_instance_of_its_resources():
    from fi.platform.resources import AsyncResources, Resources

    class Mine(Client):
        pass

    assert isinstance(_client({}), Resources) and isinstance(Mine(**KEYS), Resources)
    assert issubclass(Client, Resources) and issubclass(AsyncClient, AsyncResources)
    assert isinstance(AsyncClient(**KEYS), AsyncResources)
    assert not isinstance(_client({}), AsyncResources) and not isinstance(AsyncClient(**KEYS), Resources)
    assert not isinstance(object(), Resources)


class _OwnDatasets:
    def __init__(self, transport: Any) -> None:
        self.transport = transport


class _Once(type):
    def __call__(cls, *args: Any, **kwargs: Any) -> Any:
        if "made" not in cls.__dict__:
            cls.made = super().__call__(*args, **kwargs)
        return cls.made


class _Closes(Protocol):
    def close(self) -> None: ...


class _Named(abc.ABC):
    @property
    @abc.abstractmethod
    def label(self) -> str: ...


@pytest.mark.parametrize("base, name", [(Client, "Resources"), (AsyncClient, "AsyncResources")])
@pytest.mark.parametrize("form", ["own resources first", "own resources last", "resources last", "abstract", "protocol", "metaclass"])
def test_a_client_can_be_joined_with_other_classes(base, name, form):
    import fi.platform.resources as resources

    every = getattr(resources, name)

    class Own(every):
        _resources = {**every._resources, "datasets": _OwnDatasets}

    bases = {
        "own resources first": (Own, base), "own resources last": (base, Own), "resources last": (base, every),
        "abstract": (base, _Named), "protocol": (base, _Closes), "metaclass": (base,),
    }[form]
    mine = (_Once if form == "metaclass" else type(type("Probe", bases, {})))("Mine", bases, {"label": "mine"})
    client = mine(**KEYS)
    own = form.startswith("own")
    assert isinstance(client, base) and isinstance(client, every) and (type(client.datasets) is _OwnDatasets) is own
    assert type(client.traces) is every._resources["traces"]
    assert (mine(**KEYS) is client) is (form == "metaclass")


def test_resources_work_without_a_client():
    from fi.platform.resources import Resources

    class Mine(Resources):
        def __init__(self, transport: Any) -> None:
            self._init_resources(transport)

    transport = object()
    assert Mine(transport).datasets._t is transport
    assert Resources.__module__ == "fi.platform.resources" and Resources.__name__ == "Resources" and "datasets" in Resources.__annotations__


def test_a_client_does_not_load_the_resources_before_their_first_use():
    code = "import sys, fi.platform as p; p.Client(api_key='k', secret_key='s'); assert 'fi.platform.resources' not in sys.modules"
    subprocess.run([sys.executable, "-W", "error", "-c", code + "; import fi.platform.resources"], check=True)
