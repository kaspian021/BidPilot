import pytest

from bidpilot.sitepath.schema import PlaybookError, parse_playbook
from bidpilot.sitepath.store import PlaybookStore


def good(**over):
    data = {
        "site": "ponisha",
        "steps": [
            {"op": "click", "selector": "a.send-proposal"},
            {"op": "wait_visible", "selector": "form#bid"},
        ],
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
    store.mark_relearn("ponisha")
    store.mark_relearn("ponisha")
    assert not store.can_relearn("ponisha", 2)
    assert store.sites() == ["ponisha"]


def test_bid_candidate_is_not_active_until_explicit_activation(tmp_path):
    store = PlaybookStore(tmp_path)
    candidate = parse_playbook(good())

    version = store.save_candidate("ponisha", candidate)

    assert store.active("ponisha") is None
    assert store.pending_candidate("ponisha")[0] == version
    assert store.activate_candidate("ponisha", version, expected_active=None)
    assert store.active("ponisha")[0] == version
    assert store.pending_candidate("ponisha") is None


def test_candidate_owner_is_required_for_pending_and_activation(tmp_path):
    store = PlaybookStore(tmp_path)
    version = store.save_candidate("ponisha", parse_playbook(good()), owner_id="owner-a")

    assert store.pending_candidate("ponisha", owner_id="owner-a")[0] == version
    assert store.pending_candidate("ponisha", owner_id="owner-b") is None
    assert not store.activate_candidate("ponisha", version, expected_active=None, owner_id="owner-b")
    assert store.active("ponisha") is None
    assert store.activate_candidate("ponisha", version, expected_active=None, owner_id="owner-a")
    assert store.active("ponisha")[0] == version


def test_discarding_candidate_preserves_previous_active_route(tmp_path):
    store = PlaybookStore(tmp_path)
    active = store.save_new("ponisha", parse_playbook(good()))
    candidate = store.save_candidate("ponisha", parse_playbook(good(submit_selector="button.new")))

    assert store.discard_candidate("ponisha", candidate)
    assert store.active("ponisha")[0] == active
    assert store.pending_candidate("ponisha") is None


def test_site_metadata_round_trips_without_touching_path_versions(tmp_path):
    store = PlaybookStore(tmp_path, suffix=".login")
    assert store.metadata("ponisha") == {}
    version = store.save_new("ponisha", parse_playbook(good()))
    store.update_metadata("ponisha", login_state="relearning", relogin_owner="777")
    assert store.metadata("ponisha") == {"login_state": "relearning", "relogin_owner": "777"}
    assert store.active("ponisha")[0] == version
    store.update_metadata("ponisha", login_state="ready", relogin_owner="")
    assert store.metadata("ponisha")["login_state"] == "ready"
    assert store.active("ponisha")[0] == version


def test_route_claim_is_exclusive_and_manual_only_disables_automatic_replay(tmp_path):
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_schema import parse_login_path

    store = PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    manager = LoginPathManager(store)
    assert manager.mark_relearning("ponisha", owner_id="first", reason="initial")
    assert not manager.mark_relearning("ponisha", owner_id="second", reason="race")
    assert manager.state("ponisha")["relogin_owner"] == "first"
    manager.mark_manual_only("ponisha", reason="external_identity_provider", owner_id="first")
    assert manager.state("ponisha")["login_state"] == "manual_only"
    assert manager.is_available("ponisha")
    assert manager.stored("ponisha") is None


def test_corrupt_file_is_treated_as_empty(tmp_path):
    (tmp_path / "ponisha.json").write_text("{broken", encoding="utf-8")
    assert PlaybookStore(tmp_path).active("ponisha") is None


def test_first_custom_site_login_reuses_registration_analysis_as_inactive_seed(tmp_path, monkeypatch):
    import bidpilot.site_registry as registry_module
    from bidpilot.site_registry import SiteAnalysis
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_schema import parse_login_path

    site = "custom-demo"
    profile = parse_login_path(
        {
            "login_path": "/account/sign-in",
            "methods": [
                {
                    "id": "sms",
                    "label": "ورود پیامکی",
                    "description": "شماره موبایل و کد پیامکی",
                    "phases": [
                        {
                            "inputs": [{"kind": "identifier", "label": "شماره موبایل", "selector": "#phone"}],
                            "submit_selector": "#send",
                        }
                    ],
                    "expects_more": True,
                }
            ],
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "شماره موبایل", "selector": "#phone"}],
                    "submit_selector": "#send",
                }
            ],
        },
        site=site,
    )
    analysis = SiteAnalysis.model_validate(
        {
            "is_freelance_marketplace": True,
            "site_name": "بازار نمونه",
            "confidence": 0.95,
            "summary": "بازار پروژه فریلنسری",
            "evidence": ["فهرست پروژه‌ها", "صفحه جزئیات پروژه"],
            "login_path": "/account/sign-in",
            "listing_path": "/projects",
            "card_selector": "article",
            "title_selector": "h2 a",
            "project_link_selector": "h2 a",
            "detail_path_template": "/projects/{external_id}",
            "login_profile": profile.model_dump(mode="json"),
        }
    )

    class Registry:
        def get(self, site_id):
            return (
                {
                    "site_id": site_id,
                    "status": "approved",
                    "analysis": analysis.model_dump(mode="json"),
                }
                if site_id == site
                else None
            )

    monkeypatch.setattr(registry_module, "get_site_registry", lambda: Registry())
    manager = LoginPathManager(PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path))
    assert manager.mark_relearning(site, owner_id="777", reason="initial_login_learning")
    session, version = manager.new_session(
        site=site,
        base_url="https://custom.example",
        login_url="https://custom.example/login",
        llm=None,
        force_learn=True,
    )
    assert version is None
    assert session.path is not None
    assert session.path.site == site
    assert session.path.login_path == "/account/sign-in"
    assert session.path.methods[0].id == "sms"
    # The registration-time path remains inactive until this user's real browser login succeeds.
    assert manager.store.active(site) is None
    assert manager.pending(site) is None
    assert not manager.is_available(site)


def test_live_login_engine_is_available_without_persisting_a_shared_route(tmp_path):
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_runner import LoginOutcome
    from bidpilot.sitepath.login_schema import parse_login_path

    parsed = parse_login_path(
        {
            "login_path": "/login",
            "phases": [
                {
                    "inputs": [{"kind": "identifier", "label": "ایمیل", "selector": "#email"}],
                    "submit_selector": "#submit",
                }
            ],
        },
        site="ponisha",
    )
    manager = LoginPathManager(PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path))

    # The live DOM engine is available as soon as the marketplace is registered;
    # the user's ephemeral form selectors are never required in the shared store.
    assert manager.is_available("ponisha")
    version = manager.save_pending("ponisha", parsed, owner_id="777")
    assert manager.store.active("ponisha") is None
    assert manager.pending("ponisha")[0] == version
    assert manager.state("ponisha")["login_state"] == "relearning"

    # A wrong password must not activate or discard the sanitized draft.
    class S:
        learned_live = False

    manager.record(
        "ponisha",
        version,
        S(),
        LoginOutcome("bad_login", message="wrong password"),
        owner_id="777",
    )
    assert manager.store.active("ponisha") is None
    assert manager.pending("ponisha")[0] == version

    # A later attempt can reuse the sanitized draft without calling the LLM again.
    session, reused_version = manager.new_session(
        site="ponisha",
        base_url="https://ponisha.ir",
        login_url="https://ponisha.ir/login",
        llm=None,
        force_learn=False,
    )
    assert reused_version == version and session.path.fingerprint() == parsed.fingerprint()

    # Only the browser's proven success promotes that draft to the shared active path.
    manager.record("ponisha", version, S(), LoginOutcome("ok", path=parsed), owner_id="777")
    assert manager.store.active("ponisha")[0] == version
    assert manager.is_available("ponisha")
    assert manager.state("ponisha")["login_state"] == "ready"
    assert manager.store.metadata("ponisha")["pending_version"] is None


def test_login_manager_saves_only_proven_paths_and_relearns_broken_ones(tmp_path):
    from bidpilot.sitepath.login_manager import LoginPathManager
    from bidpilot.sitepath.login_runner import LoginOutcome
    from bidpilot.sitepath.login_schema import parse_login_path

    def path(sel):
        return parse_login_path(
            {
                "login_path": "/login",
                "phases": [
                    {
                        "inputs": [{"kind": "identifier", "label": "نام کاربری", "selector": sel}],
                        "submit_selector": "#go",
                    }
                ],
            },
            site="s",
        )

    mgr = LoginPathManager(PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path))

    class S:
        learned_live = True

    # a path nobody proved is never stored or marked available
    assert not mgr.is_available("s")
    mgr.record("s", None, S(), LoginOutcome("bad_login", path=path("#a")))
    assert mgr.stored("s") is None and not mgr.is_available("s")
    mgr.record("s", None, S(), LoginOutcome("ok", path=path("#a")))
    v, _ = mgr.stored("s")
    assert mgr.is_available("s") and mgr.state("s")["login_state"] == "ready"
    # wrong passwords and captchas never count against the stored path
    for status in ("bad_login", "captcha", "transient"):
        mgr.record("s", v, S(), LoginOutcome(status))
    assert mgr.stored("s") is not None
    # the form changed: two structural failures -> ignore the stored path so it is learned again
    S.learned_live = False
    mgr.record("s", v, S(), LoginOutcome("structural", path=path("#a")))
    mgr.record("s", v, S(), LoginOutcome("structural", path=path("#a")))
    assert mgr.stored("s") is None and not mgr.is_available("s")
    mgr.mark_relearning("s", owner_id="777", reason="schema_changed")
    assert mgr.state("s")["login_state"] == "relearning"
    S.learned_live = True
    mgr.record("s", None, S(), LoginOutcome("ok", path=path("#new")))
    assert mgr.stored("s")[0] == v + 1
    assert mgr.is_available("s") and mgr.state("s")["relogin_owner"] == ""
    # the playbook store and the login store never mix their files
    assert PlaybookStore(tmp_path).sites() == []
