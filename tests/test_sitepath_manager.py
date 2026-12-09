import asyncio

from bidpilot.models import SubmissionResult, SubmissionStatus
from bidpilot.sitepath.learner import LearnOutcome
from bidpilot.sitepath.manager import SitePathManager
from bidpilot.sitepath.schema import parse_playbook
from bidpilot.sitepath.store import PlaybookStore


def pb(sel="#go"):
    return parse_playbook(
        {
            "site": "s",
            "steps": [],
            "fields": {"amount": {"selector": "#a"}, "description": {"selector": "#d", "kind": "textarea"}},
            "submit_selector": sel,
            "success": {"text_contains": ["ok"]},
        }
    )


def res(ok=False, *, path=False, **kw):
    debug = {"path_problem": path, **kw.pop("debug", {})}
    return SubmissionResult(
        status=SubmissionStatus.SUBMITTED if ok else SubmissionStatus.FAILED,
        message=kw.pop("message", "x"),
        payload_debug=debug,
        **kw,
    )


class Harness:
    def __init__(self, tmp_path, runs, learns=()):
        self.runs, self.learns, self.learn_calls, self.run_calls = list(runs), list(learns), 0, []
        self.mgr = SitePathManager(PlaybookStore(tmp_path), runner=self.runner, learner=self.learner)
        self.legacy_calls = 0

    async def runner(self, playbook, **kw):
        self.run_calls.append(playbook.submit_selector)
        return self.runs.pop(0)

    async def learner(self, **kw):
        self.learn_calls += 1
        await asyncio.sleep(0.01)
        return self.learns.pop(0)

    async def bid(self, legacy_result=None, llm=object(), owner_id=None):
        async def legacy():
            self.legacy_calls += 1
            return legacy_result or res(False, message="فرم HTML ارسال پیشنهاد شناسایی نشد")

        return await self.mgr.submit(
            site="s",
            legacy=legacy,
            llm_factory=lambda: llm,
            run_kwargs={},
            learn_kwargs={},
            owner_id=owner_id,
        )


def test_builtin_success_never_calls_ai(tmp_path):
    h = Harness(tmp_path, [])
    out = asyncio.run(h.bid(res(True)))
    assert out.status == SubmissionStatus.SUBMITTED and h.learn_calls == 0 and not h.run_calls


def test_limit_or_unrelated_builtin_failure_does_not_learn(tmp_path):
    h = Harness(tmp_path, [])
    asyncio.run(h.bid(res(False, subscription_required=True, debug={"limit": "daily"})))
    asyncio.run(h.bid(res(False, message="timeout شبکه")))
    assert h.learn_calls == 0


def test_structural_failure_learns_once_and_shares_with_concurrent_users(tmp_path):
    h = Harness(tmp_path, [res(True), res(True)], [LearnOutcome(playbook=pb(), reason="learned")])

    async def both():
        return await asyncio.gather(h.bid(), h.bid())

    a, b = asyncio.run(both())
    assert h.learn_calls == 1 and h.mgr.store.active("s")[0] == 1
    assert a.status == b.status == SubmissionStatus.SUBMITTED
    # later bids use the stored path directly, builtin flow is not touched again
    h.runs.append(res(True))
    before = h.legacy_calls
    asyncio.run(h.bid())
    assert h.legacy_calls == before and h.learn_calls == 1


def test_learned_candidate_is_not_shared_until_site_confirms_submission(tmp_path):
    first_result = res(False, path=False, message="ثبت پیشنهاد تأیید نشد")
    h = Harness(tmp_path, [first_result], [LearnOutcome(playbook=pb(), reason="learned")])

    first = asyncio.run(h.bid())

    assert first.status == SubmissionStatus.FAILED
    assert h.mgr.store.active("s") is None
    assert h.mgr.store.pending_candidate("s") is not None

    h.runs.append(res(True))
    second = asyncio.run(h.bid())

    assert second.status is SubmissionStatus.SUBMITTED
    assert h.mgr.store.active("s")[0] == 1
    assert h.mgr.store.pending_candidate("s") is None
    assert h.learn_calls == 1


def test_unverified_candidate_is_private_until_owner_confirms_first_bid(tmp_path):
    h = Harness(
        tmp_path,
        [res(False, path=False, message="ثبت پیشنهاد تأیید نشد"), res(True), res(True)],
        [LearnOutcome(playbook=pb(), reason="learned")],
    )

    first = asyncio.run(h.bid(owner_id="user-a"))
    assert first.status is SubmissionStatus.FAILED
    assert h.mgr.store.active("s") is None
    assert h.mgr.store.pending_candidate("s", owner_id="user-a") is not None
    assert h.mgr.store.pending_candidate("s", owner_id="user-b") is None

    blocked = asyncio.run(h.bid(owner_id="user-b"))
    assert blocked.status is SubmissionStatus.FAILED
    assert blocked.payload_debug["shared_candidate_pending"] is True
    assert h.run_calls == ["#go"]

    accepted = asyncio.run(h.bid(owner_id="user-a"))
    assert accepted.status is SubmissionStatus.SUBMITTED
    assert h.mgr.store.active("s")[0] == 1

    # The now-verified shared route is available to a different user's session.
    shared = asyncio.run(h.bid(owner_id="user-b"))
    assert shared.status is SubmissionStatus.SUBMITTED
    assert h.run_calls == ["#go", "#go", "#go"]


def test_dry_run_never_activates_a_shared_bid_path(tmp_path):
    dry = SubmissionResult(status=SubmissionStatus.DRY_RUN, message="dry run")
    h = Harness(tmp_path, [dry], [LearnOutcome(playbook=pb(), reason="learned")])

    result = asyncio.run(h.bid())

    assert result.status is SubmissionStatus.DRY_RUN
    assert h.mgr.store.active("s") is None
    assert h.mgr.store.pending_candidate("s") is not None


def test_structurally_broken_candidate_is_discarded_without_activating(tmp_path):
    h = Harness(
        tmp_path,
        [res(False, path=True, message="field not found")],
        [LearnOutcome(playbook=pb(), reason="learned")],
    )

    result = asyncio.run(h.bid())

    assert result.status is SubmissionStatus.FAILED
    assert h.mgr.store.active("s") is None
    assert h.mgr.store.pending_candidate("s") is None


def test_no_llm_keeps_original_diagnosis(tmp_path):
    h = Harness(tmp_path, [])
    out = asyncio.run(h.bid(llm=None))
    assert "شناسایی نشد" in out.message and h.learn_calls == 0


def test_self_heal_after_three_path_failures_and_daily_cap(tmp_path):
    h = Harness(tmp_path, [res(True)], [LearnOutcome(playbook=pb(), reason="learned")])
    asyncio.run(h.bid())  # learns v1, verified by first success
    h.runs += [res(path=True), res(path=True), res(path=True), res(True)]
    h.learns.append(LearnOutcome(playbook=pb("#new"), reason="learned"))
    for _ in range(3):
        out = asyncio.run(h.bid())
    assert h.learn_calls == 2 and out.status == SubmissionStatus.SUBMITTED
    assert h.mgr.store.active("s")[0] == 2 and h.run_calls[-1] == "#new"
    assert out.payload_debug["playbook_relearned"] is True


def test_relearned_path_that_is_worse_is_rolled_back(tmp_path):
    h = Harness(tmp_path, [res(True)], [LearnOutcome(playbook=pb(), reason="learned")])
    asyncio.run(h.bid())
    h.runs += [res(path=True)] * 3 + [res(path=True)]
    h.learns.append(LearnOutcome(playbook=pb("#bad"), reason="learned"))
    for _ in range(3):
        asyncio.run(h.bid())
    assert h.mgr.store.active("s")[0] == 1  # restored


def test_site_messages_do_not_count_against_the_path(tmp_path):
    h = Harness(tmp_path, [res(True)] + [res(False, path=False)] * 5, [LearnOutcome(playbook=pb())])
    asyncio.run(h.bid())
    for _ in range(5):
        asyncio.run(h.bid())
    assert h.learn_calls == 1 and h.mgr.store.stats("s")["streak"] == 0


def test_failed_learning_has_cooldown(tmp_path):
    h = Harness(tmp_path, [], [LearnOutcome(reason="not_found_in_rounds")])
    asyncio.run(h.bid())
    asyncio.run(h.bid())
    assert h.learn_calls == 1


def test_failed_learning_reports_why_instead_of_staying_silent(tmp_path):
    h = Harness(tmp_path, [], learns=[LearnOutcome(reason="not_found_in_rounds", rounds=6)])
    out = asyncio.run(h.bid())
    assert out.payload_debug["learn_failed"] == "not_found_in_rounds after 6 round(s)"


def test_missing_llm_is_reported_as_the_reason(tmp_path):
    h = Harness(tmp_path, [])
    out = asyncio.run(h.bid(llm=None))
    assert h.learn_calls == 0
    assert out.payload_debug["learn_failed"] == "no_llm_configured"
