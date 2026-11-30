"""detect Lambda のハンドラレベルテスト。

しきい値判定そのものはgrid_detect.analyzeの純粋関数テストで確認済みなので、
ここでは「配線が正しいか」(S3イベントからkeyを拾い、新規セッションだけ通知するか)
だけを見る。S3・DynamoDBには触れない——`wire_gridfreq.parse`・
`devices.get_device`・`grid_events.record`・`notify.from_env`をすべて差し替える。
"""

from __future__ import annotations

from conftest import load_handler

from wire_gridfreq import Batch, Header, Record

DEVICE_ID = 1


class FakeNotifier:
    def __init__(self):
        self.calls = []

    def notify(self, title, text, fields=None, **kw):
        self.calls.append({"title": title, "text": text, "fields": fields})


class FakeBody:
    def __init__(self, data: bytes = b""):
        self._data = data

    def read(self) -> bytes:
        return self._data


def _header(**kw):
    base = dict(
        version=1, record_format=0, header_len=64, batch_start_us=0,
        device_id=DEVICE_ID, record_count=3, record_rate_mhz=1000,
        session_id=1, f_nominal_mhz=50_000, fs_measured_uhz=48_000_000_000,
        tb_obs_count=0, tb_residual_ns=0, flags=0, timebase_source=2,
        soc_temp_c=25, crc32=0,
    )
    base.update(kw)
    return Header(**base)


def _batch_with_freq_deviation() -> Batch:
    """3レコード連続で+0.3Hz逸脱するバッチ(hold=3ちょうどで検知される)。"""
    cycles = 0.0
    records = []
    for f in (50.3, 50.3, 50.3):
        cycles += f
        records.append(Record(cycles_q16=int(round(cycles * 65536)), v_rms_mv=10_300, flags=0))
    # samples_from_batchesは最初のレコードの周波数を計算できない(直前の点が無い)ので、
    # 先頭にダミーの1レコードを足して3件の逸脱runを確保する。
    records = [Record(cycles_q16=0, v_rms_mv=10_300, flags=0)] + records
    return Batch(header=_header(record_count=len(records)), records=tuple(records))


def _handler(monkeypatch):
    h = load_handler("detect")
    monkeypatch.setenv("ELBZ_BUCKET", "elbz-test-bucket")
    monkeypatch.setattr(h.s3, "get_object", lambda Bucket, Key: {"Body": FakeBody(b"dummy")})
    monkeypatch.setattr(h.devices, "get_device", lambda device_id: None)  # 直前バッチ無し
    fake_notifier = FakeNotifier()
    monkeypatch.setattr(h.notify, "from_env", lambda: fake_notifier)
    return h, fake_notifier


def _event(key="series/2026/08/17/00/0001-00000000001000000000.bin"):
    return {"Records": [{"s3": {"object": {"key": key}}}]}


def test_new_detection_notifies_once(monkeypatch):
    h, fake = _handler(monkeypatch)
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: _batch_with_freq_deviation())
    recorded = []
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            recorded.append((device_id, event_type, onset, last, peak)),
                            (f"{device_id:04d}-{event_type}-0", True))[1])

    h.handler(_event(), None)

    assert len(fake.calls) == 1
    assert fake.calls[0]["title"] == "周波数逸脱を検知"
    assert recorded and recorded[0][1] == "freq_deviation"


def test_continuing_session_does_not_renotify(monkeypatch):
    h, fake = _handler(monkeypatch)
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: _batch_with_freq_deviation())
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            f"{device_id:04d}-{event_type}-0", False))  # 既存セッションへの延長

    h.handler(_event(), None)

    assert fake.calls == []


def _tail(h, cur_header):
    prev = h._fetch_prev_batch("elbz-test-bucket", cur_header)
    return h._boundary_tail(prev, cur_header) if prev is not None else None


def test_prev_boundary_sample_batch_uses_devices_prev_key(monkeypatch):
    """生存台帳のprev_batch_keyをGetItemで読み、get_object一発で直前バッチの
    末尾レコードを取れることを確認する(→ ListObjectsV2を置き換えた変更)。"""
    h = load_handler("detect")
    monkeypatch.setenv("ELBZ_BUCKET", "elbz-test-bucket")
    prev_batch = Batch(header=_header(batch_start_us=0, record_count=2), records=(
        Record(cycles_q16=0, v_rms_mv=10_300, flags=0),
        Record(cycles_q16=65536, v_rms_mv=10_300, flags=0),
    ))
    seen_keys = []
    monkeypatch.setattr(h.devices, "get_device",
                        lambda device_id: {"prev_batch_key": "series/2026/08/23/00/0001-x.bin"})
    monkeypatch.setattr(h.s3, "get_object",
                        lambda Bucket, Key: (seen_keys.append(Key), {"Body": FakeBody(b"dummy")})[1])
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: prev_batch)

    cur_header = _header(batch_start_us=2_000_000, record_count=1)
    tail = _tail(h, cur_header)

    assert seen_keys == ["series/2026/08/23/00/0001-x.bin"]
    assert tail is not None
    # 直前バッチが境界レコード数より短ければ、あるだけ返す
    assert tail.header.record_count == 2
    assert tail.records == prev_batch.records
    assert tail.timestamps_us() == prev_batch.timestamps_us()


def test_prev_boundary_tail_takes_last_context_records(monkeypatch):
    h = load_handler("detect")
    monkeypatch.setenv("ELBZ_BUCKET", "elbz-test-bucket")
    records = tuple(Record(cycles_q16=i * 65536 * 50, v_rms_mv=10_300, flags=0) for i in range(30))
    prev_batch = Batch(header=_header(batch_start_us=0, record_count=30), records=records)
    monkeypatch.setattr(h.devices, "get_device",
                        lambda device_id: {"prev_batch_key": "series/2026/08/23/00/0001-x.bin"})
    monkeypatch.setattr(h.s3, "get_object", lambda Bucket, Key: {"Body": FakeBody(b"dummy")})
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: prev_batch)

    tail = _tail(h, _header(batch_start_us=30_000_000, record_count=30))

    k = h.grid_detect.ROCOF_CONTEXT_RECORDS
    assert tail.records == records[-k:]
    assert tail.timestamps_us() == prev_batch.timestamps_us()[-k:]


def test_prev_boundary_sample_batch_none_when_no_prev_key(monkeypatch):
    h = load_handler("detect")
    monkeypatch.setenv("ELBZ_BUCKET", "elbz-test-bucket")
    monkeypatch.setattr(h.devices, "get_device", lambda device_id: {})  # prev_batch_key無し

    tail = _tail(h, _header(batch_start_us=2_000_000))

    assert tail is None


def test_prev_boundary_sample_batch_rejects_stale_two_batches_back(monkeypatch):
    """レビュー指摘(2026-08-23): ingestのS3 PUT(detect起動)とdevices.record_batchの
    書き込み順序次第で、prev_batch_keyがこのバッチぶんにまだ更新されておらず、
    1つ前(N-1)ではなくさらに1つ古い(N-2)キーを指すことがありうる。N-2も現在の
    バッチより過去であることに変わりは無いので、「未来/同時刻でないか」だけの
    判定では弾けない——直前バッチとして妥当な間隔(nominal_dtの0.5〜2倍)かどうかで
    弾けることを確認する(直さないと、電圧異常判定には周波数側のようなdt_actual
    ガードが無いため、約1バッチ分の欠測を挟んだ連続runとして誤検知しうる)。"""
    h = load_handler("detect")
    monkeypatch.setenv("ELBZ_BUCKET", "elbz-test-bucket")
    # N-2のバッチ: 現在のバッチ(31秒時点)よりずっと前(0秒)に終わっている
    stale_prev = Batch(header=_header(batch_start_us=0, record_count=1),
                       records=(Record(cycles_q16=0, v_rms_mv=10_300, flags=0),))
    monkeypatch.setattr(h.devices, "get_device",
                        lambda device_id: {"prev_batch_key": "series/2026/08/23/00/0001-x.bin"})
    monkeypatch.setattr(h.s3, "get_object", lambda Bucket, Key: {"Body": FakeBody(b"dummy")})
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: stale_prev)

    cur_header = _header(batch_start_us=31_000_000, record_count=1)
    tail = _tail(h, cur_header)

    assert tail is None


def test_prev_boundary_sample_batch_rejects_future_prev(monkeypatch):
    """prev_batch_keyが現在のバッチと同時刻以降を指す(通常起きないはずの)異常系。"""
    h = load_handler("detect")
    monkeypatch.setenv("ELBZ_BUCKET", "elbz-test-bucket")
    future_prev = Batch(header=_header(batch_start_us=5_000_000, record_count=1),
                        records=(Record(cycles_q16=0, v_rms_mv=10_300, flags=0),))
    monkeypatch.setattr(h.devices, "get_device",
                        lambda device_id: {"prev_batch_key": "series/2026/08/23/00/0001-x.bin"})
    monkeypatch.setattr(h.s3, "get_object", lambda Bucket, Key: {"Body": FakeBody(b"dummy")})
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: future_prev)

    cur_header = _header(batch_start_us=1_000_000, record_count=1)
    tail = _tail(h, cur_header)

    assert tail is None


def test_non_series_key_is_ignored(monkeypatch):
    h, fake = _handler(monkeypatch)
    called = []
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: called.append(1))

    h.handler(_event(key="bad/2026/08/17/0001-x.bin"), None)

    assert not called
    assert fake.calls == []


def test_notify_event_field_links_to_dashboard_graph(monkeypatch):
    """通知の「イベント」欄は、そのイベントが収まる範囲でグラフを開けるSlack mrkdwn
    リンクになる(→ dashboard/app.jsのeventViewWindow()と同じ式をhandler側で複製、
    docs/cloud.md「detect」)。"""
    h, fake = _handler(monkeypatch)
    monkeypatch.setenv("NAMZ_DASHBOARD_URL", "https://dash.example/")
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: _batch_with_freq_deviation())
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            (f"{device_id:04d}-{event_type}-0", True)))

    h.handler(_event(), None)

    assert len(fake.calls) == 1
    field = fake.calls[0]["fields"]["グラフ"]
    assert field.startswith("<https://dash.example/#live?m=")
    assert field.endswith("|0001-freq_deviation-0>")


def test_event_link_without_dashboard_url_falls_back_to_plain_id(monkeypatch):
    h, fake = _handler(monkeypatch)
    monkeypatch.delenv("NAMZ_DASHBOARD_URL", raising=False)
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: _batch_with_freq_deviation())
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            (f"{device_id:04d}-{event_type}-0", True)))

    h.handler(_event(), None)

    assert fake.calls[0]["fields"]["グラフ"] == "0001-freq_deviation-0"


def test_event_view_window_matches_dashboard_presets():
    """dashboard/app.jsのEVENT_VIEW_MINUTES([1, 5, 15, 30])・eventViewWindow()の式と
    一致することを、短い/長いイベントの両端で確認する。"""
    h = load_handler("detect")

    # 短いイベント(1秒未満): 余白は最低30秒なので (1 + 30*2)/60 = ~1.03分 -> 5分プリセットに丸まる
    minutes, end_sec = h._event_view_window(onset_us=0, last_us=500_000)
    assert minutes == 5
    assert end_sec == 31  # ceil(0.5 + 30)

    # 長いイベント(200秒): 余白はduration*0.5=100秒、(200+200)/60 ≒ 6.7分 -> 15分プリセット
    minutes, end_sec = h._event_view_window(onset_us=0, last_us=200_000_000)
    assert minutes == 15
    assert end_sec == 300  # ceil(200 + 100)


def test_no_nominal_freq_skips_freq_deviation_but_keeps_others(monkeypatch):
    h, fake = _handler(monkeypatch)

    def batch():
        b = _batch_with_freq_deviation()
        return Batch(header=_header(record_count=len(b.records), f_nominal_mhz=0), records=b.records)

    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: batch())
    recorded_types = []
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            recorded_types.append(event_type),
                            (f"{device_id:04d}-{event_type}-0", True))[1])

    h.handler(_event(), None)

    assert "freq_deviation" not in recorded_types


def _steady_batch(*, start_us, n=30, session_id=1, flags=0, freq_hz=50.3, v_rms_mv=13_000):
    """公称1秒間隔・一定周波数・一定電圧のバッチ。既定値はどれもしきい値を超える。"""
    records = tuple(Record(cycles_q16=int(round(i * freq_hz * 65536)), v_rms_mv=v_rms_mv, flags=0)
                    for i in range(n))
    return Batch(header=_header(batch_start_us=start_us, record_count=n, session_id=session_id,
                                flags=flags), records=records)


def _handler_with_prev(monkeypatch, prev, cur):
    h, fake = _handler(monkeypatch)
    monkeypatch.setattr(h.devices, "get_device",
                        lambda device_id: {"prev_batch_key": "series/prev.bin"})
    monkeypatch.setattr(h.s3, "get_object",
                        lambda Bucket, Key: {"Body": FakeBody(b"prev" if Key == "series/prev.bin" else b"cur")})
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: prev if body == b"prev" else cur)
    recorded = []
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            recorded.append((event_type, peak)),
                            (f"{device_id:04d}-{event_type}-0", True))[1])
    return h, fake, recorded


def test_record_cadence_error_replaces_grid_detections(monkeypatch):
    """2026-09-27〜の実機事例: 30レコードのバッチが実時間30.127秒ごとに来ていた。
    記録窓が公称より長いので周波数・電圧の逸脱は偽物で、故障だけを記録する。"""
    prev = _steady_batch(start_us=0)
    cur = _steady_batch(start_us=30_127_000)
    h, fake, recorded = _handler_with_prev(monkeypatch, prev, cur)

    h.handler(_event(), None)

    assert [e for e, _ in recorded] == ["record_cadence"]
    assert abs(recorded[0][1] - 127_000 / 30_000_000) < 1e-9
    assert fake.calls[0]["title"] == "記録間隔の異常を検知(測定器側の故障)"


def test_healthy_cadence_keeps_grid_detections(monkeypatch):
    prev = _steady_batch(start_us=0)
    cur = _steady_batch(start_us=30_000_500)  # 17ppm。健全時の実測範囲
    h, fake, recorded = _handler_with_prev(monkeypatch, prev, cur)

    h.handler(_event(), None)

    kinds = {e for e, _ in recorded}
    assert "record_cadence" not in kinds
    assert "freq_deviation" in kinds


def test_voltage_anomaly_is_not_detected_by_default(monkeypatch):
    prev = _steady_batch(start_us=0, freq_hz=50.0)
    cur = _steady_batch(start_us=30_000_000, freq_hz=50.0)
    h, fake, recorded = _handler_with_prev(monkeypatch, prev, cur)

    h.handler(_event(), None)

    assert recorded == []
    assert fake.calls == []


def test_voltage_anomaly_is_detected_when_enabled(monkeypatch):
    prev = _steady_batch(start_us=0, freq_hz=50.0)
    cur = _steady_batch(start_us=30_000_000, freq_hz=50.0)
    h, fake, recorded = _handler_with_prev(monkeypatch, prev, cur)
    monkeypatch.setattr(h, "VOLTAGE_DETECT_ENABLED", True)

    h.handler(_event(), None)

    assert [e for e, _ in recorded] == ["voltage_anomaly"]
    assert "電圧が基準より *26.2% 高い*" in fake.calls[0]["text"]


def test_freq_deviation_text_shows_direction_and_value(monkeypatch):
    h, fake = _handler(monkeypatch)
    monkeypatch.setattr(h.wire_gridfreq, "parse", lambda body: _batch_with_freq_deviation())
    monkeypatch.setattr(h.grid_events, "record",
                        lambda device_id, event_type, onset, last, peak: (
                            f"{device_id:04d}-{event_type}-0", True))

    h.handler(_event(), None)

    assert "周波数が公称50Hzより *300 mHz 高い*（50.300 Hz）" in fake.calls[0]["text"]
