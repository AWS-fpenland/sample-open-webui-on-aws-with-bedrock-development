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


def test_idempotency_key_preference():
    assert debit._idempotency_key({"response_id": "chatcmpl-abc"}) == "resp#chatcmpl-abc"
    assert debit._idempotency_key({"chat_id": "c1", "message_id": "m1"}) == "msg#c1#m1"
    assert debit._idempotency_key({"estimate_key": "h123"}) == "est#h123"
    # response id wins over message ids
    assert debit._idempotency_key({"response_id": "r", "chat_id": "c", "message_id": "m"}) == "resp#r"


def test_month_window():
    # 2026-07-15T00:00:00Z
    assert debit._month_window(1784073600) == "2026-07"


def test_model_normalization_and_routing_derivation():
    """_settle's model cleanup is parse_model_ref: gateway/pipe prefixes strip,
    inference-profile scopes derive routing and share one key (Req 2.9, 12.6)."""
    for raw, want_key, want_routing in [
        ("bedrock/qwen.qwen3-32b", "qwen.qwen3-32b", "in_region"),
        ("gateway_anthropic.anthropic.claude-haiku-4-5", "anthropic.claude-haiku-4-5", "in_region"),
        ("qwen.qwen3-32b", "qwen.qwen3-32b", "in_region"),
        ("global.anthropic.claude-opus-5", "anthropic.claude-opus-5", "global"),
        ("us.anthropic.claude-opus-5", "anthropic.claude-opus-5", "geo"),
        ("bedrock/us.anthropic.claude-opus-5", "anthropic.claude-opus-5", "geo"),
    ]:
        ref = debit.parse_model_ref(raw)
        assert (ref.key, ref.routing) == (want_key, want_routing), raw


# ---- settlement against an in-memory table: the estimate's own month --------
# The interceptor adds an estimate to the counter of the month of its
# admission; the settlement takes it off that counter, not the event's.

import copy  # noqa: E402
import re  # noqa: E402

import pytest  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

MODEL = "anthropic.claude-sonnet-5"
JULY_1 = 1782864000  # 2026-07-01T00:00:00Z
ADMITTED = JULY_1 - 10  # 2026-06-30T23:59:50Z
ENDED = JULY_1 + 20
JUNE = ("USE#alice#2026-06", "COUNTER")
JULY = ("USE#alice#2026-07", "COUNTER")
USD = round(1000 * 2.2e-06 + 100 * 1.1e-05, 8)


class _FakeTable:
    """Rows by (pk, sk), and the few expressions a settlement sends."""

    def __init__(self):
        self.rows = {}
        self.transactions = []  # every transaction sent, written or not
        self.between = []  # each is called once, after a settle's reads and before its write
        self.conflict_at = []  # each key: one transaction cancelled for a concurrent write to that row
        self.put(SONNET5_ROW)

    def put(self, item):
        self.rows[(item["pk"]["S"], item["sk"]["S"])] = copy.deepcopy(item)

    def open_estimate(self, key, created_at, usd="0.02", window=None):
        self.put({"pk": {"S": f"EST#{key}"}, "sk": {"S": "EST"}, "state": {"S": "OPEN"},
                  "sub": {"S": "alice"}, "model": {"S": MODEL}, "usd": {"N": usd},
                  "created_at": {"N": str(created_at)},
                  **({"window": {"S": window}} if window else {})})

    def numbers(self, key):
        return {k: float(v["N"]) for k, v in self.rows.get(key, {}).items() if "N" in v}

    def ledger(self):
        return sorted(k[0] for k in self.rows if k[0].startswith("LEDGER#"))

    def batch_get_item(self, RequestItems):
        keys = [(x["pk"]["S"], x["sk"]["S"]) for x in RequestItems["t"]["Keys"]]
        return {"Responses": {"t": [copy.deepcopy(self.rows[k]) for k in keys if k in self.rows]}}

    def get_item(self, TableName, Key, ConsistentRead=False):
        item = self.rows.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def query(self, **kw):
        if kw.get("IndexName") != "estimates":
            return {"Items": []}  # no policy rows: the defaults hold
        v = kw["ExpressionAttributeValues"]
        hits = [r for r in self.rows.values()
                if r.get("state") == v[":open"] and r["sub"] == v[":sub"] and r["model"] == v[":model"]]
        return {"Items": copy.deepcopy(sorted(hits, key=lambda r: int(r["created_at"]["N"])))}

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
            m = re.fullmatch(r"if_not_exists\((\w+), (:\w+)\) - (:\w+)", expr)
            if m:
                base = float(row.get(m.group(1), vals[m.group(2)])["N"])
                row[names.get(attr, attr)] = {"N": repr(base - float(vals[m.group(3)]["N"]))}
            else:
                row[names.get(attr, attr)] = vals[expr]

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
    monkeypatch.setattr(debit, "ddb", t)
    monkeypatch.setattr(debit, "_metric", lambda *a, **k: None)
    debit._catalog_cache.clear()
    return t


def _usage(ts):
    return {"detail": {"sub": "alice", "ts": ts, "model": f"bedrock/{MODEL}", "response_id": "resp-1",
                       "input_tokens": 1000, "output_tokens": 100}}


def _june_holds(table, **estimate):
    """June's counter as the interceptor left it: one open estimate on it."""
    table.open_estimate("late", created_at=ADMITTED, **estimate)
    table.rows[JUNE] = {"pk": {"S": JUNE[0]}, "sk": {"S": "COUNTER"},
                        "used_usd": {"N": "1.5"}, "est_usd": {"N": "0.02"}, "req_count": {"N": "7"}}


def _counter_updates(tx):
    return [t["Update"] for t in tx if "Update" in t and t["Update"]["Key"]["sk"] == {"S": "COUNTER"}]


def test_estimate_of_the_month_before_comes_off_that_months_counter(table):
    _june_holds(table, window="2026-06")

    debit.handler(_usage(ENDED), None)

    june, july = table.numbers(JUNE), table.numbers(JULY)
    assert june == pytest.approx({"used_usd": 1.5, "est_usd": 0.0, "req_count": 7, "updated_at": ENDED})
    assert table.rows[JUNE]["w"] == {"S": "2026-06"}  # the estimate's month, not the event's
    assert "est_usd" not in table.rows[JULY]  # never held the estimate: not written, not below 0
    assert july["used_usd"] == pytest.approx(USD) and july["req_count"] == 1
    assert july["used_in"] == 1000 and july["used_out"] == 100
    assert table.rows[JULY]["w"] == {"S": "2026-07"}
    assert table.ledger() == ["LEDGER#2026-07-01"]
    assert table.rows[("EST#late", "EST")]["state"] == {"S": "SETTLED"}
    (tx,) = table.transactions  # one transaction: both counters, or neither
    assert [u["Key"]["pk"]["S"] for u in _counter_updates(tx)] == [JULY[0], JUNE[0]]
    assert "est_usd" not in _counter_updates(tx)[0]["UpdateExpression"]
    assert "used_usd" not in _counter_updates(tx)[1]["UpdateExpression"]


def test_estimate_of_the_events_month_is_one_counter_update(table):
    """A transaction refuses two operations on one item."""
    table.open_estimate("mine", created_at=ENDED - 10, window="2026-07")
    table.rows[JULY] = {"pk": {"S": JULY[0]}, "sk": {"S": "COUNTER"}, "est_usd": {"N": "0.02"}}

    debit.handler(_usage(ENDED), None)

    (tx,) = table.transactions
    (update,) = _counter_updates(tx)
    assert update["Key"]["pk"] == {"S": JULY[0]} and "est_usd" in update["UpdateExpression"]
    july = table.numbers(JULY)
    assert july["est_usd"] == pytest.approx(0.0) and july["used_usd"] == pytest.approx(USD)


def test_estimate_without_a_window_comes_off_the_month_it_was_made_in(table):
    _june_holds(table)

    debit.handler(_usage(ENDED), None)

    assert table.numbers(JUNE)["est_usd"] == pytest.approx(0.0)
    assert "est_usd" not in table.rows[JULY] and table.numbers(JULY)["used_usd"] == pytest.approx(USD)


def test_estimates_window_is_read_before_its_time_and_the_events_month_is_last():
    assert debit._estimate_window({"pk": {"S": "EST#x"}}, "2026-07") == "2026-07"
    assert debit._estimate_window({"created_at": {"N": str(ADMITTED)}}, "2026-07") == "2026-06"
    assert debit._estimate_window({"created_at": {"N": f"{ADMITTED}.5"}}, "2026-07") == "2026-06"
    assert debit._estimate_window(
        {"window": {"S": "2026-05"}, "created_at": {"N": str(ADMITTED)}}, "2026-07") == "2026-05"


def test_estimate_of_the_month_before_swept_first_touches_neither_counters_estimates(table):
    _june_holds(table, window="2026-06")

    def swept():  # the sweeper's refund: the estimate closed and taken off June, in one write
        table.rows[("EST#late", "EST")]["state"] = {"S": "REFUNDED"}
        table.rows[JUNE]["est_usd"] = {"N": "0.0"}

    table.between.append(swept)

    debit.handler(_usage(ENDED), None)

    # as the sweeper left it: the retry does not write June's counter at all
    assert table.numbers(JUNE) == {"used_usd": 1.5, "est_usd": 0.0, "req_count": 7}
    assert "est_usd" not in table.rows[JULY] and table.numbers(JULY)["used_usd"] == pytest.approx(USD)
    first, retry = table.transactions
    assert len(_counter_updates(first)) == 2
    (update,) = _counter_updates(retry)
    assert update["Key"]["pk"] == {"S": JULY[0]} and "est_usd" not in update["UpdateExpression"]
    assert table.ledger() == ["LEDGER#2026-07-01"]
    assert table.rows[("EST#late", "EST")]["state"] == {"S": "REFUNDED"}


def test_threshold_check_reads_the_events_month(table, monkeypatch):
    _june_holds(table, window="2026-06")
    checked = []
    monkeypatch.setattr(debit, "_threshold_check", lambda sub, window: checked.append((sub, window)))

    debit.handler(_usage(ENDED), None)

    assert checked == [("alice", "2026-07")]
