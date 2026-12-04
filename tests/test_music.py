"""Music from Jellyfin (2026-12-04): albums and untagged recordings (DJ sets), playback through
the audio player, and the per-account switch (accounts.can_music, off by default)."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import play
from app.connectors import base, jellyfin

from test_accounts import _load


class FakeJF:
    """Just enough of Jellyfin's /Users/{uid}/Items for one music library."""

    def __init__(self, albums, tracks):
        self.albums, self.tracks = albums, tracks

    def get(self, url, params=None):
        types = (params or {}).get("IncludeItemTypes")
        items = self.albums if types == "MusicAlbum" else self.tracks

        class R:
            def json(self_):
                return {"Items": items}
        return R()


def tr(i, name, album_id, album=None, artist=None, secs=300):
    return {"Id": i, "Name": name, "AlbumId": album_id, "Album": album, "Artists": [artist] if artist else [],
            "RunTimeTicks": int(secs * 1e7), "DateCreated": "2026-12-04T00:00:00Z"}


def test_tagged_albums_and_untagged_recordings():
    albums = [{"Id": "A1", "Name": "Discovery", "AlbumArtist": "Daft Punk", "ProductionYear": 2001,
               "ImageTags": {"Primary": "x"}, "RunTimeTicks": int(3600e7)},
              {"Id": "F1", "Name": "sets", "ImageTags": {}}]                     # Jellyfin's folder "album"
    tracks = [tr("t1", "One More Time", "A1", "Discovery", "Daft Punk"), tr("t2", "Aerodynamic", "A1", "Discovery", "Daft Punk"),
              tr("m1", "REC-2026-11-30", "F1", secs=3600), tr("m2", "Warehouse set", "F1", secs=5400),
              tr("o1", "Loose file", "")]
    units = jellyfin._music(FakeJF(albums, tracks), "u", {"Id": "lib", "Name": "Music"}, "http://jf")
    by = {u.source_id: u for u in units}
    assert set(by) == {"A1", "m1", "m2", "o1"}                       # the folder album is not a work
    assert by["A1"].format == "album" and by["A1"].authors == ["Daft Punk"] and by["A1"].extra["tracks"] == 2
    assert by["A1"].cover == "jellyfin:A1"
    assert by["m1"].format == "mix" and by["m1"].duration == 3600 and by["m1"].kind == "music"
    assert all(u.kind == "music" and u.library == "Music" for u in units)


def test_recorder_placeholder_tags_are_not_an_album():
    """rekordbox recordings carry Artist "SAMSANG" and Album "Unknown Album": still mixes."""
    albums = [{"Id": "F1", "Name": "sets", "ImageTags": {}}]
    tracks = [tr("m1", "2026-12-03 MTTH", "F1", secs=3922),
              tr("m2", "REC-2026-11-30", "F1", "Unknown Album", "SAMSANG", secs=2560)]
    units = {u.source_id: u for u in jellyfin._music(FakeJF(albums, tracks), "u", {"Id": "lib", "Name": "Music"}, "")}
    assert set(units) == {"m1", "m2"} and all(u.format == "mix" for u in units.values())
    assert units["m2"].authors == ["SAMSANG"] and units["m2"].duration == 2560


def test_browser_playable_files_stream_as_is_others_are_transcoded():
    def item(container, codec="mp3"):
        return {"Id": "x", "MediaSources": [{"Container": container, "MediaStreams": [{"Type": "Audio", "Codec": codec}]}]}
    for c in ("mp3", "wav", "flac", "m4a"):
        url, _ = play._music_track_url(item(c, "aac" if c == "m4a" else c))
        assert url.endswith("stream?static=true"), c
    assert "audioCodec=mp3" in play._music_track_url(item("aiff", "pcm_s16be"))[0]
    assert "audioCodec=mp3" in play._music_track_url(item("m4a", "alac"))[0]       # ALAC: Chrome can't
    assert play._music_track_url(item("wav", "pcm_s16le"))[1] == "audio/wav"


@pytest.fixture()
def lib(tmp_path, monkeypatch):
    main = _load(tmp_path, monkeypatch)
    from app import indexer
    main.cfg.save_connection("jellyfin", {"url": "http://jf", "api_key": "k", "user": "travis"})
    units = [base.Unit(source="jellyfin", source_id="m1", kind="music", format="mix", title="Warehouse set", duration=5400),
             base.Unit(source="jellyfin", source_id="mv1", kind="movie", format="movie", title="Heat", year=1995)]
    monkeypatch.setattr(indexer, "CONNECTORS", [("jellyfin", lambda cfg: units)])
    indexer.run(main.cfg)
    admin = TestClient(main.app)
    assert admin.post("/api/auth/setup", json={"username": "travis", "password": "admin-pass-1"}).status_code == 200
    sam = admin.post("/api/accounts", json={"username": "sam", "password": "member-pass-1"}).json()["account"]["id"]
    member = TestClient(main.app)
    assert member.post("/api/auth/login", json={"username": "sam", "password": "member-pass-1"}).status_code == 200
    con = sqlite3.connect(tmp_path / "index.db")
    wid = con.execute("SELECT work_id FROM editions WHERE unit_key='jellyfin:m1'").fetchone()[0]
    con.close()
    return main, admin, member, sam, wid


def titles(client, **q):
    return {i["title"] for i in client.get("/api/search", params=q).json()["items"]}


def test_music_is_off_for_members_until_switched_on(lib, monkeypatch):
    main, admin, member, sam, wid = lib
    assert titles(admin) == {"Warehouse set", "Heat"}                      # admins always
    assert titles(member) == {"Heat"}
    assert titles(member, kind="music") == set()
    assert member.get(f"/api/work/{wid}").status_code == 404
    assert member.get("/api/play/audio/music:m1").status_code == 404
    assert member.get("/api/auth/status").json()["permissions"]["can_music"] is False
    assert admin.patch(f"/api/accounts/{sam}", json={"can_music": True}).status_code == 200
    assert titles(member) == {"Warehouse set", "Heat"}
    assert member.get(f"/api/work/{wid}").status_code == 200
    monkeypatch.setattr(main.play, "music_info", lambda cfg, i, uid: {
        "type": "audio", "source": "music", "item_id": f"music:{i}", "title": "Warehouse set", "duration": 5400.0,
        "tracks": [], "chapters": [], "resume": 0, "cover": ""})
    monkeypatch.setattr(main.live, "_jf_user", lambda cfg, owner=False: "uid")
    info = member.get("/api/play/audio/music:m1").json()
    assert info["source"] == "music" and info["item_id"] == "music:m1"


def test_music_position_is_kept_per_person(lib, monkeypatch):
    main, admin, member, sam, wid = lib
    monkeypatch.setattr(main.play, "music_info", lambda cfg, i, uid: {
        "type": "audio", "source": "music", "item_id": f"music:{i}", "title": "Warehouse set", "duration": 5400.0,
        "tracks": [], "chapters": [], "resume": 0, "cover": ""})
    monkeypatch.setattr(main.live, "_jf_user", lambda cfg, owner=False: "uid")
    assert admin.post("/api/play/progress", json={"source": "music", "item_id": "music:m1", "position": 1200,
                                                  "duration": 5400}).json()["ok"]
    assert admin.get("/api/play/audio/music:m1").json()["resume"] == 1200
    admin.patch(f"/api/accounts/{sam}", json={"can_music": True})
    assert member.get("/api/play/audio/music:m1").json()["resume"] == 0   # someone else's place is not yours
