# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Model refresher tests (gateway/refresher/index.py): the diff, the collapse
guard and the apply of the scheduled run in both modes: the models filter's
variable (base sample) and the row of the metering table (metering module),
where the run touches no function, version or alias. Offline: the probe and
the Lambda, DynamoDB, AgentCore and SNS clients are doubles."""

import importlib.util
import json
import pathlib
import sys
import types

import pytest

REFRESHER = pathlib.Path(__file__).resolve().parents[2] / "gateway" / "refresher"
REGION = "eu-central-1"
CC, RS, MS = "chat_completions", "responses", "messages"


def _load(name, filename):
    return _load_path(name, REFRESHER / filename)


def _load_path(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def matrix_of(cc=(), rs=(), ms=()):
    return {"region": REGION, CC: sorted(cc), RS: sorted(rs), MS: sorted(ms)}


# ── index.py: the scheduled run ──────────────────────────────────────────────

FUNCTION = "interceptor-fn"


class FakeLambda:
    """The models filter's configuration. Any call but the two the run makes
    is an AttributeError: it publishes no version and moves no alias."""

    def __init__(self, env):
        self.latest_env = dict(env)
        self.calls = []
        self.fail = {}

    def _call(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if name in self.fail:
            raise self.fail[name]

    def get_function_configuration(self, **kwargs):
        self._call("get_function_configuration", **kwargs)
        return {"Environment": {"Variables": dict(self.latest_env)}}

    def update_function_configuration(self, **kwargs):
        self._call("update_function_configuration", **kwargs)
        self.latest_env = dict(kwargs["Environment"]["Variables"])

    def names(self):
        return [name for name, _ in self.calls]


class FakeGateway:
    def __init__(self, targets=None):
        self.targets = [{"name": "bedrock", "targetId": "T1"}] if targets is None else targets
        self.updates = []
        self.fail = None

    def list_gateway_targets(self, **kwargs):
        return {"items": list(self.targets)}

    def update_gateway_target(self, **kwargs):
        if self.fail:
            raise self.fail
        self.updates.append(kwargs)


class FakeSNS:
    def __init__(self):
        self.published = []
        self.fail = None

    def publish(self, **kwargs):
        if self.fail:
            raise self.fail
        self.published.append(kwargs)


def _env(monkeypatch, ratio, topic):
    monkeypatch.setenv("GATEWAY_ID", "gw-1")
    monkeypatch.setenv("MANTLE_REGION", REGION)
    monkeypatch.setenv("SNS_TOPIC_ARN", topic)
    monkeypatch.delenv("INTERCEPTOR_ALIAS", raising=False)
    if ratio is None:
        monkeypatch.delenv("COLLAPSE_MIN_RATIO", raising=False)
    else:
        monkeypatch.setenv("COLLAPSE_MIN_RATIO", ratio)
    # index.py imports its sibling by bare name, as the Lambda package does.
    monkeypatch.setitem(sys.modules, "probe_core", _load("probe_core", "probe_core.py"))


class Run:
    """index.py loaded with doubles in the base sample's mode, and one probe
    result to hand it."""

    def __init__(self, monkeypatch, served, ratio=None, topic="arn:topic"):
        monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", FUNCTION)
        monkeypatch.delenv("CAPS_TABLE", raising=False)
        _env(monkeypatch, ratio, topic)
        self.mod = _load("model_refresher_index", "index.py")
        variables = {"OTHER": "kept"}
        if served is not None:
            variables["MODEL_CAPS"] = json.dumps(served)
        self.lam = FakeLambda(variables)
        self.gateway = FakeGateway()
        self.sns = FakeSNS()
        assert self.mod._ddb is None
        self.mod._lambda = self.lam
        self.mod._agc = self.gateway
        if topic:
            self.mod._sns = self.sns
        self.probe_calls = []

    def handle(self, matrix):
        def probe_matrix(region, log=None):
            self.probe_calls.append(region)
            if isinstance(matrix, Exception):
                raise matrix
            return matrix
        self.mod.probe_matrix = probe_matrix
        return self.mod.handler({}, types.SimpleNamespace())

    def written(self):
        """MODEL_CAPS of each update of the function, in order."""
        return [json.loads(kwargs["Environment"]["Variables"]["MODEL_CAPS"])
                for name, kwargs in self.lam.calls if name == "update_function_configuration"]


SERVED = {CC: ["a", "b", "c", "d"], RS: ["a", "b"], MS: ["claude"]}


def test_diff_names_what_each_lane_gains_and_loses(monkeypatch):
    mod = Run(monkeypatch, SERVED).mod
    new = {CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude", "claude-2"]}
    assert mod._diff(SERVED, new) == (
        "[chat_completions] 4->4: +new; -d\n"
        "[messages] 1->2: +claude-2")
    assert mod._diff(SERVED, dict(SERVED)) == ""
    assert mod._diff({}, {CC: ["a"]}) == "[chat_completions] 0->1: +a"
    # Order within a lane is not a change.
    assert mod._diff({CC: ["a", "b"]}, {CC: ["b", "a"]}) == ""


def test_guard_trips_below_half_of_a_populated_lane_only(monkeypatch):
    mod = Run(monkeypatch, SERVED).mod
    assert mod._collapse_tripped({CC: ["a", "b", "c", "d"]}, {CC: ["a", "b"]}) == (False, "")
    tripped, why = mod._collapse_tripped({CC: ["a", "b", "c", "d"]}, {CC: ["a"]})
    assert tripped and why == "[chat_completions] 4->1 (< 50% of previous)"
    # A lane that was empty cannot collapse; a lane emptied from one model does.
    assert mod._collapse_tripped({}, {CC: []}) == (False, "")
    assert mod._collapse_tripped({MS: ["claude"]}, {})[0] is True


def test_guard_ratio_comes_from_the_environment(monkeypatch):
    mod = Run(monkeypatch, SERVED, ratio="0.8").mod
    assert mod._collapse_tripped({CC: ["a", "b", "c", "d"]}, {CC: ["a", "b", "c"]})[0] is True
    assert mod._collapse_tripped({CC: ["a", "b", "c", "d", "e"]}, {CC: ["a", "b", "c", "d"]})[0] is False


def test_no_change_writes_nothing_and_refreshes_the_target(monkeypatch):
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "region": REGION, "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.lam.names() == ["get_function_configuration"]
    assert len(run.gateway.updates) == 1
    assert run.sns.published == []
    assert run.probe_calls == [REGION]


def test_a_change_is_written_to_latest_with_the_other_variables_kept(monkeypatch):
    run = Run(monkeypatch, SERVED)
    out = run.handle(matrix_of(cc=["a", "b", "c", "new"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True and out["diff"] == "[chat_completions] 4->4: +new; -d"
    assert out["caps"] == {CC: 4, RS: 2, MS: 1}
    assert run.lam.latest_env == {
        "OTHER": "kept",
        "MODEL_CAPS": json.dumps({CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude"]}),
    }
    assert run.lam.names() == ["get_function_configuration", "update_function_configuration"]
    assert run.gateway.updates == [{
        "gatewayIdentifier": "gw-1", "targetId": "T1", "name": "bedrock",
        "targetConfiguration": {"inference": {"connector": {"source": {"connectorId": "bedrock-mantle"}}}},
        "credentialProviderConfigurations": [{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
    }]
    [note] = run.sns.published
    assert note["TopicArn"] == "arn:topic"
    assert note["Subject"] == "model-refresher: model list updated"
    assert note["Message"] == f"Region {REGION}.\n\n[chat_completions] 4->4: +new; -d"



def test_a_failed_probe_run_applies_nothing_and_raises(monkeypatch):
    run = Run(monkeypatch, SERVED)
    with pytest.raises(RuntimeError):
        run.handle(RuntimeError("catalog 503"))
    assert run.lam.calls == [] and run.gateway.updates == []
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: PROBE FAILED"
    assert "catalog 503" in note["Message"]


def test_a_failed_target_refresh_is_reported_and_the_list_still_applies(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.fail = RuntimeError("throttled")
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": True, "resnapshot_failed": True,
                   "diff": "[chat_completions] 4->3: -d"}
    assert run.written() == [{CC: ["a", "b", "c"], RS: ["a", "b"], MS: ["claude"]}]
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: connector re-snapshot FAILED"
    assert "throttled" in note["Message"]


def test_a_failed_target_refresh_with_no_change_is_not_fatal(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.fail = RuntimeError("throttled")
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is False and run.sns.published == []


def test_a_missing_target_is_skipped(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.gateway.targets = [{"name": "other", "targetId": "T9"}]
    assert run.mod._resnapshot_connector() == "connector-target-not-found"
    assert run.gateway.updates == []


def test_a_failed_notification_does_not_fail_the_run(monkeypatch, capsys):
    run = Run(monkeypatch, SERVED)
    run.sns.fail = RuntimeError("topic gone")
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True
    assert "SNS publish failed: topic gone" in capsys.readouterr().out


def test_with_no_topic_the_run_has_no_sns_client_and_still_reports(monkeypatch, capsys):
    run = Run(monkeypatch, SERVED, topic="")
    assert run.mod._sns is None
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True
    logged = capsys.readouterr().out
    assert "model list updated" in logged and "SNS publish failed" not in logged


def test_the_base_sample_run_reads_and_writes_one_unqualified_function(monkeypatch):
    run = Run(monkeypatch, SERVED)
    run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert [kwargs["FunctionName"] for _, kwargs in run.lam.calls] == [FUNCTION, FUNCTION]
    assert all("Qualifier" not in kwargs for _, kwargs in run.lam.calls)
    assert run.lam.names() == ["get_function_configuration", "update_function_configuration"]


def test_exactly_one_store_is_configured(monkeypatch):
    _env(monkeypatch, None, "")
    monkeypatch.delenv("INTERCEPTOR_FUNCTION_NAME", raising=False)
    monkeypatch.delenv("CAPS_TABLE", raising=False)
    with pytest.raises(RuntimeError, match="exactly one"):
        _load("model_refresher_index", "index.py")
    monkeypatch.setenv("INTERCEPTOR_FUNCTION_NAME", FUNCTION)
    monkeypatch.setenv("CAPS_TABLE", "metering")
    with pytest.raises(RuntimeError, match="exactly one"):
        _load("model_refresher_index", "index.py")


# ── index.py: the scheduled run with the metering module (the row) ───────────

TABLE = "metering"
ROW = ("CONFIG#MODEL_CAPS", "CURRENT")
BUNDLED = {"_comment": "packaged", "region": REGION, **SERVED}


class Refused(Exception):
    """What botocore raises for a condition that does not hold."""
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    """The metering table as the refresher uses it: one consistent GetItem and
    one conditional PutItem of the row. It evaluates the two conditions the
    refresher sends and nothing else: another one is an error."""

    def __init__(self, item=None):
        self.items = {} if item is None else {ROW: item}
        self.calls = []
        self.fail = {}
        self.before_put = None

    def get_item(self, **kwargs):
        self.calls.append(("get_item", kwargs))
        if "get_item" in self.fail:
            raise self.fail["get_item"]
        key = (kwargs["Key"]["pk"]["S"], kwargs["Key"]["sk"]["S"])
        item = self.items.get(key)
        return {"Item": json.loads(json.dumps(item))} if item is not None else {}

    def _holds(self, current, kwargs):
        expr = kwargs["ConditionExpression"]
        names = kwargs.get("ExpressionAttributeNames")
        values = kwargs.get("ExpressionAttributeValues")
        if expr == "attribute_not_exists(pk)":
            assert names is None and values is None
            return current is None
        assert names == {"#h": "hold", "#r": "rev"}
        not_held = "(attribute_not_exists(#h) OR #h = :f)"
        assert values[":f"] == {"BOOL": False}
        if current is None:
            return False
        free = "hold" not in current or current["hold"] == values[":f"]
        if expr == f"#r = :r AND {not_held}":
            return current.get("rev") == values[":r"] and free
        if expr == f"attribute_not_exists(#r) AND {not_held}":
            assert set(values) == {":f"}
            return "rev" not in current and free
        raise AssertionError(f"a condition the refresher was not expected to send: {expr}")

    def put_item(self, **kwargs):
        if self.before_put:
            self.before_put(self)
        self.calls.append(("put_item", kwargs))
        if "put_item" in self.fail:
            raise self.fail["put_item"]
        assert kwargs["TableName"] == TABLE
        key = (kwargs["Item"]["pk"]["S"], kwargs["Item"]["sk"]["S"])
        if not self._holds(self.items.get(key), kwargs):
            raise Refused()
        self.items[key] = kwargs["Item"]

    def names(self):
        return [name for name, _ in self.calls]

    @property
    def row(self):
        return self.items.get(ROW)


def row_item(caps, rev=1, previous=None, **extra):
    item = {"pk": {"S": ROW[0]}, "sk": {"S": ROW[1]}, "rev": {"N": str(rev)},
            "updated_at": {"N": "1"}, **extra}
    if caps is not None:
        item["caps"] = {"S": caps if isinstance(caps, str) else json.dumps(caps)}
    if previous is not None:
        item["previous"] = {"S": json.dumps(previous)}
    return item


class RowRun(Run):
    """index.py in the metering module's mode: a table, and no Lambda client."""

    def __init__(self, monkeypatch, item=None, bundled=BUNDLED, ratio=None, topic="arn:topic"):
        monkeypatch.delenv("INTERCEPTOR_FUNCTION_NAME", raising=False)
        monkeypatch.setenv("CAPS_TABLE", TABLE)
        _env(monkeypatch, ratio, topic)
        self.mod = _load("model_refresher_index", "index.py")
        assert self.mod._lambda is None
        self.mod.BUNDLED_CAPS = bundled
        self.mod.time.time = lambda: 1_800_000_000
        self.table = FakeTable(item)
        self.gateway = FakeGateway()
        self.sns = FakeSNS()
        self.mod._ddb = self.table
        self.mod._agc = self.gateway
        if topic:
            self.mod._sns = self.sns
        self.probe_calls = []

    def caps(self):
        return json.loads(self.table.row["caps"]["S"])


NEW = {CC: ["a", "b", "c", "new"], RS: ["a", "b"], MS: ["claude"]}


def test_row_mode_has_no_lambda_client_at_all(monkeypatch):
    run = RowRun(monkeypatch)
    # No client of any service is built during a run, and none of Lambda exists.
    monkeypatch.setattr(run.mod.boto3, "client", lambda *a, **k: pytest.fail(f"client built during the run: {a}"))
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["changed"] is True
    assert run.mod._lambda is None
    assert not hasattr(run.mod, "_promote_to_alias") and not hasattr(run.mod, "INTERCEPTOR_ALIAS")


def test_an_absent_row_is_compared_against_the_packaged_file_and_written(monkeypatch):
    # Before: the diff base was empty, so the first run "added" every model
    # and the guard had nothing to protect.
    run = RowRun(monkeypatch)
    out = run.handle(matrix_of(cc=NEW[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": True, "region": REGION, "rev": 1,
                   "diff": "[chat_completions] 4->4: +new; -d", "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.table.names() == ["get_item", "put_item"]
    assert run.table.calls[0][1] == {
        "TableName": TABLE, "Key": {"pk": {"S": ROW[0]}, "sk": {"S": ROW[1]}}, "ConsistentRead": True}
    put = run.table.calls[1][1]
    assert put["ConditionExpression"] == "attribute_not_exists(pk)"
    assert "ExpressionAttributeNames" not in put and "ExpressionAttributeValues" not in put
    assert run.table.row == {
        "pk": {"S": ROW[0]}, "sk": {"S": ROW[1]},
        "caps": {"S": json.dumps(NEW)}, "rev": {"N": "1"},
        "updated_at": {"N": "1800000000"},
        # The first write keeps the packaged list, so `SET caps = previous` works.
        "previous": {"S": json.dumps(SERVED)},
    }
    assert len(run.gateway.updates) == 1
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: model list updated"
    assert note["Message"].startswith(
        f"Region {REGION}. Table metering, row CONFIG#MODEL_CAPS / CURRENT, rev 1.\n\n"
        "[chat_completions] 4->4: +new; -d")


def test_a_valid_row_is_the_diff_base_and_its_write_is_conditional_on_its_rev(monkeypatch):
    old = {CC: ["a", "b", "c", "row-only"], RS: ["a"], MS: ["claude"]}
    run = RowRun(monkeypatch, row_item(old, rev=7))
    # "d" is only in the packaged file: the row, not the file, is compared.
    out = run.handle(matrix_of(cc=["a", "b", "c", "new", "row-only"], rs=["a", "b"], ms=["claude"]))
    assert out["diff"] == "[chat_completions] 4->5: +new\n[responses] 1->2: +b" and out["rev"] == 8
    put = run.table.calls[1][1]
    assert put["ConditionExpression"] == "#r = :r AND (attribute_not_exists(#h) OR #h = :f)"
    assert put["ExpressionAttributeValues"] == {":r": {"N": "7"}, ":f": {"BOOL": False}}
    assert run.caps() == {CC: ["a", "b", "c", "new", "row-only"], RS: ["a", "b"], MS: ["claude"]}
    assert run.table.row["rev"] == {"N": "8"}
    assert json.loads(run.table.row["previous"]["S"]) == old


def test_no_change_against_the_row_writes_nothing_and_refreshes_the_target(monkeypatch):
    run = RowRun(monkeypatch, row_item(SERVED, rev=3))
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "region": REGION, "caps": {CC: 4, RS: 2, MS: 1}}
    assert run.table.names() == ["get_item"]
    assert len(run.gateway.updates) == 1 and run.sns.published == []


def test_no_change_against_the_packaged_file_writes_no_row(monkeypatch):
    run = RowRun(monkeypatch)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is False
    assert run.table.names() == ["get_item"] and run.table.row is None


def test_the_target_is_refreshed_before_the_row_is_written(monkeypatch):
    run = RowRun(monkeypatch)
    seen = []
    run.table.before_put = lambda table: seen.append(len(run.gateway.updates))
    run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert seen == [1] and len(run.gateway.updates) == 1


def client_error(code, message):
    """An error shaped as botocore raises it: the code is in `response`."""
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": message}}, "GetItem")


@pytest.mark.parametrize("error", [
    client_error("ResourceNotFoundException", "Requested resource not found"),
    client_error("AccessDeniedException", "not authorized to perform: dynamodb:GetItem"),
    client_error("ConditionalCheckFailedException", "not a read's error, and still not an absent row"),
    RuntimeError("timed out"),
], ids=["no table yet", "denied", "odd code", "timeout"])
def test_a_failed_read_ends_the_run_with_no_write_and_a_notification(monkeypatch, error):
    # The table not existing yet is one of these: Gateway deploys before Metering.
    run = RowRun(monkeypatch, row_item(SERVED))
    run.table.fail["get_item"] = error
    with pytest.raises(type(error)):
        run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert run.table.names() == ["get_item"]
    assert len(run.gateway.updates) == 1          # the target does not depend on the row
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: LIST READ FAILED — nothing written"
    assert str(error) in note["Message"] and "metering stack is not deployed yet" in note["Message"]


@pytest.mark.parametrize("hold", [{"BOOL": True}, {"S": "yes"}])
def test_a_held_row_is_never_written_and_every_run_says_so(monkeypatch, hold):
    held = row_item(SERVED, rev=2, hold=hold)
    run = RowRun(monkeypatch, held)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out == {"changed": False, "held": True, "diff": "[chat_completions] 4->4: +new; -d"}
    assert run.table.names() == ["get_item"] and run.table.row == held
    assert len(run.gateway.updates) == 1          # runs under hold too
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: list HELD by an operator — nothing written"
    assert "serves the row's list" in note["Message"]
    assert "Proposed diff (NOT applied):\n[chat_completions] 4->4: +new; -d" in note["Message"]
    # A run with nothing to propose still names the hold.
    again = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert again["held"] is True and again["diff"] == ""
    assert "This run proposes no change." in run.sns.published[-1]["Message"]
    assert len(run.sns.published) == 2


def test_a_held_row_without_caps_holds_the_packaged_file(monkeypatch):
    # The operator's "put the packaged list back and keep it".
    held = row_item(None, rev=4, hold={"BOOL": True}, previous=SERVED)
    run = RowRun(monkeypatch, held)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["held"] is True and out["diff"] == "[chat_completions] 4->4: +new; -d"
    assert run.table.row == held
    assert "serves the packaged file" in run.sns.published[0]["Message"]


def test_hold_false_is_not_a_hold(monkeypatch):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2, hold={"BOOL": False}))
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["changed"] is True and run.caps() == NEW and "hold" not in run.table.row


@pytest.mark.parametrize("caps", ["not json", "[]", json.dumps({CC: [], RS: [], MS: []}),
                                  json.dumps({CC: ["a"]}), json.dumps({CC: ["a", 3], RS: [], MS: []})])
def test_a_malformed_row_nobody_holds_is_replaced_even_with_no_change(monkeypatch, caps):
    run = RowRun(monkeypatch, row_item(caps, rev=5))
    # The diff base is the packaged file, and the probe agrees with it.
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is True and out["diff"] == "" and out["rev"] == 6
    assert run.caps() == SERVED
    assert json.loads(run.table.row["previous"]["S"]) == SERVED
    [note] = run.sns.published
    assert "held no valid list and was replaced" in note["Message"]


def test_a_malformed_row_that_is_held_stays(monkeypatch):
    held = row_item("not json", rev=5, hold={"BOOL": True})
    run = RowRun(monkeypatch, held)
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["held"] is True and run.table.row == held


def test_a_row_without_rev_is_written_only_while_it_still_has_none(monkeypatch):
    item = row_item(SERVED)
    del item["rev"]
    run = RowRun(monkeypatch, item)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    put = run.table.calls[1][1]
    assert put["ConditionExpression"] == "attribute_not_exists(#r) AND (attribute_not_exists(#h) OR #h = :f)"
    assert put["ExpressionAttributeValues"] == {":f": {"BOOL": False}}
    assert out["rev"] == 1 and run.caps() == NEW


@pytest.mark.parametrize("meanwhile", [
    lambda table: table.items.__setitem__(ROW, row_item({CC: ["operator"], RS: [], MS: []}, rev=3)),
    lambda table: table.items[ROW].__setitem__("hold", {"BOOL": True}),
    lambda table: table.items.pop(ROW),
])
def test_a_row_changed_between_read_and_write_refuses_the_write(monkeypatch, meanwhile):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2))
    run.table.before_put = meanwhile
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out == {"changed": False, "write_refused": True,
                   "diff": "[chat_completions] 4->4: +new; -d"}
    after = run.table.row
    assert after is None or json.loads(after["caps"]["S"]) != NEW
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: the list changed during the run — nothing written"


def test_a_row_created_between_read_and_write_refuses_the_first_write(monkeypatch):
    run = RowRun(monkeypatch)
    theirs = row_item({CC: ["operator"], RS: [], MS: []}, hold={"BOOL": True})
    run.table.before_put = lambda table: table.items.__setitem__(ROW, theirs)
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["write_refused"] is True and run.table.row == theirs


def test_a_failed_write_leaves_the_row_notifies_and_raises(monkeypatch):
    before = row_item(SERVED, rev=2)
    run = RowRun(monkeypatch, before)
    run.table.fail["put_item"] = RuntimeError("ProvisionedThroughputExceededException")
    with pytest.raises(RuntimeError):
        run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert run.table.row == before
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: LIST WRITE FAILED — nothing written"
    assert "still serves the row's list" in note["Message"]


def test_the_guard_compares_against_the_packaged_file_when_the_row_is_absent(monkeypatch):
    run = RowRun(monkeypatch)
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out == {"changed": False, "guard_tripped": True,
                   "reason": "[chat_completions] 4->1 (< 50% of previous)"}
    assert run.table.names() == ["get_item"]
    [note] = run.sns.published
    assert "COLLAPSE GUARD TRIPPED" in note["Subject"] and "the packaged file" in note["Message"]
    assert "delete the row" not in note["Message"]
    # The way out when the probe is right and the packaged file is not.
    assert "probe-model-capabilities.py" in note["Message"]


def test_the_guard_compares_against_the_row_and_not_the_packaged_file(monkeypatch):
    # Against the packaged file (4 chat models) three would pass; against the
    # row (8) it is a collapse.
    wide = {CC: [f"w{i}" for i in range(8)], RS: SERVED[RS], MS: SERVED[MS]}
    run = RowRun(monkeypatch, row_item(wide, rev=2))
    out = run.handle(matrix_of(cc=["a", "b", "c"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["guard_tripped"] is True and out["reason"] == "[chat_completions] 8->3 (< 50% of previous)"
    assert run.table.names() == ["get_item"]
    # And the other way: a row narrower than the packaged file is the base.
    narrow = {CC: ["a", "b"], RS: [], MS: []}
    run = RowRun(monkeypatch, row_item(narrow, rev=2))
    out = run.handle(matrix_of(cc=["a"]))
    assert out["changed"] is True and run.caps() == {CC: ["a"], RS: [], MS: []}


def test_a_released_row_without_caps_is_left_alone_when_the_probe_agrees(monkeypatch):
    # After "put the packaged list back" and then "release": not malformed,
    # so with no diff there is nothing to write.
    released = row_item(None, rev=4, previous=SERVED)
    run = RowRun(monkeypatch, dict(released))
    out = run.handle(matrix_of(cc=SERVED[CC], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["changed"] is False
    assert run.table.names() == ["get_item"] and run.table.row == released and run.sns.published == []
    # With a diff it is written, on the condition of its rev.
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["rev"] == 5 and run.caps() == NEW


def test_a_failed_target_refresh_is_named_in_what_a_held_run_publishes(monkeypatch):
    run = RowRun(monkeypatch, row_item(SERVED, rev=2, hold={"BOOL": True}))
    run.gateway.fail = RuntimeError("throttled")
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out["held"] is True
    [note] = run.sns.published
    assert "re-snapshot of this run FAILED" in note["Message"] and "throttled" in note["Message"]


def test_a_guard_trip_against_a_row_says_how_to_drop_a_leftover_row(monkeypatch):
    stale = {CC: ["o1", "o2", "o3", "o4"], RS: [], MS: []}
    run = RowRun(monkeypatch, row_item(stale, rev=9))
    # The guard counts: a row left from an earlier period that lists more
    # than twice what the Region answers now trips it.
    out = run.handle(matrix_of(cc=["a"], rs=SERVED[RS], ms=SERVED[MS]))
    assert out["guard_tripped"] is True and run.table.names() == ["get_item"]
    assert json.loads(run.table.row["caps"]["S"]) == stale
    [note] = run.sns.published
    assert "the row's list" in note["Message"] and "delete the row" in note["Message"]


def test_a_list_the_rule_would_not_serve_is_never_written(monkeypatch):
    # No chat model: possible only where the guard has no populated chat lane
    # to protect (a package without the file).
    run = RowRun(monkeypatch, bundled={})
    out = run.handle(matrix_of(ms=["claude"]))
    assert out == {"changed": False, "refused": True, "diff": "[messages] 0->1: +claude"}
    assert run.table.names() == ["get_item"] and run.table.row is None
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: probe result is not a servable list — nothing written"


def test_a_failed_target_refresh_is_reported_and_the_row_still_written(monkeypatch):
    run = RowRun(monkeypatch)
    run.gateway.fail = RuntimeError("throttled")
    out = run.handle(matrix_of(cc=NEW[CC], rs=NEW[RS], ms=NEW[MS]))
    assert out == {"changed": True, "resnapshot_failed": True, "rev": 1,
                   "diff": "[chat_completions] 4->4: +new; -d"}
    assert run.caps() == NEW
    [note] = run.sns.published
    assert note["Subject"] == "model-refresher: connector re-snapshot FAILED" and "throttled" in note["Message"]


def test_the_package_in_the_source_tree_finds_the_repository_file(monkeypatch):
    monkeypatch.delenv("INTERCEPTOR_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("CAPS_TABLE", TABLE)
    _env(monkeypatch, None, "")
    mod = _load("model_refresher_index", "index.py")
    config = json.loads((REFRESHER.parents[1] / "config" / "model-capabilities.json").read_text())
    assert mod.BUNDLED_CAPS == config and config[CC]
