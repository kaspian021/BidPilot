"""The Ponisha form controls are data in config.yaml, not code.

If the site changes a button label or a field name, one config edit is enough.
"""

from __future__ import annotations

from bidpilot.sources.ponisha.adapter import PonishaSource, load_default_settings
from bidpilot.sources.ponisha.profile import PROFILE, profile_for
from bidpilot.sources.ponisha.proposal_page import FORM_SPEC, form_spec


def test_the_shipped_config_reproduces_the_measured_form_spec():
    settings = load_default_settings()
    spec = form_spec(settings["bid"]["proposal_form"])
    assert spec == FORM_SPEC


def test_a_config_edit_changes_the_labels_the_core_uses():
    spec = form_spec({"trigger_labels": ["投标"], "amount_names": ["price"]})
    assert spec.trigger_labels == ("投标",)
    assert spec.amount_names == ("price",)


def test_missing_keys_fall_back_to_the_measured_defaults():
    spec = form_spec({})
    assert spec.trigger_labels == FORM_SPEC.trigger_labels
    assert FORM_SPEC.trigger_labels  # the defaults are real, not empty


def test_an_empty_list_keeps_the_default_rather_than_blanking_the_label():
    spec = form_spec({"trigger_labels": [], "submit_labels": ["  "]})
    assert spec.trigger_labels == FORM_SPEC.trigger_labels
    assert spec.submit_labels == FORM_SPEC.submit_labels


def test_the_adapter_reads_the_profile_from_its_own_settings():
    source = object.__new__(PonishaSource)
    source.settings = {"bid": {"proposal_form": {"days_names": ["duration"]}}}
    assert source.site_profile.form.days_names == ("duration",)
    # Everything else still comes from the site package.
    assert source.site_profile.text is PROFILE.text


def test_the_profile_without_settings_is_the_shipped_profile():
    profile = profile_for()
    assert profile.form == FORM_SPEC
    assert profile.modal_submit is True
