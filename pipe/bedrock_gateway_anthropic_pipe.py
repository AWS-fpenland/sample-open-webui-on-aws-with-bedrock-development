# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# The part of the function `bedrock_gateway_anthropic` that is its own. Not a
# module by itself: pipe/bedrock_gateway_seed.py installs the Claude pipe's
# source (pipe/gateway_anthropic_pipe.py) with this file after it, so `Pipe`
# below starts as that pipe's class and ends as this one, and the names that
# file imports (aiohttp, json, log, os, time, uuid) are this file's too.
# Installed only where the deployment names an Amazon Bedrock Gateway
# (`bedrockGatewayId`, docs/AWS_DEPLOYMENT_GUIDE.md).
#
# What it takes from the Claude pipe: the translation between Chat
# Completions and the Messages API, the way to the signed-in person's OAuth
# token, and the sentences for an answer that is no reply and for a request
# that gets no answer. What is its own:
#
#   - Where it calls. The gateway's Anthropic address and nothing else:
#     <address>/v1/models for the list, <address>/v1/messages for a chat
#     (https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-send-requests.html).
#     The address is the task's BEDROCK_GATEWAY_ANTHROPIC_URL, read on every
#     call; no valve holds an address.
#   - Who calls. The signed-in person, with their own token, for the list as
#     for a chat. Nothing here signs a request with the task role and no
#     valve turns that on: without a token there is no list and no answer.
#   - What it lists. What the gateway answers that person, name for name.
#   - What a refused person reads. Never the gateway's answer as it came:
#     that answer can name the gateway by its ARN, with the account id of
#     the gateway's owner in it. For a limit of the gateway's, a sentence of
#     this file's; for anything else, the gateway's message with every ARN
#     and account id replaced, or the status alone where one could be left.
#     The answer itself goes to the task's log.

import asyncio
import datetime
import email.utils
import re
import sys

BEDROCK_GATEWAY_FUNCTION = "bedrock_gateway_anthropic"
# The header the Messages API takes its version in.
BEDROCK_GATEWAY_ANTHROPIC_VERSION = "2023-06-01"
# https://bedrock-runtime.<region>.amazonaws.com/gateway/<gateway id>/anthropic
_BEDROCK_GATEWAY_ADDRESS = re.compile(
    r"https://bedrock-runtime\.[a-z0-9-]+\.amazonaws\.com/gateway/gw_[A-Za-z0-9]+/anthropic"
)
# Open WebUI gives pipes() no argument. The request it lists models for is a
# local of the function that calls pipes(), and only that function's.
_LISTING_FUNCTION = "get_function_models"
_LISTING_FILE = "open_webui/functions.py"
# Seconds for the whole list, the token included. Never longer than Open
# WebUI gives one of its own connections (AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST).
_LIST_SECONDS = 10

# What a gateway's reply carries when one of its limits, of spend or of
# requests, refused the request
# (https://docs.aws.amazon.com/bedrock/latest/userguide/gateway-spend.html,
# "What happens when a limit is reached"): status 429, one code for both
# kinds in a header and at the start of the error's message, when the limit
# can first admit the request again (a time in the message, seconds in
# Retry-After), and the end of the limit's current window as Unix seconds in
# a header. The message names the limit and the gateway's ARN.
_REFUSAL_HEADER = "x-amzn-gateway-refusal"
_LIMIT_REFUSAL = "gateway_spending_limit_exceeded"
_RESET_HEADER = "x-amzn-gateway-limit-reset-at"
_LOGGED_HEADERS = ("x-amzn-gateway-", "x-amzn-requestid", "retry-after")
_REFUSAL_CODE = re.compile(r"\s*(gateway_[a-z0-9_]+)")
_RETRY_AFTER_TIME = re.compile(r"retry after (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?Z", re.IGNORECASE)
# What is never put on the page: an ARN (to the next space or quote, less
# the punctuation of the sentence around it) and twelve digits in a row,
# which is what an account id is. And what must not be left once those are
# replaced: an ARN written another way, or twelve digits of a longer run.
# A message that still has one is not shown.
_ARN = re.compile(r"(?<![a-z])arn:[^\s\"<>]*[^\s\"<>.,;:)']", re.IGNORECASE)
_ACCOUNT_ID = re.compile(r"(?<!\d)\d{12}(?!\d)")
_LEFT = re.compile(r"(?<![a-z])arn(?::|%3a|\\u003a)|\d{12}", re.IGNORECASE)
# Characters of the gateway's answer that are logged, and of its message that are shown.
_LOGGED_CHARACTERS = 4000
_SHOWN_CHARACTERS = 400

_BedrockMantlePipe = Pipe  # noqa: F821  (the class of the source this file follows)


def _bedrock_gateway_address() -> str:
    """The gateway's Anthropic address from the task's environment, or ''."""
    address = os.environ.get("BEDROCK_GATEWAY_ANTHROPIC_URL", "").strip().rstrip("/")  # noqa: F821
    return address if _BEDROCK_GATEWAY_ADDRESS.fullmatch(address) else ""


def _list_seconds() -> float:
    try:
        from open_webui.env import AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST as theirs
    except Exception:
        theirs = None
    if isinstance(theirs, (int, float)) and not isinstance(theirs, bool) and 0 < theirs < _LIST_SECONDS:
        return theirs
    return _LIST_SECONDS


def _listing_request(caller):
    """The request Open WebUI is listing models for, or None.

    `caller` is the frame that called pipes(). It is trusted for one thing
    only: when its code is get_function_models of open_webui/functions.py,
    its local `request` is the request of the person asking.
    """
    try:
        code = caller.f_code
        if code.co_name != _LISTING_FUNCTION:
            return None
        if not code.co_filename.replace("\\", "/").endswith("/" + _LISTING_FILE):
            return None
        request = caller.f_locals.get("request")
        from starlette.requests import Request

        return request if isinstance(request, Request) else None
    except Exception:
        return None


def _bedrock_gateway_answer(text: str):
    """(message, code) of the gateway's answer: the sentence in it
    (`error.message` in the shape of the Messages API or of OpenAI's, or
    `message` as AWS's own errors have it) and OpenAI's `error.code`. An
    answer that is not JSON is its own message; one that is JSON and holds
    no such sentence has none."""
    try:
        answer = json.loads(text)  # noqa: F821
    except (ValueError, TypeError, RecursionError):
        return text.strip(), ""
    if isinstance(answer, str):
        return answer.strip(), ""
    if not isinstance(answer, dict):
        return "", ""
    error = answer.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    found = [error.get("message") if isinstance(error, dict) else error]
    found += [answer.get(name) for name in ("message", "Message", "detail")]
    message = next((m.strip() for m in found if isinstance(m, str) and m.strip()), "")
    return message, code if isinstance(code, str) else ""


def _bedrock_gateway_limit_end(headers, message: str, now: float):
    """When the limit that refused admits a request again, as epoch
    seconds, or None: the time in the gateway's message first, then its
    Retry-After (seconds, or a date), then the end of the limit's window. A
    time that has passed, or is more than 400 days off, is not taken for
    one. `headers` has its names in lower case."""
    found = []
    in_message = _RETRY_AFTER_TIME.search(message)
    if in_message:
        try:
            at = datetime.datetime.strptime(in_message.group(1), "%Y-%m-%dT%H:%M:%S")
            # A part of a second counts as the whole of it: never before the time given.
            found.append(at.replace(tzinfo=datetime.timezone.utc).timestamp() + (1 if in_message.group(2) else 0))
        except ValueError:
            pass
    retry_after = str(headers.get("retry-after", "") or "").strip()
    try:
        found.append(now + float(retry_after))
    except ValueError:
        try:
            on_date = email.utils.parsedate_to_datetime(retry_after)
            if on_date.tzinfo is None:
                on_date = on_date.replace(tzinfo=datetime.timezone.utc)
            found.append(on_date.timestamp())
        except (TypeError, ValueError, IndexError, OverflowError):
            pass
    try:
        found.append(float(headers.get(_RESET_HEADER, "")))
    except (TypeError, ValueError):
        pass
    for at in found:
        if now <= at <= now + 400 * 86400:
            return at
    return None


def _bedrock_gateway_refusal(status: int, headers, text: str, now: float) -> str:
    """What a person reads when the gateway did not serve their chat. No
    ARN and no account id, whatever the gateway's answer holds. `headers`
    has its names in lower case."""
    message, code = _bedrock_gateway_answer(text)
    code = str(headers.get(_REFUSAL_HEADER, "") or "").strip() or code
    if not code:
        at_start = _REFUSAL_CODE.match(message)
        code = at_start.group(1) if at_start else ""
    if status == 429 and code == _LIMIT_REFUSAL:
        # One of the gateway's limits (an amount or a number of requests, for
        # a person, a group or everyone): its owner set it and only they
        # change it. Not the gateway's or a model's throttle, which are 429
        # under another code or none. Nothing of the gateway's message is in
        # the sentence but a time.
        sentence = "Your usage limit for this Amazon Bedrock Gateway is reached."
        end = _bedrock_gateway_limit_end(headers, message, now)
        if end is None:
            return f"{sentence} Try again later."
        if end - now < 120:
            return f"{sentence} It ends within two minutes."
        # To the minute, and never a minute before the limit ends.
        minute = datetime.datetime.fromtimestamp(-(-end // 60) * 60, datetime.timezone.utc)
        return f"{sentence} It ends at {minute:%Y-%m-%d %H:%M} UTC."
    # Replaced first and cut after, so that no cut makes an ARN one that is not seen.
    shown = _ACCOUNT_ID.sub("[account id]", _ARN.sub("[ARN]", message))
    if not shown or _LEFT.search(shown):
        return f"Bedrock Gateway error {status}."
    return f"Bedrock Gateway error {status}: {shown[:_SHOWN_CHARACTERS]}"


async def _bedrock_gateway_refused(resp) -> str:
    """The gateway's answer to the log; the sentence for the person back."""
    try:
        text = await resp.text()
    except Exception as e:
        text = f"(the answer could not be read: {e.__class__.__name__})"
    # Names in lower case: a header is the same header however it is written.
    headers = {str(k).lower(): v for k, v in (getattr(resp, "headers", None) or {}).items()}
    logged = {k: v for k, v in headers.items() if k.startswith(_LOGGED_HEADERS)}
    # The answer and those of its headers that say which limit and which
    # request. Nothing of the request this function sent, so not its token.
    log.warning(  # noqa: F821
        "%s: the gateway answered %s: %s %s",
        BEDROCK_GATEWAY_FUNCTION,
        resp.status,
        text[:_LOGGED_CHARACTERS],
        json.dumps(logged, sort_keys=True, default=str),  # noqa: F821
    )
    try:
        return _bedrock_gateway_refusal(resp.status, headers, text, time.time())  # noqa: F821
    except Exception as e:
        # Whatever the answer held, not a text of this file's making that could hold a part of it.
        log.warning("%s: the gateway's answer was not read (%s)", BEDROCK_GATEWAY_FUNCTION, e.__class__.__name__)  # noqa: F821
        return f"Bedrock Gateway error {resp.status}."


class Pipe(_BedrockMantlePipe):
    class Valves(BaseModel):  # noqa: F821
        # No address, no Region, no prefix and no switch to the task role:
        # the Claude pipe's valves of those names are not this function's.
        MAX_TOKENS_DEFAULT: int = Field(  # noqa: F821
            default=4096,
            description="max_tokens sent to the Messages API when the request does not set one.",
        )
        EMIT_USAGE: bool = Field(  # noqa: F821
            default=True,
            description="Emit a final OpenAI-shape usage chunk for per-response token display.",
        )

    def __init__(self):
        super().__init__()
        # Open WebUI puts this before each name pipes() gives.
        self.name = "Bedrock Gateway: "

    def _sigv4_headers(self, url: str, payload: bytes) -> dict:
        raise RuntimeError(f"{BEDROCK_GATEWAY_FUNCTION}: no request of this function is signed with the task role")

    # ------------------------------------------------------------------ #
    # the list: the gateway's answer to the person asking
    # ------------------------------------------------------------------ #

    async def pipes(self) -> list:
        # Read before anything is awaited: until then the frame that called
        # pipes() is the one that awaits it.
        caller = sys._getframe(1)
        request = _listing_request(caller)
        if request is None:
            log.warning(  # noqa: F821
                "%s: no models listed: pipes() was called by %s in %s, not by %s in %s with its request. "
                "After an Open WebUI upgrade, see 'Connections for an Amazon Bedrock Gateway' in "
                "docs/AWS_DEPLOYMENT_GUIDE.md.",
                BEDROCK_GATEWAY_FUNCTION,
                caller.f_code.co_name,
                caller.f_code.co_filename,
                _LISTING_FUNCTION,
                _LISTING_FILE,
            )
            del caller
            return []
        del caller
        seconds = _list_seconds()
        try:
            return await asyncio.wait_for(self._gateway_models(request, seconds), timeout=seconds)
        except Exception as e:
            # The class only: nothing of the request, so no token.
            log.warning("%s: no models listed (%s)", BEDROCK_GATEWAY_FUNCTION, e.__class__.__name__)  # noqa: F821
            return []

    async def _gateway_models(self, request, seconds: float) -> list:
        address = _bedrock_gateway_address()
        if not address:
            log.warning(  # noqa: F821
                "%s: no models listed: BEDROCK_GATEWAY_ANTHROPIC_URL is not a gateway's address in this task",
                BEDROCK_GATEWAY_FUNCTION,
            )
            return []
        user_id = getattr(getattr(getattr(request, "state", None), "user", None), "id", None)
        if not user_id:
            return []
        # A person with no OAuth session (a local password) has no token for
        # the gateway and so no list. Nothing is kept between two people.
        bearer = await self._user_bearer({"id": user_id}, request)
        if not bearer:
            return []
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=seconds))  # noqa: F821
        try:
            resp = await session.get(
                f"{address}/v1/models",
                headers={"Authorization": f"Bearer {bearer}", "anthropic-version": BEDROCK_GATEWAY_ANTHROPIC_VERSION},
                # The gateway's host and no other: an answer that points elsewhere is not followed.
                allow_redirects=False,
            )
            if resp.status != 200:
                log.warning(  # noqa: F821
                    "%s: no models listed: the gateway answered %s", BEDROCK_GATEWAY_FUNCTION, resp.status
                )
                return []
            listed = (await resp.json()).get("data") or []
        finally:
            await session.close()
        out = []
        for model in listed:
            model_id = model.get("id") if isinstance(model, dict) else None
            if isinstance(model_id, str) and model_id:
                name = model.get("display_name")
                out.append({"id": model_id, "name": name if isinstance(name, str) and name else model_id})
        return out

    # ------------------------------------------------------------------ #
    # a chat: the Messages API under the gateway's Anthropic address
    # ------------------------------------------------------------------ #

    async def pipe(self, body: dict, __user__: dict | None = None, __metadata__: dict | None = None, __request__=None):
        address = _bedrock_gateway_address()
        if not address:
            raise Exception(
                "This deployment names no Amazon Bedrock Gateway (bedrockGatewayId): "
                "the models of this function are not served."
            )
        bearer = await self._user_bearer(__user__ or {}, __request__) if __request__ is not None else None
        if not bearer:
            raise Exception(
                "The Amazon Bedrock Gateway is called with your own sign-in: sign in with SSO to use this model."
            )

        model_id = body.get("model", "")
        model_id = model_id.split(".", 1)[1] if "." in model_id else model_id  # strip "{function_id}."
        stream = bool(body.get("stream", False))
        payload = self._to_messages_payload(model_id, body)
        # The version goes in the header here, not in the body.
        payload.pop("anthropic_version", None)
        data = json.dumps(payload).encode()  # noqa: F821
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer}",
            "anthropic-version": BEDROCK_GATEWAY_ANTHROPIC_VERSION,
        }

        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600, connect=15))  # noqa: F821
        try:
            no_answer = None
            try:
                resp = await session.post(f"{address}/v1/messages", data=data, headers=headers, allow_redirects=False)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:  # noqa: F821
                no_answer = _no_answer(BEDROCK_GATEWAY_FUNCTION, e)  # noqa: F821
            if no_answer:
                # Nothing of the client's error, whose text can hold the
                # gateway's address: raised here, so that the chat's error
                # does not hold that error either.
                raise Exception(f"Bedrock Gateway error: {no_answer}")
            if resp.status != 200:
                raise Exception(await _bedrock_gateway_refused(resp))
            if not stream:
                answer = await _messages_answer(resp, BEDROCK_GATEWAY_FUNCTION)  # noqa: F821
                if answer is None:
                    raise Exception(f"Bedrock Gateway error 200: {_NO_REPLY}")  # noqa: F821
                reply = self._openai_response(answer, model_id)
                await session.close()
                return reply
        except BaseException:
            # Every way out but a stream handed back, a cancelled chat too
            # (asyncio.CancelledError is no Exception).
            await session.close()
            raise

        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"  # noqa: F821
        return self._bedrock_gateway_stream(session, resp, cid, model_id)

    async def _bedrock_gateway_stream(self, session, resp, cid: str, model_id: str):
        """The Messages event stream as Chat Completions chunks: the Claude
        pipe's own translation, event for event."""
        # Input-side counts: message_start holds them; message_delta's usage
        # is cumulative and, where it holds one of them too, is the later word.
        input_usage = {}
        tool_index = -1
        events = 0  # events of the Messages API read
        start = ""  # the answer's first characters, kept until one is read
        text = False  # some text of the reply was handed on
        try:
            yield self._chunk(cid, model_id, {"role": "assistant", "content": ""})
            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", "ignore").strip()
                try:
                    event = json.loads(line[5:].strip()) if line.startswith("data:") else None  # noqa: F821
                except (ValueError, TypeError, RecursionError):
                    event = None
                # An event of the Messages API is an object with a `type`.
                if not (isinstance(event, dict) and isinstance(event.get("type"), str)):
                    if not events and len(start) < _ANSWER_LOGGED:  # noqa: F821
                        start += line[:_ANSWER_LOGGED] + " "  # noqa: F821
                    continue
                events += 1
                etype = event["type"]

                if etype == "error":
                    # The text so far stays; then the function's own sentence.
                    # Nothing of the event's message, which can name the gateway.
                    said = _cut_off(BEDROCK_GATEWAY_FUNCTION, "the Amazon Bedrock Gateway", line, event)  # noqa: F821
                    yield self._chunk(cid, model_id, {"content": f"\n\n{said}" if text else said})
                    return
                if etype == "message_start":
                    input_usage = dict((event.get("message", {}) or {}).get("usage", {}) or {})
                elif etype == "content_block_start":
                    block = event.get("content_block", {}) or {}
                    if block.get("type") == "tool_use":
                        tool_index += 1
                        call = {
                            "index": tool_index,
                            "id": block.get("id", ""),
                            "type": "function",
                            "function": {"name": block.get("name", ""), "arguments": ""},
                        }
                        yield self._chunk(cid, model_id, {"tool_calls": [call]})
                elif etype == "content_block_delta":
                    delta = event.get("delta", {}) or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        text = True
                        yield self._chunk(cid, model_id, {"content": delta["text"]})
                    elif delta.get("type") == "thinking_delta" and delta.get("thinking"):
                        yield self._chunk(cid, model_id, {"reasoning_content": delta["thinking"]})
                    elif delta.get("type") == "input_json_delta" and delta.get("partial_json"):
                        call = {"index": max(tool_index, 0), "function": {"arguments": delta["partial_json"]}}
                        yield self._chunk(cid, model_id, {"tool_calls": [call]})
                elif etype == "message_delta":
                    stop_reason = (event.get("delta", {}) or {}).get("stop_reason")
                    usage = event.get("usage", {}) or {}
                    if stop_reason:
                        yield self._chunk(cid, model_id, {}, self._finish(stop_reason))
                    if self.valves.EMIT_USAGE and usage.get("output_tokens") is not None:
                        for name in _INPUT_SIDE_COUNTS:  # noqa: F821
                            if usage.get(name) is not None:
                                input_usage[name] = usage[name]
                        yield {
                            "id": cid,
                            "object": "chat.completion.chunk",
                            "created": int(time.time()),  # noqa: F821
                            "model": model_id,
                            "choices": [],
                            "usage": self._openai_usage({**input_usage, "output_tokens": usage["output_tokens"]}),
                        }
            if not events:
                _no_event(BEDROCK_GATEWAY_FUNCTION, start)  # noqa: F821
                yield self._chunk(cid, model_id, {"content": f"Bedrock Gateway error 200: {_NO_REPLY}"})  # noqa: F821
        finally:
            # Also when the reader stops before the end (a chat stopped or
            # cancelled): the answer is let go of, then the session.
            try:
                resp.close()
            finally:
                await session.close()
