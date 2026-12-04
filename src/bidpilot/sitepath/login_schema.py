"""Declarative description of a site's *login* path (learned by AI, shared by all users).

It stores only the *shape* of the login — which values a person must provide (labels shown
to the user), which elements to fill and click — never any value. Like the proposal
playbook it is data, strictly validated, with a closed set of operations.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .schema import _SECRET_LIKE, _TEXT_OK, PlaybookError, check_selector

MAX_PHASES = 3
MAX_INPUTS = 4
INPUT_KINDS = ("identifier", "password", "otp", "extra")
_LABEL_OK = re.compile(r"^[^\x00-\x1f<>{}`\\]{2,70}$")


class LoginInput(BaseModel):
    """One value the *user* must supply (asked in Telegram)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["identifier", "password", "otp", "extra"]
    #: Persian text shown to the user, e.g. «شماره موبایل» / «رمز عبور» / «کد پیامکی».
    label: str
    selector: str
    secret: bool = False
    hint: str = Field(default="", max_length=120)

    @field_validator("label")
    @classmethod
    def _label(cls, v: str) -> str:
        v = v.strip()
        if not _LABEL_OK.match(v):
            raise ValueError("unsafe label")
        return v

    @field_validator("selector")
    @classmethod
    def _sel(cls, v: str) -> str:
        return check_selector(v)

    @field_validator("hint")
    @classmethod
    def _hint(cls, v: str) -> str:
        if v and not _LABEL_OK.match(v):
            raise ValueError("unsafe hint")
        return v

    @model_validator(mode="after")
    def _secret_kinds(self) -> LoginInput:
        # All login parameters (including phone/email/user identifiers) are
        # private user data; delete their Telegram messages after processing.
        self.secret = True
        return self


class LoginPhase(BaseModel):
    """One screen of the login: optional tab clicks, the inputs, then the submit button."""

    model_config = ConfigDict(extra="forbid")

    pre_clicks: list[str] = Field(default_factory=list, max_length=3)
    inputs: list[LoginInput] = Field(min_length=1, max_length=MAX_INPUTS)
    submit_selector: str

    @field_validator("pre_clicks")
    @classmethod
    def _clicks(cls, v: list[str]) -> list[str]:
        return [check_selector(item) for item in v]

    @field_validator("submit_selector")
    @classmethod
    def _submit(cls, v: str) -> str:
        return check_selector(v)


class LoginMethodOption(BaseModel):
    """One independently detected login method offered by a marketplace."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    label: str = Field(min_length=2, max_length=70)
    description: str = Field(default="", max_length=180)
    phases: list[LoginPhase] = Field(min_length=1, max_length=MAX_PHASES)
    logged_in_markers: list[str] = Field(default_factory=list, max_length=6)
    user_note: str = Field(default="", max_length=240)
    expects_more: bool = False

    @field_validator("label")
    @classmethod
    def _safe_label(cls, value: str) -> str:
        if not _LABEL_OK.match(value):
            raise ValueError("unsafe login method label")
        return value

    @field_validator("description")
    @classmethod
    def _safe_description(cls, value: str) -> str:
        if value and (
            len(value) > 180
            or any(ord(char) < 32 or char in "<>{}`\\" for char in value)
            or _SECRET_LIKE.search(value)
        ):
            raise ValueError("unsafe login method description")
        return value

    @field_validator("logged_in_markers")
    @classmethod
    def _safe_markers(cls, values: list[str]) -> list[str]:
        for value in values:
            if not _TEXT_OK.match(value):
                raise ValueError("unsafe login method marker")
        return values

    @field_validator("user_note")
    @classmethod
    def _safe_note(cls, value: str) -> str:
        if value and (
            len(value) > 240
            or _SECRET_LIKE.search(value)
            or any(ord(char) < 32 or char in "<>{}`\\" for char in value)
        ):
            raise ValueError("unsafe login method note")
        return value


class LoginPath(BaseModel):
    model_config = ConfigDict(extra="forbid")

    site: str
    #: Same-host path of the login page, e.g. "/login".
    login_path: str = Field(max_length=200)
    phases: list[LoginPhase] = Field(min_length=1, max_length=MAX_PHASES)
    #: Distinct methods discovered on the same login page (password, SMS, email, etc.).
    methods: list[LoginMethodOption] = Field(default_factory=list, max_length=4)
    active_method_id: str = ""
    #: Texts that appear only when logged in (all optional, any match counts).
    logged_in_markers: list[str] = Field(default_factory=list, max_length=6)
    #: Shown to the user before asking, e.g. "کد تأیید به موبایلت پیامک می‌شود".
    user_note: str = Field(default="", max_length=240)
    captcha: bool = False
    #: After the last known phase the site still wants something (e.g. an SMS code):
    #: the next screen is described live, by AI, and the path is completed after a proven login.
    expects_more: bool = False
    origin: Literal["learned", "seed", "relearned"] = "learned"
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    @field_validator("site")
    @classmethod
    def _site(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]{0,40}", v):
            raise ValueError("bad site key")
        return v

    @field_validator("login_path")
    @classmethod
    def _path(cls, v: str) -> str:
        if "://" in v or v.startswith("//") or not v.startswith("/") or not _TEXT_OK.match(v):
            raise ValueError("login_path must be a same-host relative path")
        return v

    @field_validator("logged_in_markers")
    @classmethod
    def _markers(cls, v: list[str]) -> list[str]:
        for item in v:
            if not _TEXT_OK.match(item):
                raise ValueError("unsafe marker")
        return v

    @field_validator("user_note")
    @classmethod
    def _note(cls, v: str) -> str:
        if v and _SECRET_LIKE.search(v):
            raise ValueError("note looks like a secret")
        return v

    @model_validator(mode="after")
    def _shape(self) -> LoginPath:
        for index, phase in enumerate(self.phases):
            kinds = [i.kind for i in phase.inputs]
            if len(set(kinds)) != len(kinds) and "extra" not in kinds:
                raise ValueError(f"phase {index + 1} repeats an input kind")
        if not any(i.kind in ("identifier", "otp") for p in self.phases for i in p.inputs):
            raise ValueError("a login needs an identifier or a one-time code")
        option_ids = [option.id for option in self.methods]
        if len(option_ids) != len(set(option_ids)):
            raise ValueError("login method ids must be unique")
        if self.active_method_id and self.active_method_id not in option_ids:
            raise ValueError("active login method is not in the discovered options")
        for option in self.methods:
            if not any(
                item.kind in ("identifier", "otp")
                for phase in option.phases
                for item in phase.inputs
            ):
                raise ValueError(f"login method {option.id} needs an identifier or OTP")
        if _SECRET_LIKE.search(self.model_dump_json(exclude={"user_note"})):
            raise ValueError("login path contains secret-like text")
        return self

    @property
    def method(self) -> str:
        kinds = {i.kind for p in self.phases for i in p.inputs}
        if "otp" in kinds and "password" in kinds:
            return "password+otp"
        return "otp" if "otp" in kinds else "password"

    def fingerprint(self) -> str:
        body = self.model_dump_json(exclude={"created_at", "origin", "user_note"})
        return hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]


def parse_login_path(data: Any, *, site: str | None = None) -> LoginPath:
    if not isinstance(data, dict):
        raise PlaybookError("login path must be a JSON object")
    data = dict(data)
    if site:
        data["site"] = site
    try:
        return LoginPath.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise PlaybookError(f"{'.'.join(str(p) for p in first.get('loc', ()))}: {first.get('msg')}") from exc
