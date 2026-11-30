# batch-uplink v3.4.2をOTA・applyで配り、12.7分周期の劣化の原因をシリアルで確かめた

[2026-11-30-batch-uplink-millis-wrap.md](2026-11-30-batch-uplink-millis-wrap.md)の続き。
[PR #101](https://github.com/nna774/Electabuzz/pull/101)(pinをv3.1.0→v3.4.2)をマージし、
実機へのOTAとLambdaの`terraform apply`まで行った。時刻はJST。

## Namazu側の確認結果（引き継ぎへの返信から）

- batch-uplinkの修正は[nna774/batch-uplink#31](https://github.com/nna774/batch-uplink/pull/31)、
  タグ**v3.4.2**。比較を`batch_uplink::millisBefore()`(`src/MillisClock.h`)に置き換え、
  一周の境界値を`test/test_millis_clock.cpp`で固定している。
- Namazu実機(device 1/2)は2026-11-27頃にTASK_WDTで再起動していて、一周は2027-01-16頃。
  pinはv3.4.2へ上げた([nna774/NamazuHaUrokoGaNai#277](https://github.com/nna774/NamazuHaUrokoGaNai/pull/277))。
- Namazuが過去にこれを踏んだ記録は無い。49.7日の連続稼働に届いたことはたぶん無い。
  ただし`boot_epoch_us`は最新値しか残らないので、厳密には確かめられない。
- Namazu自身の`millis()`の使い方は全部減算形で、一周しても問題なかった。

## やったこと

1. PR #101をマージした(`88f5175`)。
2. `tools/publish_ota.sh`で`ota/record/88f5175.bin`を公開した。
3. `terraform/build_lambda.sh`→`terraform apply`。Lambda 4本(ingest/api/watchdog/detect)の
   コード差し替えだけで、0 add/4 change/0 destroy。
4. `tools/request_ota.py request 1 88f5175`で配信を許可した。一度取り下げ、劣化状態を
   シリアルで記録してから入れ直した(下記)。

worktreeで公開・applyする時に2つ踏んだ。

- `publish_ota.sh`は`$ROOT/.venv/bin/pio`を探す。worktreeには`.venv`が無く、
  フォールバック先の`~/.platformio/penv`は壊れていた(interpreterが無い)。
  `.venv/bin/pio`にメインチェックアウトのpioへのシンボリックリンクを置いて回避した。
- 未追跡ファイルがあると「作業ツリーが汚れている」で止まる。引き継ぎメモを一時的に退避した。

## シリアルで確かめた12.7分周期の正体

USB-Cは2口あり、シリアルが出るのは`UART`口(CH343、`/dev/cu.usbmodem5CCD0331811`)である
(→ [docs/hardware.md](../hardware.md))。差し替えた時に給電が途切れ、一度電源断で再起動した
(`session_id=33`、旧版`a64d869`)。spillは残っていたので、劣化はそのまま再現した。

v3.1.0で観測した時刻:

| 時刻 | 出来事 |
|---|---|
| 15:36:22 | `f_nominal detected`(setup中) |
| 15:48:19 | `[uploader] spill files on boot: 1250`。**`begin()`の全件列挙に約11分58秒** |
| 15:48:20〜16:00:17 | 最初の`pump()`がspillの分岐で`loadOldestSpillPath()`の全件列挙をしていて、ログが途絶えた |
| 16:00:17 | 計測タスクがやっと最初のバッチを積めた(`ram=0 spill=1250`) |
| 16:00:20 | 送信のレスポンスで`ota: update available a64d869 -> 88f5175` |
| 16:00:38 | `ota: write OK, restarting` |

v3.1.0の`Uploader`は、spillを`File::openNextFile()`で1件ずつ開いて全件比較する。
`begin()`・`pump()`(最古探索)・`enqueue()`(満杯時の`evictOldestSpill()`)の3か所でこれを行い、
どれもUploaderのmutexを握ったまま走る。1250件で1回約12分かかり、その間は計測タスクも
`enqueue()`でmutex待ちになる。朝からの「約12.7分に1件・全バッチDISCONTINUITY・NOMINAL」は
これで説明が付く。

**spillが大量に溜まると、v3.1.0では送信と計測が両方ともほぼ止まる。** 11時間の送信停止で
spillが満杯になったことが、そのまま劣化の引き金になった。

赤LED(WiFi断)が点きっぱなしだったのは本当のWiFi断ではない。`setup()`が点灯し、
消すのは`loop()`だけなので、`begin()`で止まっている間は点いたままになる。spill LEDが
消えていたのも同じ理由で、更新は`pump()`の後でしか行われない。

## v3.4.2(`88f5175`)での結果

- 16:00:39に`fw_version=88f5175`、`session_id=34`で起動した。台帳の`pending_ota_version`は
  自動で外れた。
- **`begin()`の数え上げは約1.8秒**(16:00:40.921→16:00:42.733、1250件)。opendir/readdir化が効いた。
- 30秒ごとに`batch enqueue`が出て、DISCONTINUITYは無い。spillは30秒で約100件ずつ減った。
- 16:07に`pps locked`。以後`flags=0x0003`(PPSロック・GNSS fix)。
- **11/29の送信停止中の分はほぼ全部取り戻せた。** `series/`は11/29 09〜19時(UTC)が1時間120件で
  揃い、旧セッション30は20:31:58 UTC(05:31 JST)まで欠けなく着弾した。取り戻せないのは
  05:34以降の劣化中の区間だけで、ここはそもそも測れていなかった(約12.7分に1件)。

## 未解決

- **spillが2件のまま減らない**(16:11以降)。v3.4.2の`pump()`は、ファイルが見つからない時も
  開けない時もデバッグビルドでしかログを出さないので、実ファイルがあるのか、カウンタだけが
  ズレているのか区別できない。`bad/`への隔離は0件。次の再起動で0に戻ればカウンタのズレと
  確定する。
- **ingestの再起動誤検知**(`boot_epoch_us = batch_start_us - uptime_us`)は未修正。
  受信時刻を基準にする形に直す。Namazuの`device_meta.py`も同じ式なので、直し方を共有する。
- 05:34の再起動の原因は分からない。reset reasonを送っていないため、WDTかヒープか区別できない。
