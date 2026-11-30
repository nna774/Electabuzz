# OTA更新

ファームの無線更新。2026-08-09に実装した。**NVS化・テレメトリ・pull型OTA本体・
DynamoDBトリガー・`/devices`・ダッシュボードの版数表示まで、全経路を実機・
実クラウドで確認済み**（→ [log/2026-08-09-ota-hardware-deploy.md](log/2026-08-09-ota-hardware-deploy.md)、
[log/2026-08-09-ota-devices-table-live-test.md](log/2026-08-09-ota-devices-table-live-test.md)）。
firmware全テスト・`pio run`全env(s3/gridfreqtest/record/provision)・
lambdaテストも全緑。

着手理由は「開発中に何度もUSBで挿し直すのが面倒になった」で、
[open-questions.md](open-questions.md)が定めていた着手条件そのもの。
Namazu(`../NamazuHaUrokoGaNai`)は同じ動機でOTAを実装しているが、あちらは
複数台の無人運用（外出先からの更新、watchdogによる停滞検知、DynamoDBの
`pending_ota_version`によるデバイス単位のロールアウト）を前提にしている。
Electabuzzは実機1台・2号機の予定なし・watchdog/生存台帳が未着手
（→ [progress.md](progress.md)「現在の状態」）なので、**トリガー機構は
大幅に簡略化した**（→ 3章）。設計判断そのもの（pull型・NVS化・ルートCA
埋め込み）はNamazuを踏襲するが、配線・パーティション・トリガーは
Electabuzz側で決め直した。

## 0. クイックリファレンス（実際に配る時はここだけ読めばいい）

**きれいなworktree（mainから素朴に切った、untrackedファイルも変更も無い状態）で
ビルドすること。** リポジトリ直下に`memo.md`等の無関係なuntrackedファイルが
あるだけでも`git status --porcelain`がdirtyと判定し、配布版数が`<hash>-dirty`
になる（動作は変わらないが、後から見た時に「本当にこの内容か」を素直に信じられ
なくなる。2026-08-15、GNSSアンテナ向き検証の生キャプチャログが作業ツリー直下に
残っていたせいで`--allow-dirty`を使う羽目になった——Namazu側で2026-08-11に
踏んだのと同じ落とし穴）。`EnterWorktree`等で新しいworktreeを切れば
untrackedファイルを一切引き継がないので、`--allow-dirty`無しで素直に通る
（→ Namazu `docs/ota.md`§0）。

```bash
# 1. きれいなworktreeで確認（念のため）
git status --short   # 何も出なければOK

# 2. ビルド・S3公開（gitの短縮hashがそのまま配布バージョンになる）
tools/publish_ota.sh
#   最後に「python tools/request_ota.py request <device_id> <version>」が出力される

# 3. デバイスに許可を出す(実機1台構成なのでdevice_id=1固定)
.venv/bin/python tools/request_ota.py request 1 <version> --yes
#   --yes を付けないと確認プロンプトで止まる(非対話実行では必須)

# 4. 反映待ち・確認（バッチ送信のたびに照合するので数十秒〜数分かかる）
.venv/bin/python tools/request_ota.py list
#   pending_ota_versionが消え、fw_versionが指定バージョンに変われば成功
```

## 1. 採用した方式: HTTPSプル型のみ（push型は作らない）

Namazuは§2でLAN内push(ArduinoOTA)、§7でHTTPSプル型の両方を実装しているが、
Electabuzzは**プル型だけ**を実装した。理由は検討時に実機で確認済みの制約
——このデバイスが繋がる家庭内WiFi(`unnamed_network_g`)はNamazu側で
**VLAN間のクライアント分離**が確認されており(ICMPは通るがespotaのUDP招待
(ポート3232)には無応答)、push型を実装しても母艦から直接は届かない
（→ Namazuの`docs/ota.md`§5「ネットワーク分離」）。同じネットワークに
Electabuzzの実機も置く予定なので、push型を作るコストが実益に見合わない。

## 2. 土台の棚卸し

| 項目 | 状態 |
|------|------|
| パーティション | `board_build.partitions = default_16MB.csv`（既定のまま、変更不要）。`nvs`(0x5000)・`otadata`(0x2000)・`app0`/`app1`(各0x640000=6.25MB)・`spiffs`(0x360000)を最初から持つOTA対応レイアウトだった |
| 実装後のファームサイズ | `firmware.bin`(env:record)約987KB。スロット(6.25MB)の15.1%、余裕は十分 |
| LittleFS(spiffs) | appパーティションとは別領域なので、OTAしても`/gfrq_spill`の退避バッチは消えない |
| 失敗の検知 | **`lambda/watchdog/`の停滞検知(`lambda/common/ota_watch.py`)がある**（2026-08-16実装、→ [log/2026-08-16-watchdog-implementation.md](log/2026-08-16-watchdog-implementation.md)）。許可してから既定30分解消しなければSlack通知する。原因(証明書検証失敗・ネットワーク不調等)までは分からないので、詳細確認には引き続き`tools/publish_ota.sh`実行者がシリアルログを見る運用も残る |

## 3. トリガー: バッチ送信レスポンスへの便乗（デバイス生存台帳・DynamoDB）

Namazuの「バッチ送信レスポンスへの便乗」パターンをそのまま踏襲する。
**当初はterraformの環境変数(`ota_target_version`)で配信対象を持つ設計にした
が、配信のたびにterraform applyを要求するのは大袈裟と判明し、Namazuと同じ
DynamoDBの`pending_ota_version`方式に切り替えた**（2026-08-09、実機で
terraform var方式を1回動かした直後に判断を覆した。経緯は
[log/2026-08-09-ota-devices-table.md](log/2026-08-09-ota-devices-table.md)）。
併せて、ダッシュボードで現在のビルド版数を見たいという要望もあり、
`NAMZ_DEVICES_TABLE`(デバイス生存台帳)を新設して両方を一度に満たした。

台帳の書き手・読み手はNamazuと共有の`batch_uplink.devices`モジュール
（`record_batch()`/`get_device()`/`list_devices()`）。`pending_ota_version`
自体の達成検知・解放はプロジェクト固有の概念なので、Namazuの
`lambda/common/ota_watch.py`と同じ考え方で`lambda/ota_target.py`に
持つ（共有ライブラリには置かない）。

```
tools/request_ota.py request <device_id> <version>
        ↓ DynamoDB(electabuzz-devices)の pending_ota_version を直接更新
ingestが毎バッチPOSTのレスポンスへ便乗
レスポンスヘッダ X-Elbz-Ota-Version: <version>
        ↓ Uploader::lastResponseHeaderValue()で読む(batch-uplink v1.6.0の既存API)
ファームがELBZ_FW_VERSIONと比較、不一致なら取得・書き込み
```

**消費しない。** Namazuの`pending_ota_version`と同じく「あるべき状態」として
扱うので、ingestはこのヘッダを、ファームのビルドバージョンと一致するまで
返し続ける。一致を検出したら(`ota_target.reached_target()`)、ingestが自分で
`pending_ota_version`を解放する——さもないと達成後も台帳に残り続け、将来
watchdogを立てた時に「達成済みなのに停滞」と誤検知する種になる。
取得・書き込み失敗時の自然なリトライにもなる。

配信を止める/戻すのも同じ経路——`tools/request_ota.py cancel <device_id>`、
または`request`を別バージョンで打ち直す。

**watchdogによる停滞検知は`lambda/common/ota_watch.py`にある**（2026-08-16、
Namazuの同名モジュールをほぼ無改造で移植。→ [log/2026-08-16-watchdog-implementation.md](log/2026-08-16-watchdog-implementation.md)）。
Namazuと同じく「証明書検証失敗のような問題が起きても、デバイスは黙って
バックオフ・リトライを繰り返すだけになる」ことへの保険。原因までは分からない
ので、詳細確認には引き続き`tools/request_ota.py list`での照会やシリアルログの
直接確認が要る。

### テレメトリ: ビルド版数・空きヒープ・稼働時間も同じ便乗で送る

OTAのトリガーに使う`extraRequestHeaderNames`機構は、他の運用情報を運ぶのにも
そのまま使える。GFRQのワイヤ形式(`testdata/gfrq_v1_golden.hex`で固定された
契約)には手を入れず、HTTPヘッダという別チャネルで運ぶ:

| ヘッダ | 内容 | 用途 |
|---|---|---|
| `X-Elbz-Fw-Version` | `ELBZ_FW_VERSION`(ビルド時のgit短縮hash) | 生存台帳の`fw_version`として保存。ダッシュボードの`/devices`表示・OTA達成判定に使う |
| `X-Elbz-Heap-Free` | `ESP.getFreeHeap()` | 実機の健全性の粗い指標 |
| `X-Elbz-Uptime-Us` | `esp_timer_get_time()`の生値 | ingestが`受信時刻 - uptime_us`で起動時刻(`boot_epoch_us`)を逆算し、再起動検知に使う(→ [cloud.md](cloud.md)「watchdog」) |

`fw_version`は生存台帳(DynamoDB)へ保存し、`api`の`/devices`・ダッシュボード
から見える。heap/uptimeは台帳スキーマに含めておらず、ingestがCloudWatch
ログへ出すだけ(`_log_telemetry()`)——**OTAロールアウトを手元で見守る時の
可観測性のためだけ**の実装で、恒久的なダッシュボード表示は想定していない。

## 4. バイナリの秘密情報の分離（NVS化）

Namazuと同じ理由で必要——`ota/record/<version>.bin`をCloudFrontで公開する
設計は、バイナリに平文の秘密が焼き込まれていると成立しない。公開した瞬間、
その1台の家WiFiパスワードと投稿用HMAC鍵を世界に漏らすことになる。

旧`firmware/src/secrets.h`（WiFi SSID/パス・`kDeviceId`・`kHmacSecret`・
`kIngestUrl`）は、main.cppからは完全に切り離した。**secrets.hを読むのは
`provision_main.cpp`(`[env:provision]`)だけ**にした:

```bash
pio run -e provision -t upload --upload-port <USBポート>  # NVSへ書く(初回のみ)
pio run -e record -t upload --upload-port <USBポート>     # 続けて通常のfirmwareを焼く
```

`firmware/lib/DeviceIdentity/`がNVS(`Preferences`、namespace`"electabuzz"`
——`session_id`と同じnamespaceに同居させている)の読み書きを担う。
`main.cpp`は起動時に`loadDeviceIdentity()`を呼び、`deviceId`/`wifiSsid`/
`hmacSecret`/`ingestUrl`のいずれかが空なら**測定・送信を一切開始せず
起動時ログを出し続けて停止する**（Namazuと同じ「不定な状態で動かさない」
方針）。この停止チェックは`NAMZ_GRIDFREQ_RECORD`(実運用)だけでなく、
既定env(`s3`、fs実測soak)にもかかっている——どちらもWiFi接続にNVSの
identityを使うため。`NAMZ_GRIDFREQ_TEST`(WiFi不使用)は対象外。

**`kOtaBaseUrl`(ダッシュボード配信のCloudFront URL)はNVSに置いていない。**
秘密ではなく公開URL(ダッシュボード自体が認証なし公開)で、デバイス個体差
ではなくデプロイ差に属する値だからだ。`firmware/src/config.h`に
コンパイル時定数として直接書いてある。ダッシュボードのCloudFront
distributionを作り直すとURLが変わるので、その時だけ更新が要る。

`secrets.h`自体のフィールドは変えていない（`kWifiSsid`/`kWifiPass`/
`kDeviceId`/`kHmacSecret`/`kIngestUrl`のまま）。単一デバイス構成なので
Namazuの`tools/provision_device.py`/`devices.json`のような複数デバイス
向けの生成ツールは作らず、`secrets.h`をそのまま`provision_main.cpp`が
includeする。

## 5. バージョン識別: ビルド時にgit短縮hashを埋め込む

`firmware/get_fw_version.py`(extra_script)が`git rev-parse --short HEAD`を
`ELBZ_FW_VERSION`へ注入する(Namazuの`get_fw_version.py`と同じ設計)。
作業ツリーが汚れていたら`-dirty`サフィックスを付け、未コミット状態を
配布版として掴む事故に気付けるようにする。起動シリアルログにも出す。

## 6. 配布物: 既存ダッシュボードのS3+CloudFrontに相乗り

新規ドメイン/ACM証明書を作らず、ダッシュボード配信で使っている既存の
S3バケット(`aws_s3_bucket.dashboard`)+CloudFrontに`ota/`プレフィックスで
相乗りする。

```
ota/record/<version>.bin      # 例: ota/record/a1b2c3d.bin
ota/record/<version>.sha256   # 運用者が手元で照合する用（ファームは未検証）
```

`record`は固定（Electabuzzはボード・センサ構成が1種類だけなので、
Namazuの`esp32dev`/`adxl355`のようなenv振り分けは要らない）。
`tools/publish_ota.sh`でビルド〜アップロードまで行う（作業ツリーが
汚れていたら既定で拒否、`--allow-dirty`で強制可）。

**ダッシュボードデプロイの`aws s3 sync`に`--delete`を付けるな。**
同じバケットに`ota/`が同居しているため、`--delete`はローカルの
`dashboard/`に存在しない`ota/`以下を削除対象と見なし、配信中のファーム
一式を巻き込んで消す(→ [../dashboard/README.md](../dashboard/README.md)
「デプロイ」節、2026-08-15に実際に事故った)。

## 7. ダウンロード: HTTPUpdate + TLS検証はルートCA埋め込み

Arduino-ESP32の`HTTPUpdate`(`httpUpdate.update(client, url)`。内部は
`WiFiClientSecure`+`HTTPClient`、書き込みは`Update.h`)を使う。
`rebootOnUpdate(false)`にして再起動は呼び出し側で制御する。

TLS検証は`openssl s_client -showcerts`でダッシュボードのCloudFront
(`d749zv0enwqn1.cloudfront.net`)の証明書チェーンを実際に確認した:
`*.cloudfront.net` -> `Amazon RSA 2048 M01` -> `Amazon Root CA 1`。
Namazuが実機で確認したチェーンと同じだったので、同じ`amazon_root_ca1.pem`
をそのまま`firmware/certs/`にコピーし、`board_build.embed_txtfiles`で
リンク、`WiFiClientSecure::setCACert()`で明示検証する。Namazuは
ESP-IDFの低レベルAPIや既定CAバンドル検証が実機で失敗した経緯があり
(`docs/ota.md`(Namazu側)§7参照)、その教訓を先取りして最初からこの方式にした。

### 安全な停止シーケンス: RAMキューの退避のみ（測定タイマー停止は不要）

Namazuは100Hzサンプリングをesp_timerの周期タイマーで駆動しており、フラッシュ
書き込み中のキャッシュ無効化(両コアの命令フェッチ停止)でタイマー割り込みを
確実に取りこぼすため、`esp_timer_stop()`→タスクウォッチドッグ登録解除→
再開、という手順が要った。**Electabuzzにはそのどちらも無い**——I2Sは
DMA駆動の連続読み出し(`i2sTask`、Core1)で、タイマー割り込みではない。
タスクウォッチドッグも登録していない(`esp_task_wdt_add()`を呼ぶ箇所が無い)。
フラッシュ書き込み中にDMAが取りこぼしても、既存の`pumpI2s()`のオーバー
フロー検出が`GfrqFlagDiscontinuity`として正直に申告する仕組みがそのまま
効く(→ [storage.md](storage.md)の「測れなかった区間を測れたように見せない」
不変条件)。**新しく作る必要があったのはRAMキューの退避だけ**——
`ESP.restart()`で送信待ちのバッチが消えないよう、`gUploader->flushToSpill()`
(batch-uplink v1.4.0で追加済み、Electabuzzは既に`v1.6.0`をpin)を
OTA開始前に呼ぶ(`flushBeforeOta()`)。

### 失敗時のバックオフ

Namazuが実機で踏んだ「バックオフ無しだとloop周期ごとに取得を再試行し、
安全停止処理が走り続けて実測に影響する」不具合を、最初からバックオフ
(`kOtaRetryBackoffUs`=60秒、`config.h`)込みで実装した。時刻源は
`esp_timer_get_time()`(int64 us)——Namazuが踏んだ`millis()`(uint32、
約49.7日で折り返す)の境界バグを最初から回避している。

## 8. 未決事項・既知の割り切り

- **pull型OTA本体(バイナリ取得〜書き込み〜再起動)、DynamoDB方式でのトリガー、
  `/devices`、ダッシュボードの版数表示——全経路を2026-08-09に実機・実クラウドで
  確認済み。** `tools/publish_ota.sh`→`tools/request_ota.py request`→取得・
  書き込み・再起動・新バージョンでの起動・DynamoDBの`pending_ota_version`自動解放・
  ダッシュボードでの「ビルド版数」表示まで一通り成功した（→
  [log/2026-08-09-ota-devices-table-live-test.md](log/2026-08-09-ota-devices-table-live-test.md)）。
  ダッシュボードは`terraform apply`と別に`aws s3 sync`+CloudFront invalidationの
  デプロイが要る点を実際に踏んで確認した（→ [dashboard/README.md](../dashboard/README.md)）。
- **ロールバックは実装していない。** Arduino coreの既定ビルドは
  `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE`が入っておらず、新イメージは
  書けた時点で有効扱いになる。最後の砦は物理アクセス(Namazuと同じ判断)。
- **`.sha256`との突き合わせはファーム側では実装していない。** `HTTPUpdate`
  (`Update.h`)自身がESP32イメージのマジック・チェックサムを検証するのと、
  TLS検証で「正規のCloudFrontから来た完全なデータ」であることは担保できる。
  `.sha256`は`publish_ota.sh`が生成し運用者が手元で目視確認する用途に留めた
  (Namazuと同じ割り切り)。
- **停滞検知(watchdog)は`lambda/common/ota_watch.py`にある**(2026-08-16、→ 3章)。
- **再起動検知(`boot_epoch_us`の逆算)も`lambda/common/reboot_watch.py`にある**
  (2026-08-16)。uptimeヘッダからの逆算・生存台帳への記録・watchdogによる
  変化検知通知まで実装済み(→ [log/2026-08-16-watchdog-implementation.md](log/2026-08-16-watchdog-implementation.md))。
  `X-Elbz-Reset-Reason`相当のヘッダはfirmware側が未対応のまま。
