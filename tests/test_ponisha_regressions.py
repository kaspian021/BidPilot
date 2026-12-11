from __future__ import annotations

from types import SimpleNamespace

import pytest

from bidpilot.credentials import SiteCredentials
from bidpilot.models import Budget, Project
from bidpilot.sources.html_market import HtmlMarketSource
from bidpilot.sources.html_parser import enrich_from_detail
from bidpilot.sources.ponisha.adapter import load_default_settings


def test_ponisha_detail_scope_replaces_ai_title_and_contaminated_description():
    html = """
    <html><body>
      <main>
        <span>باز</span>
        <h1>سیستم ترجمه فارسی به انگلیسی با API هوش مصنوعی</h1>
        <p>زمان باقی‌مانده برای ارسال پیشنهاد</p>
        <div class="description">
          یک سیستم برای ترجمه متن از فارسی به انگلیسی با استفاده از API هوش مصنوعی می‌خواهم.
          انتخاب سرویس و مدل مناسب بر عهده مجری است.
        </div>
        <h3>مهارت‌های مورد نیاز</h3>
        <span>هوش مصنوعی (AI)</span>
      </main>
      <aside>
        <h2>تولید دو ویدئوی تبلیغاتی 30 ثانیه‌ای با هوش مصنوعی</h2>
        <a href="/project/765111/video">پروژه مرتبط</a>
        <a href="/project/765112/video">پروژه مرتبط دیگر</a>
        <p>این پروژه درباره هک و موضوعات نامرتبط است.</p>
      </aside>
    </body></html>
    """
    wrong_page_description = "شرح پروژه‌ی دیگر که شامل واژه‌ی هک است. " * 80
    project = Project(
        source="ponisha",
        external_id="765499",
        title="تولید دو ویدئوی تبلیغاتی 30 ثانیه‌ای با هوش مصنوعی",
        url="https://ponisha.ir/project/765499/system",
        description=wrong_page_description,
        raw={"discovered_by": "ai", "description_source": "page_text"},
    )
    settings = {
        "require_project_scope_for_budget": True,
        "require_project_scope_for_details": True,
        "prefer_detail_heading": True,
        "prefer_scoped_description_fallback": True,
        "detail_fields": {"description": [".description"], "budget": [], "skills": []},
        "description_fallback": {
            "start_markers": ["زمان باقی‌مانده برای ارسال پیشنهاد"],
            "end_markers": ["مهارت‌های مورد نیاز"],
        },
    }

    enriched = enrich_from_detail(html, project, settings)

    assert enriched.title == "سیستم ترجمه فارسی به انگلیسی با API هوش مصنوعی"
    assert "ترجمه متن از فارسی به انگلیسی" in enriched.description
    assert "هک" not in enriched.description
    assert "تولید دو ویدئوی تبلیغاتی" not in enriched.description
    assert enriched.raw["detail_page_text_chars"] > len(enriched.description)
    assert enriched.raw["detail_scope_required"] is True
    assert enriched.raw["detail_scope_found"] is True


def test_ponisha_skills_fall_back_to_scoped_text_when_selectors_miss():
    """Live Ponisha renders chips with hashed Chakra classes, so the generic
    `.project-skills .tag` selectors miss; the section's own text still holds
    the tags and must be recovered from inside the project scope."""
    html = """
    <html><head><title>طراحی و توسعه دستیار هوشمند مدیریت قراردادها | پونیشا</title></head>
    <body>
      <div class="css-1depv4d">
        <h1>طراحی و توسعه دستیار هوشمند مدیریت قراردادها</h1>
        <p>زمان باقی‌مانده برای ارسال پیشنهاد</p>
        <div class="description">
          دستیار هوشمندی برای مدیریت قراردادهای شرکت طراحی و توسعه شود و اطلاعات مهم
          قراردادها را استخراج کند. هزینه پیشنهادی را اعلام کنید.
        </div>
        <h3>مهارت‌های مورد نیاز</h3>
        <div><a href="#">توسعه چت‌بات هوش مصنوعی (AI Chatbot Development)</a></div>
        <div><a href="#">پیاده‌سازی RAG (RAG Implementation)</a></div>
        <div><a href="#">Document AI (OCR+LLM)</a></div>
        <div><a href="#">استخراج داده از اسناد</a></div>
        <h4>توضیحات بیشتر</h4>
        <p>aut.civil کارفرما این پروژه است.</p>
      </div>
      <aside>
        <a href="/project/765111/system">پروژه مرتبط</a>
        <a href="/project/765112/system">پروژه مرتبط دیگر</a>
      </aside>
    </body></html>
    """
    project = Project(
        source="ponisha",
        external_id="765818",
        title="طراحی و توسعه دستیار هوشمند مدیریت قراردادها",
        skills=["مهارت قدیمی"],
    )
    settings = {
        "require_project_scope_for_budget": True,
        "require_project_scope_for_details": True,
        "prefer_detail_heading": True,
        "prefer_scoped_description_fallback": True,
        "detail_fields": {
            "description": [".project-description"],
            "budget": [".project-budget"],
            "skills": [".project-skills .tag"],
            "category": [".project-category"],
            "employer": [".project-owner"],
        },
        "description_fallback": {
            "start_markers": ["زمان باقی‌مانده برای ارسال پیشنهاد"],
            "end_markers": ["مهارت‌های مورد نیاز", "توضیحات بیشتر"],
        },
        "skills_fallback": {
            "start_markers": ["مهارت‌های مورد نیاز"],
            "end_markers": ["توضیحات بیشتر", "سرویس‌های مرتبط"],
        },
    }

    enriched = enrich_from_detail(html, project, settings)

    assert enriched.raw["detail_scope_found"] is True
    assert "دستیار هوشمندی برای مدیریت" in enriched.description
    assert "پیاده‌سازی RAG (RAG Implementation)" in enriched.skills
    assert "توسعه چت‌بات هوش مصنوعی (AI Chatbot Development)" in enriched.skills
    assert "Document AI (OCR+LLM)" in enriched.skills
    assert "استخراج داده از اسناد" in enriched.skills
    # the section ends at its marker: the employer block is not a skill
    assert "aut.civil" not in enriched.skills
    # stale listing-stage skills are replaced by the scoped section
    assert "مهارت قدیمی" not in enriched.skills
    # this page never renders money → budget stays unknown
    assert enriched.budget is None


def test_split_flattened_tags_repairs_glued_runs():
    """A glued chunk over 60 chars with no parenthesis boundary (the live
    765801 case) is split at Latin↔Persian script transitions instead of
    being dropped whole."""
    from bidpilot.sources.html_parser import _split_flattened_tags

    glued = "Database Development توسعه چت‌بات هوش مصنوعی (AI Chatbot Development) Document AI (OCR+LLM)"

    assert _split_flattened_tags(glued) == [
        "Database Development",
        "توسعه چت‌بات هوش مصنوعی (AI Chatbot Development)",
        "Document AI (OCR+LLM)",
    ]


def test_ponisha_skills_fallback_never_runs_without_project_scope():
    html = """
    <html><body>
      <p>مهارت‌های مورد نیاز Django React</p>
      <p>عنوان این پروژه در صفحه نیست؛ این متن متعلق به کارت کناری است.</p>
    </body></html>
    """
    project = Project(
        source="ponisha",
        external_id="1",
        title="عنوانی که در صفحه نیست",
        skills=["قدیمی"],
    )
    settings = {
        "require_project_scope_for_budget": True,
        "require_project_scope_for_details": True,
        "detail_fields": {"skills": [".project-skills .tag"]},
        "skills_fallback": {
            "start_markers": ["مهارت‌های مورد نیاز"],
            "end_markers": ["توضیحات بیشتر"],
        },
    }

    enriched = enrich_from_detail(html, project, settings)

    assert enriched.raw["detail_scope_found"] is False
    # fail-closed: no scope means no skills, not a page-wide grab
    assert enriched.skills == []


@pytest.mark.asyncio
async def test_ponisha_public_http_200_without_account_markers_is_not_login():
    settings = load_default_settings()
    auth = dict(settings["auth"])
    assert auth["require_auth_markers"] is True

    source = SimpleNamespace(
        name="ponisha",
        settings={"auth": auth},
        credentials=SiteCredentials(site="ponisha", method="cookie", cookie="session=stale"),
    )

    class Client:
        async def get(self, path):
            return SimpleNamespace(
                status_code=200,
                url=f"https://ponisha.ir{path}",
                text=(
                    "<html><body><main>فهرست عمومی پروژه‌ها</main><a>حساب کاربری</a>"
                    "<nav hidden>خروج از حساب</nav></body></html>"
                ),
            )

    async def client():
        return Client()

    source.client = client
    source._login_route_gate = lambda: (True, "")
    source._invalidate_expired_session = lambda: None

    ok, detail = await HtmlMarketSource.verify_session(source)

    assert ok is False
    assert "نشانه‌ی مشخص ورود" in detail

    class AuthenticatedClient:
        async def get(self, path):
            return SimpleNamespace(
                status_code=200,
                url=f"https://ponisha.ir{path}",
                text="<html><body><nav>پروفایل من · خروج از حساب</nav></body></html>",
            )

    async def authenticated_client():
        return AuthenticatedClient()

    source.client = authenticated_client

    ok, detail = await HtmlMarketSource.verify_session(source)

    assert ok is True

    class ConflictingClient:
        async def get(self, path):
            return SimpleNamespace(
                status_code=200,
                url=f"https://ponisha.ir{path}",
                text="<html><body>ورود به حساب · خروج از حساب</body></html>",
            )

    async def conflicting_client():
        return ConflictingClient()

    source.client = conflicting_client

    ok, detail = await HtmlMarketSource.verify_session(source)

    assert ok is False
    assert "صفحه‌ی ورود" in detail


@pytest.mark.asyncio
async def test_missing_ponisha_detail_response_discards_untrusted_listing_fields():
    source = object.__new__(HtmlMarketSource)
    source.settings = {
        "list": {"detail_mode": "on_demand"},
        "detail": {"require_project_scope_for_details": True},
    }
    source._prune_detail_cache = lambda: None

    async def missing_detail(project, settings):
        return project

    source._enrich_one = missing_detail
    project = Project(
        source="ponisha",
        external_id="missing-detail",
        title="ساخت API با FastAPI",
        description="شرح کل صفحه شامل هک و پروژه‌های پیشنهادی کناری است.",
        budget=Budget(min=10_000_000),
        skills=["هک", "FastAPI"],
        category="دسته نامعتبر",
        employer="کارفرمای کناری",
        employer_deadline="۲ روز",
        raw={"discovered_by": "ai", "description_source": "page_text"},
    )

    enriched = await HtmlMarketSource.enrich_project(source, project)

    assert enriched.description == ""
    assert enriched.budget is None
    assert enriched.skills == []
    assert enriched.category is None
    assert enriched.employer is None
    assert enriched.employer_deadline == ""
    assert enriched.raw["detail_scope_required"] is True
    assert enriched.raw["detail_scope_found"] is False


def test_other_marketplaces_keep_the_legacy_page_description_fallback():
    html = """
    <html><body><main>
      <p>شرح پروژه:</p>
      <p>این شرح کامل برای سازگاری با بازارهایی است که محدوده‌ی عنوان ندارند.</p>
      <h3>مهارت‌های مورد نیاز</h3>
    </main></body></html>
    """
    project = Project(
        source="legacy-market",
        external_id="42",
        title="A detail page without a matching heading",
    )
    settings = {
        "detail_fields": {"description": []},
        "description_fallback": {
            "start_markers": ["شرح پروژه:"],
            "end_markers": ["مهارت‌های مورد نیاز"],
        },
    }

    enriched = enrich_from_detail(html, project, settings)

    assert "این شرح کامل برای سازگاری" in enriched.description


def test_ponisha_does_not_import_unscoped_related_project_details():
    html = """
    <html><body>
      <aside>
        <div class="description">شرح پروژه‌ی پیشنهادی کناری</div>
        <span class="skill">React</span>
        <span class="budget">50,000,000 تومان</span>
      </aside>
    </body></html>
    """
    project = Project(
        source="ponisha",
        external_id="77",
        title="پروژه اصلی که عنوانش در این صفحه نیست",
        description="شرح آلوده از کل صفحه که شامل هک و پروژه‌های کناری است.",
        budget=Budget(min=50_000_000, max=60_000_000),
        skills=["هک", "React"],
        category="پروژه کناری",
        employer="کارفرمای کناری",
        employer_deadline="۲ روز",
        raw={"discovered_by": "ai", "description_source": "page_text"},
    )
    settings = {
        "require_project_scope_for_budget": True,
        "require_project_scope_for_details": True,
        "prefer_detail_heading": True,
        "prefer_scoped_description_fallback": True,
        "detail_fields": {
            "description": [".description"],
            "budget": [".budget"],
            "skills": [".skill"],
        },
        "description_fallback": {
            "start_markers": ["شروع شرح"],
            "end_markers": ["مهارت‌های مورد نیاز"],
        },
    }

    enriched = enrich_from_detail(html, project, settings)

    assert enriched.description == ""
    assert enriched.skills == []
    assert enriched.budget is None
    assert enriched.category is None
    assert enriched.employer is None
    assert enriched.employer_deadline == ""
    assert enriched.raw["detail_scope_required"] is True
    assert enriched.raw["detail_scope_found"] is False


def test_ponisha_detail_without_scope_preserves_budget_from_the_listing_card():
    html = """
    <html><body>
      <aside><span class="budget">50,000,000 تومان</span></aside>
      <main><p>صفحه جزئیات پروژه اصلی هنوز رندر نشده است.</p></main>
    </body></html>
    """
    project = Project(
        source="ponisha",
        external_id="listing-budget-1",
        title="پروژه اصلی",
        budget=Budget(min=2_000_000, max=2_000_000, source_text="2,000,000 تومان"),
        raw={"budget_text": "2,000,000 تومان", "budget_origin": "listing_card"},
    )
    settings = {
        "require_project_scope_for_budget": True,
        "require_project_scope_for_details": True,
        "prefer_detail_heading": True,
        "detail_fields": {"description": [".description"], "budget": [".budget"], "skills": []},
    }

    enriched = enrich_from_detail(html, project, settings)

    assert enriched.raw["detail_scope_found"] is False
    assert enriched.budget is not None
    assert enriched.budget.min == 2_000_000
    assert enriched.budget.max == 2_000_000


@pytest.mark.asyncio
async def test_missing_ponisha_detail_keeps_only_a_proven_listing_card_budget():
    source = object.__new__(HtmlMarketSource)
    source.settings = {
        "list": {"detail_mode": "on_demand"},
        "detail": {"require_project_scope_for_details": True},
    }
    source._prune_detail_cache = lambda: None

    async def missing_detail(project, settings):
        return project

    source._enrich_one = missing_detail
    project = Project(
        source="ponisha",
        external_id="missing-detail-card-budget",
        title="پروژه اصلی",
        description="شرح آلوده‌ی کل صفحه",
        budget=Budget(min=2_000_000, max=2_000_000),
        raw={"budget_text": "2,000,000 تومان", "budget_origin": "listing_card"},
    )

    enriched = await HtmlMarketSource.enrich_project(source, project)

    assert enriched.description == ""
    assert enriched.budget is not None
    assert enriched.budget.min == 2_000_000
    assert enriched.skills == []


def test_card_budget_is_trusted_only_when_card_identifies_one_matching_project():
    from bs4 import BeautifulSoup

    from bidpilot.sources.html_parser import parse_project_card

    settings = {
        "id_regex": r"/project/(\d+)",
        "fields": {
            "title": ["a"],
            "link": ["a"],
            "budget": [".budget"],
        },
    }
    one_card = BeautifulSoup(
        """
        <article class="card">
          <a href="/project/123">پروژه اصلی</a>
          <span class="budget">2,000,000 تومان</span>
        </article>
        """,
        "lxml",
    ).select_one("article")
    project = parse_project_card(one_card, settings, "ponisha", "https://ponisha.ir")

    assert project is not None
    assert project.external_id == "123"
    assert project.budget is not None and project.budget.min == 2_000_000
    assert project.raw["budget_origin"] == "listing_card"

    oversized_card = BeautifulSoup(
        """
        <section>
          <article>
            <a href="/project/123">پروژه اصلی</a>
            <a href="/project/124">پروژه مرتبط</a>
            <span class="budget">2,000,000 تومان</span>
          </article>
        </section>
        """,
        "lxml",
    ).select_one("article")
    oversized = parse_project_card(oversized_card, settings, "ponisha", "https://ponisha.ir")

    assert oversized is not None
    assert oversized.budget is not None
    assert oversized.raw["budget_origin"] == "unscoped_card"

