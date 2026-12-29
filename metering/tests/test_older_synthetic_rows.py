# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Ledger rows marked `synthetic` are not spend.

The capture canary of an earlier version sent an event no model call stood
behind, and its rows are marked. They stay in the ledger until they expire;
the reconciler counts them apart and the rollup leaves them out. The canary's
requests are real now, and its rows are spend like any other."""

import importlib.util
import pathlib

import pytest

HERE = pathlib.Path(__file__).parent


def _module(name, monkeypatch):
    monkeypatch.setenv("TABLE", "t")
    spec = importlib.util.spec_from_file_location(f"{name}_synthetic", HERE.parent / name / "index.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _row(**over):
    return {"pk": {"S": "LEDGER#2026-01-10"}, "sk": {"S": "1#x"}, "sub": {"S": "canary"}, "state": {"S": "SETTLED"},
            "model": {"S": "qwen.qwen3-32b"}, "usd": {"N": "0.0002"}, "tokens_in": {"N": "1000"},
            "tokens_out": {"N": "100"}, **over}


OLDER = _row(usd={"N": "0.0"}, usd_list={"N": "0.0002"}, source={"S": "CANARY"}, synthetic={"BOOL": True})
REAL = _row(source={"S": "GATEWAY"})


class _Table:
    def __init__(self, items=()):
        self.items, self.writes = list(items), []

    def query(self, **kwargs):
        return {"Items": self.items}

    def update_item(self, Key, ExpressionAttributeValues, **kwargs):
        self.writes.append((Key["pk"]["S"], float(ExpressionAttributeValues[":u"]["N"])))


def test_the_reconciler_counts_a_marked_row_apart(monkeypatch):
    mod = _module("reconciler", monkeypatch)
    mod.ddb = _Table([OLDER, REAL])
    assert mod._ledger_sums("2026-01-10") == {
        "models": {"qwen.qwen3-32b": {"input": 1000, "output": 100, "cache_read": 0, "cache_write": 0}},
        "unsettled_usd": 0.0, "synthetic": {"rows": 1, "tokens": 1100}}


@pytest.mark.parametrize("row, writes", [(OLDER, []), (REAL, [("GROUP#unassigned#2026-01", 0.0002)])],
                         ids=["marked", "real"])
def test_the_rollup_leaves_a_marked_row_out(monkeypatch, row, writes):
    mod = _module("rollup", monkeypatch)
    mod.ddb = _Table()
    out = mod.handler({"Records": [
        {"eventName": "INSERT", "dynamodb": {"SequenceNumber": "1", "NewImage": row}}]}, None)
    assert out == {"batchItemFailures": []} and mod.ddb.writes == writes
