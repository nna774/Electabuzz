"""grid_detect.analyze / samples_from_batches の純粋関数テスト（DynamoDB・Slackに触れない）。"""

import pytest

from common import grid_detect as gd
from wire_gridfreq import CYCLES_Q16_SCALE, Batch, BatchFlag, Header, Record


def _header(*, batch_start_us=0, session_id=1, record_count=3, flags=0, device_id=1):
    return Header(
        version=1, record_format=0, header_len=64, batch_start_us=batch_start_us,
        device_id=device_id, record_count=record_count, record_rate_mhz=1000,
        session_id=session_id, f_nominal_mhz=50_000, fs_measured_uhz=48_000_000_000,
        tb_obs_count=0, tb_residual_ns=0, flags=flags, timebase_source=2,
        soc_temp_c=25, crc32=0,
    )


def _batch(*, start_us, freqs_hz, session_id=1, flags=0, v_rms_mv=10_500):
    """cycles_q16をfreqs_hzから逆算して1秒刻みのバッチを作る(先頭の絶対値は0起点)。"""
    records = []
    cycles = 0.0
    for f in freqs_hz:
        cycles += f  # 1秒刻みなのでΔcycles = f
        records.append(Record(cycles_q16=int(round(cycles * CYCLES_Q16_SCALE)),
                               v_rms_mv=v_rms_mv, flags=0))
    h = _header(batch_start_us=start_us, session_id=session_id, record_count=len(records), flags=flags)
    return Batch(header=h, records=tuple(records))


# --- samples_from_batches ---

def test_freq_hz_recovered_from_cycles():
    b = _batch(start_us=0, freqs_hz=[50.0, 50.0, 50.02])
    samples = gd.samples_from_batches([b])
    assert samples[0].freq_hz is None  # 直前の点が無い最初のレコード
    assert samples[1].freq_hz == pytest.approx(50.0)
    assert samples[2].freq_hz == pytest.approx(50.02)


def test_discontinuity_batch_suppresses_freq_and_next_batch_first_record():
    b1 = _batch(start_us=0, freqs_hz=[50.0, 50.0], flags=int(BatchFlag.DISCONTINUITY))
    b2 = _batch(start_us=2_000_000, freqs_hz=[50.0, 50.0])
    samples = gd.samples_from_batches([b1, b2])
    assert all(s.freq_hz is None for s in samples[:2])  # discontinuityバッチ内は全てNone
    assert samples[2].freq_hz is None  # 次バッチの先頭も、直前の点を引き継げないのでNone
    assert samples[3].freq_hz is not None  # b2内部同士は普通に計算できる


def test_session_change_breaks_continuity():
    b1 = _batch(start_us=0, freqs_hz=[50.0, 50.0], session_id=1)
    b2 = _batch(start_us=2_000_000, freqs_hz=[50.0, 50.0], session_id=2)
    samples = gd.samples_from_batches([b1, b2])
    assert samples[2].freq_hz is None  # 再起動でセッションが変わった直後


def test_power_fail_flag_carried_per_record():
    b = _batch(start_us=0, freqs_hz=[50.0, 50.0], flags=int(BatchFlag.POWER_FAIL))
    samples = gd.samples_from_batches([b])
    assert all(s.power_fail for s in samples)


# --- analyze: 周波数逸脱 ---

THRESH = dict(
    f_nominal_hz=50.0, freq_dev_threshold_hz=0.1, freq_dev_hold_records=3,
    voltage_dev_fraction=0.1, voltage_dev_hold_records=3, nominal_v_rms_mv=10_500.0,
    rocof_threshold_hz_per_s=0.2,
)


def _samples(freqs, *, v=10_500, power_fail=False, start_us=0):
    return [gd.Sample(t_us=start_us + i * 1_000_000, freq_hz=f, v_rms_mv=v, power_fail=power_fail)
            for i, f in enumerate(freqs)]


def test_freq_deviation_detected_when_run_reaches_hold():
    samples = _samples([50.0, 50.2, 50.25, 50.3, 50.0])  # 3件連続で閾値(0.1Hz)超過
    dets = gd.analyze(samples, **THRESH)
    freq_dets = [d for d in dets if d.event_type == gd.FreqDeviation]
    assert len(freq_dets) == 1
    d = freq_dets[0]
    assert d.onset_us == 1_000_000 and d.last_us == 3_000_000
    assert d.peak_value == pytest.approx(0.3)


def test_freq_deviation_ignored_when_run_shorter_than_hold():
    samples = _samples([50.0, 50.2, 50.25, 50.0, 50.0])  # 2件だけ
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.FreqDeviation]


def test_freq_deviation_ignores_none_samples():
    samples = _samples([50.0, None, None, None, 50.0])
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.FreqDeviation]


def test_freq_deviation_skipped_when_nominal_undetermined():
    # f_nominal_mhz=0(未判別)。基準が無い以上、判定してはいけない
    # (→ docs/wire-format.md「測っていない値がもっともらしく記録されるのが最悪」)。
    samples = _samples([50.0, 50.0, 52.0, 52.0, 52.0, 50.0, 50.0])
    dets = gd.analyze(samples, **{**THRESH, "f_nominal_hz": 0.0})
    assert not [d for d in dets if d.event_type == gd.FreqDeviation]
    # RoCoF・電圧異常はf_nominalと無関係なので判定は継続する
    assert [d for d in dets if d.event_type == gd.RoCoF]


# --- analyze: RoCoF ---

def test_rocof_detected_on_large_jump():
    # 1秒で0.5Hz変化 > 閾値0.2Hz/s。前後の点で「切り欠きでない」と確かめられるよう両側に1点ずつ置く
    samples = _samples([50.0, 50.0, 50.5, 50.5])
    dets = gd.analyze(samples, **THRESH)
    rocof_dets = [d for d in dets if d.event_type == gd.RoCoF]
    assert len(rocof_dets) == 1
    assert rocof_dets[0].peak_value == pytest.approx(0.5)


def test_rocof_not_detected_under_threshold():
    samples = _samples([50.0, 50.1])  # 0.1Hz/s < 0.2Hz/s
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.RoCoF]


def test_rocof_ignores_one_record_notch():
    """2026-11-30の実機事例: DMAバッファの欠けで1レコードだけ0.4Hz落ちて翌秒に戻った。"""
    samples = _samples([49.994, 49.989, 49.600, 49.998, 49.999])
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.RoCoF]


def test_rocof_ignores_two_record_notch_with_small_first_step():
    """2026-11-30 16:01の実機事例: 50.052→49.970→49.720→50.043。"""
    samples = _samples([50.05, 50.052, 49.970, 49.720, 50.043, 50.042])
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.RoCoF]


def _samples_v(freqs, vs):
    return [gd.Sample(t_us=i * 1_000_000, freq_hz=f, v_rms_mv=v, power_fail=False)
            for i, (f, v) in enumerate(zip(freqs, vs))]


def test_rocof_ignores_notch_split_into_sub_threshold_steps_when_voltage_dips():
    """2026-11-30 04:58の実機事例: 落ちる側が-0.125・-0.08に分かれ、戻る側だけ+0.21。
    欠けたレコードは電圧が1点だけ半分近くに落ちている。"""
    samples = _samples_v([50.038, 50.041, 49.916, 49.837, 50.047, 50.047],
                         [10371, 10367, 5579, 10323, 10323, 10324])
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.RoCoF]


def test_rocof_kept_when_voltage_steps_down_and_stays():
    """電圧が段差で下がって戻らない(1点だけの落ち込みではない)なら欠けとみなさない。"""
    samples = _samples_v([50.0, 50.0, 50.5, 50.5, 50.5], [10500, 10500, 9000, 9000, 9000])
    dets = gd.analyze(samples, **THRESH)
    assert [d for d in dets if d.event_type == gd.RoCoF]


def test_rocof_not_judged_without_neighbours_to_confirm():
    # 先頭の点は左隣が無く、切り欠きかどうか確かめられない(2026-11-29 19:22の事例は
    # バッチ先頭の点が落ちていて、直前バッチの境界レコードが無かった)
    samples = _samples([None, 49.564, 49.954, 49.955])
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.RoCoF]


def test_rocof_last_pair_is_deferred_to_next_batch():
    """末尾のペアは次の点が無いので確かめられない。次のバッチが境界レコードを
    付けて評価し、前のバッチで評価済みのペアは数え直さない。"""
    prev = _batch(start_us=0, freqs_hz=[50.0, 50.0, 50.0, 50.0, 50.0, 50.5])
    dets_prev = gd.analyze(gd.samples_from_batches([prev]), **THRESH)
    assert not [d for d in dets_prev if d.event_type == gd.RoCoF]

    k = gd.ROCOF_CONTEXT_RECORDS
    tail_h = _header(batch_start_us=prev.timestamps_us()[-k], record_count=k)
    tail = Batch(header=tail_h, records=prev.records[-k:])
    cycles0 = prev.records[-1].cycles_q16 / CYCLES_Q16_SCALE
    recs = []
    c = cycles0
    for f in (50.5, 50.5, 50.5):
        c += f
        recs.append(Record(cycles_q16=int(round(c * CYCLES_Q16_SCALE)), v_rms_mv=10_500, flags=0))
    cur = Batch(header=_header(batch_start_us=6_000_000, record_count=3), records=tuple(recs))

    dets_cur = gd.analyze(gd.samples_from_batches([tail, cur]), **THRESH, context_records=k)
    rocof = [d for d in dets_cur if d.event_type == gd.RoCoF]
    assert len(rocof) == 1
    assert rocof[0].onset_us == 4_000_000 and rocof[0].last_us == 5_000_000
    assert rocof[0].peak_signed == pytest.approx(0.5)


def test_context_records_do_not_redetect_previous_freq_deviation():
    """境界レコードを増やしても、直前バッチ側で確定済みの周波数逸脱runは数え直さない。"""
    prev = _batch(start_us=0, freqs_hz=[50.0, 50.0, 50.3, 50.3, 50.3, 50.3])
    k = gd.ROCOF_CONTEXT_RECORDS
    tail_h = _header(batch_start_us=prev.timestamps_us()[-k], record_count=k)
    tail = Batch(header=tail_h, records=prev.records[-k:])
    c = prev.records[-1].cycles_q16 / CYCLES_Q16_SCALE
    recs = []
    for f in (50.0, 50.0, 50.0):
        c += f
        recs.append(Record(cycles_q16=int(round(c * CYCLES_Q16_SCALE)), v_rms_mv=10_500, flags=0))
    cur = Batch(header=_header(batch_start_us=6_000_000, record_count=3), records=tuple(recs))

    dets = gd.analyze(gd.samples_from_batches([tail, cur]), **THRESH, context_records=k)
    assert not [d for d in dets if d.event_type == gd.FreqDeviation]


def test_rocof_skips_none_pairs():
    samples = _samples([50.0, None])
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.RoCoF]


# --- analyze: 電圧異常 ---

def test_voltage_anomaly_detected():
    samples = _samples([50.0] * 5, v=12_000)  # 10500 -> 12000 は+14.3%、閾値10%超
    dets = gd.analyze(samples, **THRESH)
    v_dets = [d for d in dets if d.event_type == gd.VoltageAnomaly]
    assert len(v_dets) == 1
    assert v_dets[0].peak_value == pytest.approx((12_000 - 10_500) / 10_500)


def test_voltage_anomaly_suppressed_during_power_fail():
    samples = _samples([50.0] * 5, v=12_000, power_fail=True)
    dets = gd.analyze(samples, **THRESH)
    assert not [d for d in dets if d.event_type == gd.VoltageAnomaly]


# --- record_cadence_error ---

def _n_batch(*, start_us, n=30, session_id=1, flags=0):
    return _batch(start_us=start_us, freqs_hz=[50.0] * n, session_id=session_id, flags=flags)


def test_record_cadence_error_measures_ratio_against_record_count():
    prev = _n_batch(start_us=0)
    cur = _n_batch(start_us=30_127_000)
    assert gd.record_cadence_error(prev, cur) == pytest.approx(127_000 / 30_000_000)


def test_record_cadence_error_none_across_sessions():
    assert gd.record_cadence_error(_n_batch(start_us=0), _n_batch(start_us=30_000_000, session_id=2)) is None


def test_record_cadence_error_none_with_discontinuity():
    prev = _n_batch(start_us=0)
    cur = _n_batch(start_us=31_000_000, flags=int(BatchFlag.DISCONTINUITY))
    assert gd.record_cadence_error(prev, cur) is None


def test_record_cadence_error_none_when_batches_are_missing_between():
    assert gd.record_cadence_error(_n_batch(start_us=0), _n_batch(start_us=60_000_000)) is None


def test_implausible_freq_from_cycles_jump_is_not_a_grid_event():
    """2026-09-01の実機事例: cycles が1秒で+300進み、瞬時周波数が350Hzに見えた。"""
    b = _batch(start_us=0, freqs_hz=[50.0, 50.0, 350.0, 350.0, 350.0, 50.0, 50.0])
    dets = gd.analyze(
        gd.samples_from_batches([b]), f_nominal_hz=50.0,
        freq_dev_threshold_hz=0.15, freq_dev_hold_records=3,
        voltage_dev_fraction=0.1, voltage_dev_hold_records=3, nominal_v_rms_mv=10_500,
        rocof_threshold_hz_per_s=0.2,
    )
    assert dets == []


def test_large_but_plausible_drop_is_still_detected():
    b = _batch(start_us=0, freqs_hz=[50.0, 50.0, 50.0, 46.2, 46.2, 46.2, 46.2])
    dets = gd.analyze(
        gd.samples_from_batches([b]), f_nominal_hz=50.0,
        freq_dev_threshold_hz=0.15, freq_dev_hold_records=3,
        voltage_dev_fraction=0.1, voltage_dev_hold_records=3, nominal_v_rms_mv=10_500,
        rocof_threshold_hz_per_s=0.2,
    )
    fd = [d for d in dets if d.event_type == gd.FreqDeviation]
    assert len(fd) == 1
    assert fd[0].peak_signed == pytest.approx(-3.8)
    rocof = [d for d in dets if d.event_type == gd.RoCoF]
    assert rocof and rocof[0].peak_signed == pytest.approx(-3.8)
