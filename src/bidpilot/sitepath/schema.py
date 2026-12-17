"""Declarative, strictly validated description of a site's "submit a proposal" path.

A path is *data*, never code: it is learned once (by the first user's own LLM key),
stored on the bot's server and replayed for every user. Because it is shared, the
validator is deliberately paranoid — only a small closed set of operations, only
sane CSS selectors, only four value placeholders, and no secrets or personal data.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

SCHEMA_VERSION = 1
MAX_STEPS = 12
MAX_WAIT_MS = 5000
FIELD_NAMES = ("amount", "days", "description", "valid_days")
REQUIRED_FIELDS = ("amount", "description")
FIELD_KINDS = ("input", "textarea", "tinymce", "contenteditable", "iframe", "select")
STEP_OPS = ("click", "wait_visible", "wait_ms", "scroll_into_view", "check_limit")

# CSS-ish characters only: no braces/semicolons/angle brackets/backticks/backslashes.
_SELECTOR_OK = re.compile(r"""^[\w\s\-\.\#\[\]=:"'>\+~\*,\(\)\^\$\|/@%؀-ۿ]+$""")
_SELECTOR_BAD = re.compile(r"javascript:|data:|<|>\s*<|expression\(|url\(", re.I)
_TEXT_OK = re.compile(r"^[^\x00-\x1f<>{}`\\]{1,80}$")
# Anything that smells like a credential must never be stored in a shared path.
_SECRET_LIKE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|Bearer\s+[A-Za-z0-9._\-]{16,}|"
    r"\b\d{9,}:[A-Za-z0-9_\-]{30,}\b|password\s*[=:]|cookie\s*[=:]|token\s*[=:])",
    re.I,
)


class PlaybookError(ValueError):
    """The proposed path is unsafe or malformed."""


#: MUI class suffixes. A selector whose class stops in the middle of one of
#: them («MuiButton-contai») was cut off by the model and matches nothing.
_MUI_SUFFIXES = (
    "contained",
    "outlined",
    "text",
    "root",
    "primary",
    "secondary",
    "sizeLarge",
    "sizeMedium",
    "sizeSmall",
    "startIcon",
    "endIcon",
    "disabled",
    "focusVisible",
)
_MUI_CLASS_RE = re.compile(r"Mui[A-Za-z0-9]*(?:-[A-Za-z0-9]+)+")
_TRUNCATED_MIN = 4


def truncated_selector(value: str) -> str:
    """Return the cut-off part of a selector, or "" when it looks complete.

    A truncated class name silently matches nothing, so every learning round that
    reuses it is wasted. ``MuiButton-contai`` is the real production example.
    """
    text = value or ""
    for match in _MUI_CLASS_RE.finditer(text):
        token = match.group(0)
        for part in token.split("-")[1:]:
            low = part.lower()
            for suffix in _MUI_SUFFIXES:
                if low != suffix.lower() and len(low) >= _TRUNCATED_MIN and suffix.lower().startswith(low):
                    return token
    if re.search(r"[.#][\w-]+-$", text):
        return text[-40:]
    return ""


def check_selector(value: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > 200:
        raise ValueError("selector must be 1..200 characters")
    if not _SELECTOR_OK.match(value) or _SELECTOR_BAD.search(value):
        raise ValueError(f"selector has unsafe characters: {value[:40]!r}")
    if _SECRET_LIKE.search(value):
        raise ValueError("selector looks like it contains a secret")
    cut = truncated_selector(value)
    if cut:
        raise ValueError(f"selector is cut off mid-name ({cut!r}); give the complete class name")
    return value


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["click", "wait_visible", "wait_ms", "scroll_into_view", "check_limit"]
    selector: str | None = None
    ms: int | None = None
    #: A step marked optional never fails the run (e.g. a cookie banner).
    optional: bool = False
    note: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def _shape(self) -> Step:
        if self.op in ("click", "wait_visible", "scroll_into_view"):
            if not self.selector:
                raise ValueError(f"{self.op} needs a selector")
            self.selector = check_selector(self.selector)
        elif self.op == "wait_ms":
            if self.ms is None or not (0 < self.ms <= MAX_WAIT_MS):
                raise ValueError(f"wait_ms must be 1..{MAX_WAIT_MS}")
            self.selector = None
        else:
            self.selector = None
        return self


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    selector: str
    kind: Literal["input", "textarea", "tinymce", "contenteditable", "iframe", "select"] = "input"
    #: Optional hidden element that must hold the same text after typing (rich editors).
    mirror_selector: str | None = None

    @field_validator("selector")
    @classmethod
    def _sel(cls, v: str) -> str:
        return check_selector(v)

    @field_validator("mirror_selector")
    @classmethod
    def _mirror(cls, v: str | None) -> str | None:
        return check_selector(v) if v else None


class SuccessSpec(BaseModel):
    """Evidence that the bid really registered. At least one condition is required."""

    model_config = ConfigDict(extra="forbid")

    url_contains: list[str] = Field(default_factory=list, max_length=4)
    text_contains: list[str] = Field(default_factory=list, max_length=6)
    form_hidden: str | None = None

    @field_validator("url_contains", "text_contains")
    @classmethod
    def _texts(cls, v: list[str]) -> list[str]:
        for item in v:
            if not _TEXT_OK.match(item):
                raise ValueError(f"unsafe success text: {item[:30]!r}")
        return v

    @field_validator("form_hidden")
    @classmethod
    def _hidden(cls, v: str | None) -> str | None:
        return check_selector(v) if v else None

    @model_validator(mode="after")
    def _non_empty(self) -> SuccessSpec:
        if not (self.url_contains or self.text_contains or self.form_hidden):
            raise ValueError("success needs at least one condition")
        return self


class Playbook(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = SCHEMA_VERSION
    site: str
    #: Optional path (relative, same host) opened instead of the project URL.
    start_path: str | None = Field(default=None, max_length=200)
    steps: list[Step] = Field(default_factory=list, max_length=MAX_STEPS)
    fields: dict[str, FieldSpec]
    submit_selector: str
    success: SuccessSpec
    notes: str = Field(default="", max_length=400)
    origin: Literal["learned", "seed", "relearned"] = "learned"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    @field_validator("site")
    @classmethod
    def _site(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]{0,40}", v):
            raise ValueError("bad site key")
        return v

    @field_validator("start_path")
    @classmethod
    def _path(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if "://" in v or v.startswith("//") or not v.startswith("/") or not _TEXT_OK.match(v):
            raise ValueError("start_path must be a same-host relative path")
        return v

    @field_validator("submit_selector")
    @classmethod
    def _submit(cls, v: str) -> str:
        return check_selector(v)

    @field_validator("fields")
    @classmethod
    def _fields(cls, v: dict[str, FieldSpec]) -> dict[str, FieldSpec]:
        unknown = set(v) - set(FIELD_NAMES)
        if unknown:
            raise ValueError(f"unknown field names: {sorted(unknown)}")
        missing = [name for name in REQUIRED_FIELDS if name not in v]
        if missing:
            raise ValueError(f"missing required fields: {missing}")
        return v

    @field_validator("notes")
    @classmethod
    def _notes(cls, v: str) -> str:
        if _SECRET_LIKE.search(v):
            raise ValueError("notes look like they contain a secret")
        return v

    @model_validator(mode="after")
    def _no_secrets(self) -> Playbook:
        if _SECRET_LIKE.search(self.model_dump_json(exclude={"notes"})):
            raise ValueError("playbook contains secret-like text")
        return self

    def fingerprint(self) -> str:
        import hashlib

        body = self.model_dump_json(exclude={"created_at", "origin", "notes"})
        return hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]


def parse_playbook(data: Any, *, site: str | None = None) -> Playbook:
    """Validate untrusted data (LLM output or a file). Raises :class:`PlaybookError`."""
    if not isinstance(data, dict):
        raise PlaybookError("playbook must be a JSON object")
    data = dict(data)
    if site:
        data["site"] = site
    try:
        return Playbook.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = ".".join(str(p) for p in first.get("loc", ()))
        raise PlaybookError(f"{loc}: {first.get('msg')}") from exc
