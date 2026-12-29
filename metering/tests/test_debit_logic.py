# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Unit tests for the metering Lambdas' pure logic (no AWS calls).

Run: uv run --no-project --with pytest --with boto3 pytest metering/tests/ -q
"""

import importlib.util
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # metering/ → import pricing


def _load(name: str, env: dict):
    os.environ.update(env)
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    spec = importlib.util.spec_from_file_location(name, HERE.parent / name / "index.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


debit = _load("debit", {"TABLE": "t", "SNS_TOPIC": ""})


class _FakePricingDdb:
    """batch_get_item double returning seeded PRICING# rows."""

    def __init__(self, rows):
        self.rows = rows  # list of DDB-typed items

    def batch_get_item(self, RequestItems):
        keys = {(k["pk"]["S"], k["sk"]["S"]) for k in RequestItems["t"]["Keys"]}
        hits = [r for r in self.rows if (r["pk"]["S"], r["sk"]["S"]) in keys]
        return {"Responses": {"t": hits}}


def _grid_row(model: str, rates: dict) -> dict:
    def to_attr(v):
        if isinstance(v, dict):
            return {"M": {k: to_attr(x) for k, x in v.items()}}
        return {"N": str(v)}

    return {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "PUBLISHED"},
            "model_id": {"S": model}, "_UNIT": {"S": "USD/1M-tokens"},
            "offer_version": {"S": "20260728133434"}, "rates": to_attr(rates)}


SONNET5_ROW = _grid_row("anthropic.claude-sonnet-5", {
    "in_region": {"standard": {"default": {"input": 2.2, "output": 11.0}}},
    "global": {"standard": {"default": {"input": 2.0, "output": 10.0}}},
})


def test_catalog_entry_resolves_published_rates(monkeypatch):
    """Replaces the old claude-sonnet-5-is-unpriced assertion (Req 12.10):
    the model is published — $2.20/$11.00 per 1M in-region."""
    monkeypatch.setattr(debit, "ddb", _FakePricingDdb([SONNET5_ROW]))
    debit._catalog_cache.clear()
    entry = debit._catalog_entry("anthropic.claude-sonnet-5")
    rin = debit.resolve_rate(entry, "input")
    rout = debit.resolve_rate(entry, "output")
    assert (rin.per_token(), rin.source) == (2.2e-06, "aws-published")
    assert (rout.per_token(), rout.source) == (1.1e-05, "aws-published")
    # tier falls back to standard, flagged
    flex = debit.resolve_rate(entry, "input", tier="flex")
    assert flex.per_token() == 2.2e-06 and flex.tier_fallback
    # routing follows the request (Req 7.3)
    glb = debit.resolve_rate(entry, "input", routing="global")
    assert glb.usd_per_1m == 2.0 and glb.matched_routing == "global"


def test_absent_model_is_unpriced_never_a_guess(monkeypatch):
    monkeypatch.setattr(debit, "ddb", _FakePricingDdb([]))
    debit._catalog_cache.clear()
    entry = debit._catalog_entry("vendor.never-published")
    r = debit.resolve_rate(entry, "input")
    assert (r.usd_per_1m, r.source) == (None, "unpriced")


def test_override_row_beats_published(monkeypatch):
    override = {"pk": {"S": "PRICING#anthropic.claude-sonnet-5"}, "sk": {"S": "OVERRIDE"},
                "_UNIT": {"S": "USD/1M-tokens"}, "scope": {"S": "ALL"},
                "rates": {"M": {"input": {"N": "1.5"}}}, "updated_at": {"N": "1785000000"}}
    monkeypatch.setattr(debit, "ddb", _FakePricingDdb([SONNET5_ROW, override]))
    debit._catalog_cache.clear()
    entry = debit._catalog_entry("anthropic.claude-sonnet-5")
    r = debit.resolve_rate(entry, "input")
    assert (r.usd_per_1m, r.source) == (1.5, "override")
    # direction the override does not carry falls through to published
    assert debit.resolve_rate(entry, "output").source == "aws-published"


def test_month_window():
    # 2026-07-15T00:00:00Z
    assert debit._month_window(1784073600) == "2026-07"


# ── Settlement against an in-memory table ────────────────────────────────────
# The double keeps rows by (pk, sk) and applies the few expressions the debit
# sends, so the tests read what a settle leaves behind: rows and the counter.

import copy  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402

import pytest  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from pricing.identity import parse_model_ref  # noqa: E402

MODEL = "anthropic.claude-sonnet-5"
TS = 1784073600  # 2026-07-15T00:00:00Z
COUNTER = ("USE#alice#2026-07", "COUNTER")


class _FakeTable:
    def __init__(self, pricing=(SONNET5_ROW,)):
        self.rows = {}
        self.catalog_reads = 0
        self.catalog_error = None
        self.unprocessed = False
        self.conflicts = 0  # transactions to cancel for a concurrent write
        self.conflict_at = []  # each key: one transaction cancelled for a concurrent write to that row
        self.transactions = []  # every transaction sent, written or not
        self.between = []  # each is called once, after a settle's reads and before its write
        for r in pricing:
            self.put(r)

    def put(self, item):
        self.rows[(item["pk"]["S"], item["sk"]["S"])] = copy.deepcopy(item)

    def open_estimate(self, request_id, sub, created_at, usd="0.01", model=MODEL, window=None, **more):
        """The row the interceptor writes when it admits a request."""
        self.put({"pk": {"S": f"EST#est#{request_id}"}, "sk": {"S": "EST"}, "state": {"S": "OPEN"},
                  "sub": {"S": sub}, "model": {"S": model}, "usd": {"N": usd},
                  "created_at": {"N": str(created_at)},
                  **({"window": {"S": window}} if window else {}), **more})

    def counter(self):
        return {k: float(v["N"]) for k, v in self.rows.get(COUNTER, {}).items() if "N" in v}

    def ledger(self):
        return sorted(k for k in self.rows if k[0].startswith("LEDGER#"))

    # reads
    def batch_get_item(self, RequestItems):
        self.catalog_reads += 1
        if self.catalog_error:
            raise self.catalog_error
        keys = RequestItems["t"]["Keys"]
        if self.unprocessed:
            return {"Responses": {"t": []}, "UnprocessedKeys": {"t": {"Keys": keys}}}
        hits = [self.rows[k] for k in ((x["pk"]["S"], x["sk"]["S"]) for x in keys) if k in self.rows]
        return {"Responses": {"t": copy.deepcopy(hits)}}

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.rows.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    # writes
    def _check(self, key, op):
        cond, row = op.get("ConditionExpression"), self.rows.get(key)
        if cond == "attribute_not_exists(pk)":
            return row is None
        if cond == "#s = :open":
            return bool(row) and row.get("state") == op["ExpressionAttributeValues"][":open"]
        assert cond is None, cond
        return True

    def _update(self, key, op):
        row = self.rows.setdefault(key, {"pk": {"S": key[0]}, "sk": {"S": key[1]}})
        vals, names = op["ExpressionAttributeValues"], op.get("ExpressionAttributeNames", {})
        add, sets = re.fullmatch(r"(?:ADD (.*?))?\s*(?:SET (.*))?", op["UpdateExpression"]).groups()
        for clause in filter(None, (add or "").split(", ")):
            attr, ref = clause.split(" ")
            row[attr] = {"N": repr(float(row.get(attr, {"N": "0"})["N"]) + float(vals[ref]["N"]))}
        for clause in filter(None, re.split(r", (?=#?\w+ = )", sets or "")):
            attr, expr = clause.split(" = ", 1)
            attr = names.get(attr, attr)
            m = re.fullmatch(r"if_not_exists\((\w+), (:\w+)\) - (:\w+)", expr)
            if m:
                base = float(row.get(m.group(1), vals[m.group(2)])["N"])
                row[attr] = {"N": repr(base - float(vals[m.group(3)]["N"]))}
            else:
                row[attr] = vals[expr]

    def update_item(self, TableName, Key, **op):
        self._update((Key["pk"]["S"], Key["sk"]["S"]), op)

    @staticmethod
    def _cancel(codes):
        raise ClientError({"Error": {"Code": "TransactionCanceledException",
                                     "Message": f"Transaction cancelled [{', '.join(codes)}]"},
                           "CancellationReasons": [{"Code": c} for c in codes]}, "TransactWriteItems")

    def transact_write_items(self, TransactItems):
        self.transactions.append(copy.deepcopy(TransactItems))
        if self.between:
            self.between.pop(0)()
        ops = []
        for t in TransactItems:
            (kind, op), = t.items()
            src = op["Item"] if kind == "Put" else op["Key"]
            ops.append((kind, (src["pk"]["S"], src["sk"]["S"]), op))
        # as DynamoDB: "Transaction request cannot include multiple operations on one item"
        assert len({key for _, key, _ in ops}) == len(ops), [key for _, key, _ in ops]
        if not all(self._check(key, op) for _, key, op in ops):
            self._cancel(["None" if self._check(key, op) else "ConditionalCheckFailed" for _, key, op in ops])
        if self.conflicts:
            self.conflicts -= 1
            self._cancel(["TransactionConflict"] + ["None"] * (len(ops) - 1))
        if self.conflict_at:
            held = self.conflict_at.pop(0)
            assert held in [key for _, key, _ in ops], held
            self._cancel(["TransactionConflict" if key == held else "None" for _, key, _ in ops])
        for kind, key, op in ops:
            if kind == "Put":
                self.put(op["Item"])
            else:
                self._update(key, op)


@pytest.fixture
def table(monkeypatch):
    t = _FakeTable()
    metrics = []
    monkeypatch.setattr(debit, "ddb", t)
    monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: metrics.append(name))
    debit._catalog_cache.clear()
    t.metrics = metrics
    return t


def _usage(request_id="req-1", **over):
    """What the interceptor hands over for one reply."""
    return {"gateway_usage": {"request_id": request_id, "ts": TS, "input_tokens": 1000, "output_tokens": 100,
                              "cached_tokens": 0, "cache_write_tokens": 0, **over}}


def reply(table, request_id="req-1", model=MODEL, sub="alice", **counts):
    """One reply settled: the estimate of its request stands (one of 0 USD is
    written where the test wrote none), then its usage arrives."""
    if (f"EST#est#{request_id}", "EST") not in table.rows:
        ref = parse_model_ref(model)
        table.open_estimate(request_id, sub, counts.get("ts", TS) - 5, usd="0", model=ref.key,
                            routing={"S": ref.routing})
    debit.handler(_usage(request_id, **counts), None)


def _state(table, request_id="req-1"):
    return table.rows[(f"EST#est#{request_id}", "EST")]["state"]["S"]


USD = round(1000 * 2.2e-06 + 100 * 1.1e-05, 8)


# ── Which estimate, and what stands in for one ──────────────────────────────

def test_usage_settles_the_estimate_of_its_own_request_and_no_other(table):
    """Two open estimates of one user and one model: the id decides, not the age."""
    table.open_estimate("older", "alice", TS - 50, usd="0.03")
    table.open_estimate("req-1", "alice", TS - 5, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.05"}}

    debit.handler(_usage(), None)

    assert (_state(table), _state(table, "older")) == ("SETTLED", "OPEN")
    c = table.counter()
    assert c["est_usd"] == pytest.approx(0.03) and c["used_usd"] == pytest.approx(USD) and c["req_count"] == 1
    est = table.rows[("EST#est#req-1", "EST")]
    assert (est["tokens_in"], est["tokens_out"]) == ({"N": "1000"}, {"N": "100"})
    assert "UnmatchedReplies" not in table.metrics


def test_who_and_what_is_charged_come_from_the_estimate(table):
    """The usage names no user, model or routing; one that did would not be read."""
    table.open_estimate("req-1", "alice", TS - 5, routing={"S": "global"}, lane={"S": "messages"},
                        billing_group={"S": "engineering"}, groups={"SS": ["engineering", "staff"]})
    debit.handler(_usage(sub="bob", model="vendor.free", routing="in_region", groups=["other"]), None)
    row = table.rows[table.ledger()[0]]
    assert (row["sub"], row["model"], row["routing"]) == ({"S": "alice"}, {"S": MODEL}, {"S": "global"})
    assert (row["billing_group"], row["groups"], row["lane"]) == (
        {"S": "engineering"}, {"SS": ["engineering", "staff"]}, {"S": "messages"})
    assert float(row["usd"]["N"]) == pytest.approx(1000 * 2.0e-06 + 100 * 1.0e-05)  # the global rates
    assert not [k for k in table.rows if k[0].startswith("USE#bob")]


@pytest.mark.parametrize("state", [None, "REFUNDED", "SETTLED_AT_ESTIMATE", "RESET"])
def test_usage_with_no_open_estimate_writes_nothing_and_is_counted(table, caplog, state):
    """An id no estimate stands under (the gateway gave the two calls of one
    request different ids), or one the sweeper or a reset closed first."""
    table.open_estimate("another-id", "alice", TS - 5)
    if state:
        table.open_estimate("req-1", "alice", TS - 950)
        table.rows[("EST#est#req-1", "EST")]["state"] = {"S": state}
    before = copy.deepcopy(table.rows)
    with caplog.at_level(logging.WARNING):
        debit.handler(_usage(), None)
    assert table.rows == before and table.transactions == []
    assert table.metrics == ["UnmatchedReplies"]
    assert f"usage of request req-1 settles nothing: its estimate is {state or 'none'}" in caplog.text


@pytest.mark.parametrize("event", [
    {}, {"gateway_usage": None}, {"gateway_usage": {}}, {"gateway_usage": {"request_id": ""}},
    {"detail": {"sub": "alice", "ts": TS, "model": f"bedrock/{MODEL}", "response_id": "resp-1",
                "input_tokens": 1, "output_tokens": 1, "source": "FILTER"}},
    {"source": "openwebui.metering", "detail-type": "usage",
     "detail": {"sub": "alice", "gateway_usage": {"request_id": "req-1", "input_tokens": 1, "output_tokens": 1}}},
])
def test_an_event_that_is_not_the_gateways_settles_nothing(table, caplog, event):
    table.open_estimate("req-1", "alice", TS - 5)
    before = copy.deepcopy(table.rows)
    with caplog.at_level(logging.WARNING):
        debit.handler(event, None)
    assert table.rows == before and table.transactions == [] and table.metrics == []
    assert "nothing is settled" in caplog.text


def test_usage_delivered_again_is_one_debit(table):
    reply(table)
    before = copy.deepcopy(table.rows)
    debit.handler(_usage(), None)
    debit.handler(_usage(ts=TS + 90000), None)  # the next day
    assert table.rows == before
    assert table.metrics.count("DuplicateSettles") == 2 and table.metrics.count("SettledCalls") == 1
    assert "UnmatchedReplies" not in table.metrics


def test_usage_delivered_twice_at_once_is_one_debit(table):
    """The other delivery writes between this one's read and its write."""
    table.open_estimate("req-1", "alice", TS - 5)
    table.between.append(lambda: debit.handler(_usage(), None))
    debit.handler(_usage(), None)
    assert len(table.ledger()) == 1 and table.counter()["req_count"] == 1
    assert table.metrics.count("DuplicateSettles") == 1 and table.metrics.count("SettledCalls") == 1
    assert "UnmatchedReplies" not in table.metrics


def test_other_counts_under_a_settled_id_keep_the_first_debit_and_are_counted(table):
    reply(table)
    before = copy.deepcopy(table.rows)
    debit.handler(_usage(output_tokens=900), None)
    assert table.rows == before
    assert table.metrics.count("UnmatchedReplies") == 1 and "DuplicateSettles" not in table.metrics


def test_an_estimate_closed_between_the_read_and_the_write_is_not_charged_on_top(table):
    table.open_estimate("req-1", "alice", TS - 901)
    table.between.append(lambda: table.rows[("EST#est#req-1", "EST")].update(state={"S": "REFUNDED"}))
    debit.handler(_usage(), None)
    assert table.ledger() == [] and COUNTER not in table.rows and _state(table) == "REFUNDED"
    assert table.metrics == ["UnmatchedReplies"]


def test_failed_catalog_read_raises_and_the_next_call_reads_again(table):
    table.catalog_error = ClientError(
        {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "BatchGetItem")
    with pytest.raises(ClientError):
        reply(table)
    assert table.ledger() == [] and COUNTER not in table.rows and debit._catalog_cache == {}

    table.catalog_error = None
    reply(table)  # the retry of the same event

    assert table.catalog_reads == 2
    (ledger_key,) = table.ledger()
    assert table.rows[ledger_key]["unpriced"] == {"BOOL": False}
    assert float(table.rows[ledger_key]["usd"]["N"]) == pytest.approx(USD)


def test_catalog_read_with_unprocessed_keys_raises_and_is_not_cached(table):
    table.unprocessed = True
    with pytest.raises(RuntimeError):
        reply(table)
    assert table.ledger() == [] and debit._catalog_cache == {}


def test_model_with_no_price_row_settles_at_zero_flagged_unpriced(table):
    reply(table, model="vendor.never-published")
    (ledger_key,) = table.ledger()
    row = table.rows[ledger_key]
    assert row["unpriced"] == {"BOOL": True} and row["price_source"] == {"S": "unpriced"}
    assert float(row["usd"]["N"]) == 0.0 and table.counter()["used_usd"] == 0.0
    assert "UnpricedModel" in table.metrics
    # "no row" is an answer, so it is cached
    reply(table, model="vendor.never-published", request_id="resp-2")
    assert table.catalog_reads == 1


def test_transaction_cancelled_by_a_concurrent_write_raises_and_the_retry_settles_whole(table):
    table.open_estimate("req-1", "alice", created_at=TS - 10, usd="0.02")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}
    before = copy.deepcopy(table.rows)
    table.conflicts = 1

    with pytest.raises(ClientError) as cancelled:
        reply(table)
    # no reason is a failed condition: the invocation fails, Lambda sends the event again
    assert {r["Code"] for r in cancelled.value.response["CancellationReasons"]} == {"TransactionConflict", "None"}
    assert table.rows == before  # not settled without its estimate

    reply(table)
    c = table.counter()
    assert c["used_usd"] == pytest.approx(USD) and c["est_usd"] == pytest.approx(0.0)
    assert table.rows[("EST#est#req-1", "EST")]["state"] == {"S": "SETTLED"}


def _hold_stamp(table, monkeypatch, times, code="TransactionConflictException"):
    """Refuse the first `times` plain writes to the counter the way DynamoDB
    refuses one to an item that a transaction holds. Returns the tries and
    the waits between them."""
    real, tries, waits = table.update_item, [], []

    def update_item(**kw):
        tries.append(kw)
        if len(tries) <= times:
            raise ClientError({"Error": {"Code": code, "Message": "Transaction is ongoing for the item"}},
                              "UpdateItem")
        return real(**kw)

    monkeypatch.setattr(table, "update_item", update_item)
    monkeypatch.setattr(debit.time, "sleep", waits.append)
    monkeypatch.setattr(debit.random, "uniform", lambda low, high: (low, high))
    return tries, waits


def test_threshold_stamp_refused_for_a_transactions_hold_is_tried_again(table, monkeypatch):
    tries, waits = _hold_stamp(table, monkeypatch, 2)

    reply(table)

    assert len(tries) == 3
    assert all(t["Key"] == {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}} for t in tries)
    c = table.counter()
    assert c["hard_limit_usd"] == 5.0 and c["soft_limit_usd"] == 4.0  # stamped by the third try
    assert c["used_usd"] == pytest.approx(USD)
    # a random wait before each further try, its ceiling doubled each time
    assert waits == [(0, 0.02), (0, 0.04)]


def test_threshold_stamp_held_through_every_try_is_left_to_the_next_settlement(table, monkeypatch, caplog):
    tries, waits = _hold_stamp(table, monkeypatch, 99)

    with caplog.at_level("WARNING"):
        reply(table)  # the settlement stands and the invocation does not fail

    assert len(tries) == debit.STAMP_ATTEMPTS == 5
    assert waits == [(0, 0.02), (0, 0.04), (0, 0.08), (0, 0.16)]  # none after the last try
    c = table.counter()
    assert c["used_usd"] == pytest.approx(USD) and "hard_limit_usd" not in c
    assert "threshold check found the counter busy for alice" in caplog.text

    monkeypatch.undo()
    monkeypatch.setattr(debit, "ddb", table)
    monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: None)
    reply(table, request_id="resp-2")
    assert table.counter()["hard_limit_usd"] == 5.0


def test_threshold_stamp_refused_for_any_other_cause_is_not_tried_again(table, monkeypatch, caplog):
    tries, waits = _hold_stamp(table, monkeypatch, 99, code="ProvisionedThroughputExceededException")

    with caplog.at_level("WARNING"):
        reply(table)

    assert len(tries) == 1 and waits == []
    assert table.counter()["used_usd"] == pytest.approx(USD)
    assert "threshold check failed for alice" in caplog.text


def test_redrive_after_settlement_changes_nothing(table):
    """A pricing outage fails the event; a later delivery settles it; the
    operator then redrives the queue, which still holds a copy."""
    table.catalog_error = ClientError({"Error": {"Code": "InternalServerError", "Message": "x"}}, "BatchGetItem")
    with pytest.raises(ClientError):
        reply(table)
    table.catalog_error = None
    reply(table)
    before = copy.deepcopy(table.rows)

    reply(table)  # redriven from the queue

    assert table.rows == before
    assert table.metrics.count("DuplicateSettles") == 1 and table.metrics.count("SettledCalls") == 1
    assert "UnmatchedReplies" not in table.metrics


# ── An estimate of one month settled by a reply that ends in the next ───────
# The interceptor adds an estimate to the counter of the month of its
# admission; the settlement takes it off that counter, not the reply's.



JUNE = ("USE#alice#2026-06", "COUNTER")


JULY_1 = TS - 14 * 86400  # 2026-07-01T00:00:00Z


ADMITTED = JULY_1 - 10  # 2026-06-30T23:59:50Z


ENDED = JULY_1 + 20


JULY = ("USE#alice#2026-07", "COUNTER")


def _numbers(table, key):
    return {k: float(v["N"]) for k, v in table.rows.get(key, {}).items() if "N" in v}


def _june_holds(table, usd="0.02", **estimate):
    """June's counter as the interceptor left it: one open estimate on it."""
    table.open_estimate("req-1", "alice", created_at=ADMITTED, usd=usd, **estimate)
    table.rows[JUNE] = {"pk": {"S": JUNE[0]}, "sk": {"S": "COUNTER"}, "w": {"S": "2026-06"},
                        "used_usd": {"N": "1.5"}, "est_usd": {"N": usd}, "req_count": {"N": "7"}}


def _counter_updates(tx):
    return [t["Update"] for t in tx if "Update" in t and t["Update"]["Key"]["sk"] == {"S": "COUNTER"}]


def test_estimate_of_the_month_before_comes_off_that_months_counter(table):
    _june_holds(table, window="2026-06")

    reply(table, ts=ENDED)

    june, july = _numbers(table, JUNE), _numbers(table, JULY)
    assert june["est_usd"] == pytest.approx(0.0)
    assert june["used_usd"] == 1.5 and june["req_count"] == 7  # nothing of the charge
    assert table.rows[JUNE]["w"] == {"S": "2026-06"}
    assert "est_usd" not in table.rows[JULY]  # never held the estimate: not written, not below 0
    assert july["used_usd"] == pytest.approx(USD) and july["req_count"] == 1
    assert july["used_in"] == 1000 and july["used_out"] == 100
    assert table.rows[JULY]["w"] == {"S": "2026-07"}
    assert [k[0] for k in table.ledger()] == ["LEDGER#2026-07-01"]
    assert table.rows[("EST#est#req-1", "EST")]["state"] == {"S": "SETTLED"}
    (tx,) = table.transactions  # one transaction: both counters, or neither
    assert [u["Key"]["pk"]["S"] for u in _counter_updates(tx)] == [JULY[0], JUNE[0]]
    assert "est_usd" not in _counter_updates(tx)[0]["UpdateExpression"]
    assert "used_usd" not in _counter_updates(tx)[1]["UpdateExpression"]


def test_estimate_of_the_events_month_is_one_counter_update(table):
    """A transaction refuses two operations on one item."""
    table.open_estimate("req-1", "alice", created_at=TS - 10, usd="0.02", window="2026-07")
    table.rows[COUNTER] = {"pk": {"S": COUNTER[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}

    reply(table)

    (tx,) = table.transactions
    (update,) = _counter_updates(tx)
    assert update["Key"]["pk"] == {"S": COUNTER[0]} and "est_usd" in update["UpdateExpression"]
    keys = [(op.get("Item") or op["Key"])["pk"]["S"] for t in tx for op in t.values()]
    assert len(keys) == len(set(keys)) == 3
    c = table.counter()
    assert c["est_usd"] == pytest.approx(0.0) and c["used_usd"] == pytest.approx(USD)


def test_estimate_without_a_window_comes_off_the_month_it_was_made_in(table):
    _june_holds(table)  # a row of a version that wrote no window

    reply(table, ts=ENDED)

    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0)
    assert "est_usd" not in table.rows[JULY] and _numbers(table, JULY)["used_usd"] == pytest.approx(USD)


def test_estimates_window_is_read_before_its_time(table):
    """The interceptor writes both from one clock; where a row's differ, the
    counter that was written is the one its window names."""
    _june_holds(table, window="2026-06")
    table.rows[("EST#est#req-1", "EST")]["created_at"] = {"N": str(JULY_1 + 5)}

    reply(table, ts=ENDED)

    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0) and "est_usd" not in table.rows[JULY]


def test_estimates_counter_that_held_only_estimates_is_stamped_with_its_own_month(table):
    """The admission writes no w: the settlement's stamp is the estimate's
    month, not the event's, so the row is listed under June."""
    _june_holds(table, window="2026-06")
    del table.rows[JUNE]["w"]

    reply(table, ts=ENDED)

    assert table.rows[JUNE]["w"] == {"S": "2026-06"} and table.rows[JUNE]["updated_at"] == {"N": str(ENDED)}


def test_estimate_with_neither_window_nor_time_comes_off_the_events_month():
    assert debit._estimate_window({"pk": {"S": "EST#x"}}, "2026-07") == "2026-07"
    assert debit._estimate_window({"created_at": {"N": str(ADMITTED)}}, "2026-07") == "2026-06"
    assert debit._estimate_window({"created_at": {"N": f"{ADMITTED}.5"}}, "2026-07") == "2026-06"
    assert debit._estimate_window(
        {"window": {"S": "2026-05"}, "created_at": {"N": str(ADMITTED)}}, "2026-07") == "2026-05"


def test_estimate_of_the_month_before_swept_first_leaves_both_counters_as_they_are(table):
    _june_holds(table, window="2026-06")

    def swept():  # the sweeper's refund: the estimate closed and taken off June, in one write
        table.rows[("EST#est#req-1", "EST")]["state"] = {"S": "REFUNDED"}
        table.rows[JUNE]["est_usd"] = {"N": "0.0"}

    table.between.append(swept)

    debit.handler(_usage(ts=ENDED), None)

    assert _numbers(table, JUNE) == {"used_usd": 1.5, "est_usd": 0.0, "req_count": 7}
    assert JULY not in table.rows and table.ledger() == [] and _state(table) == "REFUNDED"


def test_a_hold_on_the_estimates_counter_raises_and_the_retry_settles_whole(table):
    """An admission or the sweeper holds June's counter: no condition failed,
    so the charge is not written without its estimate."""
    _june_holds(table, window="2026-06")
    before = copy.deepcopy(table.rows)
    table.conflict_at.append(JUNE)

    with pytest.raises(ClientError) as cancelled:
        reply(table, ts=ENDED)
    reasons = [r["Code"] for r in cancelled.value.response["CancellationReasons"]]
    assert reasons == ["None", "None", "TransactionConflict", "None"]
    assert table.rows == before and len(table.transactions) == 1  # no retry without the estimate

    reply(table, ts=ENDED)
    assert _numbers(table, JUNE)["est_usd"] == pytest.approx(0.0)
    assert _numbers(table, JULY)["used_usd"] == pytest.approx(USD) and "est_usd" not in table.rows[JULY]
    assert table.rows[("EST#est#req-1", "EST")]["state"] == {"S": "SETTLED"}


def test_threshold_check_reads_the_events_month(table, monkeypatch):
    _june_holds(table, window="2026-06")
    checked = []
    monkeypatch.setattr(debit, "_threshold_check", lambda sub, window: checked.append((sub, window)))

    reply(table, ts=ENDED)

    assert checked == [("alice", "2026-07")]


def test_an_unpriced_row_shows_its_estimate(table):
    table.open_estimate("req-1", "alice", TS - 5, usd="0.02", model="vendor.no-price")
    table.open_estimate("req-2", "alice", TS - 5, usd="0", model="vendor.no-price")
    debit.handler(_usage(), None)
    debit.handler(_usage("req-2"), None)
    first, second = (table.rows[k] for k in table.ledger())
    assert first["unpriced"] == second["unpriced"] == {"BOOL": True}
    assert first["usd_estimate"] == {"N": "0.02"} and "usd_estimate" not in second


# ── cache reads and cache writes at their own rates ─────────────────────────
# The input of a reply is whole; `cached_tokens` of it were read from a cache
# and `cache_write_tokens` written to one. USD per 1M tokens:



CLAUDE_CACHE_ROW = _grid_row(MODEL, {"in_region": {"standard": {"default": {
    "input": 2.2, "output": 11.0, "cache_read": 0.22, "cache_write": 2.75, "cache_write_1h": 4.4}}}})


GPT = "openai.gpt-5.6"


GPT_CACHE_ROW = _grid_row(GPT, {"in_region": {"standard": {"default": {
    "input": 1.0, "output": 8.0, "cache_read": 0.1, "cache_write": 9.0,
    "cache_write_5m": 7.0, "cache_write_30m": 1.25}}}})


R_IN, R_OUT, R_READ, R_WRITE = 2.2e-06, 1.1e-05, 2.2e-07, 2.75e-06


CACHED = {"input_tokens": 1000, "output_tokens": 100, "cached_tokens": 600, "cache_write_tokens": 300}


def _row(table, n=0):
    return table.rows[table.ledger()[n]]


def _split(row):
    """(whole input, read, written, output) of a ledger row."""
    return tuple(int(row[a]["N"]) for a in ("tokens_in", "tokens_cached", "tokens_cache_write", "tokens_out"))


def test_each_part_of_the_input_is_charged_at_its_own_rate(table):
    table.put(CLAUDE_CACHE_ROW)
    reply(table, **CACHED)
    usd = round(100 * R_IN + 600 * R_READ + 300 * R_WRITE + 100 * R_OUT, 8)
    assert usd == 0.002277  # the same counts all at the input rate: 0.0033
    # the whole ledger row
    assert _row(table) == {
        "pk": {"S": "LEDGER#2026-07-15"},
        "sk": {"S": f"{TS}#req#req-1"},
        "idem": {"S": "req#req-1"},
        "sub": {"S": "alice"},
        "billing_group": {"S": "unassigned"},
        "groups": {"SS": ["unassigned"]},
        "model": {"S": MODEL},
        "lane": {"S": "unknown"},
        "tier": {"S": "standard"},
        "tokens_in": {"N": "1000"},  # the whole input
        "tokens_out": {"N": "100"},
        "tokens_cached": {"N": "600"},
        "tokens_cache_write": {"N": "300"},
        "rate_in": {"N": "2.2e-06"},
        "rate_out": {"N": "1.1e-05"},
        "rate_cache_read": {"N": "2.2e-07"},
        "rate_cache_write": {"N": "2.75e-06"},
        "price_map_version": {"S": "20260728133434"},
        "price_source": {"S": "aws-published"},
        "routing": {"S": "in_region"},
        "usd": {"N": "0.002277"},
        "unpriced": {"BOOL": False},
        "state": {"S": "SETTLED"},
        "source": {"S": "GATEWAY"},
        "ttl": {"N": str(TS + 15 * 30 * 24 * 3600)},
    }
    c = table.counter()
    # the counter's input stays the whole input
    assert (c["used_in"], c["used_out"], c["used_usd"]) == (1000, 100, pytest.approx(usd))


@pytest.mark.parametrize("counts, usd", [
    ({"cached_tokens": 600}, 400 * R_IN + 600 * R_READ),
    ({"cache_write_tokens": 300}, 700 * R_IN + 300 * R_WRITE),
    ({"cached_tokens": 1000}, 1000 * R_READ),
    ({"cached_tokens": 700, "cache_write_tokens": 300}, 700 * R_READ + 300 * R_WRITE),
    ({}, 1000 * R_IN),
    ({"cached_tokens": None, "cache_write_tokens": 0}, 1000 * R_IN),
    # a count below nothing is none
    ({"cached_tokens": -5, "cache_write_tokens": -1}, 1000 * R_IN),
])
def test_the_three_rates_of_the_input(table, counts, usd):
    table.put(CLAUDE_CACHE_ROW)
    reply(table, input_tokens=1000, output_tokens=0, **counts)
    row = _row(table)
    assert float(row["usd"]["N"]) == pytest.approx(usd, abs=1e-12)
    read, written = max(0, counts.get("cached_tokens") or 0), max(0, counts.get("cache_write_tokens") or 0)
    assert _split(row) == (1000, read, written, 0)
    # a rate is on the row of a count it charged, and on no other
    assert ("rate_cache_read" in row, "rate_cache_write" in row) == (read > 0, written > 0)
    assert "rate_fallback" not in row


def test_a_cache_direction_is_resolved_only_for_a_count_that_is_charged(table, monkeypatch):
    table.put(CLAUDE_CACHE_ROW)
    asked = []
    resolve = debit.resolve_rate

    def spy(entry, direction, **where):
        asked.append(direction)
        return resolve(entry, direction, **where)

    monkeypatch.setattr(debit, "resolve_rate", spy)
    reply(table, request_id="r1")
    reply(table, request_id="r2", cached_tokens=10)
    reply(table, request_id="r3", cache_write_tokens=10)
    # a write also asks for the undated rate, which an override may hold for its lifetime
    assert asked == ["input", "output", "input", "output", "cache_read",
                     "input", "output", "cache_write_5m", "cache_write"]


@pytest.mark.parametrize("model, row, rate", [
    # a Claude model writes with the Messages default of 5 minutes: priced here
    # from the undated write rate, never from the one-hour rate
    (MODEL, CLAUDE_CACHE_ROW, 2.75e-06),
    # any other model: 30 minutes, which this row holds beside other lifetimes
    (GPT, GPT_CACHE_ROW, 1.25e-06),
    (MODEL, _grid_row(MODEL, {"in_region": {"standard": {"default": {
        "input": 2.2, "output": 11.0, "cache_write": 2.75, "cache_write_5m": 2.5, "cache_write_30m": 9.0}}}}), 2.5e-06),
])
def test_a_write_is_priced_at_the_lifetime_its_lane_writes_with(table, model, row, rate):
    table.put(row)
    reply(table, model=f"bedrock/{model}", input_tokens=1000, output_tokens=0, cache_write_tokens=1000)
    ledger = _row(table)
    assert ledger["rate_cache_write"] == {"N": str(rate)}
    assert float(ledger["usd"]["N"]) == pytest.approx(1000 * rate, abs=1e-12)
    # a lifetime priced from the undated write rate is that rate, no substitution
    assert "rate_fallback" not in ledger


@pytest.mark.parametrize("counts", [{"cached_tokens": 600}, {"cache_write_tokens": 300}])
def test_a_cache_count_priced_from_the_input_rate_is_flagged_on_the_row(table, counts):
    """The catalog row holds no cache rate: the resolver's chain ends at `input`."""
    reply(table, **counts)
    row = _row(table)
    assert row["usd"] == {"N": str(USD)} and row["rate_fallback"] == {"BOOL": True}
    rate = row["rate_cache_read"] if "cached_tokens" in counts else row["rate_cache_write"]
    assert rate == row["rate_in"]
    assert "PricingRoutingFallback" not in table.metrics and "PricingTierFallback" not in table.metrics


def test_a_cache_rate_under_another_routing_is_not_taken_before_the_in_region_input_rate(table):
    table.put(_grid_row(MODEL, {
        "in_region": {"standard": {"default": {"input": 2.2, "output": 11.0}}},
        "global": {"standard": {"default": {"input": 2.0, "output": 10.0, "cache_read": 0.2}}},
    }))
    reply(table, cached_tokens=600)
    row = _row(table)
    # the resolver's order: the in-Region cell's own chain (ending at `input`) comes first
    assert row["rate_cache_read"] == row["rate_in"] == {"N": "2.2e-06"} and row["rate_fallback"] == {"BOOL": True}
    assert "PricingRoutingFallback" not in table.metrics


def test_a_claude_model_called_through_a_profile_writes_with_the_claude_lifetime(table):
    """The lifetime goes by the catalog id, whatever routing the call names."""
    table.put(_grid_row(MODEL, {"global": {"standard": {"default": {
        "input": 2.0, "output": 10.0, "cache_write_5m": 2.5, "cache_write_30m": 9.0}}}}))
    reply(table, model=f"global.{MODEL}", input_tokens=1000, output_tokens=0, cache_write_tokens=1000)
    assert _row(table)["rate_cache_write"] == {"N": "2.5e-06"}


# ── cache writes that live one hour ─────────────────────────────────────────
# `cache_write_1h_tokens` of the tokens written: handed over with the usage, or
# kept on the estimate when a stream began.

R_1H = 4.4e-06


@pytest.mark.parametrize("where", ["handed over", "on the estimate"])
@pytest.mark.parametrize("one_hour, charged", [
    (0, 0), (300, 300), (100, 100),
    (301, 300), (9_000_000, 300),  # never more than were written
    (-5, 0),
])
def test_a_one_hour_write_is_charged_at_its_own_rate(table, where, one_hour, charged):
    table.put(CLAUDE_CACHE_ROW)
    counts = dict(CACHED)
    if where == "handed over":
        counts["cache_write_1h_tokens"] = one_hour
    else:
        table.open_estimate("req-1", "alice", TS - 5, usd="0", cache_write_1h_tokens={"N": str(one_hour)})
    reply(table, **counts)
    row, short = _row(table), 300 - charged
    assert float(row["usd"]["N"]) == pytest.approx(
        100 * R_IN + 600 * R_READ + short * R_WRITE + charged * R_1H + 100 * R_OUT, abs=1e-12)
    assert _split(row) == (1000, 600, 300, 100)  # tokens_cache_write stays every write
    assert row.get("tokens_cache_write_1h") == ({"N": str(charged)} if charged else None)
    assert row.get("rate_cache_write_1h") == ({"N": "4.4e-06"} if charged else None)
    assert row.get("rate_cache_write") == ({"N": "2.75e-06"} if short else None)
    assert "rate_fallback" not in row
    assert table.counter()["used_in"] == 1000


def test_the_count_handed_over_goes_before_the_one_on_the_estimate(table):
    table.put(CLAUDE_CACHE_ROW)
    table.open_estimate("req-1", "alice", TS - 5, usd="0", cache_write_1h_tokens={"N": "50"})
    reply(table, **CACHED, cache_write_1h_tokens=200)
    assert _row(table)["tokens_cache_write_1h"] == {"N": "200"}


def test_an_input_that_cannot_be_split_has_no_one_hour_write(table):
    table.put(CLAUDE_CACHE_ROW)
    reply(table, cached_tokens=900, cache_write_tokens=101, cache_write_1h_tokens=101)
    row = _row(table)
    assert row["usd"] == {"N": str(USD)} and not [k for k in row if k.endswith("_1h")]


@pytest.mark.parametrize("override, published, rate, flagged", [
    (None, {"input": 2.2, "output": 11.0, "cache_write": 2.75}, 2.75e-06, True),
    (None, {"input": 2.2, "output": 11.0, "cache_write_5m": 2.75}, 2.2e-06, True),
    (None, {"input": 2.2, "output": 11.0}, 2.2e-06, True),
    ({"cache_write_1h": 3.0}, {"input": 2.2, "output": 11.0, "cache_write_1h": 4.4}, 3e-06, False),
    ({"cache_write": 1.25}, {"input": 2.2, "output": 11.0, "cache_write_1h": 4.4}, 1.25e-06, True),
    ({"input": 1.0, "output": 5.0}, {"input": 2.2, "output": 11.0, "cache_write_1h": 4.4}, 1e-06, True),
])
def test_a_one_hour_write_at_another_rate_is_flagged(table, override, published, rate, flagged):
    table.put(_grid_row(MODEL, {"in_region": {"standard": {"default": published}}}))
    if override:
        table.put(_override(override))
    reply(table, input_tokens=1000, output_tokens=0, cache_write_tokens=1000, cache_write_1h_tokens=1000)
    row = _row(table)
    assert float(row["rate_cache_write_1h"]["N"]) == pytest.approx(rate, rel=1e-9)
    assert float(row["usd"]["N"]) == pytest.approx(1000 * rate, abs=1e-12)
    assert ("rate_fallback" in row) == flagged


def test_a_one_hour_write_is_priced_at_the_routing_admitted(table):
    rates = {"input": 2.2, "output": 11.0, "cache_write_1h": 4.4}
    table.put(_grid_row(MODEL, {"in_region": {"standard": {"default": rates}},
                                "global": {"standard": {"default": {**rates, "cache_write_1h": 4.0}}}}))
    reply(table, model=f"global.{MODEL}", cache_write_tokens=300, cache_write_1h_tokens=300)
    assert _row(table)["rate_cache_write_1h"] == {"N": "4e-06"}


def test_a_one_hour_write_at_its_own_rate_leaves_the_flag_of_a_read(table):
    table.put(_grid_row(MODEL, {"in_region": {"standard": {"default": {
        "input": 2.2, "output": 11.0, "cache_write_1h": 4.4}}}}))
    reply(table, **CACHED, cache_write_1h_tokens=300)
    assert _row(table)["rate_fallback"] == {"BOOL": True}


def test_a_one_hour_write_of_a_model_with_no_price_row_settles_unpriced(table):
    reply(table, model="vendor.never-published", **CACHED, cache_write_1h_tokens=300)
    row = _row(table)
    assert row["unpriced"] == {"BOOL": True} and float(row["usd"]["N"]) == 0.0 and "rate_fallback" not in row
    assert (row["tokens_cache_write_1h"], row["rate_cache_write_1h"]) == ({"N": "300"}, {"N": "0"})


def _override(rates):
    return {"pk": {"S": f"PRICING#{MODEL}"}, "sk": {"S": "OVERRIDE"}, "_UNIT": {"S": "USD/1M-tokens"},
            "scope": {"S": "ALL"}, "rates": {"M": {d: {"N": str(r)} for d, r in rates.items()}},
            "updated_at": {"N": "1785000000"}}


@pytest.mark.parametrize("override, published, read, write, flagged", [
    # the operator set the input and no cache rate: the cache counts take the
    # operator's input rate, not the published cache rates
    ({"input": 1.0, "output": 5.0}, CLAUDE_CACHE_ROW, 1e-06, 1e-06, True),
    # … also with no published row at all: priced, not free
    ({"input": 1.0, "output": 5.0}, None, 1e-06, 1e-06, True),
    # the operator's undated write rate is the rate of a lifetime
    ({"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25}, CLAUDE_CACHE_ROW, 1e-07, 1.25e-06, False),
    ({"input": 1.0, "output": 5.0, "cache_write_5m": 1.5, "cache_write": 1.25}, CLAUDE_CACHE_ROW, 1e-06, 1.5e-06, True),
    # only cache rates are the operator's: the input stays published, and so does a cache rate it did not set
    ({"cache_read": 0.1}, CLAUDE_CACHE_ROW, 1e-07, 2.75e-06, False),
    # the operator's undated write rate is a lifetime's whether or not the input is the operator's
    ({"cache_write": 1.25}, CLAUDE_CACHE_ROW, 2.2e-07, 1.25e-06, False),
    ({"output": 5.0, "cache_write": 1.25}, CLAUDE_CACHE_ROW, 2.2e-07, 1.25e-06, False),
])
def test_an_override_of_the_input_is_the_rate_of_a_cache_count_it_does_not_name(
        table, override, published, read, write, flagged):
    table.rows.pop((f"PRICING#{MODEL}", "PUBLISHED"))
    if published:
        table.put(published)
    table.put(_override(override))
    reply(table, **CACHED)
    row = _row(table)
    assert float(row["rate_cache_read"]["N"]) == pytest.approx(read, rel=1e-9)
    assert float(row["rate_cache_write"]["N"]) == pytest.approx(write, rel=1e-9)
    rin, rout = float(row["rate_in"]["N"]), float(row["rate_out"]["N"])
    assert float(row["usd"]["N"]) == pytest.approx(100 * rin + 600 * read + 300 * write + 100 * rout, abs=1e-12)
    assert row["unpriced"] == {"BOOL": False} and ("rate_fallback" in row) == flagged


def test_cache_counts_of_a_model_with_no_price_row_settle_unpriced(table):
    reply(table, model="vendor.never-published", **CACHED)
    row = _row(table)
    assert row["unpriced"] == {"BOOL": True} and float(row["usd"]["N"]) == 0.0
    assert _split(row) == (1000, 600, 300, 100)
    assert (row["rate_cache_read"], row["rate_cache_write"]) == ({"N": "0"}, {"N": "0"})


def test_cache_counts_above_the_input_charge_the_whole_input_at_the_input_rate_with_one_line(table, caplog):
    table.put(CLAUDE_CACHE_ROW)
    with caplog.at_level(logging.WARNING):
        reply(table, input_tokens=1000, output_tokens=100, cached_tokens=900, cache_write_tokens=101)
    row = _row(table)
    assert row["usd"] == {"N": str(USD)} and _split(row) == (1000, 0, 0, 100)
    assert "rate_cache_read" not in row and "rate_cache_write" not in row and "rate_fallback" not in row
    lines = [r.getMessage() for r in caplog.records if "cache counts exceed the input" in r.getMessage()]
    assert len(lines) == 1 and "900 read + 101 written > 1000" in lines[0] and MODEL in lines[0]


def test_cache_counts_that_are_the_whole_input_are_not_above_it(table, caplog):
    table.put(CLAUDE_CACHE_ROW)
    with caplog.at_level(logging.WARNING):
        reply(table, input_tokens=1000, output_tokens=0, cached_tokens=900, cache_write_tokens=100)
    assert _split(_row(table)) == (1000, 900, 100, 0)
    assert not [r for r in caplog.records if "cache counts exceed" in r.getMessage()]
