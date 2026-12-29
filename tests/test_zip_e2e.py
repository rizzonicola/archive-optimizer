"""ZIP/ZIP64, corruption, collision and streaming integration tests."""

from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
import unicodedata
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from optimizer.source import ZipSource
from optimizer.util import OptimizerError
from tests.helpers import (
    find_srgb_icc,
    make_png,
    make_zip_archive,
    photo_tools,
    read_report,
    run_cli,
    sha256,
)


def patch_encrypted(path: Path) -> None:
    data = bytearray(path.read_bytes())
    pos = data.find(b"PK\x01\x02")
    patched = 0
    while pos != -1:
        flags = int.from_bytes(data[pos + 8:pos + 10], "little") | 0x1
        data[pos + 8:pos + 10] = flags.to_bytes(2, "little")
        patched += 1
        pos = data.find(b"PK\x01\x02", pos + 4)
    assert patched
    path.write_bytes(data)


def corrupt_member(path: Path, name: str) -> None:
    with zipfile.ZipFile(path) as z:
        info = z.getinfo(name)
    data = bytearray(path.read_bytes())
    offset = info.header_offset + 30 + len(info.filename.encode("utf-8")) + len(info.extra)
    data[offset] ^= 0xFF
    path.write_bytes(data)


class ZipCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="opt-zip-")
        self.root = Path(self.tmp.name)
        self.zip = self.root / "archivio test.zip"
        self.out = self.root / "out"
        self.state = self.root / "state.sqlite3"
        self.report = self.root / "report.csv"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra: object):
        return run_cli(
            "--input", self.zip, "--output", self.out,
            "--state-db", self.state, "--report", self.report,
            "--timeout", "300", "--jxl-effort", "3", *extra,
        )

    def test_unicode_directories_duplicates_and_json(self):
        make_zip_archive(
            self.zip,
            {
                "Viaggio/Perché 😀.json": b'{"unicode": true}',
                "a.json": b'{"n": 1}',
            },
            directories=["Vuota"],
        )
        with zipfile.ZipFile(self.zip, "a") as z:
            z.writestr("a.json", b'{"n": 2}')
        before = sha256(self.zip)
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sha256(self.zip), before)
        name = unicodedata.normalize("NFC", "Viaggio/Perché 😀.json")
        self.assertEqual((self.out / name).read_bytes(), b'{"unicode": true}')
        self.assertEqual((self.out / "a.json").read_bytes(), b'{"n": 1}')
        self.assertEqual((self.out / "a.dup1.json").read_bytes(), b'{"n": 2}')
        self.assertTrue((self.out / "Vuota").is_dir())
        rows = read_report(self.report)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["status"] == "copied" for r in rows))

    def test_duplicate_name_key_collision_trio(self):
        # S2 regression: the second a.txt must not read a.txt#dup2 content.
        with zipfile.ZipFile(self.zip, "w") as z:
            z.writestr("a.txt", b"FIRST")
            z.writestr("a.txt", b"SECOND-DUP")
            z.writestr("a.txt#dup2", b"LITERAL")
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual((self.out / "a.txt").read_bytes(), b"FIRST")
        self.assertEqual((self.out / "a.dup1.txt").read_bytes(), b"SECOND-DUP")
        self.assertEqual((self.out / "a.txt#dup2").read_bytes(), b"LITERAL")
        self.assertEqual(len(read_report(self.report)), 3)

    def test_corrupt_member_fails_but_others_are_saved(self):
        make_zip_archive(
            self.zip,
            {"buono.json": b'{"ok": true}', "rotto.json": b'{"bad": true}'},
        )
        corrupt_member(self.zip, "rotto.json")
        proc = self._run()
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertEqual((self.out / "buono.json").read_bytes(), b'{"ok": true}')
        rows = {r["source"]: r for r in read_report(self.report)}
        self.assertEqual(rows["buono.json"]["status"], "copied")
        self.assertEqual(rows["rotto.json"]["status"], "failed")
        self.assertTrue(rows["rotto.json"]["error"])

    def test_encrypted_archive_is_rejected(self):
        make_zip_archive(self.zip, {"secret.json": b"{}"})
        patch_encrypted(self.zip)
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("password", proc.stderr.lower())
        self.assertFalse(self.out.exists())
        self.assertFalse(self.state.exists())

    def test_zip_slip_is_rejected(self):
        make_zip_archive(self.zip, {"../evil.txt": b"evil"})
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("Zip Slip", proc.stderr)
        self.assertFalse(self.out.exists())
        self.assertFalse((self.root / "evil.txt").exists())

    @unittest.skipUnless(photo_tools(), "strumenti fotografici non disponibili")
    def test_photo_inside_zip_uses_only_temporary_extraction(self):
        png = self.root / "photo.png"
        make_png(png, icc=find_srgb_icc())
        make_zip_archive(
            self.zip, {"Foto/photo.png": png.read_bytes()},
            directories=["Vuota"],
        )
        temp = self.root / "extract"
        before = sha256(self.zip)
        # PNG -> JXL is lossless (-d 0): at effort 3 cjxl 0.7 produces a
        # file larger than this PNG, so the optimizer correctly keeps the
        # original and no .jxl appears (CI run #5). Effort 7, the product
        # default, wins easily and is still fast on this fixture; the
        # later --jxl-effort overrides the one in _run.
        proc = self._run("--temp-dir", temp, "--jxl-effort", "7")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sha256(self.zip), before)
        self.assertTrue((self.out / "Foto" / "photo.jxl").is_file())
        self.assertTrue((self.out / "Vuota").is_dir())
        self.assertEqual(list(temp.iterdir()) if temp.exists() else [], [])

    def test_sample_processes_only_n_entries(self):
        make_zip_archive(
            self.zip,
            {f"{i}.json": str(i).encode() for i in range(5)},
        )
        proc = self._run("--sample", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        outputs = sorted(
            p.name for p in self.out.iterdir()
            if p.is_file() and p.name != ".opt-lock"
        )
        self.assertEqual(len(outputs), 2)
        self.assertEqual(len(read_report(self.report)), 2)


class Zip64Tests(unittest.TestCase):
    def test_more_than_65535_entries(self):
        count = 65536
        with tempfile.TemporaryDirectory(prefix="opt-zip64-") as td:
            path = Path(td) / "big.zip"
            with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as z:
                for i in range(count):
                    info = zipfile.ZipInfo(f"f{i:05d}.json")
                    info.date_time = (2024, 5, 6, 7, 8, 9)
                    info.external_attr = 0o100644 << 16
                    z.writestr(info, b"")
            data = path.read_bytes()
            self.assertIn(b"PK\x06\x06", data[-100_000:], "ZIP64 EOCD assente")
            source = ZipSource(path)
            try:
                self.assertEqual(len(source.entries), count)
                self.assertEqual(source.entries[0].rel, "f00000.json")
                self.assertEqual(source.entries[-1].rel, f"f{count - 1:05d}.json")
            finally:
                source.close()


if __name__ == "__main__":
    unittest.main()
