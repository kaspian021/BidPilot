# Adding a site

BidPilot core is site-agnostic. A marketplace is one folder with an adapter, a
config file and a profile. No shared file changes.

## 1. Folder layout

```
src/bidpilot/sources/<site>/
    __init__.py
    adapter.py       # <Site>Source(HtmlMarketSource) + register_source("<site>")
    config.yaml      # the only place to configure this site
    profile.py       # optional: the SiteProfile subclass (site-specific hooks)
```

The registry loads every package under `sources/` automatically (`pkgutil`), so
a new folder is enough. A broken package only logs a warning.

## 2. The interface

Every site answers these questions through
`bidpilot.sources.site_api.SiteProfile`. The default object is a safe no-op.

| Method / attribute | Question it answers |
| --- | --- |
| `modal_submit` | Does the proposal form open only after a click? |
| `form: ProposalFormSpec` | Which labels open/submit/cancel the form? Which `name`s are amount, days, description, milestone payments? Which URL paths mean "log in"? |
| `text: ProposalTextRules` | Extra prompt lines, banned patterns, patterns to strip, minimum answer length. |
| `check_session` | Handled by the core (cookie, Bearer token, logged-in markers in `auth:`). |
| `list_rows(html)` | Project rows from embedded page data (empty = parse the HTML). |
| `apply_list_rows(...)` | Merge those rows into the parsed cards. |
| `embedded_budget(html, id)` | Budget from embedded page data. |
| `account_id_from_page(html)` | Account id from a logged-in page. |
| `own_bid_ids(payload)` | Project ids this account already bid on. |
| `proposal_state(html, settings)` | open / awarded / closed / unknown. |
| `clean_title`, `clean_description` | Site-specific title and description shapes. |
| `proposal_text_issues(text)` | Extra refusals for one proposal text. |
| `proposal_rules()` | The text rules as data, for the shared generator. |

List, detail, limits, logging, the browser driver, the LLM call and Telegram are
core. The core asks the profile; it never imports a site package.

## 3. Write the adapter

```python
from pathlib import Path
from ..html_market import HtmlMarketSource, load_yaml_settings
from ..registry import register_source
from .profile import PROFILE

_CONFIG_PATH = Path(__file__).with_name("config.yaml")


@register_source("example")
class ExampleSource(HtmlMarketSource):
    name = "example"
    config_file = _CONFIG_PATH
    default_base_url = "https://example.com"
    site_profile = PROFILE      # omit for the generic profile
```

## 4. Config keys

`config.yaml` uses the same keys as the other sites. The important ones:

```yaml
base_url: "https://example.com"

list:
  path: "/projects"            # or search_url / search_url_template
  page_param: "page"
  max_pages: 2
  card_selectors: ["article.project"]
  fields:
    title: ["h2 a"]
    link: ["h2 a"]
    description: [".desc"]
    budget: [".price"]
    skills: [".tag"]
  id_regex: "/projects?/(\\d+)"
  detail_mode: "on_demand"     # eager | on_demand | off

detail:
  path: "/project/{external_id}"
  detail_fields:
    description: ["#description"]
    budget: [".budget"]
    skills: [".skill"]

api:                            # optional: JSON + Bearer token
  base_url: "https://api.example.com/api/v1"
  me_path: "/users/me"
  my_bids_path: "/users/me/bids"

auth:
  login_url: "/login"
  mode: "cookie"                # or credentials
  check_path: "/dashboard"
  logged_in_markers: ["Log out"]
  login_markers: ["Sign in"]

bid:
  modal_submit: true            # true when the form needs a click to open
  dry_run: true
  success_text_contains: ["submitted"]
  proposal_form:                # the controls the browser flow needs by name
    trigger_labels: ["Send proposal"]
    trigger_deny_labels: ["New project"]
    trigger_href_terms: ["proposal", "offer", "bid"]
    submit_labels: ["Submit proposal"]
    cancel_labels: ["Cancel", "Close"]
    featured_labels: ["Featured"]
    milestone_labels: ["Milestone"]
    amount_names: ["amount"]
    days_names: ["days"]
    description_names: ["description"]
    payment_prefixes: ["payments"]
    login_paths: ["/login"]

proposal:                       # same block for every site
  amount:
    mode: "clamp_to_budget"     # fixed | percent_of_budget | clamp_to_budget
    fixed: 0
    percent_of_budget: 0.8
    min: 500000
    max: 200000000
    respect_project_range: true
  days:
    default: 14
    max: 60
  description:
    template: ""
    max_chars: 1200
  featured: false
  featured_allowed: false
  milestones: false
  limits:
    max_per_run: 3
    max_per_day: 10
    max_bids_on_project: 50
    min_budget: 0
  validation:
    min_description_chars: 40
```

## 5. Site-specific code goes in the site folder

Selectors, button labels, URL patterns, embedded-data shapes and the proposal
text policy all live under `sources/<site>/`. Put the code in `profile.py` (and
small helper modules next to it), then wire it with `site_profile = PROFILE` on
the adapter. Anything an operator may need to edit (button text, field names,
click paths, limits, the `proposal:` block) belongs in `config.yaml`. Read it in
a `site_profile` property, as `sources/ponisha/adapter.py` does, so an edit needs
no code change and no deploy.

## 6. Tests

Add a fixture and a test next to the others:

1. list parsing: budget, bid count and skills;
2. detail parsing: title, description, availability;
3. the proposal gate: a banned text is refused, a clean text reaches the form;
4. a dry run that fills the form and cancels — never click the submit button.

`tests/test_site_interface.py` shows a complete fake site that runs through the
core with no core change. Copy that pattern.
