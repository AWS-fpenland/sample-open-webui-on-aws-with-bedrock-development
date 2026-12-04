# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""pipe/metering_filter.py, inlet: what the soft-limit warning counts as used.
DynamoDB is a double; nothing here calls AWS."""

import asyncio
import importlib.util
import pathlib

import pytest

# The filter declares its valves as a pydantic model (Open WebUI's own).
pytest.importorskip("pydantic")

ROOT = pathlib.Path(__file__).resolve().parents[2]
USER = {"id": "u-1", "oauth": {"cognito": {"sub": "sub-abc"}}}


def _load():
    spec = importlib.util.spec_from_file_location("metering_filter_under_test", ROOT / "pipe" / "metering_filter.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mf = _load()


class Table:
    def __init__(self, item):
        self.item = item

    def get_item(self, **kwargs):
        return {"Item": self.item} if self.item else {}


def _counter(used, est, soft, hard):
    return {
        "used_usd": {"N": str(used)},
        "est_usd": {"N": str(est)},
        "soft_limit_usd": {"N": str(soft)},
        "hard_limit_usd": {"N": str(hard)},
    }


def _warnings(used, est, soft=4, hard=5):
    f = mf.Filter()
    f.valves.METERING_TABLE = "test-table"
    f._ddb = Table(_counter(used, est, soft, hard))
    notes = []

    async def emitter(event):
        notes.append(event["data"]["content"])

    body = {"model": "m"}
    assert asyncio.run(f.inlet(body, __user__=USER, __event_emitter__=emitter)) is body
    return notes


def test_a_negative_estimate_does_not_hold_the_warning_back():
    assert len(_warnings(4, -0.5)) == 1


def test_the_percentage_with_a_negative_estimate_is_that_of_recorded_spend():
    for used, est, shown in ((4, -0.5, "80%"), (4.5, -2, "90%")):
        notes = _warnings(used, est)
        assert len(notes) == 1 and shown in notes[0]


def test_a_positive_estimate_counts_toward_the_warning():
    notes = _warnings(3.5, 0.5)
    assert len(notes) == 1 and "80%" in notes[0]
    assert _warnings(3.5, 0.25) == []
