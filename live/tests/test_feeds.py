"""Multi-feed collector - deterministic tests, no network.  Run:  python -m live.tests.test_feeds"""
import os
import sqlite3
import sys
import traceback

os.environ.setdefault("ARB_LOG", "live_tests")

from live import feeds  # noqa: E402


def collector():
    processed = []

    def on_first(tx, first_seen=None):
        processed.append(tx["hash"])
        return {"router": tx.get("router", False), "decoded": tx.get("router", False),
                "touching": tx.get("touch", False), "opps": tx.get("opps", 0)}

    m = feeds.MultiFeed([("a", "wss://a"), ("b", "wss://b"), ("c", "wss://c")], on_first, window_s=10, flush_s=60)
    return m, processed, {f.name: f for f in m.feeds}


def t1_dedup_and_first_seen():
    m, processed, f = collector()
    m.observe(f["b"], {"hash": "0xAA"}, 100.0)
    m.observe(f["a"], {"hash": "0xaa"}, 100.25)        # same tx, other case, later
    m.observe(f["c"], {"hash": "0xaa"}, 100.5)
    m.observe(f["a"], {"hash": "0xaa"}, 101.0)         # duplicate from the same feed
    assert processed == ["0xAA"], processed
    rec = m.records["0xaa"]
    assert rec["first"] == "b" and rec["seen"] == {"b": 100.0, "a": 100.25, "c": 100.5}, rec
    assert (f["a"].msgs, f["b"].firsts, f["a"].firsts) == (2, 1, 0)
    return "processed once; first feed b; a +250 ms, c +500 ms recorded; duplicate ignored"


def t2_masks_only_latency_and_db():
    m, processed, f = collector()
    m.observe(f["a"], {"hash": "0x1", "router": True, "touch": True, "opps": 1}, 0.0)
    m.observe(f["b"], {"hash": "0x1"}, 0.1)
    m.observe(f["a"], {"hash": "0x2"}, 0.0)                 # only a
    m.observe(f["c"], {"hash": "0x3", "router": True}, 0.0)  # only c
    m.observe(f["b"], {"hash": "0x3"}, 0.4)
    m.finalize(100.0)
    assert dict(m.masks) == {"a+b": [1, 1, 1, 1, 1], "a": [1, 0, 0, 0, 0], "b+c": [1, 1, 1, 0, 0]}, dict(m.masks)
    assert m.only == {"a": 1}, m.only
    assert [round(x) for x in m.lat["b"]] == [100, 400], m.lat
    conn = sqlite3.connect(":memory:")
    conn.executescript(feeds.SCHEMA)
    m.flush(conn, 100.0)
    rows = dict((r[0], r[1:]) for r in conn.execute("SELECT feed, msgs, firsts, only_here, lat_n, lat_p50_ms "
                                                     "FROM mempool_feed_window"))
    assert rows["b"][:4] == (2, 0, 0, 2) and rows["a"][:3] == (2, 2, 1), rows
    dex = conn.execute("SELECT hash, first_feed, feeds, touching, opps FROM mempool_dex_tx ORDER BY hash").fetchall()
    assert dex == [("0x1", "a", "a+b", 1, 1), ("0x3", "c", "b+c", 0, 0)], dex
    return "feed combinations, seen-only-here, latency vs earliest, per-feed and DEX rows written"


def t3_subset_coverage_from_masks():
    masks = {"a+b": 5, "a": 3, "b": 2, "c": 1, "a+c": 4}
    cov = lambda subset: sum(n for k, n in masks.items() if set(k.split("+")) & subset)
    assert (cov({"a"}), cov({"a", "b"}), cov({"a", "b", "c"})) == (12, 14, 15)
    return "coverage of any feed subset follows from the stored combinations: a 12, a+b 14, a+b+c 15 of 15"


def t4_hash_only_feed_gets_body_fetched():
    m, processed, f = collector()
    m.observe(f["a"], "0xbb", 1.0)                         # hash-only feed
    assert processed == [] and list(m.body_q) == [("0xbb", f["a"])] and f["a"].hashes_only == 1
    return "hash-only sighting queued for body fetch (processed once the body arrives)"


TESTS = [t1_dedup_and_first_seen, t2_masks_only_latency_and_db, t3_subset_coverage_from_masks,
         t4_hash_only_feed_gets_body_fetched]


def main():
    passed = 0
    for t in TESTS:
        try:
            detail = t()
            passed += 1
            print(f"PASS  {t.__name__:<36} {detail}")
        except Exception as e:
            print(f"FAIL  {t.__name__:<36} {e}")
            traceback.print_exc(limit=3)
    print(f"\n{passed}/{len(TESTS)} tests passed")
    return 0 if passed == len(TESTS) else 1


if __name__ == "__main__":
    sys.exit(main())
