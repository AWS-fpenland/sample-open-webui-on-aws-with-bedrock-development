# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Unit tests for the admin API's pure auth/validation/format logic (no AWS).

Run: uv run --no-project --with pytest --with boto3 pytest metering/tests/ -q
"""

import importlib.util
import os
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))  # metering/ → import pricing


def _load():
    os.environ.update({"TABLE": "t", "USER_POOL_ID": "us-east-1_test", "ALERTS_TOPIC_ARN": ""})
    spec = importlib.util.spec_from_file_location("admin_api", HERE.parent / "admin-api" / "index.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["admin_api"] = mod
    spec.loader.exec_module(mod)
    return mod


admin = _load()


class FakeDdb:
    """get/put/delete double for the override + alias mutation paths."""

    def __init__(self):
        self.items: dict = {}

    def get_item(self, TableName=None, Key=None, **kw):
        item = self.items.get((Key["pk"]["S"], Key["sk"]["S"]))
        return {"Item": item} if item else {}

    def put_item(self, TableName=None, Item=None, **kw):
        self.items[(Item["pk"]["S"], Item["sk"]["S"])] = Item
        return {}

    def delete_item(self, TableName=None, Key=None, **kw):
        self.items.pop((Key["pk"]["S"], Key["sk"]["S"]), None)
        return {}


def _claims(groups):
    return {"sub": "u1", "cognito:groups": groups}


def test_group_claim_parsing_shapes():
    # HTTP API renders list claims as "[a b]"; also accept real lists + csv
    assert admin._groups(_claims("[admin user]")) == ["admin", "user"]
    assert admin._groups(_claims(["admin", "user"])) == ["admin", "user"]
    assert admin._groups(_claims("admin,user")) == ["admin", "user"]
    assert admin._groups(_claims("")) == []


def test_is_admin_only_for_admin_groups():
    assert admin._is_admin(_claims("[admin]")) is True
    assert admin._is_admin(_claims("[webui-admins]")) is True
    assert admin._is_admin(_claims("[admins]")) is True
    # a lookalike / non-admin group must NOT confer admin
    assert admin._is_admin(_claims("[administrator]")) is False
    assert admin._is_admin(_claims("[power-users user]")) is False
    assert admin._is_admin(_claims("")) is False


def test_config_hides_admin_groups_from_non_admins():
    # security review L2: don't disclose the admin group names to non-admins
    event_admin = {"routeKey": "GET /config", "requestContext": {"authorizer": {"jwt": {"claims": _claims("[admin]")}}}}
    event_user = {"routeKey": "GET /config", "requestContext": {"authorizer": {"jwt": {"claims": _claims("[user]")}}}}
    import json

    admin_cfg = json.loads(admin.handler(event_admin, None)["body"])
    user_cfg = json.loads(admin.handler(event_user, None)["body"])
    assert admin_cfg["is_admin"] is True and "admin_groups" in admin_cfg
    assert user_cfg["is_admin"] is False and "admin_groups" not in user_cfg


def test_window_validation():
    assert admin._safe_window({"window": "2026-07"}) == "2026-07"
    # malformed windows fall back to the current window, never used raw as a key
    assert admin._safe_window({"window": "../../etc"}) == admin._window_now()
    assert admin._safe_window({"window": "2026-7"}) == admin._window_now()
    assert admin._safe_window({}) == admin._window_now()
    # trailing newline must NOT slip through ($ would allow it; \Z does not)
    assert admin._safe_window({"window": "2026-07\n"}) == admin._window_now()
    assert admin._safe_window({"window": "2026-07\nZZZ"}) == admin._window_now()


def test_int_param_bounds_and_fallback():
    assert admin._int_param({"limit": "50"}, "limit", 25, 1, 100) == 50
    assert admin._int_param({"limit": "9999"}, "limit", 25, 1, 100) == 100  # clamped to hi
    assert admin._int_param({"limit": "-5"}, "limit", 25, 1, 100) == 1      # clamped to lo
    assert admin._int_param({}, "limit", 25, 1, 100) == 25                  # default
    # non-numeric must fall back to the default, never raise (would 500)
    assert admin._int_param({"limit": "abc"}, "limit", 25, 1, 100) == 25
    assert admin._int_param({"limit": ""}, "limit", 25, 1, 100) == 25


def test_cursor_roundtrip():
    key = {"w": {"S": "2026-07"}, "used_usd": {"N": "1.5"}, "pk": {"S": "USE#x#2026-07"}, "sk": {"S": "COUNTER"}}
    assert admin._cursor_in(admin._cursor_out(key)) == key
    assert admin._cursor_out(None) is None
    assert admin._cursor_in(None) is None
    # a garbage cursor decodes to None instead of raising
    assert admin._cursor_in("!!!not-base64!!!") is None


def test_price_override_per_1m_validation_bounds(monkeypatch):
    """Req 5.4: rates are USD per 1M tokens, 0 ≤ v ≤ 1e6, model id must be
    settle-reachable. Valid writes carry rates map + scope + _UNIT."""
    fake = FakeDdb()
    monkeypatch.setattr(admin, "ddb", fake)
    with pytest.raises(ValueError):
        admin._put_price_override("Claude3Haiku", {"input": 5.5}, "a1")  # not a model id
    with pytest.raises(ValueError):
        admin._put_price_override("anthropic.claude-opus-5", {}, "a1")  # no direction
    with pytest.raises(ValueError):
        admin._put_price_override("anthropic.claude-opus-5", {"input": -1}, "a1")
    with pytest.raises(ValueError):
        admin._put_price_override("anthropic.claude-opus-5", {"output": 2e6}, "a1")
    out = admin._put_price_override("anthropic.claude-opus-5", {"input": 4.0, "output": 20.0, "note": "EDP"}, "a1")
    row = fake.items[("PRICING#anthropic.claude-opus-5", "OVERRIDE")]
    assert row["_UNIT"]["S"] == "USD/1M-tokens" and row["scope"]["S"] == "ALL"
    assert row["rates"]["M"]["input"]["N"] == "4.0"
    assert out  # audited after-image returned
    # audit row written
    assert any(pk.startswith("AUDIT#") for (pk, _sk) in fake.items)


def test_alias_binding_validates_and_audits(monkeypatch):
    fake = FakeDdb()
    monkeypatch.setattr(admin, "ddb", fake)
    with pytest.raises(ValueError):
        admin._put_alias({"price_list_name": "Ministral 8B 3.0", "model_id": "NotAnId"}, "a1")
    with pytest.raises(ValueError):
        admin._put_alias({"price_list_name": "", "model_id": "mistral.ministral-3-8b-instruct"}, "a1")
    out = admin._put_alias(
        {"price_list_name": "Ministral 8B 3.0", "model_id": "mistral.ministral-3-8b-instruct"}, "a1")
    assert out["model_id"] == "mistral.ministral-3-8b-instruct"
    assert ("PRICING#_ALIAS", "Ministral 8B 3.0") in fake.items
    assert admin._delete_alias("Ministral 8B 3.0", "a1")["deleted"] is True
    assert ("PRICING#_ALIAS", "Ministral 8B 3.0") not in fake.items


def test_alias_routes_require_admin_group():
    """Req 11.3: pricing alias mutation is admin-gated like every mutation."""
    for route, params in [("POST /pricing/alias", {}),
                          ("DELETE /pricing/alias/{name}", {"name": "X"})]:
        event = {"routeKey": route, "pathParameters": params,
                 "requestContext": {"authorizer": {"jwt": {"claims": _claims("[user]")}}},
                 "body": "{}"}
        r = admin.handler(event, None)
        assert r["statusCode"] == 403, route


def test_counter_row_derives_pct_and_total():
    item = {
        "pk": {"S": "USE#abc#2026-07"}, "sk": {"S": "COUNTER"}, "w": {"S": "2026-07"},
        "used_usd": {"N": "4.5"}, "est_usd": {"N": "0.5"}, "hard_limit_usd": {"N": "5"},
    }
    row = admin._counter_row(item, "user")
    assert row["sub"] == "abc"
    assert row["total_usd"] == 5.0  # used + max(0, est)
    assert row["pct_of_limit"] == 100.0
    assert "pk" not in row and "sk" not in row  # internal keys stripped from API output


# ── GET /metrics: the two metrics published only with dimensions ────────────

class FakeCloudWatch:
    """Answers get_metric_data from a list of pages and keeps each call."""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get_metric_data(self, **kw):
        self.calls.append(kw)
        return self.pages[len(self.calls) - 1]


def _result(qid, label, points):
    import datetime
    return {
        "Id": qid, "Label": label, "StatusCode": "Complete",
        "Timestamps": [datetime.datetime.fromtimestamp(t, datetime.timezone.utc) for t, _ in points],
        "Values": [v for _, v in points],
    }


def _metrics_with(monkeypatch, pages, range_key="24h"):
    cw = FakeCloudWatch(pages)
    monkeypatch.setattr(admin, "_client", lambda name: cw)
    return admin._metrics(range_key), cw


def test_denies_and_degraded_checks_are_asked_by_dimension_not_by_value(monkeypatch):
    _out, cw = _metrics_with(monkeypatch, [{"MetricDataResults": []}])
    queries = cw.calls[0]["MetricDataQueries"]
    by_dimension = {q["Expression"]: q for q in queries if "Expression" in q}
    assert set(by_dimension) == {
        "SEARCH('{Metering,Mode} MetricName=\"DenyDecisions\"', 'Sum', 900)",
        "SEARCH('{Metering,Reason} MetricName=\"DegradedChecks\"', 'Sum', 900)",
    }
    # each series found is labelled with its own dimension value
    labels = {q["Expression"].split('"')[1]: q["Label"] for q in by_dimension.values()}
    assert labels == {
        "DenyDecisions": "${PROP('Dim.Mode')}",
        "DegradedChecks": "${PROP('Dim.Reason')}",
    }
    # the answers are told apart by the query's id, which no other query has
    assert {q["Id"]: q["Expression"].split('"')[1] for q in by_dimension.values()} == {
        "b0": "DenyDecisions", "b1": "DegradedChecks",
    }
    assert len({q["Id"] for q in queries}) == len(queries)
    # neither is also asked without dimensions (CloudWatch answers that with
    # nothing), and no query names a value: a reason added later is found too
    plain = [q["MetricStat"]["Metric"] for q in queries if "MetricStat" in q]
    assert not [m for m in plain if m["MetricName"] in ("DenyDecisions", "DegradedChecks")]
    for q in by_dimension.values():
        for value in ("ENFORCE", "OBSERVE", "jwt", "store", "estimate", "outer"):
            assert value not in q["Expression"] and value not in q["Label"]


def test_the_period_of_the_search_follows_the_range(monkeypatch):
    _out, cw = _metrics_with(monkeypatch, [{"MetricDataResults": []}], "7d")
    searches = [q for q in cw.calls[0]["MetricDataQueries"] if "Expression" in q]
    assert [q["Expression"].rsplit(", ", 1)[1] for q in searches] == ["3600)", "3600)"]
    assert [q["Period"] for q in searches] == [3600, 3600]


def test_denies_come_back_per_mode_and_degraded_checks_per_reason(monkeypatch):
    out, _cw = _metrics_with(monkeypatch, [{"MetricDataResults": [
        _result("m0", "spend_usd", [(1000, 0.5)]),
        _result("b0", "ENFORCE", [(1000, 2.0), (1900, 1.0)]),
        _result("b0", "OBSERVE", [(1000, 7.0)]),
        _result("b1", "store", [(1000, 3.0)]),
        _result("b1", "jwt", [(1900, 1.0)]),
        # a reason the interceptor gains later needs no change here
        _result("b1", "some_later_reason", [(1000, 1.0)]),
        # found by the search, with no datapoint in this range: left out
        _result("b1", "outer", []),
    ]}])
    assert out["breakdowns"]["denies"] == [
        {"mode": "ENFORCE", "points": [[1000, 2.0], [1900, 1.0]]},
        {"mode": "OBSERVE", "points": [[1000, 7.0]]},
    ]
    assert out["breakdowns"]["degraded_checks"] == [
        {"reason": "jwt", "points": [[1900, 1.0]]},
        {"reason": "some_later_reason", "points": [[1000, 1.0]]},
        {"reason": "store", "points": [[1000, 3.0]]},
    ]
    # the undimensioned series are as before, and the two are not among them
    assert out["series"] == {"spend_usd": [[1000, 0.5]]}


def test_a_metrics_answer_in_pages_is_read_to_the_end(monkeypatch):
    out, cw = _metrics_with(monkeypatch, [
        {"MetricDataResults": [
            _result("m0", "spend_usd", [(1000, 0.5)]),
            _result("b0", "ENFORCE", [(1000, 1.0)]),
        ], "NextToken": "page-2"},
        {"MetricDataResults": [
            _result("m0", "spend_usd", [(1900, 0.25)]),
            _result("b0", "ENFORCE", [(1900, 2.0)]),
            _result("b1", "store", [(1900, 5.0)]),
        ]},
    ])
    assert [c.get("NextToken") for c in cw.calls] == [None, "page-2"]
    assert cw.calls[0]["MetricDataQueries"] == cw.calls[1]["MetricDataQueries"]
    assert out["series"]["spend_usd"] == [[1000, 0.5], [1900, 0.25]]
    assert out["breakdowns"]["denies"] == [
        {"mode": "ENFORCE", "points": [[1000, 1.0], [1900, 2.0]]},
    ]
    assert out["breakdowns"]["degraded_checks"] == [{"reason": "store", "points": [[1900, 5.0]]}]


def test_a_series_whose_label_is_not_its_dimension_values_is_left_out(monkeypatch):
    # a label CloudWatch did not fill from the dimension names no mode or reason
    out, _cw = _metrics_with(monkeypatch, [{"MetricDataResults": [
        _result("b0", "ENFORCE|extra", [(1000, 9.0)]),
        _result("b0", "ENFORCE", [(1000, 1.0)]),
        _result("b1", "store|extra", [(1000, 9.0)]),
    ]}])
    assert out["breakdowns"] == {
        "denies": [{"mode": "ENFORCE", "points": [[1000, 1.0]]}],
        "degraded_checks": [],
    }
