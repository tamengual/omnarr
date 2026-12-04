"""Jellyfin (HTTP API, GET only). Movies and series, per library, with watched state; music
from music libraries (albums, and untagged recordings such as DJ sets as items of their own)."""
import httpx

from .base import Unit

FIELDS = "ProviderIds,Genres,Overview,DateCreated,Studios,Tags,OfficialRating,CommunityRating,ChildCount,RecursiveItemCount"


def _client(s):
    # Jellyfin 12 dropped the legacy X-Emby-Token header; the Authorization scheme works on 10.x too.
    return httpx.Client(base_url=s["url"].rstrip("/"), timeout=60,
                        headers={"Authorization": f'MediaBrowser Token="{s["api_key"]}"', "Accept": "application/json"})


def read(cfg):
    s = cfg.source("jellyfin")
    if not s:
        return []
    base = cfg.link("jellyfin")
    adult_libs = {x.lower() for x in (s.get("adult_libraries") or [])}
    units = []
    with _client(s) as c:
        users = c.get("/Users").json()
        want = (s.get("user") or "").lower()
        user = next((u for u in users if u["Name"].lower() == want), users[0] if users else None)
        if not user:
            return []
        uid = user["Id"]
        views = c.get(f"/Users/{uid}/Views").json().get("Items", [])
        for v in views:
            if v.get("CollectionType") == "music":
                units += _music(c, uid, v, base)
                continue
            if v.get("CollectionType") not in (None, "movies", "tvshows", "mixed", "homevideos"):
                continue
            items = c.get(f"/Users/{uid}/Items", params={
                "ParentId": v["Id"], "Recursive": "true", "IncludeItemTypes": "Movie,Series",
                "Fields": FIELDS, "EnableUserData": "true", "EnableImageTypes": "Primary",
            }).json().get("Items", [])
            for it in items:
                is_movie = it["Type"] == "Movie"
                ud = it.get("UserData") or {}
                pct = None
                if is_movie:
                    if ud.get("PlayedPercentage") is not None:
                        pct = ud["PlayedPercentage"] / 100.0
                else:                                  # series: share of episodes watched
                    total = it.get("RecursiveItemCount") or 0
                    unplayed = ud.get("UnplayedItemCount")
                    if total and unplayed is not None:
                        pct = (total - unplayed) / total
                pids = {k.lower(): str(val) for k, val in (it.get("ProviderIds") or {}).items() if val}
                units.append(Unit(
                    source="jellyfin", source_id=it["Id"],
                    kind="movie" if is_movie else "show", format="movie" if is_movie else "series",
                    title=it.get("Name") or "", year=it.get("ProductionYear"),
                    description=(it.get("Overview") or "").strip(),
                    genres=it.get("Genres") or [], tags=it.get("Tags") or [],
                    url=f"{base}/web/#/details?id={it['Id']}" if base else "",
                    cover=f"jellyfin:{it['Id']}" if (it.get("ImageTags") or {}).get("Primary") else "",
                    duration=(it["RunTimeTicks"] / 1e7) if it.get("RunTimeTicks") else None,
                    added=(it.get("DateCreated") or "")[:10],
                    progress=pct, finished=bool(ud.get("Played")),
                    library=v.get("Name") or "", rating=it.get("CommunityRating"),
                    adult=(v.get("Name") or "").lower() in adult_libs,
                    ids=pids,
                    extra={"studios": [x.get("Name") for x in it.get("Studios") or []],
                           "official_rating": it.get("OfficialRating") or "",
                           "episodes": it.get("RecursiveItemCount") if not is_movie else None},
                ))
    return units


MUSIC_FIELDS = "Genres,DateCreated,Overview,ProductionYear,Path,Tags"


def _artists(it):
    """The first credited artist: album artist, else track artist."""
    names = ([it["AlbumArtist"]] if it.get("AlbumArtist") else []) + list(it.get("Artists") or []) \
        + [a.get("Name") for a in it.get("AlbumArtists") or []]
    return [n for n in names if n][:1]


PLACEHOLDER_ALBUMS = {"", "unknown album", "unknown", "untitled", "no album", "[unknown album]", "<unknown>"}


def _real_album(name):
    """A track's album tag names a real album: not empty and not a recorder's placeholder
    ("Unknown Album", which rekordbox writes into its recordings)."""
    return (name or "").strip().lower() not in PLACEHOLDER_ALBUMS


def _music(c, uid, v, base):
    """One music library -> units of kind "music".

    A tagged album is one work (format "album"). Jellyfin also makes an "album" out of a folder
    of untagged files (a folder of DJ sets becomes the album "sets"); those recordings are works
    of their own (format "mix"), and the folder album itself is not listed."""
    def get(types):
        return c.get(f"/Users/{uid}/Items", params={
            "ParentId": v["Id"], "Recursive": "true", "IncludeItemTypes": types, "Fields": MUSIC_FIELDS,
            "EnableImageTypes": "Primary", "EnableUserData": "false"}).json().get("Items", [])
    albums, tracks = get("MusicAlbum"), get("Audio")
    by_album = {}
    for tr in tracks:
        by_album.setdefault(tr.get("AlbumId") or "", []).append(tr)
    lib = v.get("Name") or ""

    def unit(it, fmt, extra, cover_id=None):
        has_img = bool((it.get("ImageTags") or {}).get("Primary"))
        return Unit(source="jellyfin", source_id=it["Id"], kind="music", format=fmt,
                    title=it.get("Name") or "", authors=_artists(it), year=it.get("ProductionYear"),
                    description=(it.get("Overview") or "").strip(), genres=it.get("Genres") or [],
                    tags=it.get("Tags") or [], url=f"{base}/web/#/details?id={it['Id']}" if base else "",
                    cover=f"jellyfin:{it['Id']}" if has_img else (f"jellyfin:{cover_id}" if cover_id else ""),
                    duration=(it["RunTimeTicks"] / 1e7) if it.get("RunTimeTicks") else None,
                    added=(it.get("DateCreated") or "")[:10], library=lib, extra=extra)

    units, album_ids = [], set()
    for al in albums:
        album_ids.add(al["Id"])
        ts = by_album.get(al["Id"], [])
        if any(_real_album(tr.get("Album")) for tr in ts):   # a real (tagged) album
            units.append(unit(al, "album", {"tracks": len(ts)}))
        else:                                          # a folder of untagged recordings
            img = al["Id"] if (al.get("ImageTags") or {}).get("Primary") else None
            units += [unit(tr, "mix", {"folder": al.get("Name") or ""}, img) for tr in ts]
    for aid, ts in by_album.items():                   # tracks Jellyfin put in no album at all
        if aid not in album_ids:
            units += [unit(tr, "mix", {}) for tr in ts]
    return units


def image(cfg, item_id, width=400):
    """Fetch a poster from Jellyfin (server side, so the browser never needs the key)."""
    s = cfg.source("jellyfin")
    with _client(s) as c:
        r = c.get(f"/Items/{item_id}/Images/Primary", params={"maxWidth": width, "quality": 85})
        if r.status_code == 200:
            return r.content, r.headers.get("content-type", "image/jpeg")
    return None, None
