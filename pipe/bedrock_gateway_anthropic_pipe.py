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
# Completions and the Messages API, and the way to the signed-in person's
# OAuth token. What is its own:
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

import asyncio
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
            resp = await session.post(f"{address}/v1/messages", data=data, headers=headers, allow_redirects=False)
            if resp.status != 200:
                err = (await resp.text())[:400]
                raise Exception(f"Bedrock Gateway error {resp.status}: {err}")
            if not stream:
                try:
                    return self._openai_response(await resp.json(), model_id)
                finally:
                    await session.close()
        except Exception:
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
        try:
            yield self._chunk(cid, model_id, {"role": "assistant", "content": ""})
            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:].strip())  # noqa: F821
                except (ValueError, TypeError):
                    continue
                etype = event.get("type", "")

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
        finally:
            await session.close()
