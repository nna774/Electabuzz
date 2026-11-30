# batch-uplinkのmillis()一周で送信が止まった。「再起動しつづけている」通知は誤報だった

## 背景

2026-11-30朝から、watchdogが「デバイス再起動を検知」「デバイス欠測」「デバイス復帰」を
約15分ごとにSlackへ出し続けた。ユーザーから「今朝から再起動しつづけてる」と調査依頼が
あった。

## 分かったこと（時刻はJST）

ingestのCloudWatch Logsに残る`telemetry ... uptime_us=`(送信時点の稼働時間)と、
`series/`のバッチヘッダ(`session_id`)で確かめた。

| 時刻 | 状況 |
|---|---|
| 11/29 18:44:22 | 最後の正常送信。uptimeは**1193.046時間 = 2^32 ms(49.71日)ちょうど** |
| 18:44〜11/30 05:34 | 送信ゼロ（約11時間） |
| 11/30 05:34:33 | **実際の再起動はこの1回だけ**。`session_id`は30→31 |
| 05:47〜 | 約12.7分に1回しかloopが回らない劣化状態(下記)。`session_id`は31のまま |

### 送信停止の原因: batch-uplink v3.1.0のバックオフ判定

`Uploader::pump()`が`if (millis() < nextAttemptMs_) return false;`と直接比較していた。
一周の直前に`nextAttemptMs_`へ2^32近くの値が入り、`millis()`が0付近へ戻った瞬間から
次の一周まで約49.7日、一度も送信しなくなる。firmware本体の`millis()`はすべて
`static_cast<int32_t>(a - b)`の形で一周に耐えるので、踏んだのはbatch-uplink側だけだった。

Namazu(同じbatch-uplinkを使う。pinはv3.4.1で同じコードが残っていた)へ引き継ぎ、
Namazu側で[batch-uplink#31](https://github.com/nna774/batch-uplink/pull/31)として直し
**v3.4.2**を切ってもらった。差の符号で比べる`batch_uplink::millisBefore()`に置き換え、
一周の境界値をホストテストで固定している。

### 「再起動を検知」は誤報

ingestは起動時刻を`boot_epoch_us = batch_start_us - uptime_us`で逆算している。
`uptime_us`は**送信時点**の値なので、送信遅延がある時は実際の起動時刻より遅延の分だけ早い値に
なる。劣化状態で遅延が13〜58分の間で揺れたため、逆算値が±2分の閾値を何度も跨ぎ、
そのたびに「再起動」と判定された。受信時刻から逆算すると05:34:33で一度も動いていない。
**この誤検知は今回は直していない**(受信時刻基準に変える案。Namazuの`device_meta.py`も同じ式)。

### 05:34以降の劣化（原因未確認）

- 送信は「3秒差の2本1組」が約12.7分間隔で届き、1本目のuptimeヘッダは12.7分前の値のまま。
  ヘッダは`pump()`の直前に書くので、`pump()`の1回が約12.7分ブロックしている計算になる。
- 計測タスクも同じ周期でしかバッチを作れていない(全バッチ`DISCONTINUITY`、ほぼ`NOMINAL`)。
  両コアが同時に止まっている形。
- 空きヒープは211KB→165KBへ減り、少しずつ減り続けている。

11時間ぶんのspill(LittleFS)を処理している局面と重なる。v3.1.0は最古のspillを探すのに
`File::openNextFile()`で全件を列挙しており、ファイル数に比例して重くヒープも断片化させる
問題があった(v3.4.0で修正済み)。症状とは合うが、シリアルログが無いので**未確認**。
v3.4.2への更新で一緒に入るので、まず上げて再現するかを見る。

## 決めたこと: pinをv3.1.0→v3.4.2へ上げる

間の版も一緒に入るので、各タグの注釈と差分を見てElectabuzzへの影響を確かめた。

- v3.2.0: Python側`devices.record_batch_fragments()`の追加のみ。Electabuzzは使わない。
- v3.3.0: 接続・TLSハンドシェイク・ヘッダ読み取りのタイムアウトを引数化。既定値は
  接続5s→3s、ハンドシェイク4s→3sへ短くなる。ingestのLambda実行時間は中央値約265msで
  余裕があるので、既定値のまま使う。
- v3.4.0: spillの列挙をopendir/readdir化。送る順序が厳密な最古順でなくなるが、S3のキーは
  測定開始時刻で決まる(`series_key()`)ので保存結果は変わらない。
- v3.4.1: `timesync::isSynced()`が「この起動でSNTP応答を受け取ったか」になる。
  `main.cpp`のNOMINALアンカーはソフトリセット直後に未検証のRTC時刻を掴まなくなるので、
  むしろ望ましい。
- v3.4.2: 今回の修正。

確認: ホストテスト3本(GridFreq/Timebase/Goertzel)、`pio run`の`s3`/`gridfreqtest`/`record`
(`provision`はworktreeに`secrets.h`が無いため未確認)、`lambda/tests` 164件。
ビルドに取り込まれた`Uploader.cpp`が`millisBefore()`を使っていることも確認した。
`.venv`のPython版batch_uplinkは更新していない(v3.1.0→v3.4.2でPython側は追加のみ)。

## 次にやること

- OTAで実機へ配る。次に一周するのは2027-01-19頃なので、それまでに。配った後に
  12.7分周期の劣化が消えるかを見る(消えなければシリアルログで原因を追う)。
- Lambda側(`build_lambda.sh`)の版も上げたので、次の`terraform apply`でv3.4.2が同梱される。
- ingestの再起動誤検知を受信時刻基準へ直す。
