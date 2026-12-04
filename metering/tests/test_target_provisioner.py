# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The gateway target provisioner against a stubbed control client (no AWS).

The stub keeps the gateway's targets and records every call, so a test reads
both what the handler answered and what it did to the gateway on the way.
"""

import importlib.util
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
GW = "gw-abc123"
MANTLE = "bedrock-mantle"


def _load():
    spec = importlib.util.spec_from_file_location(
        "target_provisioner", HERE.parent.parent / "gateway" / "provisioner" / "index.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["target_provisioner"] = mod
    spec.loader.exec_module(mod)
    return mod


prov = _load()


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class _Exceptions:
    ResourceNotFoundException = NotFound
    ConflictException = Conflict


class Control:
    """bedrock-agentcore-control, as far as the provisioner uses it.

    `settle` says what a target that is CREATING becomes, and after how many
    reads; a DELETING target is gone after `delete_reads` reads.
    """

    exceptions = _Exceptions

    def __init__(self, page_size=2):
        self.targets = {}  # (gateway, target id) -> target
        self.calls = []
        self.page_size = page_size
        self.settle = ("READY", 1)
        self.delete_reads = 1
        self.create_conflicts = False
        self.lose_create_answer = False
        self.delete_conflicts = False
        self.vanish_after_list = set()  # target ids deleted between a list and the get
        self._n = 0
        self.mutations = []  # the order targets were made and removed in

    # -- helpers for tests ------------------------------------------------
    def put(self, name, connector=MANTLE, status="READY", gateway=GW,
            providers=("GATEWAY_IAM_ROLE",), reasons=(), configuration=None):
        self._n += 1
        target_id = f"T{self._n:03d}"
        self.targets[(gateway, target_id)] = {
            "targetId": target_id, "name": name, "status": status, "reads": 0,
            "statusReasons": list(reasons),
            "targetConfiguration": configuration or {
                "inference": {"connector": {"source": {"connectorId": connector}}}},
        }
        if providers is not None:
            self.targets[(gateway, target_id)]["credentialProviderConfigurations"] = [
                {"credentialProviderType": p} for p in providers]
        return target_id

    def names(self, gateway=GW):
        return sorted(t["name"] for (g, _), t in self.targets.items() if g == gateway)

    def called(self, op):
        return [c for c in self.calls if c[0] == op]

    # -- the API ----------------------------------------------------------
    def list_gateway_targets(self, gatewayIdentifier, nextToken=None, **kwargs):
        self.calls.append(("list", gatewayIdentifier, nextToken))
        assert not kwargs, kwargs
        items = [{"targetId": t["targetId"], "name": t["name"], "status": t["status"]}
                 for (g, _), t in sorted(self.targets.items()) if g == gatewayIdentifier]
        start = int(nextToken or 0)
        page = {"items": items[start:start + self.page_size]}
        if start + self.page_size < len(items):
            page["nextToken"] = str(start + self.page_size)
        return page

    def get_gateway_target(self, gatewayIdentifier, targetId):
        self.calls.append(("get", gatewayIdentifier, targetId))
        if targetId in self.vanish_after_list:
            self.targets.pop((gatewayIdentifier, targetId), None)
        target = self.targets.get((gatewayIdentifier, targetId))
        if target is None:
            raise NotFound(targetId)
        target["reads"] += 1
        in_progress = ("CREATING", "UPDATING", "SYNCHRONIZING")
        if target["status"] in in_progress and target["reads"] > self.settle[1]:
            target["status"] = self.settle[0]
            if self.settle[0] != "READY":
                target["statusReasons"] = ["the connector refused"]
        if target["status"] == "DELETING" and target["reads"] > self.delete_reads:
            del self.targets[(gatewayIdentifier, targetId)]
            self.mutations.append(("gone", targetId))
            raise NotFound(targetId)
        return {k: v for k, v in target.items() if k != "reads"}

    def create_gateway_target(self, gatewayIdentifier, name, targetConfiguration,
                              credentialProviderConfigurations):
        self.calls.append(("create", gatewayIdentifier, name))
        connector = targetConfiguration["inference"]["connector"]["source"]["connectorId"]
        providers = [c["credentialProviderType"] for c in credentialProviderConfigurations]
        if self.create_conflicts:
            # Another writer took the name after the provisioner's list.
            self.put(name, connector=connector, status="CREATING", gateway=gatewayIdentifier)
            raise Conflict(name)
        if name in self.names(gatewayIdentifier):
            raise Conflict(name)
        target_id = self.put(name, connector=connector, status="CREATING",
                             gateway=gatewayIdentifier, providers=providers)
        self.mutations.append(("created", target_id))
        if self.lose_create_answer:
            raise TimeoutError("the answer was lost")
        return {"targetId": target_id, "status": "CREATING"}

    def delete_gateway_target(self, gatewayIdentifier, targetId):
        self.calls.append(("delete", gatewayIdentifier, targetId))
        target = self.targets.get((gatewayIdentifier, targetId))
        if target is None:
            raise NotFound(targetId)
        if self.delete_conflicts:
            raise Conflict(targetId)
        target["status"], target["reads"] = "DELETING", 0
        self.mutations.append(("delete", targetId))
        return {"targetId": targetId, "status": "DELETING"}


class Clock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Context:
    def __init__(self, seconds=360):
        self.seconds = seconds

    def get_remaining_time_in_millis(self):
        return self.seconds * 1000


@pytest.fixture
def control(monkeypatch):
    fake = Control()
    monkeypatch.setattr(prov, "control", fake)
    return fake


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(prov.time, "monotonic", fake.monotonic)
    monkeypatch.setattr(prov.time, "sleep", fake.sleep)
    return fake


def _props(name="bedrock", connector=MANTLE, gateway=GW, **extra):
    return {"ServiceToken": "arn:aws:lambda:us-east-1:111111111111:function:framework",
            "GatewayIdentifier": gateway, "TargetName": name, "ConnectorId": connector, **extra}


def _event(request_type, props=None, old=None, physical_id=None):
    event = {"RequestType": request_type, "ResourceProperties": props or _props()}
    if old is not None:
        event["OldResourceProperties"] = old
    if physical_id is not None:
        event["PhysicalResourceId"] = physical_id
    return event


# ── Create ──────────────────────────────────────────────────────────────────

def test_create_makes_the_target_and_answers_when_it_is_ready(control, clock):
    control.settle = ("READY", 2)

    result = prov.handler(_event("Create"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T001",
                      "Data": {"TargetId": "T001", "TargetName": "bedrock"}}
    target = control.targets[(GW, "T001")]
    assert target["status"] == "READY"
    assert target["targetConfiguration"] == {
        "inference": {"connector": {"source": {"connectorId": MANTLE}}}}
    assert target["credentialProviderConfigurations"] == [
        {"credentialProviderType": "GATEWAY_IAM_ROLE"}]
    assert clock.slept == [prov.POLL_SECONDS] * 2


def test_create_applies_the_defaults_for_name_and_connector(control, clock):
    result = prov.handler(
        _event("Create", props={"GatewayIdentifier": GW}), Context())

    assert result["Data"] == {"TargetId": "T001", "TargetName": "bedrock"}
    connector = control.targets[(GW, "T001")]["targetConfiguration"]["inference"]["connector"]
    assert connector == {"source": {"connectorId": MANTLE}}


def test_create_without_a_gateway_fails_before_any_call(control, clock):
    with pytest.raises(KeyError):
        prov.handler(_event("Create", props={"TargetName": "bedrock"}), Context())
    assert control.calls == []


def test_create_after_a_lost_answer_adopts_the_target_it_made(control, clock):
    """The first attempt's create reached the service and its answer did not
    come back; the second attempt must end with one target, not two and not a
    name conflict."""
    control.lose_create_answer = True
    with pytest.raises(TimeoutError):
        prov.handler(_event("Create"), Context())
    control.lose_create_answer = False

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.names() == ["bedrock"]
    assert len(control.called("create")) == 1
    assert control.targets[(GW, "T001")]["status"] == "READY"


def test_create_adopts_a_ready_target_without_waiting(control, clock):
    control.put("other")
    control.put("another")
    wanted = control.put("bedrock")  # on the second page of the list

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{wanted}"
    assert control.called("create") == []
    assert [c[2] for c in control.called("list")] == [None, "2"]
    assert clock.slept == []


def test_create_leaves_a_target_of_that_name_with_another_connector(control, clock):
    control.put("bedrock", connector="some-other-connector")

    with pytest.raises(RuntimeError, match="another configuration") as raised:
        prov.handler(_event("Create"), Context())

    # The error names the target and what it holds, for the operator to compare.
    assert "(T001)" in str(raised.value) and "'some-other-connector'" in str(raised.value)
    assert control.called("create") == [] and control.called("delete") == []


FOREIGN = {
    "another credential provider": {"providers": ("OAUTH",)},
    "a second credential provider": {"providers": ("GATEWAY_IAM_ROLE", "OAUTH")},
    "no credential provider": {"providers": ()},
    "no credential list at all": {"providers": None},
    "an MCP target": {"configuration": {"mcp": {"lambda": {"lambdaArn": "arn"}}}},
    "an inference target with a provider, not a connector": {
        "configuration": {"inference": {"provider": {"endpoint": "https://example.com"}}}},
    "an inference target with an empty connector": {
        "configuration": {"inference": {"connector": {}}}},
    "no configuration at all": {"configuration": {"http": None}},
}


@pytest.mark.parametrize("what", sorted(FOREIGN))
def test_create_leaves_a_target_of_that_name_that_is_not_the_one_asked_for(control, clock, what):
    control.put("bedrock", **FOREIGN[what])

    with pytest.raises(RuntimeError, match="another configuration"):
        prov.handler(_event("Create"), Context())

    assert control.called("create") == [] and control.called("delete") == []
    assert control.targets[(GW, "T001")]["status"] == "READY"


def test_create_makes_the_target_when_the_one_listed_is_gone_at_the_read(control, clock):
    gone = control.put("bedrock")
    control.vanish_after_list.add(gone)

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.names() == ["bedrock"]


@pytest.mark.parametrize("status", ["CREATING", "UPDATING", "SYNCHRONIZING"])
def test_create_waits_for_a_found_target_that_is_on_its_way(control, clock, status):
    found = control.put("bedrock", status=status)
    control.settle = ("READY", 3)

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{found}"
    assert control.called("create") == []
    assert clock.slept == [prov.POLL_SECONDS] * 2  # the find's own read is the first


def test_create_replaces_a_failed_target_of_that_name(control, clock):
    failed = control.put("bedrock", status="FAILED", reasons=["first try failed"])

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert (GW, failed) not in control.targets
    assert control.mutations == [("delete", failed), ("gone", failed), ("created", "T002")]


def test_create_waits_for_a_deleting_target_of_that_name_then_creates(control, clock):
    leaving = control.put("bedrock", status="DELETING")
    control.delete_reads = 3

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.called("delete") == []
    assert control.mutations == [("gone", leaving), ("created", "T002")]


def test_create_adopts_when_the_name_is_taken_between_list_and_create(control, clock):
    control.create_conflicts = True

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.names() == ["bedrock"]
    assert control.targets[(GW, "T001")]["status"] == "READY"


def _taken_by(control, **target):
    """The create finds the name taken by a target the list did not show."""
    def create(**kwargs):
        control.calls.append(("create", kwargs["gatewayIdentifier"], kwargs["name"]))
        if "bedrock" not in control.names():
            control.put("bedrock", **target)
        raise Conflict("bedrock")
    control.create_gateway_target = create


def test_create_conflict_with_a_foreign_target_names_it_and_leaves_it(control, clock):
    _taken_by(control, connector="some-other-connector")

    with pytest.raises(RuntimeError, match=r"\(T001\) with another configuration"):
        prov.handler(_event("Create"), Context())

    assert control.called("delete") == []
    assert control.targets[(GW, "T001")]["status"] == "READY"


@pytest.mark.parametrize("status", ["UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL"])
def test_create_conflict_adopts_by_the_same_rules_as_a_target_found_first(control, clock, status):
    _taken_by(control, status=status)

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"
    assert control.called("delete") == []


def test_create_conflict_with_nothing_under_the_name_is_raised(control, clock):
    """A conflict that is not about the name (or a target already gone again)
    is the service's answer, passed on."""
    def create(**kwargs):
        raise Conflict("bedrock")
    control.create_gateway_target = create

    with pytest.raises(Conflict):
        prov.handler(_event("Create"), Context())


def test_create_conflict_with_a_failed_target_removes_it_and_is_raised(control, clock):
    """The failed target gives way as one found first does; this attempt does
    not create a second time, the next one finds the name free."""
    _taken_by(control, status="FAILED")

    with pytest.raises(Conflict):
        prov.handler(_event("Create"), Context())

    assert control.targets == {}
    assert len(control.called("create")) == 1


def test_create_fails_with_the_reason_and_removes_the_target_it_made_when_it_fails(control, clock):
    """Nothing was told of the failed target's id, so nothing else would
    remove it; the name is free for the next attempt."""
    control.settle = ("FAILED", 1)

    with pytest.raises(RuntimeError, match="T001 reached status FAILED, not READY: "
                                           "the connector refused"):
        prov.handler(_event("Create"), Context())

    assert control.targets == {}
    assert control.mutations == [("created", "T001"), ("delete", "T001"), ("gone", "T001")]


def test_create_reports_the_failed_create_when_its_target_cannot_be_removed(control, clock, capsys):
    control.settle = ("FAILED", 1)
    control.delete_conflicts = True

    with pytest.raises(RuntimeError, match="reached status FAILED"):
        prov.handler(_event("Create"), Context())

    assert "failed target T001 was not removed: Conflict" in capsys.readouterr().out


def test_create_says_so_when_a_failed_target_gives_no_reason(control, clock, capsys):
    failed = control.put("bedrock", status="FAILED")
    del control.targets[(GW, failed)]["statusReasons"]

    prov.handler(_event("Create"), Context())

    assert f"target {failed} is FAILED (no reason given); replacing it" in capsys.readouterr().out


def test_a_created_target_that_ends_in_another_status_is_an_error_and_is_left(control, clock):
    control.settle = ("UPDATE_UNSUCCESSFUL", 1)

    with pytest.raises(RuntimeError, match="reached status UPDATE_UNSUCCESSFUL, not READY"):
        prov.handler(_event("Create"), Context())

    assert control.called("delete") == []


def test_a_created_target_that_is_deleted_while_awaited_is_an_error(control, clock):
    real_get = control.get_gateway_target

    def get(gatewayIdentifier, targetId):
        if control.called("create"):
            control.targets.pop((gatewayIdentifier, targetId), None)
        return real_get(gatewayIdentifier=gatewayIdentifier, targetId=targetId)

    control.get_gateway_target = get
    with pytest.raises(RuntimeError, match="T001 was deleted while it was awaited"):
        prov.handler(_event("Create"), Context())


@pytest.mark.parametrize("status", ["UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL"])
def test_create_adopts_as_it_is_a_target_whose_later_change_failed(control, clock, status, capsys):
    """The target exists with the configuration asked for; a refresh of it
    that failed afterwards is not the provisioner's to undo by deleting it."""
    found = control.put("bedrock", status=status, reasons=["sync failed"])

    result = prov.handler(_event("Create"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{found}"
    assert control.called("delete") == [] and control.called("create") == []
    assert f"adopted target {found} ({status}: sync failed)" in capsys.readouterr().out


def test_create_stops_waiting_before_the_invocation_ends(control, clock):
    """A target that never settles ends in an error the framework receives,
    not in the function's timeout."""
    control.settle = ("READY", 10_000)
    start = clock.now

    with pytest.raises(RuntimeError, match="still CREATING"):
        prov.handler(_event("Create"), Context(seconds=360))

    assert clock.now - start <= 360 - prov.RESERVE_SECONDS
    assert clock.now - start > 360 - prov.RESERVE_SECONDS - 2 * prov.POLL_SECONDS


def test_the_wait_has_a_bound_without_a_context(control, clock):
    control.settle = ("READY", 10_000)
    start = clock.now

    with pytest.raises(RuntimeError, match="T001 is still CREATING"):
        prov.handler(_event("Create"), None)

    assert clock.now - start <= prov.DEFAULT_BUDGET_SECONDS
    assert clock.now - start > prov.DEFAULT_BUDGET_SECONDS - 2 * prov.POLL_SECONDS


def test_with_less_time_left_than_the_reserve_nothing_is_waited_for(control, clock):
    start = clock.now

    with pytest.raises(RuntimeError, match="still CREATING"):
        prov.handler(_event("Create"), Context(seconds=prov.RESERVE_SECONDS - 5))

    assert clock.now == start and clock.slept == []


# ── Update ──────────────────────────────────────────────────────────────────

def test_update_with_nothing_the_target_holds_changed_makes_no_call(control, clock):
    target = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(Revision="2"), old=_props(Revision="1"),
               physical_id=f"{GW}/{target}"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}",
                      "Data": {"TargetId": target, "TargetName": "bedrock"}}
    assert control.calls == []


def test_update_treats_an_absent_property_as_its_default(control, clock):
    target = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(), old={"GatewayIdentifier": GW},
               physical_id=f"{GW}/{target}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{target}"
    assert control.calls == []


def test_update_to_a_new_name_creates_first_and_deletes_nothing(control, clock):
    """CloudFormation deletes the old target itself once it has the new
    physical id; until then the old one serves."""
    old = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(name="bedrock2"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T002",
                      "Data": {"TargetId": "T002", "TargetName": "bedrock2"}}
    assert control.called("delete") == []
    assert control.targets[(GW, old)]["status"] == "READY"
    assert control.targets[(GW, "T002")]["status"] == "READY"

    # ... and the Delete CloudFormation then sends carries the old properties.
    prov.handler(_event("Delete", props=_props(), physical_id=f"{GW}/{old}"), Context())
    assert control.names() == ["bedrock2"]


def test_update_to_a_new_name_retried_adopts_the_new_target(control, clock):
    old = control.put("bedrock")
    event = _event("Update", props=_props(name="bedrock2"), old=_props(),
                   physical_id=f"{GW}/{old}")
    control.lose_create_answer = True
    with pytest.raises(TimeoutError):
        prov.handler(event, Context())
    control.lose_create_answer = False

    result = prov.handler(event, Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.names() == ["bedrock", "bedrock2"]
    assert len(control.called("create")) == 1


def test_update_to_a_new_name_that_fails_keeps_the_old_target(control, clock):
    old = control.put("bedrock")
    control.settle = ("FAILED", 1)

    with pytest.raises(RuntimeError, match="not READY"):
        prov.handler(
            _event("Update", props=_props(name="bedrock2"), old=_props(),
                   physical_id=f"{GW}/{old}"), Context())

    assert control.targets[(GW, old)]["status"] == "READY"
    # Only the failed new target was removed: no orphan is left under the new name.
    assert control.called("delete") == [("delete", GW, "T002")]
    assert control.names() == ["bedrock"]


def test_update_rolled_back_to_the_old_name_adopts_the_old_target(control, clock):
    """A rollback sends an Update with the properties swapped and the new
    physical id; the old target is still there and is taken again."""
    old = control.put("bedrock")
    new = control.put("bedrock2")

    result = prov.handler(
        _event("Update", props=_props(), old=_props(name="bedrock2"),
               physical_id=f"{GW}/{new}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/{old}"
    assert control.called("create") == [] and control.called("delete") == []


def test_update_to_another_gateway_creates_there_and_the_delete_goes_to_the_old_one(control, clock):
    """The stub refuses nothing. The role in infra/lib/gateway-stack.ts covers
    one gateway, so in a deployment this Delete is refused once the gateway
    was replaced; what is held here is which gateway each call names."""
    old = control.put("bedrock")

    result = prov.handler(
        _event("Update", props=_props(gateway="gw-new"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == "gw-new/T002"
    assert control.called("delete") == []
    assert control.targets[(GW, old)]["status"] == "READY"

    # The Delete of the old physical id names the old gateway even when the
    # properties it carries do not.
    prov.handler(
        _event("Delete", props=_props(gateway="gw-new"), physical_id=f"{GW}/{old}"), Context())
    assert control.called("delete") == [("delete", GW, old)]
    assert control.names(GW) == [] and control.names("gw-new") == ["bedrock"]


def test_update_same_name_other_connector_deletes_then_creates(control, clock):
    """The case that is left: the name is taken until the old target is gone.
    The create starts only after the old target is gone."""
    old = control.put("bedrock")
    control.delete_reads = 2

    result = prov.handler(
        _event("Update", props=_props(connector="other-connector"), old=_props(),
               physical_id=f"{GW}/{old}"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.mutations == [("delete", old), ("gone", old), ("created", "T002")]
    connector = control.targets[(GW, "T002")]["targetConfiguration"]["inference"]["connector"]
    assert connector == {"source": {"connectorId": "other-connector"}}


def test_update_same_name_other_connector_retried_after_the_delete(control, clock):
    old = control.put("bedrock")
    event = _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/{old}")
    control.lose_create_answer = True
    with pytest.raises(TimeoutError):
        prov.handler(event, Context())
    control.lose_create_answer = False

    result = prov.handler(event, Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.names() == ["bedrock"]
    assert len(control.called("create")) == 1


def test_update_same_name_other_connector_rolled_back_after_the_new_target_failed(control, clock):
    """The forward update deleted the old target and its new one failed. The
    rollback is the same case with the connectors swapped and must end with a
    serving target, whatever the first attempt left under the name."""
    old = control.put("bedrock")
    control.settle = ("FAILED", 1)
    with pytest.raises(RuntimeError, match="not READY"):
        prov.handler(
            _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/{old}"), Context())
    control.settle = ("READY", 1)

    result = prov.handler(
        _event("Update", props=_props(), old=_props(connector="other-connector"),
               physical_id=f"{GW}/{old}"), Context())

    assert control.names() == ["bedrock"]
    target_id = result["PhysicalResourceId"].split("/")[1]
    assert control.targets[(GW, target_id)]["status"] == "READY"
    connector = control.targets[(GW, target_id)]["targetConfiguration"]["inference"]["connector"]
    assert connector == {"source": {"connectorId": MANTLE}}


def test_update_same_name_other_connector_rolled_back_over_a_remnant_of_the_new_target(control, clock):
    """The forward attempt ended before its new target settled; the rollback
    finds that target, with the connector being rolled back from, under the name."""
    remnant = control.put("bedrock", connector="other-connector")

    result = prov.handler(
        _event("Update", props=_props(), old=_props(connector="other-connector"),
               physical_id=f"{GW}/T000"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T002"
    assert control.mutations == [("delete", remnant), ("gone", remnant), ("created", "T002")]


def test_update_same_name_other_connector_leaves_a_target_with_a_third_configuration(control, clock):
    control.put("bedrock", connector="a-third-connector")

    with pytest.raises(RuntimeError, match="another configuration"):
        prov.handler(
            _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/T000"), Context())

    assert control.called("delete") == [] and control.called("create") == []


def test_update_same_name_other_connector_fails_when_the_old_target_cannot_be_deleted(control, clock):
    """A target in the middle of another change (the refresher's update) is
    refused by the service; nothing is created over it."""
    old = control.put("bedrock")
    control.delete_conflicts = True

    with pytest.raises(Conflict):
        prov.handler(
            _event("Update", props=_props(connector="other-connector"), old=_props(),
                   physical_id=f"{GW}/{old}"), Context())

    assert control.called("create") == []
    assert control.targets[(GW, old)]["status"] == "READY"


def test_update_to_a_new_name_does_not_replace_a_target_holding_the_old_connector(control, clock):
    """`replaces` is for the same name only: on a rename with a connector
    change, a target already under the new name is not this resource's."""
    old = control.put("bedrock")
    control.put("bedrock2")

    with pytest.raises(RuntimeError, match="another configuration"):
        prov.handler(
            _event("Update", props=_props(name="bedrock2", connector="other-connector"),
                   old=_props(), physical_id=f"{GW}/{old}"), Context())

    assert control.called("delete") == []


def test_update_with_no_usable_physical_id_ensures_the_target(control, clock):
    result = prov.handler(
        _event("Update", props=_props(), old=_props(), physical_id="not-ours"), Context())

    assert result["PhysicalResourceId"] == f"{GW}/T001"


# ── Delete ──────────────────────────────────────────────────────────────────

def test_delete_removes_the_target_and_waits_until_it_is_gone(control, clock):
    target = control.put("bedrock")
    control.delete_reads = 2

    result = prov.handler(_event("Delete", physical_id=f"{GW}/{target}"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}"}
    assert control.targets == {}
    assert clock.slept == [prov.POLL_SECONDS] * 2


def test_delete_of_a_target_that_is_gone_succeeds(control, clock):
    result = prov.handler(_event("Delete", physical_id=f"{GW}/T404"), Context())

    assert result == {"PhysicalResourceId": f"{GW}/T404"}
    assert control.calls == [("delete", GW, "T404")]


def test_delete_needs_only_the_physical_id(control, clock):
    target = control.put("bedrock")

    result = prov.handler(
        {"RequestType": "Delete", "PhysicalResourceId": f"{GW}/{target}"}, Context())

    assert result == {"PhysicalResourceId": f"{GW}/{target}"}
    assert control.targets == {}


def test_delete_refused_by_the_service_is_an_error(control, clock):
    target = control.put("bedrock")
    control.delete_conflicts = True

    with pytest.raises(Conflict):
        prov.handler(_event("Delete", physical_id=f"{GW}/{target}"), Context())


def test_delete_leaves_other_targets_of_the_gateway(control, clock):
    ours = control.put("bedrock")
    control.put("web-search")

    prov.handler(_event("Delete", physical_id=f"{GW}/{ours}"), Context())

    assert control.names() == ["web-search"]


@pytest.mark.parametrize("physical_id", [None, "", "no-slash", f"{GW}/none"])
def test_delete_with_no_target_in_the_physical_id_makes_no_call(control, clock, physical_id):
    result = prov.handler(_event("Delete", physical_id=physical_id), Context())

    assert result == {"PhysicalResourceId": physical_id or f"{GW}/none"}
    assert control.calls == []


def test_delete_that_does_not_finish_is_an_error(control, clock):
    target = control.put("bedrock")
    control.delete_reads = 10_000

    with pytest.raises(RuntimeError, match=f"{target} is still DELETING after its delete"):
        prov.handler(_event("Delete", physical_id=f"{GW}/{target}"), Context())


def test_an_unknown_request_type_is_refused(control, clock):
    with pytest.raises(ValueError):
        prov.handler(_event("Replace"), Context())
    assert control.calls == []
