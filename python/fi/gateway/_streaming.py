"""Streaming engine — SSE parser, Stream/AsyncStream iterators, ChunkAccumulator, StreamManager."""

from __future__ import annotations

import codecs
import contextlib
import json as _json
import math
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from fi.gateway._exceptions import APIStatusError, StreamError
from fi.gateway.types.agentcc_metadata import AgentCCMetadata
from fi.gateway.types.chat.chat_completion import ChatCompletion, Choice
from fi.gateway.types.chat.chat_completion_chunk import (
    ChatCompletionChunk,
    Delta,
    FunctionCallDelta,
    StreamChoice,
    ToolCallDelta,
)
from fi.gateway.types.chat.chat_completion_message import (
    ChatCompletionMessage,
    FunctionCall,
    ToolCall,
)
from fi.gateway.types.responses import ResponseStreamEvent, ResponseUsage
from fi.gateway.types.shared import Usage

# The gateway sends a model's reasoning under one of these names, in a message and in a stream's deltas.
_REASONING_TEXTS = ("reasoning_content", "reasoning")

# ---------------------------------------------------------------------------
# SSE Event
# ---------------------------------------------------------------------------


@dataclass
class SSEEvent:
    """One parsed Server-Sent Event."""

    data: str | None = None
    event: str | None = None
    id: str | None = None
    retry: int | None = None


# ---------------------------------------------------------------------------
# SSE Parsers
# ---------------------------------------------------------------------------


class SSEParser:
    """Parse a byte iterator into SSE events."""

    def __init__(self, byte_stream: Iterator[bytes]) -> None:
        self._byte_stream = byte_stream

    def __iter__(self) -> Iterator[SSEEvent]:
        buf_data: list[str] = []
        buf_event: str | None = None
        buf_id: str | None = None
        buf_retry: int | None = None

        # A chunk boundary can fall anywhere, even inside a multibyte character, so
        # decode incrementally and only hand out complete lines.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        for raw_chunk in self._byte_stream:
            pending += decoder.decode(raw_chunk)
            *lines, pending = pending.split("\n")
            for line in lines:
                line = line.rstrip("\r")
                if not line:
                    # Empty line = event boundary
                    if buf_data:
                        data = "\n".join(buf_data)
                        evt = SSEEvent(data=data, event=buf_event, id=buf_id, retry=buf_retry)
                        buf_data = []
                        buf_event = None
                        buf_id = None
                        buf_retry = None
                        yield evt
                        if data == "[DONE]":
                            return
                    continue

                if line.startswith(":"):
                    continue  # comment

                if line.startswith("data: "):
                    buf_data.append(line[6:])
                elif line.startswith("data:"):
                    buf_data.append(line[5:])
                elif line.startswith("event: "):
                    buf_event = line[7:]
                elif line.startswith("event:"):
                    buf_event = line[6:]
                elif line.startswith("id: "):
                    buf_id = line[4:]
                elif line.startswith("id:"):
                    buf_id = line[3:]
                elif line.startswith("retry: "):
                    with contextlib.suppress(ValueError):
                        buf_retry = int(line[7:])

        # Flush remaining: a last line without a newline, then the open event.
        pending += decoder.decode(b"", final=True)
        if pending.strip().startswith("data:"):
            buf_data.append(pending.strip()[5:].lstrip())
        if buf_data:
            yield SSEEvent(data="\n".join(buf_data), event=buf_event, id=buf_id, retry=buf_retry)


class AsyncSSEParser:
    """Parse an async byte iterator into SSE events."""

    def __init__(self, byte_stream: AsyncIterator[bytes]) -> None:
        self._byte_stream = byte_stream

    async def __aiter__(self) -> AsyncIterator[SSEEvent]:
        buf_data: list[str] = []
        buf_event: str | None = None
        buf_id: str | None = None
        buf_retry: int | None = None

        # A chunk boundary can fall anywhere, even inside a multibyte character, so
        # decode incrementally and only hand out complete lines.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        async for raw_chunk in self._byte_stream:
            pending += decoder.decode(raw_chunk)
            *lines, pending = pending.split("\n")
            for line in lines:
                line = line.rstrip("\r")
                if not line:
                    if buf_data:
                        data = "\n".join(buf_data)
                        evt = SSEEvent(data=data, event=buf_event, id=buf_id, retry=buf_retry)
                        buf_data = []
                        buf_event = None
                        buf_id = None
                        buf_retry = None
                        yield evt
                        if data == "[DONE]":
                            return
                    continue

                if line.startswith(":"):
                    continue

                if line.startswith("data: "):
                    buf_data.append(line[6:])
                elif line.startswith("data:"):
                    buf_data.append(line[5:])
                elif line.startswith("event: "):
                    buf_event = line[7:]
                elif line.startswith("event:"):
                    buf_event = line[6:]
                elif line.startswith("id: "):
                    buf_id = line[4:]
                elif line.startswith("id:"):
                    buf_id = line[3:]
                elif line.startswith("retry: "):
                    with contextlib.suppress(ValueError):
                        buf_retry = int(line[7:])

        pending += decoder.decode(b"", final=True)
        if pending.strip().startswith("data:"):
            buf_data.append(pending.strip()[5:].lstrip())
        if buf_data:
            yield SSEEvent(data="\n".join(buf_data), event=buf_event, id=buf_id, retry=buf_retry)


_PAGE_LIMIT = 65_536


def _is_html(response: Any) -> bool:
    return response.headers.get("content-type", "").lower().startswith("text/html")


def _recorded(chunks: Iterator[bytes], page: bytearray) -> Iterator[bytes]:
    for chunk in chunks:
        page.extend(chunk[: _PAGE_LIMIT - len(page)])
        yield chunk


async def _arecorded(chunks: AsyncIterator[bytes], page: bytearray) -> AsyncIterator[bytes]:
    async for chunk in chunks:
        page.extend(chunk[: _PAGE_LIMIT - len(page)])
        yield chunk


def _refuse_page(response: Any, page: bytearray, chunk_count: int) -> None:
    """Raise when a body labelled as HTML held no event and is a page, such as a proxy's sign-in page. An event
    stream with that label is read like any other."""
    if not chunk_count and page.lstrip().startswith(b"<"):
        from fi.gateway._transport_errors import not_json_error

        raise not_json_error(response, bytes(page))


def _note_cost(chunk: Any, metadata: AgentCCMetadata) -> None:
    """Prefer the gateway's event price to the initial response header, including a zero price."""
    event_meta = getattr(chunk, "agentcc_metadata", None)
    if not isinstance(event_meta, dict):
        return
    value = event_meta.get("cost")
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return
    try:
        cost = float(value)
    except (OverflowError, ValueError):
        return
    if math.isfinite(cost):
        metadata.cost = cost


def _usage_of(chunk: Any) -> Usage | None:
    """The usage an event carries: `usage` on chat chunks and completions (sent with the last
    chunk when `stream_options.include_usage` is on), `response.usage` on the Responses API's
    `response.completed` event."""
    usage = getattr(chunk, "usage", None)
    if usage is None:
        usage = getattr(getattr(chunk, "response", None), "usage", None)
    if usage is None or isinstance(usage, Usage):
        return usage
    if isinstance(usage, ResponseUsage):
        return Usage(
            prompt_tokens=usage.input_tokens,
            completion_tokens=usage.output_tokens,
            total_tokens=usage.total_tokens,
        )
    try:
        return Usage.model_validate(usage.model_dump() if hasattr(usage, "model_dump") else usage)
    except Exception:  # a usage shape this SDK does not know: count nothing rather than fail the stream
        return None


def _parse_json_answer(content: bytes) -> Any:
    """The JSON answer to a stream request."""
    try:
        return _json.loads(content)
    except ValueError as e:
        from fi.gateway._transport_errors import stream_not_json_error

        raise stream_not_json_error(e) from e


def _final_message(completion: ChatCompletion) -> ChatCompletionMessage:
    if not completion.choices:
        from fi.gateway._transport_errors import EmptyStreamError

        raise EmptyStreamError("The stream ended without a message")
    return completion.choices[0].message


# The Responses API's terminal event: once it has been handed out the request is finished, even
# if the caller stops reading before the body ends. Chat and legacy completions streams have no
# terminal event: a usage chunk may follow the chunk carrying finish_reason, so they are finished
# only at `[DONE]` or the end of the body.
_TERMINAL_EVENT_TYPES = frozenset({"response.completed"})


def _is_terminal(chunk: Any) -> bool:
    return isinstance(chunk, ResponseStreamEvent) and chunk.type in _TERMINAL_EVENT_TYPES


class _FinishHold:
    """Puts the usage and cost of the gateway's final chunk on the last chunk with choices.

    Asked for metadata, the gateway ends a chat or completions stream with one more chunk, with
    `choices: []`. The client asks for it on its own account, so the caller does not get it: a
    chunk that carries `finish_reason` waits for it and takes over its `usage` and
    `agentcc_metadata`. No other chunk waits. When none is waiting, `record` gets the final chunk.
    This is also how the gateway itself sends the usage to a client that did not ask for metadata.
    """

    def __init__(self, on: bool, record: Callable[[Any], None]) -> None:
        self._on = on
        self._record = record
        self._held: Any = None

    def take(self, chunk: Any) -> Any:
        """The chunk to hand out now that `chunk` has arrived, or `None`."""
        if not self._on:
            return chunk
        if not chunk.choices and getattr(chunk, "agentcc_metadata", None) is not None:
            held = self.release()
            if held is None:
                self._record(chunk)
            else:
                held.usage = chunk.usage or held.usage
                held.agentcc_metadata = chunk.agentcc_metadata
            return held
        if any(choice.finish_reason for choice in chunk.choices):
            held, self._held = self._held, chunk
            return held
        return chunk

    def release(self) -> Any:
        """The chunk still held, or `None`: nothing more will arrive for it."""
        held, self._held = self._held, None
        return held


# ---------------------------------------------------------------------------
# Stream (sync)
# ---------------------------------------------------------------------------


class Stream:
    """Synchronous iterator over the events of a streaming response.

    `chunk_cls` is the event model of the endpoint: `ChatCompletionChunk` for chat (the
    default), `Completion` for legacy completions, `ResponseStreamEvent` for the Responses API.
    The HTTP response is closed when the stream ends, however it ends.

    `on_chunk` is called with every event; `on_finish` once, when the stream closes. It gets no
    error only when the stream was read to its end (or, for the Responses API, past its
    `response.completed` event: an error in the body after that event is still raised to the
    caller, but the request counts as finished); a failed stream passes its error, and one
    closed before its end (closed early, a loop that stopped, cancellation, KeyboardInterrupt)
    passes a `StreamError`, so it is not reported as a finished request. The client uses them
    for callbacks and session accounting; `usage` and `chunk_count` are what was seen by then.

    `fold_final_chunk` hides the gateway's final chunk without choices: the chunk before it gets
    the usage and `agentcc_metadata`, so every chunk has a choice.
    """

    def __init__(
        self,
        response: Any,
        chunk_cls: type[Any] = ChatCompletionChunk,
        *,
        on_chunk: Callable[[Any], None] | None = None,
        on_finish: Callable[[Stream, Exception | None], None] | None = None,
        fold_final_chunk: bool = False,
    ) -> None:
        self._response = response
        self._chunk_cls = chunk_cls
        self._hold = _FinishHold(fold_final_chunk, self._record)
        self._agentcc = AgentCCMetadata.from_headers(dict(response.headers), http_response=response)
        self._is_cache_hit = False
        self._closed = False
        self._completed = False  # set once the stream has been read to its end
        self._on_chunk = on_chunk
        self._on_finish = on_finish
        self._error: Exception | None = None
        self.usage: Usage | None = None  # the last usage the stream reported, if any
        self.chunk_count = 0
        # Chat chunks are reassembled so `on_stream_end` gets the completion they add up to.
        self._accumulator = ChunkAccumulator() if chunk_cls is ChatCompletionChunk else None

        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            self._is_cache_hit = True
            try:
                body = _parse_json_answer(response.read())
            except BaseException as e:  # noqa: BLE001 - an interrupt must also close the response and report the request
                # An interrupt (KeyboardInterrupt) during the read is reported like a stream
                # closed before its end, and still propagates.
                self._error = e if isinstance(e, Exception) else StreamError("Stream closed before it finished")
                # A cleanup failure must not mask the read or decode error.
                with contextlib.suppress(Exception):
                    self.close()
                raise
            self._iterator: Iterator[ChatCompletionChunk] = self._cache_hit_iterator(body)
        else:
            self._page = bytearray()
            chunks = _recorded(response.iter_bytes(), self._page) if _is_html(response) else response.iter_bytes()
            self._iterator = self._iterate_chunks(SSEParser(chunks))

    @property
    def agentcc(self) -> AgentCCMetadata:
        return self._agentcc

    @property
    def response(self) -> Any:
        return self._response

    def __iter__(self) -> Iterator[ChatCompletionChunk]:
        return self._iterator

    def __next__(self) -> ChatCompletionChunk:
        return next(self._iterator)

    def __enter__(self) -> Stream:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    @property
    def completion(self) -> ChatCompletion | None:
        """The chat completion the chunks seen so far add up to (chat streams only)."""
        return self._accumulator.build() if self._accumulator is not None else None

    def _note(self, chunk: Any) -> Any:
        """Record a chunk (usage, count, accumulation) and hand it to the chunk callback."""
        self.chunk_count += 1
        self._record(chunk)
        if self._on_chunk is not None:
            self._on_chunk(chunk)
        return chunk

    def _record(self, chunk: Any) -> None:
        _note_cost(chunk, self._agentcc)
        usage = _usage_of(chunk)
        if usage is not None:
            self.usage = usage
        if self._accumulator is not None:
            self._accumulator.add(chunk)

    def _iterate_chunks(self, parser: SSEParser) -> Iterator[Any]:
        try:
            for event in parser:
                if event.data is None:
                    continue
                if event.data == "[DONE]":
                    break
                try:
                    data = _json.loads(event.data)
                except _json.JSONDecodeError as e:
                    raise StreamError(f"Invalid JSON in SSE event: {e}") from e

                if isinstance(data, dict) and "error" in data:

                    raise StreamError.from_event(data["error"], self._response)

                chunk = self._hold.take(self._chunk_cls.model_validate(data))
                if chunk is None:
                    continue
                self._note(chunk)
                if _is_terminal(chunk):
                    self._completed = True  # set before the yield: the caller may stop right after it
                yield chunk
            _refuse_page(self._response, self._page, self.chunk_count)
            # `[DONE]` or the end of the body: only now is the request finished.
            if (held := self._hold.release()) is not None:
                yield self._note(held)
            self._completed = True
        except (StreamError, APIStatusError) as e:
            # After `response.completed` the request is finished: a later error is still raised
            # to the caller but is not reported as a failed request.
            if not self._completed:
                self._error = e
            if (held := self._hold.release()) is not None:
                yield self._note(held)
            raise
        except Exception as e:
            error = StreamError(f"Stream interrupted: {e}")
            if not self._completed:
                self._error = error
            if (held := self._hold.release()) is not None:
                yield self._note(held)
            raise error from e
        finally:
            # Normal completion, an error, or the caller stopping early: the connection goes
            # back to the pool either way.
            self.close()

    def _cache_hit_iterator(self, body: dict[str, Any]) -> Iterator[Any]:
        """Convert a JSON cache-hit response into a single chunk."""
        try:
            chunk = self._note(self._cache_hit_chunk(body))
            self._completed = True  # the one chunk is the whole response, already read
            yield chunk
        except Exception as e:
            self._error = e
            raise
        finally:
            self.close()

    def _cache_hit_chunk(self, body: dict[str, Any]) -> Any:
        if self._chunk_cls is not ChatCompletionChunk:
            return self._chunk_cls.model_validate(body)
        choices: list[StreamChoice] = []
        for choice_data in body.get("choices", []):
            msg = choice_data.get("message", {})
            delta = Delta(
                role=msg.get("role"),
                content=msg.get("content"),
                refusal=msg.get("refusal"),
                **{name: msg[name] for name in _REASONING_TEXTS if msg.get(name) is not None},
                tool_calls=[
                    ToolCallDelta(
                        index=i,
                        id=tc.get("id"),
                        type=tc.get("type"),
                        function=FunctionCallDelta(
                            name=tc.get("function", {}).get("name"),
                            arguments=tc.get("function", {}).get("arguments"),
                        ) if tc.get("function") else None,
                    )
                    for i, tc in enumerate(msg.get("tool_calls") or [])
                ] or None,
            )
            choices.append(StreamChoice(
                index=choice_data.get("index", 0),
                delta=delta,
                finish_reason=choice_data.get("finish_reason"),
            ))

        usage_data = body.get("usage")
        usage = Usage.model_validate(usage_data) if usage_data else None

        return ChatCompletionChunk(
            id=body.get("id", ""),
            object="chat.completion.chunk",
            created=body.get("created", 0),
            model=body.get("model", ""),
            choices=choices,
            usage=usage,
            system_fingerprint=body.get("system_fingerprint"),
        )

    def close(self) -> None:
        """Close the underlying HTTP response (once: the stream also closes it when it ends),
        then report the stream to the client: finished, failed, or closed before its end."""
        if not self._closed:
            self._closed = True
            if self._error is None and not self._completed:
                self._error = StreamError("Stream closed before it finished")
            try:
                self._response.close()
            finally:
                if self._on_finish is not None:
                    self._on_finish(self, self._error)


# ---------------------------------------------------------------------------
# AsyncStream
# ---------------------------------------------------------------------------


class AsyncStream:
    """Asynchronous iterator over the events of a streaming response (see `Stream`).

    One iterator serves every consumer: a loop that stops early and a later
    `get_final_completion()` resume the same parser instead of reading the response twice.
    """

    def __init__(
        self,
        response: Any,
        chunk_cls: type[Any] = ChatCompletionChunk,
        *,
        on_chunk: Callable[[Any], None] | None = None,
        on_finish: Callable[[AsyncStream, Exception | None], None] | None = None,
        fold_final_chunk: bool = False,
    ) -> None:
        self._response = response
        self._chunk_cls = chunk_cls
        self._hold = _FinishHold(fold_final_chunk, self._record)
        self._agentcc = AgentCCMetadata.from_headers(dict(response.headers), http_response=response)
        self._is_cache_hit = False
        self._on_chunk = on_chunk
        self._on_finish = on_finish
        self._error: Exception | None = None
        self.usage: Usage | None = None
        self.chunk_count = 0
        self._accumulator = ChunkAccumulator() if chunk_cls is ChatCompletionChunk else None

        self._closed = False
        self._completed = False  # set once the stream has been read to its end
        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            self._is_cache_hit = True
        self._iterator: AsyncIterator[Any] = self._async_cache_hit_iterator() if self._is_cache_hit else self._async_iterate_chunks()

    @property
    def agentcc(self) -> AgentCCMetadata:
        return self._agentcc

    @property
    def response(self) -> Any:
        return self._response

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._iterator

    async def __anext__(self) -> Any:
        return await self._iterator.__anext__()

    async def __aenter__(self) -> AsyncStream:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    @property
    def completion(self) -> ChatCompletion | None:
        """The chat completion the chunks seen so far add up to (chat streams only)."""
        return self._accumulator.build() if self._accumulator is not None else None

    def _note(self, chunk: Any) -> Any:
        self.chunk_count += 1
        self._record(chunk)
        if self._on_chunk is not None:
            self._on_chunk(chunk)
        return chunk

    def _record(self, chunk: Any) -> None:
        _note_cost(chunk, self._agentcc)
        usage = _usage_of(chunk)
        if usage is not None:
            self.usage = usage
        if self._accumulator is not None:
            self._accumulator.add(chunk)

    async def _async_iterate_chunks(self) -> AsyncIterator[Any]:
        page = bytearray()
        chunks = self._response.aiter_bytes()
        parser = AsyncSSEParser(_arecorded(chunks, page) if _is_html(self._response) else chunks)
        try:
            async for event in parser:
                if event.data is None:
                    continue
                if event.data == "[DONE]":
                    break
                try:
                    data = _json.loads(event.data)
                except _json.JSONDecodeError as e:
                    raise StreamError(f"Invalid JSON in SSE event: {e}") from e

                if isinstance(data, dict) and "error" in data:
                    raise StreamError.from_event(data["error"], self._response)

                chunk = self._hold.take(self._chunk_cls.model_validate(data))
                if chunk is None:
                    continue
                self._note(chunk)
                if _is_terminal(chunk):
                    self._completed = True  # set before the yield: the caller may stop right after it
                yield chunk
            _refuse_page(self._response, page, self.chunk_count)
            # `[DONE]` or the end of the body: only now is the request finished.
            if (held := self._hold.release()) is not None:
                yield self._note(held)
            self._completed = True
        except (StreamError, APIStatusError) as e:
            # After `response.completed` the request is finished: a later error is still raised
            # to the caller but is not reported as a failed request.
            if not self._completed:
                self._error = e
            if (held := self._hold.release()) is not None:
                yield self._note(held)
            raise
        except Exception as e:
            error = StreamError(f"Stream interrupted: {e}")
            if not self._completed:
                self._error = error
            if (held := self._hold.release()) is not None:
                yield self._note(held)
            raise error from e
        finally:
            await self.aclose()

    async def _async_cache_hit_iterator(self) -> AsyncIterator[Any]:
        try:
            body = _parse_json_answer(await self._response.aread())
            chunk = self._note(self._cache_hit_chunk(body))
            self._completed = True  # the one chunk is the whole response, already read
            yield chunk
        except Exception as e:
            self._error = e
            raise
        finally:
            await self.aclose()

    def _cache_hit_chunk(self, body: dict[str, Any]) -> Any:
        if self._chunk_cls is not ChatCompletionChunk:
            return self._chunk_cls.model_validate(body)
        choices: list[StreamChoice] = []
        for choice_data in body.get("choices", []):
            msg = choice_data.get("message", {})
            delta = Delta(
                role=msg.get("role"),
                content=msg.get("content"),
                refusal=msg.get("refusal"),
                **{name: msg[name] for name in _REASONING_TEXTS if msg.get(name) is not None},
                tool_calls=[
                    ToolCallDelta(
                        index=i,
                        id=tc.get("id"),
                        type=tc.get("type"),
                        function=FunctionCallDelta(
                            name=tc.get("function", {}).get("name"),
                            arguments=tc.get("function", {}).get("arguments"),
                        ) if tc.get("function") else None,
                    )
                    for i, tc in enumerate(msg.get("tool_calls") or [])
                ] or None,
            )
            choices.append(StreamChoice(
                index=choice_data.get("index", 0),
                delta=delta,
                finish_reason=choice_data.get("finish_reason"),
            ))

        usage_data = body.get("usage")
        usage = Usage.model_validate(usage_data) if usage_data else None

        return ChatCompletionChunk(
            id=body.get("id", ""),
            object="chat.completion.chunk",
            created=body.get("created", 0),
            model=body.get("model", ""),
            choices=choices,
            usage=usage,
            system_fingerprint=body.get("system_fingerprint"),
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP response (once: the stream also closes it when it ends),
        then report the stream to the client: finished, failed, or closed before its end
        (closed early, or cancelled: `asyncio.CancelledError` still propagates)."""
        if not self._closed:
            self._closed = True
            if self._error is None and not self._completed:
                self._error = StreamError("Stream closed before it finished")
            try:
                await self._response.aclose()
            finally:
                if self._on_finish is not None:
                    self._on_finish(self, self._error)


# ---------------------------------------------------------------------------
# ChunkAccumulator
# ---------------------------------------------------------------------------


@dataclass
class _AccumulatedToolCall:
    id: str | None = None
    type: str | None = None
    name_parts: list[str] = field(default_factory=list)
    args_parts: list[str] = field(default_factory=list)


@dataclass
class _AccumulatedChoice:
    content_parts: list[str] = field(default_factory=list)
    refusal_parts: list[str] = field(default_factory=list)
    reasoning_parts: dict[str, list[str]] = field(default_factory=dict)
    tool_calls: dict[int, _AccumulatedToolCall] = field(default_factory=dict)
    finish_reason: str | None = None
    role: str | None = None


class ChunkAccumulator:
    """Reassembles streaming chunks into a complete ChatCompletion."""

    def __init__(self) -> None:
        self._id: str | None = None
        self._model: str | None = None
        self._created: int | None = None
        self._system_fingerprint: str | None = None
        self._choices: dict[int, _AccumulatedChoice] = {}
        self._usage: Usage | None = None

    def add(self, chunk: ChatCompletionChunk) -> None:
        """Incorporate a streaming chunk."""
        if self._id is None:
            self._id = chunk.id
        if self._model is None:
            self._model = chunk.model
        if self._created is None:
            self._created = chunk.created
        if self._system_fingerprint is None and chunk.system_fingerprint:
            self._system_fingerprint = chunk.system_fingerprint

        for choice in chunk.choices:
            acc = self._choices.setdefault(choice.index, _AccumulatedChoice())

            if choice.delta.role:
                acc.role = choice.delta.role

            if choice.delta.content is not None:
                acc.content_parts.append(choice.delta.content)

            if choice.delta.refusal is not None:
                acc.refusal_parts.append(choice.delta.refusal)

            for name in _REASONING_TEXTS:
                text = getattr(choice.delta, name, None)
                if isinstance(text, str):
                    acc.reasoning_parts.setdefault(name, []).append(text)

            if choice.delta.tool_calls:
                for tc_delta in choice.delta.tool_calls:
                    tc_acc = acc.tool_calls.setdefault(tc_delta.index, _AccumulatedToolCall())
                    if tc_delta.id:
                        tc_acc.id = tc_delta.id
                    if tc_delta.type:
                        tc_acc.type = tc_delta.type
                    if tc_delta.function:
                        if tc_delta.function.name:
                            tc_acc.name_parts.append(tc_delta.function.name)
                        if tc_delta.function.arguments:
                            tc_acc.args_parts.append(tc_delta.function.arguments)

            if choice.finish_reason:
                acc.finish_reason = choice.finish_reason

        if chunk.usage:
            self._usage = chunk.usage

    def build(self) -> ChatCompletion:
        """Build a complete ChatCompletion from accumulated chunks."""
        choices: list[Choice] = []
        for idx in sorted(self._choices.keys()):
            acc = self._choices[idx]
            content = "".join(acc.content_parts) if acc.content_parts else None

            tool_calls_list: list[ToolCall] | None = None
            if acc.tool_calls:
                tool_calls_list = []
                for tc_idx in sorted(acc.tool_calls.keys()):
                    tc_acc = acc.tool_calls[tc_idx]
                    tool_calls_list.append(ToolCall(
                        id=tc_acc.id or "",
                        type=tc_acc.type or "function",
                        function=FunctionCall(
                            name="".join(tc_acc.name_parts),
                            arguments="".join(tc_acc.args_parts),
                        ),
                    ))

            message = ChatCompletionMessage(
                role=acc.role or "assistant",
                content=content,
                refusal="".join(acc.refusal_parts) if acc.refusal_parts else None,
                tool_calls=tool_calls_list,
                **{name: "".join(parts) for name, parts in acc.reasoning_parts.items()},
            )
            choices.append(Choice(
                index=idx,
                message=message,
                finish_reason=acc.finish_reason,
            ))

        return ChatCompletion(
            id=self._id or "",
            object="chat.completion",
            created=self._created or 0,
            model=self._model or "",
            choices=choices,
            usage=self._usage,
            system_fingerprint=self._system_fingerprint,
        )


# ---------------------------------------------------------------------------
# StreamEvent (for Step 9 StreamManager)
# ---------------------------------------------------------------------------


@dataclass
class StreamEvent:
    """A typed event from the StreamManager iterator."""

    type: str  # "content", "tool_call", "guardrail_warning", "guardrail_block", "guardrail_disclaimer", "usage", "done", "error"
    text: str | None = None
    index: int = 0
    tool_call: ToolCallDelta | None = None
    guardrail_name: str | None = None
    message: str | None = None
    confidence: float | None = None
    disclaimer_text: str | None = None
    usage: Usage | None = None
    error: Any = None


# ---------------------------------------------------------------------------
# StreamManager (sync context manager)
# ---------------------------------------------------------------------------


class StreamManager:
    """Context manager for consuming a stream with convenience helpers."""

    def __init__(self, stream: Stream) -> None:
        self._stream = stream
        self._accumulator = ChunkAccumulator()
        self._entered = False
        self._done = False

    @property
    def agentcc(self) -> AgentCCMetadata:
        return self._stream.agentcc

    @property
    def response(self) -> Any:
        return self._stream.response

    @property
    def text_stream(self) -> Iterator[str]:
        """Iterate over text content only."""
        for chunk in self._stream:
            self._accumulator.add(chunk)
            for choice in chunk.choices:
                if choice.delta.content is not None:
                    yield choice.delta.content
        self._done = True

    @property
    def current_completion_snapshot(self) -> ChatCompletion:
        return self._accumulator.build()

    def __iter__(self) -> Iterator[StreamEvent]:
        for chunk in self._stream:
            self._accumulator.add(chunk)
            for choice in chunk.choices:
                if choice.delta.content is not None:
                    yield StreamEvent(type="content", text=choice.delta.content, index=choice.index)
                if choice.delta.tool_calls:
                    for tc in choice.delta.tool_calls:
                        yield StreamEvent(type="tool_call", tool_call=tc, index=choice.index)
            if chunk.usage:
                yield StreamEvent(type="usage", usage=chunk.usage)
        self._done = True
        yield StreamEvent(type="done")

    def get_final_completion(self) -> ChatCompletion:
        """Return the fully accumulated ChatCompletion."""
        if not self._done:
            # Drain remaining chunks
            for chunk in self._stream:
                self._accumulator.add(chunk)
            self._done = True
        result = self._accumulator.build()
        object.__setattr__(result, "agentcc", self._stream.agentcc)
        return result

    def get_final_message(self) -> ChatCompletionMessage:
        return _final_message(self.get_final_completion())

    def get_final_text(self) -> str:
        return self.get_final_message().content or ""

    def __enter__(self) -> StreamManager:
        self._entered = True
        return self

    def __exit__(self, *args: Any) -> None:
        self._stream.close()

    def close(self) -> None:
        self._stream.close()


# ---------------------------------------------------------------------------
# AsyncStreamManager
# ---------------------------------------------------------------------------


class AsyncStreamManager:
    """Async context manager for consuming a stream."""

    def __init__(self, stream: AsyncStream) -> None:
        self._stream = stream
        self._accumulator = ChunkAccumulator()
        self._entered = False
        self._done = False

    @property
    def agentcc(self) -> AgentCCMetadata:
        return self._stream.agentcc

    @property
    def response(self) -> Any:
        return self._stream.response

    async def text_stream(self) -> AsyncIterator[str]:
        async for chunk in self._stream:
            self._accumulator.add(chunk)
            for choice in chunk.choices:
                if choice.delta.content is not None:
                    yield choice.delta.content
        self._done = True

    @property
    def current_completion_snapshot(self) -> ChatCompletion:
        return self._accumulator.build()

    async def __aiter__(self) -> AsyncIterator[StreamEvent]:
        async for chunk in self._stream:
            self._accumulator.add(chunk)
            for choice in chunk.choices:
                if choice.delta.content is not None:
                    yield StreamEvent(type="content", text=choice.delta.content, index=choice.index)
                if choice.delta.tool_calls:
                    for tc in choice.delta.tool_calls:
                        yield StreamEvent(type="tool_call", tool_call=tc, index=choice.index)
            if chunk.usage:
                yield StreamEvent(type="usage", usage=chunk.usage)
        self._done = True
        yield StreamEvent(type="done")

    async def get_final_completion(self) -> ChatCompletion:
        if not self._done:
            async for chunk in self._stream:
                self._accumulator.add(chunk)
            self._done = True
        result = self._accumulator.build()
        object.__setattr__(result, "agentcc", self._stream.agentcc)
        return result

    async def get_final_message(self) -> ChatCompletionMessage:
        return _final_message(await self.get_final_completion())

    async def get_final_text(self) -> str:
        msg = await self.get_final_message()
        return msg.content or ""

    async def __aenter__(self) -> AsyncStreamManager:
        self._entered = True
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self._stream.aclose()

    async def aclose(self) -> None:
        await self._stream.aclose()


# ---------------------------------------------------------------------------
# stream_chunk_builder (public convenience)
# ---------------------------------------------------------------------------


class MockStream:
    """A lightweight Stream-like object backed by a pre-built chunk iterator.

    Used by mock_response + stream=True to avoid needing a real HTTP response.
    """

    def __init__(self, chunk_iterator: Iterator[ChatCompletionChunk]) -> None:
        self._iterator = chunk_iterator
        self._agentcc = AgentCCMetadata(request_id="mock", trace_id="mock")

    @property
    def agentcc(self) -> AgentCCMetadata:
        return self._agentcc

    @property
    def response(self) -> Any:
        return None

    def __iter__(self) -> Iterator[ChatCompletionChunk]:
        return self._iterator

    def __next__(self) -> ChatCompletionChunk:
        return next(self._iterator)

    def close(self) -> None:
        pass


class AsyncMockStream(MockStream):
    """`MockStream` for the async client."""

    def __aiter__(self) -> AsyncMockStream:
        return self

    async def __anext__(self) -> ChatCompletionChunk:
        try:
            return next(self._iterator)
        except StopIteration:
            raise StopAsyncIteration from None

    async def aclose(self) -> None:
        pass


def stream_chunk_builder(chunks: list[ChatCompletionChunk]) -> ChatCompletion:
    """Reassemble a list of streaming chunks into a complete ChatCompletion.

    This is a convenience function for users who collect chunks manually
    and want to reconstruct the full response.

    Args:
        chunks: List of ChatCompletionChunk objects from a stream.

    Returns:
        A complete ChatCompletion with all content assembled.
    """
    acc = ChunkAccumulator()
    for chunk in chunks:
        acc.add(chunk)
    return acc.build()
