# store-zip コードレビュー（2026-10-11）

対象: `master` @ `49aab28`（`store-zip.py` 1783行・`config.toml`・`install.bat`・`README.md`）

元ファイルをゴミ箱へ送る仕組みのため、**「出力が不完全なのに元ファイルを消す」経路**を最も重く見ています。
重要度は 高 / 中 / 低 の3段階です。「実機確認済み」は、このPCで再現または挙動を確かめたものです。

---

## 高: データ消失・誤変換につながるもの

### H1. `.tar.gz` / `.tgz` / `.tar.bz2` / `.tar.xz` が「中身」ではなく `.tar` 1個を格納したZIPになる（実機確認済み）

- 該当: `process_file`（`store-zip.py:1374`）、`SUPPORTED_EXTENSIONS`（`store-zip.py:695`）
- `7z x x.tar.gz` が展開するのは外側の gzip だけで、出力は `x.tar` 1ファイルになる（7-Zip 26 で確認）。
  その結果、`x.tar.gz` は「`x.tar` を1つ入れた無圧縮ZIP」に変換され、元ファイルはゴミ箱へ送られる。
- さらに `Path("x.tar.gz").stem` は `x.tar` なので、出力名が `x.tar.zip` になる。
- README の「対応アーカイブ形式」には TAR系が明記されているので、仕様どおりに動いていない。
- 修正案:
  - 展開後のルートに `.tar` が1つだけ残った場合は、もう一度展開する（`.gz` / `.bz2` / `.xz` / `.zst` / `.lzma` の共通処理として）。
  - 出力名は `.tar.gz` などの二重拡張子を剥がして決める。
  - `.iso` / `.deb` / `.rpm` / `.wim` / `.cab` など、画像アーカイブ用途から外れる形式は対応拡張子から外すことも検討する（`.deb` は `data.tar.xz` などが入っているだけのZIPになる）。

### H2. 同じ出力名になる入力を並列処理すると、出力ファイルが上書きされる

- 該当: `process_file` の `_unique_path` → `shutil.move`（`store-zip.py:1407-1447`）、`_build_processing_groups`（`store-zip.py:240`）
- `series_grouping_mode = "off"`（既定値）では、`a.rar` と `a.7z`、あるいは `a.rar` と `a.zip`（非無圧縮）が別グループになり並列に処理される。
- `_unique_path` は「存在確認 → 後で move」の TOCTOU（確認時と使用時のずれ）で、排他になっていない。
  `shutil.move` は移動先が既にあると `copy2` にフォールバックして**黙って上書きする**。
- 起こる例:
  1. `a.zip` のスレッドが元の `a.zip` をゴミ箱へ送る
  2. その隙に `a.rar` のスレッドが「`a.zip` はない」と判断して `a.zip` を書く
  3. `a.zip` のスレッドが中間ファイルを `a.zip` へ move して上書き
  4. `a.rar` の変換結果が消え、元の `a.rar` もゴミ箱にある
- 修正案:
  - グループ化のキーに「出力先パス（`with_suffix(out_suffix)` の小文字化）」を必ず含め、同じ出力先の入力は同じワーカーで順番に処理する。
  - 最終配置は `os.open(..., O_CREAT | O_EXCL)` で名前を確保するか、`os.link` / `os.rename`（上書きしない）で行い、衝突したら次の候補名で再試行する。

### H3. 出力を検証しないまま元ファイルをゴミ箱へ送っている

- 該当: `process_file`（`store-zip.py:1415-1454`）、`make_store_rar`（`store-zip.py:1121`）
- RAR 出力では、`rar.exe` の終了コード **1 も成功扱い**にしている。WinRAR の終了コード 1 は「致命的でないエラー」で、
  一部のファイルを格納できなかった場合も含まれる。その状態で元ファイルがゴミ箱へ行く。
- `shutil.move` は一時フォルダと別ボリューム（NASなど）の間ではコピー＋削除になる。
  NAS の切断などで途中失敗すると、**最終ファイル名のまま不完全なファイル**が出力先に残る（例外で処理は止まるが、残骸は消されない）。
- 修正案:
  - RAR は終了コード 0 だけを成功とし、1 はログを出して元ファイルを残す（または `rar t` で検証してから成功扱いにする）。
  - 出力は `出力先/.名前.partial` などに書いてから、検証後に最終名へ `os.replace` する。
  - 元ファイルを消す前に、出力を検証する。
    - ZIP: `zipfile.ZipFile(out).testzip()` と、エントリ数・合計サイズが展開ディレクトリと一致するか
    - RAR: `rar t`

### H4. NAS（UNC / ネットワークドライブ）上の元ファイルは、ゴミ箱ではなく完全削除される可能性が高い

- 該当: `send_to_recycle_bin`（`store-zip.py:1227-1267`）
- Windows のごみ箱はネットワーク共有に対応していない。
- 今入っている send2trash（modern 実装）は、「ごみ箱に入れられないなら失敗させる」処理になっていて、完全削除を防いでいる
  （`IFileOperationProgressSink` で `TSF_DELETE_RECYCLE_IF_POSSIBLE` 以外を `E_FAIL` にしている）。
- ところが、失敗したあとの **PowerShell の `FileSystem.DeleteFile(..., SendToRecycleBin)` は、ごみ箱に入れられないパスでは通常の削除に切り替わる**。
  そのため、send2trash が守っていた完全削除をフォールバック側で行ってしまう。
- 結果として README の「完全には削除されません」「失敗時も完全削除へはフォールバックしない」は、NAS上では成り立たない。
  Synology の共有フォルダで「ごみ箱を有効化」している場合に限り、NAS の `#recycle` に残る。
- 修正案（いずれか）:
  - ネットワークパス（`GetDriveTypeW == DRIVE_REMOTE` または UNC）では PowerShell フォールバックを使わない。
    代わりに、同じ共有内の `#store-zip-trash\` などへ `os.replace` で移動する（同一共有内なので一瞬で終わり、復元も可能）。
  - 少なくとも README で「NAS上ではNAS側のごみ箱設定に依存する」と明記する。
- 補足: 実機のNAS共有でまだ試していない。send2trash のソースと Windows の仕様から推定した内容。

---

## 中: 不具合・挙動の問題

### M1. 設定メニューで `rar_exe_path` を保存すると config.toml が壊れる（実機確認済み）

- 該当: `_update_toml_value`（`store-zip.py:1536-1544`）
- `new_val` を `re.subn` の**置換テンプレート**に埋め込んでいるため、`\\` が `\` に戻る。
  `D:\Tools\rar.exe` を入力すると `rar_exe_path = "D:\Tools\rar.exe"` と保存され、次回の読み込みで
  `Unescaped '\' in a string` になる。
- config.toml の読み込みに失敗すると**全設定がデフォルトに戻る**。この時は `allow_patterns` が空になり、
  `junk_patterns` もデフォルトのものに戻るので、ゴミ判定の結果も変わる。
- 修正案: 置換を関数にする（`lambda m: m.group(1) + new_val`）か、Windows パスなのでリテラル文字列 `'...'` で書き出す。
  また、保存後に `tomllib.loads` で読み戻して検証し、失敗したら保存しないようにする。

### M2. 暗号化された RAR/7z で 7-Zip がパスワード入力待ちになり、無言で止まる可能性が高い

- 該当: `extract_with_7zip`（`store-zip.py:778`）
- `subprocess.run(cmd, capture_output=True)` は stdin をコンソールから引き継ぐ。
  そのため、7-Zip の「Enter password」プロンプトは表示されない（stdout をキャプチャしている）まま、入力待ちになる。
  stdin を閉じて試すと `Break signaled`（終了コード 255）で失敗したので、プロンプトを出していることは確認した。
- 並列処理中はこの待ち状態が1ワーカーを止め、ユーザーが打ったキーが別の K/D プロンプトに渡る恐れもある。
- 修正案: `stdin=subprocess.DEVNULL` と、ダミーのパスワード `-p`（例: `-pstorezip_dummy`）を付けて、即座に失敗させる。
  終了コードと出力から「パスワード付き」を判別して、ZIP のときと同じメッセージを出す。

### M3. ZIP を Python で展開すると、中のファイルのタイムスタンプが失われる

- 該当: `extract_zip_python`（`store-zip.py:841`）
- `shutil.copyfileobj` で書き出すだけで、`info.date_time` を `os.utime` で戻していない。
  そのため、出力ZIPの全エントリが「変換した日時」になる。7-Zip 経由（RAR/7z）では保持されるので、形式によって結果が違う。
- この影響で、`.cbz`（非無圧縮）→ `.zip` の変換では毎回内容のハッシュが変わり、`skip_if_same_size` の重複判定が**まず成立しない**。
- 修正案: 書き出し後に `os.utime(target, (t, t))`（`t = time.mktime(info.date_time + (0, 0, -1))`）。ディレクトリにも同様に設定する。

### M4. Ctrl+C / EOF の「今回は保持」が decisions.json に永続保存される

- 該当: `_ask_user_for_extension`（`store-zip.py:629-632`）→ `get_file_decision`（`store-zip.py:589-591`）
- メッセージは「今回は保持します」だが、戻り値 `"allow"` はそのまま `save_decision` されて**以後ずっと自動保持**になる。
- 修正案: 中断時は session cache にだけ入れて保存しない（別の戻り値を用意する）。
  また、Ctrl+C はプロセス全体の中断として扱うほうが自然。

### M5. 展開時の名前の衝突で、ファイルが黙って失われる

- 該当: `extract_zip_python`（`store-zip.py:841`）、`extract_with_7zip` の `-aoa`
- アーカイブ内で同名のエントリや、大文字小文字だけが違うエントリ（`A.jpg` / `a.jpg`）は、Windows 上では上書きされて1つになる。
  CP437→CP932 の再デコードで別名同士が同じ名前になる場合も同じ。
- 失われても警告は出ず、元ファイルはゴミ箱へ行く。
- 修正案: Python 展開では、`os.path.normcase` で正規化した名前の集合を持って衝突を検出する（リネームするか、エラーにする）。
  7-Zip は `-aou`（自動リネーム）にして、ログに出す。

### M6. ZIP 展開中の CRC エラーが「ZIP 形式ではありません」と誤表示され、7-Zip で同じディレクトリにやり直す

- 該当: `process_file`（`store-zip.py:1368-1372`）
- `zf.open(...).read` の CRC 不一致も `zipfile.BadZipFile` になる。そのため、壊れたZIPを「実体が別形式」と判断して、7-Zip へ渡している。
  展開途中のファイルが `extract_dir` に残ったまま、7-Zip が `-aoa` で上書きする。
- 修正案: `BadZipFile` を `ZipFile()` を開く時点のものだけに限定する。または、7-Zip で再試行する前に `extract_dir` を空にする。
  「マジックバイトが PK ではない」ことを確認してから 7-Zip に回すのが確実。

### M7. 同じパスに出力する場合、最後の move が失敗すると `a._tmp.zip` が残り、元ファイルはゴミ箱にある

- 該当: `store-zip.py:1414-1427`
- ゴミ箱への移動に成功した後の `shutil.move(intermediate, intended_path)` が失敗すると、
  例外で「予期しないエラー」になり、利用者には何が起きたか分からない。
- また、中間ファイル名 `stem._tmp.zip` が既にあると、それを上書きする。
- 修正案: 中間ファイル名にランダムな値を含める（`tempfile.mkstemp(dir=archive_path.parent)`）。
  失敗時は「変換結果は `xxx` に残っている、元ファイルはごみ箱にある」とはっきりログに出す。

### M8. `.cbz` → `.zip` の拡張子だけ直す経路は、出力先に直接コピーしていて、重複チェックもない

- 該当: `store-zip.py:1331-1348`
- `shutil.copy2` が途中で失敗すると、不完全な `.zip` が最終名で残る（H3 と同じ問題）。
- 同じパスで、同じ内容の `.zip` が既にある場合も `x (1).zip` を作る（`skip_if_same_size` が効かない）。
- そもそも同一ボリュームなら、コピーではなく `os.rename` で済む（NASでも速く、容量も消費しない）。

---

## 低: 改良提案・細かい点

| # | 内容 | 該当 |
|---|------|------|
| L1 | `icacls` を出力ごとに2回起動している。管理者として起動したときだけ必要な処理なので、`ctypes.windll.shell32.IsUserAnAdmin()` が真のときだけ実行すれば、通常時の処理が軽くなり、失敗の要因も減る。 | `_normalize_output_security` |
| L2 | `shutil.rmtree(..., ignore_errors=True)` の直後に、成功したものとして「ゴミディレクトリ削除」とログに出し、件数も数えている。失敗が見えない。 | `store-zip.py:900` |
| L3 | EFS フラグのない ZIP を常に CP437→CP932 で再デコードしている。UTF-8 のファイル名でフラグがない ZIP（一部のツールで作ったもの）は文字化けする。先に UTF-8 として厳密にデコードできるか試すとよい。 | `store-zip.py:823-827` |
| L4 | 分割 RAR（`.part1.rar` 〜）は、part1 だけ変換されて残りの part が残る。出力名も `x.part1.zip` になる。part2 以降は「スキップ」、part1 は全 part をまとめてゴミ箱へ送る扱いにするとよい。 | `process_file` |
| L5 | 4並列で大きなアーカイブを展開すると、`%TEMP%`（Cドライブ）の空き容量を一気に使う。処理の前に `shutil.disk_usage` で空きを確認するか、一時フォルダの場所を設定できるようにする。 | `tempfile.TemporaryDirectory` |
| L6 | `bool()` で設定値を正規化しているため、`write_log = "false"`（文字列）が True になる。bool 型でない値は警告してデフォルトに戻すほうが安全。 | `_normalize_config` |
| L7 | 設定メニューで `rar_recovery_record` と `file_list_limit` の範囲チェックをしていない（次回の読み込みで補正されるが、保存されるのは不正な値のまま）。行末コメント付きの `key = value  # ...` を書き換えるとコメントが消える。 | `_settings_menu` / `_update_toml_value` |
| L8 | `DEFAULT_CONFIG` の `junk_patterns` には `folder.jpg` などがあるが、`config.toml` の `allow_patterns` の `*.jpg` が優先されるため、意味がない。config.toml がない場合と、ある場合とで結果も違う。 | `DEFAULT_CONFIG` |
| L9 | ログの Tee は stdout だけで、stderr（例外の traceback を直接出した場合など）がログに残らない。ログファイルを閉じる処理もない。 | `setup_log_file` |
| L10 | README の「処理の流れ」は「ゴミ箱へ → 同じ場所に保存」の順だが、実装では異なるパスの場合「保存 → ゴミ箱」の順。対応形式の表と `SUPPORTED_EXTENSIONS` も一致していない（`.cb7` が RAR の行にある、`.lzh` などが載っていない）。 | `README.md` |
| L11 | `install.bat` は `pip install --upgrade` をグローバル環境に対して実行している。venv を使うか、バージョンを固定すると、再ビルドの結果が安定する。ユーザー名に `'` が含まれると、ショートカット作成の PowerShell が壊れる。 | `install.bat` |
| L12 | テストがない。`_build_processing_groups`、`_split_series_name_and_order`、`_update_toml_value`、`_unique_path`、`strip_root_folder` などは純粋関数に近いので、pytest で手軽に守れる。M1 のような不具合も防げる。 | — |
| L13 | バージョン文字列 `v2.0` が docstring と `main()` の2か所に直書きされている。`__version__` にまとめるとよい。 | `store-zip.py:2,1644` |

---

## 優先して直すとよい順

1. **H4**（NAS上での完全削除） … PowerShell フォールバックをネットワークパスでは止めるだけでも、効果が大きい
2. **H3**（出力の検証と、一時名からの最終配置） … H2・M7・M8 の残骸問題もまとめて解消できる
3. **H2**（出力先の衝突） … グループ化のキーに出力先を入れる
4. **M1**（設定メニューの保存で config.toml が壊れる） … 1行の修正で直る
5. **H1**（tar.gz） … 二段展開を入れるか、対応形式から外す
6. M2・M3・M4 … いずれも数行の修正で直る

## 対応状況（2026-10-11）

| 指摘 | 状態 | コミット | 内容 |
|------|------|----------|------|
| H4 | 対応済み | `e234898` | ローカル固定ディスク以外では、同じ共有内の `.store-zip-trash` へ退避する（`network_trash_mode = "delete"` で削除に切り替え可能）。PowerShell フォールバックを廃止。install.bat で pywin32 を入れ、send2trash の新実装を使う |
| H3 | 対応済み | `d0af864` | ZIP は格納漏れ・サイズ・CRC、RAR は `rar t` で検証。RAR の終了コード 1 は失敗扱い。出力先へは `.store-zip-xxxx.partial` として転送し、上書きしないリネームで最終名にする（M7・M8 も同時に対応） |
| H2 | 対応済み | `d0af864` | 出力予定パスが同じ入力は同じグループで順番に処理。最終配置も上書きしない |
| M1 | 対応済み | `f7baa4c` | 関数で置換し、リテラル文字列で保存。保存前に読み直して検証する |
| H1 | 対応済み | `f77a233` | 展開結果が tar 1個なら続けて展開。出力名は `x.tar.gz` → `x.zip` |
| M2 | 対応済み | `4efbc57` | ダミーのパスワードと `stdin=DEVNULL` で即座に失敗させ、「パスワード付き」と表示 |
| M3 | 対応済み | `1e3ef7b` | 展開後に `info.date_time` を `os.utime` で戻す |
| M4 | 対応済み | `a957ae5` | 入力が得られなかった場合は今回の実行中だけ保持し、保存しない |
| M5 | 対応済み | `561f838` | 7-Zip は `-aou` で `name_1.ext` に自動リネーム。Python 展開も同じ規則で、大文字小文字だけ違う名前・完全一致・CP932 再デコードで同じになった名前を上書きしない。別名にしたものはログに出す |
| M6 | 対応済み | `561f838` | ZIP として開けない場合だけ 7-Zip で再試行し、その前に展開先を空にする。展開途中の CRC 不一致は「データ破損」として失敗にする |
| L1〜L13 | 対応済み | `721b6e6`〜 | icacls は管理者起動時のみ、ゴミフォルダ削除の失敗検出、UTF-8 名の ZIP、分割 RAR、一時領域の確認と temp_dir、設定の型・範囲チェックと行末コメント保持、既定パターンの統一、stderr のログ、README 更新、install.bat の venv 化、unittest、__version__ |

H4 の注意点:
- 既存の `dist\store-zip.exe` は pywin32 なしでビルドされている。`install.bat` を再実行して作り直すまでは、修正前の動作のまま。
- 実際の NAS 共有上ではまだ試していない（UNC パスの判定と、退避フォルダへの移動は、ローカルで動作を確認した）。

## 良い点

- 元ファイルを同じパスへ上書き出力する場合の手順（中間ファイル → ゴミ箱 → リネーム、ゴミ箱に失敗したら別名で保存）がよく考えられている。
- ZIP を Python で展開するときのパストラバーサル対策、ZipFile の例外時にハンドルが残る問題への対処、1980年以前のタイムスタンプ対策など、実際の運用で出た問題への対処が丁寧。
- 並列時のログを `threading.local` のバッファでファイル単位にまとめ、K/D プロンプト中は出力をロックで止める設計は分かりやすい。
- 設定値を `_normalize_config` でまとめて検証している。
