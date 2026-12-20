"""Issue #12 (read-only/followed playlists across backend) and verified backend audit fixes."""
from __future__ import annotations

import os
import stat
import tempfile
import threading
import time
from pathlib import Path

os.environ.setdefault("CROSSFADE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("CROSSFADE_BASE_URL", "https://music.example.test")

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from crossfade import backup, history, mcp_actions, notify  # noqa: E402
from crossfade.api import lines as lines_api  # noqa: E402
from crossfade.api import services as services_api  # noqa: E402
from crossfade.cleanup import Cleanup, findings  # noqa: E402
from crossfade.db import Database, get_db  # noqa: E402
from crossfade.engine import LineSync  # noqa: E402
from crossfade.identity import Identity  # noqa: E402
from crossfade.models import (  # noqa: E402
    APPLE,
    LIBRARY,
    LIKED,
    PLAYLIST,
    SPOTIFY,
    YTM,
    ApiError,
    AuthError,
    Collection,
    RateLimited,
    Track,
)
from crossfade.security import hash_password, token_hash  # noqa: E402
from crossfade.worker import Worker, get_worker  # noqa: E402
from tests.test_sharing import H, befriend, person  # noqa: E402


def _sfx() -> str:
    return str(int(time.time() * 1e6) % 10_000_000)


class _MemProvider:
    def __init__(self, service: str, cols: list[Collection] | None = None, tracks: dict[tuple[str, str], list[Track]] | None = None):
        self.service = service
        self._cols = list(cols or [])
        self._tracks = {k: list(v) for k, v in (tracks or {}).items()}
        self.added: list[tuple[str, str, list[Track]]] = []
        self.removed: list[tuple[str, str, list[Track]]] = []
        self.fail_add: Exception | list[str] | None = None
        self.fail_remove: Exception | list[str] | None = None

    def collections(self) -> list[Collection]:
        return list(self._cols)

    def read(self, kind: str, collection_id: str) -> list[Track]:
        return list(self._tracks.get((kind, collection_id), []))

    def add(self, kind: str, collection_id: str, tracks: list[Track]) -> list[str]:
        if isinstance(self.fail_add, Exception):
            raise self.fail_add
        if isinstance(self.fail_add, list):
            return list(self.fail_add)
        self.added.append((kind, collection_id, list(tracks)))
        self._tracks.setdefault((kind, collection_id), []).extend(tracks)
        return []

    def remove(self, kind: str, collection_id: str, tracks: list[Track]) -> list[str]:
        if isinstance(self.fail_remove, Exception):
            raise self.fail_remove
        if isinstance(self.fail_remove, list):
            return list(self.fail_remove)
        self.removed.append((kind, collection_id, list(tracks)))
        drop = {t.id for t in tracks}
        self._tracks[(kind, collection_id)] = [t for t in self._tracks.get((kind, collection_id), []) if t.id not in drop]
        return []

    def search(self, query: str, limit: int = 10) -> list[Track]:
        return []

    def by_isrc(self, isrc: str) -> list[Track]:
        return []

    def parse_link(self, target: str) -> str | None:
        return target.strip() or None

    def track(self, tid: str) -> Track | None:
        return Track(service=self.service, id=tid, title="Matched", artist="Artist")

    def create_playlist(self, name: str) -> Collection:
        c = Collection(PLAYLIST, f"new_{name}", name, 0, editable=True)
        self._cols.append(c)
        return c


# ==================================================================== Issue #12: Read-only backend
def test_collection_picker_deduplicates_before_caching(monkeypatch):
    client, uid = person("pages" + _sfx(), "Pages")
    aid = get_db().val("SELECT id FROM accounts WHERE user_id=? AND service=?", (uid, APPLE))
    liked = Collection(LIKED, "", "Likes")
    library = Collection(LIBRARY, "", "Library")
    followed = Collection(PLAYLIST, "a", "Mix", editable=False)
    own = Collection(PLAYLIST, "b", "Mix")
    provider = _MemProvider(APPLE, [liked, library, followed, followed, own, Collection(PLAYLIST, "a", "Mix")])
    monkeypatch.setattr(services_api, "build_provider", lambda *_: provider)
    url = "/api/services/apple/collections"
    expected = [c.to_dict() for c in (liked, library, followed, own)]
    assert client.get(url + "?refresh=true").json() == expected
    provider._cols.clear()
    assert client.get(url).json() == expected
    assert services_api.cached_editable(aid, PLAYLIST, "a") is False


def test_readonly_line_validation_and_spoof_protection(monkeypatch):
    db = get_db()
    c, uid = person("ro" + _sfx(), "RO")
    acc = db.one("SELECT * FROM accounts WHERE user_id=? AND service='ytm'", (uid,))

    # 1. Explicit editable=False validation
    base = lambda **extra: {
        "name": "RO Test",
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "ro1", "collection_name": "Friend Mix",
             "editable": False, **extra},
            {"service": "apple", "kind": "liked", "collection_name": "Likes", "role": "receive"},
        ],
    }
    r = c.post("/api/lines", json=base(role="receive"), headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Friend Mix” is read-only and can only send."
    r = c.post("/api/lines", json=base(role="both"), headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Friend Mix” is read-only and can only send."
    r = c.post("/api/lines", json=base(role="send", follow_deletions=True), headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Friend Mix” is read-only and cannot follow deletions."
    r = c.post("/api/lines", json=base(role="send", move_sorted=True), headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Friend Mix” is read-only and cannot remove sorted songs."

    # Valid send-only read-only playlist succeeds
    r = c.post("/api/lines", json=base(role="send"), headers=H)
    assert r.status_code == 200, r.text
    line = r.json()
    ro_member = next(m for m in line["members"] if m["collection_id"] == "ro1")
    assert ro_member["editable"] is False

    # 2. Client spoofing editable=True is blocked when server knows it is read-only
    # (via existing line_members)
    r = c.post("/api/lines", json={
        "name": "Spoof1",
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "ro1", "collection_name": "Friend Mix",
             "role": "both", "editable": True},
        ],
    }, headers=H)
    assert r.status_code == 400 and "read-only" in r.json()["detail"]

    # (via services collections cache)
    monkeypatch.setattr(services_api, "build_provider", lambda _db, _a: _MemProvider(
        YTM, cols=[Collection(PLAYLIST, "cached_ro", "Cached RO", 5, editable=False)]))
    assert c.get("/api/services/ytm/collections?refresh=true").status_code == 200
    assert services_api.cached_editable(acc["id"], PLAYLIST, "cached_ro") is False
    r = c.post("/api/lines", json={
        "name": "Spoof2",
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "cached_ro", "collection_name": "Cached RO",
             "role": "receive", "editable": True},
        ],
    }, headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Cached RO” is read-only and can only send."

    # (via catalog_sources)
    db.run("""INSERT INTO catalog_sources(account_id,kind,collection_id,name,editable,included)
              VALUES(?,?,?,?,0,0)""", (acc["id"], PLAYLIST, "cat_ro", "Catalog RO"))
    r = c.post("/api/lines", json={
        "name": "Spoof3",
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "cat_ro", "collection_name": "Catalog RO",
             "role": "both", "editable": True},
        ],
    }, headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Catalog RO” is read-only and can only send."

    # Same read-only playlist as send-only in two fades produces zero interchange warnings
    r2 = c.post("/api/lines", json={
        "name": "RO Test 2",
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "ro1", "collection_name": "Friend Mix",
             "role": "send", "editable": False},
            {"service": "apple", "kind": "playlist", "collection_id": "pl_other", "collection_name": "Other",
             "role": "receive"},
        ],
    }, headers=H)
    assert r2.status_code == 200
    assert not any(w["kind"] == "interchange" for w in r2.json()["warnings"])


def test_readonly_degraded_member_warnings_role_and_actions(monkeypatch):
    db = get_db()
    c, uid = person("deg" + _sfx(), "Deg")
    acc = db.one("SELECT * FROM accounts WHERE user_id=? AND service='ytm'", (uid,))

    # Start as editable collaborative playlist with role=both
    r = c.post("/api/lines", json={
        "name": "Collab",
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "col1", "collection_name": "Shared Mix", "role": "both"},
            {"service": "apple", "kind": "playlist", "collection_id": "a1", "collection_name": "My Copy", "role": "send"},
        ],
    }, headers=H)
    assert r.status_code == 200, r.text
    lid = r.json()["id"]
    mid = next(m["id"] for m in r.json()["members"] if m["collection_id"] == "col1")

    # Upstream playlist loses write access -> refresh collections syncs line_members.editable = 0
    monkeypatch.setattr(services_api, "build_provider", lambda _db, _a: _MemProvider(
        YTM, cols=[Collection(PLAYLIST, "col1", "Shared Mix", 10, editable=False)]))
    assert c.get("/api/services/ytm/collections?refresh=true").status_code == 200
    assert db.val("SELECT editable FROM line_members WHERE id=?", (mid,)) == 0

    # Warnings now emit read_only AND no_receiver
    line = c.get(f"/api/lines/{lid}").json()
    kinds = {w["kind"] for w in line["warnings"]}
    assert "read_only" in kinds and "no_receiver" in kinds
    ro_w = next(w for w in line["warnings"] if w["kind"] == "read_only")
    assert ro_w["text"] == "“Shared Mix” is now read-only and can't receive changes. Change its direction to Sends."

    # set_member_role rejects receive / both / follow_deletions=True
    assert c.put(f"/api/lines/{lid}/members/{mid}", json={"role": "both"}, headers=H).status_code == 400
    assert c.put(f"/api/lines/{lid}/members/{mid}", json={"role": "receive"}, headers=H).status_code == 400
    assert c.put(f"/api/lines/{lid}/members/{mid}", json={"role": "send", "follow_deletions": True}, headers=H).status_code == 400

    # set_member_role allows switching degraded member to send (follow_deletions=False)
    ok = c.put(f"/api/lines/{lid}/members/{mid}", json={"role": "send", "follow_deletions": False}, headers=H)
    assert ok.status_code == 200
    assert not any(w["kind"] == "read_only" for w in ok.json()["warnings"])

    # Song detail reports editable=False; replace_version & resolve_issue reject with HTTP 400
    sid = db.run("INSERT INTO songs(title,artist,created_at) VALUES('Song','Art',?)", (time.time(),))
    db.run("INSERT INTO line_items(line_id,song_id,added_at) VALUES(?,?,?)", (lid, sid, time.time()))
    detail = c.get(f"/api/lines/{lid}/songs/{sid}").json()
    stop = next(s for s in detail["stops"] if s["member_id"] == mid)
    assert stop["editable"] is False
    rep = c.post(f"/api/lines/{lid}/songs/{sid}/replace", json={"member_id": mid, "target": "abc"}, headers=H)
    assert rep.status_code == 400 and rep.json()["detail"] == "“Shared Mix” is read-only and cannot be edited."
    iid = db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',?)",
                 (lid, mid, sid, time.time()))
    res = c.post(f"/api/lines/{lid}/issues/{iid}/resolve", json={"target": "abc"}, headers=H)
    assert res.status_code == 400 and res.json()["detail"] == "“Shared Mix” is read-only and cannot be edited."

    # Clean cache for other tests
    services_api._collections_cache.pop(acc["id"], None)


def test_readonly_invite_and_approve():
    sfx = _sfx()
    (owner, _), (guest, guest_id) = person("own" + sfx, "Owner"), person("gst" + sfx, "Guest")
    befriend(owner, guest, "gst" + sfx)
    f = owner.post("/api/lines", json={
        "name": "Shared RO",
        "members": [{"service": "ytm", "kind": "liked", "collection_name": "Likes", "role": "both"}],
    }, headers=H).json()
    owner.post(f"/api/lines/{f['id']}/invites", json={"user_id": guest_id}, headers=H)
    inv = next(i for i in guest.get("/api/friends").json()["invites"] if i["fade"]["name"] == "Shared RO")

    # Guest cannot request receive for a read-only playlist
    bad = guest.post(f"/api/invites/{inv['id']}/accept", json={
        "service": "apple", "kind": "playlist", "collection_id": "ro.g", "collection_name": "Curated",
        "role": "receive", "editable": False,
    }, headers=H)
    assert bad.status_code == 400

    # Guest requests send with editable=False -> stored in request JSON
    ok = guest.post(f"/api/invites/{inv['id']}/accept", json={
        "service": "apple", "kind": "playlist", "collection_id": "ro.g", "collection_name": "Curated",
        "role": "send", "editable": False,
    }, headers=H)
    assert ok.status_code == 200
    owner_view = owner.get(f"/api/lines/{f['id']}").json()
    assert owner_view["invites"][0]["request"]["editable"] is False

    # Owner cannot override direction to both/receive or follow_deletions=True on approve
    inv_id = owner_view["invites"][0]["id"]
    assert owner.post(f"/api/lines/{f['id']}/invites/{inv_id}/approve", json={"role": "both"}, headers=H).status_code == 400
    assert owner.post(f"/api/lines/{f['id']}/invites/{inv_id}/approve",
                      json={"role": "send", "follow_deletions": True}, headers=H).status_code == 400

    # Owner approves as send -> persisted with editable=False
    approved = owner.post(f"/api/lines/{f['id']}/invites/{inv_id}/approve", json={"role": "send"}, headers=H)
    assert approved.status_code == 200
    gm = next(m for m in approved.json()["members"] if m["collection_id"] == "ro.g")
    assert gm["editable"] is False and gm["role"] == "send"


def test_engine_gates_writes_and_reorder_on_editable(tmp_path: Path):
    db = Database(tmp_path / "eng.db")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('e','E','x',0)")
    a1 = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, SPOTIFY))
    a2 = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, APPLE))
    lid = db.run("INSERT INTO lines(user_id,name,color,sync_deletions,created_at,updated_at) VALUES(?,?,?,1,0,0)",
                 (uid, "Degraded", "#000"))
    # Member 1 degraded to editable=0 while role=both, follow_deletions=1, move_sorted=1
    db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,
              follow_deletions,move_sorted,editable,position) VALUES(?,?,?,?,?,'both',1,1,0,0)""",
           (lid, a1, PLAYLIST, "p1", "Followed"))
    db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,
              editable,position) VALUES(?,?,?,?,?,'both',1,1)""", (lid, a2, PLAYLIST, "p2", "Mine"))
    t1 = Track(service=SPOTIFY, id="s1", title="One", artist="A", isrc="US1")
    t2 = Track(service=APPLE, id="a2", title="Two", artist="B", isrc="US2")
    p1 = _MemProvider(SPOTIFY, tracks={(PLAYLIST, "p1"): [t1]})
    p2 = _MemProvider(APPLE, tracks={(PLAYLIST, "p2"): [t2]})

    sync = LineSync(db, lid, {a1: p1, a2: p2})
    m1, m2 = sync.members
    assert m1.editable is False
    assert m1.receives is False and m1.takes_removals is False and m1.hands_off is False
    assert m2.editable is True and m2.receives is True
    assert LineSync.reorderable({"kind": LIKED, "role": "both", "editable": 0}) is False
    assert LineSync.reorderable({"kind": PLAYLIST, "role": "receive", "editable": 0}) is False

    res = sync.run(apply=True)
    assert res.status == "ok"
    # Read-only member never receives writes even though its DB row still had role=both
    assert p1.added == [] and p1.removed == []


def test_catalog_and_cleanup_readonly_behavior(tmp_path: Path):
    db = Database(tmp_path / "cat.db")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('c','C','x',0)")
    aid = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, SPOTIFY))
    lid = db.run("INSERT INTO lines(user_id,name,color,created_at,updated_at) VALUES(?,?,?,0,0)", (uid, "L", "#000"))
    mid = db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,editable,position)
                    VALUES(?,?,?,?,?,'both',1,0)""", (lid, aid, PLAYLIST, "ro_pl", "Friend Mix"))

    t_dup1 = Track(service=SPOTIFY, id="d1", title="Hit", artist="Band", isrc="ISRC1")
    t_dup2 = Track(service=SPOTIFY, id="d2", title="Hit - Remastered", artist="Band", isrc="ISRC1", handle={"copies": 2})
    t_kara = Track(service=SPOTIFY, id="k1", title="Song (Karaoke Version)", artist="Band")
    prov = _MemProvider(
        SPOTIFY,
        cols=[
            Collection(PLAYLIST, "own_pl", "My Mix", 1, editable=True),
            Collection(PLAYLIST, "ro_pl", "Friend Mix", 3, editable=True),
            Collection(PLAYLIST, "ro_pl", "Friend Mix", 3, editable=False),
            Collection(PLAYLIST, "ro_empty", "Empty Followed", 0, editable=False),
        ],
        tracks={
            (PLAYLIST, "own_pl"): [t_kara],
            (PLAYLIST, "ro_pl"): [t_dup1, t_dup2, t_kara],
            (PLAYLIST, "ro_empty"): [],
        },
    )
    cat = Cleanup(db, uid, {aid: prov})
    cat.scan()

    # Initial included defaults to editable: own_pl=1, ro_pl=0, ro_empty=0; line_members.editable synced to 0
    rows = {r["collection_id"]: r for r in db.all("SELECT * FROM catalog_sources WHERE account_id=?", (aid,))}
    assert rows["own_pl"]["included"] == 1
    assert rows["ro_pl"]["included"] == 0
    assert rows["ro_empty"]["included"] == 0
    assert db.val("SELECT editable FROM line_members WHERE id=?", (mid,)) == 0

    # Opt in read-only playlists; next scan preserves included=1
    db.run("UPDATE catalog_sources SET included=1 WHERE collection_id IN ('ro_pl', 'ro_empty')")
    cat.scan()
    rows = {r["collection_id"]: r for r in db.all("SELECT * FROM catalog_sources WHERE account_id=?", (aid,))}
    assert rows["ro_pl"]["included"] == 1 and rows["ro_empty"]["included"] == 1

    # Cleanup findings exclude read-only sources from copies, playlists, duplicate removals, and unusual sources
    f = findings(db, uid)
    assert f["copies"] == []
    assert f["playlists"] == []  # ro_empty is not flagged as empty playlist
    assert f["duplicates"] == []  # d1 & d2 merged by ISRC -> single song_id twice ONLY in ro_pl -> skipped!
    assert len(f["unusual"]) == 1
    assert f["unusual"][0]["sources"] == [rows["own_pl"]["id"]]  # only editable source listed

    # Audit #8: Catalog.add with missing source_id raises ApiError (not IndexError)
    with pytest.raises(ApiError, match="Collection not found."):
        cat.add([1], source_id=999999)
    # Catalog.add with read-only source raises ApiError
    with pytest.raises(ApiError, match="is read-only and cannot be edited."):
        cat.add([1], source_id=rows["ro_pl"]["id"])


def test_api_catalog_dedupe_rejects_readonly_copies():
    db = get_db()
    c, uid = person("ded" + _sfx(), "Ded")
    aid = db.val("SELECT id FROM accounts WHERE user_id=? AND service='ytm'", (uid,))
    sid = db.run("""INSERT INTO catalog_sources(account_id,kind,collection_id,name,editable,included)
                    VALUES(?,?,?,?,0,1)""", (aid, PLAYLIST, "ro_copy", "Read Only Copy"))
    r = c.post("/api/catalog/cleanup/dedupe", json={"groups": [], "copies": [[sid, "ref1"]]}, headers=H)
    assert r.status_code == 400 and "can't be edited" in r.json()["detail"]


def test_history_readonly_viewable_but_restore_blocked():
    db = get_db()
    c, uid = person("his" + _sfx(), "His")
    aid = db.val("SELECT id FROM accounts WHERE user_id=? AND service='ytm'", (uid,))
    db.run("""INSERT INTO catalog_sources(account_id,kind,collection_id,name,editable,included)
              VALUES(?,?,?,?,0,1)""", (aid, PLAYLIST, "ro_h", "Followed History"))
    snap_id = history.capture(db, aid, PLAYLIST, "ro_h", ["r1", "r2"], "sync")
    assert snap_id is not None

    cols = c.get("/api/history").json()
    col = next(x for x in cols if x["collection_id"] == "ro_h")
    assert col["editable"] is False
    tl = c.get(f"/api/history/timeline?account_id={aid}&kind=playlist&collection_id=ro_h").json()
    assert tl["editable"] is False
    detail = c.get(f"/api/history/snapshots/{snap_id}").json()
    assert detail["editable"] is False

    # API restore blocked with 400
    r = c.post(f"/api/history/snapshots/{snap_id}/restore", json={"mode": "missing"}, headers=H)
    assert r.status_code == 400 and r.json()["detail"] == "“Followed History” is read-only and cannot be edited."
    # Core history.restore blocked with ApiError
    with pytest.raises(ApiError, match="is read-only and cannot be edited."):
        history.restore(db, uid, {aid: _MemProvider(YTM)}, snap_id, "missing", None, lambda *a: None, lambda: False)


def test_mcp_readonly_and_deletion_widening_guards():
    db = get_db()
    c, uid = person("mcp" + _sfx(), "MCP")
    user = db.one("SELECT * FROM users WHERE id=?", (uid,))
    aid = db.val("SELECT id FROM accounts WHERE user_id=? AND service='ytm'", (uid,))

    # Create a fade with sync_deletions=True and one send-only editable member + one send-only read-only member
    line = c.post("/api/lines", json={
        "name": "MCP Guard",
        "sync_deletions": True,
        "members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "ed1", "collection_name": "Ed1", "role": "send"},
            {"service": "ytm", "kind": "playlist", "collection_id": "ro1", "collection_name": "RO1",
             "role": "send", "editable": False},
        ],
    }, headers=H).json()
    lid = line["id"]
    ed_mid = next(m["id"] for m in line["members"] if m["collection_id"] == "ed1")
    ro_mid = next(m["id"] for m in line["members"] if m["collection_id"] == "ro1")

    # _merged_fade preserves editable=False
    _, merged = mcp_actions._merged_fade(db, uid, lid, {"name": "Renamed"})
    assert next(m for m in merged.members if m.collection_id == "ro1").editable is False

    # Audit #2a: Adding a NEW existing collection with role="both" to a deletion-syncing fade widens deletions!
    _, deletes, _, _ = mcp_actions.validate(db, user, "fade_update", {
        "fade_id": lid,
        "changes": {"members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "ed1", "collection_name": "Ed1", "role": "send"},
            {"service": "apple", "kind": "liked", "collection_name": "Favourites", "role": "both"},
        ]},
    })
    assert deletes is True

    # Adding a brand-new playlist (create=True) does NOT widen deletions
    _, deletes_new, _, _ = mcp_actions.validate(db, user, "fade_update", {
        "fade_id": lid,
        "changes": {"members": [
            {"service": "ytm", "kind": "playlist", "collection_id": "ed1", "collection_name": "Ed1", "role": "send"},
            {"service": "apple", "kind": "playlist", "collection_name": "Fresh", "role": "receive", "create": True},
        ]},
    })
    assert deletes_new is False

    # Audit #2b: member_role widening deletions sets deletes=True and notify has copy for member_role
    _, deletes_role, _, _ = mcp_actions.validate(db, user, "member_role", {
        "fade_id": lid, "member_id": ed_mid, "role": "both", "follow_deletions": False,
    })
    assert deletes_role is True
    _, deletes_follow, _, _ = mcp_actions.validate(db, user, "member_role", {
        "fade_id": lid, "member_id": ed_mid, "role": "send", "follow_deletions": True,
    })
    assert deletes_follow is True
    assert "member_role" in notify.ASSISTANT_DELETES["en"] and "member_role" in notify.ASSISTANT_DELETES["de"]

    # Read-only MCP validations
    with pytest.raises(HTTPException) as exc:
        mcp_actions.validate(db, user, "member_role", {
            "fade_id": lid, "member_id": ro_mid, "role": "both", "follow_deletions": False,
        })
    assert exc.value.status_code == 400

    sid = db.run("INSERT INTO songs(title,artist,created_at) VALUES('S','A',?)", (time.time(),))
    db.run("INSERT INTO line_items(line_id,song_id,added_at) VALUES(?,?,?)", (lid, sid, time.time()))
    with pytest.raises(HTTPException) as exc:
        mcp_actions.validate(db, user, "replace_version", {
            "fade_id": lid, "song_id": sid, "member_id": ro_mid, "target": "x",
        })
    assert exc.value.status_code == 400

    src_ro = db.run("""INSERT INTO catalog_sources(account_id,kind,collection_id,name,editable,included)
                       VALUES(?,?,?,?,0,1)""", (aid, PLAYLIST, "ro_mcp", "RO MCP"))
    with pytest.raises(HTTPException) as exc:
        mcp_actions.validate(db, user, "dedupe", {"groups": [], "copies": [[src_ro, "r1"]]})
    assert exc.value.status_code == 400

    snap_id = history.capture(db, aid, PLAYLIST, "ro_mcp", ["r1"], "sync")
    with pytest.raises(HTTPException) as exc:
        mcp_actions.validate(db, user, "restore", {"snapshot_id": snap_id, "mode": "missing"})
    assert exc.value.status_code == 400


# ==================================================================== Audit fixes
def test_notify_ssrf_and_type_validation(monkeypatch):
    c, _ = person("ssrf" + _sfx(), "SSRF")
    # #13: Non-string config values -> HTTP 400 (never 500)
    assert c.post("/api/notifications/channels", json={"kind": "webhook", "config": {"url": 123}}, headers=H).status_code == 400
    assert c.post("/api/notifications/channels", json={"kind": "ntfy", "config": {"topic": ["x"]}}, headers=H).status_code == 400
    ch = c.post("/api/notifications/channels", json={"kind": "ntfy", "config": {"topic": "valid"}}, headers=H).json()
    assert c.put(f"/api/notifications/channels/{ch['id']}", json={"config": {"token": 42}}, headers=H).status_code == 400

    # #1: SSRF URLs blocked at config time
    blocked = [
        "http://127.0.0.1:8080/hook",
        "http://127.1.2.3/hook",
        "http://[::1]:8080/hook",
        "http://localhost/hook",
        "http://api.localhost/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://[fe80::1]/hook",
        "http://0.0.0.0/hook",
        "http://[::]/hook",
        "http://224.0.0.1/hook",
        "http://[::ffff:127.0.0.1]/hook",
        "ftp://example.com/hook",
    ]
    for url in blocked:
        with pytest.raises(notify.ChannelError):
            notify.clean_config("webhook", {"url": url})
        with pytest.raises(notify.ChannelError):
            notify.clean_config("ntfy", {"server": url, "topic": "t"})

    # RFC1918 LAN allowed by default (self-hosted ntfy / webhooks)
    monkeypatch.delenv("CROSSFADE_BLOCK_PRIVATE_WEBHOOKS", raising=False)
    assert notify.clean_config("webhook", {"url": "http://192.168.1.50:8080/hook"})["url"] == "http://192.168.1.50:8080/hook"
    assert notify.clean_config("ntfy", {"server": "http://10.0.0.5", "topic": "t"})["server"] == "http://10.0.0.5"

    # Blocked when CROSSFADE_BLOCK_PRIVATE_WEBHOOKS=1
    monkeypatch.setenv("CROSSFADE_BLOCK_PRIVATE_WEBHOOKS", "1")
    with pytest.raises(notify.ChannelError):
        notify.clean_config("webhook", {"url": "http://192.168.1.50:8080/hook"})
    monkeypatch.delenv("CROSSFADE_BLOCK_PRIVATE_WEBHOOKS", raising=False)

    # DNS resolution check blocks domain resolving to loopback/metadata before send
    monkeypatch.setattr(notify.socket, "getaddrinfo", lambda host, port, **kw: [(0, 0, 0, "", ("169.254.169.254", port))])
    with pytest.raises(notify.ChannelError):
        notify._send("webhook", {"url": "https://rebind.example/hook"},
                     {"event": "test", "title": "T", "message": "M", "ts": 1}, None)

    # Sanitized httpx transport errors (no internal IP/port leak)
    monkeypatch.setattr(notify.socket, "getaddrinfo", lambda host, port, **kw: [(0, 0, 0, "", ("93.184.216.34", port))])
    def _fail_connect(*a, **kw):
        raise httpx.ConnectError("Connection refused to 10.99.88.77:5432")
    monkeypatch.setattr(notify.httpx, "post", _fail_connect)
    monkeypatch.setattr(notify, "_deliver_hook", None)
    ch_wh = c.post("/api/notifications/channels", json={"kind": "webhook", "config": {"url": "https://hook.example/x"}},
                   headers=H).json()
    res = c.post(f"/api/notifications/channels/{ch_wh['id']}/test", headers=H).json()
    assert res["ok"] is False
    assert "10.99.88.77" not in res["error"] and "5432" not in res["error"]
    assert res["error"] == "Could not reach the notification server."


def test_auth_clears_return_cookie_and_revokes_impersonator_sessions():
    db = get_db()
    sfx = _sfx()
    (admin_c, admin_id), (_, user_id) = person("adm" + sfx, "Admin"), person("usr" + sfx, "User")
    db.run("UPDATE users SET is_admin=1 WHERE id=?", (admin_id,))
    db.run("UPDATE users SET password_hash=? WHERE id=?", (hash_password("AdminPass123!"), admin_id))
    db.run("UPDATE users SET password_hash=? WHERE id=?", (hash_password("UserPass123!"), user_id))
    uname = db.val("SELECT username FROM users WHERE id=?", (user_id,))
    aname = db.val("SELECT username FROM users WHERE id=?", (admin_id,))

    # Admin impersonates user -> browser gets cf_return cookie
    assert admin_c.post(f"/api/admin/users/{user_id}/impersonate", headers=H).status_code == 200
    assert admin_c.cookies.get("cf_return")

    # User logs in on the same browser -> cf_return MUST be cleared
    r = admin_c.post("/api/auth/login", json={"username": uname, "password": "UserPass123!"}, headers=H)
    assert r.status_code == 200
    assert not admin_c.cookies.get("cf_return")
    # Even if cf_session is cleared, stop impersonating cannot restore admin session
    admin_c.cookies.delete("cf_session")
    assert admin_c.post("/api/auth/impersonate/stop", headers=H).status_code == 401

    # Re-login as admin and start a fresh impersonation session in DB
    assert admin_c.post("/api/auth/login", json={"username": aname, "password": "AdminPass123!"}, headers=H).status_code == 200
    imp_hash = token_hash("impersonate_tok_" + sfx)
    db.run("""INSERT INTO sessions(token_hash,user_id,created_at,expires_at,impersonator_id)
              VALUES(?,?,?,?,?)""", (imp_hash, user_id, time.time(), time.time() + 3600, admin_id))
    # Admin changes their own password -> impersonation session started by admin is also revoked!
    r = admin_c.put("/api/auth/me/password", json={"current": "AdminPass123!", "new": "AdminPass456!"}, headers=H)
    assert r.status_code == 200
    assert db.val("SELECT 1 FROM sessions WHERE token_hash=?", (imp_hash,)) is None

    # Admin resets another admin/user's password -> sessions where they are impersonator_id are also revoked
    imp_hash2 = token_hash("impersonate_tok2_" + sfx)
    db.run("""INSERT INTO sessions(token_hash,user_id,created_at,expires_at,impersonator_id)
              VALUES(?,?,?,?,?)""", (imp_hash2, admin_id, time.time(), time.time() + 3600, user_id))
    assert admin_c.post(f"/api/admin/users/{user_id}/password", headers=H).status_code == 200
    assert db.val("SELECT 1 FROM sessions WHERE token_hash=?", (imp_hash2,)) is None


def test_backup_permissions_and_atomic_restore_and_worker_housekeeping(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "b.sqlite3")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,is_admin,created_at) VALUES('a','A','x',1,0)")
    tok_h = token_hash("keep_me")
    db.run("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,0,?)",
           (tok_h, uid, time.time() + 3600))

    # Audit #11: backup file is 0o600
    bak = db.backup("manual")
    assert bak is not None
    assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    # Audit #11: failed backup unlinks partial file
    before_files = set((tmp_path / "backups").iterdir())
    def _boom_connect(*a, **kw):
        raise RuntimeError("disk full")
    monkeypatch.setattr("crossfade.db.sqlite3.connect", _boom_connect)
    with pytest.raises(RuntimeError, match="disk full"):
        db.backup("manual")
    assert set((tmp_path / "backups").iterdir()) == before_files
    monkeypatch.undo()

    # Audit #7: restore holds write_lock during migrate() and session re-insert
    lock_held_during_migrate = []
    orig_migrate = db.migrate
    def _spy_migrate():
        # Check from a second thread that write_lock is currently held by the restoring thread
        acquired = []
        def _probe():
            got = db.write_lock.acquire(blocking=False)
            acquired.append(got)
            if got:
                db.write_lock.release()
        t = threading.Thread(target=_probe)
        t.start()
        t.join()
        lock_held_during_migrate.append(acquired[0] is False)
        return orig_migrate()
    monkeypatch.setattr(db, "migrate", _spy_migrate)
    backup.restore(db, bak, keep_session=tok_h)
    assert lock_held_during_migrate == [True]
    assert db.val("SELECT 1 FROM sessions WHERE token_hash=?", (tok_h,)) == 1

    # Audit #7: Worker._housekeeping respects self.restoring under self._lock
    w = Worker(db)
    assert w.begin_restore() is True
    w._housekeeping()
    assert w._house is None
    w.end_restore()
    assert w.restoring is False
    w.shutdown()


def test_resolve_issue_does_not_link_before_add_succeeds(monkeypatch):
    db = get_db()
    c, uid = person("res" + _sfx(), "Res")
    line = c.post("/api/lines", json={
        "name": "Resolve Test",
        "members": [{"service": "ytm", "kind": "playlist", "collection_id": "pl_res", "collection_name": "PL", "role": "both"}],
    }, headers=H).json()
    lid = line["id"]
    mid = line["members"][0]["id"]
    sid = db.run("INSERT INTO songs(title,artist,created_at) VALUES('Target','Art',?)", (time.time(),))
    other_sid = db.run("INSERT INTO songs(title,artist,created_at) VALUES('Other','Art',?)", (time.time(),))
    db.run("INSERT INTO song_refs(service,ref_id,song_id,title,artist) VALUES('ytm','yt_target',?,'Other','Art')", (other_sid,))
    iid = db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',?)",
                 (lid, mid, sid, time.time()))

    # Failing prov.add must NOT link or merge other_sid into sid
    prov = _MemProvider(YTM)
    prov.fail_add = ApiError("boom")
    monkeypatch.setattr(lines_api, "build_provider", lambda _db, _a: prov)
    r = c.post(f"/api/lines/{lid}/issues/{iid}/resolve", json={"target": "yt_target"}, headers=H)
    assert r.status_code == 502
    assert db.val("SELECT song_id FROM song_refs WHERE service='ytm' AND ref_id='yt_target'") == other_sid
    assert db.val("SELECT 1 FROM songs WHERE id=?", (other_sid,)) == 1

    # Refused add (returns failed IDs) also must NOT link or merge
    prov.fail_add = ["yt_target"]
    r = c.post(f"/api/lines/{lid}/issues/{iid}/resolve", json={"target": "yt_target"}, headers=H)
    assert r.status_code == 502
    assert db.val("SELECT song_id FROM song_refs WHERE service='ytm' AND ref_id='yt_target'") == other_sid

    # Successful add links, merges, and pins
    prov.fail_add = None
    r = c.post(f"/api/lines/{lid}/issues/{iid}/resolve", json={"target": "yt_target"}, headers=H)
    assert r.status_code == 200 and r.json()["merged"] == other_sid
    assert db.val("SELECT song_id FROM song_refs WHERE service='ytm' AND ref_id='yt_target'") == sid


def test_engine_remap_updates_moving_notes_and_unmatched(tmp_path: Path):
    db = Database(tmp_path / "remap.db")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('r','R','x',0)")
    aid = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, SPOTIFY))
    lid = db.run("INSERT INTO lines(user_id,name,color,created_at,updated_at) VALUES(?,?,?,0,0)", (uid, "Remap", "#000"))
    mid = db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,move_sorted,position)
                    VALUES(?,?,?,?,?,'both',1,0)""", (lid, aid, PLAYLIST, "p1", "Inbox"))
    sync = LineSync(db, lid, {aid: _MemProvider(SPOTIFY)})
    m = sync.members[0]
    m.add_notes[10] = "different version"
    m.remove_notes[10] = "sorted into Rock"
    sync.moving[mid] = {10}
    sync._unmatched = [{"member_id": mid, "song_id": 10, "track": {}, "candidates": []}]

    sync._remap(10, 20)
    assert 20 in sync.moving[mid] and 10 not in sync.moving[mid]
    assert m.add_notes == {20: "different version"}
    assert m.remove_notes == {20: "sorted into Rock"}
    assert sync._unmatched[0]["song_id"] == 20


def test_apple_token_api_error_returns_502(monkeypatch):
    c, _ = person("ap" + _sfx(), "Apple")
    class _FailApple:
        def __init__(self):
            self.credentials = {}
        def whoami(self):
            raise ApiError("Apple outage")
    monkeypatch.setattr(services_api, "make_provider", lambda _db, _s, _c: _FailApple())
    r = c.post("/api/services/apple/token", json={"token": "x" * 40}, headers=H)
    assert r.status_code == 502 and "Apple outage" in r.json()["detail"]


def test_identity_in_format_reraises_auth_and_rate_limited(tmp_path: Path):
    db = Database(tmp_path / "id.db")
    ident = Identity(db)
    t = Track(service=YTM, id="vid12345678", title="Song", artist="Art", video_type="MUSIC_VIDEO_TYPE_OMV")
    sid = ident.song_for(t)

    class _P:
        def __init__(self, err):
            self._err = err
        def counterpart(self, vid):
            raise self._err

    with pytest.raises(AuthError):
        ident.in_format(sid, t, _P(AuthError("expired")), "song")
    with pytest.raises(RateLimited):
        ident.in_format(sid, t, _P(RateLimited(YTM, time.time() + 60, "rate limit")), "song")
    # Plain ApiError still falls back cleanly
    out, dropped = ident.in_format(sid, t, _P(ApiError("temporary")), "song")
    assert out.id == t.id and dropped is None


def test_engine_reorder_handles_rate_limited(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "reord.db")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('o','O','x',0)")
    aid = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, SPOTIFY))
    lid = db.run("INSERT INTO lines(user_id,name,color,created_at,updated_at) VALUES(?,?,?,0,0)", (uid, "Order", "#000"))
    db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,position)
              VALUES(?,?,?,?,?,'both',0)""", (lid, aid, LIKED, "", "Liked"))
    # Out of order: older (100) is above newer (200)
    t_old = Track(service=SPOTIFY, id="s_old", title="Old", artist="A", handle={"added_at": 100.0})
    t_new = Track(service=SPOTIFY, id="s_new", title="New", artist="A", handle={"added_at": 200.0})
    prov = _MemProvider(SPOTIFY, tracks={(LIKED, ""): [t_old, t_new]})
    prov.fail_remove = RateLimited(SPOTIFY, time.time() + 120, "rate limit")

    sleeps: list[float] = []
    monkeypatch.setattr("crossfade.engine.time.sleep", lambda s: sleeps.append(s))
    res = LineSync(db, lid, {aid: prov}).reorder(apply=True)
    assert res.status == "waiting"
    assert res.summary["lost"] == 0 and res.summary["moved"] == 0
    assert prov.added == []
    assert sleeps == []

    # RateLimited during _like_again (add) returns waiting immediately without retry sleeps
    prov2 = _MemProvider(SPOTIFY, tracks={(LIKED, ""): [t_old, t_new]})
    prov2.fail_add = RateLimited(SPOTIFY, time.time() + 120, "rate limit")
    sleeps.clear()
    res2 = LineSync(db, lid, {aid: prov2}).reorder(apply=True)
    assert res2.status == "waiting"
    assert res2.summary["lost"] == 1
    assert all(s <= 2.0 for s in sleeps)  # no 2s/4s/6s retry sleeps


def test_update_line_and_approve_recheck_job_after_resolve(monkeypatch):
    sfx = _sfx()
    (owner, _), (guest, guest_id) = person("t1" + sfx, "T1"), person("t2" + sfx, "T2")
    befriend(owner, guest, "t2" + sfx)
    line = owner.post("/api/lines", json={
        "name": "TOCTOU",
        "members": [{"service": "ytm", "kind": "liked", "collection_name": "Likes", "role": "both"}],
    }, headers=H).json()
    lid = line["id"]

    # Simulate a job starting DURING _resolve_members
    w = get_worker()
    orig_resolve = lines_api._resolve_members
    def _resolve_and_start_job(*a, **kw):
        res = orig_resolve(*a, **kw)
        w.jobs[lid] = {"line_id": lid, "state": "running"}
        return res

    monkeypatch.setattr(lines_api, "_resolve_members", _resolve_and_start_job)
    try:
        r = owner.put(f"/api/lines/{lid}", json={
            "name": "Changed",
            "members": [{"service": "ytm", "kind": "liked", "collection_name": "Likes", "role": "both"}],
        }, headers=H)
        assert r.status_code == 409
        assert owner.get(f"/api/lines/{lid}").json()["name"] == "TOCTOU"
    finally:
        w.jobs.pop(lid, None)

    # Same TOCTOU check on approve_request
    owner.post(f"/api/lines/{lid}/invites", json={"user_id": guest_id}, headers=H)
    inv = next(i for i in guest.get("/api/friends").json()["invites"] if i["fade"]["name"] == "TOCTOU")
    assert guest.post(f"/api/invites/{inv['id']}/accept", json={
        "service": "apple", "kind": "liked", "collection_name": "Faves", "role": "both",
    }, headers=H).status_code == 200
    try:
        r = owner.post(f"/api/lines/{lid}/invites/{inv['id']}/approve", json={}, headers=H)
        assert r.status_code == 409
        assert len(owner.get(f"/api/lines/{lid}").json()["members"]) == 1
    finally:
        w.jobs.pop(lid, None)


def test_known_editable_uses_min_across_line_members(tmp_path: Path):
    db = Database(tmp_path / "known_ed.db")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('u','U','x',0)")
    aid = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, SPOTIFY))
    assert lines_api._known_editable(db, aid, PLAYLIST, "pl.none") is None
    l1 = db.run("INSERT INTO lines(user_id,name,color,created_at,updated_at) VALUES(?,?,?,0,0)", (uid, "L1", "#000"))
    l2 = db.run("INSERT INTO lines(user_id,name,color,created_at,updated_at) VALUES(?,?,?,0,0)", (uid, "L2", "#000"))
    # First row says editable=1, second row says editable=0 -> MIN must deterministically return False
    db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,position,editable)
              VALUES(?,?,?,?,?,'both',0,1)""", (l1, aid, PLAYLIST, "pl.mix", "Mix"))
    db.run("""INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,position,editable)
              VALUES(?,?,?,?,?,'send',0,0)""", (l2, aid, PLAYLIST, "pl.mix", "Mix"))
    assert lines_api._known_editable(db, aid, PLAYLIST, "pl.mix") is False


@pytest.mark.parametrize("url", [
    "http://127.1:8765/hook",
    "http://2130706433/hook",
    "http://0x7f000001/hook",
    "http://0177.0.0.1/hook",
    "http://0/hook",
    "http://[::ffff:127.0.0.1]/hook",
    "http://[2002:7f00:0001::]/hook",
    "http://[2001:0000:7f00:0001::]/hook",
    "http://[2001:0000:4136:e378:0000:0000:80ff:fffe]/hook",
])
def test_notify_ssrf_blocks_noncanonical_ipv4_and_ipv6_transition(url: str):
    with pytest.raises(notify.ChannelError, match="not allowed"):
        notify.clean_config("webhook", {"url": url})


def test_notify_ssrf_save_time_api_and_6to4_private(monkeypatch):
    c, _ = person("ssrf" + _sfx(), "SSRF")
    for bad in ("http://127.1:8765/hook", "http://2130706433/hook", "http://0x7f000001/hook", "http://[2002:7f00:0001::]/hook"):
        r = c.post("/api/notifications/channels", json={"kind": "webhook", "config": {"url": bad}}, headers=H)
        assert r.status_code == 400, (bad, r.status_code, r.text)
    monkeypatch.setenv("CROSSFADE_BLOCK_PRIVATE_WEBHOOKS", "1")
    with pytest.raises(notify.ChannelError, match="Private network"):
        notify.clean_config("webhook", {"url": "http://[2002:0a00:0001::]/hook"})


def test_cleanup_dedupe_and_swap_skip_readonly_sources(tmp_path: Path):
    db = Database(tmp_path / "cl_ro.db")
    uid = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('u','U','x',0)")
    aid = db.run("INSERT INTO accounts(user_id,service,credentials,created_at,updated_at) VALUES(?,?,'x',0,0)", (uid, YTM))
    src_id = db.run("""INSERT INTO catalog_sources(account_id,kind,collection_id,name,included,editable)
                       VALUES(?,?,?,?,1,0)""", (aid, PLAYLIST, "PL_RO", "Followed"))

    class _BoomProv:
        def read(self, *_a, **_kw):
            raise AssertionError("must not read read-only source for dedupe copies")
        def remove_copies(self, *_a, **_kw):
            raise AssertionError("must not modify read-only source")

    cl = Cleanup(db, uid, providers={aid: _BoomProv()})
    res = cl.dedupe(groups=[], copies=[(src_id, "ref1")])
    assert res["removed"] == 0 and res["failed"] == 1
    assert any("read-only and cannot be edited" in e for e in res["errors"])

    cl2 = Cleanup(db, uid, providers={aid: _BoomProv()})
    res2 = cl2.swap([[src_id, "ref1"]])
    assert res2["swapped"] == 0 and res2["failed"] == 1
    assert any("read-only and cannot be edited" in e for e in res2["errors"])
