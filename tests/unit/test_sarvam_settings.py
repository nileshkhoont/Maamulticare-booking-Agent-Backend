"""Sarvam settings as they come from .env: a blank agent version means "not configured"."""

import pytest

from app.core.config import Settings
from app.integrations.sarvam import apps

REQUIRED = {"mongodb_uri": "mongodb://127.0.0.1:27017", "jwt_secret_key": "x", "agent_tool_secret": "x"}


@pytest.mark.parametrize("raw", ["", "   "])
def test_blank_app_version_is_unset_not_an_error(monkeypatch, raw):
    monkeypatch.setenv("SARVAM_MAIN_APP_VERSION", raw)
    assert Settings(_env_file=None, **REQUIRED).sarvam_main_app_version is None


def test_app_version_is_read_as_a_number(monkeypatch):
    monkeypatch.setenv("SARVAM_MORNING_APP_VERSION", "12")
    assert Settings(_env_file=None, **REQUIRED).sarvam_morning_app_version == 12


def test_agent_without_a_version_is_not_configured(monkeypatch):
    monkeypatch.setattr(apps.settings, "sarvam_main_app_id", "main-app")
    monkeypatch.setattr(apps.settings, "sarvam_main_app_version", None)
    assert apps.main_app() is None
