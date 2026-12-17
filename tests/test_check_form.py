"""The ``check-form`` command reads one form and prints only four facts."""

from __future__ import annotations

from typer.testing import CliRunner

from bidpilot import form_check
from bidpilot.cli import app

runner = CliRunner()
PONISHA_URL = "https://ponisha.ir/project/765971"


def test_check_form_prints_the_four_facts_and_never_calls_submit(monkeypatch):
    seen: dict[str, object] = {}

    async def fake_snapshot(url, profile, **kwargs):
        seen["url"] = url
        seen["profile"] = profile.name
        seen["kwargs"] = kwargs
        return {
            "url": url,
            "trigger_found": True,
            "trigger_clicked": True,
            "dialog_opened": True,
            "dialog": "role=dialog",
            "fields": [
                {"tag": "input", "name": "amount", "placeholder": "مبلغ", "type": "text"},
                {"tag": "input", "name": "", "placeholder": "تعداد روز", "type": "text"},
            ],
            "submit_label": "ثبت پیشنهاد",
        }

    monkeypatch.setattr(form_check, "collect_snapshot", fake_snapshot)
    result = runner.invoke(app, ["check-form", "--site", "ponisha", "--project", PONISHA_URL])

    assert result.exit_code == 0, result.output
    assert seen["url"] == PONISHA_URL
    assert seen["profile"] == "ponisha"
    lines = [
        line.strip()
        for line in result.output.splitlines()
        if line.strip() and ":" in line and not line.strip()[0].isdigit()
    ]
    assert lines == [
        f"page: {PONISHA_URL}",
        "dialog: opened (role=dialog)",
        "field: amount [text]",
        "field: تعداد روز [text]",
        "submit: ثبت پیشنهاد",
    ]


def test_check_form_refuses_a_url_from_another_domain(monkeypatch):
    async def fake_snapshot(url, profile, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("the browser must not open")

    monkeypatch.setattr(form_check, "collect_snapshot", fake_snapshot)
    result = runner.invoke(
        app, ["check-form", "--site", "ponisha", "--project", "https://example.com/project/1"]
    )
    assert result.exit_code != 0
    assert "دامنه" in result.output


def test_report_lines_say_so_when_the_dialog_never_opens():
    lines = form_check.report_lines(
        {
            "url": PONISHA_URL,
            "trigger_found": False,
            "dialog_opened": False,
            "fields": [],
            "submit_label": "",
        }
    )
    assert lines == [
        f"page: {PONISHA_URL}",
        "dialog: not opened (no trigger on the page)",
        "field: none",
        "submit: not found",
    ]
