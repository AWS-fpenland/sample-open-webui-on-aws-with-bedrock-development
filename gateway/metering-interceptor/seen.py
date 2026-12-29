# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
What a reply has shown so far, counted without the provider's usage.

The provider reports a reply's usage at its end, so a reply that is cut before
it reports none. The interceptor counts the text of each batch as it passes,
and that count is what such a reply is charged from (docs/METERING.md, "What a
stopped reply costs").

The count is of characters, made into tokens by a divisor that is above what
ordinary text has per token: it is meant to stay at or under the provider's own
count, never above it. Nothing here reads the network or keeps any text.
"""

import json
import re

# One token, in units. A Chinese, Japanese or Korean character is WIDE units
# (3.3 characters a token), any other NARROW (6).
UNITS_PER_TOKEN = 30
NARROW, WIDE = 5, 9

_WIDE = re.compile(
    "[ᄀ-ᇿ⺀-鿿ꥠ-꥿가-퟿豈-﫿＀-￯\U00020000-\U0003ffff]")
# A run of one character is few tokens however long it is: it counts as one
# character, as any run of white space does.
_RUN = re.compile(r"(.)\1{3,}", re.DOTALL)
# A long word can be one token ("telecommunications" is, in most models). Of a
# word in a script with spaces its letters 6 to 20 do not count, so that a word
# and its space are one token at most; what is longer is no ordinary word.
_WORD = re.compile("[A-Za-z\u00c0-\u10ff]{6,}")
WORD_LETTERS, WORD_END = 5, 20


def units(text) -> int:
    """The units of a text; 0 for anything that is not one."""
    if not isinstance(text, str) or not text:
        return 0
    lead = text[0].isspace() + (len(text) > 1 and text[-1].isspace())
    text = _RUN.sub(r"\1", " ".join(text.split()))
    uncounted = sum(min(len(word), WORD_END) - WORD_LETTERS for word in _WORD.findall(text))
    size = (len(text) + lead - uncounted) * NARROW
    if not text.isascii():
        size += (len(text) - len(_WIDE.sub("", text))) * (WIDE - NARROW)
    return size


def tokens(total_units: int) -> int:
    """Tokens of the counted text."""
    return total_units // UNITS_PER_TOKEN


# ── the request: the least its input can be ─────────────────────────────────

def _content(content) -> int:
    """A message's content: a string, or parts of which those with text count.
    An image, a file, an id or a signature does not."""
    if isinstance(content, str):
        return units(content)
    total = 0
    for part in content if isinstance(content, list) else []:
        if isinstance(part, str):
            total += units(part)
        elif isinstance(part, dict):
            total += units(part.get("text"))
            kind = part.get("type")
            if kind == "tool_result":  # Messages: what a tool answered
                total += _content(part.get("content"))
            elif kind == "tool_use":
                total += _values(part.get("input"))
    return total


def _values(value) -> int:
    """The strings in a tool call's arguments."""
    if isinstance(value, str):
        return units(value)
    if isinstance(value, dict):
        value = list(value.values())
    return sum(_values(v) for v in value) if isinstance(value, list) else 0


def _said(text: str) -> str:
    """An earlier answer without what the model showed of its reasoning: a chat
    template leaves that out of the prompt. By find and not by a pattern, whose
    time grows with the square of a text of tags that are never closed."""
    kept, at = [], 0
    while (start := text.find("<think>", at)) >= 0 and (end := text.find("</think>", start)) >= 0:
        kept.append(text[at:start])
        at = end + len("</think>")
    return "".join(kept) + text[at:]


def _dicts(value) -> list:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def request_tokens(body: dict, lane: str) -> int:
    """The least the input of a request can be, by the text in it."""
    total = _content(body.get("instructions" if lane == "responses" else "system"))
    items = body.get("input" if lane == "responses" else "messages")
    if isinstance(items, str):
        total += units(items)
    for item in _dicts(items):
        content = item.get("content")
        if item.get("role") == "assistant" and isinstance(content, str):
            content = _said(content)
        if item.get("type") != "reasoning":
            total += _content(content)
        total += _content(item.get("output"))  # Responses: what a tool answered
        total += units(item.get("arguments"))  # Responses: a tool call
        for call in _dicts(item.get("tool_calls")):  # chat completions: a tool call
            function = call.get("function")
            total += units(function.get("arguments")) if isinstance(function, dict) else 0
    for tool in _dicts(body.get("tools")):
        function = tool.get("function")
        total += units((function if isinstance(function, dict) else tool).get("description"))
    return tokens(total)


# ── the reply: what one event of a stream shows ─────────────────────────────

# The Responses events whose `delta` is text the model wrote. A summary of its
# reasoning is not: another count of tokens stands for that reasoning.
_RESPONSES_TEXT = frozenset({
    "response.output_text.delta", "response.refusal.delta", "response.reasoning_text.delta",
    "response.function_call_arguments.delta", "response.custom_tool_call_input.delta",
    "response.mcp_call_arguments.delta",
})
_MESSAGES_TEXT = {"text_delta": "text", "thinking_delta": "thinking", "input_json_delta": "partial_json"}


class Batch:
    """What the events of one batch show: `units` of text in `texts` events,
    whether the reply has begun, whether it has failed, the highest sequence
    number (Responses) and the usage reported at the start (Messages)."""

    def __init__(self, events: list, lane: str):
        self.units = self.texts = 0
        self.begun = self.failed = False
        self.sequence = self.start_usage = None
        read = {"responses": self._responses, "messages": self._messages}.get(lane, self._chat)
        for data in events:
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except ValueError:  # the chat lane's closing "[DONE]"
                    continue
            if isinstance(data, dict):
                read(data)

    def _text(self, *texts) -> None:
        size = sum(units(t) for t in texts)
        if size:
            self.begun = True
            self.units += size
            self.texts += 1

    def _chat(self, data: dict) -> None:
        self.failed |= bool(data.get("error"))
        for choice in _dicts(data.get("choices")):
            self.begun = True
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                continue
            calls = [c.get("function") for c in _dicts(delta.get("tool_calls"))]
            self._text(
                delta.get("content"), delta.get("refusal"),
                # one text under either name, or under both
                delta.get("reasoning_content") or delta.get("reasoning"),
                *(f.get("arguments") for f in calls if isinstance(f, dict)))

    def _responses(self, data: dict) -> None:
        kind = data.get("type")
        if not isinstance(kind, str):
            return
        number = data.get("sequence_number")
        if isinstance(number, int) and not isinstance(number, bool):
            self.sequence = max(number, self.sequence or 0)
        self.failed |= kind in ("response.failed", "error")
        self.begun |= kind.startswith("response.output_item.") or kind.endswith(".delta")
        if kind in _RESPONSES_TEXT:
            self._text(data.get("delta"))

    def _messages(self, data: dict) -> None:
        kind = data.get("type")
        self.failed |= kind == "error"
        if kind == "message_start":
            self.begun = True
            message = data.get("message")
            self.start_usage = message.get("usage") if isinstance(message, dict) else None
        elif kind in ("content_block_start", "content_block_delta", "content_block_stop"):
            self.begun = True
            delta = data.get("delta")
            if isinstance(delta, dict):
                self._text(*(delta.get(name) for part, name in _MESSAGES_TEXT.items() if part == delta.get("type")))
