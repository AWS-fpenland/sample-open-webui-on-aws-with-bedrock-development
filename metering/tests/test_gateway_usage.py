# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""A reply is charged from the usage the gateway saw in it.

These tests drive the interceptor's own handler through both of the gateway's
calls for a request, on one table, and hand what it queues to the debit
function's own handler: admission, reply, debit. The event shapes, the usage of
each lane and the place of the request's id are those recorded from a gateway
(streams in batches of parsed events, the id in the client context)."""

import base64
import copy
import json
import logging
import threading
import time
import types
from unittest import mock

import pytest

import test_debit_logic as dl
from test_interceptor import FakeDdb, gw_event, load_interceptor, mint_jwt
from test_served_caps import bare_interceptor

debit = dl.debit
OPUS = "anthropic.claude-opus-5"
CHAT, RESPONSES, MESSAGES = "chat/completions", "responses", "messages"
MODELS = {CHAT: "qwen.qwen3-32b", RESPONSES: "openai.gpt-5.6", MESSAGES: OPUS}
RATES = {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25}
GLOBAL_RATES = {k: v / 2 for k, v in RATES.items()}
UNCHANGED = {"interceptorOutputVersion": "1.0", "http": {}}
RID = "5b0c1c1e-3f43-4c0e-9d51-0c3f8d2a7e10"


def context(request_id=RID):
    custom = {} if request_id is None else {"REQUEST_ID": request_id}
    return types.SimpleNamespace(client_context=types.SimpleNamespace(custom=custom))


def _request(lane, model=None, stream=True, **body):
    said = {"input": "hi"} if lane == RESPONSES else {"messages": [{"role": "user", "content": "hi"}]}
    return gw_event(f"/v1/{lane}", {"model": f"bedrock/{model or MODELS[lane]}", "stream": stream, **said, **body},
                    mint_jwt("alice"))


# The provider's report of 1,000 input tokens (600 read from a cache, 300
# written to one) and 100 output tokens, as each lane words it.
USAGE = {
    CHAT: {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100,
           "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 300}},
    RESPONSES: {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100,
                "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 300}},
    MESSAGES: {"input_tokens": 100, "output_tokens": 100, "cache_read_input_tokens": 600,
               "cache_creation_input_tokens": 300},
}
COUNTS = {"input_tokens": 1000, "output_tokens": 100, "cached_tokens": 600, "cache_write_tokens": 300}


def _usd(rates=RATES):
    return (100 * rates["input"] + 600 * rates["cache_read"] + 300 * rates["cache_write"] + 100 * rates["output"]) / 1e6


def _stream(lane, usage=None):
    """The events of one streamed reply; the usage is in the last that holds data."""
    usage = USAGE[lane] if usage is None else usage
    if lane == CHAT:
        return [{"id": "chatcmpl-1", "choices": [{"index": 0, "delta": {"content": "Hi"}}], "usage": None},
                {"id": "chatcmpl-1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": None},
                {"id": "chatcmpl-1", "choices": [], "usage": usage}, "[DONE]"]
    if lane == RESPONSES:
        return [{"type": "response.created", "response": {"id": "resp_1", "status": "in_progress", "usage": None}},
                {"type": "response.output_text.delta", "delta": "Hi"},
                {"type": "response.completed", "response": {"id": "resp_1", "status": "completed", "usage": usage}}]
    return [{"type": "message_start", "message": {"id": "msg_1", "usage": {"input_tokens": 100, "output_tokens": 1}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": usage},
            {"type": "message_stop"}]


def _reply_event(lane, status=200, **response):
    ev = gw_event(f"/v1/{lane}", {"model": "x"}, None)
    ev["http"]["gatewayResponse"] = {"statusCode": status, "headers": {}, **response}
    return ev


def _batches(lane, events, size=3):
    return [_reply_event(lane, isStreamingResponse=True, events=[{"data": e} for e in events[i:i + size]])
            for i in range(0, len(events), size)]


def _whole(lane, body, status=200):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return _reply_event(lane, status, isStreamingResponse=False, body=base64.b64encode(raw).decode())


class _Lambda:
    """The asynchronous invoke: the event is held, and run when the test says."""

    def __init__(self):
        self.held, self.error, self.status = [], None, 202

    def invoke(self, FunctionName, InvocationType, Payload):
        assert (FunctionName, InvocationType) == ("the-debit", "Event")
        if self.error:
            raise self.error
        if self.status == 202:
            self.held.append(json.loads(Payload))
        return {"StatusCode": self.status}

    def run(self):
        while self.held:
            debit.handler(self.held.pop(0), None)


@pytest.fixture
def path(monkeypatch):
    """The interceptor and the debit function on one table."""
    ddb, table = FakeDdb(), dl._FakeTable(pricing=())
    table.rows = ddb.items
    for model in MODELS.values():
        table.put(dl._grid_row(model, {"in_region": {"standard": {"default": RATES}},
                                       "global": {"standard": {"default": GLOBAL_RATES}}}))
    table.put(dl._grid_row("vendor.cheap", {"in_region": {"standard": {"default": {"input": 0.01, "output": 0.01}}}}))
    table.metrics = []
    monkeypatch.setattr(debit, "ddb", table)
    monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: table.metrics.append(name))
    debit._catalog_cache.clear()
    mod = load_interceptor(ddb, DEBIT_FUNCTION="the-debit")
    queue = mod.debit = _Lambda()
    return types.SimpleNamespace(mod=mod, table=table, queue=queue)


def _admit(path, event, request_id=RID):
    out = path.mod.lambda_handler(event, context(request_id))
    assert "transformedGatewayRequest" in out["http"], out
    return out


def _pass_on(path, events, request_id=RID):
    for ev in events:
        before = copy.deepcopy(ev)
        assert path.mod.lambda_handler(ev, context(request_id)) == UNCHANGED
        assert ev == before


def _counter(path):
    row, = (r for (pk, _), r in path.table.rows.items() if pk.startswith("USE#alice#"))
    return {k: float(v["N"]) for k, v in row.items() if "N" in v}


def _ledger(path):
    return [path.table.rows[k] for k in path.table.ledger()]


def _estimates(path):
    return {pk.removeprefix("EST#est#"): r["state"]["S"] for (pk, _), r in path.table.rows.items() if pk.startswith("EST#")}


def _unmatched(capsys):
    """The lines that are the interceptor's UnmatchedReplies metric."""
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    for line in lines:
        assert line["UnmatchedReplies"] == 1
        directive, = line["_aws"]["CloudWatchMetrics"]
        assert directive == {"Namespace": "Metering", "Dimensions": [[]],
                             "Metrics": [{"Name": "UnmatchedReplies", "Unit": "Count"}]}
    return [{k: v for k, v in line.items() if k not in ("_aws", "UnmatchedReplies")} for line in lines]


# ── The charge: the provider's counts at the admitted request's price ───────

LANES = pytest.mark.parametrize("lane", list(MODELS))


@LANES
@pytest.mark.parametrize("stream", [True, False], ids=["streamed", "whole"])
def test_a_reply_is_charged_the_usage_the_provider_reported(path, capsys, lane, stream):
    _admit(path, _request(lane, stream=stream))
    assert _estimates(path) == {RID: "OPEN"} and _counter(path)["est_usd"] > 0

    body = {"id": "x", "usage": USAGE[lane]}
    _pass_on(path, _batches(lane, _stream(lane)) if stream else [_whole(lane, body)])
    (queued,) = path.queue.held
    assert isinstance(queued["gateway_usage"].pop("ts"), int)
    assert queued == {"gateway_usage": {"request_id": RID, **COUNTS}}
    path.queue.run()

    c = _counter(path)
    assert c["used_usd"] == pytest.approx(_usd()) and c["est_usd"] == pytest.approx(0) and c["req_count"] == 1
    (row,) = _ledger(path)
    assert (row["sub"]["S"], row["model"]["S"], row["lane"]["S"], row["source"]["S"]) == (
        "alice", MODELS[lane], lane, "GATEWAY")
    assert row["billing_group"] == {"S": "engineering"} and row["groups"] == {"SS": ["engineering"]}
    assert _estimates(path) == {RID: "SETTLED"} and _unmatched(capsys) == []
    assert "UnmatchedReplies" not in path.table.metrics


APP_EVENTS = {
    "other counts": {"input_tokens": 1, "output_tokens": 1},
    "other cache counts": {"cached_tokens": 1000, "cache_write_tokens": 0},
    "another model": {"model": "vendor.cheap"},
    "a model the catalog does not hold": {"model": "vendor.never-published"},
    "another routing": {"model": f"global.{OPUS}"},
    "larger counts": {"input_tokens": 9_000_000, "output_tokens": 9_000_000},
}


@pytest.mark.parametrize("when", ["before the reply ends", "after it"])
@pytest.mark.parametrize("case", APP_EVENTS, ids=list(APP_EVENTS))
def test_the_applications_event_does_not_change_the_charge(path, case, when):
    event = {"detail": {"sub": "alice", "ts": dl.TS, "model": f"bedrock/{OPUS}", "response_id": "msg_1",
                        "source": "FILTER", **COUNTS, **APP_EVENTS[case]}}
    _admit(path, _request(MESSAGES))
    if when == "before the reply ends":
        debit.handler(event, None)
    _pass_on(path, _batches(MESSAGES, _stream(MESSAGES)))
    path.queue.run()
    if when == "after it":
        debit.handler(event, None)

    (row,) = _ledger(path)
    assert float(row["usd"]["N"]) == pytest.approx(_usd())
    assert (row["model"], row["routing"]) == ({"S": OPUS}, {"S": "in_region"})
    counters = [r for (pk, _), r in path.table.rows.items() if pk.startswith("USE#")]
    assert len(counters) == 1 and _counter(path)["used_usd"] == pytest.approx(_usd())


def test_the_price_is_that_of_the_routing_the_gateway_admitted(path):
    _admit(path, _request(MESSAGES, model=f"global.{OPUS}"))
    _pass_on(path, _batches(MESSAGES, _stream(MESSAGES)))
    path.queue.run()
    (row,) = _ledger(path)
    assert row["routing"] == {"S": "global"} and float(row["usd"]["N"]) == pytest.approx(_usd(GLOBAL_RATES))


def test_requests_of_one_body_at_once_are_each_charged_their_own_reply(path):
    ids = [f"id-{i}" for i in range(4)]
    for i in ids:
        _admit(path, _request(CHAT), i)
    for n, i in reversed(list(enumerate(ids))):  # they end in another order
        _pass_on(path, _batches(CHAT, _stream(CHAT, {"prompt_tokens": 100 + n, "completion_tokens": n})), i)
    path.queue.run()
    assert {r["idem"]["S"]: (r["tokens_in"]["N"], r["tokens_out"]["N"]) for r in _ledger(path)} == {
        f"req#{i}": (str(100 + n), str(n)) for n, i in enumerate(ids)}
    assert _counter(path)["est_usd"] == pytest.approx(0) and set(_estimates(path).values()) == {"SETTLED"}


# ── Cache writes that live one hour ─────────────────────────────────────────
# As the endpoint reports them (measured in December 2026): a whole reply has the
# writes by lifetime beside their sum; a stream has them in message_start only,
# and the sum alone in the message_delta that ends it.

RATE_1H = 10.0


def _lifetimes(one_hour, written=300):
    return {"cache_creation_input_tokens": written,
            "cache_creation": {"ephemeral_5m_input_tokens": written - one_hour, "ephemeral_1h_input_tokens": one_hour}}


def _written_stream(one_hour, end=None):
    events = _stream(MESSAGES, end)
    events[0]["message"]["usage"].update(_lifetimes(one_hour))
    return events


def _usd_1h(one_hour, written=300):
    return (100 * RATES["input"] + 600 * RATES["cache_read"] + (written - one_hour) * RATES["cache_write"]
            + one_hour * RATE_1H + 100 * RATES["output"]) / 1e6


@pytest.fixture
def path_1h(path):
    path.table.put(dl._grid_row(OPUS, {"in_region": {"standard": {"default": {**RATES, "cache_write_1h": RATE_1H}}}}))
    return path


@pytest.mark.parametrize("form", ["whole", "a stream in batches", "a stream in one batch"])
@pytest.mark.parametrize("one_hour", [300, 0, 120], ids=["one hour", "five minutes", "both"])
def test_a_cache_write_is_charged_at_the_rate_of_its_lifetime(path_1h, capsys, caplog, form, one_hour):
    path = path_1h
    _admit(path, _request(MESSAGES, stream=form != "whole"))
    calls = len(path.mod.ddb.calls)
    if form == "whole":
        _pass_on(path, [_whole(MESSAGES, {"id": "x", "usage": {**USAGE[MESSAGES], **_lifetimes(one_hour)}})])
    else:
        _pass_on(path, _batches(MESSAGES, _written_stream(one_hour), 2 if form == "a stream in batches" else 4))
    # the table is written only for a one-hour count that would be lost by the end
    noted = form == "a stream in batches" and one_hour > 0
    assert path.mod.ddb.calls[calls:] == (["update_item"] if noted else [])
    assert "not noted" not in caplog.text
    path.queue.run()

    (row,) = _ledger(path)
    assert float(row["usd"]["N"]) == pytest.approx(_usd_1h(one_hour))
    assert _counter(path)["used_usd"] == pytest.approx(_usd_1h(one_hour))
    assert _counter(path)["est_usd"] == pytest.approx(0)
    assert row["tokens_cache_write"] == {"N": "300"}
    assert row.get("tokens_cache_write_1h") == ({"N": str(one_hour)} if one_hour else None)
    assert _estimates(path) == {RID: "SETTLED"} and _unmatched(capsys) == []


@pytest.mark.parametrize("written, one_hour", [(500, 300), (200, 200), (0, 0)])
def test_the_sum_at_the_end_of_a_stream_bounds_its_one_hour_writes(path_1h, written, one_hour):
    path = path_1h
    _admit(path, _request(MESSAGES))
    _pass_on(path, _batches(MESSAGES, _written_stream(
        300, {**USAGE[MESSAGES], "cache_creation_input_tokens": written}), 2))
    path.queue.run()
    (row,) = _ledger(path)
    assert float(row["usd"]["N"]) == pytest.approx(_usd_1h(one_hour, written))


@pytest.mark.parametrize("fault", ["raises", "is slow", "finds no open estimate"])
def test_a_one_hour_count_that_cannot_be_kept_never_changes_the_reply(path_1h, capsys, monkeypatch, caplog, fault):
    path, released = path_1h, threading.Event()
    _admit(path, _request(MESSAGES))
    first, last = _batches(MESSAGES, _written_stream(300), 2)
    row = path.table.rows[(f"EST#est#{RID}", "EST")]
    if fault == "raises":
        monkeypatch.setattr(path.mod.ddb, "fail", True)
    elif fault == "is slow":
        monkeypatch.setattr(path.mod, "HAND_OVER_S", 0.01)
        monkeypatch.setattr(path.mod.ddb, "update_item", lambda **kw: released.wait(5))
    else:
        row["state"] = {"S": "EXPIRED"}
    started = time.monotonic()
    with caplog.at_level(logging.WARNING):
        _pass_on(path, [first])
    assert time.monotonic() - started < 2
    released.set()
    assert "cache_write_1h_tokens" not in row and RID in caplog.text and _unmatched(capsys) == []

    monkeypatch.setattr(path.mod.ddb, "fail", False)
    monkeypatch.setattr(path.mod, "HAND_OVER_S", 1.0)
    row["state"] = {"S": "OPEN"}
    _pass_on(path, [last])
    path.queue.run()
    assert _counter(path)["used_usd"] == pytest.approx(_usd_1h(0))  # not more than the usage reported


def test_a_one_hour_count_without_a_row_to_keep_it_on_writes_none(path_1h):
    path = path_1h
    _pass_on(path, _batches(MESSAGES, _written_stream(300), 2)[:1])
    _pass_on(path, _batches(MESSAGES, _written_stream(300), 2)[:1], request_id=None)
    assert _estimates(path) == {} and path.mod.ddb.calls == ["update_item"]


@pytest.mark.parametrize("start", [
    None, "message_start", "{", 7, {"type": "message_start"}, {"type": "message_start", "message": 7},
    *({"type": "message_start", "message": {"usage": u}} for u in (
        None, [], {"cache_creation": None}, {"cache_creation": 7}, {"cache_creation": {}},
        *({"cache_creation": {"ephemeral_1h_input_tokens": n}} for n in (None, "5", -1, 1.5, True, 0)))),
    {"type": "message_delta", "message": {"usage": _lifetimes(300)}},
])
def test_a_start_without_a_readable_one_hour_count_writes_nothing(path_1h, start):
    path = path_1h
    _pass_on(path, _batches(MESSAGES, [start]))
    assert path.mod.ddb.calls == [] and path.queue.held == []


def test_a_one_batch_stream_whose_end_cannot_be_read_is_counted_as_such(path_1h, capsys):
    _pass_on(path_1h, _batches(MESSAGES, _written_stream(300, {"output_tokens": 1}), 4))
    assert [line["reason"] for line in _unmatched(capsys)] == ["no_usage"]


def test_a_start_that_comes_as_text_is_read(path_1h):
    path = path_1h
    _admit(path, _request(MESSAGES))
    _pass_on(path, _batches(MESSAGES, [json.dumps(e) for e in _written_stream(300)], 2))
    path.queue.run()
    assert _counter(path)["used_usd"] == pytest.approx(_usd_1h(300))


# ── A reply that is not matched ─────────────────────────────────────────────

def test_an_id_that_differs_between_the_two_calls_settles_nothing_and_is_counted(path, caplog):
    """Were the gateway to stop giving both calls one id, nobody would be
    charged another's reply: the debit counts it and the estimate stays."""
    _admit(path, _request(CHAT), "id-of-the-request")
    _pass_on(path, _batches(CHAT, _stream(CHAT)), "id-of-the-reply")
    with caplog.at_level(logging.WARNING):
        path.queue.run()
    assert path.table.metrics == ["UnmatchedReplies"] and "id-of-the-reply" in caplog.text
    assert _ledger(path) == [] and _estimates(path) == {"id-of-the-request": "OPEN"}
    assert "used_usd" not in _counter(path)


@pytest.mark.parametrize("ctx", [
    None, types.SimpleNamespace(), types.SimpleNamespace(client_context=None),
    types.SimpleNamespace(client_context=types.SimpleNamespace(custom=None)), context(None), context(""),
    context(7), context("x" * 129),
])
def test_a_reply_without_an_id_is_handed_to_nobody_and_counted(path, capsys, ctx):
    out = path.mod.lambda_handler(_request(CHAT), ctx)
    assert "transformedGatewayRequest" in out["http"]  # held to its limits all the same
    (key,) = _estimates(path)
    assert len(key) == 32 and int(key, 16) >= 0
    for ev in _batches(CHAT, _stream(CHAT)):
        assert path.mod.lambda_handler(ev, ctx) == UNCHANGED
    assert path.queue.held == [] and _estimates(path) == {key: "OPEN"}
    assert _unmatched(capsys) == [{"reason": "no_request_id", "lane": CHAT, **COUNTS}]


@pytest.mark.parametrize("fault", ["raises", "answers another status", "is slow", "is not set"])
def test_a_debit_that_cannot_be_queued_is_logged_whole_and_the_reply_goes_on(path, capsys, monkeypatch, fault):
    _admit(path, _request(CHAT))
    if fault == "raises":
        path.queue.error = RuntimeError("throttled")
    elif fault == "answers another status":
        path.queue.status = 500
    elif fault == "is slow":
        monkeypatch.setattr(path.mod, "HAND_OVER_S", 0.01)
        released = threading.Event()
        path.mod.debit = mock.Mock(invoke=lambda **kw: released.wait(5) and {"StatusCode": 202})
    else:
        path.mod.debit = None
    started = time.monotonic()
    _pass_on(path, _batches(CHAT, _stream(CHAT)))
    assert time.monotonic() - started < 2  # the reply did not wait for the slow call
    if fault == "is slow":
        released.set()
    (line,) = _unmatched(capsys)
    assert (line["reason"], line["lane"]) == ("not_queued", CHAT) and _estimates(path) == {RID: "OPEN"}

    # what the line holds is the debit's event: sent by hand, it settles the reply
    debit.handler({"gateway_usage": line["gateway_usage"]}, None)
    debit.handler({"gateway_usage": line["gateway_usage"]}, None)
    assert _counter(path)["used_usd"] == pytest.approx(_usd()) and len(_ledger(path)) == 1


BAD_USAGE = [None, {}, "x", {"prompt_tokens": 5}, {"prompt_tokens": -1, "completion_tokens": 1},
             {"prompt_tokens": True, "completion_tokens": 1}, {"prompt_tokens": 1.5, "completion_tokens": 1}]


@pytest.mark.parametrize("usage", BAD_USAGE)
def test_a_whole_reply_without_readable_usage_is_counted(path, capsys, usage):
    _admit(path, _request(CHAT, stream=False))
    _pass_on(path, [_whole(CHAT, {"id": "x", "usage": usage})])
    assert path.queue.held == [] and _estimates(path) == {RID: "OPEN"}
    assert _unmatched(capsys) == [{"reason": "no_usage", "request_id": RID, "lane": CHAT}]


@pytest.mark.parametrize("lane, end", [
    (CHAT, {"choices": [], "usage": {"prompt_tokens": 5}}),
    (RESPONSES, {"type": "response.completed", "response": {"usage": None}}),
    (RESPONSES, {"type": "response.incomplete", "response": None}),
    (MESSAGES, {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
])
def test_a_streams_end_without_readable_usage_is_counted(path, capsys, lane, end):
    _pass_on(path, _batches(lane, [end]))
    assert path.queue.held == []
    assert _unmatched(capsys) == [{"reason": "no_usage", "request_id": RID, "lane": lane}]


@pytest.mark.parametrize("body", [b"<html>", b"[]", b"\xff"])
def test_a_200_that_cannot_be_read_is_counted(path, capsys, body):
    _pass_on(path, [_whole(CHAT, body)])
    assert [line["reason"] for line in _unmatched(capsys)] == ["no_usage"]


def test_a_reply_cut_before_its_end_is_left_to_the_sweeper(path, capsys):
    for lane in MODELS:
        events = _stream(lane)
        cut = next(i for i, e in enumerate(events) if e in [
            x for x in events if isinstance(x, dict) and (x.get("choices") == [] or x.get("type") in (
                "response.completed", "message_delta"))])
        _admit(path, _request(lane), lane)
        _pass_on(path, _batches(lane, events[:cut]), lane)
    assert path.queue.held == [] and _unmatched(capsys) == []
    assert set(_estimates(path).values()) == {"OPEN"}


@pytest.mark.parametrize("event", [
    _whole(CHAT, {"error": {"code": "quota_exceeded"}}, 429), _whole(CHAT, {"error": {}}, 500),
    _whole(RESPONSES, {"id": "r", "status": "failed", "error": {"code": "server_error"}, "usage": None}),
    *_batches(RESPONSES, [{"type": "response.failed", "response": {"status": "failed", "usage": None}}]),
    *_batches(MESSAGES, [{"type": "error", "error": {"type": "overloaded_error"}}]),
    *_batches(CHAT, ["[DONE]", None, 7, {"error": {"message": "x"}}]),
    _whole("embeddings", {"usage": {"prompt_tokens": 1}}),
    _reply_event("models", body=None),
])
def test_an_error_or_another_path_is_no_reply_to_charge(path, capsys, event):
    _pass_on(path, [event])
    assert path.queue.held == [] and _unmatched(capsys) == []


def test_a_failed_reply_that_reports_usage_is_charged_it(path):
    _admit(path, _request(RESPONSES))
    _pass_on(path, _batches(RESPONSES, [
        {"type": "response.failed", "response": {"status": "failed", "usage": USAGE[RESPONSES]}}]))
    path.queue.run()
    assert _counter(path)["used_usd"] == pytest.approx(_usd())


def test_running_figures_before_the_end_are_not_the_usage(path):
    """A usage beside a choice, or in message_start or a delta that does not stop, is not final."""
    small = {"prompt_tokens": 1, "completion_tokens": 1}
    _pass_on(path, _batches(CHAT, [{"choices": [{"delta": {"content": "x"}}], "usage": small}]))
    _pass_on(path, _batches(MESSAGES, _stream(MESSAGES)[:2] + [
        {"type": "message_delta", "delta": {"stop_reason": None}, "usage": {"input_tokens": 1, "output_tokens": 1}}]))
    assert path.queue.held == []


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
@pytest.mark.parametrize("fault", ["_response", "_final_usage", "_token_counts", "_hand_over"])
def test_a_failure_in_the_response_call_never_changes_the_reply(path, capsys, mode, fault):
    with mock.patch.object(path.mod, "ENFORCE_MODE", mode), \
            mock.patch.object(path.mod, fault, side_effect=RuntimeError("secret detail")):
        for ev in _batches(CHAT, _stream(CHAT)):
            assert path.mod.lambda_handler(ev, context()) == UNCHANGED
    lines = _unmatched(capsys)
    assert lines and {line["reason"] for line in lines} == {"failed"} and "secret" not in json.dumps(lines)


@pytest.mark.parametrize("response", [
    {"isStreamingResponse": True}, {"isStreamingResponse": True, "events": None},
    {"isStreamingResponse": True, "events": [None, {}, {"data": None}]}, {"isStreamingResponse": True, "events": 7},
    {"body": 7},
])
def test_a_response_event_of_an_unknown_shape_is_passed_on(path, response):
    _pass_on(path, [_reply_event(CHAT, **response)])
    ev = _reply_event(CHAT, **response)
    ev["http"]["gatewayRequest"] = None
    _pass_on(path, [ev])
    assert path.queue.held == []


# ── The two calls of the gateway, and its retry ─────────────────────────────

def test_a_second_call_for_one_request_writes_its_own_row_and_the_reply_settles_the_first(path):
    ev = _request(CHAT)
    _admit(path, ev)
    _admit(path, ev)
    (other,) = set(_estimates(path)) - {RID}
    assert len(other) == 32
    _pass_on(path, _batches(CHAT, _stream(CHAT)))
    path.queue.run()
    assert _estimates(path) == {RID: "SETTLED", other: "OPEN"} and len(_ledger(path)) == 1


def test_the_chat_lane_asks_for_the_usage_once_at_the_end_whatever_the_request_asked(path):
    out = _admit(path, _request(CHAT, stream_options={"include_usage": False, "continuous_usage_stats": True}))
    sent = json.loads(base64.b64decode(out["http"]["transformedGatewayRequest"]["body"]))
    assert sent["stream_options"] == {"include_usage": True}


def test_a_refused_request_leaves_no_estimate_under_its_id(path):
    ev = _request(CHAT)
    ev["http"]["gatewayRequest"]["headers"].pop("authorization")
    assert "transformedGatewayResponse" in path.mod.lambda_handler(ev, context())["http"]
    assert _estimates(path) == {}


@pytest.mark.parametrize("mode", ["ENFORCE", "OBSERVE"])
@pytest.mark.parametrize("asked", [True, False, "x"])
def test_a_responses_reply_is_asked_for_as_the_answer_to_its_request(path, monkeypatch, mode, asked):
    monkeypatch.setattr(path.mod, "ENFORCE_MODE", mode)
    out = _admit(path, _request(RESPONSES, stream=False, background=asked, store=True))
    sent = json.loads(base64.b64decode(out["http"]["transformedGatewayRequest"]["body"]))
    assert "background" not in sent and sent["store"] is True


@pytest.mark.parametrize("status", ["queued", "in_progress"])
@pytest.mark.parametrize("usage", [None, {"input_tokens": 0, "output_tokens": 0}])
def test_a_responses_reply_that_has_not_ended_is_counted_and_settles_nothing(path, capsys, status, usage):
    _admit(path, _request(RESPONSES, stream=False))
    _pass_on(path, [_whole(RESPONSES, {"id": "resp_1", "status": status, "usage": usage})])
    assert path.queue.held == [] and _estimates(path) == {RID: "OPEN"}
    assert [line["reason"] for line in _unmatched(capsys)] == ["no_usage"]


def test_the_call_a_reply_waits_for_gives_up_within_a_second(monkeypatch):
    """HAND_OVER_S bounds the wait, and the client's own limits end the call."""
    monkeypatch.setenv("DEBIT_FUNCTION", "")  # so that the value set below is taken back
    mod, built = bare_interceptor(DEBIT_FUNCTION="the-debit")
    (config,) = [kw["config"] for service, kw in built if service == "lambda"]
    assert mod.HAND_OVER_S == 1.0
    assert config.connect_timeout + config.read_timeout <= mod.HAND_OVER_S
    assert config.retries == {"total_max_attempts": 1}
