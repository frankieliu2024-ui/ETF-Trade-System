import json
import tempfile
import unittest
from pathlib import Path

from scripts.pulse_history import append_pulse_history, read_pulse_projection


class BoundedPulseProjectionContractTest(unittest.TestCase):
    def test_append_writes_small_latest_projection_and_reader_prefers_it(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            result = append_pulse_history(
                root,
                kind="HYPERLIQUID",
                payload={
                    "market_date": "2026-11-08",
                    "generated_at_beijing": "2026-11-08T08:05:00+08:00",
                    "observations": [{"asset": {"name": "XBI"}, "quality_status": "READY"}],
                },
                path="data/state/overseas_context.json#hyperliquid",
                identity="hl-test-1",
            )
            latest_path = root / "data" / "state" / "hyperliquid_pulse_latest.json"
            history_path = root / "data" / "state" / "hyperliquid_pulse_index.json"
            self.assertEqual(result["status"], "UPDATED")
            self.assertTrue(latest_path.exists())
            self.assertTrue(history_path.exists())
            latest = json.loads(latest_path.read_text(encoding="utf-8"))
            self.assertNotIn("days", latest)
            self.assertEqual(read_pulse_projection(root, "HYPERLIQUID")["latest"]["identity"], "hl-test-1")

    def test_reader_falls_back_to_legacy_history_only_when_projection_is_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "data" / "state"
            state.mkdir(parents=True)
            (state / "discovery_pulse_index.json").write_text(
                json.dumps({"latest": {"identity": "legacy-1"}}), encoding="utf-8"
            )
            self.assertEqual(read_pulse_projection(root, "DISCOVERY")["latest"]["identity"], "legacy-1")


if __name__ == "__main__":
    unittest.main()


class DiscoveryRebaseContractTest(unittest.TestCase):
    def test_reapply_against_latest_main_preserves_concurrent_node_and_retention(self):
        import hashlib
        from scripts.pulse_history import reapply_discovery_pulse_after_rebase
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "data/state"
            state.mkdir(parents=True)
            for minute in range(30):
                time = f"2026-12-30T09:{minute:02d}:00+08:00"
                snap = {"market_date": "2026-12-30", "captured_at_beijing": time}
                digest = hashlib.sha256(json.dumps(snap, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                (root / "snapshot.json").write_text(json.dumps(snap))
                current = {"market_date": "2026-12-30", "latest_valid_node": "live", "latest_snapshot": "snapshot.json"}
                (state / "CURRENT.json").write_text(json.dumps(current))
                artifact = {**current, "source_snapshot_identity": digest,
                            "generation_identity": f"DISCOVERY:2026-12-30:live:{digest}",
                            "generated_at_beijing": time, "status": "READY",
                            "discovery": {"candidate_count": 1, "candidates": [{"code": "511270"}]}}
                (state / "formal_discovery_current.json").write_text(json.dumps(artifact))
                reapply_discovery_pulse_after_rebase(root)
            reapply_discovery_pulse_after_rebase(root)
            index = json.loads((state / "discovery_pulse_index.json").read_text())
            records = index["days"]["2026-12-30"]
            self.assertEqual(len(records), 30)
            self.assertEqual(len({r["identity"] for r in records}), 30)
            self.assertEqual(sum("candidates" in r for r in records), 24)
            self.assertEqual(index["latest"]["identity"], artifact["generation_identity"])
            self.assertEqual(read_pulse_projection(root, "DISCOVERY")["record_count"], 30)
            artifact["latest_snapshot"] = "unrelated.json"
            (state / "formal_discovery_current.json").write_text(json.dumps(artifact))
            with self.assertRaisesRegex(ValueError, "identity mismatch"):
                reapply_discovery_pulse_after_rebase(root)

    def test_rebase_merges_cache_and_rejects_stale_current(self):
        from scripts.pulse_history import merge_discovery_history_cache, discovery_publication_is_superseded
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main, incoming = root / "main.json", root / "incoming.json"
            def write(path, cache):
                path.write_text(json.dumps({"market_date": "2026-12-30", "histories": cache}))
            write(main, {"A": [{"date": "2026-12-30"}], "B": [{"date": "2026-12-29"}]})
            write(incoming, {"A": [{"date": "2026-12-29"}], "C": [{"date": "2026-12-29"}]})
            merge_discovery_history_cache(main, incoming)
            result = json.loads(main.read_text())["histories"]
            self.assertEqual(set(result), {"A", "B", "C"})
            self.assertEqual(result["A"], [{"date": "2026-12-30"}])
            cached = root / "cached"
            for base, stamp in ((root, "2026-12-30T09:26:00+08:00"), (cached, "2026-12-30T09:21:00+08:00")):
                relative = base / "data/state/CURRENT.json"
                relative.parent.mkdir(parents=True)
                relative.write_text(json.dumps({"captured_at": stamp}))
            self.assertTrue(discovery_publication_is_superseded(root, cached))
            self.assertFalse(discovery_publication_is_superseded(cached, root))
