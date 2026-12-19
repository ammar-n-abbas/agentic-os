import json
import time

import pytest

from agentic_os.memory import Memory, MemoryNotFound, MemoryProtected, age_factor

MAN = [{"key": "aos:files", "note": "linkedin files manual", "pinned": False, "by": "agentic-os",
        "builtin": True, "topics": "linkedin files"}]


def mem(tmp_path, builtin=None):
    return Memory(tmp_path / "m.jsonl", builtin=builtin)


def test_supersede_by_normalised_key(tmp_path):
    m = mem(tmp_path)
    m.write("LinkedIn  tool", "old fact about posting", "a")
    m.write("linkedin tool", "new fact about posting", "b")
    assert [e["note"] for e in m.search("posting")] == ["new fact about posting"]
    assert [e["note"] for e in m.recall("posting linkedin tool")] == ["new fact about posting"]
    assert len(m.history("LINKEDIN TOOL")) == 2
    assert len((tmp_path / "m.jsonl").read_text().splitlines()) == 2


def test_protection(tmp_path):
    m = mem(tmp_path, MAN)
    m.write("pref", "likes tea", "u", pinned=True)
    with pytest.raises(MemoryProtected, match="pinned by the user"):
        m.write(" PREF ", "likes coffee", "agent")
    with pytest.raises(MemoryProtected):
        m.write("aos:files", "x", "agent")
    with pytest.raises(MemoryProtected):
        m.write("aos:files", "x", "u", by_user=True)
    m.write("pref", "likes coffee", "u", pinned=True, by_user=True)
    assert m.search("coffee")[0]["note"] == "likes coffee"


def test_forget_and_undo_exact(tmp_path):
    m = mem(tmp_path)
    m.write("stale", "network blocked", "a")
    before = m.entries()
    r = m.forget("Stale", "contradicted", pid="p1")
    assert r["note"] == "network blocked" and r["reason"] == "contradicted"
    assert m.search("network") == [] and m.recall("network blocked") == []
    assert len(m.retired()) == 1
    assert m.undo_forget("stale") == before[0]
    assert m.entries() == before
    with pytest.raises(MemoryNotFound):
        m.undo_forget("stale")


def test_forget_refusals(tmp_path):
    m = mem(tmp_path, MAN)
    m.write("pinned one", "keep", "u", pinned=True)
    m.write("linkedin tool", "x", "a")
    with pytest.raises(MemoryProtected):
        m.forget("aos:files", by="user")
    with pytest.raises(MemoryProtected):
        m.forget("pinned one")
    m.forget("pinned one", by="user")
    with pytest.raises(MemoryNotFound, match="linkedin tool"):
        m.forget("linkedin tol")


def test_undo_blocked_when_live_again(tmp_path):
    m = mem(tmp_path)
    m.write("k", "one", "a")
    m.forget("k")
    m.write("k", "two", "a")
    with pytest.raises(MemoryNotFound):
        m.undo_forget("k")
    assert [e["note"] for e in m.entries()] == ["two"]


def test_legacy_file_and_backup(tmp_path):
    p = tmp_path / "m.jsonl"
    legacy = [{"key": "a", "note": "alpha old", "by": "x"}, {"note": "keyless one"},
              {"note": "keyless two", "key": ""}, {"key": "a", "note": "alpha new", "pinned": False,
                                                    "ts": 5}]
    raw = "\n".join(json.dumps(e) for e in legacy) + "\nnot json\n"
    p.write_text(raw)
    m = Memory(p)
    assert [e["note"] for e in m.entries()] == ["keyless one", "keyless two", "alpha new"]
    assert p.read_text() == raw  # reading never modifies
    assert not list(tmp_path.glob("m.jsonl.bak-*"))
    m.write("b", "beta", "x")
    baks = list(tmp_path.glob("m.jsonl.bak-*"))
    assert len(baks) == 1 and baks[0].read_text() == raw
    m.write("c", "gamma", "x")
    assert len(list(tmp_path.glob("m.jsonl.bak-*"))) == 1


def test_decay(tmp_path):
    assert age_factor(None) == 1.0
    now = time.time()
    assert age_factor(now, now) == 1.0
    assert abs(age_factor(now - 180 * 86400, now) - 0.5) < 1e-9
    assert age_factor(now - 2000 * 86400, now) == 0.5
    m = mem(tmp_path)
    old = int(now - 360 * 86400)
    for k, n, pin in [("old", "zebra stripes", False), ("oldpin", "zebra stripes", True)]:
        with m.path.open("a") as f:
            f.write(json.dumps({"key": k, "note": n, "pinned": pin, "ts": old}) + "\n")
    m.write("new", "zebra stripes", "a")
    keys = [e["key"] for e in m.search("zebra stripes")]
    assert keys[-1] == "old" and keys.index("new") < keys.index("old")


def test_manual_ranked_first(tmp_path):
    m = mem(tmp_path, MAN)
    m.write("my linkedin files", "linkedin linkedin files files linkedin files", "a")
    assert m.search("linkedin files")[0]["key"] == "aos:files"


def test_stats(tmp_path):
    m = mem(tmp_path, MAN)
    m.write("a", "one", "x")
    m.write("a", "two", "x")
    m.write("b", "three", "x", pinned=True)
    m.write("c", "four", "x")
    m.forget("c")
    s = m.stats()
    assert s["live"] == 2 and s["retired"] == 1 and s["superseded"] == 1
    assert s["keys"] == ["a", "b"] and s["pinned"] == ["b"]


def _legacy(tmp_path, lines, raw_tail=""):
    p = tmp_path / "m.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in lines) + "\n" + raw_tail)
    return Memory(p)


def test_legacy_pin_carried_forward(tmp_path):
    m = _legacy(tmp_path, [{"key": "Pref", "note": "old", "pinned": True, "ts": 1},
                           {"key": "pref", "note": "new", "pinned": False, "ts": 2}])
    live = m.entries()
    assert len(live) == 1 and live[0]["note"] == "new" and live[0]["pinned"] is True
    assert m.pinned()[0]["note"] == "new"
    with pytest.raises(MemoryProtected):
        m.write("pref", "agent edit", "a")
    with pytest.raises(MemoryProtected):
        m.forget("pref")
    assert m.stats()["pinned"] == ["pref"]


def test_user_write_keeps_pin_unless_explicit_unpin(tmp_path):
    m = mem(tmp_path)
    m.write("k", "one", "u", pinned=True)
    m.write("k", "two", "u", by_user=True)
    assert m.entries()[0]["pinned"] is True
    with pytest.raises(MemoryProtected):
        m.write("k", "three", "agent")
    m.write("k", "four", "u", pinned=False, by_user=True)
    assert m.entries()[0]["pinned"] is False
    m.write("k", "five", "agent")  # now unprotected
    assert m.entries()[0]["note"] == "five" and not m.entries()[0]["pinned"]


@pytest.mark.parametrize("k", ["AOS:foo", " Aos:foo ", "aos:  foo", "\taos:foo\n"])
def test_aos_keys_normalised(tmp_path, k):
    m = mem(tmp_path)
    with pytest.raises(MemoryProtected, match="read-only for everyone"):
        m.write(k, "x", "agent")
    with pytest.raises(MemoryProtected):
        m.forget(k)
    with pytest.raises(MemoryProtected):
        m.write(k, "x", "u", by_user=True)


@pytest.mark.parametrize("k", ["MY  Pref", "  my pref ", "my\tpref"])
def test_pinned_key_variants_refused(tmp_path, k):
    m = mem(tmp_path)
    m.write("my pref", "v", "u", pinned=True)
    with pytest.raises(MemoryProtected):
        m.write(k, "x", "agent")
    with pytest.raises(MemoryProtected):
        m.forget(k)


def test_corrupt_and_truncated_lines_skipped(tmp_path):
    m = _legacy(tmp_path, [{"key": "a", "note": "alpha"}, {"key": "b", "note": "beta"}],
                raw_tail='garbage\n[1,2]\n{"key": "c", "note": "half writ')
    assert [e["note"] for e in m.entries()] == ["alpha", "beta"]
    assert m.search("beta")[0]["key"] == "b"


def test_backup_once_across_instances(tmp_path):
    m1 = _legacy(tmp_path, [{"key": "a", "note": "alpha"}])
    raw = m1.path.read_text()
    m1.write("b", "beta", "x")
    m2 = Memory(m1.path)
    m2.write("c", "gamma", "x")
    m2.forget("c")
    baks = list(tmp_path.glob("m.jsonl.bak-*"))
    assert len(baks) == 1 and baks[0].read_text() == raw
