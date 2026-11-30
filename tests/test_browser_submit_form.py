"""End-to-end test of the browser workflow against a local replica of the ParsCoders bid off-canvas.

The replica mirrors what the screenshots show: the form is hidden until the page's
"ارسال پیشنهاد" button is clicked, the message is a rich contenteditable editor mirrored
into a hidden <textarea>, the amount input has a thousand-separator mask, validDays is
empty and keeps the submit button disabled until filled.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bidpilot.models import SubmissionStatus
from bidpilot.sources.browser_submit import submit_js_managed_form

PAGE = """<!doctype html><html lang="fa" dir="rtl"><body>
<div id="bid_status_custom"></div>
<img src="/pixel.png" width="1" height="1">
<button class="bid-send--button" data-project-id="777" id="open"
  onclick="document.getElementById('panel').style.display='block';
           setTimeout(()=>document.getElementById('panel').style.transform='none',20)">ارسال پیشنهاد</button>
<div id="panel" style="display:none;position:fixed;top:0;right:0;width:520px;height:100%;
     transform:translateX(100%);transition:transform .4s;background:#222;color:#fff;overflow:auto">
<form id="init_message_form" name="init_message">
  <input type="hidden" name="_token" value="SECRET">
  <input name="bidAmount" inputmode="numeric" required>
  <input name="deadline" value="5" required>
  <input name="initEscrowPercent" value="100" readonly>
  <input name="expertGuaranteePercent" value="25" required>
  <input name="validDays" required>
  <div class="tools"><b>B</b></div>
  <div id="editor" contenteditable="true" style="min-height:120px;border:1px solid #888"></div>
  <textarea name="message" id="message" style="display:none" required></textarea>
  <button type="button" id="msg_submit_btn" disabled data-href="/conversation/ajax/bid-send/777">ارسال</button>
</form></div>
<script>
if ((new URLSearchParams(location.search).get('mode') || '') === 'hang-script') {
  // A third-party script that never answers blocks the parser: nothing below runs until it ends.
  document.write('<script src="http://localhost:' + location.port + '/slow-script.js"><\\/script>');
}
</script>
<script>
const f = document.getElementById('init_message_form');
const amount = f.bidAmount;
amount.addEventListener('input', () => {
  const d = amount.value.replace(/\\D/g, '');
  amount.value = d.replace(/\\B(?=(\\d{3})+(?!\\d))/g, ',');
});
document.getElementById('editor').addEventListener('input', e => { f.message.value = e.target.innerText; refresh(); });
f.addEventListener('input', refresh); f.addEventListener('change', refresh);
function refresh(){ document.getElementById('msg_submit_btn').disabled = !f.checkValidity(); }
const mode = new URLSearchParams(location.search).get('mode') || 'plain';
if (mode === 'no-open') document.getElementById('open').removeAttribute('onclick');
if (mode === 'hang-script') {
  // The opener only gets its handler from this (blocked) script, like the site's bundled JS.
  const opener = document.getElementById('open');
  opener.removeAttribute('onclick');
  opener.addEventListener('click', () => {
    document.getElementById('panel').style.display = 'block';
    setTimeout(() => document.getElementById('panel').style.transform = 'none', 20);
  });
}
if (mode === 'anchor-open') {
  const opener = document.getElementById('open');
  const link = document.createElement('a');
  link.id = 'open-anchor';
  link.className = 'bid-send--button';
  link.href = '#panel';
  link.textContent = 'ارسال پیشنهاد';
  link.addEventListener('click', event => {
    event.preventDefault();
    document.getElementById('panel').style.display = 'block';
    setTimeout(() => document.getElementById('panel').style.transform = 'none', 20);
  });
  opener.replaceWith(link);
}
if (mode === 'external-submit') {
  const submit = document.getElementById('msg_submit_btn');
  f.after(submit);
  submit.setAttribute('form', f.id);
}
if (mode === 'detail-links' || mode === 'detail-links-no-cta') {
  const old = document.getElementById('open');
  old.remove();
  // Links to /project/<id> are detail/navigation links, not bid openers.
  for (let i = 0; i < 9; i++) {
    const link = document.createElement('a');
    link.className = 'related-project-link';
    link.href = location.pathname;
    link.textContent = 'مشاهده جزئیات پروژه';
    document.body.appendChild(link);
  }
  if (mode === 'detail-links') {
    const custom = document.createElement('div');
    custom.id = 'delegated-proposal-opener';
    custom.className = 'btn btn-primary';
    custom.textContent = 'ارسال پیشنهاد';
    custom.addEventListener('click', () => {
      document.getElementById('panel').style.display = 'block';
      setTimeout(() => document.getElementById('panel').style.transform = 'none', 20);
    });
    document.body.prepend(custom);
  }
}
function panelOpener(text) {
  const el = document.createElement('div');
  el.className = 'btn btn-primary';
  el.textContent = text;
  el.addEventListener('click', () => {
    document.getElementById('panel').style.display = 'block';
    setTimeout(() => document.getElementById('panel').style.transform = 'none', 20);
  });
  return el;
}
if (mode === 'moving-opener') {
  // A permanently animated button is never "stable", so a plain Playwright click times out.
  const st = document.createElement('style');
  st.textContent = '@keyframes mv{from{transform:translateX(0)}to{transform:translateX(20px)}}' +
    '#open{display:inline-block;width:240px;height:44px;animation:mv .4s infinite alternate}';
  document.head.appendChild(st);
}
if (mode === 'quota-notice') {
  // Account cannot bid: no opener at all, only a site notice and unrelated menu/report items.
  document.getElementById('open').remove();
  const notice = document.createElement('div');
  notice.className = 'alert alert-warning';
  notice.textContent = 'سهمیه پیشنهاد شما تمام شده است';
  document.body.prepend(notice);
  const junk = document.createElement('div');
  junk.className = 'heading-elements';
  junk.textContent = 'گزارش تخلف ارسال پیشنهاد';
  document.body.appendChild(junk);
  const menu = document.createElement('li');
  menu.textContent = 'ارسال پیشنهاد محدود';
  document.body.appendChild(menu);
}
if (mode === 'below-fold') {
  // The opener sits far below the first screen: a viewport-only check would never see it.
  document.getElementById('open').remove();
  const spacer = document.createElement('div');
  spacer.style.height = '4000px';
  document.body.appendChild(spacer);
  document.body.appendChild(panelOpener('ارسال پیشنهاد'));
}
if (mode === 'late-cta') {
  // The opener is rendered by a script well after the form already exists.
  document.getElementById('open').remove();
  setTimeout(() => document.body.prepend(panelOpener('ارسال پیشنهاد')), 2500);
}
if (mode === 'decoy-first') {
  // Two identical labels: the first one does nothing, the second opens the panel.
  document.getElementById('open').remove();
  const decoy = document.createElement('div');
  decoy.className = 'btn btn-secondary';
  decoy.textContent = 'ارسال پیشنهاد';
  document.body.prepend(decoy);
  document.body.appendChild(panelOpener('ارسال پیشنهاد'));
}
if (mode === 'aria-div-open' || mode === 'onclick-div-open') {
  const old = document.getElementById('open');
  const custom = document.createElement('div');
  custom.id = mode;
  custom.className = mode === 'onclick-div-open' ? 'bid-send--button' : 'btn btn-primary';
  custom.textContent = 'ارسال پیشنهاد';
  if (mode === 'aria-div-open') custom.setAttribute('aria-controls', 'panel');
  if (mode === 'onclick-div-open') {
    custom.setAttribute('onclick', "document.getElementById('panel').style.display='block'");
  }
  if (mode === 'aria-div-open') custom.setAttribute('role', 'button');
  custom.addEventListener('click', () => {
    document.getElementById('panel').style.display = 'block';
    setTimeout(() => document.getElementById('panel').style.transform = 'none', 20);
  });
  old.replaceWith(custom);
}
let ifr = null;
if (mode === 'iframe') {
  // TinyMCE-like: the real editor lives in an iframe and is copied to the textarea on submit only.
  document.getElementById('editor').style.display = 'none';
  f.message.required = false;
  ifr = document.createElement('iframe');
  ifr.className = 'tox-edit-area__iframe';
  ifr.style.cssText = 'width:480px;height:140px';
  ifr.srcdoc = '<body contenteditable="true" style="min-height:100px"></body>';
  f.insertBefore(ifr, f.message);
}
if (mode === 'tinymce') {
  document.getElementById('editor').style.display = 'none';
  f.message.required = false;
  const store = {html: ''};
  const ed = {
    focus() {}, fire() {}, targetElm: f.message,
    setContent(h) { store.html = h; },
    getContent() { return store.html.replace(/<[^>]+>/g, ' '); },
    save() { f.message.value = store.html.replace(/<[^>]+>/g, ' ').trim(); },
  };
  window.tinymce = {get: id => (id === 'message' ? ed : null), editors: [ed]};
}
function showNotice(cls, text) {
  const d = document.createElement('div'); d.className = cls; d.textContent = text; document.body.appendChild(d);
}
document.getElementById('msg_submit_btn').addEventListener('click', async e => {
  if (mode === 'iframe') f.message.value = ifr.contentDocument.body.innerText;
  if (mode === 'tinymce') window.tinymce.editors[0].save();
  if (mode === 'block') { showNotice('toast', 'مدت انجام کار از حداقل مجاز کمتر است'); return; }
  if (mode === 'block-sub') {
    showNotice('swal2-popup', 'اشتراک شما به پایان رسیده است؛ برای ارسال پیشنهاد اشتراک تهیه کنید.');
    return;
  }
  if (!f.message.value.trim()) { showNotice('invalid-feedback', 'متن پیشنهاد الزامی است'); return; }
  const body = new FormData(f); body.set('bidAmount', amount.value.replace(/,/g, ''));
  const r = await fetch(e.target.dataset.href, {method: 'POST', body});
  await r.text();
  document.getElementById('bid_status_custom').textContent = 'پیشنهاد ثبت شد';
});
</script></body></html>"""

RECEIVED: list[dict] = []
HITS: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def do_GET(self):
        HITS.append(self.path)
        if self.path.startswith('/slow/'):
            time.sleep(4)  # a server that does not answer in time
        if self.path.startswith('/slow-script.js'):
            time.sleep(25)  # a third-party script that never answers in time
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8", "replace")
        RECEIVED.append({"path": self.path, "raw": raw})
        body = json.dumps({"message": "پیشنهاد شما با موفقیت ثبت شد"}, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def site():
    RECEIVED.clear()
    HITS.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def _args(base: str, tmp_path, **overrides):
    values = {
        "source_name": "testsite",
        "base_url": base,
        "page_url": f"{base}/project/777",
        "project_id": "777",
        "user_agent": "",
        "cookies": {},
        "form_id": "init_message_form",
        "form_name": "init_message",
        "submitter_id": "msg_submit_btn",
        "endpoint_attribute": "data-href",
        "endpoint_url": f"{base}/conversation/ajax/bid-send/777",
        "field_mapping": {"amount": "bidAmount", "days": "deadline", "description": "message"},
        "proposal_text": "سلام\nاین یک پیشنهاد آزمایشی است.\nخط سوم",
        "amount": 500_000,
        "delivery_days": 14,
        "bid_cfg": {"valid_days": 7, "browser_debug_dir": str(tmp_path / "dbg"), "trace_dir": str(tmp_path / "trace")},
        "auth_cfg": {},
    }
    values.update(overrides)
    return values


def _require_chromium():
    pytest.importorskip("playwright")


@pytest.mark.asyncio
async def test_opens_offcanvas_fills_like_a_human_and_submits(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(**_args(site, tmp_path))
    if "Playwright" in result.message and (
        "نصب نیست" in result.message or "دسترس نیست" in result.message or "در دسترس نیست" in result.message
    ):
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    raw = RECEIVED[0]["raw"]
    assert "500000" in raw and "14" in raw and "SECRET" in raw
    assert "اين" in raw or "این" in raw
    assert "7" in raw  # validDays auto-filled


@pytest.mark.asyncio
async def test_field_failure_never_clicks_and_saves_debug(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            field_mapping={"amount": "bidAmount", "days": "initEscrowPercent", "description": "message"},
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message or "در دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert RECEIVED == []
    assert result.payload_debug["request_sent"] is False
    assert list((tmp_path / "dbg").glob("*.png"))
    html = next((tmp_path / "dbg").glob("*.html")).read_text(encoding="utf-8")
    assert "SECRET" not in html


@pytest.mark.asyncio
async def test_editor_inside_iframe_is_typed_into_not_just_the_hidden_textarea(site, tmp_path):
    """TinyMCE copies its iframe content over the textarea on submit; filling only the textarea sends nothing."""
    _require_chromium()
    result = await submit_js_managed_form(**_args(site, tmp_path, page_url=f"{site}/project/777?mode=iframe"))
    if "نصب نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    assert "پیشنهاد آزمایشی" in RECEIVED[0]["raw"] or "%D9%BE" in RECEIVED[0]["raw"]


@pytest.mark.asyncio
async def test_editor_public_api_is_used_when_present(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=tinymce")
    )
    if "نصب نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1


@pytest.mark.asyncio
async def test_click_without_request_reports_the_sites_own_message(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(**_args(site, tmp_path, page_url=f"{site}/project/777?mode=block"))
    if "نصب نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert RECEIVED == []
    assert result.payload_debug["request_sent"] is False
    assert "حداقل مجاز" in result.message
    assert not result.subscription_required
    assert list((tmp_path / "dbg").glob("*click-no-request.png"))


@pytest.mark.asyncio
async def test_subscription_notice_after_click_stops_the_source(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=block-sub")
    )
    if "نصب نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert result.subscription_required is True
    assert RECEIVED == []


@pytest.mark.asyncio
async def test_images_and_trackers_are_not_downloaded(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(**_args(site, tmp_path))
    if "نصب نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert "/pixel.png" not in HITS


@pytest.mark.asyncio
async def test_anchor_based_bid_opener_with_same_page_href_is_supported(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=anchor-open")
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    assert RECEIVED[0]["path"] == "/conversation/ajax/bid-send/777"


@pytest.mark.asyncio
async def test_submit_button_associated_with_form_outside_form_is_supported(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=external-submit")
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    assert RECEIVED[0]["path"] == "/conversation/ajax/bid-send/777"


@pytest.mark.asyncio
async def test_parscoders_accepts_aria_controlled_custom_element_as_project_cta(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            source_name="parscoders",
            page_url=f"{site}/project/777?mode=aria-div-open",
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    assert RECEIVED[0]["path"] == "/conversation/ajax/bid-send/777"
    assert result.payload_debug["cta_discovery"]["selected_strategy"] == "form_target"


@pytest.mark.asyncio
async def test_parscoders_accepts_unique_delegated_onclick_div_cta(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            source_name="parscoders",
            page_url=f"{site}/project/777?mode=onclick-div-open",
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    assert RECEIVED[0]["path"] == "/conversation/ajax/bid-send/777"
    assert result.payload_debug["cta_discovery"]["selected_strategy"] == "unique_cta_on_project_detail"


@pytest.mark.asyncio
async def test_same_project_detail_links_are_not_misclassified_as_bid_ctas(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            source_name="parscoders",
            page_url=f"{site}/project/777?mode=detail-links",
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    discovery = result.payload_debug["cta_discovery"]
    assert discovery["strong_matches"] == 0
    assert discovery["weak_matches"] == 1
    assert discovery["selected_strategy"] == "unique_cta_on_project_detail"


@pytest.mark.asyncio
async def test_same_project_detail_links_alone_never_trigger_bid_submit(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            source_name="parscoders",
            page_url=f"{site}/project/777?mode=detail-links-no-cta",
            bid_cfg={
                "valid_days": 7,
                "cta_discovery_timeout_ms": 1_500,
                "browser_debug_dir": str(tmp_path / "dbg"),
                "trace_dir": str(tmp_path / "trace"),
            },
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert "دکمه بازکردن فرم" in result.message
    assert result.payload_debug["request_sent"] is False
    assert RECEIVED == []


@pytest.mark.asyncio
async def test_hidden_form_that_does_not_open_is_not_filled_and_is_fully_diagnosed(site, tmp_path):
    _require_chromium()
    bid_cfg = {
        "valid_days": 7,
        "form_open_timeout_ms": 250,
        "form_open_budget_ms": 600,
        "cta_discovery_timeout_ms": 500,
        "browser_debug_dir": str(tmp_path / "dbg"),
        "trace_dir": str(tmp_path / "trace"),
    }
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            page_url=f"{site}/project/777?mode=no-open",
            bid_cfg=bid_cfg,
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert "پنل ارسال واقعاً باز نشد" in result.message
    assert RECEIVED == []
    assert result.payload_debug["request_sent"] is False
    debug = tmp_path / "dbg"
    assert list(debug.glob("*form-did-not-open.png"))
    assert list(debug.glob("*form-did-not-open-viewport.png"))
    html = next(debug.glob("*form-did-not-open.html")).read_text(encoding="utf-8")
    snapshot = next(debug.glob("*form-did-not-open.json")).read_text(encoding="utf-8")
    assert "SECRET" not in html
    assert "SECRET" not in snapshot
    assert "init_message_form" in html
    assert "msg_submit_btn" in snapshot


@pytest.mark.asyncio
async def test_slow_page_names_the_stage_and_retries_once_before_any_click(site, tmp_path):
    _require_chromium()
    bid_cfg = {
        "valid_days": 7,
        "browser_debug_dir": str(tmp_path / "dbg"),
        "trace_dir": str(tmp_path / "trace"),
        "page_load_timeout_seconds": 1,
    }
    result = await submit_js_managed_form(**_args(site, tmp_path, page_url=f"{site}/slow/777", bid_cfg=bid_cfg))
    if "نصب نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert "بازشدن صفحهٔ پروژه" in result.message
    assert "هیچ کلیک یا درخواستی" in result.message
    assert result.payload_debug["request_sent"] is False
    assert result.payload_debug["confirmation"] == "not_submitted"
    assert result.payload_debug["stage"] == "page_load"
    assert sum(1 for hit in HITS if hit.startswith("/slow/")) == 2  # one automatic retry, no more
    assert RECEIVED == []


@pytest.mark.asyncio
async def test_parscoders_opener_below_the_first_screen_is_found(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, source_name="parscoders", page_url=f"{site}/project/777?mode=below-fold")
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1


@pytest.mark.asyncio
async def test_parscoders_opener_rendered_late_by_scripts_is_waited_for(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, source_name="parscoders", page_url=f"{site}/project/777?mode=late-cta")
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1


@pytest.mark.asyncio
async def test_parscoders_tries_next_candidate_when_first_looks_right_but_does_not_open(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, source_name="parscoders", page_url=f"{site}/project/777?mode=decoy-first")
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    assert result.payload_debug["cta_discovery"]["selected_strategy"] == "ordered_try_each"


@pytest.mark.asyncio
async def test_every_attempt_writes_a_readable_trace_and_missing_cta_dumps_page_state(site, tmp_path):
    _require_chromium()
    bid_cfg = {
        "valid_days": 7,
        "cta_discovery_timeout_ms": 1_000,
        "browser_debug_dir": str(tmp_path / "dbg"),
        "trace_dir": str(tmp_path / "trace"),
    }
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            source_name="parscoders",
            page_url=f"{site}/project/777?mode=detail-links-no-cta",
            bid_cfg=bid_cfg,
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    state = result.payload_debug["page_state"]
    assert state["form"]["present"] is True and state["form"]["layout_visible"] is False
    assert any(item["node"].startswith("div#panel") for item in state["form"]["ancestors"])
    lines = (tmp_path / "trace" / "bid_trace.jsonl").read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[-1])
    names = [step["step"] for step in record["steps"]]
    assert names[:3] == ["navigation", "form_lookup", "cta_attempt"] and names[-1] == "result"
    assert "SECRET" not in lines[-1]


@pytest.mark.asyncio
async def test_slow_third_party_script_cannot_keep_the_page_from_running_its_own_scripts(site, tmp_path):
    """The production failure: page stuck in 'loading', opener has no handler yet, click does nothing."""
    _require_chromium()
    bid_cfg = {
        "valid_days": 7,
        "third_party_budget_ms": 1_000,
        "dom_ready_timeout_ms": 1_000,
        "browser_debug_dir": str(tmp_path / "dbg"),
        "trace_dir": str(tmp_path / "trace"),
    }
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=hang-script", bid_cfg=bid_cfg)
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1
    skipped = result.payload_debug.get("skipped_third_party") or []
    assert skipped and skipped[0]["host"] == "localhost"


@pytest.mark.asyncio
async def test_page_stuck_loading_reports_what_it_is_waiting_on(site, tmp_path):
    _require_chromium()
    bid_cfg = {
        "valid_days": 7,
        "browser_block_noise": False,  # nothing rescues the page: the report must name the culprit
        "dom_ready_timeout_ms": 1_000,
        "form_open_timeout_ms": 250,
        "form_open_budget_ms": 1_500,
        "browser_debug_dir": str(tmp_path / "dbg"),
        "trace_dir": str(tmp_path / "trace"),
    }
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=hang-script", bid_cfg=bid_cfg)
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert RECEIVED == []
    waiting = result.payload_debug["pending_requests"]
    assert any(row["host"] == "localhost" and row["path"] == "/slow-script.js" for row in waiting)
    assert result.payload_debug["open_rounds"] >= 1


def test_chromium_is_forced_to_http1_by_default_and_can_be_switched_off():
    from bidpilot.sources.browser_submit import _chromium_args

    assert "--disable-http2" in _chromium_args({}) and "--disable-quic" in _chromium_args({})
    assert _chromium_args({"browser_force_http1": False}) == []
    assert _chromium_args({"browser_force_http1": False, "browser_args": ["--foo", "bad"]}) == ["--foo"]


@pytest.mark.asyncio
async def test_never_stable_opener_is_still_clicked(site, tmp_path):
    _require_chromium()
    result = await submit_js_managed_form(
        **_args(site, tmp_path, page_url=f"{site}/project/777?mode=moving-opener")
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.SUBMITTED, result.message
    assert len(RECEIVED) == 1


@pytest.mark.asyncio
async def test_account_without_proposal_button_reports_the_sites_own_notice(site, tmp_path):
    _require_chromium()
    bid_cfg = {
        "valid_days": 7,
        "cta_discovery_timeout_ms": 1_000,
        "browser_debug_dir": str(tmp_path / "dbg"),
        "trace_dir": str(tmp_path / "trace"),
    }
    result = await submit_js_managed_form(
        **_args(
            site,
            tmp_path,
            source_name="parscoders",
            page_url=f"{site}/project/777?mode=quota-notice",
            bid_cfg=bid_cfg,
        )
    )
    if "نصب نیست" in result.message or "دسترس نیست" in result.message:
        pytest.skip("playwright browser unavailable")
    assert result.status is SubmissionStatus.FAILED
    assert RECEIVED == []
    assert "سهمیه پیشنهاد شما تمام شده است" in result.message
    # report-violation / limited-plan menu items are not openers
    assert result.payload_debug["cta_discovery"].get("candidates", []) == []
