# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
CloudFormation custom resource: the app client's secret, kept out of the
templates and out of the stacks' events.

The Auth stack's Secrets Manager secret has no value in its template. This
function gives it one, and the value is never anywhere but in this function's
memory, in Cognito and in the secret: it is not a resource property, not in
the answer to CloudFormation, not in a log line and not in an exception's
text. Nothing here reads the secret's value or describes the app client.

Two resources call it, told apart by the property `Action`:

`rotate` (Auth stack). Makes a value, adds it to the app client as a second
secret (AddUserPoolClientSecret), asks the pool's token address whether it
knows the value, and writes it to the secret. The secret the client had stays,
so tasks that started with it keep signing people in.

`retire` (Compute stack, after the service is steady on a task definition
that names the same serial). Deletes every secret of the client but the one
the Secrets Manager secret holds.

Which of the client's secrets the secret holds is known without reading it:
the version this function writes has an id derived from the client secret's
id (`version_for`), and DescribeSecret names the current version.

What a run finds on the client, and what `rotate` does:

- one secret: the usual case. Adds a second one and writes it.
- two, and the secret holds the newer: an earlier run added it and the
  Compute stack has not retired the older one yet (or CloudFormation is
  rolling this stack back after that run). Nothing is added or deleted; the
  Compute stack's `retire` finishes it.
- two, and the secret holds the older or a value this function did not write
  (the one CloudFormation set from the template before this function
  existed): the newer one was never written anywhere a task reads, so it is
  deleted, and the run goes on as with one.

An Update whose `Serial`, pool, client and secret are what they were does
nothing: only a new serial (the setting `appClientSecretSerial`) asks for a
new value. A Delete does nothing: the client and the secret go with their own
resources.

The function answers CloudFormation itself (the pre-signed ResponseURL).
"""

import base64
import json
import logging
import secrets as random_source
import string
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

# Letters and digits: within what Cognito takes for a client secret
# (`[\w+]+`, 24 to 64 characters) and needing no encoding anywhere.
ALPHABET = string.ascii_letters + string.digits
VALUE_LENGTH = 56
# The pool answers for a secret a moment after it is added.
VERIFY_TRIES = 6
VERIFY_PAUSE_SECONDS = 5
HTTP_TIMEOUT_SECONDS = 10
# The properties that say which secret a resource is about and whether a new
# value is asked for. Any other difference on an Update changes nothing.
IDENTITY = ("Action", "Serial", "UserPoolId", "ClientId", "SecretArn")
_VERSION_NAMESPACE = uuid.UUID("5a0c3c0e-6f0b-4a57-9d0a-3b8f4d1f2a77")


class Refused(Exception):
    """A failure whose text is written here and holds no value: safe as a reason."""


def version_for(client_id, secret_id):
    """The Secrets Manager version id under which a client secret's value is written."""
    return str(uuid.uuid5(_VERSION_NAMESPACE, f"{client_id}/{secret_id}"))


# --- AWS calls -------------------------------------------------------------

def _open(request, timeout):
    """The one place a request leaves the function (the tests stand here)."""
    return urllib.request.urlopen(request, timeout=timeout)  # nosec B310 - https only, checked by the callers


def cognito_call(action, payload):
    """One call of the user pools API, signed here.

    The runtime's own SDK may be older than the three client-secret
    operations, so the request is made directly. A refusal is raised with the
    error's type alone: neither the request nor the answer's text is kept.
    """
    session = boto3.session.Session()
    region = session.region_name
    url = f"https://cognito-idp.{region}.amazonaws.com/"
    body = json.dumps(payload).encode()
    signed = AWSRequest(method="POST", url=url, data=body, headers={
        "Content-Type": "application/x-amz-json-1.1",
        "X-Amz-Target": f"AWSCognitoIdentityProviderService.{action}",
    })
    SigV4Auth(session.get_credentials().get_frozen_credentials(), "cognito-idp", region).add_auth(signed)
    request = urllib.request.Request(url, data=body, headers=dict(signed.headers.items()), method="POST")
    try:
        with _open(request, HTTP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        raise Refused(f"{action} was refused: {_error_type(error)}") from None
    except (urllib.error.URLError, OSError) as error:
        raise Refused(f"{action} got no answer: {type(error).__name__}") from None


def _error_type(error):
    try:
        kind = json.loads(error.read() or b"{}").get("__type", "")
    except (ValueError, OSError):
        kind = ""
    # The type alone, without its namespace; never the message.
    return f"{error.code} {str(kind).rsplit('#', 1)[-1][:80]}".strip()


def secrets_manager():
    return boto3.client("secretsmanager")


# --- the client's secrets --------------------------------------------------

def client_secrets(props):
    """The client's secrets as (id, created), oldest first. Values are not kept."""
    found, token = [], None
    while True:
        request = {"UserPoolId": props["UserPoolId"], "ClientId": props["ClientId"]}
        if token:
            request["NextToken"] = token
        answer = cognito_call("ListUserPoolClientSecrets", request)
        for item in answer.get("ClientSecrets", []):
            found.append((item["ClientSecretId"], float(item.get("ClientSecretCreateDate") or 0)))
        token = answer.get("NextToken")
        if not token:
            break
    return sorted(found, key=lambda pair: pair[1])


def held_secret(props, ids):
    """The id of the client secret the Secrets Manager secret holds, or None.

    None: the secret has no value, or one this function did not write.
    """
    try:
        described = secrets_manager().describe_secret(SecretId=props["SecretArn"])
    except ClientError as error:
        raise Refused(f"DescribeSecret was refused: {_code(error)}") from None
    current = [version for version, stages in (described.get("VersionIdsToStages") or {}).items()
               if "AWSCURRENT" in stages]
    for secret_id in ids:
        if version_for(props["ClientId"], secret_id) in current:
            return secret_id
    return None


def _code(error):
    return str(error.response.get("Error", {}).get("Code", "unknown"))[:80]


def delete_client_secret(props, secret_id):
    cognito_call("DeleteUserPoolClientSecret", {
        "UserPoolId": props["UserPoolId"], "ClientId": props["ClientId"], "ClientSecretId": secret_id,
    })


# --- rotate ----------------------------------------------------------------

def rotate(props):
    ids = [secret_id for secret_id, _ in client_secrets(props)]
    if not ids:
        raise Refused("the app client has no secret: it was not created with GenerateSecret")
    if len(ids) > 1:
        held = held_secret(props, ids)
        if held == ids[-1]:
            log.info("rotate: the secret holds the client's newest secret %s; nothing added", held)
            return
        # Never written where a task reads: left by a run that did not finish.
        for orphan in ids[1:]:
            log.info("rotate: deleting %s, added by a run that did not finish", orphan)
            delete_client_secret(props, orphan)

    value = "".join(random_source.choice(ALPHABET) for _ in range(VALUE_LENGTH))
    answer = cognito_call("AddUserPoolClientSecret", {
        "UserPoolId": props["UserPoolId"], "ClientId": props["ClientId"], "ClientSecret": value,
    })
    new_id = answer["ClientSecretDescriptor"]["ClientSecretId"]
    log.info("rotate: added %s to the client", new_id)
    try:
        verify(props["TokenUrl"], props["ClientId"], value)
        try:
            secrets_manager().put_secret_value(
                SecretId=props["SecretArn"],
                ClientRequestToken=version_for(props["ClientId"], new_id),
                SecretString=value,
            )
        except ClientError as error:
            raise Refused(f"PutSecretValue was refused: {_code(error)}") from None
    except BaseException:
        # The secret still holds what it held, so the new one goes again.
        try:
            delete_client_secret(props, new_id)
            log.info("rotate: deleted %s again, the run failed", new_id)
        except Refused as error:
            log.error("rotate: %s could not be deleted again: %s", new_id, error)
        raise
    log.info("rotate: the secret holds %s", new_id)


def verify(token_url, client_id, value):
    """Ask the token address whether the pool knows the value.

    A made-up authorization code: `invalid_grant` says the client and its
    secret were accepted and the code was not; `invalid_client` says the
    secret is not the client's. No person signs in and no token is issued.
    """
    if not token_url.startswith("https://"):
        raise Refused("TokenUrl is not an https address")
    basic = base64.b64encode(f"{client_id}:{value}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": "not-a-code-" + uuid.uuid4().hex,
        "redirect_uri": "https://localhost/oauth/oidc/callback",
    }).encode()
    seen = "no answer"
    for attempt in range(VERIFY_TRIES):
        if attempt:
            time.sleep(VERIFY_PAUSE_SECONDS)
        request = urllib.request.Request(token_url, data=body, method="POST", headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        })
        try:
            with _open(request, HTTP_TIMEOUT_SECONDS) as response:
                seen = f"{response.status} with no error"
        except urllib.error.HTTPError as error:
            seen = f"{error.code} {_oauth_error(error)}"
            if seen.endswith(" invalid_grant"):
                return
        except (urllib.error.URLError, OSError) as error:
            seen = type(error).__name__
        log.info("rotate: the token address answered %s (try %d of %d)", seen, attempt + 1, VERIFY_TRIES)
    raise Refused(f"the token address did not accept the new client secret: {seen}")


def _oauth_error(error):
    try:
        kind = json.loads(error.read() or b"{}").get("error", "")
    except (ValueError, OSError):
        kind = ""
    # One of OAuth's error codes; anything else is not repeated.
    return kind if kind in ("invalid_grant", "invalid_client", "invalid_request",
                            "unauthorized_client", "unsupported_grant_type") else "another answer"


# --- retire ----------------------------------------------------------------

def retire(props):
    ids = [secret_id for secret_id, _ in client_secrets(props)]
    if len(ids) < 2:
        log.info("retire: the client has %d secret; nothing to delete", len(ids))
        return
    held = held_secret(props, ids)
    if held is None:
        raise Refused(
            "the secret's value was not written by the Auth stack's function, so which of the "
            "client's secrets the tasks use is not known; none was deleted"
        )
    for secret_id in ids:
        if secret_id != held:
            delete_client_secret(props, secret_id)
            log.info("retire: deleted %s; the client keeps %s", secret_id, held)


# --- the custom resource ---------------------------------------------------

ACTIONS = {"rotate": rotate, "retire": retire}


def unchanged(event):
    old = event.get("OldResourceProperties") or {}
    new = event["ResourceProperties"]
    return all(old.get(name) == new.get(name) for name in IDENTITY)


def handler(event, context):
    status, reason = "SUCCESS", ""
    props = event.get("ResourceProperties") or {}
    kind = event.get("RequestType")
    try:
        action = ACTIONS.get(props.get("Action"))
        if action is None:
            raise Refused("Action must be rotate or retire")
        if kind == "Delete":
            log.info("%s: Delete, nothing to do", props["Action"])
        elif kind == "Update" and unchanged(event):
            log.info("%s: Update with the same serial, nothing to do", props["Action"])
        else:
            action(props)
    except Refused as error:
        status, reason = "FAILED", str(error)
        log.error("failed: %s", reason)
    except Exception as error:  # pylint: disable=broad-except
        # The type alone: an exception's text is not ours and is not repeated.
        status, reason = "FAILED", f"unexpected {type(error).__name__}"
        log.error("failed: %s", reason)
    respond(event, context, status, reason)


def respond(event, context, status, reason):
    body = json.dumps({
        "Status": status,
        "Reason": reason or "See the function's log group",
        "PhysicalResourceId": event.get("PhysicalResourceId")
        or f"app-client-secret-{(event.get('ResourceProperties') or {}).get('Action', 'unknown')}",
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
        # No Data: the resource has no attribute to read.
    }).encode()
    url = event["ResponseURL"]
    if not url.startswith("https://"):
        raise ValueError("ResponseURL is not an https address")
    for attempt in range(4):
        request = urllib.request.Request(url, data=body, method="PUT",
                                         headers={"Content-Type": "", "Content-Length": str(len(body))})
        try:
            with _open(request, HTTP_TIMEOUT_SECONDS):
                return
        except (urllib.error.URLError, OSError) as error:
            log.error("the answer to CloudFormation was not delivered (try %d): %s",
                      attempt + 1, type(error).__name__)
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("the answer to CloudFormation was not delivered")
