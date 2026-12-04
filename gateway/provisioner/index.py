# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
CloudFormation custom resource: AgentCore Gateway inference *target*.

CloudFormation supports AWS::BedrockAgentCore::Gateway natively, but there is
no CFN resource type for inference targets yet. This Lambda is the onEvent
handler for a CDK `custom-resources.Provider`, so it follows the *framework*
contract: it RETURNS a result object ({"PhysicalResourceId", "Data"}) rather
than POSTing to a response URL. The provider framework relays that to
CloudFormation and polls isComplete if configured.

It creates/deletes the bedrock-mantle inference connector target on the gateway
via the bedrock-agentcore-control API, so the whole gateway lifecycle stays in
CDK. The gateway's own execution role provides outbound auth (GATEWAY_IAM_ROLE),
so no credentials are configured on the target.

Properties:
  GatewayIdentifier  - the gateway id (from the CFN Gateway resource)
  TargetName         - inference target name (default "bedrock")
  ConnectorId        - built-in connector id (default "bedrock-mantle")

The physical id is "<gateway id>/<target id>".

Create looks for a target of that name on the gateway first. One whose
configuration is the one asked for is adopted: that is the target an earlier
attempt made before its answer was lost. One with another configuration is not
this resource's, and the create fails without touching it.

Update never removes the serving target before its successor is READY, except
in one case:
  - nothing the target holds changed: no call, the same physical id;
  - another name or another gateway: the new target is created and its id
    returned; CloudFormation then sends Delete for the old physical id;
  - the same name on the same gateway with another connector: the name is
    taken, so the old target is deleted and the new one created. The gateway
    has no target while that runs. Changing a target in place takes
    UpdateGatewayTarget, which this function's role does not hold.
"""

import time

import boto3

control = boto3.client("bedrock-agentcore-control")

POLL_SECONDS = 5
# What is kept of the invocation's time for the answer to the framework.
RESERVE_SECONDS = 20
# Used when the context does not say how long is left.
DEFAULT_BUDGET_SECONDS = 330

# A target in one of these does not change again by itself.
SETTLED = ("READY", "FAILED", "UPDATE_UNSUCCESSFUL", "SYNCHRONIZE_UNSUCCESSFUL")


def _deadline(context):
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    budget = remaining() / 1000 - RESERVE_SECONDS if remaining else DEFAULT_BUDGET_SECONDS
    return time.monotonic() + max(budget, 0)


def _configuration(connector_id):
    return {"inference": {"connector": {"source": {"connectorId": connector_id}}}}


def _is_asked(target, connector_id):
    """Whether a target read with GetGatewayTarget is the one this resource asks for."""
    inference = (target.get("targetConfiguration") or {}).get("inference") or {}
    source = (inference.get("connector") or {}).get("source") or {}
    providers = [c.get("credentialProviderType")
                 for c in target.get("credentialProviderConfigurations") or []]
    return source.get("connectorId") == connector_id and providers == ["GATEWAY_IAM_ROLE"]


def _reasons(target):
    return "; ".join(target.get("statusReasons") or []) or "no reason given"


def _find(gateway_id, target_name):
    """The target of that name on the gateway (GetGatewayTarget's answer), or None."""
    token = None
    while True:
        page = control.list_gateway_targets(
            gatewayIdentifier=gateway_id, **({"nextToken": token} if token else {}))
        for item in page.get("items", []):
            if item.get("name") == target_name:
                try:
                    return control.get_gateway_target(
                        gatewayIdentifier=gateway_id, targetId=item["targetId"])
                except control.exceptions.ResourceNotFoundException:
                    return None  # deleted between the two calls
        token = page.get("nextToken")
        if not token:
            return None


def _wait_settled(gateway_id, target_id, deadline):
    """The target once it is in a settled status; None when it is gone."""
    while True:
        try:
            target = control.get_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
        except control.exceptions.ResourceNotFoundException:
            return None
        if target["status"] in SETTLED:
            return target
        if time.monotonic() + POLL_SECONDS > deadline:
            raise RuntimeError(
                f"inference target {target_id} is still {target['status']}; "
                "this invocation has no time left to wait for it")
        time.sleep(POLL_SECONDS)


def _wait_gone(gateway_id, target_id, deadline):
    while True:
        try:
            status = control.get_gateway_target(
                gatewayIdentifier=gateway_id, targetId=target_id)["status"]
        except control.exceptions.ResourceNotFoundException:
            return
        if time.monotonic() + POLL_SECONDS > deadline:
            raise RuntimeError(
                f"inference target {target_id} is still {status} after its delete; "
                "this invocation has no time left to wait for it")
        time.sleep(POLL_SECONDS)


def _delete(gateway_id, target_id, deadline):
    try:
        control.delete_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
    except control.exceptions.ResourceNotFoundException:
        return
    _wait_gone(gateway_id, target_id, deadline)


def _ensure(gateway_id, target_name, connector_id, deadline):
    """The id of a READY target of that name and configuration: adopted or created."""
    found = _find(gateway_id, target_name)
    if found and not _is_asked(found, connector_id):
        raise RuntimeError(
            f"gateway {gateway_id} already has a target named {target_name!r} "
            f"({found['targetId']}) with another configuration; it is not this resource's "
            "and was left as it is")
    if found:
        target_id = found["targetId"]
        print(f"found target {target_id} named {target_name!r} ({found['status']})")
        # None: it was being deleted and is gone, so the name is free.
        settled = _wait_settled(gateway_id, target_id, deadline)
        if settled and settled["status"] == "READY":
            print(f"adopted target {target_id}")
            return target_id
        if settled and settled["status"] != "FAILED":
            raise RuntimeError(
                f"inference target {target_id} is {settled['status']}, not READY: "
                f"{_reasons(settled)}")
        if settled:
            # A create that failed serves nothing and holds the name.
            print(f"target {target_id} is FAILED ({_reasons(settled)}); replacing it")
            _delete(gateway_id, target_id, deadline)

    try:
        target_id = control.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=target_name,
            targetConfiguration=_configuration(connector_id),
            credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        )["targetId"]
    except control.exceptions.ConflictException:
        # The name was taken between the list and the create.
        found = _find(gateway_id, target_name)
        if not (found and _is_asked(found, connector_id)):
            raise
        target_id = found["targetId"]
        print(f"adopting target {target_id} named {target_name!r} after a conflict")

    settled = _wait_settled(gateway_id, target_id, deadline)
    if settled and settled["status"] == "READY":
        return target_id
    if not settled:
        raise RuntimeError(f"inference target {target_id} was deleted while it was awaited")
    raise RuntimeError(
        f"inference target {target_id} reached status {settled['status']}, not READY: "
        f"{_reasons(settled)}")


def _result(gateway_id, target_id, target_name):
    return {"PhysicalResourceId": f"{gateway_id}/{target_id}",
            "Data": {"TargetId": target_id, "TargetName": target_name}}


def _held(props):
    """What of the properties the target itself holds, defaults applied."""
    props = props or {}
    return (props.get("GatewayIdentifier"), props.get("TargetName", "bedrock"),
            props.get("ConnectorId", "bedrock-mantle"))


def handler(event, context):
    """CDK custom-resources.Provider onEvent contract: return a dict; raise to fail."""
    request_type = event["RequestType"]
    props = event.get("ResourceProperties", {}) or {}
    gateway_id, target_name, connector_id = _held(props)
    if not gateway_id:
        raise KeyError("GatewayIdentifier")
    physical_id = event.get("PhysicalResourceId") or ""
    # The physical id says where the target is: on a Delete that follows a
    # replacement the gateway in the properties can be another one.
    old_gateway_id, _, old_target_id = physical_id.partition("/")
    if old_target_id == "none":  # the id a Delete with no physical id was answered with
        old_target_id = ""
    deadline = _deadline(context)

    if request_type == "Create":
        return _result(gateway_id, _ensure(gateway_id, target_name, connector_id, deadline),
                       target_name)

    if request_type == "Update":
        old = _held(event.get("OldResourceProperties"))
        if old_target_id and old == (gateway_id, target_name, connector_id):
            print(f"nothing of target {old_target_id} changed; no call")
            return _result(gateway_id, old_target_id, target_name)
        if old_target_id and old_gateway_id == gateway_id and old[1] == target_name:
            # Same name, another connector: the name is taken until the old
            # target is gone, and this role cannot update one in place.
            print(f"replacing target {old_target_id} named {target_name!r}: delete, then create")
            _delete(gateway_id, old_target_id, deadline)
        return _result(gateway_id, _ensure(gateway_id, target_name, connector_id, deadline),
                       target_name)

    if request_type == "Delete":
        if old_target_id:
            _delete(old_gateway_id, old_target_id, deadline)
        return {"PhysicalResourceId": physical_id or f"{gateway_id}/none"}

    raise ValueError(f"unexpected RequestType {request_type}")
