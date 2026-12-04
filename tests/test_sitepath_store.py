import pytest

from bidpilot.sitepath.schema import PlaybookError, parse_playbook
from bidpilot.sitepath.store import PlaybookStore


def good(**over):
    data = {
        "site": "ponisha",
        "steps": [{"op": "click", "selector": "a.send-proposal"}, {"op": "wait_visible", "selector": "form#bid"}],
        "fields": {
            "amount": {"selector": "input[name=amount]"},
            "days": {"selector": "input[name=days]"},
            "description": {"selector": "textarea[name=desc]", "kind": "textarea"},
        },
        "submit_selector": "form#bid button[type=submit]",
        "success": {"text_contains": ["پیشنهاد شما ثبت شد"]},
    }
    data.update(over)
    return data


def test_valid_playbook_parses():
    pb = parse_playbook(good())
    assert pb.site == "ponisha" and len(pb.steps) == 2 and pb.fingerprint()


@pytest.mark.parametrize(
    "bad",
    [
        good(steps=[{"op": "eval", "selector": "x"}]),
        good(steps=[{"op": "click", "selector": "a{color:red}"}]),
        good(steps=[{"op": "click", "selector": "javascript:alert(1)"}]),
        good(steps=[{"op": "wait_ms", "ms": 999999}]),
        good(steps=[{"op": "click", "selector": "a"}] * 13),
        good(fields={"amount": {"selector": "input"}}),  # description missing
        good(fields={**good()["fields"], "password": {"selector": "input"}}),
        good(success={}),
        good(start_path="https://evil.example/x"),
        good(notes="token: abcdefghijklmnopqrstuvwxyz"),
        good(submit_selector="button[data-k='sk-abcdefghijklmnop1234']"),
    ],
)
def test_unsafe_or_malformed_rejected(bad):
    with pytest.raises(PlaybookError):
        parse_playbook(bad)


def test_store_versions_stats_rollback_and_cap(tmp_path):
    store = PlaybookStore(tmp_path)
    assert store.active("ponisha") is None
    v1 = store.save_new("ponisha", parse_playbook(good()))
    v2 = store.save_new("ponisha", parse_playbook(good(submit_selector="button.go")))
    assert (v1, v2) == (1, 2) and store.active("ponisha")[0] == 2
    assert store.record("ponisha", 2, False) == 1 and store.record("ponisha", 2, False) == 2
    assert store.record("ponisha", 2, True) == 0
    assert store.rollback("ponisha") == 1 and store.active("ponisha")[0] == 1
    assert store.can_relearn("ponisha", 2)
    store.mark_relearn("ponisha"); store.mark_relearn("ponisha")
    assert not store.can_relearn("ponisha", 2)
    assert store.sites() == ["ponisha"]


def test_corrupt_file_is_treated_as_empty(tmp_path):
    (tmp_path / "ponisha.json").write_text("{broken", encoding="utf-8")
    assert PlaybookStore(tmp_path).active("ponisha") is None
