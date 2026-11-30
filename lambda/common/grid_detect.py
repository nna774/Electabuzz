"""周波数逸脱・RoCoF・電圧異常の確定判定(→ docs/cloud.md「detect」)。

Namazuのdetect(地震の震度をFFT窓で再計算する)とは判定の性質が違う。GFRQは
既に1Hzで瞬時周波数の元になる累積位相を運んでいるので、窓を再解析する必要が
無く、レコード単位のしきい値判定で足りる。

副作用の無い純粋関数に判定ロジックを集約する（`lambda/common/power_fail_watch.py`
と同じ設計。DynamoDB・Slackに触らずテストできる）。
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

import wire_gridfreq

# 周波数逸脱・電圧異常の連続run検出をレコード単位(≒秒)で行う。
FreqDeviation = "freq_deviation"
RoCoF = "rocof"
VoltageAnomaly = "voltage_anomaly"
# 記録間隔の異常(測定器側の故障。系統の事象ではない)。
RecordCadence = "record_cadence"

# RoCoFの判定で直前バッチから借りる末尾レコード数(→ `_rocof`)。前のバッチが
# 評価できなかった末尾ペアを確かめるには、その2点の周波数と前後1点ずつが要り、
# 周波数の計算にさらに1点前のcyclesが要るので4件。
ROCOF_CONTEXT_RECORDS = 4
# 1レコードだけ電圧(v_rms)が前後の点の小さい方のこの比率を下回ったら、その窓の
# サンプルが欠けたとみなす(→ `_rocof`)。2026-08〜11の全実データ(約200万レコード)で
# 0.95を下回ったのは2026-11-30の欠け事例だけ(欠けた点は0.28〜0.78)。
SAMPLE_LOSS_V_RATIO = 0.9


@dataclass(frozen=True)
class Sample:
    """1レコードぶんの、判定に必要な量だけを持つ軽量な形。"""

    t_us: int
    freq_hz: float | None  # 隣接レコードとの差分から求めた瞬時周波数。計算不能ならNone
    v_rms_mv: int
    power_fail: bool  # このレコードが属するバッチのpower_failフラグ(バッチ単位)


@dataclass(frozen=True)
class Detection:
    event_type: str  # FreqDeviation / RoCoF / VoltageAnomaly
    onset_us: int
    last_us: int
    peak_value: float
    """freq_deviation: |f-f_nom|のピーク[Hz] / rocof: |df/dt|のピーク[Hz/s] /
    voltage_anomaly: |v-v_nom|/v_nomのピーク(比率) / record_cadence: 記録間隔の誤差(比率)"""
    peak_signed: float | None = None
    """peak_valueと同じ点の符号付きの値(f-f_nom、df/dt、(v-v_nom)/v_nom)。通知文で向きを示す。"""


def samples_from_batches(batches: list[wire_gridfreq.Batch]) -> list[Sample]:
    """`batch_start_us`順に並んだバッチ列からSample列を作る。

    周波数の求め方は`lambda/api/handler.py`の`_series_payload`と同じ規則
    （理論値`nominal_dt`を分母に使う・DISCONTINUITYを立てたバッチ内では計算しない・
    session_idが変わったら前の点を引き継がない）。**測れなかった区間を測れたように
    見せない**という設計原則(→ docs/timebase.md)を破らないため、api側の実装済み・
    実機確認済みのロジックをそのまま複製している——detectとapiを同時に一般化して
    共通化はしない(→ CLAUDE.md「切り出しと一般化を同時にやるな」と同じ理由。
    まずは動いているapi側に手を入れず、判定ロジックだけ別に持つ)。
    """
    samples: list[Sample] = []
    prev_session = None
    prev_t = None
    prev_cycles = None

    for b in batches:
        h = b.header
        suspect = bool(h.batch_flags & wire_gridfreq.BatchFlag.DISCONTINUITY)
        power_fail = bool(h.batch_flags & wire_gridfreq.BatchFlag.POWER_FAIL)
        nominal_dt = 1000.0 / h.record_rate_mhz if h.record_rate_mhz > 0 else None

        for t, r in zip(b.timestamps_us(), b.records):
            f = None
            if (not suspect and nominal_dt and prev_t is not None
                    and prev_session == h.session_id):
                dt_actual = (t - prev_t) / 1e6
                if 0.5 * nominal_dt <= dt_actual <= 2.0 * nominal_dt:
                    f = (r.cycles - prev_cycles) / nominal_dt

            samples.append(Sample(t_us=t, freq_hz=f, v_rms_mv=r.v_rms_mv, power_fail=power_fail))

            if not suspect:
                prev_session, prev_t, prev_cycles = h.session_id, t, r.cycles
            else:
                prev_session, prev_t, prev_cycles = None, None, None

    return samples


def record_cadence_error(prev: wire_gridfreq.Batch, cur: wire_gridfreq.Batch) -> float | None:
    """直前バッチの開始から今回の開始までの実時間が、直前バッチのレコード数×公称間隔から
    どれだけずれているか(比率)。

    バッチ内のレコード時刻は公称間隔で並べた値で、実時間を持つのは`batch_start_us`
    (firmwareがNTP回帰から付ける)だけなので、記録窓の実際の長さはバッチ間でしか測れない。
    firmwareが外れたfsで窓を切っていると、ここが公称から一定方向にずれ続ける
    (→ docs/log/2026-10-11-goertzel-stale-fs-after-pps-relock.md)。

    評価できない組み合わせ(セッション違い・DISCONTINUITY付き・バッチ欠落を挟む)はNone。
    """
    hp, hc = prev.header, cur.header
    if hp.session_id != hc.session_id or hp.record_rate_mhz <= 0 or not prev.records:
        return None
    if (hp.batch_flags | hc.batch_flags) & wire_gridfreq.BatchFlag.DISCONTINUITY:
        return None
    expected_us = len(prev.records) * 1e9 / hp.record_rate_mhz
    ratio = (hc.batch_start_us - hp.batch_start_us) / expected_us
    # 0.5〜1.5倍の外は「間のバッチが欠けた」等で、記録間隔の誤差としては読めない。
    if not 0.5 <= ratio <= 1.5:
        return None
    return ratio - 1.0


def _runs(flags: list[bool]) -> list[tuple[int, int]]:
    """Trueが連続する半開区間[start, end)を列挙する。"""
    runs = []
    start = None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(flags)))
    return runs


def analyze(
    samples: list[Sample],
    *,
    f_nominal_hz: float,
    freq_dev_threshold_hz: float,
    freq_dev_hold_records: int,
    voltage_dev_fraction: float,
    voltage_dev_hold_records: int,
    nominal_v_rms_mv: float,
    rocof_threshold_hz_per_s: float,
    freq_plausible_dev_hz: float = 5.0,
    context_records: int = 0,
) -> list[Detection]:
    """しきい値判定。`samples`は時系列順(1つの`analyze()`呼び出しは1デバイスぶん)。

    周波数逸脱・電圧異常は「しきい値を跨いだ連続run」がhold件数以上続いたときだけ
    確定する(単発のノイズで騒がないため)。RoCoFはそれ自体が変化率の測定なので、
    単発の跨ぎをそのまま検知として扱う(→ docs/cloud.md「新規 detect_gridfreq」)。

    電圧異常はpower_fail中(AC入力断、→ watchdogが別途通知)は評価しない——
    入力が無い時の電圧はほぼ0Vで、「異常な低電圧」として二重に騒ぐ理由が無い。
    `nominal_v_rms_mv<=0`なら電圧異常は判定しない。

    公称から`freq_plausible_dev_hz`を超えて外れた周波数は系統の値ではなく
    cycles跳躍等の測定不良なので、周波数逸脱・RoCoFのどちらにも使わない
    (→ docs/log/2026-09-01-cycles-jump-wifi-reconnect-correlation.md)。

    `context_records`は先頭に付けた直前バッチ末尾のレコード数(→ `ROCOF_CONTEXT_RECORDS`)。
    RoCoFの判定に前後の点を見るためだけに付けるもので、周波数逸脱・電圧異常は
    従来どおり末尾1レコード(周波数は計算しない)だけを境界として見る。
    """
    detections: list[Detection] = []

    if f_nominal_hz > 0:
        samples = [
            dataclasses.replace(s, freq_hz=None)
            if s.freq_hz is not None and abs(s.freq_hz - f_nominal_hz) > freq_plausible_dev_hz
            else s
            for s in samples
        ]

    rocof_samples = samples
    if context_records > 0:
        # 周波数逸脱・電圧異常は、直前バッチで確定済みのrunを再検出しないよう
        # 末尾1レコード(周波数無し)だけを境界として残す。
        head = samples[context_records - 1]
        samples = [dataclasses.replace(head, freq_hz=None)] + samples[context_records:]

    # f_nominal_hz<=0は「未判別」(→ docs/wire-format.md)。基準が無いのに逸脱は
    # 判定できないので、このバッチでは周波数逸脱の判定を丸ごとスキップする
    # (RoCoF・電圧異常はf_nominalに依存しないので影響しない)。
    if f_nominal_hz > 0:
        freq_breach = [
            s.freq_hz is not None and abs(s.freq_hz - f_nominal_hz) > freq_dev_threshold_hz
            for s in samples
        ]
        for start, end in _runs(freq_breach):
            if end - start < freq_dev_hold_records:
                continue
            signed = max((samples[i].freq_hz - f_nominal_hz for i in range(start, end)), key=abs)
            detections.append(Detection(
                FreqDeviation, samples[start].t_us, samples[end - 1].t_us, abs(signed), signed))

    if nominal_v_rms_mv > 0:
        volt_breach = [
            (not s.power_fail)
            and abs(s.v_rms_mv - nominal_v_rms_mv) / nominal_v_rms_mv > voltage_dev_fraction
            for s in samples
        ]
        for start, end in _runs(volt_breach):
            if end - start < voltage_dev_hold_records:
                continue
            signed = max(
                ((samples[i].v_rms_mv - nominal_v_rms_mv) / nominal_v_rms_mv
                 for i in range(start, end)),
                key=abs,
            )
            detections.append(Detection(
                VoltageAnomaly, samples[start].t_us, samples[end - 1].t_us, abs(signed), signed))

    detections.extend(_rocof(rocof_samples, rocof_threshold_hz_per_s, context_records))
    return detections


def _slope(a: Sample, b: Sample) -> float | None:
    if a.freq_hz is None or b.freq_hz is None:
        return None
    dt_s = (b.t_us - a.t_us) / 1e6
    if dt_s <= 0:
        return None
    return (b.freq_hz - a.freq_hz) / dt_s


def _rocof(samples: list[Sample], threshold: float, context_records: int) -> list[Detection]:
    """RoCoFを、1点だけ飛んで翌秒に戻る「切り欠き」を除いて判定する。

    I2SのDMAバッファが黙って欠けると(→ docs/log/2026-11-30-rocof-false-alarm-sample-loss.md)、
    そのレコード1点だけ周波数が0.2〜0.45Hz落ちて翌秒には戻り、電圧(v_rms)も同じ1点だけ
    落ちる。系統周波数は慣性があるので1秒で0.4Hz動いて1秒で戻ることは無く、
    これはRoCoFではなく測定の欠けだ。

    隣接2点(i, i+1)の変化を、両端の点がどちらも「切り欠きではない」と確かめられた
    ときだけ評価する。点jが切り欠きでないと言えるのは、j-1・j・j+1の周波数が揃っていて、
    j前後の傾きが両方しきい値を超えかつ逆符号、という形になっていないとき。
    前後の点が欠けていて確かめられない点は評価しない(疑わしきは騒がない)。

    欠けが2レコードにまたがると、落ちる側の1歩がしきい値未満に分かれて上の形に
    ならないことがある(50.041→49.916→49.837→50.047)。その場合も欠けたレコードは
    電圧が1点だけ落ちる(`SAMPLE_LOSS_V_RATIO`)ので、そのレコードと、そのcyclesを
    起点に周波数を求める次のレコードを使わない。

    バッチ末尾の点は次の点が無いので確かめられず、末尾のペアはこのバッチでは
    評価しない——次のバッチが`context_records`件の境界レコードを付けて評価する。
    逆に境界レコード同士のペアは前のバッチで評価済みなので数えない
    (境界側の点を含むペアは、前のバッチで評価できなかった末尾ペアだけ)。
    """
    n = len(samples)
    lossy = set()
    for j in range(1, n - 1):
        ref = min(samples[j - 1].v_rms_mv, samples[j + 1].v_rms_mv)
        if ref > 0 and samples[j].v_rms_mv < SAMPLE_LOSS_V_RATIO * ref:
            lossy.update((j, j + 1))

    def confirmed(j: int) -> bool:
        if j <= 0 or j >= n - 1 or j in lossy:
            return False
        before = _slope(samples[j - 1], samples[j])
        after = _slope(samples[j], samples[j + 1])
        if before is None or after is None:
            return False
        return not (abs(before) > threshold and abs(after) > threshold and before * after < 0)

    # 前のバッチは自分の末尾ペア(n'-2, n'-1)だけを評価できていない。それは境界レコードの
    # 最後の2点に当たるので、そこから評価を始める。
    first = max(context_records - 2, 0)
    out = []
    for i in range(first, n - 1):
        rocof = _slope(samples[i], samples[i + 1])
        if rocof is None or abs(rocof) <= threshold:
            continue
        if confirmed(i) and confirmed(i + 1):
            out.append(Detection(RoCoF, samples[i].t_us, samples[i + 1].t_us, abs(rocof), rocof))
    return out
