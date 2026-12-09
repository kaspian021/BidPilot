"""Tiny, dependency-free helpers to read a JSON object out of an LLM answer.

Free models often wrap JSON in fences, add a sentence before it, or return
``{"action": …}`` followed by chatter. Every caller needs the same forgiving
parser, so it lives here instead of being copied into each module.
"""

from __future__ import annotations

import json
import re
from typing import Any


def parse_json_object(raw: str) -> dict[str, Any] | None:
    """Pull the first JSON object out of an LLM answer (fences, chatter, …)."""
    text = str(raw or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fenced.group(1)] if fenced else []
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def salvage_truncated_object(raw: str) -> dict[str, Any] | None:
    """Recover the *complete* leading pairs of a JSON object cut off mid-way.

    Models sometimes run out of output tokens inside a long free-text field
    (``finish_reason=length``) after having already written the fields that
    matter. A pair counts only when a comma follows it, i.e. it was finished, so
    a half-written value is never accepted. Use it for small decisions only,
    never for data that is stored or sent.
    """
    text = str(raw or "")
    start = text.find("{")
    if start == -1:
        return None
    body = text[start:]
    cuts: list[int] = []
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(body):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
        elif char == "," and depth == 1:
            cuts.append(index)
    for cut in reversed(cuts):
        try:
            data = json.loads(body[:cut] + "}")
        except ValueError:
            continue
        if isinstance(data, dict) and data:
            return data
    return None


__all__ = ["parse_json_object", "salvage_truncated_object"]
