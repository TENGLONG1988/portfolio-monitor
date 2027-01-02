import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import export_public_market_cache as exporter  # noqa: E402


class TestExportPublicMarketCache(unittest.TestCase):
    def test_allowlist_packaging_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "data")
            os.makedirs(src)

            roll_payload = b'{"IC": {"status": "ok"}}\n'
            iv_payload = b'{"vix": [15.2, 16.1]}\n'
            with open(os.path.join(src, ".roll_futures_cache.json"), "wb") as f:
                f.write(roll_payload)
            with open(os.path.join(src, ".iv_signals_raw.json"), "wb") as f:
                f.write(iv_payload)

            # Private and non-allowlisted files sitting in same directory must be ignored.
            for ignored in ("snapshot.json", "broker_positions.json", ".env", "notes.txt"):
                with open(os.path.join(src, ignored), "wb") as f:
                    f.write(b"PRIVATE")

            out_archive = os.path.join(tmp, "public_cache.tar.gz")
            manifest = exporter.export_cache(out_archive, source_dirs=[src])

            self.assertEqual(manifest["file_count"], 2)
            self.assertIn("+08:00", manifest["generated_at"])

            names = [e["name"] for e in manifest["files"]]
            self.assertEqual(names, [".iv_signals_raw.json", ".roll_futures_cache.json"])

            expected_roll_sha = hashlib.sha256(roll_payload).hexdigest()
            expected_iv_sha = hashlib.sha256(iv_payload).hexdigest()
            by_name = {e["name"]: e for e in manifest["files"]}
            self.assertEqual(by_name[".roll_futures_cache.json"]["sha256"], expected_roll_sha)
            self.assertEqual(by_name[".roll_futures_cache.json"]["size"], len(roll_payload))
            self.assertEqual(by_name[".iv_signals_raw.json"]["sha256"], expected_iv_sha)
            self.assertEqual(by_name[".iv_signals_raw.json"]["size"], len(iv_payload))

            verified = exporter.verify_archive(out_archive)
            self.assertEqual(verified["file_count"], 2)

    def test_verify_detects_checksum_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "tampered.tar.gz")
            payload = b'{"ok": true}'
            tampered_manifest = {
                "schema_version": 1,
                "generated_at": "2027-01-01T00:00:00+08:00",
                "file_count": 1,
                "files": [
                    {
                        "name": ".perm_nav_cache.json",
                        "size": len(payload),
                        "sha256": "0" * 64,
                    }
                ],
            }
            m_bytes = json.dumps(tampered_manifest).encode("utf-8")
            with tarfile.open(archive, mode="w:gz") as tf:
                mi = tarfile.TarInfo(name="manifest.json")
                mi.size = len(m_bytes)
                tf.addfile(mi, io.BytesIO(m_bytes))

                fi = tarfile.TarInfo(name=".perm_nav_cache.json")
                fi.size = len(payload)
                tf.addfile(fi, io.BytesIO(payload))

            with self.assertRaises(ValueError) as ctx:
                exporter.verify_archive(archive)
            self.assertIn("SHA-256 mismatch", str(ctx.exception))

    def test_refuses_private_filenames_and_paths(self):
        forbidden_cases = [
            "snapshot.json",
            "deploy/.env",
            "broker_positions.json",
            "config.local.json",
            "local_store.json",
            "account_summary.json",
            "my_secret_cache.json",
            "api_key.json",
            "auth_token.json",
            "../.roll_futures_cache.json",
            "random_file.json",
        ]
        for bad in forbidden_cases:
            with self.subTest(path=bad):
                with self.assertRaises(ValueError):
                    exporter.validate_public_path(bad)

    def test_cli_include_refuses_private_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            priv = os.path.join(tmp, "snapshot.json")
            with open(priv, "wb") as f:
                f.write(b"{}")
            out_archive = os.path.join(tmp, "out.tar.gz")
            rc = exporter.main(["--out", out_archive, "--include", priv])
            self.assertNotEqual(rc, 0)
            self.assertFalse(os.path.exists(out_archive))

    def test_verify_refuses_archive_with_private_member(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "bad_member.tar.gz")
            m_bytes = json.dumps(
                {
                    "schema_version": 1,
                    "generated_at": "2027-01-01T00:00:00+08:00",
                    "file_count": 0,
                    "files": [],
                }
            ).encode("utf-8")
            with tarfile.open(archive, mode="w:gz") as tf:
                mi = tarfile.TarInfo(name="manifest.json")
                mi.size = len(m_bytes)
                tf.addfile(mi, io.BytesIO(m_bytes))

                pi = tarfile.TarInfo(name="snapshot.json")
                pi.size = 2
                tf.addfile(pi, io.BytesIO(b"{}"))

            with self.assertRaises(ValueError) as ctx:
                exporter.verify_archive(archive)
            self.assertIn("snapshot", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
