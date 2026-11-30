# batch-uplink v3.4.3と再起動検知の修正を実機・クラウドへ配った

[2026-11-30-batch-uplink-v343-empty-spill.md](2026-11-30-batch-uplink-v343-empty-spill.md)と
[2026-11-30-reboot-detect-receive-time.md](2026-11-30-reboot-detect-receive-time.md)の配信記録。
時刻はJST。

## やったこと

- PR [#102](https://github.com/nna774/Electabuzz/pull/102)(v3.4.2配信ログ)・
  [#103](https://github.com/nna774/Electabuzz/pull/103)(再起動検知を受信時刻基準へ)・
  [#104](https://github.com/nna774/Electabuzz/pull/104)(pinをv3.4.3へ)をマージした。mainの先頭は`de12dd6`。
  - #102は`docs/batch-uplink.md`の5行目で#104と衝突した。v3.4.3の記述を採って解消した。
  - #103はGitHub上では衝突と表示されたが、手元でmainを取り込むと衝突なく統合できた。
    `docs/progress.md`の`merge=union`はGitHubのマージでは使われないので、衝突扱いになったと見ている。
- `tools/publish_ota.sh`で`ota/record/de12dd6.bin`を公開し、`request_ota.py`で配信を許可した。
  16:39:06にOTAを取得し、16:39:21に`fw_version=de12dd6`(`session_id=40`)で起動した。
  ビルドに取り込まれた`Uploader.cpp`にv3.4.3の修正が入っていることを確かめてから公開した。
- `terraform apply`は0 add/4 change/0 destroyで、Lambda 4本のコード差し替えだけだった。
  16:40:21に反映された。

## apply前後の起動時刻

- 16:39のOTA再起動は、apply前の旧ingestが旧式(`batch_start_us - uptime_us`)で処理した。
  台帳の`boot_epoch_us`は16:38:49になった(実際の起動は16:39:21)。
- 新式(受信時刻 − uptime)で計算すると約16:39:2xになり、旧式との差は±2分の閾値の内側に収まる。
  #103が注意していた「apply直後に1回だけ偽の再起動」は、今回は出ない見込みだった。
- watchdogは16:39のOTA再起動を1回通知するはずで、これは本物の再起動なので正しい。

## 確認したこと

- apply(16:40:21)の後に出た「再起動を検知」は16:43の1回だけ(起動時刻16:38:49)。OTAによる
  本物の再起動である。そこから16:58までの15分間、誤報は出ていない。台帳の`boot_epoch_us`と
  `boot_epoch_notified_us`は16:38:49で一致したまま動いていない。
- 実機は`de12dd6`で、30秒ごとの`batch enqueue`・`flags=0x0003`(PPSロック・GNSS fix)・spill 0件で
  安定している。

## 別件として残ったこと: 遅れて届いたバッチでRoCoF通知が大量に出た

16:00〜16:06に、detectがRoCoFを約20件、周波数逸脱(11/30 01:02、50.159Hz)を1件通知した。
検知時刻は、spillから遅れて届いた11/29 19:22と11/30 04:58〜05:30(2〜4分おき)、それと再起動直後の
16:00〜16:06である。系統の実際の乱れより、旧版v3.1.0でspill満杯時に`enqueue()`のたびに全件探索が
走り、計測が乱れた区間を拾った疑いが強い。ただしDISCONTINUITYが立ったバッチはdetectが判定から
外すはずなので、なぜ通知に至ったかは未確認である。今回の配信とは別件として扱う。

## PR #101へのレビュー(Namazu側から)への対応

- **v3.4.0で送る順序が変わる件**: PR本文の根拠は「S3のキーは測定時刻で決まるので保存結果は
  変わらない」だけで、保存の話しかしていなかった。detectは受信順の1つ前(`prev_batch_key`)を
  引くので、受信順が測定順からずれると隣でないバッチを引く。ただし`_boundary_tail`(間隔が
  nominal_dtの0.5〜2倍)と`record_cadence_error`(比率0.5〜1.5倍)がそれを弾くので、誤判定には
  ならない(コードで確認した)。RAM優先の送信順はv3.4.0以前からあったので、新しく生じた問題でもない。
- **v3.3.0のタイムアウト短縮**: 根拠に挙げた「ingestの実行時間」は的外れだった。足りるかを
  決めるのはESP32側のTLSハンドシェイク時間と回線のRTTである。Namazuはv3.3.0以降この既定値で
  動いていてハンドシェイクのタイムアウトは出ておらず、短くするのはtask watchdogに対して安全側でもある。
  結論(既定値のまま使う)は変わらない。
- **`docs/batch-uplink.md`冒頭の古い記述**: 見出しの日付と、v3.1.0を現在のpinの説明のように
  読める段落を刈り込んだ。
- **`lambda/tests`を古いPython版で回していた件**: `.venv`のbatch_uplinkがv3.1.0より前のまま
  だった。v3.4.3へ揃え、167件が通ることを確認した。Lambdaの同梱物は`build_lambda.sh`がタグから
  取るので、こちらは元から正しい版だった。
- PR #101〜#104の概要欄も、根拠の書き直しと済んだ項目のチェックで更新した。
