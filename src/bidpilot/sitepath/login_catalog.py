"""Site-wide catalogue of login choices, kept separate from verified method routes."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .schema import _SECRET_LIKE, _TEXT_OK, PlaybookError, check_selector

_LABEL = re.compile(r"^[^\x00-\x1f<>{}`\\]{2,70}$")


class LoginMethodSummary(BaseModel):
    """Public, non-secret description of a method visible on a site's login page."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,32}$")
    label: str = Field(min_length=2, max_length=70)
    description: str = Field(default="", max_length=180)
    # Exact selector of a visible tab/button that activates this method.
    # Empty means the method is already the initially displayed login form.
    trigger_selector: str = ""

    @field_validator("label")
    @classmethod
    def safe_label(cls, value: str) -> str:
        value = value.strip()
        if not _LABEL.match(value):
            raise ValueError("unsafe login method label")
        return value

    @field_validator("description")
    @classmethod
    def safe_description(cls, value: str) -> str:
        if value and (
            any(ord(char) < 32 or char in "<>{}`\\" for char in value)
            or _SECRET_LIKE.search(value)
        ):
            raise ValueError("unsafe login method description")
        return value

    @field_validator("trigger_selector")
    @classmethod
    def safe_trigger(cls, value: str) -> str:
        value = value.strip()
        return check_selector(value) if value else ""


class LoginMethodCatalog(BaseModel):
    """A once-per-site inventory of login methods; it contains no executable form path."""

    model_config = ConfigDict(extra="forbid")

    site: str
    login_path: str = Field(max_length=200)
    methods: list[LoginMethodSummary] = Field(min_length=1, max_length=4)
    recommended_method_id: str
    recommendation_reason: str = Field(default="", max_length=180)
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))

    @field_validator("site")
    @classmethod
    def safe_site(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", value):
            raise ValueError("bad site key")
        return value

    @field_validator("login_path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        if "://" in value or value.startswith("//") or not value.startswith("/") or not _TEXT_OK.match(value):
            raise ValueError("login_path must be a same-host relative path")
        return value

    @field_validator("recommendation_reason")
    @classmethod
    def safe_reason(cls, value: str) -> str:
        if value and (
            len(value) > 180
            or _SECRET_LIKE.search(value)
            or any(ord(char) < 32 or char in "<>{}`\\" for char in value)
        ):
            raise ValueError("unsafe recommendation reason")
        return value

    @model_validator(mode="after")
    def validate_methods(self) -> LoginMethodCatalog:
        ids = [method.id for method in self.methods]
        if len(ids) != len(set(ids)):
            raise ValueError("login method ids must be unique")
        if self.recommended_method_id not in ids:
            raise ValueError("recommended method must be in the catalogue")
        # Exactly one method may be the form already shown on initial page load.
        # All other alternatives need a real, visible selector to activate them.
        if len(self.methods) > 1 and sum(not item.trigger_selector for item in self.methods) > 1:
            raise ValueError("each additional login method needs its own visible trigger selector")
        # Keep the recommended choice first so every client has a consistent order.
        if ids[0] != self.recommended_method_id:
            self.methods = [
                next(method for method in self.methods if method.id == self.recommended_method_id),
                *(method for method in self.methods if method.id != self.recommended_method_id),
            ]
        return self


def parse_login_catalog(data: Any, *, site: str | None = None) -> LoginMethodCatalog:
    if not isinstance(data, dict):
        raise PlaybookError("login method catalogue must be a JSON object")
    value = dict(data)
    if site:
        value["site"] = site
    try:
        return LoginMethodCatalog.model_validate(value)
    except Exception as exc:  # noqa: BLE001
        raise PlaybookError("invalid login method catalogue") from exc
