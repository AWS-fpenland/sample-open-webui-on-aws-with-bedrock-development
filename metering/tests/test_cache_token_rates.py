# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Cache reads and cache writes at their own rates: what the filter sends for
both usage shapes, what the debit charges and writes, and what the reconciler
compares. Offline: every client is a double."""

import asyncio
import datetime
import importlib.util
import json
import logging
import os
import pathlib

import pytest

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def _load(name: str, path: pathlib.Path, env: dict):
    os.environ.update(env)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mf = _load("metering_filter_cache_rates", ROOT / "pipe" / "metering_filter.py", {})
debit = _load("debit_cache_rates", HERE.parent / "debit" / "index.py", {"TABLE": "t", "SNS_TOPIC": ""})
reconciler = _load("reconciler_cache_rates", HERE.parent / "reconciler" / "index.py",
                   {"TABLE": "t", "FLOOR_TOKENS": "1000"})


# ── the filter ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "usage, expected",
    [
        ({"prompt_tokens": 1000, "completion_tokens": 5}, (1000, 0, 0)),
        # Chat Completions: the cache counts are inside the input
        ({"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 900}}, (1000, 900, 0)),
        ({"prompt_tokens": 1000, "prompt_tokens_details": {"cache_write_tokens": 80}}, (1000, 0, 80)),
        # Responses: named in input_tokens_details, which Open WebUI copies to
        # prompt_tokens_details. One count held twice, never their sum
        ({"input_tokens": 1000,
          "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80},
          "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80}}, (1000, 900, 80)),
        ({"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 80}},
         (1000, 900, 80)),
        # the two maps differ: the larger of each count
        ({"input_tokens": 1000,
          "input_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 10},
          "prompt_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 80}}, (1000, 900, 80)),
        ({"input_tokens": 1000, "input_tokens_details": None, "prompt_tokens_details": {"cached_tokens": None}},
         (1000, 0, 0)),
        # the Messages names, beside the input: added to it
        ({"input_tokens": 20, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80}, (1000, 900, 80)),
        ({"input_tokens": 20, "cache_creation_input_tokens": 80}, (100, 0, 80)),
        ({"input_tokens": 20, "cache_read_input_tokens": None, "cache_creation_input_tokens": 0}, (20, 0, 0)),
        # a map with no cache count in it does not keep the Messages names from being read
        ({"input_tokens": 20, "prompt_tokens_details": {"cached_tokens": 0}, "cache_read_input_tokens": 900},
         (920, 900, 0)),
        # a map holds a cache count: the input is whole already, and the
        # Messages names beside it are the same tokens under another name
        ({"input_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 900},
          "cache_read_input_tokens": 900, "cache_creation_input_tokens": 80}, (1000, 900, 0)),
    ],
)
def test_the_filter_reads_the_whole_input_with_its_cache_reads_and_writes(usage, expected):
    assert mf._input_counts(usage) == expected


class _Bus:
    def __init__(self):
        self.details = []

    def put_events(self, Entries):
        self.details += [json.loads(e["Detail"]) for e in Entries]
        return {"FailedEntryCount": 0, "Entries": [{} for _ in Entries]}


@pytest.mark.parametrize("usage", [
    {"prompt_tokens": 1000, "completion_tokens": 7,
     "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 300}},
    {"input_tokens": 100, "output_tokens": 7, "cache_read_input_tokens": 600, "cache_creation_input_tokens": 300},
])
def test_the_event_holds_the_whole_input_and_both_cache_counts(usage):
    f = mf.Filter()
    f.valves.METERING_BUS = "bus"
    f._events = _Bus()
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"},
                                       {"role": "assistant", "id": "a1", "usage": usage}]}
    assert asyncio.run(f.outlet(body, {"id": "u1"}, {})) is body
    (detail,) = f._events.details
    assert {k: detail[k] for k in ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")} == {
        "input_tokens": 1000, "output_tokens": 7, "cached_tokens": 600, "cache_write_tokens": 300}


# ── the debit ────────────────────────────────────────────────────────────────

MODEL = "anthropic.claude-sonnet-5"
GPT = "openai.gpt-5.6"
TS = 1784073600  # 2026-07-15T00:00:00Z


def _grid_row(model: str, rates: dict) -> dict:
    cell = {"M": {k: {"N": str(v)} for k, v in rates.items()}}
    return {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "PUBLISHED"},
            "model_id": {"S": model}, "_UNIT": {"S": "USD/1M-tokens"},
            "offer_version": {"S": "20260728133434"},
            "rates": {"M": {"in_region": {"M": {"standard": {"M": {"default": cell}}}}}}}


def _override(model: str, rates: dict) -> dict:
    return {"pk": {"S": f"PRICING#{model}"}, "sk": {"S": "OVERRIDE"}, "_UNIT": {"S": "USD/1M-tokens"},
            "scope": {"S": "ALL"}, "rates": {"M": {d: {"N": str(r)} for d, r in rates.items()}},
            "updated_at": {"N": "1785000000"}}


CLAUDE = {"input": 2.2, "output": 11.0, "cache_read": 0.22, "cache_write": 2.75, "cache_write_1h": 4.4}
CLAUDE_ROW = _grid_row(MODEL, CLAUDE)
GPT_ROW = _grid_row(GPT, {"input": 1.0, "output": 8.0, "cache_read": 0.1,
                          "cache_write": 3.0, "cache_write_30m": 1.25, "cache_write_5m": 9.0})
PLAIN_ROW = _grid_row(MODEL, {"input": 2.2, "output": 11.0})
CACHED = {"input_tokens": 1000, "output_tokens": 100, "cached_tokens": 600, "cache_write_tokens": 300}


class _Table:
    """The calls of one settle: the price rows, no open estimate, the
    transaction it writes, no counter to warn about."""

    def __init__(self, *rows):
        self.rows = list(rows)
        self.written = []
        self.metrics = []

    def batch_get_item(self, RequestItems):
        keys = {(k["pk"]["S"], k["sk"]["S"]) for k in RequestItems["t"]["Keys"]}
        return {"Responses": {"t": [r for r in self.rows if (r["pk"]["S"], r["sk"]["S"]) in keys]}}

    def query(self, **kwargs):
        return {"Items": []}

    def transact_write_items(self, TransactItems):
        self.written.append(TransactItems)

    def get_item(self, **kwargs):
        return {}


@pytest.fixture
def settle(monkeypatch):
    def run(rows, **counts):
        table = _Table(*rows)
        monkeypatch.setattr(debit, "ddb", table)
        monkeypatch.setattr(debit, "_metric", lambda name, *a, **k: table.metrics.append(name))
        debit._catalog_cache.clear()
        detail = {"sub": "alice", "ts": TS, "model": f"bedrock/{MODEL}", "response_id": "resp-1"}
        detail.update(counts)
        debit.handler({"detail": detail}, None)
        (tx,) = table.written
        table.row, table.counter = tx[0]["Put"]["Item"], tx[1]["Update"]["ExpressionAttributeValues"]
        return table
    return run


def _split(row):
    return tuple(int(row[a]["N"]) for a in ("tokens_in", "tokens_cached", "tokens_cache_write", "tokens_out"))


def test_the_three_parts_of_the_input_are_charged_at_their_rates_and_the_row_says_so(settle):
    table = settle([CLAUDE_ROW], **CACHED)
    row = table.row
    # 100 plain, 600 read, 300 written (a Claude model: the 5-minute lifetime,
    # priced here from the undated write rate), 100 out
    usd = round(100 * 2.2e-06 + 600 * 2.2e-07 + 300 * 2.75e-06 + 100 * 1.1e-05, 8)
    assert usd == 0.002277
    assert row["usd"] == {"N": str(usd)} and table.counter[":d"] == {"N": str(usd)}
    assert _split(row) == (1000, 600, 300, 100)
    assert {a: float(row[a]["N"]) for a in ("rate_in", "rate_out", "rate_cache_read", "rate_cache_write")} == {
        "rate_in": pytest.approx(2.2e-06), "rate_out": pytest.approx(1.1e-05),
        "rate_cache_read": pytest.approx(2.2e-07), "rate_cache_write": pytest.approx(2.75e-06)}
    # a lifetime priced from the undated write rate is that rate, no substitution
    assert row["unpriced"] == {"BOOL": False} and "rate_fallback" not in row
    # the counter's input is the whole input
    assert table.counter[":i"] == {"N": "1000"} and table.counter[":o"] == {"N": "100"}


@pytest.mark.parametrize("counts, usd", [
    ({}, 1000 * 2.2e-06),
    ({"cached_tokens": 1000}, 1000 * 2.2e-07),
    ({"cache_write_tokens": 1000}, 1000 * 2.75e-06),
    ({"cached_tokens": 400}, 600 * 2.2e-06 + 400 * 2.2e-07),
])
def test_each_rate_alone(settle, counts, usd):
    row = settle([CLAUDE_ROW], input_tokens=1000, output_tokens=0, **counts).row
    assert float(row["usd"]["N"]) == pytest.approx(usd, abs=1e-12)
    assert ("rate_cache_read" in row, "rate_cache_write" in row) == (
        "cached_tokens" in counts, "cache_write_tokens" in counts)


def test_an_event_without_cache_counts_is_charged_as_before(settle):
    row = settle([CLAUDE_ROW], input_tokens=1000, output_tokens=100).row
    assert row["usd"] == {"N": str(round(1000 * 2.2e-06 + 100 * 1.1e-05, 8))}
    assert _split(row) == (1000, 0, 0, 100)


def test_a_cache_direction_is_resolved_only_for_a_count_that_is_charged(settle, monkeypatch):
    asked = []
    resolve = debit.resolve_rate

    def spy(entry, direction, **where):
        asked.append(direction)
        return resolve(entry, direction, **where)

    monkeypatch.setattr(debit, "resolve_rate", spy)
    settle([CLAUDE_ROW], input_tokens=1000, output_tokens=100)
    settle([CLAUDE_ROW], input_tokens=1000, output_tokens=100, cached_tokens=10)
    settle([CLAUDE_ROW], input_tokens=1000, output_tokens=100, cache_write_tokens=10)
    # a write also asks for the undated rate, which an override may hold for its lifetime
    assert asked == ["input", "output", "input", "output", "cache_read",
                     "input", "output", "cache_write_5m", "cache_write"]


@pytest.mark.parametrize("model, row, rate", [
    # a Claude model writes with the Messages default of 5 minutes: never the one-hour rate
    (MODEL, CLAUDE_ROW, 2.75e-06),
    (MODEL, _grid_row(MODEL, {**CLAUDE, "cache_write_5m": 2.5, "cache_write_30m": 9.0}), 2.5e-06),
    # any other model: 30 minutes
    (GPT, GPT_ROW, 1.25e-06),
])
def test_a_write_is_priced_at_the_lifetime_its_lane_writes_with(settle, model, row, rate):
    ledger = settle([row], model=f"bedrock/{model}", input_tokens=1000, output_tokens=0,
                    cache_write_tokens=1000).row
    assert float(ledger["rate_cache_write"]["N"]) == pytest.approx(rate)
    assert float(ledger["usd"]["N"]) == pytest.approx(1000 * rate, abs=1e-12)
    assert "rate_fallback" not in ledger


@pytest.mark.parametrize("counts", [{"cached_tokens": 600}, {"cache_write_tokens": 300}])
def test_a_cache_count_priced_from_the_input_rate_is_flagged_on_the_row(settle, counts):
    table = settle([PLAIN_ROW], input_tokens=1000, output_tokens=100, **counts)
    row = table.row
    assert row["usd"] == {"N": str(round(1000 * 2.2e-06 + 100 * 1.1e-05, 8))}
    assert row["rate_fallback"] == {"BOOL": True}
    assert (row.get("rate_cache_read") or row["rate_cache_write"]) == row["rate_in"]
    assert "PricingRoutingFallback" not in table.metrics and "PricingTierFallback" not in table.metrics


@pytest.mark.parametrize("override, published, read, write, flagged", [
    # the operator set the input and no cache rate: the cache counts take the
    # operator's input rate, not the published cache rates
    ({"input": 1.0, "output": 5.0}, [CLAUDE_ROW], 1e-06, 1e-06, True),
    # … also with no published row at all: priced, not free
    ({"input": 1.0, "output": 5.0}, [], 1e-06, 1e-06, True),
    # the operator's undated write rate is the rate of a lifetime
    ({"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_write": 1.25}, [CLAUDE_ROW], 1e-07, 1.25e-06, False),
    ({"input": 1.0, "output": 5.0, "cache_write_5m": 1.5, "cache_write": 1.25}, [CLAUDE_ROW], 1e-06, 1.5e-06, True),
    # only cache rates are the operator's: the input stays published, and so does a cache rate it did not set
    ({"cache_read": 0.1}, [CLAUDE_ROW], 1e-07, 2.75e-06, False),
    ({"cache_write": 1.25}, [CLAUDE_ROW], 2.2e-07, 1.25e-06, False),
])
def test_an_override_is_followed_before_the_published_cache_rates(settle, override, published, read, write, flagged):
    row = settle([*published, _override(MODEL, override)], **CACHED).row
    assert float(row["rate_cache_read"]["N"]) == pytest.approx(read, rel=1e-9)
    assert float(row["rate_cache_write"]["N"]) == pytest.approx(write, rel=1e-9)
    rin, rout = float(row["rate_in"]["N"]), float(row["rate_out"]["N"])
    assert float(row["usd"]["N"]) == pytest.approx(100 * rin + 600 * read + 300 * write + 100 * rout, abs=1e-12)
    assert row["unpriced"] == {"BOOL": False} and ("rate_fallback" in row) == flagged


@pytest.mark.parametrize("counts", [
    {"cached_tokens": None, "cache_write_tokens": None},
    {"cached_tokens": -5, "cache_write_tokens": -1},
    {"cached_tokens": "0"},
])
def test_a_cache_count_that_is_absent_or_below_zero_is_none(settle, counts):
    row = settle([CLAUDE_ROW], input_tokens=1000, output_tokens=100, **counts).row
    assert row["usd"] == {"N": str(round(1000 * 2.2e-06 + 100 * 1.1e-05, 8))}
    assert _split(row) == (1000, 0, 0, 100)
    assert "rate_cache_read" not in row and "rate_cache_write" not in row


def test_cache_counts_of_a_model_with_no_price_row_settle_unpriced(settle):
    row = settle([], **CACHED).row
    assert row["unpriced"] == {"BOOL": True} and float(row["usd"]["N"]) == 0.0
    assert _split(row) == (1000, 600, 300, 100)


def test_cache_counts_above_the_input_charge_the_whole_input_at_the_input_rate_with_one_line(settle, caplog):
    with caplog.at_level(logging.WARNING):
        row = settle([CLAUDE_ROW], input_tokens=1000, output_tokens=100, cached_tokens=900,
                     cache_write_tokens=101).row
    assert row["usd"] == {"N": str(round(1000 * 2.2e-06 + 100 * 1.1e-05, 8))} and _split(row) == (1000, 0, 0, 100)
    assert "rate_cache_read" not in row and "rate_cache_write" not in row and "rate_fallback" not in row
    lines = [r.getMessage() for r in caplog.records if "cache counts exceed the input" in r.getMessage()]
    assert len(lines) == 1 and "900 read + 101 written > 1000" in lines[0] and MODEL in lines[0]


# ── the reconciler ───────────────────────────────────────────────────────────

class _Pages:
    def __init__(self, page):
        self.page = page

    def query(self, **kwargs):
        return self.page

    def get_cost_and_usage(self, **kwargs):
        return self.page


def _ledger(model, tin, tout, **more):
    item = {"state": {"S": "SETTLED"}, "model": {"S": model},
            "tokens_in": {"N": str(tin)}, "tokens_out": {"N": str(tout)}}
    item.update({k: {"N": str(v)} for k, v in more.items()})
    return item


def _bill(*groups):
    return {"ResultsByTime": [{"Groups": [
        {"Keys": [name], "Metrics": {"UsageQuantity": {"Amount": str(units)}}} for name, units in groups]}]}


def _tokens(**held):
    return {**{d: 0 for d in reconciler.DIRECTIONS}, **held}


def test_the_ledgers_input_is_without_its_cache_counts(monkeypatch):
    monkeypatch.setattr(reconciler, "ddb", _Pages({"Items": [
        _ledger("model-a", 1000, 50, tokens_cached=600, tokens_cache_write=300),
        # a row of before the cache counts were priced: the reads it was told of, no writes
        _ledger("model-a", 500, 5, tokens_cached=200),
        _ledger("model-a", 40, 1),
        # cache counts are parts of the input: a row that says more is read as all of it
        _ledger("model-b", 70, 9, tokens_cached=50, tokens_cache_write=30),
        _ledger("model-c", 70, 9, tokens_cached=900),
    ]}))
    assert reconciler._ledger_sums("2026-01-10")["models"] == {
        "model-a": _tokens(input=100 + 300 + 40, output=56, cache_read=800, cache_write=300),
        "model-b": _tokens(output=9, cache_read=50, cache_write=20),
        "model-c": _tokens(output=9, cache_read=70),
    }


def test_cache_reads_and_every_write_lifetime_are_billed_usage(monkeypatch):
    monkeypatch.setattr(reconciler, "ce", _Pages(_bill(
        ("EUC1-vendor.model-a-mantle-input-tokens-standard", 1),
        ("EUC1-vendor.model-a-mantle-output-tokens-standard", 2),
        ("EUC1-vendor.model-a-mantle-cache-read-tokens-standard", 4),
        ("EUC1-vendor.model-a-mantle-cache-write-tokens-standard", 8),
        ("EUC1-vendor.model-a-mantle-cache-write-tokens-1h-standard", 16),
        ("EUC1-vendor.model-a-mantle-cache-write-tokens-30m-standard", 32),
        ("EUC1-vendor.model-a-mantle-cache-write-tokens-5m-standard", 64),
        # a lifetime is a write's, and one of the three known
        ("EUC1-vendor.model-a-mantle-cache-read-tokens-1h-standard", 128),
        ("EUC1-vendor.model-a-mantle-cache-write-tokens-2h-standard", 256),
        ("EUC1-BoxUsage:t3.micro", 24),
    )))
    assert reconciler._billed_sums("2026-01-10") == {
        "vendor.model-a": _tokens(input=1_000, output=2_000, cache_read=4_000, cache_write=120_000)}


class _Clock(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 3, 2, 6, 0, 0, tzinfo=tz)


def test_a_models_drift_is_over_its_four_directions_and_the_report_holds_each(monkeypatch):
    monkeypatch.setattr(reconciler.datetime, "datetime", _Clock)
    monkeypatch.setattr(reconciler, "ddb", _Pages({"Items": [
        _ledger("vendor.model-a", 10_000, 1_000, tokens_cached=6_000, tokens_cache_write=3_000)]}))
    monkeypatch.setattr(reconciler, "ce", _Pages(_bill(
        ("EUC1-vendor.model-a-mantle-input-tokens-standard", 1),
        ("EUC1-vendor.model-a-mantle-output-tokens-standard", 1),
        ("EUC1-vendor.model-a-mantle-cache-read-tokens-standard", 6),
        ("EUC1-vendor.model-a-mantle-cache-write-tokens-1h-standard", 2),
    )))
    metrics = []
    monkeypatch.setattr(reconciler, "_metric", lambda name, value, dims=None, unit="None": metrics.append(
        (name, value, (dims or {}).get("Model"))))
    report = reconciler.handler({}, None)
    assert report["day"] == "2026-02-28"
    # the cache tokens are counted once: 11,000 metered against 10,000 billed
    assert report["models"] == {"vendor.model-a": {
        "metered": 11_000, "billed": 10_000, "drift_pct": -10.0,
        "directions": {
            "input": {"metered": 1_000, "billed": 1_000},
            "output": {"metered": 1_000, "billed": 1_000},
            "cache_read": {"metered": 6_000, "billed": 6_000},
            "cache_write": {"metered": 3_000, "billed": 2_000},
        }}}
    assert ("ReconciliationDriftPct", 10.0, "vendor.model-a") in metrics
