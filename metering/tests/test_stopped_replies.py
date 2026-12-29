# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""A reply that is stopped before its end is charged for what had passed.

As test_gateway_usage.py, with the sweeper's own handler as the third function
on the one table: a request is admitted, its reply is cut, the sweeper runs and
the debit function charges what the sweeper hands it."""

import json
import threading
import time
import types
from unittest import mock

import pytest
from botocore.exceptions import ClientError

import test_debit_logic as dl
import test_sweeper as sw
from test_gateway_usage import (
    _lifetimes, _usd_1h, _written_stream, path_1h, CHAT, MESSAGES, MODELS, OPUS, RATES, RESPONSES, RID, UNCHANGED, USAGE, _admit, _batches, _counter, _estimates,
    _ledger, _pass_on, _request, _reply_event, _stream, _unmatched, _usd, _whole, context, debit, path)
from test_served_caps import bare_interceptor

assert path and path_1h  # the fixtures
LANES = pytest.mark.parametrize("lane", list(MODELS))
PROMPT = "Tell me of the sea. " * 60   # 1,200 characters with the last space
LEAST = (1199 + 1) * 5 // 30           # and its tokens, at six characters each
DELTA = "the grey waves and the wind, on and on; "  # 40 characters, 6.67 tokens

EVENT = {
    CHAT: lambda text, n: {"choices": [{"index": 0, "delta": {"content": text}}], "usage": None},
    RESPONSES: lambda text, n: {"type": "response.output_text.delta", "delta": text, "sequence_number": n},
    MESSAGES: lambda text, n: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
}
START = {
    CHAT: [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}],
    RESPONSES: [{"type": "response.created", "sequence_number": 0, "response": {"usage": None}},
                {"type": "response.output_item.added", "sequence_number": 1, "item": {}}],
    MESSAGES: [{"type": "message_start", "message": {"usage": {
        "input_tokens": 100, "cache_read_input_tokens": 600, "cache_creation_input_tokens": 300, "output_tokens": 1}}}],
}


def _ask(lane, text=PROMPT, **more):
    said = {"input": text} if lane == RESPONSES else {"messages": [{"role": "user", "content": text}]}
    return _request(lane, **said, **more)


def _begun(lane, texts):
    return START[lane] + [EVENT[lane](t, n) for n, t in enumerate(texts, 10)]


def _seen(path, request_id=RID):
    return path.table.rows.get((f"EST#est#{request_id}", "SEEN"))


@pytest.fixture
def sweep(path, monkeypatch):
    """Runs the sweeper so many seconds from now, and the debits it queues."""
    def query(**kw):
        cutoff = int(kw["ExpressionAttributeValues"][":cutoff"]["N"])
        return {"Items": [dict(r) for (_, sk), r in path.table.rows.items()
                          if sk == "EST" and r["state"]["S"] == "OPEN" and int(r["created_at"]["N"]) < cutoff]}
    path.table.query = query

    def run(after=1000, **load):
        started = int(time.time())
        with monkeypatch.context() as m:
            mod = sw._load(m, path.table, **load)
            mod.debit = path.queue
            m.setattr(mod.time, "time", lambda: started + after)
            mod.handler({}, None)
        path.queue.run()
        return mod
    return run


# ── The charge of a reply cut on each lane ──────────────────────────────────

@LANES
@pytest.mark.parametrize("rate", [None, "input"])
def test_a_stopped_reply_is_charged_what_had_passed(path, sweep, capsys, lane, rate):
    _admit(path, _ask(lane))
    held = _counter(path)["est_usd"]
    _pass_on(path, _batches(lane, _begun(lane, [DELTA] * 30)))  # and no more comes
    assert path.queue.held == [] and _estimates(path) == {RID: "OPEN"} and _unmatched(capsys) == []

    sweep(rate=rate)
    (row,) = _ledger(path)
    output = 30 * 40 * 5 // 30
    if lane == MESSAGES:  # its start says what the input was
        tin, usd = 1000, 100 * RATES["input"] + 600 * RATES["cache_read"] + 300 * RATES["cache_write"]
    else:
        tin, usd = LEAST, LEAST * RATES["input" if rate else "cache_read"]
        assert float(row["rate_in"]["N"]) == RATES["input" if rate else "cache_read"] / 1e6
    usd = (usd + output * RATES["output"]) / 1e6
    assert (row["tokens_in"]["N"], row["tokens_out"]["N"]) == (str(tin), str(output))
    assert float(row["usd"]["N"]) == pytest.approx(usd) and usd < held
    assert (row["source"]["S"], row["state"]["S"]) == ("GATEWAY_PARTIAL", "SETTLED") and "capped" not in row
    counter = _counter(path)
    assert counter["used_usd"] == pytest.approx(usd) and counter["est_usd"] == pytest.approx(0)
    assert _estimates(path) == {RID: "SETTLED"}


@LANES
def test_a_reply_stopped_before_any_text_is_charged_its_input(path, sweep, lane):
    _admit(path, _ask(lane))
    _pass_on(path, _batches(lane, START[lane]))
    sweep()
    (row,) = _ledger(path)
    assert row["tokens_out"]["N"] == "0" and float(row["usd"]["N"]) > 0


def test_a_model_without_a_cache_read_rate_is_charged_its_input_at_the_input_rate(path, sweep):
    _admit(path, _ask(CHAT, model="vendor.cheap"))
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA])))
    sweep()
    (row,) = _ledger(path)
    assert float(row["rate_in"]["N"]) == pytest.approx(0.01 / 1e6) and "rate_fallback" not in row
    assert float(row["usd"]["N"]) == pytest.approx((LEAST + 6) * 0.01 / 1e6)


def test_a_stopped_reply_is_never_charged_more_than_its_estimate(path, sweep):
    _admit(path, _ask(CHAT, text="hi", max_tokens=10))
    held = _counter(path)["est_usd"]
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA] * 300)))
    sweep()
    (row,) = _ledger(path)
    assert float(row["usd"]["N"]) == pytest.approx(held) and row["capped"] == {"BOOL": True}
    assert _counter(path)["est_usd"] == pytest.approx(0)


def test_a_reply_the_provider_did_not_give_is_refunded(path, sweep):
    error = {CHAT: {"error": {"message": "x"}}, MESSAGES: {"type": "error", "error": {"type": "overloaded_error"}},
             RESPONSES: {"type": "response.failed", "sequence_number": 90, "response": {"usage": None}}}
    for lane in MODELS:
        _admit(path, _ask(lane), f"refused {lane}")
        _pass_on(path, [_whole(lane, {"error": {}}, 429)], f"refused {lane}")
        _admit(path, _ask(lane), f"at once {lane}")
        _pass_on(path, _batches(lane, [error[lane]]), f"at once {lane}")
        assert _seen(path, f"refused {lane}") is _seen(path, f"at once {lane}") is None
        _admit(path, _ask(lane), f"in the middle {lane}")
        _pass_on(path, _batches(lane, _begun(lane, [DELTA] * 5)) + _batches(lane, [error[lane]]), f"in the middle {lane}")
    sweep()
    assert _ledger(path) == [] and set(_estimates(path).values()) == {"REFUNDED"} and len(_estimates(path)) == 9
    assert _counter(path)["est_usd"] == pytest.approx(0)


def test_a_reply_that_runs_longer_than_the_stream_limit_is_not_closed_under_way(path, sweep, monkeypatch):
    _admit(path, _ask(CHAT))
    later = time.time() + 1000
    with mock.patch.object(path.mod.time, "time", return_value=later):
        _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA])))
    sweep(after=1200)
    assert _estimates(path) == {RID: "OPEN"} and _ledger(path) == []
    _pass_on(path, _batches(CHAT, _stream(CHAT)))
    path.queue.run()
    assert _counter(path)["used_usd"] == pytest.approx(_usd())


# ── A reply that ended, and was not charged ─────────────────────────────────

@LANES
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
def test_a_debit_that_never_ran_is_charged_the_reported_usage(path, sweep, lane, stream):
    _admit(path, _request(lane, stream=stream))
    _pass_on(path, _batches(lane, _stream(lane)) if stream else [_whole(lane, {"usage": USAGE[lane]})])
    lost = path.queue.held.pop()
    sweep()
    (row,) = _ledger(path)
    assert float(row["usd"]["N"]) == pytest.approx(_usd()) and row["source"]["S"] == "GATEWAY"
    debit.handler(lost, None)  # sent again by hand, after the sweep
    assert len(_ledger(path)) == 1 and path.table.metrics.count("DuplicateSettles") == 1
    assert "UnmatchedReplies" not in path.table.metrics


@pytest.mark.parametrize("per_batch", [2, 4], ids=["in batches", "in one batch"])
def test_the_one_hour_cache_writes_of_a_debit_that_never_ran_keep_their_rate(path_1h, sweep, per_batch):
    _admit(path_1h, _request(MESSAGES))
    _pass_on(path_1h, _batches(MESSAGES, _written_stream(120), per_batch))
    path_1h.queue.held.pop()
    sweep()
    (row,) = _ledger(path_1h)
    assert float(row["usd"]["N"]) == pytest.approx(_usd_1h(120)) and row["tokens_cache_write_1h"] == {"N": "120"}


def test_a_stopped_reply_is_charged_the_one_hour_cache_writes_of_its_start(path_1h, sweep):
    _admit(path_1h, _ask(MESSAGES))
    begun = _begun(MESSAGES, [DELTA] * 30)
    begun[0] = {"type": "message_start", "message": {"usage": {
        "input_tokens": 100, "cache_read_input_tokens": 600, "output_tokens": 1, **_lifetimes(300)}}}
    _pass_on(path_1h, _batches(MESSAGES, begun))
    sweep()
    (row,) = _ledger(path_1h)
    assert float(row["usd"]["N"]) == pytest.approx(_usd_1h(300) + 100 * RATES["output"] / 1e6)  # 200 out, not 100


def test_a_stream_that_ends_without_usage_is_charged_by_its_text(path, sweep):
    _admit(path, _ask(CHAT))
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA] * 3) + [
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, "[DONE]"]))
    sweep()
    (row,) = _ledger(path)
    assert row["tokens_out"]["N"] == "20" and row["source"]["S"] == "GATEWAY_PARTIAL"


def test_counts_that_come_after_the_reply_was_charged_change_nothing(path, sweep):
    _admit(path, _ask(CHAT))
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA])))
    with mock.patch.object(path.queue, "run"):
        sweep()
        sweep(after=1300)
    assert len(path.queue.held) == 2  # two runs met it before the debit ran
    path.queue.run()
    assert len(_ledger(path)) == 1 and _estimates(path) == {RID: "SETTLED"}
    assert "UnmatchedReplies" not in path.table.metrics and "DuplicateSettles" not in path.table.metrics


# ── The row ─────────────────────────────────────────────────────────────────

@LANES
def test_the_row_holds_counts_and_times_and_no_text(path, lane):
    _admit(path, _ask(lane))
    _pass_on(path, _batches(lane, _begun(lane, ["a secret "] * 4)))
    row = _seen(path)
    counts = {"units", "texts", "seen_at", "ttl"}
    counts |= {RESPONSES: {"last_event"}, MESSAGES: {"input_tokens", "cached_tokens", "cache_write_tokens"}}.get(lane, set())
    assert set(row) == {"pk", "sk"} | counts  # none of the names an index of the table is on
    assert all(set(row[name]) == {"N"} for name in counts) and row["texts"]["N"] == "4"
    assert int(row["ttl"]["N"]) - int(row["seen_at"]["N"]) == 7 * 24 * 3600


def test_a_responses_batch_delivered_twice_is_counted_once(path):
    _admit(path, _ask(RESPONSES))
    batches = _batches(RESPONSES, _begun(RESPONSES, [DELTA] * 8))
    for batch in batches:
        _pass_on(path, [batch, batch])
    assert _seen(path)["texts"]["N"] == "8"


@LANES
def test_a_write_that_fails_does_not_touch_the_reply_or_its_charge(path, capsys, lane):
    _admit(path, _request(lane))
    path.mod.note_ddb = mock.Mock(update_item=mock.Mock(side_effect=RuntimeError("down")))
    _pass_on(path, _batches(lane, _stream(lane), size=1))
    path.queue.run()
    assert _counter(path)["used_usd"] == pytest.approx(_usd()) and _unmatched(capsys) == []
    # then none for a while, but the one that holds the reply's usage
    assert path.mod.note_ddb.update_item.call_count == path.mod.NOTE_FAILURES + 1


def test_a_slow_store_costs_a_reply_two_waits_and_then_none_for_a_while(path, monkeypatch):
    released = threading.Event()
    slow = path.mod.note_ddb = mock.Mock(update_item=mock.Mock(side_effect=lambda **kw: released.wait(5)))
    monkeypatch.setattr(path.mod, "NOTE_S", 0.05)
    started = time.monotonic()
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA] * 60)))
    took = time.monotonic() - started
    released.set()
    assert 0.1 <= took < 0.5 and slow.update_item.call_count == 2
    monkeypatch.setitem(path.mod._note_state, "until", 0.0)
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA])))  # one batch
    assert slow.update_item.call_count == 3


def test_the_pause_is_ten_seconds_and_begins_at_two_failures_in_a_row(path, monkeypatch):
    clock = types.SimpleNamespace(now=100.0)
    monkeypatch.setattr(path.mod, "time", types.SimpleNamespace(
        monotonic=lambda: clock.now, time=time.time, sleep=time.sleep, gmtime=time.gmtime, strftime=time.strftime))
    down, up = RuntimeError("down"), None
    store = path.mod.note_ddb = mock.Mock(update_item=mock.Mock(side_effect=[down, up, down, down, up]))
    batch = _batches(CHAT, _begun(CHAT, [DELTA])[1:])
    for calls in (1, 2, 3, 4, 4):
        _pass_on(path, batch)
        assert store.update_item.call_count == calls
    clock.now += 9.9
    _pass_on(path, batch)
    assert store.update_item.call_count == 4
    clock.now += 0.2
    _pass_on(path, batch)
    assert store.update_item.call_count == 5


@pytest.mark.parametrize("end", ["usage", "error"])
def test_the_end_of_a_reply_is_written_during_the_pause(path, sweep, monkeypatch, end):
    _admit(path, _ask(CHAT))
    _pass_on(path, _batches(CHAT, _begun(CHAT, [DELTA] * 3)))
    monkeypatch.setitem(path.mod._note_state, "until", time.monotonic() + 10)
    if end == "usage":
        _pass_on(path, _batches(CHAT, _stream(CHAT)))
        path.queue.held.clear()  # and the debit is lost
        sweep()
        assert _counter(path)["used_usd"] == pytest.approx(_usd())
    else:
        _pass_on(path, _batches(CHAT, [{"error": {"message": "x"}}]))
        sweep()
        assert _ledger(path) == [] and _estimates(path) == {RID: "REFUNDED"}


@pytest.mark.parametrize("lane, alive", [(MESSAGES, {"type": "ping"}), (RESPONSES, {"type": "keepalive", "sequence_number": 99})])
def test_a_reply_that_sends_only_keep_alives_is_still_running(path, sweep, lane, alive):
    _admit(path, _ask(lane))
    _pass_on(path, _batches(lane, [alive]))
    assert _seen(path) is None  # not begun: no row
    _pass_on(path, _batches(lane, _begun(lane, [DELTA])))
    counted = _seen(path)["units"]
    with mock.patch.object(path.mod.time, "time", return_value=time.time() + 1000):
        _pass_on(path, _batches(lane, [alive]))
    sweep(after=1200)
    assert _estimates(path) == {RID: "OPEN"} and _ledger(path) == [] and _seen(path)["units"] == counted


@pytest.mark.parametrize("stream", [True, False])
def test_a_reply_that_ends_with_a_usage_nobody_can_read(path, sweep, capsys, stream):
    _admit(path, _ask(MESSAGES))
    end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": "x"}}
    _pass_on(path, _batches(MESSAGES, _begun(MESSAGES, [DELTA] * 3) + [end]) if stream
             else [_whole(MESSAGES, {"usage": {"output_tokens": "x"}, "content": [{"type": "text", "text": DELTA}]})])
    assert [u["reason"] for u in _unmatched(capsys)] == ["no_usage"]
    sweep()
    assert _estimates(path) == {RID: "SETTLED" if stream else "REFUNDED"}
    assert [row["tokens_out"]["N"] for row in _ledger(path)] == (["20"] if stream else [])


def test_a_refused_condition_is_an_answer_and_not_a_failure(path):
    error = ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
    path.mod.note_ddb = mock.Mock(update_item=mock.Mock(side_effect=error))
    _pass_on(path, _batches(RESPONSES, _begun(RESPONSES, [DELTA] * 12)))
    assert path.mod.note_ddb.update_item.call_count == 5 and path.mod._note_state["failed"] == 0


def test_the_last_batch_does_not_wait_for_one_call_and_then_for_the_other(path, monkeypatch):
    path.mod.note_ddb = mock.Mock(update_item=lambda **kw: time.sleep(0.2))
    monkeypatch.setattr(path.queue, "invoke", lambda **kw: time.sleep(0.2) or {"StatusCode": 202})
    started = time.monotonic()
    _pass_on(path, _batches(CHAT, _stream(CHAT)[-2:]))
    assert time.monotonic() - started < 0.35


def test_no_thread_for_the_write_leaves_the_hand_over_in_place(path):
    _admit(path, _request(CHAT))
    with mock.patch.object(path.mod.threading.Thread, "start", autospec=True, side_effect=RuntimeError("no thread")):
        assert callable(path.mod._note(RID, usage={"input_tokens": 1}))


def test_the_write_has_one_try_and_a_quarter_of_a_second():
    mod, built = bare_interceptor()
    config = [kw["config"] for service, kw in built if service == "dynamodb"][-1]
    assert mod.NOTE_S == 0.25 and config.retries == {"total_max_attempts": 1}
    assert config.connect_timeout <= mod.NOTE_S and config.read_timeout <= mod.NOTE_S


def test_a_reply_without_an_id_has_no_row(path):
    ctx = context(None)
    for ev in _batches(CHAT, _begun(CHAT, [DELTA])):
        assert path.mod.lambda_handler(ev, ctx) == UNCHANGED
    assert not [k for k in path.table.rows if k[1] == "SEEN"]


# ── The count ───────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def seen():
    return bare_interceptor()[0].seen


@pytest.mark.parametrize("text, tokens", [
    ("", 0), (None, 0), (7, 0), ("ab cd " * 10, 10), ("漢字仮名" * 10, 12), ("한국어" * 10, 9), ("да нет " * 6, 7),
    # a word and its space are one token at most, up to twenty letters
    ("telecommunications " * 10, 10), ("ответственность " * 10, 10), ("a" + "bc" * 30, 7),
    (" " * 4000, 0), ("=" * 4000, 0), ("a" + "\n" * 600 + "b", 0), ("ab  cd\n\n\t" * 60, 60),
])
def test_text_is_counted_by_its_characters(seen, text, tokens):
    assert seen.tokens(seen.units(text)) == tokens


def _batch(seen, lane, *events):
    b = seen.Batch(list(events), lane)
    return seen.tokens(b.units), b.texts, b.begun, b.failed


SIX = "ab cd " * 6  # six tokens


@pytest.mark.parametrize("lane, event, found", [
    (CHAT, {"choices": [{"delta": {"content": SIX}}]}, (6, 1, True, False)),
    (CHAT, json.dumps({"choices": [{"delta": {"content": SIX}}]}), (6, 1, True, False)),
    (CHAT, {"choices": [{"delta": {"reasoning_content": SIX, "reasoning": SIX}}]}, (6, 1, True, False)),
    (CHAT, {"choices": [{"delta": {"reasoning": SIX, "content": SIX}}]}, (12, 1, True, False)),
    (CHAT, {"choices": [{"delta": {"tool_calls": [{"id": SIX, "function": {"name": SIX, "arguments": SIX}}, None]}}]},
     (6, 1, True, False)),
    (CHAT, {"choices": [{"delta": {"content": ""}}]}, (0, 0, True, False)),
    (CHAT, {"choices": [{"delta": None}, 7]}, (0, 0, True, False)),
    (CHAT, "[DONE]", (0, 0, False, False)), (CHAT, None, (0, 0, False, False)),
    (CHAT, {"error": {"message": SIX}}, (0, 0, False, True)),
    *[(RESPONSES, {"type": f"response.{kind}.delta", "delta": SIX}, (6, 1, True, False)) for kind in (
        "output_text", "refusal", "reasoning_text", "function_call_arguments", "custom_tool_call_input",
        "mcp_call_arguments")],
    (RESPONSES, {"type": "response.reasoning_summary_text.delta", "delta": SIX}, (0, 0, True, False)),
    (RESPONSES, {"type": "response.output_text.done", "text": SIX}, (0, 0, False, False)),
    (RESPONSES, {"type": "response.created"}, (0, 0, False, False)), (RESPONSES, {"type": 7}, (0, 0, False, False)),
    (RESPONSES, {"type": "error"}, (0, 0, False, True)),
    (MESSAGES, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": SIX}}, (6, 1, True, False)),
    (MESSAGES, {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": SIX}}, (6, 1, True, False)),
    (MESSAGES, {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": SIX}},
     (6, 1, True, False)),
    (MESSAGES, {"type": "content_block_delta", "delta": {"type": "signature_delta", "signature": SIX}}, (0, 0, True, False)),
    (MESSAGES, {"type": "content_block_delta", "delta": {"type": [], "text": SIX}}, (0, 0, True, False)),
    (MESSAGES, {"type": "ping"}, (0, 0, False, False)), (MESSAGES, {"type": "message_start"}, (0, 0, True, False)),
])
def test_what_one_event_shows(seen, lane, event, found):
    assert _batch(seen, lane, event) == found


BLOB = "q7Zk+Yw/" * 1000  # an id, a signature, a file: varied, so that counting it would show
TOOL = {"type": "function", "function": {"name": BLOB, "description": SIX, "parameters": {"description": SIX}}}


@pytest.mark.parametrize("lane, body, tokens", [
    (CHAT, {"messages": [{"role": "system", "content": SIX}, {"role": "user", "content": [
        {"type": "text", "text": SIX}, {"type": "image_url", "image_url": {"url": "data:" + BLOB}}]}]}, 12),
    (CHAT, {"messages": [{"role": "assistant", "content": f"<think>{SIX}\n{SIX}</think>{SIX}",
                          "tool_calls": [{"function": {"arguments": SIX}}, {"function": None}]},
                         {"role": "tool", "content": SIX}], "tools": [TOOL, 7]}, 24),
    (RESPONSES, {"instructions": SIX, "input": SIX, "tools": [{"type": "function", "description": SIX}]}, 18),
    (RESPONSES, {"input": [{"role": "user", "content": [{"type": "input_text", "text": SIX},
                                                        {"type": "input_file", "file_data": BLOB}]},
                           {"type": "reasoning", "content": [{"text": SIX}], "encrypted_content": BLOB},
                           {"type": "function_call", "call_id": BLOB, "arguments": SIX},
                           {"type": "function_call_output", "call_id": BLOB, "output": SIX}]}, 18),
    (MESSAGES, {"system": [{"type": "text", "text": SIX}], "messages": [
        {"role": "assistant", "content": [{"type": "thinking", "thinking": SIX, "signature": BLOB},
                                          {"type": "tool_use", "id": BLOB, "input": {"a": [SIX, 7]}}]},
        {"role": "user", "content": [{"type": "tool_result", "content": [{"type": "text", "text": SIX}]},
                                     {"type": "image", "source": {"data": BLOB}}]}]}, 18),
    (CHAT, {"messages": [{"role": "assistant", "content": f"{SIX}<think>{BLOB}</think><think>{SIX}"}]}, 13),
    (CHAT, {"messages": 7}, 0), (CHAT, {}, 0), (RESPONSES, {"input": [None, {"content": 7}]}, 0),
])
def test_the_least_a_request_can_be(seen, lane, body, tokens):
    assert seen.request_tokens(body, lane) == tokens


def test_reasoning_tags_that_are_never_closed_take_no_time(seen):
    started = time.monotonic()
    seen.request_tokens({"messages": [{"role": "assistant", "content": "<think>" * 200_000}]}, CHAT)
    assert time.monotonic() - started < 2


WORDS = "the sea and the wind " * 100  # 2,100 characters


def _asked(*texts):
    return {"messages": [{"role": "user", "content": [{"type": "text", "text": t} for t in texts]}]}


def test_the_count_of_a_request_stops_at_its_limit(seen, monkeypatch):
    whole = seen.request_tokens(_asked(WORDS), CHAT)
    monkeypatch.setattr(seen, "REQUEST_CHARACTERS", 1050)
    cut = seen.request_tokens(_asked(WORDS), CHAT)
    assert whole * 0.45 < cut < whole * 0.51  # a long text counts up to the limit
    assert seen.request_tokens(_asked(WORDS, WORDS), CHAT) == cut  # and nothing behind it does
    with mock.patch.object(seen, "units", wraps=seen.units) as counted:
        seen.request_tokens(_asked(WORDS, WORDS), CHAT)
    assert [len(c.args[0]) <= 1050 for c in counted.call_args_list] == [True]


def test_texts_that_each_fit_reach_the_limit_together(seen, monkeypatch):
    monkeypatch.setattr(seen, "REQUEST_CHARACTERS", 5000)
    with mock.patch.object(seen, "units", wraps=seen.units) as counted:
        seen.request_tokens(_asked(*[WORDS] * 10), CHAT)
    assert [len(c.args[0]) for c in counted.call_args_list[:2]] == [2100, 2100]
    assert sum(len(c.args[0]) for c in counted.call_args_list) <= 5000


def test_the_limit_is_what_the_guide_says(seen):
    guide = " ".join((sw.HERE.parents[1] / "docs/METERING.md").read_text().split())
    assert "stops at one million characters, of which each part of a message takes 20 beside" in guide
    assert (seen.REQUEST_CHARACTERS, seen.PART_CHARACTERS) == (1_000_000, 20)


@pytest.mark.parametrize("text", [
    WORDS, "telecommunications " * 20, "a" * 300, "ab" + "-" * 300, "漢字" * 100 + "。" * 90, "x \n\t " * 60, " " * 300,
    "one" + " \n" * 100 + "two", "aaab" * 80])
def test_a_text_that_is_cut_never_counts_above_the_whole(seen, monkeypatch, text):
    whole = seen.units(text)
    for limit in range(seen.PART_CHARACTERS, len(text) + 2 * seen.PART_CHARACTERS):
        monkeypatch.setattr(seen, "REQUEST_CHARACTERS", limit)
        request = seen._Request()
        try:
            request.text(text)
        except seen._Full:
            pass
        assert request.units <= whole, limit


@pytest.mark.parametrize("lane, body", [
    (CHAT, _asked(*[""] * 1000)), (CHAT, {"messages": [{"role": "user", "content": [7] * 1000}]}),
    (CHAT, {"messages": [{"role": "user"}] * 1000}), (CHAT, {"tools": [{}] * 1000}),
    (MESSAGES, {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "input": {"a": [7] * 1000}}]}]}),
    (MESSAGES, {"messages": [{"role": "assistant", "content": [{"type": "tool_use", "input": {"a": [[]] * 1000}}]}]}),
    (RESPONSES, {"input": [{"type": "function_call"}] * 1000}),
    (CHAT, {"messages": [{"role": "assistant", "tool_calls": [{"function": None}] * 1000}]}),
])
def test_very_many_parts_without_text_end_the_count_too(seen, monkeypatch, lane, body):
    monkeypatch.setattr(seen, "REQUEST_CHARACTERS", 100 * seen.PART_CHARACTERS)
    with mock.patch.object(seen._Request, "text", autospec=True, side_effect=seen._Request.text) as counted:
        seen.request_tokens(body, lane)
    assert counted.call_count == 100


def test_the_limit_is_above_an_ordinary_long_request(seen):
    text = WORDS * 400  # 840,000 characters
    assert seen.request_tokens(_asked(text), CHAT) == seen.tokens(seen.units(text))


def test_a_request_whose_text_cannot_be_counted_is_admitted(path):
    with mock.patch.object(path.mod.seen, "request_tokens", side_effect=RecursionError()):
        _admit(path, _ask(CHAT))
    assert path.table.rows[(f"EST#est#{RID}", "EST")]["least_input"] == {"N": "0"}


def test_the_sweeper_and_the_interceptor_count_in_the_same_units(path, sweep, seen):
    assert sweep().UNITS_PER_TOKEN == seen.UNITS_PER_TOKEN
