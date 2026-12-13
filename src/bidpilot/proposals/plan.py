"""Decide and validate every value a proposal sends — before any click.

Ponisha rejects or punishes bad proposals (contact details are a ban risk),
so the amount, delivery days and text are computed and checked here, in plain
code with no browser. The browser flow only fills the values this module
accepted; a refused plan never reaches the submit button.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_MODE_FIXED = "fixed"
_MODE_PERCENT = "percent_of_budget"
_MODE_CLAMP = "clamp_to_budget"
_AMOUNT_MODES = (_MODE_FIXED, _MODE_PERCENT, _MODE_CLAMP)


@dataclass(frozen=True)
class ProposalSettings:
    """The site's ``proposal:`` block, with safe defaults."""

    amount_mode: str = _MODE_CLAMP
    fixed_amount: int = 0
    percent_of_budget: float = 0.8
    min_amount: int = 500_000
    max_amount: int = 200_000_000
    respect_project_range: bool = True
    default_days: int = 14
    max_days: int = 60
    description_template: str = ""
    description_max_chars: int = 1200
    min_description_chars: int = 40
    featured: bool = False
    featured_allowed: bool = False
    milestones: bool = False
    min_budget: int = 0
    max_bids_on_project: int = 0
    max_per_run: int = 0
    max_per_day: int = 0
    refuse_contact_details: bool = True

    @classmethod
    def from_settings(cls, settings: dict[str, Any] | None) -> ProposalSettings:
        cfg = dict(settings or {})
        amount = dict(cfg.get("amount") or {})
        days = dict(cfg.get("days") or {})
        description = dict(cfg.get("description") or {})
        limits = dict(cfg.get("limits") or {})
        validation = dict(cfg.get("validation") or {})
        mode = str(amount.get("mode") or _MODE_CLAMP).strip().lower()
        if mode not in _AMOUNT_MODES:
            mode = _MODE_CLAMP
        return cls(
            amount_mode=mode,
            fixed_amount=_int(amount.get("fixed"), 0),
            percent_of_budget=_float(amount.get("percent_of_budget"), 0.8),
            min_amount=_int(amount.get("min"), 500_000),
            max_amount=_int(amount.get("max"), 200_000_000),
            respect_project_range=bool(amount.get("respect_project_range", True)),
            default_days=_int(days.get("default"), 14),
            max_days=_int(days.get("max"), 60),
            description_template=str(description.get("template") or ""),
            description_max_chars=_int(description.get("max_chars"), 1200),
            min_description_chars=_int(validation.get("min_description_chars"), 40),
            featured=bool(cfg.get("featured", False)),
            featured_allowed=bool(cfg.get("featured_allowed", False)),
            milestones=bool(cfg.get("milestones", False)),
            min_budget=_int(limits.get("min_budget"), 0),
            max_bids_on_project=_int(limits.get("max_bids_on_project"), 0),
            max_per_run=_int(limits.get("max_per_run"), 0),
            max_per_day=_int(limits.get("max_per_day"), 0),
            refuse_contact_details=bool(validation.get("refuse_contact_details", True)),
        )


def _int(value: Any, default: int) -> int:
    try:
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float) -> float:
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _budget_bounds(project: Any) -> tuple[int | None, int | None]:
    budget = getattr(project, "budget", None)
    if budget is None or not getattr(budget, "is_known", False):
        return None, None
    low = getattr(budget, "lower", None) or getattr(budget, "min", None)
    high = getattr(budget, "upper", None) or getattr(budget, "max", None)
    return (int(low) if low else None), (int(high) if high else None)


def plan_amount(settings: ProposalSettings, project: Any, base_amount: int) -> int:
    """The amount to type into the form, following the configured rule."""
    low, high = _budget_bounds(project)
    reference = high or low or 0
    if settings.amount_mode == _MODE_FIXED and settings.fixed_amount > 0:
        amount = settings.fixed_amount
    elif settings.amount_mode == _MODE_PERCENT and reference:
        amount = int(round(reference * max(0.0, min(1.0, settings.percent_of_budget))))
    else:
        amount = int(base_amount or 0)
        if settings.amount_mode == _MODE_CLAMP and reference:
            if low:
                amount = max(amount, low)
            if high:
                amount = min(amount, high)
    if amount <= 0:
        amount = low or settings.min_amount
    if settings.min_amount > 0:
        amount = max(amount, settings.min_amount)
    if settings.max_amount > 0:
        amount = min(amount, settings.max_amount)
    if settings.respect_project_range:
        if low:
            amount = max(amount, low)
        if high:
            amount = min(amount, high)
    return max(0, int(amount))


def plan_days(settings: ProposalSettings, base_days: int | None) -> int:
    days = int(base_days or settings.default_days or 0)
    return max(0, days)


def render_description(
    settings: ProposalSettings, project: Any, fallback_text: str, *, name: str = ""
) -> str:
    """Fill the configured template (or use the generated text), then cap it."""
    template = settings.description_template.strip()
    if template:
        low, high = _budget_bounds(project)
        budget = _budget_text(low, high)
        skills = "، ".join(getattr(project, "skills", []) or [])
        text = template
        for key, value in (
            ("{title}", str(getattr(project, "title", "") or "")),
            ("{skills}", skills),
            ("{budget}", budget),
            ("{name}", name),
            ("{description}", str(getattr(project, "description", "") or "")[:600]),
        ):
            text = text.replace(key, value)
        source = text
    else:
        source = str(fallback_text or "")
    text = re.sub(r"\n{3,}", "\n\n", source).strip()
    cap = max(0, settings.description_max_chars)
    if cap and len(text) > cap:
        cut = text[:cap]
        boundary = cut.rfind(" ")
        text = (cut[:boundary] if boundary > cap * 0.6 else cut).rstrip()
    return text


def _budget_text(low: int | None, high: int | None) -> str:
    def fmt(value: int) -> str:
        return f"{value:,}".replace(",", "٬")

    if low and high:
        return f"از {fmt(low)} تا {fmt(high)} تومان"
    value = high or low
    return f"{fmt(value)} تومان" if value else "توافقی"


@dataclass
class ProposalPlan:
    """Every value the form will receive, plus why it must not be sent."""

    amount: int
    days: int
    description: str
    featured: bool = False
    milestones: bool = False
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def should_skip(settings: ProposalSettings, project: Any) -> str:
    """Persian reason to skip this project before it costs anything (empty = keep)."""
    raw = getattr(project, "raw", None) or {}
    bids = raw.get("project_bids_count")
    try:
        bids_count = int(bids)
    except (TypeError, ValueError):
        bids_count = 0
    if settings.max_bids_on_project > 0 and bids_count > settings.max_bids_on_project:
        return (
            f"این پروژه {bids_count} پیشنهاد دارد و از سقف {settings.max_bids_on_project} "
            "بیشتر است؛ پیشنهاد فرستاده نشد."
        )
    if settings.min_budget > 0:
        low, _high = _budget_bounds(project)
        if low is not None and low < settings.min_budget:
            return (
                f"بودجه‌ی اعلام‌شده ({low:,}) از حداقل {settings.min_budget:,} کمتر است؛ "
                "پیشنهاد فرستاده نشد."
            )
    return ""


def validate_plan(
    plan: ProposalPlan,
    settings: ProposalSettings,
    project: Any,
    *,
    already_bid: bool = False,
    extra_issues: Any = (),
) -> list[str]:
    """Refuse a submission when any value is unsafe or out of range."""
    errors: list[str] = []
    if already_bid:
        errors.append("قبلاً برای این پروژه پیشنهاد داده‌ای؛ پیشنهاد دوم فرستاده نمی‌شود.")
    low, high = _budget_bounds(project)
    if plan.amount <= 0:
        errors.append("مبلغ پیشنهاد تعیین نشده است.")
    if settings.min_amount > 0 and plan.amount < settings.min_amount:
        errors.append(f"مبلغ پیشنهاد از حداقل {settings.min_amount:,} تومان کمتر است.")
    if settings.max_amount > 0 and plan.amount > settings.max_amount:
        errors.append(f"مبلغ پیشنهاد از حداکثر {settings.max_amount:,} تومان بیشتر است.")
    if low is not None and plan.amount < low:
        errors.append(f"مبلغ پیشنهاد از کف بودجه‌ی پروژه ({low:,} تومان) کمتر است.")
    if high is not None and plan.amount > high:
        errors.append(f"مبلغ پیشنهاد از سقف بودجه‌ی پروژه ({high:,} تومان) بیشتر است.")
    if settings.min_budget > 0 and low is not None and low < settings.min_budget:
        errors.append(f"بودجه‌ی پروژه از حداقل تعیین‌شده ({settings.min_budget:,}) کمتر است.")
    if plan.days <= 0:
        errors.append("زمان تحویل صفر است؛ عدد درست وارد نشد.")
    if settings.max_days > 0 and plan.days > settings.max_days:
        errors.append(f"زمان تحویل از سقف {settings.max_days} روز بیشتر است.")
    text = (plan.description or "").strip()
    if not text:
        errors.append("متن پیشنهاد خالی است.")
    elif settings.min_description_chars > 0 and len(text) < settings.min_description_chars:
        errors.append(
            f"متن پیشنهاد کوتاه‌تر از {settings.min_description_chars} نویسه است."
        )
    # The site profile owns its own text rules (contact details, banned
    # phrases); the core only carries what the config asked for.
    if extra_issues:
        errors.extend(str(issue) for issue in extra_issues if str(issue).strip())
    if plan.featured and not settings.featured_allowed:
        errors.append("پیشنهاد ویژه در تنظیمات مجاز نشده است.")
    return errors


def build_plan(
    settings: ProposalSettings,
    project: Any,
    *,
    base_amount: int = 0,
    base_days: int | None = None,
    base_description: str = "",
    name: str = "",
    already_bid: bool = False,
    text_issues: Any = None,
) -> ProposalPlan:
    """Compute the values and collect every reason they must not be sent."""
    plan = ProposalPlan(
        amount=plan_amount(settings, project, base_amount),
        days=plan_days(settings, base_days),
        description=render_description(settings, project, base_description, name=name),
        featured=bool(settings.featured),
        milestones=bool(settings.milestones),
    )
    if settings.featured and not settings.featured_allowed:
        # Asking for the paid option without permission is refused, never sent
        # as a silent downgrade: the user must see that the config blocked it.
        plan.notes.append("پیشنهاد ویژه در config مجاز نشده است (featured_allowed=false).")
    if settings.milestones:
        plan.notes.append("پرداخت امن/مرحله‌ای روشن شد؛ به‌طور پیش‌فرض خاموش است.")
    extra = list(text_issues(plan.description)) if callable(text_issues) else []
    plan.errors = validate_plan(
        plan, settings, project, already_bid=already_bid, extra_issues=extra
    )
    return plan


__all__ = [
    "ProposalPlan",
    "ProposalSettings",
    "build_plan",
    "plan_amount",
    "plan_days",
    "render_description",
    "should_skip",
    "validate_plan",
]
