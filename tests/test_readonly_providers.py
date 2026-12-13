"""Tests for Issue #12 (followed/read-only playlists across all 5 providers) and provider audit bugfixes."""
from __future__ import annotations

import threading
import time

import httpx
import pytest
import requests
from ytmusicapi.auth.oauth.exceptions import BadOAuthClient, UnauthorizedOAuthClient
from ytmusicapi.exceptions import YTMusicServerError

from crossfade.models import LIKED, PLAYLIST, ApiError, AuthError, Track
from crossfade.providers import apple as am
from crossfade.providers import deezer as dz
from crossfade.providers import spotify as sp
from crossfade.providers import tidal as td
from crossfade.providers import ytm


# ====================================================================== Spotify
class _SpotifyFake(sp.SpotifyProvider):
    def __init__(self, pages: dict[str, list[dict]] | None = None, errors: dict[str, ApiError] | None = None):
        super().__init__({"access_token": "tok", "refresh_token": "ref", "expires_at": 9e12, "client_id": "cid"})
        self._me = {"id": "me-1", "display_name": "Me"}
        self._pages = pages or {}
        self._errors = errors or {}

    def _req(self, method, path, params=None, body=None, _attempt=0, _refreshed=False):
        if path in self._errors:
            raise self._errors[path]
        if path == "/me/tracks":
            return {"total": 42}
        if path in self._pages:
            return {"items": self._pages[path], "next": None}
        return {}


def test_spotify_collections_includes_followed_skips_editorial():
    prov = _SpotifyFake(pages={"/me/playlists": [
        {"id": "p-own", "name": "My Mix", "owner": {"id": "me-1"}, "collaborative": False, "items": {"total": 10}},
        {"id": "p-collab", "name": "Shared", "owner": {"id": "friend"}, "collaborative": True, "tracks": {"total": 5}},
        {"id": "p-follow", "name": "Friend's List", "owner": {"id": "friend"}, "collaborative": False, "items": {"total": 8}},
        {"id": "p-edit", "name": "Today's Top Hits", "owner": {"id": "spotify"}, "collaborative": False, "items": {"total": 50}},
        None,
        {"name": "No ID"},
    ]})
    cols = prov.collections()
    assert [(c.kind, c.id, c.name, c.count, c.editable) for c in cols] == [
        (LIKED, "", "Liked Songs", 42, True),
        (PLAYLIST, "p-own", "My Mix", 10, True),
        (PLAYLIST, "p-collab", "Shared", 5, True),
        (PLAYLIST, "p-follow", "Friend's List", 8, False),
    ]


@pytest.mark.parametrize("status", [403, 404])
def test_spotify_read_inaccessible_playlist_raises_api_error_not_auth(status):
    prov = _SpotifyFake(errors={"/playlists/p-priv/items": ApiError("denied", status)})
    with pytest.raises(ApiError) as exc:
        prov.read(PLAYLIST, "p-priv")
    assert not isinstance(exc.value, AuthError)
    assert exc.value.status == status
    assert str(exc.value) == "Spotify doesn't allow reading this playlist (it may be private, deleted, or owned by Spotify)."


def test_spotify_token_request_non_json_raises_api_error(monkeypatch):
    monkeypatch.setattr(sp.httpx, "post", lambda *a, **kw: httpx.Response(200, content=b"<html>proxy</html>"))
    with pytest.raises(ApiError, match="unexpected answer"):
        sp._token_request({"grant_type": "refresh_token", "refresh_token": "r"}, "cid", None)


# ====================================================================== Apple Music
def _apple_provider() -> am.AppleProvider:
    tokens = am.DevTokenStore(lambda: "eyJhbGciOiJFUzI1NiJ9.eyJleHAiOjk5OTk5OTk5OTl9.sig", lambda t: None)
    return am.AppleProvider({"media_user_token": "user-tok", "storefront": "us"}, dev_tokens=tokens)


def test_apple_collections_keeps_readonly_skips_favorited(monkeypatch):
    prov = _apple_provider()
    monkeypatch.setattr(prov, "_req", lambda m, path, params=None, **kw: {"meta": {"total": 7}})
    monkeypatch.setattr(prov, "_playlists", lambda: [
        {"id": "p.fav", "type": "library-playlists", "attributes": {"name": "Favourites", "tags": ["favorited"], "canEdit": True}},
        {"id": "p.own", "type": "library-playlists", "attributes": {"name": "Mine", "canEdit": True}},
        {"id": "p.sub", "type": "library-playlists", "attributes": {"name": "Subscribed", "canEdit": False}},
        {"id": "p.def", "type": "library-playlists", "attributes": {"name": "Default"}},
    ])
    cols = prov.collections()
    assert [(c.id, c.name, c.editable) for c in cols] == [
        ("", "Favourite songs", True),
        ("", "Library", True),
        ("p.own", "Mine", True),
        ("p.sub", "Subscribed", False),
        ("p.def", "Default", True),
    ]


@pytest.mark.parametrize("via_relationship", [False, True])
def test_apple_read_subscribed_playlist_falls_back_to_catalog(monkeypatch, via_relationship):
    prov = _apple_provider()
    calls: list[str] = []

    def fake_req(method, path, params=None, body=None, user=True, _attempt=0, patient=True):
        calls.append(path)
        if path == "/v1/me/library/playlists/p.sub/tracks":
            raise ApiError("not found", 404)
        if path == "/v1/me/library/playlists/p.sub":
            if via_relationship:
                return {"data": [{"id": "p.sub", "attributes": {"canEdit": False},
                                  "relationships": {"catalog": {"data": [{"id": "pl.cat99", "type": "playlists"}]}}}]}
            return {"data": [{"id": "p.sub", "attributes": {"canEdit": False, "playParams": {"globalId": "pl.cat99"}}}]}
        if path == "/v1/catalog/us/playlists/pl.cat99/tracks":
            return {"data": [{"id": "12345", "type": "songs",
                              "attributes": {"name": "Track A", "artistName": "Artist A", "durationInMillis": 180000}}]}
        raise AssertionError(f"unexpected path {path}")

    monkeypatch.setattr(prov, "_req", fake_req)
    tracks = prov.read(PLAYLIST, "p.sub")
    assert [(t.id, t.title, t.artist) for t in tracks] == [("12345", "Track A", "Artist A")]
    assert calls == [
        "/v1/me/library/playlists/p.sub/tracks",
        "/v1/me/library/playlists/p.sub",
        "/v1/catalog/us/playlists/pl.cat99/tracks",
    ]


def test_apple_read_deleted_playlist_raises_404_api_error(monkeypatch):
    prov = _apple_provider()

    def fake_req(method, path, params=None, body=None, user=True, _attempt=0, patient=True):
        raise ApiError("not found", 404)

    monkeypatch.setattr(prov, "_req", fake_req)
    with pytest.raises(ApiError) as exc:
        prov.read(PLAYLIST, "p.gone")
    assert not isinstance(exc.value, AuthError)
    assert exc.value.status == 404
    assert str(exc.value) == "This Apple Music playlist is no longer in your library."


def test_apple_read_empty_owned_playlist_returns_empty_list(monkeypatch):
    prov = _apple_provider()

    def fake_req(method, path, params=None, body=None, user=True, _attempt=0, patient=True):
        if path.endswith("/tracks"):
            raise ApiError("not found", 404)
        return {"data": [{"id": "p.empty", "attributes": {"canEdit": True, "playParams": {"id": "p.empty"}}}]}

    monkeypatch.setattr(prov, "_req", fake_req)
    assert prov.read(PLAYLIST, "p.empty") == []


def test_apple_read_empty_owned_public_playlist_skips_catalog_fallback(monkeypatch):
    prov = _apple_provider()
    calls: list[str] = []

    def fake_req(method, path, params=None, body=None, user=True, _attempt=0, patient=True):
        calls.append(path)
        if path == "/v1/me/library/playlists/p.pub/tracks":
            return {"data": []}
        if path == "/v1/me/library/playlists/p.pub":
            return {"data": [{
                "id": "p.pub",
                "attributes": {"canEdit": True, "playParams": {"id": "p.pub", "globalId": "pl.u-owned"}},
                "relationships": {"catalog": {"data": [{"id": "pl.u-owned", "type": "playlists"}]}},
            }]}
        raise AssertionError(f"must not fall back to catalog for editable playlist: {path}")

    monkeypatch.setattr(prov, "_req", fake_req)
    assert prov.read(PLAYLIST, "p.pub") == []
    assert calls == ["/v1/me/library/playlists/p.pub/tracks", "/v1/me/library/playlists/p.pub"]


def test_apple_read_handles_null_meta_and_catalog_entries(monkeypatch):
    prov = _apple_provider()
    for meta in (
        {"data": [None]},
        {"data": [{"attributes": {"canEdit": False}, "relationships": {"catalog": {"data": [None]}}}]},
    ):
        def fake_req(method, path, params=None, body=None, user=True, _attempt=0, patient=True, _meta=meta):
            if path.endswith("/tracks"):
                return {"data": []}
            return _meta

        monkeypatch.setattr(prov, "_req", fake_req)
        assert prov.read(PLAYLIST, "p.null") == []


def test_apple_403_on_playlist_write_raises_api_error_not_auth(monkeypatch):
    forced: list[bool] = []

    class FakeTokens:
        def get(self, force=False):
            forced.append(force)
            return "dev-tok"

    prov = am.AppleProvider({"media_user_token": "u", "storefront": "us"}, dev_tokens=FakeTokens())
    monkeypatch.setattr(prov.http, "request", lambda *a, **kw: httpx.Response(403, text="cannot edit"))
    with pytest.raises(ApiError) as exc:
        prov._req("POST", "/v1/me/library/playlists/p.ro/tracks", body={"data": []})
    assert not isinstance(exc.value, AuthError)
    assert exc.value.status == 403
    assert forced == [False, True]

    # GET 403 still raises AuthError
    forced.clear()
    with pytest.raises(AuthError):
        prov._req("GET", "/v1/me/library/playlists")
    assert forced == [False, True]

    # POST 401 still raises AuthError
    monkeypatch.setattr(prov.http, "request", lambda *a, **kw: httpx.Response(401, text="expired"))
    with pytest.raises(AuthError):
        prov._req("POST", "/v1/me/library/playlists/p.ro/tracks", body={"data": []})


def test_apple_parse_link_strict_validation():
    assert am.AppleProvider.parse_link("1440857781") == "1440857781"
    assert am.AppleProvider.parse_link("https://music.apple.com/us/album/x/1?i=1440857781") == "1440857781"
    assert am.AppleProvider.parse_link("https://music.apple.com/de/song/name/1440857781") == "1440857781"
    assert am.AppleProvider.parse_link("https://music.apple.com/us/song/1440857781") == "1440857781"
    # Traversal, non-numeric, oversized, Unicode digits all rejected
    assert am.AppleProvider.parse_link("https://music.apple.com/us/album/x/1?i=../../../../v1/me/library/songs") is None
    assert am.AppleProvider.parse_link("https://music.apple.com/us/album/x/1?i=123abc") is None
    assert am.AppleProvider.parse_link("https://music.apple.com/us/album/x/1?i=1234567890123456") is None
    assert am.AppleProvider.parse_link("https://music.apple.com/us/song/foo/1234567890123456") is None
    assert am.AppleProvider.parse_link("1234567890123456") is None
    assert am.AppleProvider.parse_link("١٢٣٤٥") is None
    assert am.AppleProvider.parse_link("https://evil.com/song/12345") is None


def test_apple_artist_cache_bounded_and_thread_safe(monkeypatch):
    prov = _apple_provider()
    monkeypatch.setattr(am.AppleProvider, "_artist_cache", {})
    monkeypatch.setattr(am.AppleProvider, "ARTIST_CACHE_MAX", 4)

    def fake_itunes_get(url, params):
        if "search" in url:
            name = params["term"]
            return [{"artistId": abs(hash(name)) % 10000, "artistName": name}]
        return [{"kind": "song", "trackId": int(params["id"]), "trackName": "S", "artistName": "A"}]

    monkeypatch.setattr(prov, "_itunes_get", fake_itunes_get)
    for i in range(10):
        prov.artist_tracks(f"Artist {i}")
    assert len(am.AppleProvider._artist_cache) == 4

    # Concurrent reads/writes do not raise
    errors: list[Exception] = []

    def worker(n: int):
        try:
            for j in range(5):
                prov.artist_tracks(f"ThreadArtist {n}_{j}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(am.AppleProvider._artist_cache) <= 4


# ====================================================================== Deezer
def test_deezer_collections_collaborative_bool_and_followed(monkeypatch):
    prov = dz.DeezerProvider({"arl": "a" * 40})

    def fake_gw(method, payload=None, token=True, _attempt=0):
        if method == "deezer.getUserData":
            return {"USER": {"USER_ID": 42, "LOVEDTRACKS_ID": "999"}, "checkForm": "c"}
        if method == "favorite_song.getList":
            return {"total": 5}
        if method == "deezer.pageProfile":
            return {"TAB": {"playlists": {"data": [
                {"PLAYLIST_ID": "999", "TITLE": "Loved", "PARENT_USER_ID": 42},
                {"PLAYLIST_ID": "1", "TITLE": "Owned", "PARENT_USER_ID": "42", "NB_SONG": 2},
                {"PLAYLIST_ID": "2", "TITLE": "CollabBool", "PARENT_USER_ID": "9", "COLLABORATIVE": True, "NB_SONG": 3},
                {"PLAYLIST_ID": "3", "TITLE": "CollabStr", "PARENT_USER_ID": "9", "COLLABORATIVE": "1", "NB_SONG": 4},
                {"PLAYLIST_ID": "4", "TITLE": "Followed", "PARENT_USER_ID": "9", "COLLABORATIVE": False, "NB_SONG": 6},
            ]}}}
        return {}

    monkeypatch.setattr(prov, "_gw", fake_gw)
    cols = prov.collections()
    assert [(c.id, c.name, c.editable) for c in cols] == [
        ("", "Favourite tracks", True),
        ("1", "Owned", True),
        ("2", "CollabBool", True),
        ("3", "CollabStr", True),
        ("4", "Followed", False),
    ]


def test_deezer_public_and_gw_non_json_raise_api_error(monkeypatch):
    prov = dz.DeezerProvider({"arl": "a" * 40})
    monkeypatch.setattr(prov.http, "get", lambda *a, **kw: httpx.Response(200, content=b"<html>down</html>"))
    with pytest.raises(ApiError, match="unexpected answer"):
        prov._public("/track/123")

    monkeypatch.setattr(prov.http, "get", lambda *a, **kw: httpx.Response(200, json=["not-a-dict"]))
    with pytest.raises(ApiError, match="unexpected answer"):
        prov._public("/track/123")

    monkeypatch.setattr(prov.http, "post", lambda *a, **kw: httpx.Response(200, json=["not-a-dict"]))
    with pytest.raises(ApiError, match="unexpected answer"):
        prov._gw("deezer.getUserData", token=False)


# ====================================================================== TIDAL
def test_tidal_collections_fetches_followed_dedupes_and_batches(monkeypatch):
    prov = td.TidalProvider({"access_token": "t", "refresh_token": "r", "expires_at": 9e12, "client_id": "c"})
    prov._me = {"attributes": {"country": "US"}}
    calls: list[tuple[str, list | dict | None]] = []

    def fake_req(method, path, params=None, body=None, _attempt=0, _refreshed=False):
        calls.append((path, params))
        if path == "/playlists" and ("filter[owners.id]", "me") in (params or []):
            return {"data": [
                {"id": "p-own", "type": "playlists", "attributes": {"name": "Own", "numberOfTrackItems": 3}},
            ], "links": {}}
        if path == "/userCollectionPlaylists/me/relationships/items":
            return {
                "data": [
                    {"id": "p-own", "type": "playlists"},      # duplicate of owned -> keep editable=True
                    {"id": "p-inc", "type": "playlists"},      # present in included
                    {"id": "p-batch", "type": "playlists"},    # missing attrs -> batch fetched
                ],
                "included": [
                    {"id": "p-inc", "type": "playlists", "attributes": {"name": "Followed Inc", "numberOfTrackItems": 9}},
                ],
                "links": {},
            }
        if path == "/playlists" and ("filter[id]", "p-batch") in (params or []):
            return {"data": [
                {"id": "p-batch", "type": "playlists", "attributes": {"name": "Followed Batch", "numberOfItems": 4}},
            ]}
        return None

    monkeypatch.setattr(prov, "_req", fake_req)
    cols = prov.collections()
    assert [(c.id, c.name, c.count, c.editable) for c in cols] == [
        ("", "My Tracks", None, True),
        ("p-own", "Own", 3, True),
        ("p-inc", "Followed Inc", 9, False),
        ("p-batch", "Followed Batch", 4, False),
    ]


def test_tidal_collections_survives_followed_endpoint_error(monkeypatch):
    prov = td.TidalProvider({"access_token": "t", "refresh_token": "r", "expires_at": 9e12, "client_id": "c"})
    prov._me = {"attributes": {"country": "US"}}

    def fake_req(method, path, params=None, body=None, _attempt=0, _refreshed=False):
        if path == "/playlists":
            return {"data": [{"id": "p-own", "attributes": {"name": "Own", "numberOfTrackItems": 1}}], "links": {}}
        raise ApiError("forbidden", 403)

    monkeypatch.setattr(prov, "_req", fake_req)
    cols = prov.collections()
    assert [(c.id, c.editable) for c in cols] == [("", True), ("p-own", True)]


def test_tidal_refresh_updates_refresh_expires_at(monkeypatch):
    saved: list[dict] = []
    creds = {"access_token": "old", "refresh_token": "r1", "expires_at": 0,
             "refresh_expires_at": 100.0, "client_id": "cid"}
    prov = td.TidalProvider(creds, save_credentials=lambda c: saved.append(dict(c)))
    before = time.time()
    monkeypatch.setattr(td, "_token_request", lambda *a, **kw: {
        "access_token": "new", "refresh_token": "r2", "expires_at": before + 3600,
        "refresh_token_expires_in": 86400,
    })
    assert prov._token() == "new"
    assert creds["refresh_token"] == "r2"
    assert creds["refresh_expires_at"] >= before + 86399
    assert len(saved) == 1


def test_tidal_token_request_non_json_and_playlist_403_404(monkeypatch):
    monkeypatch.setattr(td.httpx, "post", lambda *a, **kw: httpx.Response(200, content=b"<html>oops</html>"))
    with pytest.raises(ApiError, match="unexpected answer"):
        td._token_request({"grant_type": "refresh_token", "refresh_token": "r"}, "cid", None)

    prov = td.TidalProvider({"access_token": "t", "refresh_token": "r", "expires_at": 9e12, "client_id": "c"})
    prov._me = {"attributes": {"country": "US"}}
    for status in (403, 404):
        monkeypatch.setattr(prov.http, "request", lambda *a, s=status, **kw: httpx.Response(s, text="nope"))
        with pytest.raises(ApiError) as exc:
            prov.read(PLAYLIST, "p-priv")
        assert not isinstance(exc.value, AuthError)
        assert exc.value.status == status


# ====================================================================== YouTube Music
def test_ytm_browser_collections_respects_owned_flag():
    prov = ytm.YTMProvider.__new__(ytm.YTMProvider)
    prov.api = None
    prov._persist_token = lambda: None
    prov.yt = type("YT", (), {
        "get_library_playlists": lambda self, limit=None: [
            {"playlistId": "LM", "title": "Liked", "owned": True},
            {"playlistId": "PL_OWN", "title": "Mine", "count": "12", "owned": True},
            {"playlistId": "PL_SUB", "title": "Saved", "count": "7", "owned": False},
            {"playlistId": "PL_DEF", "title": "Default"},
        ],
    })()
    cols = prov.collections()
    assert [(c.id, c.name, c.count, c.editable) for c in cols] == [
        ("", "Liked music", None, True),
        ("", "Library – Songs", None, True),
        ("PL_OWN", "Mine", 12, True),
        ("PL_SUB", "Saved", 7, False),
        ("PL_DEF", "Default", None, True),
    ]


@pytest.mark.parametrize("err_msg,expected_status", [
    ("Server returned HTTP 403: Forbidden.\nThe caller does not have permission", 403),
    ("Server returned HTTP 404: Not Found.\nRequested entity was not found.", 404),
])
def test_ytm_browser_read_private_or_deleted_playlist_raises_api_error(err_msg, expected_status):
    prov = ytm.YTMProvider.__new__(ytm.YTMProvider)
    prov.api = None
    prov._persist_token = lambda: None

    def fail_pl(pid, limit=None):
        raise YTMusicServerError(err_msg)

    prov.yt = type("YT", (), {"get_playlist": staticmethod(fail_pl)})()
    with pytest.raises(ApiError) as exc:
        prov.read(PLAYLIST, "PL_PRIV")
    assert not isinstance(exc.value, AuthError)
    assert exc.value.status == expected_status
    assert str(exc.value) == "YouTube Music doesn't allow reading this playlist (it may be private or deleted)."


@pytest.mark.parametrize("err_msg", [
    "Server returned HTTP 401: Unauthorized.\nInvalid credentials",
    "Server returned HTTP 403: Forbidden.\nSign in to confirm you're not a bot",
])
def test_ytm_browser_read_real_auth_error_still_raises_auth_error(err_msg):
    prov = ytm.YTMProvider.__new__(ytm.YTMProvider)
    prov.api = None
    prov._persist_token = lambda: None
    prov.yt = type("YT", (), {"get_playlist": staticmethod(lambda pid, limit=None: (_ for _ in ()).throw(
        YTMusicServerError(err_msg)))})()
    with pytest.raises(AuthError):
        prov.read(PLAYLIST, "PL_PRIV")


@pytest.mark.parametrize("status,reason", [
    (403, "playlistItemsNotAccessible"),
    (403, "forbidden"),
    (404, "playlistNotFound"),
])
def test_ytm_dataapi_read_private_or_deleted_playlist_raises_api_error(status, reason):
    api = ytm.DataApi.__new__(ytm.DataApi)
    api.token = {"access_token": "tok", "expires_at": 9e12}
    api.http = type("H", (), {
        "request": lambda self, *a, **kw: httpx.Response(status, json={"error": {
            "message": "denied", "errors": [{"reason": reason}],
        }}),
    })()
    prov = ytm.YTMProvider.__new__(ytm.YTMProvider)
    prov.api = api
    with pytest.raises(ApiError) as exc:
        prov.read(PLAYLIST, "PL_PRIV")
    assert not isinstance(exc.value, AuthError)
    assert exc.value.status == status
    assert str(exc.value) == "YouTube Music doesn't allow reading this playlist (it may be private or deleted)."


def test_ytm_dataapi_insufficient_permissions_still_raises_auth_error():
    api = ytm.DataApi.__new__(ytm.DataApi)
    api.token = {"access_token": "tok", "expires_at": 9e12}
    api.http = type("H", (), {
        "request": lambda self, *a, **kw: httpx.Response(403, json={"error": {
            "message": "insufficient", "errors": [{"reason": "insufficientPermissions"}],
        }}),
    })()
    with pytest.raises(AuthError):
        api.req("GET", "/playlistItems", {"playlistId": "PL1"})


def test_ytm_failure_does_not_misread_arbitrary_numbers_as_auth():
    assert ytm._failure(KeyError("403")) == "unclear"
    assert ytm._failure(RuntimeError("item 401 not found")) == "unclear"
    assert ytm._failure(YTMusicServerError("Server returned HTTP 400: Bad Request.\nitem 403")) == "final"
    assert ytm._failure(YTMusicServerError("Server returned HTTP 401: Unauthorized.\n")) == "auth"
    assert ytm._failure(YTMusicServerError("Server returned HTTP 403: Forbidden.\n")) == "auth"
    assert ytm._failure(YTMusicServerError("OAuth request error. status_code: 401, url: x")) == "auth"


def test_ytm_parse_link_strict_validation():
    assert ytm.YTMProvider.parse_link("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert ytm.YTMProvider.parse_link("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1") == "dQw4w9WgXcQ"
    assert ytm.YTMProvider.parse_link("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert ytm.YTMProvider.parse_link("https://youtu.be/dQw4w9WgXcQ?si=abc") == "dQw4w9WgXcQ"
    # Traversal, wrong length, extra path segments, non-ASCII word chars rejected
    assert ytm.YTMProvider.parse_link("https://youtube.com/watch?v=../../../../x") is None
    assert ytm.YTMProvider.parse_link("https://youtube.com/watch?v=short") is None
    assert ytm.YTMProvider.parse_link("https://youtube.com/watch?v=dQw4w9WgXcQ123") is None
    assert ytm.YTMProvider.parse_link("https://youtu.be/dQw4w9WgXcQ/extra") is None
    assert ytm.YTMProvider.parse_link("https://youtu.be/dQw4w9WgXcQEXTRA") is None
    assert ytm.YTMProvider.parse_link("https://youtu.be/short") is None
    assert ytm.YTMProvider.parse_link("äöüäöüäöüäö") is None


def test_ytm_remove_deletes_duplicate_playlist_entries_both_modes(monkeypatch):
    monkeypatch.setattr(ytm.time, "sleep", lambda s: None)

    # 1. Data API mode
    deleted_ids: list[str] = []

    class FakeApi(ytm.DataApi):
        def req(self, method, path, params=None, body=None):
            assert (method, path) == ("DELETE", "/playlistItems")
            deleted_ids.append(params["id"])
            return {}

    prov_api = ytm.YTMProvider.__new__(ytm.YTMProvider)
    prov_api.api = FakeApi.__new__(FakeApi)
    t_dup = Track(service="ytm", id="v1", title="Dup",
                  handle={"item_id": "it-1", "extra": [{"item_id": "it-2"}, {"item_id": "it-3"}]})
    t_miss = Track(service="ytm", id="v2", title="Missing", handle={})
    assert prov_api.remove(PLAYLIST, "PL1", [t_dup, t_miss]) == ["v2"]
    assert deleted_ids == ["it-1", "it-2", "it-3"]

    # 2. Browser-cookie mode (also tests chunking >50 entries across multiple batches)
    batches: list[list[dict]] = []
    prov_br = ytm.YTMProvider.__new__(ytm.YTMProvider)
    prov_br.api = None
    prov_br._persist_token = lambda: None
    prov_br.yt = type("YT", (), {
        "remove_playlist_items": staticmethod(lambda pid, vids: batches.append(vids)),
    })()
    tracks = [
        Track(service="ytm", id=f"v{i}", title=f"T{i}",
              handle={"setVideoId": f"s{i}a", "extra": [{"setVideoId": f"s{i}b"}]})
        for i in range(30)
    ] + [Track(service="ytm", id="no-set", title="NoSet", handle={})]
    failed = prov_br.remove(PLAYLIST, "PL1", tracks)
    assert failed == ["no-set"]
    assert [len(b) for b in batches] == [50, 10]
    assert batches[0][0] == {"videoId": "v0", "setVideoId": "s0a"}
    assert batches[0][1] == {"videoId": "v0", "setVideoId": "s0b"}


def test_ytm_dataapi_refresh_transient_vs_auth_errors():
    def make_api(refresh_fn):
        api = ytm.DataApi.__new__(ytm.DataApi)
        api.token = {"access_token": "old", "refresh_token": "rt", "expires_at": 0}
        api.oauth = type("O", (), {"refresh_token": staticmethod(refresh_fn)})()
        api.on_refresh = lambda: None
        return api

    # Transient transport / 5xx / non-JSON errors -> ApiError (NOT AuthError)
    for err in (
        requests.ConnectionError("dns down"),
        requests.Timeout("slow"),
        httpx.ConnectError("reset"),
        YTMusicServerError("Server returned HTTP 503: Service Unavailable."),
        ValueError("Expecting value"),
    ):
        api = make_api(lambda rt, e=err: (_ for _ in ()).throw(e))
        with pytest.raises(ApiError) as exc:
            api._refresh()
        assert not isinstance(exc.value, AuthError)

    api = make_api(lambda rt: {"error": "temporarily_unavailable"})
    with pytest.raises(ApiError):
        api._refresh()

    # Permanent OAuth grant/client errors -> AuthError
    for err in (
        UnauthorizedOAuthClient("bad"),
        BadOAuthClient("bad"),
        YTMusicServerError("OAuth request error. status_code: 401, url: x"),
        RuntimeError("invalid_grant"),
    ):
        api = make_api(lambda rt, e=err: (_ for _ in ()).throw(e))
        with pytest.raises(AuthError):
            api._refresh()

    api = make_api(lambda rt: {"error": "invalid_grant"})
    with pytest.raises(AuthError):
        api._refresh()


def test_ytm_dataapi_req_refreshes_401_after_retry_and_guards_non_json(monkeypatch):
    monkeypatch.setattr(ytm.time, "sleep", lambda s: None)
    refreshes = 0

    def fake_refresh(rt):
        nonlocal refreshes
        refreshes += 1
        return {"access_token": "fresh-tok", "expires_in": 3600}

    answers = iter([httpx.ConnectError("hiccup"), httpx.Response(401), httpx.Response(200, json={"items": [1]})])
    auth_headers: list[str] = []

    class Http:
        def request(self, method, url, **kw):
            auth_headers.append(kw["headers"]["Authorization"])
            a = next(answers)
            if isinstance(a, Exception):
                raise a
            return a

    api = ytm.DataApi.__new__(ytm.DataApi)
    api.token = {"access_token": "old-tok", "refresh_token": "rt", "expires_at": 9e12}
    api.oauth = type("O", (), {"refresh_token": staticmethod(fake_refresh)})()
    api.on_refresh = lambda: None
    api.http = Http()

    assert api.req("GET", "/videos") == {"items": [1]}
    assert refreshes == 1
    assert auth_headers == ["Bearer old-tok", "Bearer old-tok", "Bearer fresh-tok"]

    # Non-JSON 200 body raises ApiError instead of JSONDecodeError
    api.http = type("Bad", (), {"request": lambda self, *a, **kw: httpx.Response(200, content=b"<html>oops</html>")})()
    with pytest.raises(ApiError, match="unexpected answer"):
        api.req("GET", "/videos")
