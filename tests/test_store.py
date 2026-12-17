from __future__ import annotations

import fcntl
import json
import os

import pytest

from prov import registry
from prov.store import GENESIS, Store, entry_hash
from prov.verify import verify


def test_append_chains_entries(store):
    a = store.append("evidence", {"summary": "a"})
    b = store.append("evidence", {"summary": "b"})
    assert a["prev"] == GENESIS
    assert b["prev"] == a["hash"]
    assert entry_hash(b) == b["hash"]
    assert [e["id"] for e in store.entries()] == [a["id"], b["id"]]
    assert store.head() == b["hash"]
    assert verify(store).ok


def test_unknown_type_is_refused(store):
    with pytest.raises(ValueError):
        store.append("nonsense", {})


def test_growth_types_round_trip(store):
    store.append("loop_iteration", {"iteration": 1, "kept": True})
    store.append("review", {"verdict": "pass"})
    assert [e["type"] for e in store.entries()] == ["loop_iteration", "review"]


def test_head_recovers_when_stale(store):
    a = store.append("evidence", {"n": 1})
    (store.root / "HEAD").write_text("deadbeef\tnope.jsonl\t1\n")
    b = store.append("evidence", {"n": 2})
    assert b["prev"] == a["hash"]
    assert verify(store).ok


def test_edit_is_detected(store):
    store.append("evidence", {"summary": "original"})
    store.append("evidence", {"summary": "second"})
    path = store._log_files()[0]
    path.write_text(path.read_text().replace("original", "tampered"))
    rep = verify(store)
    assert not rep.ok
    assert any("modified" in p for p in rep.problems)


def test_deleted_line_is_detected(store):
    for i in range(3):
        store.append("evidence", {"n": i})
    path = store._log_files()[0]
    lines = path.read_text().splitlines(keepends=True)
    path.write_text(lines[0] + lines[2])
    rep = verify(store)
    assert any("chain broken" in p for p in rep.problems)


def test_object_tamper_is_detected(store):
    digest = store.put_object(b"payload bytes")
    store.append("prompt", {"payload": digest})
    assert verify(store).ok
    p = store.objects_dir / digest[:2] / digest[2:]
    import zlib

    p.write_bytes(zlib.compress(b"other bytes"))
    rep = verify(store)
    assert any("object" in x and "modified" in x for x in rep.problems)


def test_locked_store_spools_then_drains(store):
    fd = os.open(store.root / "store.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        e = store.append("evidence", {"n": 1}, lock_timeout=0.05)
        assert e.get("spooled")
        assert list(store.entries()) == []
    finally:
        os.close(fd)
    later = store.append("evidence", {"n": 2})
    got = list(store.entries())
    assert [x["body"]["n"] for x in got] == [1, 2]
    assert later["prev"] == got[0]["hash"]
    assert verify(store).ok


def test_supersede_and_find(store):
    a = store.append("evidence", {"summary": "typo"})
    b = store.append("evidence", {"summary": "fixed"}, supersedes=a["id"])
    assert [e["id"] for e in store.effective({"evidence"})] == [b["id"]]
    assert len(list(store.entries())) == 2  # the old entry is still there
    assert store.find(a["id"][-8:])["id"] == a["id"]


def test_registry_longest_match(store, tmp_path):
    outer = tmp_path / "code"
    inner = outer / "sub"
    inner.mkdir(parents=True)
    registry.register(store, "outer", str(outer))
    registry.register(store, "inner", str(inner))
    assert registry.find(store, inner / "x")[0] == "inner"
    assert registry.find(store, outer)[0] == "outer"
    assert registry.find(store, tmp_path) is None
    assert json.dumps(registry.load(store))  # plain dict


def test_default_home_respects_env(tmp_path, monkeypatch):
    monkeypatch.delenv("PROV_HOME")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert Store().root == tmp_path / "xdg" / "prov"
