# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""The function that sets the app client's secret (auth/app-client-secret), with no AWS.

A faked pool stands where `cognito_call` is, a faked secret where
`secrets_manager` is, and a faked token address and CloudFormation answer
address where `_open` is. What each test holds is what a deployment relies
on: which of the client's secrets is left, what the secret holds, and that
the value is in no log line and not in the answer to CloudFormation.
"""

import base64
import importlib.util
import io
import json
import logging
import pathlib
import sys
import urllib.error
import urllib.parse

import pytest
from botocore.exceptions import ClientError

HERE = pathlib.Path(__file__).resolve().parent
POOL = "us-east-1_EXAMPLE"
CLIENT = "exampleclientid"
SECRET_ARN = "arn:aws:secretsmanager:us-east-1:111111111111:secret:open-webui/app-client-secret-AbCdEf"
TOKEN_URL = "https://sign-in.example/oauth2/token"
RESPONSE_URL = "https://cloudformation-custom-resource-response.example/answer?signature=abc"
GENERATED = "GeneratedByCognitoWhenTheClientWasMade0000000000000"


def _load():
    spec = importlib.util.spec_from_file_location(
        "app_client_secret", HERE.parent.parent / "auth" / "app-client-secret" / "index.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["app_client_secret"] = mod
    spec.loader.exec_module(mod)
    return mod


fn = _load()


class Pool:
    """An app client's secrets: at most two, the last never deleted."""

    def __init__(self):
        self.secrets = {}  # id -> (value, created)
        self.clock = 1000.0
        self.calls = []
        self.refuse = {}  # action -> error type

    def add(self, value):
        self.clock += 1
        secret_id = f"id-{len(self.calls)}-{int(self.clock)}"
        self.secrets[secret_id] = (value, self.clock)
        return secret_id

    def call(self, action, payload):
        self.calls.append(action)
        assert payload["UserPoolId"] == POOL and payload["ClientId"] == CLIENT
        if action in self.refuse:
            raise fn.Refused(f"{action} was refused: 400 {self.refuse[action]}")
        if action == "ListUserPoolClientSecrets":
            # Newest first, to hold the function to sorting by date itself.
            listed = sorted(self.secrets.items(), key=lambda item: -item[1][1])
            return {"ClientSecrets": [{"ClientSecretId": i, "ClientSecretCreateDate": c} for i, (_, c) in listed]}
        if action == "AddUserPoolClientSecret":
            assert len(self.secrets) < 2, "a client takes two secrets at most"
            secret_id = self.add(payload["ClientSecret"])
            return {"ClientSecretDescriptor": {"ClientSecretId": secret_id,
                                                "ClientSecretValue": payload["ClientSecret"],
                                                "ClientSecretCreateDate": self.clock}}
        if action == "DeleteUserPoolClientSecret":
            assert len(self.secrets) > 1, "the last secret cannot be deleted"
            del self.secrets[payload["ClientSecretId"]]
            return {}
        raise AssertionError(action)

    def values(self):
        return {value for value, _ in self.secrets.values()}


class Secret:
    """The Secrets Manager secret: versions by id, one of them current. No read."""

    def __init__(self):
        self.versions = {}
        self.current = None
        self.refuse_put = False

    def set_by_cloudformation(self, value):
        self.versions["cfn-version"] = value
        self.current = "cfn-version"

    def describe_secret(self, SecretId):
        assert SecretId == SECRET_ARN
        stages = {version: ["AWSCURRENT"] if version == self.current else ["AWSPREVIOUS"]
                  for version in self.versions}
        return {"ARN": SECRET_ARN, "VersionIdsToStages": stages}

    def put_secret_value(self, SecretId, ClientRequestToken, SecretString):
        assert SecretId == SECRET_ARN
        if self.refuse_put:
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": f"no, {SecretString}"}},
                              "PutSecretValue")
        self.versions[ClientRequestToken] = SecretString
        self.current = ClientRequestToken

    def value(self):
        return self.versions.get(self.current)

    def get_secret_value(self, **_):
        raise AssertionError("the function never reads the secret")


class Web:
    """The token address, which knows the pool's secrets, and CloudFormation's answer address."""

    def __init__(self, pool):
        self.pool = pool
        self.answers = []
        self.token_requests = 0
        self.unknown_for = 0  # the first N questions are answered invalid_client
        self.down = False

    def open(self, request, timeout):
        url = request.full_url
        if url == RESPONSE_URL:
            assert request.get_method() == "PUT"
            self.answers.append(json.loads(request.data))
            return io.BytesIO(b"")
        assert url == TOKEN_URL and request.get_method() == "POST"
        self.token_requests += 1
        if self.down:
            raise urllib.error.URLError("unreachable")
        client, _, value = base64.b64decode(request.headers["Authorization"].split()[1]).decode().partition(":")
        form = urllib.parse.parse_qs(request.data.decode())
        assert client == CLIENT and form["grant_type"] == ["authorization_code"]
        known = value in self.pool.values() and self.token_requests > self.unknown_for
        body = json.dumps({"error": "invalid_grant" if known else "invalid_client"}).encode()
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(body))


class Context:
    def get_remaining_time_in_millis(self):
        return 170_000


@pytest.fixture
def world(monkeypatch, caplog):
    pool, secret = Pool(), Secret()
    web = Web(pool)
    monkeypatch.setattr(fn, "cognito_call", pool.call)
    monkeypatch.setattr(fn, "secrets_manager", lambda: secret)
    monkeypatch.setattr(fn, "_open", web.open)
    monkeypatch.setattr(fn.time, "sleep", lambda seconds: None)
    caplog.set_level(logging.DEBUG)
    return pool, secret, web


def event(action, kind="Create", serial="1", old=None, **extra):
    properties = {"ServiceToken": "arn:aws:lambda:us-east-1:111111111111:function:f", "Action": action,
                  "Serial": serial, "UserPoolId": POOL, "ClientId": CLIENT, "SecretArn": SECRET_ARN}
    if action == "rotate":
        properties["TokenUrl"] = TOKEN_URL
    properties.update(extra)
    made = {"RequestType": kind, "ResponseURL": RESPONSE_URL, "StackId": "stack", "RequestId": "request",
            "LogicalResourceId": "Resource", "ResourceProperties": properties}
    if kind != "Create":
        made["PhysicalResourceId"] = f"app-client-secret-{action}"
    if kind == "Update":
        made["OldResourceProperties"] = {**properties, **(old or {})}
    return made


def run(world, *args, **kwargs):
    _, _, web = world
    before = len(web.answers)
    fn.handler(event(*args, **kwargs), Context())
    assert len(web.answers) == before + 1, "CloudFormation is answered exactly once"
    return web.answers[-1]


def assert_no_value_leaves(world, caplog, *values):
    pool, secret, web = world
    told = caplog.text + json.dumps(web.answers)
    for value in {*values, *pool.values(), *secret.versions.values()}:
        assert value not in told


def test_an_installation_before_this_function_gets_a_second_secret_and_keeps_the_first(world, caplog):
    pool, secret, web = world
    generated = pool.add(GENERATED)
    secret.set_by_cloudformation(GENERATED)

    answer = run(world, "rotate")

    assert answer["Status"] == "SUCCESS"
    assert "Data" not in answer and "NoEcho" not in answer
    assert answer["PhysicalResourceId"] == "app-client-secret-rotate"
    assert len(pool.secrets) == 2 and generated in pool.secrets
    new_value = secret.value()
    assert new_value != GENERATED and new_value in pool.values()
    assert len(new_value) == fn.VALUE_LENGTH and set(new_value) <= set(fn.ALPHABET)
    assert_no_value_leaves(world, caplog, GENERATED, new_value)

    # The Compute stack's resource, once the service is steady.
    assert run(world, "retire")["Status"] == "SUCCESS"
    assert pool.values() == {new_value}
    assert generated not in pool.secrets
    assert secret.value() == new_value
    assert_no_value_leaves(world, caplog, GENERATED, new_value)


def test_a_new_installation_ends_with_one_secret_which_is_not_the_generated_one(world):
    pool, secret, _ = world
    pool.add(GENERATED)  # the secret resource has no value yet
    assert run(world, "rotate")["Status"] == "SUCCESS"
    assert run(world, "retire")["Status"] == "SUCCESS"
    assert pool.values() == {secret.value()} and secret.value() != GENERATED


def test_a_deployment_with_the_serial_it_had_changes_nothing(world):
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    held, calls = secret.value(), len(pool.calls)
    # Another property changed (the token address, say); the serial did not.
    assert run(world, "rotate", kind="Update", old={"TokenUrl": "https://other.example/oauth2/token"})["Status"] == "SUCCESS"
    assert run(world, "retire", kind="Update")["Status"] == "SUCCESS"
    assert secret.value() == held and len(pool.calls) == calls


def test_a_new_serial_makes_a_new_value_and_the_one_before_goes_after_the_service(world, caplog):
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate")
    run(world, "retire")
    first = secret.value()

    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    second = secret.value()
    assert second != first and pool.values() == {first, second}  # tasks on the first still sign in
    assert run(world, "retire", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    assert pool.values() == {second}
    assert_no_value_leaves(world, caplog, first, second)


def test_two_secrets_and_the_newer_is_held_nothing_is_added_or_deleted(world):
    # The Auth stack's run ended, the Compute stack's did not; or
    # CloudFormation rolls the Auth stack back and sends the old serial.
    pool, secret, _ = world
    pool.add(GENERATED)
    run(world, "rotate", serial="2")
    held, both = secret.value(), dict(pool.secrets)

    for serial, old in (("3", "2"), ("1", "2")):
        assert run(world, "rotate", kind="Update", serial=serial, old={"Serial": old})["Status"] == "SUCCESS"
        assert pool.secrets == both and secret.value() == held
    assert pool.calls[-2:] == ["ListUserPoolClientSecrets"] * 2

    assert run(world, "retire", kind="Update", serial="3", old={"Serial": "2"})["Status"] == "SUCCESS"
    assert pool.values() == {held}


def test_two_secrets_and_the_newer_was_never_written_it_is_deleted_and_the_run_goes_on(world):
    # A run added a secret and ended before it wrote it.
    pool, secret, _ = world
    generated = pool.add(GENERATED)
    secret.set_by_cloudformation(GENERATED)
    orphan = pool.add("AddedByARunThatDidNotFinish000000000000")

    assert run(world, "rotate")["Status"] == "SUCCESS"
    assert orphan not in pool.secrets and generated in pool.secrets
    assert len(pool.secrets) == 2 and secret.value() in pool.values() and secret.value() != GENERATED

    # The same when the older one is this function's own.
    run(world, "retire")
    kept = secret.value()
    orphan = pool.add("AddedByAnotherRunThatDidNotFinish0000000")
    assert run(world, "rotate", kind="Update", serial="2", old={"Serial": "1"})["Status"] == "SUCCESS"
    assert orphan not in pool.secrets and kept in pool.values()
    assert secret.value() not in (kept, GENERATED) and len(pool.secrets) == 2


def test_the_token_address_answers_for_a_new_secret_after_a_moment(world):
    pool, secret, web = world
    pool.add(GENERATED)
    web.unknown_for = 3
    assert run(world, "rotate")["Status"] == "SUCCESS"
    assert web.token_requests == 4 and secret.value() in pool.values()


@pytest.mark.parametrize("fault", ["unknown", "down"])
def test_a_secret_the_token_address_does_not_accept_is_not_written_and_is_deleted_again(world, caplog, fault):
    pool, secret, web = world
    generated = pool.add(GENERATED)
    secret.set_by_cloudformation(GENERATED)
    web.unknown_for = 99
    web.down = fault == "down"

    answer = run(world, "rotate")

    assert answer["Status"] == "FAILED"
    assert "did not accept the new client secret" in answer["Reason"]
    assert web.token_requests == fn.VERIFY_TRIES
    assert list(pool.secrets) == [generated] and secret.value() == GENERATED
    assert_no_value_leaves(world, caplog, GENERATED)


def test_a_refused_write_fails_the_resource_without_the_refusal_text(world, caplog):
    pool, secret, _ = world
    generated = pool.add(GENERATED)
    secret.refuse_put = True  # the refusal's message holds the value

    answer = run(world, "rotate")

    assert answer == {**answer, "Status": "FAILED", "Reason": "PutSecretValue was refused: AccessDeniedException"}
    assert list(pool.secrets) == [generated] and secret.value() is None
    assert "no, " not in caplog.text


def test_an_error_of_another_kind_is_named_by_its_type_alone(world, caplog, monkeypatch):
    pool, _, _ = world
    pool.add(GENERATED)

    def broken(token_url, client_id, value):
        raise RuntimeError(f"something with {value} in it")
    monkeypatch.setattr(fn, "verify", broken)

    answer = run(world, "rotate")
    assert answer["Status"] == "FAILED" and answer["Reason"] == "unexpected RuntimeError"
    assert "something with" not in caplog.text
    assert pool.values() == {GENERATED}


def test_retire_deletes_nothing_when_it_cannot_tell_which_secret_the_tasks_use(world):
    pool, secret, _ = world
    pool.add(GENERATED)
    pool.add("WrittenByHandAndNotByTheFunction000000000")
    secret.set_by_cloudformation("WrittenByHandAndNotByTheFunction000000000")
    answer = run(world, "retire")
    assert answer["Status"] == "FAILED" and "none was deleted" in answer["Reason"]
    assert len(pool.secrets) == 2


def test_retire_with_one_secret_and_delete_do_nothing(world):
    pool, _, _ = world
    pool.add(GENERATED)
    assert run(world, "retire")["Status"] == "SUCCESS"
    calls = len(pool.calls)
    for action in ("rotate", "retire"):
        assert run(world, action, kind="Delete")["Status"] == "SUCCESS"
    assert len(pool.calls) == calls and pool.values() == {GENERATED}


def test_a_client_without_a_secret_and_an_unknown_action_are_refused(world):
    assert "has no secret" in run(world, "rotate")["Reason"]
    answer = run(world, "describe")
    assert answer["Status"] == "FAILED" and answer["Reason"] == "Action must be rotate or retire"


def test_a_refused_pool_call_fails_with_the_error_type(world):
    pool, _, _ = world
    pool.add(GENERATED)
    pool.refuse["AddUserPoolClientSecret"] = "LimitExceededException"
    answer = run(world, "rotate")
    assert answer["Reason"] == "AddUserPoolClientSecret was refused: 400 LimitExceededException"
    assert pool.values() == {GENERATED}


def test_the_pool_call_is_signed_posted_to_the_region_and_keeps_only_the_error_type(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLEEXAMPLE00")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    seen = []

    def opened(request, timeout):
        seen.append(request)
        if len(seen) == 1:
            return io.BytesIO(b'{"ClientSecrets": []}')
        body = json.dumps({"__type": "com.amazonaws#NotAuthorizedException", "message": "text not repeated"}).encode()
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))
    monkeypatch.setattr(fn, "_open", opened)

    assert fn.cognito_call("ListUserPoolClientSecrets", {"UserPoolId": POOL, "ClientId": CLIENT}) == {"ClientSecrets": []}
    request = seen[0]
    assert request.full_url == "https://cognito-idp.eu-west-1.amazonaws.com/"
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers["x-amz-target"] == "AWSCognitoIdentityProviderService.ListUserPoolClientSecrets"
    assert headers["content-type"] == "application/x-amz-json-1.1"
    assert "Credential=AKIAEXAMPLEEXAMPLE00/" in headers["authorization"] and "/eu-west-1/cognito-idp/" in headers["authorization"]
    assert json.loads(request.data) == {"UserPoolId": POOL, "ClientId": CLIENT}

    with pytest.raises(fn.Refused) as refused:
        fn.cognito_call("AddUserPoolClientSecret", {"UserPoolId": POOL, "ClientId": CLIENT, "ClientSecret": "v" * 30})
    assert str(refused.value) == "AddUserPoolClientSecret was refused: 400 NotAuthorizedException"


def test_the_version_id_names_the_client_secret_and_is_one_secrets_manager_takes():
    one, other = fn.version_for(CLIENT, "id-1"), fn.version_for(CLIENT, "id-2")
    assert one != other and one == fn.version_for(CLIENT, "id-1")
    assert 32 <= len(one) <= 64
