"""#1215 items 2+3: the summary call streams with YCode's fallback rule,
and the output cap follows YCode's 20k rule."""
import pytest

from backend.agent import compaction_engine as eng
from backend.agent.model_client import ModelCancelled, ModelError


def _content_stream(texts):
    async def gen():
        for t in texts:
            yield {"type": "content", "text": t}
        yield {"type": "finish", "reason": "stop"}
    return gen()


class _FakeMC:
    """chat() returning a stream (stream=True) or a payload (stream=False).

    The stream factory may be sync (returns an async generator) or async
    (the real chat() is a coroutine returning the iterator)."""

    def __init__(self, stream_factory=None, stream_error=None,
                 non_stream_result=None):
        self._stream_factory = stream_factory
        self._stream_error = stream_error
        self._non_stream_result = non_stream_result or {
            "choices": [{"message": {"content": "<summary>NON-STREAM</summary>"}}]
        }
        self.stream_calls = 0
        self.non_stream_calls = 0
        self.seen_kwargs = []

    async def chat(self, messages, **kwargs):
        self.seen_kwargs.append(kwargs)
        if kwargs.get("stream"):
            self.stream_calls += 1
            if self._stream_error is not None:
                raise self._stream_error
            factory = self._stream_factory or _content_stream
            result = factory(["SUMMARY-TEXT"])
            if hasattr(result, "__await__"):
                result = await result
            return result
        self.non_stream_calls += 1
        return self._non_stream_result


@pytest.mark.asyncio
async def test_summary_call_streams_and_accumulates():
    mc = _FakeMC()
    text = await eng._summary_call(mc, [{"role": "user", "content": "t"}], None)
    assert text == "SUMMARY-TEXT"
    assert mc.stream_calls == 1
    assert mc.non_stream_calls == 0


@pytest.mark.asyncio
async def test_summary_cap_is_ycode_20k():
    mc = _FakeMC()
    await eng._summary_call(mc, [], None)
    assert mc.seen_kwargs[0]["max_tokens"] == 20_000
    assert mc.seen_kwargs[0]["tools"] is None
    assert mc.seen_kwargs[0]["effort"] is None


@pytest.mark.asyncio
async def test_stream_failure_before_commit_falls_back_to_non_stream():
    # YCode's rule: nothing committed -> the non-streaming fallback runs.
    mc = _FakeMC(stream_error=ModelError("connection dropped"))
    text = await eng._summary_call(mc, [], None)
    assert text == "<summary>NON-STREAM</summary>"
    assert mc.stream_calls == 1
    assert mc.non_stream_calls == 1
    assert mc.seen_kwargs[1]["stream"] is False
    assert mc.seen_kwargs[1]["max_tokens"] == 20_000


@pytest.mark.asyncio
async def test_stream_failure_after_commit_propagates():
    # YCode's rule: content committed -> a replay would duplicate it; the
    # error propagates instead of falling back.
    async def _partial_then_fail(texts):
        async def gen():
            yield {"type": "content", "text": "partial..."}
            raise ModelError("stream died mid-response")
        return gen()

    mc = _FakeMC(stream_factory=_partial_then_fail)
    with pytest.raises(ModelError):
        await eng._summary_call(mc, [], None)
    assert mc.non_stream_calls == 0


@pytest.mark.asyncio
async def test_cancel_propagates_never_falls_back():
    mc = _FakeMC(stream_error=ModelCancelled("cancelled by user"))
    with pytest.raises(ModelCancelled):
        await eng._summary_call(mc, [], None)
    assert mc.non_stream_calls == 0


@pytest.mark.asyncio
async def test_empty_stream_falls_back_to_non_stream():
    # A stream that committed nothing (empty content) takes the fallback -
    # YCode's "nothing committed" gate.
    def _empty(_texts):
        # Accept the factory argument _FakeMC.chat passes (the test's point
        # is a clean EOF with nothing committed, not a TypeError).
        async def gen():
            yield {"type": "finish", "reason": "stop"}
        return gen()

    mc = _FakeMC(stream_factory=_empty)
    text = await eng._summary_call(mc, [], None)
    assert text == "<summary>NON-STREAM</summary>"
    assert mc.non_stream_calls == 1

@pytest.mark.asyncio
async def test_whitespace_then_model_error_takes_fallback():
    """#1216 review round 2: whitespace deltas are not committed content.
    A stream that yields whitespace and then dies with a ModelError must
    take the non-streaming fallback - the old code marked the response
    committed on any non-empty text, so the exception propagated and the
    fold was lost on a request that never produced usable content."""
    async def _ws_then_error(texts):
        async def gen():
            yield {"type": "content", "text": "   "}
            yield {"type": "content", "text": "\n"}
            raise ModelError("stream dropped after whitespace")
        return gen()

    mc = _FakeMC(stream_factory=_ws_then_error)
    text = await eng._summary_call(
        mc, [{"role": "user", "content": "t"}], None
    )
    assert "NON-STREAM" in text
    assert mc.stream_calls == 1
    assert mc.non_stream_calls == 1
