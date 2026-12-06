"""The deprecated ``fi.client.Client.log()``: a 404 becomes ``EndpointRemovedError``, other errors keep their type."""

import pickle
import re
from unittest.mock import patch

import pytest
from requests import Response
from requests.exceptions import HTTPError
from requests_futures.sessions import FuturesSession

from fi.client import Client
from fi.utils.errors import EndpointRemovedError, SDKException
from fi.utils.routes import Routes
from fi.utils.types import Environments, ModelTypes


BASE_URL = "https://example.invalid"
REASONS = {404: "Not Found", 500: "Internal Server Error"}
DEPRECATION = r"fi\.client\.Client\.log\(\) is deprecated"


def _response(status: int) -> Response:
    response = Response()
    response.status_code = status
    response.reason = REASONS[status]
    response.url = f"{BASE_URL}/{Routes.log_model.value}"
    response._content = b"{}"
    return response


def _log(client: Client) -> Response:
    return client.log(
        model_id="model-1",
        model_type=ModelTypes.GENERATIVE_LLM,
        environment=Environments.PRODUCTION,
        conversation={"chat_history": [{"role": "user", "content": "hello"}]},
        tags={"source": "test"},
    )


def _assert_points_at_caller(record) -> None:
    """The deprecation warning names the line that called ``Client.log()`` (stacklevel), not the SDK."""
    (warning,) = [w for w in record if re.search(DEPRECATION, str(w.message))]
    assert warning.filename == __file__


def _client(session: FuturesSession) -> Client:
    session.trust_env = False
    return Client(fi_api_key="test-api-key", fi_secret_key="test-secret-key", fi_base_url=BASE_URL, session=session)


def test_log_warns_and_maps_404_to_endpoint_removed_error():
    with FuturesSession() as session, patch.object(session, "send", return_value=_response(404)) as send:
        client = _client(session)
        with pytest.warns(DeprecationWarning, match=DEPRECATION) as record:
            with pytest.raises(EndpointRemovedError) as caught:
                _log(client)
        send.assert_called_once()
        _assert_points_at_caller(record)
        prepared = send.call_args.args[0]
        assert prepared.method == "POST"
        assert prepared.url.endswith(Routes.log_model.value)

    error = caught.value
    assert isinstance(error.__cause__, HTTPError)
    assert error.__cause__.response is not None
    assert error.__cause__.response.status_code == 404
    assert error.get_error_code() == "ENDPOINT_REMOVED"
    assert "Client.log()" in str(error)


def test_log_does_not_convert_non_404_errors():
    with FuturesSession() as session, patch.object(session, "send", return_value=_response(500)) as send:
        client = _client(session)
        with pytest.warns(DeprecationWarning, match=DEPRECATION) as record:
            with pytest.raises(HTTPError) as caught:
                _log(client)
        send.assert_called_once()
        _assert_points_at_caller(record)

    assert not isinstance(caught.value, EndpointRemovedError)
    assert caught.value.response is not None
    assert caught.value.response.status_code == 500


def test_endpoint_removed_error_shape():
    cause = HTTPError("404 Client Error")
    error = EndpointRemovedError("fi.client.Client.log()", "Send traces with traceAI (fi_instrumentation) instead.", cause=cause)
    assert isinstance(error, SDKException) and not isinstance(error, NotImplementedError)
    assert (error.get_error_code(), error.__cause__) == ("ENDPOINT_REMOVED", cause)
    assert all(text in str(error) for text in ("Client.log()", "HTTP 404", "traceAI"))
    assert "Client.log()" in repr(error) and error.get_message() == str(error)
    restored = pickle.loads(pickle.dumps(error))  # picklable, e.g. across worker processes
    assert type(restored) is EndpointRemovedError and str(restored) == str(error)
