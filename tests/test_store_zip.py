"""
store-zip.py の自動テスト（標準ライブラリの unittest のみ使用）

実行方法（リポジトリのルートで）:
    python -m unittest discover tests

7-Zip / WinRAR を使うテストは、標準のインストール先に見つからなければスキップする。
元ファイルのゴミ箱送りはテスト用フォルダへの移動に差し替えるので、実際のごみ箱は使わない。
"""

import builtins
import gzip
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import tomllib
import unittest
import warnings
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("store_zip", ROOT / "store-zip.py")
sz = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sz)

SEVENZIP = sz.find_7zip(ROOT)
RAR = sz.find_rar(ROOT)
needs_7zip = unittest.skipUnless(SEVENZIP, "7-Zip が見つかりません")
needs_rar = unittest.skipUnless(RAR and SEVENZIP, "WinRAR (rar.exe) が見つかりません")


def make_config(**overrides) -> dict:
    """テスト用の設定（未分類ファイルは確認せず保持）。"""
    config = sz._normalize_config(dict(sz.DEFAULT_CONFIG))
    config["unknown_file_action"] = "keep"
    config.update(overrides)
    return config


def zip_contents(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as zf:
        return {info.filename: zf.read(info) for info in zf.infolist() if not info.is_dir()}


class QuietTestCase(unittest.TestCase):
    """ログをスレッドローカルバッファに溜めて画面に出さない。"""

    def setUp(self):
        sz._thread_local.buffer = []
        with sz._cache_lock:
            sz._session_cache.clear()
        self.tmp = Path(tempfile.mkdtemp(prefix="store_zip_test_"))

    def tearDown(self):
        sz._thread_local.buffer = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def logs(self) -> str:
        return "".join(sz._thread_local.buffer)


# ============================================================
# 純粋関数
# ============================================================
class TestNaming(unittest.TestCase):
    def test_output_path_for(self):
        cases = {
            "a.rar": "a.zip",
            "a.zip": "a.zip",
            "x.tar.gz": "x.zip",
            "X.TAR.BZ2": "X.zip",
            "vol.part1.rar": "vol.zip",
            "vol.part02.rar": "vol.zip",
            "tar.gz": "tar.zip",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(sz.output_path_for(Path("C:/d") / name, ".zip").name, expected)

    def test_rar_volume_number(self):
        self.assertEqual(sz.rar_volume_number(Path("a.part1.rar")), 1)
        self.assertEqual(sz.rar_volume_number(Path("a.PART03.RAR")), 3)
        self.assertIsNone(sz.rar_volume_number(Path("a.rar")))

    def test_unique_path(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertEqual(sz._unique_path(d / "a.zip"), d / "a.zip")
            (d / "a.zip").touch()
            (d / "a (1).zip").touch()
            self.assertEqual(sz._unique_path(d / "a.zip"), d / "a (2).zip")
            dated = sz._unique_path(d / "a.zip", "date")
            self.assertRegex(dated.name, r"^a_\d{8}\.zip$")

    def test_redecode_zip_name(self):
        for text, enc in (("表紙ページ.jpg", "cp932"), ("表紙ページ.jpg", "utf-8"),
                          ("page001.jpg", "ascii"), ("ｶﾀｶﾅ①.jpg", "cp932")):
            with self.subTest(enc=enc, text=text):
                self.assertEqual(sz._redecode_zip_name(text.encode(enc).decode("cp437")), text)

    def test_find_name_collisions(self):
        names = ["dir\\a.jpg", "dir\\A.jpg", "dir\\b.jpg", "dir\\b.jpg", "x.jpg"]
        self.assertEqual(sz._find_name_collisions(names), ["dir\\A.jpg", "dir\\b.jpg"])


class TestGrouping(unittest.TestCase):
    def test_series_split(self):
        self.assertEqual(sz._split_series_name_and_order("タイトル 第02-08巻.zip")[0], "タイトル")
        self.assertEqual(sz._split_series_name_and_order("Title v09.rar")[1][:2], (9, 9))

    def test_strict_groups_series_in_order(self):
        args = ["C:/d/作品 第03巻.zip", "C:/d/作品 第01巻.zip", "C:/d/別作品.zip", "C:/d/作品 第02巻.zip"]
        groups = sz._build_processing_groups(args, "strict")
        self.assertIn(["C:/d/作品 第01巻.zip", "C:/d/作品 第02巻.zip", "C:/d/作品 第03巻.zip"], groups)
        self.assertIn(["C:/d/別作品.zip"], groups)

    def test_same_output_is_always_grouped(self):
        args = ["C:/d/p.7z", "C:/d/p.rar", "C:/d/q.7z", "C:/d/v.part1.rar", "C:/d/v.part2.rar"]
        groups = sz._build_processing_groups(args, "off")
        self.assertEqual(sorted(sorted(g) for g in groups),
                         [["C:/d/p.7z", "C:/d/p.rar"], ["C:/d/q.7z"], ["C:/d/v.part1.rar", "C:/d/v.part2.rar"]])


class TestConfig(QuietTestCase):
    def test_bool_strings_are_rejected(self):
        n = sz._normalize_config({**sz.DEFAULT_CONFIG, "write_log": "false", "remove_empty_dirs": 1})
        self.assertIs(n["write_log"], False)
        self.assertIs(n["remove_empty_dirs"], True)

    def test_ranges_and_enums(self):
        n = sz._normalize_config({**sz.DEFAULT_CONFIG, "parallel_workers": 9, "rar_recovery_record": 0,
                                  "output_format": "7z", "network_trash_mode": "x"})
        self.assertEqual((n["parallel_workers"], n["rar_recovery_record"]), (4, 1))
        self.assertEqual((n["output_format"], n["network_trash_mode"]), ("zip", "folder"))

    def test_missing_temp_dir_falls_back(self):
        n = sz._normalize_config({**sz.DEFAULT_CONFIG, "temp_dir": str(self.tmp / "nothing")})
        self.assertEqual(n["temp_dir"], "")

    def test_defaults_match_shipped_config(self):
        shipped = tomllib.loads((ROOT / "config.toml").read_text(encoding="utf-8"))
        for key in ("junk_patterns", "junk_dirs", "allow_patterns"):
            self.assertEqual(sz.DEFAULT_CONFIG[key], shipped[key], key)
        for _, key, _, _ in sz._SETTINGS_DEFS:
            self.assertIn(key, shipped, f"config.toml に {key} がない")

    def test_update_toml_value_keeps_comments_and_backslashes(self):
        content = ("parallel_workers = 4   # 並列数\n"
                   "rar_exe_path = 'C:\\a#b\\rar.exe'  # パス\n"
                   "output_format = \"zip\" # 形式\n")
        content = sz._update_toml_value(content, "parallel_workers", 2)
        content = sz._update_toml_value(content, "rar_exe_path", r"D:\Tools\x#y\rar.exe")
        content = sz._update_toml_value(content, "output_format", "rar")
        content = sz._update_toml_value(content, "write_log", True)  # ないキーは末尾に追加
        self.assertEqual(tomllib.loads(content), {
            "parallel_workers": 2, "rar_exe_path": r"D:\Tools\x#y\rar.exe",
            "output_format": "rar", "write_log": True,
        })
        for comment in ("# 並列数", "# パス", "# 形式"):
            self.assertIn(comment, content)

    def test_save_config_round_trip(self):
        path = self.tmp / "config.toml"
        path.write_text((ROOT / "config.toml").read_text(encoding="utf-8"), encoding="utf-8")
        for value in (r"D:\Tools\WinRAR\rar.exe", r"C:\it's\rar.exe", "", r"\\nas\share\rar.exe"):
            with self.subTest(value=value):
                config = sz.load_config(self.tmp)
                config["rar_exe_path"] = value
                self.assertTrue(sz._save_config_scalars(path, config))
                self.assertEqual(sz.load_config(self.tmp)["rar_exe_path"], value)

    def test_menu_rejects_out_of_range(self):
        (self.tmp / "config.toml").write_text((ROOT / "config.toml").read_text(encoding="utf-8"), encoding="utf-8")
        idx = {key: str(i + 1) for i, (_, key, _, _) in enumerate(sz._SETTINGS_DEFS)}
        answers = iter([idx["rar_recovery_record"], "0", idx["rar_recovery_record"], "101",
                        idx["file_list_limit"], "-1", idx["rar_recovery_record"], "10", "s"])
        original_input = builtins.input
        builtins.input = lambda prompt="": next(answers)
        try:
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                original_stdout, sz.sys.stdout = sz.sys.stdout, devnull
                try:
                    sz._settings_menu(self.tmp)
                finally:
                    sz.sys.stdout = original_stdout
        finally:
            builtins.input = original_input
        saved = tomllib.loads((self.tmp / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual((saved["rar_recovery_record"], saved["file_list_limit"]), (10, 0))


class TestDecisions(QuietTestCase):
    def test_eof_keeps_only_for_this_run(self):
        config = make_config(unknown_file_action="ask")
        original_input = builtins.input

        def eof(prompt=""):
            raise EOFError

        builtins.input = eof
        try:
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                original_stdout, sz.sys.stdout = sz.sys.stdout, devnull
                try:
                    self.assertEqual(sz.get_file_decision("readme.txt", config, self.tmp), "allow")
                finally:
                    sz.sys.stdout = original_stdout
            self.assertEqual(sz.get_file_decision("other.txt", config, self.tmp), "allow")
        finally:
            builtins.input = original_input
        self.assertFalse((self.tmp / "decisions.json").exists())

    def test_answer_is_saved(self):
        config = make_config(unknown_file_action="ask")
        original_input = builtins.input
        builtins.input = lambda prompt="": "D"
        try:
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                original_stdout, sz.sys.stdout = sz.sys.stdout, devnull
                try:
                    self.assertEqual(sz.get_file_decision("x.nfo2", config, self.tmp), "junk")
                finally:
                    sz.sys.stdout = original_stdout
        finally:
            builtins.input = original_input
        saved = json.loads((self.tmp / "decisions.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["junk_patterns"], ["*.nfo2"])


class TestTrash(QuietTestCase):
    def test_unc_paths_have_no_recycle_bin(self):
        self.assertFalse(sz._has_windows_recycle_bin(Path(r"\\server\share\x.zip")))
        self.assertFalse(sz._has_windows_recycle_bin(Path(r"\\?\UNC\server\share\x.zip")))

    def test_folder_mode_moves_without_overwriting(self):
        sub = self.tmp / "sub"
        sub.mkdir()
        original_root, original_check = sz._volume_root, sz._has_windows_recycle_bin
        sz._volume_root = lambda p: str(self.tmp) + os.sep
        sz._has_windows_recycle_bin = lambda p: False
        try:
            for i in range(2):
                f = sub / "a.rar"
                f.write_text(str(i))
                self.assertTrue(sz.send_to_recycle_bin(f, {"network_trash_mode": "folder"}))
                self.assertFalse(f.exists())
            f = sub / "b.rar"
            f.write_text("x")
            self.assertTrue(sz.send_to_recycle_bin(f, {"network_trash_mode": "delete"}))
            self.assertFalse(f.exists())
        finally:
            sz._volume_root, sz._has_windows_recycle_bin = original_root, original_check
        self.assertEqual(sorted(p.name for p in (self.tmp / sz._TRASH_DIR_NAME).iterdir()),
                         ["a (1).rar", "a.rar"])

    def test_place_output_never_overwrites(self):
        (self.tmp / "o.zip").write_bytes(b"existing")
        staging = self.tmp / "st.partial"
        staging.write_bytes(b"new")
        out = sz._place_output(staging, self.tmp / "o.zip", "counter")
        self.assertEqual(out.name, "o (1).zip")
        self.assertEqual((self.tmp / "o.zip").read_bytes(), b"existing")


class TestTempSpace(QuietTestCase):
    def test_zip_estimate_uses_expanded_size(self):
        path = self.tmp / "z.zip"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.txt", b"0" * 10_000_000)
        self.assertGreaterEqual(sz._estimate_temp_bytes(path, path.stat().st_size), 20_000_000)

    def test_insufficient_space_fails_when_nothing_reserved(self):
        from collections import namedtuple
        usage = namedtuple("usage", "total used free")
        original = sz.shutil.disk_usage
        sz.shutil.disk_usage = lambda p: usage(10, 10, 1000)
        try:
            self.assertFalse(sz._reserve_temp_space(None, 10_000))
        finally:
            sz.shutil.disk_usage = original
        self.assertEqual(sz._temp_reserved, 0)


# ============================================================
# 変換の流れ（7-Zip / WinRAR を使用）
# ============================================================
class ConversionTestCase(QuietTestCase):
    def setUp(self):
        super().setUp()
        self.trash = self.tmp / "_trash"
        self.trash.mkdir()
        self._original_trash = sz.send_to_recycle_bin
        sz.send_to_recycle_bin = self._fake_trash
        self.src = self.tmp / "_src"
        book = self.src / "book"
        (book / "sub").mkdir(parents=True)
        (book / "001.jpg").write_bytes(b"A" * 1000)
        (book / "sub" / "002.png").write_bytes(b"B" * 2000)
        (book / "Thumbs.db").write_bytes(b"junk")
        old = time.mktime((2015, 6, 1, 12, 0, 0, 0, 0, -1))
        for f in book.rglob("*"):
            if f.is_file():
                os.utime(f, (old, old))

    def tearDown(self):
        sz.send_to_recycle_bin = self._original_trash
        super().tearDown()

    def _fake_trash(self, path, config):
        shutil.move(str(path), str(sz._unique_path(self.trash / path.name)))
        return True

    def workdir(self, name: str) -> Path:
        d = self.tmp / name
        d.mkdir()
        return d

    def seven_zip(self, archive: Path, *sources: Path, extra=()):
        subprocess.run([SEVENZIP, "a", *extra, str(archive), *map(str, sources)],
                       capture_output=True, check=True)

    def convert(self, archive: Path, rar_exe=None, **config) -> str:
        return sz.process_file(archive, SEVENZIP, make_config(**config), self.tmp, rar_exe)


@needs_7zip
class TestConversion(ConversionTestCase):
    def test_7z_to_zip(self):
        d = self.workdir("c")
        self.seven_zip(d / "a.7z", self.src / "book")
        self.assertEqual(self.convert(d / "a.7z"), "converted")
        self.assertEqual(sorted(zip_contents(d / "a.zip")), ["001.jpg", "sub/002.png"])
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["a.zip"])
        self.assertTrue((self.trash / "a.7z").exists())

    def test_verification_failure_keeps_original(self):
        d = self.workdir("c")
        self.seven_zip(d / "b.7z", self.src / "book")
        original = sz.make_store_zip

        def broken(source_dir, output_zip, original_size=0):
            original(source_dir, output_zip, original_size)
            with zipfile.ZipFile(output_zip, "w") as zf:
                zf.writestr("001.jpg", b"A" * 1000)

        sz.make_store_zip = broken
        try:
            self.assertEqual(self.convert(d / "b.7z"), "error")
        finally:
            sz.make_store_zip = original
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["b.7z"])

    def test_transfer_failure_leaves_no_partial(self):
        d = self.workdir("c")
        self.seven_zip(d / "c.7z", self.src / "book")
        original = shutil.move

        def failing(src, dst, *args, **kwargs):
            if str(dst).endswith(".partial"):
                Path(dst).write_bytes(b"half")
                raise OSError("network dropped")
            return original(src, dst, *args, **kwargs)

        sz.shutil.move = failing
        try:
            self.assertEqual(self.convert(d / "c.7z"), "error")
        finally:
            sz.shutil.move = original
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["c.7z"])

    def test_same_path_repack_keeps_inner_timestamps(self):
        d = self.workdir("c")
        with zipfile.ZipFile(d / "s.zip", "w", zipfile.ZIP_DEFLATED) as zf:
            for f in (self.src / "book").rglob("*"):
                if f.is_file():
                    zf.write(f, "top/" + f.relative_to(self.src / "book").as_posix())
        self.assertEqual(self.convert(d / "s.zip"), "converted")
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["s.zip"])
        with zipfile.ZipFile(d / "s.zip") as zf:
            self.assertEqual(sorted(zf.namelist()), ["001.jpg", "sub/002.png"])
            self.assertEqual(zf.getinfo("001.jpg").date_time[0], 2015)

    def test_cbz_rename_and_duplicate_skip(self):
        d = self.workdir("c")
        sz.make_store_zip(self.src, d / "x.cbz")
        self.assertEqual(self.convert(d / "x.cbz"), "converted")
        shutil.copy2(d / "x.zip", d / "x.cbz")
        self.assertEqual(self.convert(d / "x.cbz"), "skipped")
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["x.zip"])

    def test_compressed_tar(self):
        d = self.workdir("c")
        for name, mode in (("t1.tar.gz", "w:gz"), ("t2.tgz", "w:gz"), ("t3.tar.xz", "w:xz"), ("t4.tar.bz2", "w:bz2")):
            with self.subTest(name=name):
                with tarfile.open(d / name, mode) as tf:
                    tf.add(self.src / "book", arcname="book")
                self.assertEqual(self.convert(d / name), "converted")
                out = sz.output_path_for(d / name, ".zip")
                self.assertEqual(sorted(zip_contents(out)), ["001.jpg", "sub/002.png"])
        with gzip.open(d / "note.jpg.gz", "wb") as g:
            g.write(b"J" * 100)
        self.assertEqual(self.convert(d / "note.jpg.gz"), "converted")
        self.assertEqual(list(zip_contents(d / "note.jpg.zip")), ["note.jpg"])

    def test_encrypted_archive_fails_fast(self):
        d = self.workdir("c")
        (d / "a.jpg").write_bytes(b"x")
        self.seven_zip(d / "e1.7z", d / "a.jpg", extra=("-pabc",))
        self.seven_zip(d / "e2.7z", d / "a.jpg", extra=("-pabc", "-mhe=on"))
        for name in ("e1.7z", "e2.7z"):
            with self.subTest(name=name):
                start = time.time()
                self.assertEqual(self.convert(d / name), "error")
                self.assertLess(time.time() - start, 20)
                self.assertTrue((d / name).exists())
        self.assertIn("パスワード付き", self.logs())

    def test_case_collisions_are_kept(self):
        entries = (("dir/a.jpg", b"lower"), ("dir/A.jpg", b"UPPER!"), ("dir/b.jpg", b"b"))
        d = self.workdir("c")
        with tarfile.open(d / "t.tar", "w") as tf:
            for name, data in entries:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        warnings.simplefilter("ignore")  # zipfile の重複名警告
        with zipfile.ZipFile(d / "z.zip", "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in entries + (("dir/b.jpg", b"b-second"),):
                zf.writestr(name, data)
        self.assertEqual(self.convert(d / "t.tar"), "converted")
        self.assertEqual(zip_contents(d / "t.zip"), {"a.jpg": b"lower", "A_1.jpg": b"UPPER!", "b.jpg": b"b"})
        self.assertEqual(self.convert(d / "z.zip"), "converted")
        self.assertEqual(zip_contents(d / "z.zip"),
                         {"a.jpg": b"lower", "A_1.jpg": b"UPPER!", "b.jpg": b"b", "b_1.jpg": b"b-second"})

    def test_crc_error_is_not_retried_with_7zip(self):
        d = self.workdir("c")
        with zipfile.ZipFile(d / "bad.zip", "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("a.jpg", b"A" * 1000)
            zf.writestr("b.jpg", b"B" * 1000)
        raw = bytearray((d / "bad.zip").read_bytes())
        raw[raw.find(b"B" * 1000) + 10] = ord("X")
        (d / "bad.zip").write_bytes(raw)
        self.assertEqual(self.convert(d / "bad.zip", force_reprocess_store_zip=True), "error")
        self.assertIn("データ破損", self.logs())
        self.assertNotIn("7-Zip で再試行", self.logs())
        self.assertTrue((d / "bad.zip").exists())

    def test_misnamed_cbz_falls_back_to_7zip(self):
        d = self.workdir("c")
        self.seven_zip(d / "x.7z", self.src / "book" / "001.jpg")
        os.rename(d / "x.7z", d / "x.cbz")
        self.assertEqual(self.convert(d / "x.cbz"), "converted")
        self.assertEqual(list(zip_contents(d / "x.zip")), ["001.jpg"])


@needs_rar
class TestRar(ConversionTestCase):
    def test_rar_output(self):
        d = self.workdir("c")
        self.seven_zip(d / "r.7z", self.src / "book")
        self.assertEqual(self.convert(d / "r.7z", rar_exe=RAR, output_format="rar"), "converted")
        self.assertTrue((d / "r.rar").exists())

    def test_split_rar(self):
        d = self.workdir("c")
        (self.src / "big.bin").write_bytes(os.urandom(300_000))
        subprocess.run([RAR, "a", "-m0", "-v100k", "-ep1", "-idq", str(d / "vol.rar"),
                        str(self.src / "big.bin")], check=True)
        parts = sorted(d.iterdir())
        self.assertGreaterEqual(len(parts), 3)
        for part in parts[1:]:
            self.assertEqual(self.convert(part, allow_patterns=["*.bin"]), "skipped")
        self.assertEqual(self.convert(parts[0], allow_patterns=["*.bin"]), "converted")
        self.assertEqual(sorted(p.name for p in d.iterdir()), ["vol.zip"])
        self.assertEqual(zip_contents(d / "vol.zip")["big.bin"], (self.src / "big.bin").read_bytes())

    def test_split_rar_missing_volume_keeps_everything(self):
        d = self.workdir("c")
        (self.src / "big.bin").write_bytes(os.urandom(300_000))
        subprocess.run([RAR, "a", "-m0", "-v100k", "-ep1", "-idq", str(d / "miss.rar"),
                        str(self.src / "big.bin")], check=True)
        parts = sorted(d.iterdir())
        parts[1].unlink()
        self.assertEqual(self.convert(parts[0], allow_patterns=["*.bin"]), "error")
        self.assertTrue(parts[0].exists() and parts[2].exists())


if __name__ == "__main__":
    unittest.main()
