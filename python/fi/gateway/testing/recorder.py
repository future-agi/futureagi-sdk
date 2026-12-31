"""Request/response recorder for integration testing."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fi.gateway.callbacks.base import (
    CallbackHandler,
    CallbackRequest,
    CallbackResponse,
    StreamInfo,
    redact_body,
    redact_response_body,
)


@dataclass
class Interaction:
    """A recorded request/response pair."""
    request: dict[str, Any]
    response: dict[str, Any]


class RequestRecorder(CallbackHandler):
    """Records all API calls to a JSON file for replay in tests.

    Usage::

        from fi.gateway.testing import RequestRecorder

        with RequestRecorder("recordings.json") as recorder:
            client = AgentCC(api_key="sk-...", base_url="...", callbacks=[recorder])
            client.chat.completions.create(...)
        # recordings.json now contains all request/response pairs

    A chat stream is recorded with the completion its chunks add up to, another stream with no body.
    """

    def __init__(self, file_path: str) -> None:
        self._file_path = file_path
        self._recordings: list[dict[str, Any]] = []
        self._streamed: dict[int, Any] = {}  # by the id of a request that is about to end

    def on_stream_end(self, request: CallbackRequest, stream: StreamInfo, completion: Any) -> None:
        if completion is not None:
            self._streamed[id(request)] = completion.model_dump()

    def on_request_end(self, request: CallbackRequest, response: CallbackResponse) -> None:
        self._recordings.append({
            "request": {
                "method": request.method,
                "url": request.url,
                "body": request.body,
            },
            "response": {
                "status_code": response.status_code,
                "body": self._streamed.pop(id(request), response.body),
            },
        })

    @property
    def recordings(self) -> list[dict[str, Any]]:
        """Return a copy of all recorded interactions."""
        return list(self._recordings)

    def save(self) -> None:
        """Write recordings to file."""
        with open(self._file_path, "w") as f:
            json.dump(self._recordings, f, indent=2, default=str)

    def __enter__(self) -> RequestRecorder:
        return self

    def __exit__(self, *args: Any) -> None:
        self.save()


class RecordingAgentCC:
    """Wraps a AgentCC client and records all chat completion interactions.

    Usage::

        from fi.gateway import AgentCC
        from fi.gateway.testing import RecordingAgentCC

        client = AgentCC(api_key="sk-...", base_url="...")
        recorder = RecordingAgentCC(client)
        result = recorder.chat.completions.create(model="gpt-4o", messages=[...])
        recorder.save("interactions.json")
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        self._interactions: list[Interaction] = []
        self._chat = _RecordingChat(self)

    @property
    def chat(self) -> _RecordingChat:
        return self._chat

    @property
    def interactions(self) -> list[Interaction]:
        return list(self._interactions)

    def save(self, path: str | Path) -> None:
        """Save all recorded interactions to a JSON file."""
        data = [asdict(i) for i in self._interactions]
        Path(path).write_text(json.dumps(data, indent=2, default=str))

    @classmethod
    def load(cls, path: str | Path) -> list[Interaction]:
        """Load interactions from a JSON file."""
        data = json.loads(Path(path).read_text())
        return [Interaction(request=d["request"], response=d["response"]) for d in data]

    def close(self) -> None:
        self._client.close()


class _RecordingChatCompletions:
    def __init__(self, recorder: RecordingAgentCC) -> None:
        self._recorder = recorder

    def create(self, **kwargs: Any) -> Any:
        result = self._recorder._client.chat.completions.create(**kwargs)
        req_data = {k: v for k, v in kwargs.items() if k != "extra_headers"}
        resp_data = result.model_dump() if hasattr(result, "model_dump") else {}
        if getattr(self._recorder._client, "redact_messages", False) is True:
            req_data, resp_data = redact_body(req_data), redact_response_body(resp_data)
        self._recorder._interactions.append(Interaction(request=req_data, response=resp_data))
        return result


class _RecordingChat:
    def __init__(self, recorder: RecordingAgentCC) -> None:
        self._completions = _RecordingChatCompletions(recorder)

    @property
    def completions(self) -> _RecordingChatCompletions:
        return self._completions
