import asyncio
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

pytest.importorskip("playwright")

from bidpilot.models import SubmissionStatus
from bidpilot.sitepath.executor import run_playbook
from bidpilot.sitepath.schema import parse_playbook

PAGE = """<html><body><h1>پروژه</h1>
<a id="open" href="#" onclick="document.getElementById('f').style.display='block';return false">ارسال پیشنهاد</a>
<form id="f" style="display:none" onsubmit="document.body.innerHTML='<p>پیشنهاد شما ثبت شد</p>';return false">
<input name="amount"><input name="days"><textarea name="desc"></textarea>
<button type="submit" id="go">ثبت</button></form></body></html>"""
LIMIT = "<html><body><div class='alert'>سقف ارسال پیشنهاد روزانه شما به پایان رسیده است.</div></body></html>"


def serve(html):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def playbook(**over):
    data = {
        "site": "fake",
        "steps": [{"op": "click", "selector": "#open"}, {"op": "wait_visible", "selector": "#f"}],
        "fields": {
            "amount": {"selector": "input[name=amount]"},
            "days": {"selector": "input[name=days]"},
            "description": {"selector": "textarea[name=desc]", "kind": "textarea"},
        },
        "submit_selector": "#go",
        "success": {"text_contains": ["پیشنهاد شما ثبت شد"]},
    }
    data.update(over)
    return parse_playbook(data)


def run(pb, base, **kw):
    return asyncio.run(
        run_playbook(
            pb,
            page_url=base + "/p/1",
            base_url=base,
            cookies=None,
            amount=1000,
            days=3,
            description="متن پیشنهاد آزمایشی",
            **kw,
        )
    )


def test_submit_dry_run_and_changed_ui():
    srv, base = serve(PAGE)
    try:
        ok = run(playbook(), base)
        assert ok.status == SubmissionStatus.SUBMITTED
        dry = run(playbook(), base, dry_run=True)
        assert dry.status == SubmissionStatus.DRY_RUN
        broken = run(playbook(submit_selector="#renamed"), base)
        assert broken.status == SubmissionStatus.FAILED and broken.payload_debug["path_problem"] is True
    finally:
        srv.shutdown()


def test_limit_is_not_a_path_problem():
    srv, base = serve(LIMIT)
    try:
        res = run(playbook(), base)
        assert res.status == SubmissionStatus.FAILED and res.subscription_required
        assert not res.payload_debug.get("path_problem")
    finally:
        srv.shutdown()


class ScriptedLLM:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    async def complete(self, system, user, **kw):
        self.prompts.append(user)

        class R:
            text = self.answers.pop(0)

        return R()


def learn(base, llm, **kw):
    from bidpilot.sitepath.learner import learn_site_path

    return asyncio.run(
        learn_site_path(
            site="fake", page_url=base + "/p/1", base_url=base, cookies=None, llm_client=llm, **kw
        )
    )


def test_learner_finds_path_without_submitting_and_survives_a_bad_answer():
    srv, base = serve(PAGE)
    llm = ScriptedLLM(
        '{"action":"click","selector":"#nope"}',
        '{"action":"click","selector":"#open"}',
        '{"action":"form","fields":{"amount":{"selector":"input[name=amount]"},'
        '"days":{"selector":"input[name=days]"},"description":{"selector":"textarea[name=desc]","kind":"textarea"}},'
        '"submit_selector":"#go","success":{"text_contains":["پیشنهاد شما ثبت شد"]}}',
    )
    try:
        out = learn(base, llm)
        assert out.playbook is not None and out.rounds == 3, out
        assert out.playbook.steps[0].selector == "#open"
        assert "rejected" in llm.prompts[1]  # the failure was fed back to the model
        # the learned path really works end to end
        assert run(out.playbook, base).status == SubmissionStatus.SUBMITTED
    finally:
        srv.shutdown()


def test_learner_reports_site_limit_and_never_calls_llm():
    srv, base = serve(LIMIT)
    llm = ScriptedLLM()
    try:
        out = learn(base, llm)
        assert out.limit and out.limit[1] and out.playbook is None and not llm.prompts
    finally:
        srv.shutdown()
