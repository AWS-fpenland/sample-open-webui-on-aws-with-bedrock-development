# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Model refresher (gateway/refresher/index.py): what a run publishes and
returns when its connector re-snapshot fails or finds no target, and how it
finds the target. Offline: the probe and the Lambda, AgentCore and SNS clients
are doubles."""

import importlib.util
import json
import pathlib
import sys
import types

import pytest

INDEX = pathlib.Path(__file__).resolve().parents[2] / "gateway" / "refresher" / "index.py"
REGION = "eu-central-1"
CC, RS, MS = "chat_completions", "responses", "messages"
SERVED = {CC: ["a", "b", "c", "d"], RS: ["a", "b"], MS: ["claude"]}
UNCHANGED_SUBJECT = "model-refresher: connector re-snapshot FAILED; the list is unchanged"
NOT_FOUND = "connector target 'bedrock' not found on gateway gw-1"


class FakeLambda:
    def __init__(self, served):
        self.env = {"OTHER": "kept", "MODEL_CAPS": json.dumps(served)}
        self.written = []

    def get_function_configuration(self, **kwargs):
        return {"Environment": {"Variables": dict(self.env)}}

    def update_function_configuration(self, **kwargs):
        self.env = dict(kwargs["Environment"]["Variables"])
        self.written.append(json.loads(self.env["MODEL_CAPS"]))

    def get_waiter(self, name):
        raise RuntimeError("not authorized to publish")


class FakeGateway:
    def __init__(self):
        self.targets = [{"name": "bedrock", "targetId": "T1"}]
        self.updates = []
        self.fail = None
        self.fail_list = None
        self.page_size = 50
        self.lists = []
        self.repeat_token = None

    def list_gateway_targets(self, **kwargs):
        self.lists.append(kwargs)
        # A listing that does not end fails here, not by filling the memory.
        assert len(self.lists) <= 20, "list_gateway_targets called without end"
        if self.fail_list:
            raise self.fail_list
        if self.repeat_token:
            return {"items": [], "nextToken": self.repeat_token}
        start = int(kwargs.get("nextToken") or 0)
        page = {"items": [t for t in self.targets[start:start + self.page_size] if t]}
        if start + self.page_size < len(self.targets):
            page["nextToken"] = str(start + self.page_size)
        return page

    def update_gateway_target(self, **kwargs):
        if self.fail:
            raise self.fail
        self.updates.append(kwargs)


class FakeSNS:
    def __init__(self):
        self.published = []

    def publish(self, **kwargs):
        self.published.append(kwargs)


class Run:
    """index.py loaded with doubles, the gateway invoking the function
    unqualified, and one probe result to hand it."""

    def __init__(self, monkeypatch, alias=""):
        monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", "interceptor-fn")
        monkeypatch.setenv("INTERCEPTOR_ALIAS", alias)
        monkeypatch.setenv("GATEWAY_ID", "gw-1")
        monkeypatch.setenv("MANTLE_REGION", REGION)
        monkeypatch.setenv("SNS_TOPIC_ARN", "arn:topic")
        monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
        for name in ("COLLAPSE_MIN_RATIO", "CONNECTOR_TARGET_NAME"):
            monkeypatch.delenv(name, raising=False)
        # index.py imports its sibling by bare name; the probe is not under test.
        probe = types.ModuleType("probe_core")
        probe.CAPS_COMMENT, probe.probe_matrix = "", None
        monkeypatch.setitem(sys.modules, "probe_core", probe)
        spec = importlib.util.spec_from_file_location("model_refresher_resnapshot", INDEX)
        self.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.mod)
        self.lam, self.gateway, self.sns = FakeLambda(SERVED), FakeGateway(), FakeSNS()
        self.mod._lambda, self.mod._agc, self.mod._sns = self.lam, self.gateway, self.sns

    def handle(self, cc=SERVED[CC]):
        self.mod.probe_matrix = lambda region, log=None: {
            "region": REGION, CC: sorted(cc), RS: SERVED[RS], MS: SERVED[MS]}
        return self.mod.handler({}, types.SimpleNamespace())


def _fail_refresh(run):
    run.gateway.fail = RuntimeError("throttled")
    return "throttled"


def _lose_target(run):
    run.gateway.targets = [{"name": "other", "targetId": "T9"}]
    return NOT_FOUND


FAILURES = pytest.mark.parametrize("fail", [_fail_refresh, _lose_target], ids=["call failed", "target not found"])


def _assert_unchanged_failure_note(run, error):
    """One notification, which says what failed, that nothing changed and
    what to check."""
    [note] = run.sns.published
    assert note["Subject"] == UNCHANGED_SUBJECT and len(note["Subject"]) <= 100
    assert f"Error: {error}" in note["Message"]
    assert "MODEL_CAPS unchanged." in note["Message"]
    assert "What to check: that gateway gw-1 has a target named 'bedrock'" in note["Message"]
    assert "bedrock-agentcore:ListGatewayTargets and UpdateGatewayTarget" in note["Message"]


def test_no_change_and_a_good_target_refresh_publishes_nothing(monkeypatch):
    run = Run(monkeypatch)
    out = run.handle()
    assert out == {"changed": False, "region": REGION, "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.sns.published == [] and run.lam.written == []
    [update] = run.gateway.updates
    assert (update["gatewayIdentifier"], update["targetId"], update["name"]) == ("gw-1", "T1", "bedrock")


def test_a_changed_list_and_a_good_target_refresh_publishes_the_diff(monkeypatch):
    run = Run(monkeypatch)
    out = run.handle(cc=["a", "b", "c"])
    assert out["changed"] is True and "resnapshot_failed" not in out
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: model list updated"


@FAILURES
def test_a_run_the_guard_refuses_does_not_reach_the_target(monkeypatch, fail):
    run = Run(monkeypatch)
    fail(run)
    out = run.handle(cc=["a"])
    assert out["guard_tripped"] is True and "resnapshot_failed" not in out
    assert run.gateway.lists == [] and run.lam.written == []
    [note] = run.sns.published
    assert "COLLAPSE GUARD TRIPPED" in note["Subject"]


@FAILURES
def test_a_failed_target_refresh_is_returned_when_the_alias_promote_fails_too(monkeypatch, fail):
    run = Run(monkeypatch, alias="live")
    error = fail(run)
    out = run.handle(cc=["a", "b", "c"])
    assert out == {"changed": True, "alias_promote_failed": True, "resnapshot_failed": True,
                   "diff": "[chat_completions] 4->3: -d"}
    first, second = run.sns.published
    assert first["Subject"] == "model-refresher: connector re-snapshot FAILED" and error in first["Message"]
    assert "ALIAS PROMOTE FAILED" in second["Subject"]


@FAILURES
def test_a_failed_target_refresh_with_no_change_is_not_fatal_and_notifies_once(monkeypatch, fail):
    # Before: only logged, so a re-snapshot that failed on every run was seen by nobody.
    run = Run(monkeypatch)
    error = fail(run)
    out = run.handle()
    assert out == {"changed": False, "resnapshot_failed": True, "region": REGION,
                   "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.lam.written == [] and run.gateway.updates == []
    _assert_unchanged_failure_note(run, error)


@FAILURES
def test_a_failed_target_refresh_is_reported_and_the_list_still_applies(monkeypatch, fail):
    # Before: with no target of that name the run published "model list updated".
    run = Run(monkeypatch)
    error = fail(run)
    out = run.handle(cc=["a", "b", "c"])
    assert out == {"changed": True, "resnapshot_failed": True, "diff": "[chat_completions] 4->3: -d"}
    assert run.lam.written == [{CC: ["a", "b", "c"], RS: ["a", "b"], MS: ["claude"]}]
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: connector re-snapshot FAILED"
    assert f"Error: {error}" in note["Message"] and "Diff:\n[chat_completions] 4->3: -d" in note["Message"]


def test_a_missing_target_raises(monkeypatch):
    run = Run(monkeypatch)
    _lose_target(run)
    with pytest.raises(run.mod.TargetNotFound, match=NOT_FOUND):
        run.mod._resnapshot_connector()
    assert run.gateway.updates == []


def test_the_target_is_found_on_a_later_page_of_the_gateways_targets(monkeypatch):
    # Before: only the first page was read.
    run = Run(monkeypatch)
    run.gateway.targets = [{"name": f"other-{i}", "targetId": f"O{i}"} for i in range(3)] + [
        {"name": "bedrock", "targetId": "T1"}, {"name": "after", "targetId": "O9"}]
    run.gateway.page_size = 2
    out = run.handle()
    assert "resnapshot_failed" not in out and run.sns.published == []
    assert [u["targetId"] for u in run.gateway.updates] == ["T1"]
    # It stops at the page that has it.
    assert [k.get("nextToken") for k in run.gateway.lists] == [None, "2"]
    assert all(k["gatewayIdentifier"] == "gw-1" for k in run.gateway.lists)


def test_a_target_on_no_page_is_not_found_after_every_page(monkeypatch):
    run = Run(monkeypatch)
    run.gateway.targets = [{"name": f"other-{i}", "targetId": f"O{i}"} for i in range(5)]
    run.gateway.page_size = 2
    out = run.handle()
    assert out["resnapshot_failed"] is True and run.gateway.updates == []
    assert [k.get("nextToken") for k in run.gateway.lists] == [None, "2", "4"]
    _assert_unchanged_failure_note(run, NOT_FOUND)


def test_an_empty_page_with_a_token_does_not_end_the_listing(monkeypatch):
    run = Run(monkeypatch)
    run.gateway.targets = [None, {"name": "bedrock", "targetId": "T1"}]
    run.gateway.page_size = 1
    out = run.handle()
    assert "resnapshot_failed" not in out and [u["targetId"] for u in run.gateway.updates] == ["T1"]


def test_a_token_given_twice_ends_the_listing_as_not_found(monkeypatch):
    run = Run(monkeypatch)
    run.gateway.repeat_token = "again"
    out = run.handle()
    assert out["resnapshot_failed"] is True
    assert [k.get("nextToken") for k in run.gateway.lists] == [None, "again"]
    _assert_unchanged_failure_note(run, NOT_FOUND)


def test_a_failed_listing_of_the_targets_is_a_failed_refresh(monkeypatch, capsys):
    run = Run(monkeypatch)
    run.gateway.fail_list = RuntimeError("AccessDeniedException")
    out = run.handle()
    assert out["resnapshot_failed"] is True and run.gateway.updates == []
    _assert_unchanged_failure_note(run, "AccessDeniedException")
    assert "connector re-snapshot failed (non-fatal): AccessDeniedException" in capsys.readouterr().out
