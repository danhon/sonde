import asyncio
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from fastapi.testclient import TestClient

from sonde import installation
from sonde.api.auth import Session, authenticator
from sonde.api import client as bluesky
from sonde.config import settings
from sonde.db import store
from sonde.notify import smtp
from sonde.web.app import create_app


@pytest.fixture
def fresh_volume(monkeypatch, tmp_path):
    monkeypatch.delenv("BLUESKY_ACTOR", raising=False)
    monkeypatch.delenv("BLUESKY_APP_PASSWORD", raising=False)
    for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD", "NOTIFY_TO"):
        monkeypatch.delenv(name, raising=False)
    store.set_db_path(str(tmp_path / "sonde.db"))
    yield tmp_path
    asyncio.run(store.close())
    store.set_db_path(None)


def proof(capsys):
    captured = capsys.readouterr()
    return re.search(r"Sonde setup code \(expires in 30 minutes\): (\S+)", captured.out)[1]


def ticket(response):
    return re.search(r'name="selection" value="([^"]+)"', response.text)[1]


def wait_for_import(client, status):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        progress = client.get("/setup/import-status").json()
        if progress["status"] == status:
            return
        time.sleep(0.01)
    pytest.fail(f"Expected import status {status}, got {progress['status']}")


def fake_profiles(monkeypatch, serve):
    real_client = bluesky.BlueskyClient
    monkeypatch.setattr(bluesky, "BlueskyClient", lambda **kwargs: real_client(
        transport=httpx.MockTransport(serve), per_second=1000, max_retries=0, **kwargs
    ))


def test_unclaimed_routes_are_closed_and_lookup_requires_proof(fresh_volume, capsys, monkeypatch):
    monkeypatch.setenv("SONDE_API_TOKENS", "reader:read:not-a-real-token")
    with TestClient(create_app(), base_url="http://localhost") as client:
        code = proof(capsys)
        assert client.get("/").url.path == "/setup"
        assert code not in client.get("/setup").text
        assert client.get("/healthz").status_code == 200
        for path in ("/settings", "/followers", "/api/status", "/api/v1/summary", "/export.csv"):
            assert client.get(path, follow_redirects=False).status_code == 404
        assert client.post("/settings/sync/full").status_code == 404
        assert client.post("/setup/resolve", data={"code": "guess", "actor": "public.example"}).status_code == 403
        assert client.post("/setup/resolve", data={"code": code, "actor": "bad handle"}).status_code == 400
        assert client.post("/setup/confirm", data={"selection": "fake"}).status_code == 403

        fake_profiles(monkeypatch, lambda _: httpx.Response(400, json={"error": "ProfileNotFound"}))
        bad = client.post("/setup/resolve", data={"code": code, "actor": "missing.example"})
        assert bad.status_code == 404
        assert "Check the handle or DID" in bad.text


def test_claim_import_retry_and_restart(fresh_volume, capsys, monkeypatch):
    fail_follower_list = True
    actors = []

    def serve(request):
        if request.url.path.endswith("getProfile"):
            return httpx.Response(200, json={
                "did": "did:plc:fixture", "handle": "public.example", "displayName": "Fixture",
            })
        assert request.url.path.endswith("getFollowers")
        assert "authorization" not in request.headers
        actors.append(request.url.params["actor"])
        if fail_follower_list:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"followers": [
            {"did": "did:plc:other", "handle": "follower.example"},
        ]})

    fake_profiles(monkeypatch, serve)
    with TestClient(create_app(), base_url="http://localhost") as client:
        code = proof(capsys)
        resolved = client.post("/setup/resolve", data={"code": code, "actor": "@public.example"})
        assert resolved.status_code == 200
        assert code not in resolved.text
        assert "did:plc:fixture" in resolved.text
        assert client.post("/setup/confirm", data={"selection": ticket(resolved)},
                           follow_redirects=False).status_code == 303
        assert client.post("/setup/confirm", data={"selection": ticket(resolved)}).status_code == 409
        wait_for_import(client, "failed")
        assert "Retry import" in client.get("/setup/import").text
        fail_follower_list = False
        assert client.post("/setup/import/retry", follow_redirects=False).status_code == 303
        wait_for_import(client, "complete")
        assert "Open dashboard" in client.get("/setup/import").text
        assert "follower.example" in client.get("/followers").text
        assert actors == ["did:plc:fixture", "did:plc:fixture"]

    monkeypatch.setenv("BLUESKY_ACTOR", "wrong.example")
    with TestClient(create_app(), base_url="http://localhost") as client:
        assert client.get("/").url.path == "/"
        assert "follower.example" in client.get("/followers").text
        assert settings.actor == "did:plc:fixture"
        assert "Sonde setup code" not in capsys.readouterr().out


def test_concurrent_claims_select_only_one_account(fresh_volume, capsys, monkeypatch):
    def serve(request):
        actor = request.url.params["actor"]
        return httpx.Response(200, json={"did": f"did:plc:{actor.split('.')[0]}", "handle": actor})

    fake_profiles(monkeypatch, serve)
    from sonde.web import setup

    monkeypatch.setattr(setup, "queue_import", lambda _: None)
    with TestClient(create_app(), base_url="http://localhost") as client:
        code = proof(capsys)
        selections = [ticket(client.post("/setup/resolve", data={"code": code, "actor": actor}))
                      for actor in ("first.example", "second.example")]
        start = Barrier(2)

        def confirm(selection):
            start.wait()
            return client.post("/setup/confirm", data={"selection": selection}, follow_redirects=False)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(confirm, selections))
        assert sorted(response.status_code for response in results) == [303, 409]
        winning = "first" if results[0].status_code == 303 else "second"
        assert settings.actor == f"did:plc:{winning}"


def test_environment_configuration_bypasses_claim(fresh_volume, capsys, monkeypatch):
    monkeypatch.setenv("BLUESKY_ACTOR", "existing.example")
    with TestClient(create_app(), base_url="http://localhost") as client:
        assert client.get("/", follow_redirects=False).status_code == 200
        assert client.get("/setup", follow_redirects=False).headers["location"] == "/"
        assert client.post("/setup/confirm", data={"selection": "fake"}).status_code == 409
        assert "Sonde setup code" not in capsys.readouterr().out
        assert settings.actor == "existing.example"
    assert not Path(fresh_volume / "sonde.db.installation.sqlite3").exists()


def test_setup_requires_https_off_loopback(fresh_volume, capsys):
    with TestClient(create_app(), base_url="http://sonde.example") as remote:
        code = proof(capsys)
        assert remote.get("/setup").status_code == 426
        assert remote.post("/setup/resolve", data={"code": code, "actor": "public.example"}).status_code == 426
    with TestClient(create_app(), base_url="https://sonde.example") as https:
        assert https.get("/setup").status_code == 200


def test_code_rotation_and_expiration(fresh_volume, capsys, monkeypatch):
    fake_profiles(monkeypatch, lambda _: httpx.Response(200, json={
        "did": "did:plc:fixture", "handle": "public.example",
    }))
    with TestClient(create_app(), base_url="http://localhost") as client:
        old = proof(capsys)
        new = installation.issue_code()
        assert new != old
        assert client.post("/setup/resolve", data={"code": old, "actor": "public.example"}).status_code == 403
        selected = ticket(client.post("/setup/resolve", data={"code": new, "actor": "public.example"}))
        sidecar = fresh_volume / "sonde.db.installation.sqlite3"
        assert sidecar.stat().st_mode & 0o077 == 0
        assert new.encode() not in sidecar.read_bytes()
        with sqlite3.connect(sidecar) as conn:
            conn.execute("UPDATE installation SET expires_at = 0")
        assert client.post("/setup/confirm", data={"selection": selected}).status_code == 403
        assert client.post("/setup/resolve", data={"code": new, "actor": "public.example"}).status_code == 403


def test_legacy_group_only_volume_requires_original_actor(fresh_volume, capsys, monkeypatch):
    async def prepare():
        conn = await store.connect()
        await conn.execute("INSERT INTO groups (slug, name, created_at) VALUES ('saved', 'Saved circle', '2026-01-01')")
        await conn.commit()
        await store.close()

    asyncio.run(prepare())
    with TestClient(create_app(), base_url="http://localhost") as client:
        assert "This volume has existing Sonde data" in client.get("/setup").text
        assert client.get("/circles").status_code == 404
        assert client.post("/setup/confirm", data={"selection": "old"}).status_code == 409
        assert "Sonde setup code" not in capsys.readouterr().out

    monkeypatch.setenv("BLUESKY_ACTOR", "legacy.example")
    with TestClient(create_app(), base_url="http://localhost") as client:
        assert "Saved circle" in client.get("/circles").text


def test_restart_resumes_interrupted_first_import(fresh_volume, capsys, monkeypatch):
    from sonde.web import setup

    def serve(request):
        if request.url.path.endswith("getFollowers"):
            return httpx.Response(200, json={"followers": []})
        return httpx.Response(200, json={"did": "did:plc:fixture", "handle": "public.example"})

    fake_profiles(monkeypatch, serve)
    with monkeypatch.context() as patch:
        patch.setattr(setup, "queue_import", lambda _: None)
        with TestClient(create_app(), base_url="http://localhost") as client:
            resolved = client.post("/setup/resolve", data={"code": proof(capsys), "actor": "did:plc:fixture"})
            assert client.post("/setup/confirm", data={"selection": ticket(resolved)},
                               follow_redirects=False).status_code == 303
            client.portal.call(store.begin_follower_baseline)
            client.portal.call(store.start_run, "full")

    with TestClient(create_app(), base_url="http://localhost") as client:
        wait_for_import(client, "complete")
        assert "Open dashboard" in client.get("/setup/import").text
        assert "Sonde setup code" not in capsys.readouterr().out
        assert (client.portal.call(store.recent_runs))[1]["status"] == "interrupted"


def test_connection_credentials_save_replace_and_remove(fresh_volume, caplog, monkeypatch):
    monkeypatch.setenv("BLUESKY_ACTOR", "legacy.example")
    monkeypatch.setenv("GITHUB_TOKEN", "build-secret-fixture")
    first = "aaaa-bbbb-cccc-dddd"
    replacement = "eeee-ffff-gggg-hhhh"
    smtp_password = "smtp-secret-fixture"
    email = {"host": "smtp.example.com", "port": "587", "username": "sender@example.com",
             "recipient": "operator@example.com", "password": smtp_password}
    path = "/settings/connections"

    with TestClient(create_app(), base_url="https://sonde.example") as client:
        assert client.post(path + "/bluesky", data={"password": first}).status_code == 200
        assert authenticator.password == first
        authenticator.session = Session("did:plc:live", "legacy.example", "token", "refresh")
        assert client.post(path + "/bluesky", data={"password": replacement}).status_code == 200
        assert authenticator.password == replacement
        assert authenticator.session is None
        assert client.post(path + "/email", data=email).status_code == 200
        assert installation.current().email.password == smtp_password
        assert installation.current().email.port == 587
        for secret in (first, replacement, smtp_password, "build-secret-fixture"):
            assert secret not in client.get(path).text
            assert secret not in client.get("/settings").text
            assert secret not in repr(settings)
            assert secret not in caplog.text
        assert client.get(path).headers["cache-control"] == "no-store"

    with TestClient(create_app(), base_url="https://sonde.example") as client:
        assert authenticator.password == replacement
        assert installation.current().email.password == smtp_password
        assert client.post(path + "/bluesky/remove").status_code == 200
        assert not authenticator.configured and authenticator.session is None
        assert client.post(path + "/email/remove").status_code == 200
        assert installation.current().email is None

    with TestClient(create_app(), base_url="https://sonde.example") as client:
        assert "Remove app password" not in client.get(path).text
        assert "Remove email settings" not in client.get(path).text


async def test_smtp_delivery_uses_private_credentials_and_redacts_server_errors(fresh_volume, monkeypatch):
    import aiosmtplib

    password = "mock-credential-never-displayed"
    installation.save_email(installation.Email("smtp.example.com", 587, "sender@example.com",
                                                "recipient@example.com", password))

    async def echo_credential(_message, **kwargs):
        assert kwargs["password"] == password and kwargs["start_tls"] is True
        raise aiosmtplib.SMTPServerDisconnected(password)

    monkeypatch.setattr(aiosmtplib, "send", echo_credential)
    with pytest.raises(smtp.DeliveryError, match=r"^SMTP delivery failed \(SMTPServerDisconnected\)$"):
        await smtp.send(EmailMessage())
