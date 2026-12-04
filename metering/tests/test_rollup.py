# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Rollup tests: what a batch adds to the group counters, and that a batch
that fails part-way reports the first record not applied, so a retry from
that record adds nothing twice. Offline: DynamoDB is a double."""

import importlib.util
import os
import pathlib

HERE = pathlib.Path(__file__).resolve().parent


class FakeDDB:
    """Keeps the counters; fails the Nth update_item (1-based) once."""

    def __init__(self, fail_on_group=None):
        self.fail_on_group = fail_on_group
        self.counters = {}
        self.writes = []

    def update_item(self, TableName, Key, UpdateExpression, ExpressionAttributeValues):
        pk = Key["pk"]["S"]
        assert Key["sk"] == {"S": "COUNTER"}
        if self.fail_on_group and self.fail_on_group in pk:
            raise RuntimeError("ProvisionedThroughputExceededException")
        v = ExpressionAttributeValues
        c = self.counters.setdefault(pk, {"usd": 0.0, "in": 0, "out": 0, "n": 0, "w": None})
        c["usd"] = round(c["usd"] + float(v[":u"]["N"]), 8)
        c["in"] += int(v[":i"]["N"])
        c["out"] += int(v[":o"]["N"])
        c["n"] += int(v[":n"]["N"])
        c["w"] = v[":w"]["S"]
        self.writes.append(pk)


def _load(ddb):
    os.environ["TABLE"] = "t"
    spec = importlib.util.spec_from_file_location("rollup_index", HERE.parent / "rollup" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ddb = ddb
    return mod


def _rec(seq, group="team-a", idem=None, usd="0.5", tin="10", tout="2", day="2026-01-10",
         state="SETTLED", event="INSERT", pk=None):
    img = {
        "pk": {"S": pk or f"LEDGER#{day}"},
        "idem": {"S": idem or f"idem-{seq}"},
        "state": {"S": state},
        "usd": {"N": usd}, "tokens_in": {"N": tin}, "tokens_out": {"N": tout},
    }
    if group is not None:
        img["billing_group"] = {"S": group}
    return {"eventName": event, "dynamodb": {"SequenceNumber": str(seq), "NewImage": img}}


A = "GROUP#team-a#2026-01"
B = "GROUP#team-b#2026-01"


def test_a_batch_adds_each_settled_ledger_row_once():
    ddb = FakeDDB()
    mod = _load(ddb)
    out = mod.handler({"Records": [
        _rec(1), _rec(2, state="SETTLED_AT_ESTIMATE"),
        _rec(3, group="team-b", usd="1.25", tin="7", tout="3"),
        _rec(4, idem="idem-1"),                     # the same ledger row twice in one batch
        _rec(5, state="OPEN"),                      # not settled
        _rec(6, event="MODIFY"),
        _rec(7, pk="USE#u#2026-01"),
        _rec(8, group=None, day="2026-02-01"),      # no group: the catch-all, next month
    ]}, None)
    assert out == {"batchItemFailures": []}
    assert ddb.counters[A] == {"usd": 1.0, "in": 20, "out": 4, "n": 2, "w": "2026-01"}
    assert ddb.counters[B] == {"usd": 1.25, "in": 7, "out": 3, "n": 1, "w": "2026-01"}
    assert ddb.counters["GROUP#unassigned#2026-02"] == {"usd": 0.5, "in": 10, "out": 2, "n": 1, "w": "2026-02"}
    # consecutive rows of one group are one write
    assert ddb.writes == [A, B, "GROUP#unassigned#2026-02"]


def test_an_empty_batch_reports_no_failure_and_writes_nothing():
    ddb = FakeDDB()
    assert _load(ddb).handler({"Records": []}, None) == {"batchItemFailures": []}
    assert ddb.writes == []


def test_a_write_that_fails_at_the_third_record_reports_it_and_the_retry_counts_the_first_two_once():
    ddb = FakeDDB(fail_on_group="team-b")
    mod = _load(ddb)
    batch = [_rec(1), _rec(2), _rec(3, group="team-b"), _rec(4), _rec(5, group="team-b")]
    out = mod.handler({"Records": batch}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "3"}]}
    # nothing after the failed record was applied
    assert ddb.counters == {A: {"usd": 1.0, "in": 20, "out": 4, "n": 2, "w": "2026-01"}}

    # Lambda retries from the reported record on
    ddb.fail_on_group = None
    out = mod.handler({"Records": batch[2:]}, None)
    assert out == {"batchItemFailures": []}
    assert ddb.counters[A] == {"usd": 1.5, "in": 30, "out": 6, "n": 3, "w": "2026-01"}
    assert ddb.counters[B] == {"usd": 1.0, "in": 20, "out": 4, "n": 2, "w": "2026-01"}


def test_a_third_record_that_cannot_be_read_is_reported_after_the_first_two_are_written():
    ddb = FakeDDB()
    mod = _load(ddb)
    batch = [_rec(1), _rec(2), _rec(3, tin="not-a-number"), _rec(4)]
    out = mod.handler({"Records": batch}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "3"}]}
    assert ddb.counters == {A: {"usd": 1.0, "in": 20, "out": 4, "n": 2, "w": "2026-01"}}


def test_a_failed_write_reports_the_first_record_of_its_run_not_the_last():
    ddb = FakeDDB(fail_on_group="team-a")
    mod = _load(ddb)
    # records 2 and 3 are one write; it fails when record 4 (another group) closes it
    batch = [_rec(1, group="team-b"), _rec(2), _rec(3), _rec(4, group="team-b")]
    out = mod.handler({"Records": batch}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "2"}]}
    assert ddb.counters == {B: {"usd": 0.5, "in": 10, "out": 2, "n": 1, "w": "2026-01"}}


def test_a_failed_last_write_reports_the_first_record_of_its_run():
    ddb = FakeDDB(fail_on_group="team-b")
    mod = _load(ddb)
    out = mod.handler({"Records": [_rec(1), _rec(2, group="team-b"), _rec(3, group="team-b")]}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "2"}]}
    assert list(ddb.counters) == [A]


def test_an_unreadable_record_whose_pending_write_fails_reports_the_pending_run():
    ddb = FakeDDB(fail_on_group="team-a")
    mod = _load(ddb)
    out = mod.handler({"Records": [_rec(1), _rec(2), _rec(3, tin="x")]}, None)
    assert out == {"batchItemFailures": [{"itemIdentifier": "1"}]}
    assert ddb.counters == {}
