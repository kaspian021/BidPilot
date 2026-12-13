"""The template fallback must not smuggle the portfolio URL into a site that bans contact details."""

from bidpilot.config import AppConfig, Profile
from bidpilot.models import Budget, Project
from bidpilot.proposals.generator import ProposalGenerator
from bidpilot.sources.ponisha.profile import PROFILE


def _generator(portfolio: str) -> ProposalGenerator:
    profile = Profile(
        first_name="علی",
        full_name="Ali Eghbali",
        stack=["Python"],
        portfolio_url=portfolio,
    )
    cfg = AppConfig(profile=profile)
    return ProposalGenerator(cfg)


def _project(rules):
    return Project(
        source="ponisha",
        external_id="1",
        title="ربات تلگرام",
        budget=Budget(min=1_000_000, max=3_000_000),
        raw={"proposal_rules": rules} if rules else {},
    )


def test_ponisha_rules_strip_the_portfolio_url_from_the_template():
    generator = _generator("https://example.com/me")
    plain = generator.generate_from_template(_project(None), 1_400_000, 14).text
    assert "example.com" in plain  # other sites keep the portfolio link
    text = generator.generate_from_template(_project(PROFILE.proposal_rules()), 1_400_000, 14).text
    assert "example.com" not in text and "Ali Eghbali" in text
    assert PROFILE.proposal_text_issues(text) == []
