from bidpilot.sitepath.login_catalog import LoginMethodCatalog, LoginMethodSummary
from bidpilot.sitepath.login_manager import LoginPathManager
from bidpilot.sitepath.login_runner import LoginOutcome
from bidpilot.sitepath.login_schema import (
    LoginInput,
    LoginMethodOption,
    LoginPath,
    LoginPhase,
    parse_login_path,
)
from bidpilot.sitepath.store import PlaybookStore


def _route(site: str, method_id: str, selector: str) -> LoginPath:
    phase = LoginPhase(
        inputs=[LoginInput(kind="identifier", label="ایمیل", selector=selector)],
        submit_selector="#submit",
    )
    option = LoginMethodOption(
        id=method_id,
        label="ورود با " + method_id,
        phases=[phase],
    )
    return parse_login_path(
        {
            "site": site,
            "login_path": "/login",
            "phases": [phase.model_dump(mode="json")],
            "methods": [option.model_dump(mode="json")],
            "active_method_id": method_id,
        },
        site=site,
    )


class _LearnedSession:
    learned_live = True


def test_catalog_puts_the_recommended_method_first_and_keeps_only_public_metadata():
    catalog = LoginMethodCatalog(
        site="sample",
        login_path="/login",
        methods=[
            LoginMethodSummary(id="sms", label="ورود با پیامک", trigger_selector="#sms-tab"),
            LoginMethodSummary(id="password", label="ورود با رمز"),
        ],
        recommended_method_id="password",
        recommendation_reason="این روش در صفحه مراحل کمتری دارد",
    )

    assert [method.id for method in catalog.methods] == ["password", "sms"]
    assert all(not hasattr(method, "phases") for method in catalog.methods)


def test_each_successfully_verified_method_has_an_independent_shared_route(tmp_path):
    manager = LoginPathManager(
        PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    )
    catalog = LoginMethodCatalog(
        site="sample",
        login_path="/login",
        methods=[
            LoginMethodSummary(id="password", label="ورود با رمز"),
            LoginMethodSummary(id="sms", label="ورود با پیامک", trigger_selector="#sms-tab"),
        ],
        recommended_method_id="password",
    )
    manager.save_catalog("sample", catalog)

    password_path = _route("sample", "password", "#email")
    manager.record_method(
        "sample", "password", None, _LearnedSession(), LoginOutcome("ok", path=password_path)
    )
    password_version, stored_password = manager.stored_method("sample", "password")

    assert manager.stored_method("sample", "sms") is None
    assert manager.is_available("sample")
    assert manager.state("sample")["login_state"] == "ready"

    sms_path = _route("sample", "sms", "#phone")
    manager.record_method(
        "sample", "sms", None, _LearnedSession(), LoginOutcome("ok", path=sms_path)
    )

    assert manager.stored_method("sample", "password")[0] == password_version
    assert manager.stored_method("sample", "password")[1].fingerprint() == stored_password.fingerprint()
    assert manager.stored_method("sample", "sms")[1].active_method_id == "sms"
    assert manager.store.active("sample") is None


def test_catalog_is_not_an_automatic_login_route_until_one_method_is_proven(tmp_path):
    manager = LoginPathManager(
        PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    )
    manager.save_catalog(
        "sample",
        LoginMethodCatalog(
            site="sample",
            login_path="/login",
            methods=[LoginMethodSummary(id="password", label="ورود با رمز")],
            recommended_method_id="password",
        ),
    )

    assert manager.catalog("sample") is not None
    assert manager.state("sample")["login_state"] == "ready"
    assert manager.state("sample")["has_path"] is False
    assert manager.is_available("sample") is False


def test_unconfirmed_method_path_is_not_persisted(tmp_path):
    manager = LoginPathManager(
        PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    )
    manager.save_catalog(
        "sample",
        LoginMethodCatalog(
            site="sample",
            login_path="/login",
            methods=[LoginMethodSummary(id="password", label="ورود با رمز")],
            recommended_method_id="password",
        ),
    )

    manager.record_method(
        "sample",
        "password",
        None,
        _LearnedSession(),
        LoginOutcome("transient", path=_route("sample", "password", "#email")),
    )

    assert manager.stored_method("sample", "password") is None



def test_method_learning_leases_are_exclusive_per_method_not_per_site(tmp_path):
    manager = LoginPathManager(
        PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    )

    assert manager.claim_method_learning("sample", "password", owner_id="user-a")
    assert not manager.claim_method_learning("sample", "password", owner_id="user-b")
    # A different method on the same site can be learned concurrently.
    assert manager.claim_method_learning("sample", "sms", owner_id="user-b")

    assert manager.method_state("sample", "password") == "relearning"
    assert manager.method_state("sample", "sms") == "relearning"

    manager.release_method_learning(
        "sample", "password", owner_id="user-a", reason="test_release"
    )
    assert manager.method_state("sample", "password") == "unlearned"
    assert manager.method_state("sample", "sms") == "relearning"


def test_broken_method_does_not_pause_another_verified_method(tmp_path):
    manager = LoginPathManager(
        PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    )
    manager.save_catalog(
        "sample",
        LoginMethodCatalog(
            site="sample",
            login_path="/login",
            methods=[
                LoginMethodSummary(id="password", label="ورود با رمز"),
                LoginMethodSummary(id="sms", label="ورود با پیامک"),
            ],
            recommended_method_id="password",
        ),
    )
    password_path = _route("sample", "password", "#email")
    sms_path = _route("sample", "sms", "#phone")
    manager.record_method(
        "sample", "password", None, _LearnedSession(), LoginOutcome("ok", path=password_path)
    )
    manager.record_method(
        "sample", "sms", None, _LearnedSession(), LoginOutcome("ok", path=sms_path)
    )
    password_version = manager.stored_method("sample", "password")[0]

    for _ in range(2):
        manager.record_method(
            "sample",
            "password",
            password_version,
            _LearnedSession(),
            LoginOutcome("structural", path=password_path),
        )

    assert manager.method_state("sample", "password") == "paused"
    assert manager.stored_method("sample", "password") is None
    assert manager.stored_method("sample", "sms") is not None
    assert manager.is_available("sample")
    assert manager.state("sample")["login_state"] == "ready"


def test_paused_legacy_route_is_not_migrated_into_a_verified_method(tmp_path):
    manager = LoginPathManager(
        PlaybookStore(tmp_path, suffix=".login", parser=parse_login_path)
    )
    legacy = _route("sample", "password", "#email")
    version = manager.store.save_new("sample", legacy, activate=True)
    manager.store.update_metadata("sample", login_state="paused")
    manager.store.record("sample", version, False)

    assert manager.catalog("sample", migrate_legacy=True) is None
    assert manager.store.active("sample")[0] == version
    assert manager.stored_method("sample", "password") is None
