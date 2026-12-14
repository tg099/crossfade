"""Tests for global cross-user/cross-fade song assignments, migration 28, and issue re-search."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time

os.environ.setdefault("CROSSFADE_DATA_DIR", tempfile.mkdtemp())
os.environ.setdefault("CROSSFADE_BASE_URL", "https://music.example.test")

from fastapi.testclient import TestClient  # noqa: E402

from crossfade.api.app import app  # noqa: E402
from crossfade.api.deps import SESSION_COOKIE  # noqa: E402
from crossfade.db import MIGRATIONS, Database, get_db  # noqa: E402
from crossfade.engine import LineSync  # noqa: E402
from crossfade.identity import Identity  # noqa: E402
from crossfade.models import APPLE, LIKED, SPOTIFY, YTM, ApiError, AuthError, Track  # noqa: E402
from crossfade.security import encrypt, hash_password, new_token, token_hash  # noqa: E402
from tests.test_engine import FakeProvider, env, track  # noqa: E402, F401

H = {"X-Crossfade": "1"}


def _make_person(username: str, display_name: str, services: tuple[str, ...] = ("ytm", "apple"),
                 is_admin: bool = False) -> tuple[int, TestClient]:
    db = get_db()
    now = time.time()
    uid = db.run("INSERT INTO users(username,display_name,password_hash,is_admin,created_at) VALUES(?,?,?,?,?)",
                 (username, display_name, hash_password("UserPass123!"), int(is_admin), now))
    for svc in services:
        db.run("INSERT INTO accounts(user_id,service,display_name,credentials,created_at,updated_at) "
               "VALUES(?,?,?,?,?,?)", (uid, svc, "Fake", encrypt({"x": 1}), now, now))
    tok = new_token()
    db.run("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
           (token_hash(tok), uid, now, now + 86400))
    c = TestClient(app, base_url="https://music.example.test")
    c.cookies.set(SESSION_COOKIE, tok)
    return uid, c


def _make_user_fade(db: Database, uid: int, name: str, members: list[tuple[str, str, str, str]],
                    policy: str = "exact") -> tuple[int, list[int]]:
    acc_ids = {}
    for svc, _, _, _ in members:
        if svc not in acc_ids:
            acc = db.one("SELECT id FROM accounts WHERE user_id=? AND service=?", (uid, svc))
            if acc:
                acc_ids[svc] = acc["id"]
            else:
                acc_ids[svc] = db.run(
                    "INSERT INTO accounts(user_id,service,display_name,credentials,created_at,updated_at) "
                    "VALUES(?,?,?,'enc',0,0)", (uid, svc, svc))
    lid = db.run("INSERT INTO lines(user_id,name,color,version_policy,created_at,updated_at) VALUES(?,?,'#000',?,0,0)",
                 (uid, name, policy))
    mids = []
    for i, (svc, kind, cid, role) in enumerate(members):
        mids.append(db.run(
            "INSERT INTO line_members(line_id,account_id,kind,collection_id,collection_name,role,position) "
            "VALUES(?,?,?,?,?,?,?)", (lid, acc_ids[svc], kind, cid, cid or kind, role, i)))
    return lid, mids


def test_migration_28_cleans_orphans_stale_issues_and_cache(tmp_path):
    """Upgrading from schema 27 removes orphaned pins, already-settled unmatched issues across users,
    and stale search_cache rows, while preserving valid pins, ignored issues, and unrelated issues."""
    path = tmp_path / "m28.sqlite3"
    c = sqlite3.connect(path)
    c.executescript("".join(MIGRATIONS[:27]) + "PRAGMA user_version=27;")
    c.commit()
    c.close()

    c = sqlite3.connect(path)
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("INSERT INTO users(id,username,display_name,password_hash,is_admin,created_at) VALUES(1,'alice','Alice','x',1,0)")
    c.execute("INSERT INTO users(id,username,display_name,password_hash,is_admin,created_at) VALUES(2,'bob','Bob','x',0,0)")
    c.execute("INSERT INTO users(id,username,display_name,password_hash,is_admin,created_at) VALUES(3,'carol','Carol','x',0,0)")
    for uid, aid in ((1, 10), (2, 20), (3, 30)):
        c.execute("INSERT INTO accounts(id,user_id,service,credentials,created_at,updated_at) VALUES(?,?,'apple','enc',0,0)",
                  (aid, uid))
        c.execute("INSERT INTO lines(id,user_id,name,color,created_at,updated_at) VALUES(?,?,'Fade','#000',0,0)",
                  (uid * 100, uid))
        c.execute("INSERT INTO line_members(id,line_id,account_id,kind,collection_id,collection_name,role) "
                  "VALUES(?,?,?,'liked','','Favourites','receive')", (uid * 1000, uid * 100, aid))
    c.execute("INSERT INTO songs(id,title,artist,created_at) VALUES(1,'Bohemian Rhapsody','Queen',0)")
    c.execute("INSERT INTO songs(id,title,artist,created_at) VALUES(2,'Orphan Song','Band',0)")
    c.execute("INSERT INTO songs(id,title,artist,created_at) VALUES(3,'Open Song','Artist',0)")
    c.execute("INSERT INTO song_refs(service,ref_id,song_id,title,artist) VALUES('apple','ap1',1,'Bohemian Rhapsody','Queen')")
    c.execute("INSERT INTO manual_matches(song_id,service,ref_id,user_id,created_at) VALUES(1,'apple','ap1',1,100)")
    c.execute("INSERT INTO manual_matches(song_id,service,ref_id,user_id,created_at) VALUES(2,'apple','missing',1,100)")
    c.execute("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(100,1000,1,'unmatched','{}',0)")
    c.execute("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(200,2000,1,'unmatched','{}',0)")
    c.execute("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(300,3000,1,'ignored','{}',0)")
    c.execute("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(200,2000,3,'unmatched','{}',0)")
    c.execute("INSERT INTO search_cache(service,song_id,score,created_at) VALUES('apple',1,0.5,0)")
    c.execute("INSERT INTO search_cache(service,song_id,score,created_at) VALUES('apple',3,0.5,0)")
    c.commit()
    c.close()

    db = Database(path)
    assert db.val("PRAGMA user_version") == len(MIGRATIONS)
    assert db.all("SELECT song_id, service, ref_id FROM manual_matches") == [
        {"song_id": 1, "service": "apple", "ref_id": "ap1"}
    ]
    remaining = db.all("SELECT line_id, song_id, kind FROM issues ORDER BY line_id, song_id")
    assert remaining == [
        {"line_id": 200, "song_id": 3, "kind": "unmatched"},
        {"line_id": 300, "song_id": 1, "kind": "ignored"},
    ]
    assert db.all("SELECT service, song_id FROM search_cache") == [{"service": "apple", "song_id": 3}]


def test_global_pin_applies_across_users_reverse_direction_and_separate_song_rows(env):
    """A manual match made by one user applies globally for another user, in the reverse direction,
    and even when another user has the exact same song on another service without a shared ISRC."""
    db, u1, _ = env
    u2 = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('bob','Bob','x',0)")
    u3 = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('carol','Carol','x',0)")

    y1, a1 = FakeProvider(YTM), FakeProvider(APPLE)
    y1.put(LIKED, "", "bohem")
    l1, _ = _make_user_fade(db, u1, "U1", [(YTM, LIKED, "", "send"), (APPLE, LIKED, "", "receive")], "exact")
    provs1 = {db.val("SELECT id FROM accounts WHERE user_id=? AND service=?", (u1, YTM)): y1,
              db.val("SELECT id FROM accounts WHERE user_id=? AND service=?", (u1, APPLE)): a1}
    r1 = LineSync(db, l1, provs1).run(apply=True)
    assert r1.summary["unmatched"] == 1

    y2, a2 = FakeProvider(YTM), FakeProvider(APPLE)
    y2.put(LIKED, "", "bohem")
    l2, _ = _make_user_fade(db, u2, "U2", [(YTM, LIKED, "", "send"), (APPLE, LIKED, "", "receive")], "exact")
    provs2 = {db.val("SELECT id FROM accounts WHERE user_id=? AND service=?", (u2, YTM)): y2,
              db.val("SELECT id FROM accounts WHERE user_id=? AND service=?", (u2, APPLE)): a2}
    r2 = LineSync(db, l2, provs2).run(apply=True)
    assert r2.summary["unmatched"] == 1
    assert db.val("SELECT COUNT(*) FROM issues WHERE kind='unmatched'") == 2

    ident = Identity(db)
    sid = db.val("SELECT song_id FROM song_refs WHERE service=? AND ref_id='ytm_bohem'", (YTM,))
    ident.pin(sid, track(APPLE, "bohem"), u1)
    assert ident.last_cleared_count == 2
    assert ident.last_cleared_users == {u1, u2}
    assert db.val("SELECT COUNT(*) FROM issues WHERE kind='unmatched'") == 0

    r2b = LineSync(db, l2, provs2).run(apply=True)
    assert r2b.status == "ok" and a2.keys() == ["bohem"] and r2b.summary["unmatched"] == 0

    # Reverse direction: Apple -> YTM under exact policy
    a3, y3 = FakeProvider(APPLE), FakeProvider(YTM)
    a3.put(LIKED, "", "bohem")
    l3, _ = _make_user_fade(db, u3, "U3 rev", [(APPLE, LIKED, "", "send"), (YTM, LIKED, "", "receive")], "exact")
    provs3 = {db.val("SELECT id FROM accounts WHERE user_id=? AND service=?", (u3, APPLE)): a3,
              db.val("SELECT id FROM accounts WHERE user_id=? AND service=?", (u3, YTM)): y3}
    r3 = LineSync(db, l3, provs3).run(apply=True)
    assert r3.status == "ok" and y3.keys() == ["bohem"] and r3.summary["unmatched"] == 0

    # Separate song_id (Spotify song without shared ISRC matching the YTM remaster) reuses global pin
    sp_remaster = Track(SPOTIFY, "sp_bohem_rem", "Bohemian Rhapsody (Remastered 2011)", "Queen", "A Night at the Opera", 355)
    sp_live = Track(SPOTIFY, "sp_bohem_live", "Bohemian Rhapsody (Live at Wembley)", "Queen", "Live", 300)
    sid_sp = ident.song_for(sp_remaster)
    sid_live = ident.song_for(sp_live)
    assert sid_sp != sid and sid_live != sid
    m_twin = ident.find(sid_sp, APPLE, a3, source=sp_remaster)
    assert m_twin.accepted("exact") and m_twin.track.id == "apple_bohem"
    m_live = ident.find(sid_live, APPLE, a3, source=sp_live)
    assert not m_live.accepted("exact")


def test_merge_keeps_newer_manual_match(env):
    """When two songs with manual matches on the same service merge, the newer choice wins."""
    db, u1, _ = env
    ident = Identity(db)
    keep = ident.song_for(Track(YTM, "m1", "Track X", "Artist", duration=200))
    drop = ident.song_for(Track(SPOTIFY, "m2", "Track X", "Artist", duration=200))
    ident.pin(keep, Track(APPLE, "ap_old", "Track X (Old)", "Artist", duration=200), u1)
    db.run("UPDATE manual_matches SET created_at=100 WHERE song_id=?", (keep,))
    ident.pin(drop, Track(APPLE, "ap_new", "Track X (New)", "Artist", duration=200), u1)
    db.run("UPDATE manual_matches SET created_at=200 WHERE song_id=?", (drop,))
    ident.merge(keep, drop)
    assert ident.pinned(keep, APPLE).id == "ap_new"


def test_api_global_matches_permissions_privacy_and_cross_user_resolve(monkeypatch):
    """All users see and manage global assignments; `by` respects friendship/admin privacy;
    resolving an issue clears other users' open issues and notifies them via SSE."""
    from crossfade.api import lines as lines_api
    from crossfade.api import matches as matches_api

    db = get_db()
    tag = str(int(time.time() * 1000) % 100000)
    admin_uid, admin = _make_person(f"adm_gm_{tag}", "Admin Global", is_admin=True)
    bob_uid, bob = _make_person(f"bob_gm_{tag}", "Bob Global")
    carol_uid, carol = _make_person(f"carol_gm_{tag}", "Carol Global", services=("ytm",))

    class FakeApple:
        service = "apple"

        @staticmethod
        def parse_link(text):
            return text.rsplit("/", 1)[-1] or None

        def track(self, tid):
            if "alt" in tid:
                return Track("apple", tid, "Bohemian Rhapsody (Single)", "Queen", duration=355)
            return Track("apple", tid, "Bohemian Rhapsody", "Queen", duration=355)

        def search(self, q, limit=10):
            return [self.track("gm_orig"), self.track("gm_alt")]

        def by_isrc(self, isrc):
            return []

        def add(self, kind, cid, tracks):
            return []

    monkeypatch.setattr(matches_api, "build_provider", lambda db, acc: FakeApple())
    monkeypatch.setattr(lines_api, "build_provider", lambda db, acc: FakeApple())

    notified: list[tuple[set[int], str]] = []
    monkeypatch.setattr(lines_api, "notify", lambda uids, what="friends": notified.append((set(uids), what)))
    monkeypatch.setattr(matches_api, "notify", lambda uids, what="friends": notified.append((set(uids), what)))

    r_a = admin.post("/api/lines", json={"name": "Admin Fade", "members": [
        {"service": "ytm", "kind": "liked", "collection_name": "Likes"},
        {"service": "apple", "kind": "liked", "collection_name": "Favourites"}]}, headers=H)
    lid_a, apple_ma = r_a.json()["id"], r_a.json()["members"][1]["id"]
    r_b = bob.post("/api/lines", json={"name": "Bob Fade", "members": [
        {"service": "ytm", "kind": "liked", "collection_name": "Likes"},
        {"service": "apple", "kind": "liked", "collection_name": "Favourites"}]}, headers=H)
    lid_b, apple_mb = r_b.json()["id"], r_b.json()["members"][1]["id"]

    ident = Identity(db)
    sid = ident.song_for(Track("ytm", f"gm_y1_{tag}", "Bohemian Rhapsody (Remastered 2011)", "Queen", duration=356))
    db.run("INSERT INTO line_items(line_id,song_id,added_at) VALUES(?,?,0)", (lid_a, sid))
    db.run("INSERT INTO line_items(line_id,song_id,added_at) VALUES(?,?,0)", (lid_b, sid))
    iid_a = db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',0)",
                   (lid_a, apple_ma, sid))
    db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',0)",
           (lid_b, apple_mb, sid))

    res = admin.post(f"/api/lines/{lid_a}/issues/{iid_a}/resolve", json={"target": "gm_orig"}, headers=H)
    assert res.status_code == 200, res.text
    assert res.json()["cleared"] == 2
    assert bob.get(f"/api/lines/{lid_b}/issues").json() == []
    assert any(bob_uid in uids and what == "fades" for uids, what in notified)

    # Bob sees Admin's global match: mine=False, fades=1, can_edit=True, by=None (not friends yet)
    m_bob = next(m for m in bob.get("/api/matches").json() if m["song_id"] == sid)
    assert m_bob["mine"] is False and m_bob["by"] is None and m_bob["fades"] == 1 and m_bob["can_edit"] is True

    # Once Bob & Admin are friends, Bob sees Admin's display name in `by`
    db.run("INSERT INTO friendships(requester_id,addressee_id,status,created_at) VALUES(?,?,'accepted',0)",
           (admin_uid, bob_uid))
    m_bob2 = next(m for m in bob.get("/api/matches").json() if m["song_id"] == sid)
    assert m_bob2["by"] == "Admin Global"

    # Carol (no Apple connected) sees global match with fades=0; candidates/PUT give 400; DELETE works
    m_carol = next(m for m in carol.get("/api/matches").json() if m["song_id"] == sid)
    assert m_carol["fades"] == 0 and m_carol["mine"] is False and m_carol["by"] is None
    assert carol.post(f"/api/matches/{sid}/apple/candidates", headers=H).status_code == 400
    assert carol.put(f"/api/matches/{sid}/apple", json={"target": "gm_alt"}, headers=H).status_code == 400

    # Bob searches candidates and updates Admin's global match
    cands = bob.post(f"/api/matches/{sid}/apple/candidates", headers=H).json()
    assert [c["id"] for c in cands] == ["gm_alt"]
    upd = bob.put(f"/api/matches/{sid}/apple", json={"target": "gm_alt"}, headers=H)
    assert upd.status_code == 200
    assert upd.json()["track"]["id"] == "gm_alt" and upd.json()["mine"] is True and upd.json()["by"] == "Bob Global"
    # Admin (is_admin=True) sees Bob's name even without friendship check
    m_admin = next(m for m in admin.get("/api/matches").json() if m["song_id"] == sid)
    assert m_admin["mine"] is False and m_admin["by"] == "Bob Global"

    # Reverse-direction version audit & song_detail do not flag manually pinned pair as mismatch
    db.run("INSERT OR REPLACE INTO member_items(member_id,song_id,ref_id,confirmed) VALUES(?,?,?,1)",
           (r_b.json()["members"][0]["id"], sid, f"gm_y1_{tag}"))
    db.run("INSERT OR REPLACE INTO member_items(member_id,song_id,ref_id,confirmed) VALUES(?,?,?,1)",
           (apple_mb, sid, "gm_alt"))
    assert bob.get(f"/api/lines/{lid_b}/versions").json() == []

    # Carol can delete the global match even without Apple connected
    assert carol.delete(f"/api/matches/{sid}/apple", headers=H).status_code == 200
    assert ident.pinned(sid, "apple") is None

    assert admin.delete(f"/api/lines/{lid_a}", headers=H).status_code == 200
    assert bob.delete(f"/api/lines/{lid_b}", headers=H).status_code == 200


def test_research_issue_rescans_live_propagates_siblings_and_detects_global_pin(monkeypatch):
    """Re-searching an open issue bypasses cache and inexact existing song_refs, updates sibling
    open issues globally, and reports global pins immediately."""
    from crossfade.api import lines as lines_api

    db = get_db()
    tag = str(int(time.time() * 1000) % 100000)
    _, alice = _make_person(f"alice_rs_{tag}", "Alice Rescan")
    bob_uid, bob = _make_person(f"bob_rs_{tag}", "Bob Rescan")

    calls = {"n": 0, "mode": "exact"}

    title_base = f"Rescan Anthem {tag}"

    class FakeApple:
        service = "apple"

        def search(self, q, limit=10):
            calls["n"] += 1
            if calls["mode"] == "auth_err":
                raise AuthError("Apple Music sign-in expired.")
            if calls["mode"] == "api_err":
                raise ApiError("Apple Music is unreachable.")
            if calls["mode"] == "inexact":
                return [Track("apple", f"rs_live_{tag}", f"{title_base} (Live)", "Queen", duration=355)]
            return [Track("apple", f"rs_exact_{tag}", f"{title_base} (Remastered 2011)", "Queen", duration=356),
                    Track("apple", f"rs_live_{tag}", f"{title_base} (Live)", "Queen", duration=355)]

        def by_isrc(self, isrc):
            return []

    monkeypatch.setattr(lines_api, "build_provider", lambda db, acc: FakeApple())

    r_a = alice.post("/api/lines", json={"name": "Rescan A", "version_policy": "exact", "members": [
        {"service": "ytm", "kind": "liked", "collection_name": "Likes"},
        {"service": "apple", "kind": "liked", "collection_name": "Favourites"}]}, headers=H)
    lid_a, ma = r_a.json()["id"], r_a.json()["members"][1]["id"]
    r_b = bob.post("/api/lines", json={"name": "Rescan B", "version_policy": "exact", "members": [
        {"service": "ytm", "kind": "liked", "collection_name": "Likes"},
        {"service": "apple", "kind": "liked", "collection_name": "Favourites"}]}, headers=H)
    lid_b, mb = r_b.json()["id"], r_b.json()["members"][1]["id"]

    ident = Identity(db)
    src = Track("ytm", f"rs_y1_{tag}", f"{title_base} (Remastered 2011)", "Queen", duration=356)
    sid = ident.song_for(src)
    # Pre-existing INEXACT ref on Apple + stale empty search_cache
    ident.link(sid, Track("apple", f"rs_old_live_{tag}", f"{title_base} (Live)", "Queen", duration=355))
    db.run("INSERT INTO search_cache(service,song_id,best_ref,score,candidates,created_at,exact,notes) "
           "VALUES('apple',?,NULL,0,'[]',?,0,'[]')", (sid, time.time()))
    db.run("INSERT INTO line_items(line_id,song_id,added_at) VALUES(?,?,0)", (lid_a, sid))
    db.run("INSERT INTO line_items(line_id,song_id,added_at) VALUES(?,?,0)", (lid_b, sid))
    init_data = json.dumps({"track": src.to_dict(), "candidates": [], "reason": "old reason"})
    iid_a = db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched',?,0)",
                   (lid_a, ma, sid, init_data))
    iid_b = db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched',?,0)",
                   (lid_b, mb, sid, init_data))

    # 1. Re-search bypasses both search_cache and inexact existing ref, calling provider live
    r = alice.post(f"/api/lines/{lid_a}/issues/{iid_a}/search", headers=H)
    assert r.status_code == 200, r.text
    body = r.json()
    assert calls["n"] >= 1
    assert body["confident"] is True and body["pinned"] is False and body["reason"] is None
    assert body["candidates"][0]["id"] == f"rs_exact_{tag}"

    for iid in (iid_a, iid_b):
        saved = json.loads(db.val("SELECT data FROM issues WHERE id=?", (iid,)))
        assert saved["candidates"][0]["id"] == f"rs_exact_{tag}" and saved["reason"] is None

    # 2. Inexact result sets confident=False
    calls["mode"] = "inexact"
    r2 = alice.post(f"/api/lines/{lid_a}/issues/{iid_a}/search", headers=H)
    assert r2.status_code == 200
    assert r2.json()["confident"] is False and r2.json()["pinned"] is False

    # 3. Error mapping: AuthError -> 400, ApiError -> 502
    calls["mode"] = "auth_err"
    assert alice.post(f"/api/lines/{lid_a}/issues/{iid_a}/search", headers=H).status_code == 400
    calls["mode"] = "api_err"
    assert alice.post(f"/api/lines/{lid_a}/issues/{iid_a}/search", headers=H).status_code == 502

    # 4. Global pin on a twin song_id (e.g. Spotify without ISRC) is detected immediately without search
    calls["mode"] = "exact"
    calls_before = calls["n"]
    sid_twin = ident.song_for(Track("spotify", f"rs_sp_twin_{tag}", f"{title_base} (Remastered 2011)",
                                    "Queen", duration=356))
    ident.pin(sid_twin, Track("apple", f"rs_pinned_{tag}", title_base, "Queen", duration=355), bob_uid)
    r3 = alice.post(f"/api/lines/{lid_a}/issues/{iid_a}/search", headers=H)
    assert r3.status_code == 200
    b3 = r3.json()
    assert b3["pinned"] is True and b3["confident"] is True and b3["reason"] is None
    assert b3["candidates"][0]["id"] == f"rs_pinned_{tag}" and b3["candidates"][0]["fits"] is True
    assert calls["n"] == calls_before

    assert alice.delete(f"/api/lines/{lid_a}", headers=H).status_code == 200
    assert bob.delete(f"/api/lines/{lid_b}", headers=H).status_code == 200
    ident.unpin(sid_twin, "apple")


def test_live_research_runs_fallback_search_and_raises_on_api_error_despite_existing_ref(env):
    """use_cache=False does not let an existing high-scoring inexact ref short-circuit search_alt
    or suppress ApiError when raise_on_error=True."""
    import pytest

    db, _, _ = env
    ident = Identity(db)
    src = Track(YTM, "fb_y1", "Fallback Track (Remastered 2011)", "Queen", duration=220)
    sid = ident.song_for(src)
    # Existing inexact ref with high score (>= ACCEPT): Original vs Remastered 2011
    existing_inexact = Track(APPLE, "fb_orig", "Fallback Track", "Queen", duration=220)
    ident.link(sid, existing_inexact)

    alt_calls = {"n": 0}
    exact_cand = Track(APPLE, "fb_exact", "Fallback Track (Remastered 2011)", "Queen", duration=220)

    class AltOnlyApple:
        service = APPLE

        def search(self, q, limit=10):
            return []

        def by_isrc(self, isrc):
            return []

        def search_alt(self, q, limit=10):
            alt_calls["n"] += 1
            return [exact_cand]

    m = ident.find(sid, APPLE, AltOnlyApple(), use_cache=False, source=src)
    assert alt_calls["n"] >= 1
    assert m.exact and m.track.id == "fb_exact"
    assert {c["id"] for c in m.candidates} >= {"fb_exact", "fb_orig"}

    # Even when an exact ref already exists in song_refs, total live ApiError raises with raise_on_error=True
    ident.link(sid, exact_cand)

    class FailingApple:
        service = APPLE

        def search(self, q, limit=10):
            raise ApiError("Apple Music unavailable")

        def by_isrc(self, isrc):
            raise ApiError("Apple Music unavailable")

    with pytest.raises(ApiError, match="unavailable"):
        ident.find(sid, APPLE, FailingApple(), use_cache=False, source=src, raise_on_error=True)


def test_merge_clears_stale_unmatched_issues_covered_by_manual_matches(env):
    """Merging two songs removes open unmatched issues on keep (and moved from drop) that are now
    covered by a manual_matches row on keep, while keeping ignored issues and other services' issues."""
    db, u1, _ = env
    u2 = db.run("INSERT INTO users(username,display_name,password_hash,created_at) VALUES('mrg_u2','U2','x',0)")
    l1, mids1 = _make_user_fade(db, u1, "M1", [(YTM, LIKED, "", "send"), (APPLE, LIKED, "", "receive"),
                                               (SPOTIFY, LIKED, "", "receive")])
    l2, mids2 = _make_user_fade(db, u2, "M2", [(YTM, LIKED, "", "send"), (APPLE, LIKED, "", "receive")])

    ident = Identity(db)
    keep = ident.song_for(Track(YTM, "mrg_y1", "Merge Song", "Artist", duration=200))
    drop = ident.song_for(Track(SPOTIFY, "mrg_s1", "Merge Song", "Artist", duration=200))
    ident.pin(drop, Track(APPLE, "mrg_ap1", "Merge Song", "Artist", duration=200), u2)

    # Open unmatched issues on keep (apple + spotify) and ignored on apple in l2
    db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',0)",
           (l1, mids1[1], keep))
    db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',0)",
           (l1, mids1[2], keep))
    db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'ignored','{}',0)",
           (l2, mids2[1], keep))
    # Also an unmatched issue on drop (apple)
    db.run("INSERT INTO issues(line_id,member_id,song_id,kind,data,created_at) VALUES(?,?,?,'unmatched','{}',0)",
           (l2, mids2[1], drop))

    ident.merge(keep, drop)

    assert ident.pinned(keep, APPLE).id == "mrg_ap1"
    remaining = db.all("SELECT line_id, member_id, song_id, kind FROM issues ORDER BY line_id, member_id")
    assert remaining == [
        {"line_id": l1, "member_id": mids1[2], "song_id": keep, "kind": "unmatched"},  # spotify still open
        {"line_id": l2, "member_id": mids2[1], "song_id": keep, "kind": "ignored"},    # ignored preserved
    ]


def test_global_pin_ignores_stale_non_origin_refs(env):
    """A leftover inexact ref (e.g. a Live version kept in song_refs after swapping/unpinning) on a
    pinned song must not cause a different Live song to falsely reuse that song's Original pin."""
    from crossfade.models import DEEZER

    db, u1, _ = env
    ident = Identity(db)
    orig_ytm = Track(YTM, "sg_y1", "Stale Guard Song", "Queen", duration=210)
    other_sid = ident.song_for(orig_ytm)
    # Stale inexact Live ref left behind on spotify (e.g. kept by _release())
    stale_live = Track(SPOTIFY, "sg_sp_live", "Stale Guard Song (Live)", "Queen", duration=240, isrc="GBLIVE000001")
    ident.link(other_sid, stale_live)
    # Global manual pin on Apple is for the Original version
    ap_orig = Track(APPLE, "sg_ap_orig", "Stale Guard Song", "Queen", duration=210)
    ident.pin(other_sid, ap_orig, u1)

    # A separate Live song on Deezer must NOT match other_sid via stale_live
    dz_live = Track(DEEZER, "sg_dz_live", "Stale Guard Song (Live)", "Queen", duration=240)
    sid_live = ident.song_for(dz_live)
    assert ident._global_pin_for(sid_live, APPLE, dz_live) is None

    # A separate Original song on Deezer MUST still reuse other_sid's Original pin
    dz_orig = Track(DEEZER, "sg_dz_orig", "Stale Guard Song", "Queen", duration=210)
    sid_orig = ident.song_for(dz_orig)
    reused = ident._global_pin_for(sid_orig, APPLE, dz_orig)
    assert reused is not None and reused.id == "sg_ap_orig"
