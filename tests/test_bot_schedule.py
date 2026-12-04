import json

from sonde.scheduler import attach_scheduler
from sonde.web.app import create_app


def test_bot_jobs_are_enabled_only_with_enrolled_accounts(monkeypatch):
    monkeypatch.delenv("SONDE_BOT_ACCOUNTS", raising=False)
    assert attach_scheduler(create_app()).get_job("bot-digest") is None

    monkeypatch.setenv("SONDE_BOT_ACCOUNTS", json.dumps([{
        "did": "did:plc:one", "label": "One",
        "password_env": "SONDE_BOT_ONE_APP_PASSWORD",
    }]))
    scheduler = attach_scheduler(create_app())
    assert scheduler.get_job("bot-collection") is not None
    trigger = scheduler.get_job("bot-digest").trigger
    assert str(trigger.timezone) == "America/Los_Angeles"
    assert "hour='14', minute='0'" in str(trigger)
