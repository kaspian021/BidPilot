"""Ponisha (ponisha.ir) source adapter.

The adapter is small on purpose: all site knowledge lives in this package
(``config.yaml``, ``profile.py``, ``next_data.py``, ``proposal_page.py``,
``text_rules.py``). The shared core only calls the profile.
"""

from __future__ import annotations

from pathlib import Path

from ..html_market import HtmlMarketSource, load_yaml_settings
from ..registry import register_source
from .profile import profile_for

_CONFIG_PATH = Path(__file__).with_name("config.yaml")


def load_default_settings() -> dict:
    return load_yaml_settings(_CONFIG_PATH)


@register_source("ponisha")
class PonishaSource(HtmlMarketSource):
    name = "ponisha"
    config_file = _CONFIG_PATH
    default_base_url = "https://ponisha.ir"

    @property
    def site_profile(self):
        """Everything Ponisha-specific, with the form labels from config.yaml."""
        return profile_for(self.settings)


__all__ = ["PonishaSource", "load_default_settings"]
