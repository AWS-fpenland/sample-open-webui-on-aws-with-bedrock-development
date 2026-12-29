# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Metering canaries — prove both failure directions, and that an admitted
request is served, hourly (design §4.2/§4.8).

Prior art shows metering and enforcement regress INDEPENDENTLY (LiteLLM
#26672: spend tracked, blocking silently gone), so one canary per direction,
and a third for the request neither of them sends: one the gateway admits and
a model answers.

  MODE=block    a synthetic user pinned over a ~zero quota calls the gateway;
                anything other than HTTP 429/quota_exceeded ⇒ BlockCanaryFailure.
  MODE=capture  a synthetic user sends one streamed request on each lane named
                in SERVED_LANES and asserts that its counter settles every one
                of them (req_count rises by the number of lanes) within 60 s;
                a lane that does not answer 200, or a reply that does not
                settle ⇒ CaptureCanaryFailure. This exercises what charges a
                reply: the interceptor reading the usage in the stream, the
                gateway's request id joining it to the estimate, the hand-over
                to the debit function and the transactional settle.
  MODE=served   a synthetic user whose limit admits it sends one request on
                each lane named in SERVED_LANES (chat/completions, responses,
                messages), asking for the fewest output tokens the lane takes;
                any lane that does not answer 200 with a model's reply ⇒
                ServedCanaryFailure. It exercises the gateway's authorizer, the
                interceptor's admission, the gateway role's call to Bedrock
                and the model's answer, which is not streamed
                (docs/METERING.md, "The served canary").

The canary manages its own Cognito user at runtime (AdminGetUser →
AdminCreateUser for a user that is not there), sets its password from the
stack's Secrets Manager secret at every run, not only for a user it creates
(AdminSetUserPassword: the user stays in the pool when the Metering stack is
deleted, and a stack made later has another password; the secret is read
once a run, before any call to the pool), puts
it in the canaries' group at every run (AdminAddUserToGroup: the gateway's
group check lets that group through, and it gives no role in the application
and no cost-center group) and
discovers the gateway URL from SSM — both written by the gateway stack —
so no CloudFormation cycle exists between the metering and gateway stacks.
The capture and served canaries' calls are real: they are settled as any other
request is and are counted as spend.

Every run that completes reports exactly one of <Mode>CanaryOK or
<Mode>CanaryFailure; a run that ends in an error reports Failure and fails.
The stack alarms on a reported Failure and, separately, on a canary that has
reported neither (metering-stack.ts, the "-canary-silent" alarms).
"""

import base64
import http.client
import json
import logging
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

MODE = os.environ["MODE"]  # block | capture | served
TABLE = os.environ["TABLE"]
USER_POOL_ID = os.environ["USER_POOL_ID"]
CLIENT_ID = os.environ["CLIENT_ID"]
PASSWORD_SECRET_ARN = os.environ["PASSWORD_SECRET_ARN"]
GATEWAY_URL_PARAM = os.environ["GATEWAY_URL_PARAM"]
USERNAME = os.environ.get("USERNAME", f"metering-{MODE}-canary@example.invalid")
# The group the gateway's group check lets the canaries through by
# (infra/lib/gateway-stack.ts makes it, with the canary app client).
CANARY_GROUP = os.environ.get("CANARY_GROUP", "metering-canary")
MODEL = os.environ.get("CANARY_MODEL", "qwen.qwen3-32b")
TARGET_PREFIX = os.environ.get("TARGET_PREFIX", "bedrock/")
# The capture and served canaries' lanes and the model they ask on each: a JSON object,
# lane → model id (infra/lib/served-canary-settings.ts checks and sets it).
SERVED_LANES = os.environ.get(
    "SERVED_LANES", '{"chat/completions": "qwen.qwen3-32b", "responses": "openai.gpt-oss-20b"}'
)

idp = boto3.client("cognito-idp")
ddb = boto3.client("dynamodb")
ssm = boto3.client("ssm")
sm = boto3.client("secretsmanager")
cw = boto3.client("cloudwatch")


def _metric(name: str, value: float = 1):
    cw.put_metric_data(
        Namespace="Metering",
        MetricData=[{"MetricName": name, "Value": value, "Unit": "Count"}],
    )


def _password() -> str:
    return sm.get_secret_value(SecretId=PASSWORD_SECRET_ARN)["SecretString"]


def _ensure_user(password: str) -> None:
    try:
        idp.admin_get_user(UserPoolId=USER_POOL_ID, Username=USERNAME)
    except idp.exceptions.UserNotFoundException:
        idp.admin_create_user(UserPoolId=USER_POOL_ID, Username=USERNAME, MessageAction="SUPPRESS")
    # Every run, not only after the create: the secret is made again when the
    # module is taken out and deployed again while the user stays in the pool,
    # and a run that made the user and ended before this call left it without
    # a permanent password. Setting the same password again changes nothing
    # (the pool keeps no password history: infra/lib/auth-stack.ts).
    idp.admin_set_user_password(UserPoolId=USER_POOL_ID, Username=USERNAME, Password=password, Permanent=True)


def _ensure_group() -> None:
    """Put the canary user in the canaries' group, every run.

    The gateway refuses a token that holds none of its permitted groups
    (403 insufficient_scope), and the canaries' own group is in that list.
    _ensure_user puts a user in no group, so this is a step of its
    own, before the sign-in: the token carries the groups the user is in when
    it is issued. Adding a user that is already a member changes nothing.
    """
    idp.admin_add_user_to_group(UserPoolId=USER_POOL_ID, Username=USERNAME, GroupName=CANARY_GROUP)


def _token(password: str) -> str:
    # The canary client offers only the admin flow: this call is signed with the
    # function's role (cognito-idp:AdminInitiateAuth on the pool).
    resp = idp.admin_initiate_auth(
        UserPoolId=USER_POOL_ID,
        ClientId=CLIENT_ID,
        AuthFlow="ADMIN_USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": USERNAME, "PASSWORD": password},
    )
    return resp["AuthenticationResult"]["AccessToken"]


def _sub(token: str) -> str:
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return claims["sub"]


def _set_policy(sub: str, hard_usd: str):
    """Set the canary user's policy row to the canary's own values, every run.

    The row is this function's: a run does not depend on what an earlier run,
    or anyone else, left in it. The limits and the note are written again, and
    what an edit through the admin API adds (a time box, who edited and when)
    is removed, so the row a run leaves is the row a first run creates.
    created_at is written once and kept (the console's policy list shows it).

    A `synthetic` mark that the capture canary of an earlier version left on the
    row is removed: every request of a canary is real.
    """
    names = {"#state": "state", "#note": "note", "#synthetic": "synthetic"}
    values = {
        ":limit": {"N": hard_usd},
        ":rpm": {"N": "60"},
        ":note": {"S": f"metering {MODE} canary policy (managed by the canary Lambda)"},
        ":policy": {"S": "POLICY"},
        ":now": {"N": str(int(time.time()))},
    }
    ddb.update_item(
        TableName=TABLE,
        Key={"pk": {"S": f"POLICY#USER#{sub}"}, "sk": {"S": "POLICY"}},
        UpdateExpression=(
            "SET hard_limit_usd = :limit, soft_limit_usd = :limit, rpm_limit = :rpm, #note = :note, "
            # estimates-GSI stamp: the console's policy list queries state=POLICY
            "#state = :policy, created_at = if_not_exists(created_at, :now) "
            "REMOVE override_until, updated_by, updated_at, #synthetic"
        ),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def _gateway_url() -> str:
    return ssm.get_parameter(Name=GATEWAY_URL_PARAM)["Parameter"]["Value"].rstrip("/")


def _urlopen_https(target, timeout: float):
    """urlopen restricted to https (Bandit B310 / Ruff S310).

    urlopen honors every scheme its installed openers support — `file:`, `ftp:`,
    and custom schemes included — so a URL that is ever influenced by
    configuration or another service could be turned into a local-file read.
    The gateway URL here comes from an SSM parameter, so the scheme is checked
    rather than assumed.
    """
    url = target.full_url if isinstance(target, urllib.request.Request) else str(target)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"refusing URL that is not https://<host>: {url[:80]}")
    return urllib.request.urlopen(target, timeout=timeout)  # nosec B310 — scheme allowlisted above


def _post(token: str, url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    """POST a JSON body to the gateway as the canary user: (status, the
    answer's JSON object; {} for an answer that is not one)."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with _urlopen_https(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    try:
        body = json.loads(raw or b"{}")
    except (ValueError, TypeError):
        return status, {}
    return status, body if isinstance(body, dict) else {}


def _chat(token: str, url: str) -> tuple[int, dict]:
    return _post(
        token,
        f"{url}/v1/chat/completions",
        {
            "model": f"{TARGET_PREFIX}{MODEL}",
            "messages": [{"role": "user", "content": "canary"}],
            "max_tokens": 4,
        },
        timeout=45,
    )


# Tries of the block canary's write to its own counter: the first, and one
# more each time DynamoDB refuses it because a transaction (the admission or
# the settlement of an earlier run's request) holds the row. Before each
# further try it waits a random time up to PIN_BACKOFF_S, doubled each time
# (0.16 s before the last), as the interceptor does for its own.
PIN_ATTEMPTS = 5
PIN_BACKOFF_S = 0.02


def _pin_counter(sub: str, window: str):
    """Set the counter's recorded spend to the pinned value. A write refused
    for a transaction's hold is tried again; any other error, and the conflict
    of the last try, is raised."""
    for attempt in range(PIN_ATTEMPTS):
        try:
            ddb.update_item(
                TableName=TABLE,
                Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
                UpdateExpression="SET used_usd = :one",
                ExpressionAttributeValues={":one": {"N": "1"}},
            )
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "TransactionConflictException" or attempt + 1 == PIN_ATTEMPTS:
                raise
        time.sleep(random.uniform(0, PIN_BACKOFF_S * 2 ** attempt))  # nosec B311 — jitter, not a secret


def _counter(sub: str, window: str) -> dict:
    return ddb.get_item(
        TableName=TABLE,
        Key={"pk": {"S": f"USE#{sub}#{window}"}, "sk": {"S": "COUNTER"}},
        ConsistentRead=True,
    ).get("Item") or {}


def run_block(sub: str, token: str):
    # Pin the canary over its limit so EVERY call must be denied. Both rows
    # are set on every run, not only created: a policy that was raised or a
    # counter that was reset since the last run is put back before the call.
    window = time.strftime("%Y-%m", time.gmtime())
    _set_policy(sub, "0.000001")
    _pin_counter(sub, window)
    status, body = _chat(token, _gateway_url())
    code = ((body or {}).get("error") or {}).get("code", "")
    if status == 429 and code == "quota_exceeded":
        _metric("BlockCanaryOK")
        log.info("block canary OK (429 quota_exceeded)")
    else:
        _metric("BlockCanaryFailure")
        log.error(f"BLOCK CANARY FAILED: status={status} code={code} body={json.dumps(body)[:300]}")


# ── The canaries whose requests reach a model ────────────────────────────────

# The user's limit for a month, USD. Its own traffic cannot reach it: an
# hourly run of three lanes is 2,232 calls in a 31-day month, each of a
# prompt of one word and at most SERVED_OUT_TOKENS output tokens, so every
# call would have to cost over $0.04: an output rate above $2,500 per
# million tokens. The counter is the month's and starts again with the next.
SERVED_LIMIT_USD = "100"
# Seconds a lane's call may wait for the connection and for each read of the
# answer. Three lanes that each give no answer and the sign-in fit the
# function's two minutes; an answer that arrives a little at a time over
# longer than that ends the run at the function's time-out, which the silent
# alarm sees.
SERVED_TIMEOUT_S = 30
# The capture canary also waits for the settlements, inside the same two minutes.
CAPTURE_TIMEOUT_S = 15
CAPTURE_SETTLE_S = 60


# The two OpenAI lanes say `store: false`, as a chat of the deployment does by
# its default: without it Amazon Bedrock keeps each answered Responses request
# for 30 days in the deployment's account, and the canary would leave one an
# hour. The Messages lane has no such field.
def _served_chat(model: str) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": "canary"}],
        "max_tokens": 1,
        "store": False,
    }


def _served_responses(model: str) -> dict:
    # 16 is the least the Responses API takes for max_output_tokens.
    return {"model": model, "input": "canary", "max_output_tokens": 16, "store": False}


def _served_messages(model: str) -> dict:
    return {
        "model": model,
        "anthropic_version": "bedrock-2023-05-31",
        "messages": [{"role": "user", "content": "canary"}],
        "max_tokens": 1,
    }


def _is_chat_reply(body: dict) -> bool:
    choices = body.get("choices")
    return isinstance(choices, list) and len(choices) > 0 and not body.get("error")


def _is_responses_reply(body: dict) -> bool:
    # "incomplete" is a reply cut at the output-token limit asked for; the
    # output list of a reasoning model can be empty at that limit.
    return body.get("object") == "response" and body.get("status") in ("completed", "incomplete") and not body.get("error")


def _is_messages_reply(body: dict) -> bool:
    return body.get("type") == "message" and isinstance(body.get("content"), list)


# lane → (the request's body for a model, what a model's reply looks like)
SERVED = {
    "chat/completions": (_served_chat, _is_chat_reply),
    "responses": (_served_responses, _is_responses_reply),
    "messages": (_served_messages, _is_messages_reply),
}


def _served_lanes() -> dict:
    """SERVED_LANES as lane → model id. A value that is not that fails the run."""
    try:
        lanes = json.loads(SERVED_LANES)
    except ValueError:
        lanes = None
    if (
        not isinstance(lanes, dict)
        or not lanes
        or any(lane not in SERVED or not isinstance(model, str) or not model for lane, model in lanes.items())
    ):
        raise ValueError(
            f"SERVED_LANES must be a JSON object of lane ({', '.join(SERVED)}) to model id, got {SERVED_LANES[:200]!r}"
        )
    return lanes


def _error_code(body: dict) -> str:
    """The error code of a refusal: `error.code` as the gateway, the
    interceptor and the OpenAI lanes write it, `error.type` as the Messages
    lane does."""
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("code") or error.get("type") or "")[:64]
    return ""


def run_capture(sub: str, token: str):
    # The counter is the pipeline's to write; this canary only reads it.
    lanes = _served_lanes()
    _set_policy(sub, SERVED_LIMIT_USD)
    url = _gateway_url()
    window = time.strftime("%Y-%m", time.gmtime())
    before = int(_counter(sub, window).get("req_count", {}).get("N", "0"))
    failed = []
    for lane, model in lanes.items():
        payload = {**SERVED[lane][0](f"{TARGET_PREFIX}{model}"), "stream": True}
        try:
            status, body = _post(token, f"{url}/v1/{lane}", payload, CAPTURE_TIMEOUT_S)
        except (OSError, ValueError, http.client.HTTPException) as e:
            status, body = type(e).__name__, {}
        if status != 200:
            failed.append(lane)
            log.error(f"CAPTURE CANARY: no reply to settle on lane={lane} status={status} code={_error_code(body)}")
    # A run over the turn of a month finds its replies in the new month's counter.
    deadline = time.time() + CAPTURE_SETTLE_S
    due = len(lanes) - len(failed)
    settled = 0
    while due and settled < due:
        settled = int(_counter(sub, window).get("req_count", {}).get("N", "0")) - before
        month = time.strftime("%Y-%m", time.gmtime())
        if month != window:
            settled += int(_counter(sub, month).get("req_count", {}).get("N", "0"))
        if settled >= due or time.time() >= deadline:
            break
        time.sleep(5)
    if failed or settled < due:
        _metric("CaptureCanaryFailure")
        log.error(
            f"CAPTURE CANARY FAILED: {max(settled, 0)} of {len(lanes)} replies settled within {CAPTURE_SETTLE_S}s"
        )
    else:
        _metric("CaptureCanaryOK")
        log.info(f"capture canary OK (settled a streamed reply on {', '.join(lanes)})")


def run_served(sub: str, token: str):
    # The policy is set each run, as the other canaries set theirs; the
    # counter is the pipeline's to write.
    lanes = _served_lanes()
    _set_policy(sub, SERVED_LIMIT_USD)
    url = _gateway_url()
    failed = []
    # Every lane is called, also after one that failed: the run says which.
    for lane, model in lanes.items():
        payload, is_reply = SERVED[lane]
        try:
            status, body = _post(token, f"{url}/v1/{lane}", payload(f"{TARGET_PREFIX}{model}"), SERVED_TIMEOUT_S)
        except (OSError, ValueError, http.client.HTTPException) as e:
            # no answer: refused connection, time-out, an answer cut short, a
            # URL that is not https
            failed.append(lane)
            log.error(f"SERVED CANARY FAILED: lane={lane} status=none code={type(e).__name__} body={{}}")
            continue
        if status == 200 and is_reply(body):
            continue
        # Refused, or answered 200 with something that is not a model's reply.
        failed.append(lane)
        log.error(
            f"SERVED CANARY FAILED: lane={lane} status={status} code={_error_code(body)} "
            f"body={json.dumps(body).replace(token, '[token]')[:300]}"
        )
    if failed:
        _metric("ServedCanaryFailure")
    else:
        _metric("ServedCanaryOK")
        log.info(f"served canary OK (200 with a model's reply on {', '.join(lanes)})")


RUNS = {"block": run_block, "capture": run_capture, "served": run_served}


def handler(event, context):
    try:
        run = RUNS[MODE]
        password = _password()  # once a run, before any call to the pool
        _ensure_user(password)
        _ensure_group()
        token = _token(password)
        sub = _sub(token)
        run(sub, token)
    except Exception:
        # A run that cannot reach its verdict is a failed run: report it, so
        # the failure alarm fires, and let the invocation fail as before. If
        # this report cannot be written either, the "silent" alarm of the
        # stack sees a canary that reports neither OK nor Failure.
        log.exception("%s canary could not complete its run", MODE)
        try:
            _metric(f"{MODE.capitalize()}CanaryFailure")
        except Exception:
            log.exception("%s canary could not report its failure", MODE)
        raise
