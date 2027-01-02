"""`with_options()` returns a client of the class it was called on."""

from __future__ import annotations

import pytest

from fi.gateway import AgentCC, AsyncAgentCC, AsyncGateway, Gateway


class _TeamGateway(Gateway):
    def __init__(self, team):
        super().__init__(api_key="test", base_url="https://gateway.test")
        self.team = team

    def _track_cost(self, cost):
        return self.team, super()._track_cost(cost)


@pytest.mark.parametrize("client_cls", [AgentCC, AsyncAgentCC, Gateway, AsyncGateway])
def test_the_copy_has_the_class_of_the_client(client_cls):
    client = client_cls(api_key="test", base_url="https://gateway.test", max_retries=1)
    client.chat.completions  # noqa: B018 - made on first use, and must not be shared
    client._track_cost(1.0)
    copy = client.with_options(max_retries=3)
    assert type(copy) is client_cls
    assert (client._max_retries, copy._max_retries) == (1, 3)
    assert copy.chat is not client.chat
    assert copy._get_base_client() is not client._get_base_client()
    assert (client.current_cost, copy.current_cost) == (1.0, 0.0)


def test_the_copy_of_a_subclass_keeps_its_attributes():
    copy = _TeamGateway("search").with_options(timeout=5)
    assert (type(copy), copy.team, copy._track_cost(2.0)) == (_TeamGateway, "search", ("search", 2.0))
