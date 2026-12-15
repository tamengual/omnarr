"""Setup wizard API: secrets are masked, kept on re-save, and tests run before saving."""
import importlib
import os
import re
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    conf = tmp_path / "config.yml"
    conf.write_text(f"index:\n  path: {tmp_path / 'index.db'}\n  state: {tmp_path / 'state.db'}\n".replace("\\", "/"))
    monkeypatch.setenv("OMNARR_CONFIG", str(conf))
    sys.modules.pop("app.main", None)
    main = importlib.import_module("app.main")
    monkeypatch.setattr(main, "_reindex", lambda: None)
    c = TestClient(main.app)
    assert c.post("/api/auth/setup", json={"password": "correct horse"}).status_code == 200
    return c, main


def test_requires_login(tmp_path, monkeypatch, client):
    c, main = client
    assert TestClient(main.app).get("/api/setup/apps").status_code == 401


def test_book_options_defaults_save_and_validation(client):
    c, main = client
    options = c.get("/api/setup/apps").json()["options"]
    assert options["counterparts"] == {"enabled": False, "per_day": 3, "backfill": True, "max_open": 10}
    assert options["autoalign"] == main.autoalign.defaults()
    values = {"counterparts": {"enabled": True, "backfill": False, "per_day": 2, "max_open": 5},
              "autoalign": {"enabled": True, "start": "22:00", "end": "04:00", "since": "2026-03-01", "per_night": 1,
                            "early_from": "", "idle_url": ""}}
    assert c.post("/api/setup/options", json=values).json()["ok"]
    for invalid in ({"autoalign": {"start": "24:00"}}, {"autoalign": {"since": "2026-02-30"}},
                    {"counterparts": {"max_open": 0}}, {"counterparts": {"enabled": "false"}},
                    {"autoalign": {"admin_password": "invalid"}}):
        assert c.post("/api/setup/options", json=invalid).status_code == 400
    assert main._book_options() == values
    saved = c.get("/api/setup/apps").json()["options"]
    assert all(saved[k] == v for k, v in values.items())


def test_early_start_settings(client):
    c, main = client
    assert main._book_options()["autoalign"]["early_from"] == "" and main._book_options()["autoalign"]["idle_url"] == ""
    html = (Path(main.__file__).parent / "static/index.html").read_text(encoding="utf8")
    assert re.search(r'<input name="early_from" type="time"', html) and re.search(r'<input name="idle_url" type="url"', html)
    good = {"early_from": "18:00", "idle_url": "http://192.168.4.170:8090/idle"}  # window is the default 01:00-07:00
    for invalid in ({"early_from": "25:00", "idle_url": good["idle_url"]}, {"early_from": "6pm", "idle_url": good["idle_url"]},
                    {"early_from": "01:00", "idle_url": good["idle_url"]}, {"early_from": "03:00", "idle_url": good["idle_url"]},
                    {"early_from": "18:00", "idle_url": ""}, {"early_from": "18:00", "idle_url": "ftp://x/idle"},
                    {"early_from": "18:00", "idle_url": "not a url"}, {"early_from": 18}, {"idle_url": 5}):
        assert c.post("/api/setup/options", json={"autoalign": invalid}).status_code == 400, invalid
    assert main._book_options()["autoalign"]["early_from"] == ""
    assert c.post("/api/setup/options", json={"autoalign": good}).json()["ok"]
    saved = main._book_options()["autoalign"]
    assert saved["early_from"] == "18:00" and saved["idle_url"] == good["idle_url"] and saved["start"] == "01:00"
    assert c.post("/api/setup/options", json={"autoalign": {"early_from": ""}}).json()["ok"]  # off again
    assert main._book_options()["autoalign"]["early_from"] == ""


@pytest.mark.parametrize("group,key,limit", [
    ("counterparts", "per_day", 50), ("counterparts", "max_open", 50), ("autoalign", "per_night", 20)])
def test_automation_limits(client, group, key, limit):
    c, main = client
    assert c.post("/api/setup/options", json={group: {key: limit}}).status_code == 200
    assert c.post("/api/setup/options", json={group: {key: limit + 1}}).status_code == 400
    assert main._book_options()[group][key] == limit
    html = (Path(main.__file__).parent / "static/index.html").read_text(encoding="utf8")
    assert re.search(fr'<input [^>]*name="{key}"[^>]*max="{limit}"', html)


def test_old_saved_options_obey_new_limits(client):
    c, main = client
    with closing(main.state()) as db, db:
        db.execute("""INSERT OR REPLACE INTO settings VALUES ('counterparts','{"per_day":99,"max_open":70}')""")
        db.execute("""INSERT OR REPLACE INTO settings VALUES ('autoalign','{"per_night":30}')""")
    options = main._book_options()
    assert options["counterparts"]["per_day"] == options["counterparts"]["max_open"] == 50
    assert options["autoalign"]["per_night"] == 20


def test_server_clock_in_options_is_read_only(client):
    c, main = client
    before = datetime.now().astimezone()
    clock = c.get("/api/setup/apps").json()["options"]["server_time"]
    assert clock in {d.strftime("%H:%M %Z") for d in (before, datetime.now().astimezone())}
    saved = c.post("/api/setup/options", json={"server_time": "fake"}).json()["options"]
    assert saved["server_time"] != "fake"
    assert "server_time" not in main._book_options()


@pytest.mark.parametrize("status", ["attention", "parked"])
def test_wanted_paused_search_and_removal(client, monkeypatch, status):
    c, main = client
    monkeypatch.setattr(main, "_wanted_tick", lambda: None)
    wid = main.wanted.add(main.STATE, "1984", "George Orwell", "ebook")
    with closing(main.state()) as db, db:
        db.execute("UPDATE wanted_books SET status=?, next_search=NULL, note='paused' WHERE id=?", (status, wid))
    assert c.get("/api/wanted").json()["items"][0]["status"] == status
    assert c.post(f"/api/wanted/{wid}/search").status_code == 200
    row = c.get("/api/wanted").json()["items"][0]
    assert row["status"] == "searching" and row["next_search"] and not row["note"]
    assert c.delete(f"/api/wanted/{wid}").status_code == 200
    assert not c.get("/api/wanted").json()["items"]


def test_save_masks_and_keeps_secret(client, monkeypatch):
    c, main = client
    assert c.get("/api/auth/status").json()["connections_needed"] is True
    seen = []
    monkeypatch.setitem(main.registry.BY_KEY["sonarr"], "test", lambda s: (seen.append(dict(s)), (True, "ok"))[1])
    r = c.post("/api/setup/apps/sonarr", json={"values": {"url": "http://sonarr:8989", "api_key": "abcdef123456"}})
    assert r.json()["ok"]
    apps = {a["key"]: a for a in c.get("/api/setup/apps").json()["apps"]}
    assert apps["sonarr"]["values"]["api_key"] == "••••3456"
    assert "abcdef" not in c.get("/api/setup/apps").text
    # re-save with the masked value: the stored key is kept
    c.post("/api/setup/apps/sonarr", json={"values": {"url": "http://sonarr:8990", "api_key": "••••3456"}})
    assert main.cfg.source("sonarr")["api_key"] == "abcdef123456"
    assert main.cfg.source("sonarr")["url"] == "http://sonarr:8990"
    assert seen[-1]["api_key"] == "abcdef123456"


def test_failed_test_is_not_saved(client, monkeypatch):
    c, main = client
    monkeypatch.setitem(main.registry.BY_KEY["radarr"], "test", lambda s: (False, "API key rejected"))
    r = c.post("/api/setup/apps/radarr", json={"values": {"url": "http://radarr:7878", "api_key": "x"}})
    assert r.status_code == 400 and main.cfg.source("radarr") is None
    r = c.post("/api/setup/apps/radarr", json={"values": {"url": "http://radarr:7878"}})
    assert "Missing" in r.json()["message"]


def test_adult_off_by_default(client):
    c, main = client
    assert c.get("/api/auth/status").json()["adult_enabled"] is False
    assert c.post("/api/adult/unlock", json={"pin": "1234"}).status_code == 404
    c.post("/api/setup/options", json={"adult_enabled": True})
    assert c.get("/api/auth/status").json()["adult_enabled"] is True
