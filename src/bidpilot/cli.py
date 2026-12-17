"""Command line interface (Typer + Rich)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from . import deps as deps_mod
from .app import Application, build_application, configure_logging
from .config import AppConfig, get_secrets, load_config, reset_secret_cache
from .credentials import site_credentials
from .notifications.telegram import TelegramNotifier
from .onboarding import site_label
from .pricing.strategy import PricingConfig
from .proposals.generator import ProposalGenerator
from .settings_store import SettingsStore, get_store
from .sources import available_sources
from .text import to_persian_digits

log = logging.getLogger(__name__)

app = typer.Typer(
    add_completion=False, help="BidPilot — automated, human-quality bids for freelance marketplaces."
)
console = Console()

CONFIG_OPTION = typer.Option("config/config.yaml", "--config", "-c", help="مسیر فایل تنظیمات")


def _load(config_path: str) -> AppConfig:
    path = Path(config_path)
    if not path.exists():
        console.print(f"[yellow]فایل تنظیمات پیدا نشد: {path} — از پیش‌فرض‌ها استفاده می‌شود.[/yellow]")
    cfg = load_config(path)
    configure_logging(cfg.log_level)
    return cfg


def _site_settings(cfg: AppConfig, site: str) -> dict[str, Any]:
    """YAML defaults of a site, merged with whatever the user stored for it."""
    from .sources import get_source_class
    from .sources.html_market import load_yaml_settings, merge_settings

    cls = get_source_class(site)
    defaults: dict[str, Any] = {}
    config_file = getattr(cls, "config_file", None)
    if config_file:
        defaults = load_yaml_settings(Path(config_file))
    entry = cfg.source(site)
    merged = merge_settings(defaults, (entry.settings if entry else {}) or {})
    if not merged.get("base_url") and getattr(cls, "default_base_url", ""):
        merged["base_url"] = cls.default_base_url
    return merged


def _active_site(store: SettingsStore) -> str:
    from .onboarding import DEFAULT_SITE

    return str(store.get("marketplace.name") or DEFAULT_SITE)


def _run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------- basics
@app.command()
def version() -> None:
    """نمایش نسخه و مسیری که کد واقعاً از آن اجرا می‌شود."""
    from .runtime_info import install_info, python_version

    info = install_info()
    console.print(f"BidPilot [bold cyan]{info.version}[/bold cyan]")
    console.print(f"python {python_version()} — {escape(str(info.package_file.parent))}")
    if info.warning():
        console.print(f"[yellow]⚠️ {escape(info.warning())}[/yellow]")
        console.print(f"   رفع: [bold]{escape(info.fix_command())}[/bold]")


# ----------------------------------------------------------------- setup / bot
@app.command()
def setup(
    config: str = CONFIG_OPTION,
    stage: str | None = typer.Option(
        None,
        "--stage",
        help="فقط یک بخش: telegram | llm | market | profile | style | mode",
    ),
    status_only: bool = typer.Option(False, "--status", help="فقط نمایش وضعیت فعلی"),
) -> None:
    """راه‌اندازی گام‌به‌گام — بدون نیاز به .env و بدون دست‌زدن به فایل‌ها.

    همه‌ی پاسخ‌ها (توکن تلگرام، کلید هوش مصنوعی رایگان، حساب سایت، پروفایل، لحن)
    امن در data/settings.json ذخیره می‌شوند و بعداً از داخل تلگرام هم قابل تغییرند.
    """
    from .onboarding import STAGE_TITLES, run_terminal_wizard

    configure_logging("WARNING")
    store = get_store()
    if status_only:
        _print_settings_status(store)
        return
    if stage and stage not in STAGE_TITLES:
        raise typer.BadParameter(f"بخش نامعتبر است. یکی از: {', '.join(STAGE_TITLES)}")
    run_terminal_wizard(store, console, stages=[stage] if stage else None)
    console.print(f"\n[dim]محل ذخیره: {store.path}[/dim]")


@app.command()
def settings(
    action: str = typer.Argument("show", help="show | set | unset | path | sites | use"),
    key: str | None = typer.Argument(None, help="کلید نقطه‌ای، مثل proposal.tone"),
    value: str | None = typer.Option(None, "--value", "-v", help="مقدار برای set"),
    reveal: bool = typer.Option(False, "--reveal", help="نمایش کامل مقادیر حساس"),
    as_json: bool = typer.Option(False, "--json", help="تفسیر مقدار به‌عنوان JSON"),
) -> None:
    """مدیریت تنظیمات ذخیره‌شده (بدون .env)."""
    import json as _json

    store = get_store()
    action = action.strip().lower()
    if action == "path":
        console.print(str(store.path))
        return
    if action == "show":
        _print_settings_status(store, reveal=reveal)
        return
    if action == "sites":
        _print_sites(store)
        return
    if action == "use":
        from .onboarding import QuestionError, switch_site

        if not key:
            raise typer.BadParameter(
                "نام سایت را بده: bidpilot settings use ponisha  (ببین: bidpilot settings sites)"
            )
        try:
            active = switch_site(store, key)
        except QuestionError as exc:
            raise typer.BadParameter(str(exc)) from exc
        console.print(f"[green]سایت فعال شد:[/green] {active}")
        return
    if action in {"set", "unset"} and not key:
        raise typer.BadParameter('کلید را بده: bidpilot settings set proposal.tone -v "رسمی"')
    if action == "unset":
        removed = store.delete(key)  # type: ignore[arg-type]
        reset_secret_cache()
        console.print("[green]حذف شد.[/green]" if removed else "[yellow]کلیدی با این نام نبود.[/yellow]")
        return
    if action == "set":
        if value is None:
            raise typer.BadParameter("مقدار را با --value بده.")
        if as_json:
            try:
                parsed = _json.loads(value)
            except ValueError as exc:
                raise typer.BadParameter(f"مقدار JSON معتبر نیست: {exc}") from exc
        else:
            parsed = value
        store.set(key, parsed)  # type: ignore[arg-type]
        reset_secret_cache()
        console.print(f"[green]ذخیره شد:[/green] {key}")
        return
    raise typer.BadParameter("دستور نامعتبر. یکی از: show | set | unset | path | sites | use")


def _print_sites(store: SettingsStore) -> None:
    """One row per registered marketplace, with the active one marked."""
    from .onboarding import sites_overview

    table = Table(title="سایت‌های فریلنسری")
    table.add_column("سایت")
    table.add_column("فعال")
    table.add_column("ورود")
    table.add_column("وضعیت حساب")
    for row in sites_overview(store):
        table.add_row(
            row["label"],
            "🟢" if row["active"] else "—",
            row["method"],
            row["summary"],
        )
    console.print(table)
    console.print(
        "[dim]عوض کردن سایت فعال:[/dim] bidpilot settings use ponisha "
        "[dim]— یا از تلگرام:[/dim] /site ponisha"
    )


def _print_settings_status(store: SettingsStore, *, reveal: bool = False) -> None:
    from .onboarding import readiness

    state = readiness(store)
    table = Table(title="وضعیت راه‌اندازی")
    table.add_column("بخش")
    table.add_column("وضعیت")
    table.add_row("تلگرام", "✅ متصل" if state["telegram"] else "❌ توکن/chat_id ثبت نشده")
    table.add_row(
        "هوش مصنوعی",
        f"{'✅' if state['llm'] else '❌'} {state['llm_title']} — {state['llm_model']}",
    )
    table.add_row(
        "سایت فریلنسری",
        f"{'✅' if state['credentials'] else '❌'} {state['marketplace']}",
    )
    table.add_row("لحن", state["tone"] or "—")
    table.add_row("دستورهای سبک", "ثبت شده" if state["style"] else "—")
    table.add_row(
        "پروفایل",
        f"✅ {store.get('profile.full_name')}" if store.get("profile.full_name") else "❌ وارد نشده",
    )
    table.add_row("قیمت پیشنهادی", f"{state['bid_percent']}٪ بودجه‌ی کارفرما")
    table.add_row("حالت ارسال", "واقعی" if state["mode"] == "live" else "آزمایشی")
    table.add_row("راه‌اندازی", "کامل" if state["setup_completed"] else "ناتمام")
    console.print(table)

    rows = store.masked_items()
    if rows:
        details = Table(title=f"تنظیمات ذخیره‌شده — {store.path}")
        details.add_column("کلید")
        details.add_column("مقدار")
        for name, shown in rows:
            if reveal:
                raw = store.get(name)
                shown = str(raw)
            details.add_row(escape(name), escape(shown))
        console.print(details)


@app.command()
def bot(
    config: str = CONFIG_OPTION,
    with_runner: bool = typer.Option(False, "--run", help="همراه با رصد و ارسال خودکار در همین فرآیند"),
    interval: int | None = typer.Option(None, "--interval", help="فاصله بین دورها (ثانیه)"),
    source: list[str] | None = typer.Option(None, "--source", "-s", help="فقط این منابع"),
) -> None:
    """کنترل کامل ربات از تلگرام: راه‌اندازی، لحن، وضعیت و پیش‌نمایش.

    اگر توکن هنوز ذخیره نشده باشد، اول «bidpilot setup» را اجرا کن.
    """
    # bot --run doesn't pass through _load(), so set the configured root logger
    # here as well; otherwise the new INFO-level extraction traces may be hidden.
    try:
        logging_config = load_config(config, store=get_store())
        configure_logging(logging_config.log_level)
    except Exception as exc:
        configure_logging("INFO")
        log.warning("Could not load log-level setting (%s); using INFO", exc)

    async def main() -> None:
        from .bot import BotAPIError, build_bot

        store = get_store()
        token = get_secrets().telegram_bot_token or store.get("telegram.bot_token")
        if not token:
            console.print(
                "[red]توکن ربات تلگرام تنظیم نشده است.[/red]\n"
                "  [bold]bidpilot setup[/bold]  → سؤال‌ها را جواب بده\n"
                "  یا: [bold]bidpilot settings set telegram.bot_token -v <TOKEN>[/bold]"
            )
            raise typer.Exit(code=1)

        from .runtime_info import environment_line, install_info

        console.print(f"[dim]{escape(environment_line())}[/dim]")
        info = install_info()
        if info.warning():
            console.print(f"[yellow]⚠️ {escape(info.warning())}[/yellow]")
            console.print(f"   رفع: [bold]{escape(info.fix_command())}[/bold]")

        from .network import check_telegram, proxy_from_store

        proxy = proxy_from_store(store)
        if proxy:
            console.print(f"[dim]🔌 پروکسی: {escape(proxy)}[/dim]")
        reachable, telegram_detail = await check_telegram(str(token), proxy=proxy)
        if reachable:
            console.print(f"[green]تلگرام: {escape(telegram_detail)}[/green]")
        else:
            console.print(
                f"[yellow]⚠️ تلگرام در دسترس نیست: {escape(telegram_detail)}[/yellow]\n"
                "   در ایران api.telegram.org بدون VPN/پروکسی کار نمی‌کند. ربات تا وصل‌شدن "
                "دوباره تلاش می‌کند.\n"
                "   پروکسی: [bold]bidpilot settings set network.proxy http://127.0.0.1:10809[/bold]"
            )

        service = build_bot(str(token), store=store, config_path=config)
        automation = service.automation
        automation.interval = interval
        automation.sources = source
        tasks = [asyncio.create_task(service.run_forever(), name="telegram-bot")]
        if with_runner and not reachable:
            # never bid in the dark: the user asked to be told about every bid
            console.print(
                "[red]رصد خودکار شروع نشد.[/red] بدون تلگرام نمی‌توانی پیشنهادها را ببینی یا "
                "متوقف کنی، پس تا وصل‌شدن اتصال، چیزی ارسال نمی‌شود.\n"
                "  پس از وصل‌شدن، در تلگرام دکمه‌ی «🚀 شروع فعالیت» را بزن."
            )
        elif with_runner:
            ok, message = await automation.start()
            console.print(("[green]" if ok else "[red]") + message + "[/]")
        else:
            console.print(
                "[green]ربات فعال شد.[/green] در تلگرام /start را بزن؛ "
                "برای شروع ارسال پیشنهادها دکمه‌ی [bold]🚀 شروع فعالیت[/bold] (یا /run) را بزن. "
                "اگر می‌خواهی از همان لحظه‌ی روشن‌شدن شروع کند: "
                "[bold]bidpilot bot --run[/bold]"
            )

        try:
            await asyncio.gather(*tasks)
        except BotAPIError as exc:
            console.print(
                f"[red]اتصال به تلگرام برقرار نشد:[/red] {exc}\n"
                "توکن را بررسی کن: [bold]bidpilot settings set telegram.bot_token -v <TOKEN>[/bold]"
            )
            raise typer.Exit(code=1) from exc
        except (KeyboardInterrupt, asyncio.CancelledError):
            from . import obs

            obs.set_stop_reason("keyboard_interrupt")
        finally:
            if automation.running:
                await automation.stop()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.api.aclose()

    _run(main())


@app.command("sources")
def sources_cmd(config: str = CONFIG_OPTION) -> None:
    """لیست منابع (مارکت‌پلیس‌های) ثبت‌شده و فعال."""
    cfg = _load(config)
    table = Table(title="Sources")
    table.add_column("type")
    table.add_column("registered")
    table.add_column("enabled in config")
    registered = set(available_sources())
    configured = {s.type: s.enabled for s in cfg.sources}
    for name in sorted(registered | set(configured)):
        table.add_row(name, "✅" if name in registered else "—", "✅" if configured.get(name) else "—")
    console.print(table)


@app.command("site-scaffold")
def site_scaffold_cmd(site_id: str) -> None:
    """ساخت اسکلت مسیر اختصاصی برای سایتِ پذیرفته‌شده (بعد از تأیید در پنل ادمین)."""
    from pathlib import Path

    from . import sources as sources_pkg
    from .site_registry import get_site_registry
    from .site_requests import scaffold_site_package

    record = get_site_registry().get(site_id)
    if not record:
        console.print(f"[red]درخواستی با شناسه {site_id} پیدا نشد.[/red]")
        raise typer.Exit(1)
    if record.get("status") not in {"in_integration", "pending_review"}:
        console.print("[yellow]این درخواست در مرحلهٔ طراحی مسیر نیست.[/yellow]")
        raise typer.Exit(1)
    try:
        created = scaffold_site_package(record, Path(sources_pkg.__file__).parent)
    except FileExistsError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(1) from exc
    for path in created:
        console.print(f"✅ {path}")
    console.print("حالا آداپتر/کانفیگ را کامل کن، سپس در پنل ادمین «شروع آزمون» را بزن.")


@app.command("probe-page")
def probe_page_cmd(
    url: str,
    cookie: str = typer.Option("", "--cookie", help="اختیاری: هدر Cookie (چاپ نمی‌شود)"),
) -> None:
    """بررسی اینکه بودجه/قیمت یک صفحه در HTML سرور هست یا فقط بعد از اجرای جاوااسکریپت ساخته می‌شود."""
    import json as _json
    import re as _re

    import httpx

    headers = {"User-Agent": "Mozilla/5.0 BidPilot-probe", "Accept-Language": "fa-IR,fa;q=0.9"}
    if cookie:
        headers["Cookie"] = cookie
    resp = httpx.get(url, headers=headers, follow_redirects=True, timeout=30.0)
    html = resp.text
    console.print(f"وضعیت: {resp.status_code} — حجم HTML: {len(html)} نویسه — آدرس نهایی: {resp.url}")
    amounts = _re.findall(r"\d{1,3}(?:,\d{3})+\s*(?:تومان|ریال)?", html)
    console.print(f"مبلغ‌های متنی در HTML (مثل 60,000,000): {len(amounts)} → {sorted(set(amounts))[:8]}")
    m = _re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, _re.S)
    if not m:
        console.print("__NEXT_DATA__: ندارد (داده‌ها بعد از بارگذاری با API می‌آیند)")
        return
    try:
        data = _json.loads(m.group(1))
    except ValueError:
        console.print("__NEXT_DATA__: هست ولی JSON معتبر نیست")
        return
    console.print(f"__NEXT_DATA__: دارد ({len(m.group(1))} نویسه)")
    hits: list[tuple[str, object]] = []

    def walk(node, path=""):
        if isinstance(node, dict):
            for key, value in node.items():
                where = f"{path}.{key}" if path else str(key)
                if _re.search(r"budget|price|amount|cost|min|max|bid", str(key), _re.I) and isinstance(
                    value, (int, float, str)
                ):
                    hits.append((where, value))
                walk(value, where)
        elif isinstance(node, list):
            for i, value in enumerate(node[:30]):
                walk(value, f"{path}[{i}]")

    walk(data)
    for where, value in hits[:40]:
        console.print(f"  {where} = {str(value)[:60]}")
    if not hits:
        console.print("  هیچ فیلد شبیه بودجه/قیمت در __NEXT_DATA__ نیست.")


@app.command("check-form")
def check_form_cmd(
    project: str = typer.Option(..., "--project", "-p", help="نشانی کامل صفحه‌ی یک پروژه"),
    site: str | None = typer.Option(None, "--site", "-s", help="سایت (پیش‌فرض: سایت فعال)"),
    config: str = CONFIG_OPTION,
    headless: bool = typer.Option(True, "--headless/--headed", help="نمایش مرورگر"),
    timeout: int = typer.Option(45, "--timeout", help="مهلت بازشدن صفحه (ثانیه)"),
) -> None:
    """خواندن فرم پیشنهاد یک پروژه در مرورگر — بدون هیچ کلیک ثبت.

    فقط این چهار چیز چاپ می‌شود: نشانی صفحه، بازشدن پنجره، نام فیلدها و متن
    دکمه‌ی ثبت. دکمه‌ی نهایی هرگز فشرده نمی‌شود.

    مثال:
      python -m bidpilot check-form --site ponisha --project https://ponisha.ir/project/765971
    """
    from urllib.parse import urlsplit

    from . import form_check
    from .config import get_secrets
    from .sources import available_sources, create_source

    cfg = _load(config)
    name = site or _active_site(get_store())
    if name not in available_sources():
        raise typer.BadParameter(f"سایت «{name}» ثبت نشده است. یکی از: {', '.join(available_sources())}")
    target = (project or "").strip()
    parsed = urlsplit(target)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise typer.BadParameter("نشانی پروژه باید کامل و با https:// شروع شود.")
    settings = _site_settings(cfg, name)
    source = create_source(name, settings, cfg, get_secrets())
    base = urlsplit(str(getattr(source, "base_url", "") or "")).hostname or ""
    if base and (parsed.hostname or "").casefold() != base.casefold():
        raise typer.BadParameter(f"این نشانی به دامنه‌ی «{name}» ({base}) تعلق ندارد.")

    async def main() -> dict[str, Any]:
        try:
            return await form_check.collect_snapshot(
                target,
                source.site_profile,
                headless=headless,
                timeout_ms=max(10, int(timeout)) * 1000,
            )
        finally:
            await source.aclose()

    snapshot = _run(main())
    for line in form_check.report_lines(snapshot):
        console.print(line, markup=False)


@app.command("login")
def login_cmd(
    site: str | None = typer.Option(None, "--site", "-s", help="سایت (پیش‌فرض: سایت فعال)"),
    config: str = CONFIG_OPTION,
    headed: bool = typer.Option(True, "--headed/--headless", help="نمایش پنجرهٔ مرورگر"),
    user: str = typer.Option("local", "--user", help="شناسهٔ کاربر محلی برای جدا بودن فایل نشست"),
    timeout: int | None = typer.Option(None, "--timeout", help="مهلت ورود (ثانیه)"),
) -> None:
    """بازکردن صفحهٔ ورود واقعی سایت و ذخیرهٔ نشست پس از ورود خودِ کاربر.

    رمز، کد پیامکی و شماره هرگز خوانده یا ذخیره نمی‌شود؛ فقط کوکی/توکن نشست
    در پوشهٔ داده‌ها (git-ignored) برای همین کاربر نگه داشته می‌شود.

    مثال:
      python -m bidpilot login --site parscoders --headed
    """
    from .login_service import login_and_save

    cfg = _load(config)
    name = site or _active_site(get_store())
    if name not in available_sources():
        raise typer.BadParameter(f"سایت «{name}» ثبت نشده است. یکی از: {', '.join(available_sources())}")

    async def main():
        return await login_and_save(
            name,
            user,
            config=cfg,
            secrets=get_secrets(),
            store=get_store(),
            headed=headed,
            timeout_seconds=float(timeout) if timeout else None,
        )

    outcome = _run(main())
    console.print(outcome.message, markup=False)
    if outcome.ok:
        # soft_wrap: the path must stay copy-paste whole, never broken mid-word.
        console.print(f"مسیر فایل نشست: {outcome.storage_path}", markup=False, soft_wrap=True)
        console.print("رمز، کد پیامکی و شماره هرگز دیده نشد و ذخیره نشد.", markup=False)
    else:
        console.print("هیچ چیزی ذخیره نشد. می‌توانی دوباره تلاش کنی.", markup=False)
    from .login_log import login_log_path

    console.print(f"📎 لاگ کامل این ورود: {login_log_path()}", markup=False)
    if not outcome.ok:
        from .login_log import tail as login_tail

        lines = login_tail(6)
        if lines:
            console.print("آخرین وضعیت از لاگ:", markup=False)
            for line in lines:
                console.print(line, markup=False, soft_wrap=True)
        raise typer.Exit(code=1)


def _job_board_settings(cfg: AppConfig, name: str) -> dict[str, Any]:
    """YAML defaults of a job board, merged with the ``jobs`` entry in config."""
    from .sources.jobs_api import get_job_board_class, load_yaml, merge_settings

    cls = get_job_board_class(name)
    defaults = load_yaml(Path(cls.config_file))
    entry = cfg.job_source(name)
    merged = merge_settings(defaults, (entry.settings if entry else {}) or {})
    if not merged.get("base_url") and getattr(cls, "default_base_url", ""):
        merged["base_url"] = cls.default_base_url
    return merged


@app.command("jobs")
def jobs_cmd(
    site: str = typer.Option(..., "--site", "-s", help="سایت کاریابی (مثلاً jobvision)"),
    user: str | None = typer.Option(None, "--user", help="شناسهٔ تلگرام کاربر؛ پیش‌فرض: پروفایل مشترک"),
    limit: int = typer.Option(10, "--limit", "-n", help="حداکثر تعداد آگهی"),
    config: str = CONFIG_OPTION,
) -> None:
    """خواندن آگهی‌های یک سایت کاریابی و چاپ موارد هم‌خوان با مهارت‌های کاربر.

    فقط خواندن و امتیازدهی است؛ هیچ رزومه یا درخواستی ارسال نمی‌شود.
    هر آگهی در یک خط: عنوان | شرکت | شهر | نشانی | امتیاز | مهارت‌های هم‌خوان

    مثال:
      python -m bidpilot jobs --site jobvision --user 123456789 --limit 10
    """
    from .job_match import match_jobs, skills_for_user
    from .sources.jobs_api import available_job_boards, create_job_board

    cfg = _load(config)
    name = str(site or "").strip().lower()
    if name not in available_job_boards():
        raise typer.BadParameter(
            f"سایت کاریابی «{name}» ثبت نشده است. یکی از: {', '.join(available_job_boards())}"
        )
    entry = cfg.job_source(name)
    if entry is not None and not entry.enabled:
        raise typer.BadParameter(f"سایت کاریابی «{name}» در بخش jobs غیرفعال است.")

    store = get_store()
    from .profile_store import owner_chat_id

    user = user or owner_chat_id(store) or "local"
    skills = skills_for_user(store, user)
    if not skills:
        raise typer.BadParameter("اول مهارت‌هات رو ثبت کن؛ از «⚙️ تنظیمات پروفایل» در ربات یا bidpilot setup.")

    settings = _job_board_settings(cfg, name)
    board = create_job_board(name, settings)

    async def main():
        try:
            return await board.fetch_jobs(max(1, int(limit)))
        finally:
            await board.aclose()

    listings = _run(main())
    if not listings:
        console.print(
            "آگهی‌ای خوانده نشد. اگر سایت صفحهٔ بررسی ربات نشان داده باشد، فقط همان وضعیت لاگ شد.",
            markup=False,
        )
        return
    for item in match_jobs(listings, skills)[: max(1, int(limit))]:
        job = item.job
        console.print(
            f"{job.title} | {job.company or '-'} | {job.city or '-'} | {job.url} | {item.score} | "
            + (", ".join(item.matched) or "-"),
            markup=False,
            soft_wrap=True,
        )


@app.command("draft")
def draft_cmd(
    site: str | None = typer.Option(None, "--site", "-s", help="سایت (پیش‌فرض: سایت فعال)"),
    project: str = typer.Option(..., "--project", "-p", help="نشانی کامل صفحه‌ی پروژه"),
    user: str | None = typer.Option(None, "--user", help="شناسهٔ کاربر؛ پیش‌فرض: صاحب ربات"),
    copy: bool = typer.Option(False, "--copy", help="فقط متن آماده‌ی کپی (بدون رنگ و قاب)"),
    config: str = CONFIG_OPTION,
) -> None:
    """نوشتن یک پیش‌نویس فارسی چهاربخشی برای یک پروژه — بدون ارسال.

    متن ساده چاپ می‌شود تا همان را کپی کنی. زیر متن، مبلغ و روزها و اعتبار و
    درصدها هر کدام در یک خط برچسب‌دار می‌آیند. هیچ فرمی پر نمی‌شود و هیچ
    دکمه‌ای فشرده نمی‌شود.

    مثال:
      python -m bidpilot draft --site parscoders --project https://parscoders.com/project/621237 --copy
    """
    from .proposals.writer import suggest_price_and_time, write_draft
    from .sources import create_source

    cfg = _load(config)
    name = site or _active_site(get_store())
    if name not in available_sources():
        raise typer.BadParameter(f"سایت «{name}» ثبت نشده است. یکی از: {', '.join(available_sources())}")
    target = (project or "").strip()
    if not target:
        raise typer.BadParameter("نشانی پروژه را بده: --project https://…")
    settings = _site_settings(cfg, name)
    source = create_source(name, settings, cfg, get_secrets())

    async def main():
        try:
            projects = await source.fetch_projects()
            found = next(
                (
                    item
                    for item in projects
                    if target
                    in {str(getattr(item, "url", "") or ""), str(getattr(item, "external_id", "") or "")}
                    or str(getattr(item, "url", "") or "").rstrip("/") == target.rstrip("/")
                ),
                None,
            )
            if found is None:
                raise typer.BadParameter(
                    "این پروژه در فهرست فعلی سایت نبود. نشانی را چک کن یا کمی بعد دوباره تلاش کن."
                )
            enrich = getattr(source, "enrich_project", None)
            if callable(enrich):
                try:
                    found = await enrich(found)
                except Exception:  # noqa: BLE001 - the list card is enough
                    pass
            return found
        finally:
            await source.aclose()

    item = _run(main())
    from .profile_store import owner_chat_id, user_profile

    profile = user_profile(get_store(), user or owner_chat_id(get_store()) or "local")
    suggestion = suggest_price_and_time(item, settings, profile)
    bid = settings.get("bid") or {}
    try:
        draft = write_draft(
            item,
            profile,
            suggestion,
            valid_days=int(bid.get("valid_days") or 7),
            escrow_percent=int(bid.get("escrow_percent") or 0),
            guarantee_percent=int(bid.get("guarantee_percent") or 0),
            site=name,
        )
    except ValueError as exc:
        console.print(str(exc), markup=False)
        raise typer.Exit(code=1) from exc

    from .text import to_persian_digits

    console.print(draft.text, markup=False, soft_wrap=True)
    console.print("", markup=False)
    fields = [
        (
            "مبلغ",
            to_persian_digits(f"{draft.amount:,}".replace(",", "٬")) + " تومان"
            if draft.amount > 0
            else "ثبت نشده — خودت در فرم بگذار",
        ),
        ("مدت تحویل", to_persian_digits(f"{draft.days}") + " روز"),
        ("اعتبار پیشنهاد", to_persian_digits(f"{draft.valid_days}") + " روز"),
        ("سپرده", to_persian_digits(f"{draft.escrow_percent}") + "٪"),
        ("تضمین", to_persian_digits(f"{draft.guarantee_percent}") + "٪"),
    ]
    for label, value in fields:
        console.print(f"{label}: {value}", markup=False, soft_wrap=True)
    _ = copy  # both modes print plain text; the flag stays for a familiar command


@app.command()
def initdb(config: str = CONFIG_OPTION) -> None:
    """ساخت جدول‌های دیتابیس."""

    async def main() -> None:
        cfg = _load(config)
        application = build_application(cfg)
        await application.db.init()
        await application.db.dispose()
        console.print(f"[green]دیتابیس آماده شد:[/green] {cfg.database_url}")

    _run(main())


@app.command()
def deps(
    install: bool = typer.Option(False, "--install", help="بسته‌های نصب‌نشده را همین حالا نصب کن"),
) -> None:
    """بسته‌های اختیاری (مثل pypdf برای خواندن PDF رزومه) نصب هستند یا نه؟"""
    table = Table(title="Dependencies")
    table.add_column("بسته")
    table.add_column("وضعیت")
    table.add_column("برای چه")
    for dep in deps_mod.DEPENDENCIES:
        ok = deps_mod.has(dep.module)
        table.add_row(
            dep.package,
            "[green]OK[/green]" if ok else "[yellow]نصب نشده[/yellow]",
            escape(dep.why),
        )
    console.print(table)
    missing = deps_mod.missing()
    if not missing:
        return
    for dep in missing:
        console.print(f"[dim]{escape(deps_mod.install_command(dep.package))}[/dim]")
    if not install:
        console.print("\n[bold]bidpilot deps --install[/bold] همین کار را خودکار انجام می‌دهد.")
        return
    for dep in missing:
        console.print(f"[cyan]نصب {dep.package}…[/cyan]")
        ok, detail = deps_mod.install(dep.package)
        if ok:
            console.print(f"[green]{dep.package} نصب شد.[/green]")
        else:
            console.print(f"[red]نصب {dep.package} ناموفق بود.[/red]")
            if detail:
                console.print(f"[dim]{escape(detail)}[/dim]")
            raise typer.Exit(code=1)


@app.command()
def doctor(
    config: str = CONFIG_OPTION,
    fix: bool = typer.Option(False, "--fix", help="نسخه‌ی نصب‌شده‌ی قدیمی را با همین پوشه‌ی پروژه جایگزین کن"),
) -> None:
    """بررسی سلامت تنظیمات، کلیدها و دسترسی به منابع."""

    async def main() -> None:
        cfg = _load(config)
        application = build_application(cfg)
        await application.db.init()

        table = Table(title="Doctor")
        table.add_column("بررسی")
        table.add_column("وضعیت")
        table.add_column("توضیح")

        def row(name: str, ok: bool, detail: str = "") -> None:
            table.add_row(name, "[green]OK[/green]" if ok else "[red]FAIL[/red]", detail)

        profile = cfg.profile
        profile_issues = profile.problems()
        profile_ok = not profile_issues
        row(
            "پروفایل",
            profile_ok,
            f"{profile.full_name} | {profile.stack_short}" if profile_ok else "؛ ".join(profile_issues),
        )

        tg_ok = bool(application.secrets.telegram_bot_token and cfg.notifications.chat_ids)
        row("تلگرام", tg_ok, f"{len(cfg.notifications.chat_ids)} chat id")

        provider_key = application.secrets.llm_keys.get(cfg.llm.provider) or (application.secrets.llm_api_key)
        llm_ok = bool(cfg.llm.enabled and provider_key)
        row(
            "مدل زبانی",
            llm_ok,
            f"{cfg.llm.provider_title} — {cfg.llm.model}"
            if llm_ok
            else "کلید رایگان ثبت نشده → متن با قالب نوشته می‌شود (bidpilot setup)",
        )

        store = get_store()
        active_site = _active_site(store)
        creds = site_credentials(active_site, store)
        creds_ok = creds.ready or active_site == "mock"
        row(
            "حساب سایت",
            creds_ok,
            f"{site_label(active_site)} — " + (creds.summary if creds_ok else "در تلگرام /market وارد کن"),
        )
        row(
            "تنظیمات ذخیره‌شده",
            store.exists,
            str(store.path) if store.exists else "هنوز چیزی ذخیره نشده (bidpilot setup)",
        )

        row("حالت ارسال", True, "LIVE" if cfg.runtime.live else "DRY-RUN (پیشنهاد ارسال نمی‌شود)")

        from .runtime_info import install_info

        info = install_info()
        row(
            "نسخه‌ی در حال اجرا",
            not info.warning(),
            info.summary() + (f"\nراه‌حل: {info.fix_command()}" if info.warning() else ""),
        )

        has_pdf = deps_mod.has("pypdf")
        row(
            "خواندن PDF رزومه (pypdf)",
            has_pdf,
            "نصب است"
            if has_pdf
            else "نصب نیست → " + deps_mod.install_command("pypdf") + "  (یا bidpilot deps --install)",
        )

        missing_deps = deps_mod.missing()
        row(
            "بسته‌های اختیاری",
            not missing_deps,
            "همه نصب‌اند"
            if not missing_deps
            else "نصب نشده: " + "، ".join(dep.package for dep in missing_deps) + " → bidpilot deps --install",
        )

        for name, (ok, detail) in (await application.healthcheck()).items():
            row(f"منبع: {name}", ok, detail)

        await application.close()
        console.print(table)

        from .network import diagnose, proxy_from_store

        proxy = proxy_from_store(store)

        async def llm_probe() -> tuple[bool, str]:
            provider_name = str(getattr(cfg.llm, "provider", "") or "groq")
            key = application.secrets.llm_keys.get(provider_name) or application.secrets.llm_api_key
            if not key:
                return False, "کلید تنظیم نشده"
            from .llm_providers import LLMProvider, get_preset, is_reasoning_model, verify_provider

            preset = get_preset(provider_name)
            model = cfg.llm.model or preset.model
            return await verify_provider(
                LLMProvider(
                    id=preset.id,
                    base_url=cfg.llm.base_url or preset.base_url,
                    model=model,
                    api_key=str(key),
                    extra_headers=dict(preset.extra_headers),
                ),
                proxy=proxy,
                reasoning_effort="low" if is_reasoning_model(model) else "",
            )

        reach = await diagnose(
            token=str(application.secrets.telegram_bot_token or ""),
            llm_check=llm_probe,
            proxy=proxy,
        )
        row("تلگرام (اتصال)", bool(reach.telegram), reach.telegram_detail)
        row("هوش مصنوعی (اتصال)", bool(reach.llm), reach.llm_detail)
        row(
            "پروکسی",
            bool(proxy) or bool(reach.telegram and reach.llm),
            proxy or "تنظیم نشده — اگر در ایران هستی و هر دو خطا دادند: /proxy",
        )

        if info.warning():
            console.print(f"\n[yellow]⚠️ {escape(info.warning())}[/yellow]")
            if fix and info.project_root is not None:
                console.print("[dim]دارم همین پوشه را در پایتون فعلی نصب می‌کنم…[/dim]")
                ok, detail = deps_mod.install_editable(info.project_root)
                if ok:
                    console.print("[green]✅ نصب شد. حالا برنامه را دوباره اجرا کن.[/green]")
                else:
                    console.print(f"[red]نصب انجام نشد:[/red] {escape(detail)}")
                    console.print(f"   دستی: [bold]{escape(info.fix_command())}[/bold]")
            else:
                console.print("   رفع خودکار: [bold]bidpilot doctor --fix[/bold]")
                console.print(f"   یا دستی: [bold]{escape(info.fix_command())}[/bold]")

    _run(main())


@app.command()
def selftest(
    config: str = CONFIG_OPTION,
    source: str | None = typer.Option(None, "--source", "-s", help="فقط این منبع را تست کن"),
    limit: int = typer.Option(2, "--limit", help="حداکثر چند پروژه بررسی شود"),
    offline: bool = typer.Option(False, "--offline", help="بدون شبکه و بدون حساب: منبع آزمایشی + متن قالبی"),
    telegram_message: bool = typer.Option(
        True, "--telegram-message/--no-telegram-message", help="ارسال پیام تست به تلگرام"
    ),
    ai: bool = typer.Option(True, "--ai/--no-ai", help="فراخوانی واقعی مدل برای تست کلید"),
) -> None:
    """تست واقعی end-to-end: تلگرام، کلید هوش مصنوعی، دسترسی سایت و تولید یک پیشنهاد.

    هیچ پیشنهادی روی سایت ثبت نمی‌شود. برای تست بدون هیچ حساب واقعی از --offline استفاده کن.

    مثال‌ها:
      bidpilot selftest --offline          # فقط سلامت خود برنامه (بدون شبکه)
      bidpilot selftest                    # تست واقعی با همان تنظیمات ذخیره‌شده
      bidpilot selftest -s parscoders      # فقط پارس‌کدرز
      bidpilot selftest -s ponisha         # سایت دیگر، با حساب خودش
    """
    from .bot import BotAPIError, TelegramAPI
    from .config import Secrets, SourceConfig
    from .llm_providers import resolve_chain, verify_provider
    from .sources import available_sources

    if source and source not in available_sources():
        raise typer.BadParameter(f"سایت «{source}» ثبت نشده است. یکی از: {', '.join(available_sources())}")

    OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
    results: list[tuple[str, str, str]] = []

    def add(label: str, status: str, detail: str = "") -> None:
        results.append((label, status, detail))

    async def main() -> None:
        cfg = _load(config)
        store = get_store()
        secrets = get_secrets()

        if offline:
            cfg.sources = [SourceConfig(type="mock", settings={})]
            cfg.llm.enabled = False
            cfg.notifications.enabled = False
            if not cfg.profile.skills_all:
                # A clearly temporary test identity; never a real user's data.
                from .config import Profile

                cfg.profile = Profile(
                    first_name="کاربر",
                    full_name="کاربر تست",
                    role="تست",
                    stack=["نمونه"],
                    skills=["نمونه"],
                    default_amount=2_000_000,
                )
                cfg.pricing["default_amount"] = 2_000_000

        add(
            "تنظیمات ذخیره‌شده",
            OK if store.exists else WARN,
            str(store.path) if store.exists else "خالی — با bidpilot setup پر کن",
        )

        missing_deps = deps_mod.missing()
        add(
            "بسته‌های لازم (PDF…)",
            OK if not missing_deps else WARN,
            "همه نصب‌اند"
            if not missing_deps
            else "نصب نشده: "
            + "، ".join(dep.package for dep in missing_deps)
            + " → bidpilot deps --install (یا در تلگرام /deps)",
        )

        # ---------------------------------------------------------- telegram
        if offline:
            add("تلگرام", SKIP, "در حالت offline بررسی نمی‌شود")
        elif not secrets.telegram_bot_token:
            add("تلگرام", FAIL, "توکن ربات ثبت نشده — bidpilot setup")
        elif not cfg.notifications.chat_ids:
            add("تلگرام", WARN, "توکن هست ولی chat_id ثبت نشده — در ربات /start بزن")
        else:
            api = TelegramAPI(str(secrets.telegram_bot_token))
            try:
                me = await api.get_me()
                add("تلگرام (توکن)", OK, f"@{me.get('username', '?')}")
                if telegram_message:
                    sent = 0
                    for chat_id in cfg.notifications.chat_ids:
                        try:
                            await api.send_message(
                                chat_id,
                                "✅ <b>BidPilot</b> — تست اتصال موفق بود. "
                                "این پیام فقط برای اطمینان از تنظیمات است.",
                            )
                            sent += 1
                        except BotAPIError as exc:
                            add("تلگرام (ارسال)", FAIL, f"{chat_id}: {exc}")
                    if sent:
                        add("تلگرام (ارسال)", OK, f"پیام تست به {sent} چت رسید")
            except BotAPIError as exc:
                add("تلگرام", FAIL, f"توکن نامعتبر است یا دسترسی به API نیست: {exc}")
            finally:
                await api.aclose()

        # ---------------------------------------------------------------- ai
        chain = resolve_chain(cfg.llm, secrets.llm_keys, secrets.llm_api_key)
        if offline or not ai:
            add("هوش مصنوعی", SKIP, "در این حالت فراخوانی نمی‌شود")
        elif not chain:
            add(
                "هوش مصنوعی",
                WARN,
                "کلید رایگان ثبت نشده — متن‌ها با قالب نوشته می‌شوند (bidpilot setup)",
            )
        else:
            working = False
            for provider in chain:
                try:
                    ok, message = await verify_provider(provider)
                except Exception as exc:  # network / DNS
                    ok, message = False, f"خطای شبکه: {exc}"
                add(f"هوش مصنوعی: {provider.id}", OK if ok else FAIL, message)
                if ok:
                    working = True
                    break
            if not working:
                add(
                    "هوش مصنوعی",
                    WARN,
                    "هیچ کلیدی در دسترس نبود؛ برنامه با قالب فارسی ادامه می‌دهد.",
                )

        # --------------------------------------------------------- marketplace
        application = build_application(cfg)
        generated: tuple[Any, Any, Any] | None = None
        delivery = int(cfg.pricing.get("delivery_days", 14))
        try:
            if source:
                name = source
                stored = get_store().get("marketplace.name")
                if stored and stored != source:
                    add(
                        "سایت فعال",
                        WARN,
                        f"سایت فعال «{stored}» است؛ این تست فقط «{source}» را بررسی می‌کند",
                    )
                else:
                    add("سایت فعال", OK, source)
            else:
                name = _active_site(get_store())
                if name not in application.sources:
                    name = next(iter(application.sources), None)
            if not name:
                add("سایت", FAIL, "هیچ منبعی فعال نیست — /market یا bidpilot setup")
            else:
                src = application.sources.get(name)
                if src is None:
                    from .sources import create_source

                    entry = cfg.source(name)
                    src = create_source(
                        name,
                        (entry.settings if entry else {}),
                        cfg,
                        Secrets() if offline else secrets,
                    )
                    application.sources[name] = src
                from .credentials import site_credentials

                creds = site_credentials(name)
                add(
                    f"حساب {name}",
                    OK if creds.ready else WARN,
                    creds.summary if creds.ready else f"{creds.summary} — در تلگرام /market",
                )
                verify = getattr(src, "verify_session", None)
                if verify is not None and not offline:
                    try:
                        session_ok, session_detail = await verify()
                    except Exception as exc:  # network problems were reported above
                        session_ok, session_detail = False, f"خطا: {exc}"
                    add("ورود به حساب", OK if session_ok else FAIL, session_detail)

                try:
                    ok, detail = await src.healthcheck()
                except Exception as exc:
                    ok, detail = False, f"خطا: {exc}"
                add(f"سایت: {name}", OK if ok else FAIL, detail)

                projects = await src.fetch_projects() if ok else []
                add(
                    "دریافت پروژه",
                    OK if projects else WARN,
                    f"{len(projects)} پروژه در صفحه اول" if projects else "پروژه‌ای پیدا نشد",
                )

                if projects:
                    flt = application.filter_preview()
                    pricing = PricingConfig(**cfg.pricing).build()
                    for project in projects[: max(1, limit * 5)]:
                        # nothing is submitted here: a missing budget must not
                        # block the safety-proof proposal (e.g. Ponisha)
                        if not flt.evaluate(project, defer_budget=True):
                            continue
                        price = pricing.price(project, project.budget)
                        if price is None:
                            continue
                        proposal = await application.generator.generate(  # type: ignore[union-attr]
                            project, price.amount, delivery
                        )
                        generated = (project, price, proposal)
                        break
                    if generated is None:
                        add("تولید پیشنهاد", WARN, "هیچ پروژه‌ای از فیلترها/قیمت‌گذاری عبور نکرد")
        finally:
            await application.close()

        if generated is not None and not offline:
            # only a test of the *active* site unlocks live mode for it
            if not source or source == _active_site(get_store()):
                _mark_safe_test("selftest")
        if generated is not None:
            project, price, proposal = generated
            source_name = proposal.generated_by
            add(
                "تولید پیشنهاد",
                OK,
                f"{price.amount:,} تومان · {delivery_days_label(cfg)} · منبع متن: {source_name}",
            )

        table = Table(title="Self-test — BidPilot")
        table.add_column("بررسی")
        table.add_column("وضعیت")
        table.add_column("توضیح")
        icon = {
            OK: "[green]✅ OK[/green]",
            WARN: "[yellow]⚠️ هشدار[/yellow]",
            FAIL: "[red]❌ خطا[/red]",
            SKIP: "[dim]⏭ رد شد[/dim]",
        }
        for label, status, detail in results:
            table.add_row(escape(label), icon[status], escape(detail))
        console.print(table)

        if generated is not None:
            project, price, proposal = generated
            console.print(
                Panel(
                    escape(proposal.text),
                    title=f"نمونه پیشنهاد | {escape(project.title)} | {price.amount:,} تومان",
                    subtitle=f"{proposal.generated_by} — {project.url}",
                    border_style="cyan",
                )
            )

        failures = [r for r in results if r[1] == FAIL]
        if failures:
            console.print(
                "\n[bold red]چند مورد ناموفق بود.[/bold red] "
                "پیام هر ردیف را بخوان یا [bold]bidpilot setup[/bold] را دوباره اجرا کن."
            )
            raise typer.Exit(code=1)
        if offline:
            console.print(
                "\n[bold green]خود برنامه سالم است.[/bold green] "
                "حالا برای تست واقعی (تلگرام + کلید AI + حساب سایت):\n"
                "  [bold]bidpilot setup[/bold]  سپس  [bold]bidpilot selftest[/bold]"
            )
        else:
            console.print(
                "\n[bold green]آماده‌ی تست واقعی است.[/bold green]\n"
                "  گام بعد: [bold]bidpilot once --dry-run --limit 2[/bold]  (بدون ارسال)\n"
                "  بعد: [bold]bidpilot bot --run[/bold]  یا  [bold]bidpilot go-live[/bold]"
            )

    _run(main())


def _mark_safe_test(kind: str) -> None:
    """A real proposal was generated without sending it -> unlock 🔴 live in /run."""
    try:
        from .onboarding import mark_preview_ok

        mark_preview_ok(get_store(), "dry_run" if "dry" in kind else "preview", note=kind)
    except Exception as exc:  # a read-only store must not break the command
        log.debug("Could not store the safe-test proof: %s", exc)


def delivery_days_label(cfg: AppConfig) -> str:
    return f"{int(cfg.pricing.get('delivery_days', 14))} روز"


@app.command()
def stats(config: str = CONFIG_OPTION) -> None:
    """آمار پروژه‌ها و پیشنهادهای ثبت‌شده."""

    async def main() -> None:
        cfg = _load(config)
        application = build_application(cfg)
        await application.db.init()
        session = application.db.session()
        from .repositories import Repository

        repo = Repository(session)
        data = await repo.stats()
        table = Table(title="Stats")
        table.add_column("کلید")
        table.add_column("مقدار")
        for key, value in sorted(data.items()):
            table.add_row(key, str(value))
        console.print(table)

        rows = await repo.recent_bids(limit=10)
        if rows:
            bids = Table(title="آخرین پیشنهادها")
            for column in ("id", "source", "status", "amount", "generated_by"):
                bids.add_column(column)
            for r in rows:
                bids.add_row(
                    str(r.id),
                    r.source,
                    r.status,
                    f"{r.amount:,}" if r.amount else "—",
                    r.proposal_generated_by,
                )
            console.print(bids)
        await session.close()
        await application.close()

    _run(main())


# ----------------------------------------------------------------------- runs
@app.command()
def once(
    config: str = CONFIG_OPTION,
    source: list[str] | None = typer.Option(None, "--source", "-s", help="فقط این منابع"),
    live: bool = typer.Option(False, "--live", help="ارسال واقعی پیشنهاد (تنظیم config را override می‌کند)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="فقط شبیه‌سازی، بدون ارسال"),
    limit: int | None = typer.Option(None, "--limit", help="حداکثر تعداد پروژه در این دور"),
    template_only: bool = typer.Option(False, "--template-only", help="بدون LLM، فقط قالب"),
) -> None:
    """یک دور کامل: دریافت پروژه‌ها، قیمت‌گذاری، تولید متن و ارسال."""

    async def main() -> None:
        cfg = _load(config)
        if live and dry_run:
            raise typer.BadParameter("--live و --dry-run همزمان معنا ندارند.")
        application = build_application(cfg)
        await application.setup()
        if template_only:
            cfg.llm.enabled = False
        reports = await application.cycle(
            source, live=True if live else (False if dry_run else None), max_projects=limit
        )
        table = Table(title="Run report")
        for column in ("source", "fetched", "new", "duplicates", "submitted", "dry_run", "skipped", "failed"):
            table.add_column(column)
        for r in reports:
            table.add_row(
                r.source,
                str(r.fetched),
                str(r.new),
                str(r.duplicates),
                str(r.submitted),
                str(r.dry_run),
                str(r.skipped),
                str(r.failed),
            )
        console.print(table)
        if any(r.dry_run for r in reports) and not any(r.submitted for r in reports):
            _mark_safe_test("once --dry-run")
        await application.close()

    _run(main())


@app.command()
def run(
    config: str = CONFIG_OPTION,
    source: list[str] | None = typer.Option(None, "--source", "-s"),
    interval: int | None = typer.Option(None, "--interval", help="فاصله بین دورها (ثانیه)"),
    live: bool = typer.Option(False, "--live", help="ارسال واقعی"),
) -> None:
    """اجرای دائمی (daemon) با فاصله‌ی تصادفی."""

    async def main() -> None:
        cfg = _load(config)
        if live:
            cfg.runtime.submit_mode = "live"
        application = build_application(cfg)
        await application.setup()
        from .scheduler import Scheduler

        def make_app():
            fresh = load_config(config)
            if live:
                fresh.runtime.submit_mode = "live"
            return build_application(fresh)

        scheduler = Scheduler(application, interval=interval, sources=source, app_factory=make_app)
        try:
            await scheduler.run_forever()
        finally:
            await application.close()

    _run(main())


@app.command()
def preview(
    config: str = CONFIG_OPTION,
    source: str | None = typer.Option(None, "--source", "-s"),
    limit: int = typer.Option(3, "--limit"),
    template_only: bool = typer.Option(False, "--template-only", help="بدون فراخوانی LLM"),
) -> None:
    """نمایش پیشنهادهای تولیدی بدون ارسال و بدون ذخیره در دیتابیس."""

    async def main() -> None:
        cfg = _load(config)
        application = build_application(cfg)
        await application.setup()
        name = source or _active_site(get_store())
        if name not in application.sources:
            name = next(iter(application.sources), None)
        if not name:
            console.print("[red]هیچ منبعی فعال نیست.[/red]")
            return
        src = application.sources.get(name)
        if src is None:  # allow previewing a source that is disabled in config
            from .config import get_secrets
            from .sources import create_source

            entry = cfg.source(name)
            src = create_source(name, (entry.settings if entry else {}), cfg, get_secrets())
            application.sources[name] = src
        projects = await src.fetch_projects()
        pricing = PricingConfig(**cfg.pricing).build()
        generator: ProposalGenerator = application.generator  # type: ignore[assignment]
        console.print(f"[bold]{len(projects)}[/bold] پروژه از منبع [cyan]{name}[/cyan] دریافت شد.\n")
        for project in projects[:limit]:
            # preview never submits — a missing budget must not block it
            if not application.filter_preview().evaluate(project, defer_budget=True):
                console.print(f"[yellow]رد شد (فیلتر):[/yellow] {project.title}")
                continue
            pr = pricing.price(project, project.budget)
            if pr is None:
                continue
            proposal = await generator.generate(
                project, pr.amount, int(cfg.pricing.get("delivery_days", 14)), force_template=template_only
            )
            console.print(
                Panel(
                    proposal.text,
                    title=f"{project.title} | {to_persian_digits(f'{pr.amount:,}')} تومان | {proposal.generated_by}",
                    subtitle=project.url,
                    border_style="cyan",
                )
            )
        await application.close()

    _run(main())


@app.command()
def demo(
    config: str = CONFIG_OPTION,
    live: bool = typer.Option(False, "--live", help="ارسال به منبع آزمایشی (mock)"),
) -> None:
    """اجرای کامل روی منبع آزمایشی، بدون شبکه و بدون حساب واقعی."""

    async def main() -> None:
        cfg = _load(config)
        from .config import SourceConfig

        cfg.sources = [SourceConfig(type="mock", settings={})]
        cfg.llm.enabled = False  # deterministic demo
        cfg.database_url = "sqlite+aiosqlite:///data/demo.sqlite3"
        cfg.notifications.enabled = True
        Path("data").mkdir(exist_ok=True)
        demo_db = Path("data/demo.sqlite3")
        if demo_db.exists():
            demo_db.unlink()

        application = Application.build(cfg)
        await application.setup()
        reports = await application.cycle(live=live)
        for r in reports:
            console.print(f"[bold]{r.summary()}[/bold]")
        await application.close()

    _run(main())


@app.command()
def inspect(
    url: str | None = typer.Option(None, "--url", "-u", help="آدرس صفحه برای بررسی"),
    file: str | None = typer.Option(None, "--file", "-f", help="فایل HTML ذخیره‌شده از مرورگر"),
    site: str | None = typer.Option(None, "--site", "-s", help="سایت (پیش‌فرض: سایت فعال)"),
    config: str = CONFIG_OPTION,
    save: bool = typer.Option(True, "--save/--no-save", help="ذخیره‌ی HTML در data/debug"),
) -> None:
    """دیباگ سلکتورها: کدام سلکتور چند مورد پیدا می‌کند؟ (وقتی ظاهر سایت عوض می‌شود)

    مثال:
      bidpilot inspect                      # سایت فعال
      bidpilot inspect -s ponisha           # سایت دیگر، با همان کوکی خودش
      bidpilot inspect -u https://ponisha.ir/search/projects
      bidpilot inspect -f ~/Downloads/project.html
    """

    async def main() -> None:
        import httpx
        from bs4 import BeautifulSoup

        from .credentials import site_credentials
        from .sources import available_sources, get_source_class

        cfg = _load(config)
        active = site or _active_site(get_store())
        if active not in available_sources():
            raise typer.BadParameter(
                f"سایت «{active}» ثبت نشده است. یکی از: {', '.join(available_sources())}"
            )
        defaults = _site_settings(cfg, active)
        list_cfg = defaults.get("list", {})

        if file:
            html = Path(file).expanduser().read_text(encoding="utf-8", errors="replace")
            shown_url = file
        else:
            target = (
                url
                or f"{defaults.get('base_url', 'https://parscoders.com')}{list_cfg.get('path', '/project')}"
            )
            shown_url = target
            cookies = site_credentials(active).cookies
            if cookies:
                console.print(f"[dim]با کوکی ذخیره‌شده‌ی {active} درخواست می‌شود.[/dim]")
            async with httpx.AsyncClient(
                headers={"User-Agent": cfg.runtime.user_agent, "Accept-Language": "fa-IR,fa;q=0.9"},
                cookies=cookies,
                timeout=cfg.runtime.request_timeout_seconds,
                follow_redirects=True,
            ) as client:
                response = await client.get(target)
            console.print(
                f"HTTP [bold]{response.status_code}[/bold] — {len(response.text):,} bytes — {response.url}"
            )
            html = response.text

        if save:
            debug_dir = Path(cfg.data_dir) / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            out = debug_dir / f"inspect-{int(__import__('time').time())}.html"
            out.write_text(html, encoding="utf-8")
            console.print(f"HTML ذخیره شد: [cyan]{out}[/cyan]")

        soup = BeautifulSoup(html, "lxml")
        console.print(f"[bold]سایت:[/bold] {active}")
        table = Table(title=f"Card selectors — {shown_url}")
        table.add_column("selector")
        table.add_column("matches", justify="right")
        for selector in list_cfg.get("card_selectors", []):
            try:
                count = len(soup.select(selector))
            except Exception as exc:  # invalid selector
                console.print(f"[red]سلکتور نامعتبر:[/red] {selector} ({exc})")
                continue
            table.add_row(escape(selector), f"[green]{count}[/green]" if count else "[dim]0[/dim]")
        console.print(table)

        from .sources.html_parser import fallback_cards, parse_list_page

        id_regex = list_cfg.get("id_regex", r"/projects?/(\d+)")
        import re as _re

        links = [a["href"] for a in soup.find_all("a", href=True) if _re.search(id_regex, a["href"])]
        console.print(f"لینک‌های پروژه‌مانند: [bold]{len(links)}[/bold]")
        for link in links[:5]:
            console.print(f"  • {link}")

        detected = parse_list_page(html, list_cfg, active, str(defaults.get("base_url") or ""))
        console.print(f"\nتشخیص خودکار کارت‌ها: [bold]{len(detected)}[/bold] پروژه")
        if not detected and fallback_cards(soup, list_cfg):
            console.print(
                "[yellow]سلکتورها چیزی پیدا نکردند؛ فقط fallback محتوایی جواب داد — "
                "یک سلکتور کارت از DevTools بردار.[/yellow]"
            )
        for project in detected[:3]:
            console.print(f"  • {escape(project.title)}  →  {escape(project.url)}")

        for label, field in (("بودجه", "budget"), ("عنوان", "title")):
            sel = (list_cfg.get("fields") or {}).get(field) or []
            console.print(f"\n[f]سلکتورهای {label}:[/f]")
            for selector in sel:
                try:
                    node = soup.select_one(selector)
                except Exception:
                    node = None
                text = node.get_text(" ", strip=True)[:80] if node else "—"
                console.print(f"  {'✅' if node else '❌'} {escape(selector)}  →  {escape(text)}")

        from .sources.html_parser import (
            detect_existing_bid,
            extract_js_cookie_assignments,
            find_bid_form,
            find_proposal_cta_url,
            map_bid_fields,
            score_bid_form,
            serialize_form,
        )

        forms = soup.find_all("form")
        console.print(f"\nتعداد فرم‌ها در صفحه: [bold]{len(forms)}[/bold] (امتیاز احتمال «فرم پیشنهاد» بودن)")
        bid_cfg = defaults.get("bid", {}) or {}
        for i, form in enumerate(forms[:12]):
            fields = [inp.get("name") for inp in form.select("input,textarea,select") if inp.get("name")]
            mapping = map_bid_fields(form, bid_cfg)
            data_target = form.get("data-action") or form.get("data-url")
            # hidden values (CSRF tokens) are masked: inspect output gets shared
            hidden_names = {inp.get("name") for inp in form.select("input[type=hidden]")}
            shown_defaults = {
                key: ("***" if key in hidden_names else value) for key, value in serialize_form(form).items()
            }
            console.print(
                f"  form#{i} score=[bold]{score_bid_form(form, bid_cfg)}[/bold] "
                f"id={form.get('id')} class={form.get('class')} "
                f"action={form.get('action')} method={(form.get('method') or 'get')}"
                + (f" data_target={data_target}" if data_target else "")
                + "\n"
                f"         fields={fields} mapped_bid_fields={mapping}\n"
                f"         serialized_defaults={shown_defaults}"
            )
        chosen, _payload = find_bid_form(html, bid_cfg)
        if chosen is not None:
            console.print(
                f"[green]فرم پیشنهاد انتخاب‌شده:[/green] action={chosen.get('action')} "
                f"mapped={map_bid_fields(chosen, bid_cfg)}"
            )
        else:
            console.print(
                "[red]هیچ فرم پیشنهادی قابل‌اعتماد پیدا نشد (فرم باید متن و مبلغ هر دو را داشته باشد).[/red]"
            )
        base_url = str(defaults.get("base_url") or "")
        cta = find_proposal_cta_url(html, shown_url if shown_url.startswith("http") else base_url)
        console.print(f"دکمه/لینک «ارسال پیشنهاد»: {cta or '—'}")
        js_cookies = extract_js_cookie_assignments(html)
        console.print(
            "کوکی‌های ست‌شده با JavaScript (فقط نام): " + (", ".join(js_cookies.keys()) if js_cookies else "—")
        )
        existing = detect_existing_bid(html, bid_cfg)
        console.print(
            "پیشنهاد قبلی روی این صفحه: "
            + ("دیده می‌شود" if existing else "دیده نمی‌شود" if existing is False else "نامشخص")
        )

        config_file = getattr(get_source_class(active), "config_file", None)
        console.print(
            "\n[dim]اگر همه‌ی سلکتورها ۰ بودند: سلکتور درست را از DevTools بردار و در "
            f"{config_file or 'config.yaml'} همان سایت جایگزین کن.[/dim]"
        )

    _run(main())


@app.command()
def explore(
    site: str | None = typer.Option(None, "--site", "-s", help="سایت (پیش‌فرض: سایت فعال)"),
    limit: int = typer.Option(6, "--limit", "-n", help="چند پروژه نشان داده شود"),
    propose: bool = typer.Option(
        False, "--propose/--no-propose", help="برای پروژه‌ی اول، پیشنهاد هم بساز (بدون ارسال)"
    ),
    config: str = CONFIG_OPTION,
) -> None:
    """تماشای جست‌وجوی هوش مصنوعی داخل سایت — بدون تلگرام و بدون ارسال پیشنهاد.

    مدل از صفحه‌ی اصلی شروع می‌کند، فهرست‌ها را خودش پیدا می‌کند و صفحه‌ی پروژه‌ها را
    می‌خواند. اینجا دقیقاً می‌بینی چه آدرس‌هایی باز شد و از هر پروژه چه چیزی برداشت شد.

    مثال:
      bidpilot explore
      bidpilot explore -s ponisha --propose
    """

    async def main() -> None:
        from .config import SourceConfig

        cfg = _load(config)
        store = get_store()
        active = site or _active_site(store)
        if not active:
            raise typer.BadParameter("سایت فعالی تنظیم نشده است: /market یا --site")
        if active not in available_sources():
            raise typer.BadParameter(
                f"سایت «{active}» ثبت نشده است. یکی از: {', '.join(available_sources())}"
            )
        entry = cfg.source(active)
        if entry is None:
            cfg.sources = [*cfg.sources, SourceConfig(type=active, settings={})]
        elif not entry.enabled:
            entry.enabled = True  # «explore -s X» یعنی همان حالا X را ببین

        application = build_application(cfg)
        try:
            await application.db.init()
            if active not in application.sources:
                raise typer.BadParameter(
                    f"سایت «{active}» ساخته نشد؛ لاگ را ببین. سایت‌های آماده: "
                    f"{', '.join(application.sources) or '—'}"
                )
            source = application.sources[active]
            mode = getattr(source, "discovery_mode", lambda: "off")()
            console.print(
                f"[bold]🌐 {escape(site_label(active))}[/bold] — "
                f"حالت جست‌وجو: [cyan]{escape(str(mode))}[/cyan]"
            )
            if mode == "selectors" or mode == "off":
                console.print(
                    "[yellow]کلید AI پیدا نشد یا جست‌وجوی هوشمند خاموش است؛ "
                    "سلکتورهای ثابت سایت خوانده می‌شوند.[/yellow]"
                )
            else:
                console.print("[dim]مدل دارد داخل سایت می‌گردد… (۲۰ تا ۶۰ ثانیه)[/dim]")
            projects = await source.fetch_projects()

            result = getattr(source, "last_discovery", None)
            error = str(getattr(source, "last_discovery_error", "") or "")
            if result is not None:
                console.print(
                    f"\n🧭 [bold]{result.pages_read}[/bold] صفحه خوانده شد · "
                    f"[bold]{len(projects)}[/bold] پروژه پیدا شد · "
                    f"[bold]{result.llm_calls}[/bold] درخواست به مدل"
                )
                for url in result.visited:
                    console.print(f"  • {escape(url)}")
                for note in result.notes:
                    console.print(f"  [dim]↳ {escape(note)}[/dim]")
            elif error:
                from .sources.discovery import friendly_llm_error

                console.print(
                    f"\n[red]❌ جست‌وجوی هوشمند شکست خورد:[/red] {escape(friendly_llm_error(error))}"
                )
                console.print("[dim]با سلکتورهای ثابت ادامه داده شد.[/dim]")
            else:
                console.print("\n[dim]خروجی از سلکتورهای CSS آمد (بدون مدل).[/dim]")

            if not projects:
                console.print("\n[yellow]هیچ پروژه‌ای برنگشت.[/yellow]")
                return

            table = Table(title=f"پروژه‌ها — {site_label(active)}")
            table.add_column("#", justify="right")
            table.add_column("عنوان")
            table.add_column("بودجه‌ی کارفرما")
            table.add_column("مهلت")
            table.add_column("لینک", overflow="fold")
            for index, project in enumerate(projects[:limit], start=1):
                budget = (
                    f"{project.budget.lower:,} تا {project.budget.upper:,} تومان"
                    if project.budget and project.budget.is_known
                    else "—"
                )
                table.add_row(
                    str(index),
                    escape(project.title[:60]),
                    escape(budget),
                    escape(project.employer_deadline or "—"),
                    escape(project.url),
                )
            console.print(table)

            if propose:
                from .text import parse_days

                generator = application.generator
                if generator is None:  # pragma: no cover - always built
                    console.print("[red]تولیدکننده‌ی پیشنهاد ساخته نشد.[/red]")
                    return

                project = projects[0]
                delivery = int(cfg.pricing.get("delivery_days", 14))
                hint = parse_days(project.employer_deadline)
                if hint:
                    delivery = min(delivery, hint)
                pricing = PricingConfig(**cfg.pricing).build()
                price = pricing.price(project, project.budget)
                if price is None:
                    console.print("[yellow]برای این پروژه بودجه‌ی مشخصی نیست؛ پیشنهاد ساخته نشد.[/yellow]")
                    return
                proposal = await generator.generate(project, price.amount, delivery)
                console.print(
                    Panel(
                        escape(proposal.text),
                        title=f"پیشنهاد آزمایشی | {escape(project.title)}",
                        subtitle=f"{proposal.generated_by} · {price.amount:,} تومان · {delivery} روز",
                        border_style="cyan",
                    )
                )
                reason = str(getattr(generator, "last_llm_error", "") or "")
                if reason:
                    console.print(
                        f"[yellow]⚠️ مدل جواب نداد؛ متن از قالب ساخته شد: {escape(reason[:400])}[/yellow]"
                    )
                _mark_safe_test("dry_run")
        finally:
            await application.close()

    _run(main())


# ------------------------------------------------------------------- telegram
@app.command("go-live")
def go_live(
    config: str = CONFIG_OPTION,
    off: bool = typer.Option(False, "--off", help="برگرداندن به حالت آزمایشی"),
    force: bool = typer.Option(False, "--force", help="نادیده گرفتن ایرادها (توصیه نمی‌شود)"),
) -> None:
    """آماده‌سازی و فعال‌سازی ارسال واقعی (با چک‌لیست ایمنی).

    این دستور فایل gitignored «config/config.local.yaml» و مقدار runtime.submit_mode را در
    data/settings.json می‌نویسد؛ تنظیمات اصلی (config.yaml) دست نمی‌خورد.
    """
    import yaml as _yaml

    from .config import get_secrets

    cfg = _load(config)
    local_path = Path(config).with_name("config.local.yaml")
    local_raw = {}
    if local_path.exists():
        local_raw = _yaml.safe_load(local_path.read_text(encoding="utf-8")) or {}

    store = get_store()
    if off:
        runtime = local_raw.setdefault("runtime", {}) or {}
        runtime["submit_mode"] = "dry_run"
        local_raw["runtime"] = runtime
        local_path.write_text(
            _yaml.safe_dump(local_raw, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        store.set("runtime.submit_mode", "dry_run")
        console.print(f"[yellow]حالت آزمایشی فعال شد.[/yellow] ({local_path})")
        return

    secrets = get_secrets()
    checks: list[tuple[str, bool, str, bool]] = []  # (label, ok, detail, blocking)

    profile_issues = cfg.profile.problems()
    checks.append(
        (
            "پروفایل",
            not profile_issues,
            "کامل است." if not profile_issues else "؛ ".join(profile_issues),
            True,
        )
    )
    tg_ok = bool(secrets.telegram_bot_token and cfg.notifications.chat_ids)
    checks.append(
        (
            "تلگرام",
            tg_ok,
            f"{len(cfg.notifications.chat_ids)} chat id" if tg_ok else "توکن یا chat_id خالی است.",
            True,
        )
    )
    active_site = _active_site(store)
    cookie_ok = site_credentials(active_site, store).ready or active_site == "mock"
    checks.append(
        (
            f"حساب سایت ({active_site})",
            cookie_ok,
            "تنظیم شده."
            if cookie_ok
            else "در تلگرام /market یا bidpilot setup کوکی/نام کاربری سایت را وارد کنید.",
            True,
        )
    )
    provider_key = secrets.llm_keys.get(cfg.llm.provider) or secrets.llm_api_key
    llm_ok = bool(cfg.llm.enabled and provider_key)
    checks.append(
        (
            "مدل زبانی",
            llm_ok,
            f"{cfg.llm.provider_title} — {cfg.llm.model}"
            if llm_ok
            else "کلید رایگان ثبت نشده؛ متن‌ها با قالب نوشته می‌شوند (کار می‌کند ولی کمتر شخصی‌سازی‌شده).",
            False,
        )
    )
    caps_ok = cfg.runtime.max_bids_per_hour <= 10 and cfg.runtime.max_bids_per_day <= 50
    checks.append(
        (
            "سقف‌های ایمنی",
            caps_ok,
            f"ساعتی {cfg.runtime.max_bids_per_hour} / روزانه {cfg.runtime.max_bids_per_day}"
            + ("" if caps_ok else " — برای شروع زیاد است."),
            False,
        )
    )
    db_ok = True
    db_detail = cfg.database_url
    try:
        Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # pragma: no cover - filesystem edge case
        db_ok, db_detail = False, str(exc)
    checks.append(("دیتابیس/پوشه داده", db_ok, db_detail, True))

    table = Table(title="Pre-flight برای حالت live")
    table.add_column("بررسی")
    table.add_column("وضعیت")
    table.add_column("توضیح")
    blocking = False
    for label, ok, detail, is_blocking in checks:
        table.add_row(label, "[green]OK[/green]" if ok else "[red]FAIL[/red]", escape(detail))
        if not ok and is_blocking:
            blocking = True
    console.print(table)

    if blocking and not force:
        console.print(
            "[bold red]تا وقتی موارد قرمز رفع نشود، حالت live فعال نمی‌شود.[/bold red]\n"
            "راهنما: docs/GO_LIVE_CHECKLIST.md"
        )
        raise typer.Exit(code=1)

    runtime = local_raw.setdefault("runtime", {}) or {}
    runtime["submit_mode"] = "live"
    local_raw["runtime"] = runtime
    local_path.write_text(_yaml.safe_dump(local_raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    # the persisted settings store wins over config.local.yaml
    store.set("runtime.submit_mode", "live")

    console.print(f"[green]حالت live فعال شد.[/green] ({local_path})")
    console.print(
        "اولین اجرای کنترل‌شده: [bold]bidpilot once --limit 1[/bold]\n"
        "سپس: در تلگرام دکمه‌ی [bold]🚀 شروع فعالیت[/bold] (یا /run) — "
        "یا از ترمینال: [bold]bidpilot run[/bold]\n"
        "بازگشت به آزمایشی: [bold]bidpilot go-live --off[/bold] یا /mode"
    )


@app.command("telegram-whoami")
def telegram_whoami() -> None:
    """chat_id خودت را پیدا کن: به ربات پیام بده و بعد این دستور را اجرا کن."""

    async def main() -> None:
        from .config import get_secrets

        secrets = get_secrets()
        notifier = TelegramNotifier(secrets.telegram_bot_token, chat_ids=[])
        updates = await notifier.get_updates()
        if not updates:
            console.print("[yellow]هیچ پیامی پیدا نشد. اول در تلگرام به ربات /start بده.[/yellow]")
        seen = set()
        for update in updates:
            message = update.get("message") or update.get("channel_post") or {}
            chat = message.get("chat") or {}
            if chat.get("id") and chat["id"] not in seen:
                seen.add(chat["id"])
                console.print(
                    f"chat_id: [green]{chat['id']}[/green]  ({chat.get('first_name', '')} {chat.get('title', '')})"
                )
        await notifier.aclose()

    _run(main())


@app.command("telegram-test")
def telegram_test(config: str = CONFIG_OPTION) -> None:
    """ارسال یک پیام تست به همه‌ی chat_idهای تنظیم‌شده."""

    async def main() -> None:
        cfg = _load(config)
        from .config import get_secrets

        secrets = get_secrets()
        notifier = TelegramNotifier(secrets.telegram_bot_token, chat_ids=cfg.notifications.chat_ids)
        ok = await notifier.send_text(
            cfg.notifications.chat_ids[0] if cfg.notifications.chat_ids else "",
            "✅ <b>BidPilot</b> با موفقیت به تلگرام وصل شد.",
        )
        console.print("[green]OK[/green]" if ok else "[red]ناموفق[/red] — توکن/chat_id را بررسی کن.")
        await notifier.aclose()

    _run(main())


if __name__ == "__main__":  # pragma: no cover
    app()


@app.command("logs")
def logs_cmd(
    mode: str = typer.Argument("digest", help="digest | errors | tail | write"),
    lines: int = typer.Option(60, "--lines", "-n", help="tail: number of events"),
    all_runs: bool = typer.Option(False, "--all", help="include earlier runs"),
) -> None:
    """Diagnosis report from data/logs/events.jsonl (give this to the developer)."""
    from .digest import build_digest, read_events, write_digest

    rows = read_events(last_run_only=not all_runs)
    if mode == "write":
        path = write_digest()
        typer.echo(f"written: {path}")
    elif mode == "errors":
        bad = [r for r in rows if r.get("level") in ("ERROR", "CRITICAL", "WARNING")]
        for r in bad[-lines:]:
            typer.echo(
                f"{r.get('ts')} {r.get('level'):8} {r.get('event')} {r.get('msg') or r.get('error') or r.get('reason') or ''} {r.get('ctx') or ''}"
            )
    elif mode == "tail":
        for r in rows[-lines:]:
            typer.echo(
                f"{r.get('ts')} {r.get('level'):8} {r.get('event')} {r.get('msg') or ''} {r.get('ctx') or ''}"
            )
    else:
        typer.echo(build_digest(rows))


@app.command("login-probe")
def login_probe(
    target: str = typer.Argument(
        ..., help="site key (ponisha, parscoders, karlancer, ...) or a login-page URL"
    ),
    save: str = typer.Option("", "--save", help="also write the report to this JSON file"),
) -> None:
    """Describe a site's login page (structure only: no cookies, no values) for diagnosis."""
    import asyncio
    import json as _json
    from urllib.parse import urlsplit

    from .sitepath.login_manager import site_login_target

    if target.startswith(("http://", "https://")):
        parts = urlsplit(target)
        base_url, login_url = f"{parts.scheme}://{parts.netloc}", target
    else:
        base_url, login_url = site_login_target(target)

    async def probe() -> dict:
        from playwright.async_api import async_playwright

        from .sitepath import login_learner as ll
        from .sitepath.login_runner import same_site
        from .sources import browser_submit as bs

        report: dict = {"login_url": login_url, "external_hosts": [], "forms": []}
        async with async_playwright() as pw:
            browser = await bs.launch_browser(pw)
            if browser is None:
                report["error"] = "no browser (python -m playwright install chromium)"
                return report
            try:
                context = await browser.new_context(locale="fa-IR")
                await bs._block_page_noise(context)
                seen: set[str] = set()

                async def guard(route):
                    host = urlsplit(route.request.url).hostname or ""
                    if not same_site(route.request.url, base_url):
                        seen.add(f"{host} ({route.request.resource_type})")
                        await route.abort()
                    else:
                        await route.continue_()

                await context.route("**/*", guard)
                page = await context.new_page()
                nav = await page.goto(login_url, wait_until="commit", timeout=30_000)
                await bs._settle_page(page)
                report.update(
                    status=nav.status if nav else None,
                    final_url=str(page.url),
                    same_site=same_site(str(page.url), base_url),
                    captcha_detected=await ll.has_captcha(page),
                    title=(await page.title())[:80],
                )
                report["forms"] = await page.evaluate(
                    """() => [...document.querySelectorAll('form')].map(f => ({
                        action: f.getAttribute('action') || '', method: f.getAttribute('method') || '(none)',
                        target: f.getAttribute('target') || '',
                        inputs: [...f.querySelectorAll('input,textarea,select')].filter(e => e.type !== 'hidden').map(e =>
                          ({type: e.type || e.tagName.toLowerCase(), name: e.name || '', id: e.id || '', ph: (e.placeholder || '').slice(0, 30)})),
                        buttons: [...f.querySelectorAll('button,input[type=submit]')].map(b => (b.innerText || b.value || '').trim().slice(0, 30))
                    }))"""
                )
                report["formless_inputs"] = await page.evaluate(
                    "() => [...document.querySelectorAll('input')].filter(e => !e.form && e.type !== 'hidden').map(e => ({type: e.type, name: e.name, id: e.id}))"
                )
                report["captcha_iframes"] = await page.evaluate(
                    "() => [...document.querySelectorAll('iframe')].map(i => (i.src || '').slice(0, 80)).filter(Boolean)"
                )
            finally:
                await browser.close()
            report["external_hosts"] = sorted(seen)
        return report

    result = asyncio.run(probe())
    text = _json.dumps(result, ensure_ascii=False, indent=2)
    typer.echo(text)
    if save:
        Path(save).write_text(text, encoding="utf-8")
        typer.echo(f"saved: {save}")
