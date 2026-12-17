from bidpilot.config import FiltersConfig, Profile
from bidpilot.filters import ProjectFilter, derive_skill_keywords, normalise_keyword
from bidpilot.models import Budget, Project

PROFILE = Profile(
    first_name="علی",
    full_name="علی اقبالی",
    role="برنامه‌نویس موبایل و بک‌اند",
    stack=["Flutter", "Dart", "ASP.NET Core", "C#", "SQL Server", "FastAPI"],
)


def make_project(title: str, description: str = "", *, budget: Budget | None = None) -> Project:
    return Project(
        source="mock",
        external_id="1",
        title=title,
        description=description,
        budget=budget,
        skills=[],
    )


def filtered() -> ProjectFilter:
    return ProjectFilter(
        FiltersConfig(),
        profile_skills=list(PROFILE.stack),
        profile_role=PROFILE.role,
    )


def test_keywords_come_from_the_profile():
    words = derive_skill_keywords(PROFILE.stack, PROFILE.role)

    assert "flutter" in words and "fastapi" in words
    # Generic role words are dropped, including when they lead a role phrase.
    assert "برنامه‌نویس" not in words
    assert "برنامه نویس" not in words
    assert normalise_keyword("ASP.NET  Core") == "asp.net core"


def test_compound_role_extracts_each_skill():
    words = derive_skill_keywords(["Dart"], "مهندس Flutter و .NET")

    assert "dart" in words
    assert "flutter" in words
    assert ".net" in words
    assert "مهندس flutter و .net" not in words


def test_aspnet_core_profile_skill_matches_dotnet_project():
    flt = ProjectFilter(
        FiltersConfig(),
        profile_skills=["ASP.NET Core"],
    )
    project = Project(
        source="mock",
        external_id="2",
        title="توسعه نرم افزار بک‌اند",
        budget=Budget(min=500_000, max=1_000_000),
        skills=[".NET"],
    )

    decision = flt.evaluate(project)

    assert decision.allowed, decision.reason


def test_dotnet_in_compound_profile_role_matches_dotnet_project():
    flt = ProjectFilter(
        FiltersConfig(),
        profile_skills=["Flutter"],
        profile_role="مهندس Flutter و .NET",
    )
    project = Project(
        source="mock",
        external_id="3",
        title="ساخت ربات",
        budget=Budget(min=500_000, max=1_000_000),
        skills=[".NET"],
    )

    decision = flt.evaluate(project)

    assert decision.allowed, decision.reason


def test_a_project_without_a_budget_is_skipped_by_default():
    decision = filtered().evaluate(make_project("ساخت اپلیکیشن فلاتر"))

    assert not decision.allowed
    assert "بودجه" in decision.reason


def test_unknown_budget_is_allowed_when_the_rule_is_off():
    flt = ProjectFilter(
        FiltersConfig(require_budget=False),
        profile_skills=list(PROFILE.stack),
    )
    assert flt.evaluate(make_project("ساخت اپلیکیشن فلاتر")).allowed


def test_defer_budget_relaxes_only_the_unknown_budget_rule():
    """Preview/dry-run (defer_budget=True) pass no-budget projects; live does not,
    and every other rule keeps applying in the deferred flow."""
    flt = filtered()
    no_budget = make_project("ساخت اپلیکیشن فلاتر")

    assert not flt.evaluate(no_budget).allowed
    assert "بودجه" in flt.evaluate(no_budget).reason
    assert flt.evaluate(no_budget, defer_budget=True).allowed

    # deferring the budget rule must not disable skill matching
    unrelated = make_project("طراحی لوگو فروشگاه", "طراحی لوگو و بنر تبلیغاتی")
    decision = flt.evaluate(unrelated, defer_budget=True)
    assert not decision.allowed
    assert "مهارت" in decision.reason

    # …nor the budget range rules when a budget *is* stated
    too_small = make_project("ساخت اپلیکیشن فلاتر", budget=Budget(min=10_000, max=20_000))
    flt_range = ProjectFilter(
        FiltersConfig(min_budget=100_000),
        profile_skills=list(PROFILE.stack),
    )
    decision = flt_range.evaluate(too_small, defer_budget=True)
    assert not decision.allowed
    assert "حداقل" in decision.reason


def test_unrelated_projects_are_rejected():
    dec = filtered().evaluate(
        make_project("طراحی لوگو فروشگاه", "طراحی لوگو و بنر تبلیغاتی", budget=Budget(min=500_000))
    )

    assert not dec.allowed
    assert "مهارت" in dec.reason


def test_a_project_matching_an_alias_is_accepted():
    dec = filtered().evaluate(
        make_project("توسعه اپلیکیشن با فلاتر", "اپ موبایل", budget=Budget(min=2_000_000, max=4_000_000))
    )

    assert dec.allowed, dec.reason


def test_budget_range_and_excluded_words_still_work():
    flt = ProjectFilter(
        FiltersConfig(min_budget=1_000_000, max_budget=10_000_000, exclude_keywords=["هک"]),
        profile_skills=list(PROFILE.stack),
    )
    assert not flt.evaluate(make_project("ساخت اپ با Flutter", budget=Budget(min=200_000))).allowed
    assert not flt.evaluate(make_project("هک اکانت", "Flutter", budget=Budget(min=2_000_000))).allowed
    assert flt.evaluate(make_project("ساخت اپ با Flutter", budget=Budget(min=2_000_000))).allowed


def test_pre_enrichment_filter_defers_detail_rules_but_keeps_exclusions():
    from bidpilot.filters import without_detail_constraints

    config = FiltersConfig(
        exclude_keywords=["هک"],
        min_budget=1_000_000,
        max_budget=10_000_000,
        skip_negotiable=True,
    )
    pre = ProjectFilter(
        without_detail_constraints(config),
        profile_skills=list(PROFILE.stack),
        profile_role=PROFILE.role,
    )
    # Cards often contain neither a budget nor skills/full description.
    listing_card = make_project("پروژه عمومی")
    assert pre.evaluate(listing_card).allowed
    assert (
        not ProjectFilter(config, profile_skills=list(PROFILE.stack), profile_role=PROFILE.role)
        .evaluate(listing_card)
        .allowed
    )

    # Explicit negative rules are safe to apply before opening the detail page.
    forbidden = make_project("هک اکانت با Flutter")
    assert not pre.evaluate(forbidden).allowed

    # Once detail data is loaded, the unchanged strict filter is authoritative.
    enriched = listing_card.model_copy(
        update={"title": "ساخت اپلیکیشن Flutter", "budget": Budget(min=2_000_000), "skills": ["Flutter"]}
    )
    assert (
        ProjectFilter(config, profile_skills=list(PROFILE.stack), profile_role=PROFILE.role)
        .evaluate(enriched)
        .allowed
    )


def test_listing_filter_defers_only_untrusted_ai_page_text_exclusions():
    config = FiltersConfig(
        exclude_keywords=["هک"],
        require_budget=False,
        require_skill_match=False,
    )
    flt = ProjectFilter(config)
    project = Project(
        source="ponisha",
        external_id="ai-page-text",
        title="هک اکانت در پروژه پیشنهادی کناری",
        description="شرح کل صفحه شامل محتوای یک پروژه کناری درباره هک است.",
        skills=["هک"],
        category="هک",
        raw={"discovered_by": "ai", "description_source": "page_text"},
    )

    assert flt.evaluate(project, listing_stage=True).allowed
    assert not flt.evaluate(project).allowed

    selector_project = project.model_copy(
        update={
            "raw": {
                "discovered_by": "selectors",
                "description_source": "html_selector",
            }
        }
    )
    assert not flt.evaluate(selector_project, listing_stage=True).allowed


def test_unverified_required_detail_scope_fails_closed_even_without_filters():
    project = Project(
        source="ponisha",
        external_id="missing-detail-scope",
        title="پروژه عمومی",
        raw={"detail_scope_required": True, "detail_scope_found": False},
    )
    flt = ProjectFilter(FiltersConfig(require_budget=False, require_skill_match=False))

    decision = flt.evaluate(project)

    assert not decision.allowed
    assert "محدوده" in decision.reason


def test_empty_profile_blocks_everything_until_it_is_filled():
    dec = ProjectFilter(FiltersConfig()).evaluate(make_project("ساخت اپ", budget=Budget(min=2_000_000)))

    assert not dec.allowed
    assert "/profile" in dec.reason


def test_skill_name_glosses_do_not_hide_a_match():
    flt = ProjectFilter(
        FiltersConfig(require_budget=False),
        profile_skills=["داده کاوی", "Python"],
    )
    project = Project(
        source="ponisha",
        external_id="765971",
        title="پروژه داده",
        skills=["پایتون (Python)", "داده کاوی (Data Mining)"],
    )

    decision = flt.evaluate(project)

    assert decision.allowed, decision.reason
    matched, profile_skill, project_skill = flt.match_skill(project)
    assert matched
    assert profile_skill in flt.skill_keywords
    assert project_skill in project.skills


def test_a_genuinely_unrelated_skill_still_fails():
    flt = ProjectFilter(FiltersConfig(require_budget=False), profile_skills=["سئو (SEO)"])
    project = Project(
        source="ponisha",
        external_id="765971",
        title="پروژه پایتون",
        skills=["پایتون (Python)"],
    )

    decision = flt.evaluate(project)

    assert not decision.allowed
    assert "مهارت" in decision.reason


def test_explicit_keywords_override_the_profile():
    flt = ProjectFilter(
        FiltersConfig(skill_keywords=["وردپرس"]),
        profile_skills=list(PROFILE.stack),
    )

    assert flt.skill_keywords == ["وردپرس"]
    assert flt.describe_keywords() == "وردپرس"


def test_short_forbidden_keyword_does_not_match_inside_other_words():
    from bidpilot.filters import has_keyword

    assert not has_keyword("ارائه راه‌کار مناسب و راهکارهای جدید", ["هک"])
    assert not has_keyword("چند هکتار زمین", ["هک"])
    assert has_keyword("تست نفوذ و هک وب‌سایت", ["هک"])
    assert has_keyword("استخدام هکر", ["هک"])
    assert has_keyword("web scraping bot", ["scrap"])  # long keywords still match inflections
    assert has_keyword("scraping", ["scrap"])
    assert not has_keyword("maintain servers", ["ai"])
