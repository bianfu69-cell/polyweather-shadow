"""Red-team unit tests for equal-model weighting, boundary folding, elimination, shrinkage, and BSS."""

from __future__ import annotations

import math

import pytest

from polyweather.core.calibration import (
    calibrate_event_buckets,
    compute_brier_skill_score,
    extract_ensemble_by_model,
    extract_ensemble_members,
)
from polyweather.core.models import (
    BucketData,
    L2Level,
    MetarSummary,
    OrderBookSnapshot,
    WeatherEventData,
)


def _make_buckets(unit: str = "C") -> list[BucketData]:
    specs = [
        ("b0", "<=14°C", -math.inf, 14.0, 0.10),
        ("b1", "15°C", 15.0, 15.0, 0.20),
        ("b2", "16°C", 16.0, 16.0, 0.40),
        ("b3", "17°C", 17.0, 17.0, 0.20),
        ("b4", ">=18°C", 18.0, math.inf, 0.10),
    ]
    out: list[BucketData] = []
    for mid, label, lo, hi, p in specs:
        out.append(
            BucketData(
                market_id=mid,
                condition_id=f"cond-{mid}",
                question=f"Temp {label}?",
                label=label,
                low=lo,
                high=hi,
                unit=unit,
                yes_token_id=f"y-{mid}",
                no_token_id=f"n-{mid}",
                order_min_size=5.0,
                fees_enabled=True,
                neg_risk=True,
                gamma_yes_price=p,
                gamma_no_price=1.0 - p,
            )
        )
    return out


def _make_event(
    metar: MetarSummary | None = None,
    unit: str = "C",
    *,
    temp_mode: str = "HIGH",
    is_metar_official: bool = True,
    tz_resolved: bool = True,
    tz_name: str = "Europe/London",
    city: str = "London",
    icao: str = "EGLL",
    buckets: list[BucketData] | None = None,
) -> WeatherEventData:
    return WeatherEventData(
        event_id="evt-1",
        slug="london-high-dec-29",
        title=f"{temp_mode} temperature in {city} on Dec 29",
        city=city,
        temp_mode=temp_mode,
        target_date="2026-12-29",
        unit=unit,
        icao=icao,
        is_metar_official=is_metar_official,
        lat=51.47,
        lon=-0.45,
        utc_offset_sec=0,
        volume_24h=10000.0,
        end_date="2026-12-30T00:00:00Z",
        url="https://polymarket.com/event/london-high-dec-29",
        tz_name=tz_name,
        tz_resolved=tz_resolved,
        buckets=buckets if buckets is not None else _make_buckets(unit=unit),
        metar=metar,
    )


def test_extract_ensemble_members_high_and_low_multi_model() -> None:
    payload = [
        {
            "daily": {
                "time": ["2026-12-28", "2026-12-29"],
                "temperature_2m_max_member01": [12.0, 15.2],
                "temperature_2m_max_member02": [13.0, None],
                "temperature_2m_max_member03": [11.5, 16.4],
                "temperature_2m_min_member01": [5.0, 7.1],
            }
        },
        {
            "daily": {
                "time": ["2026-12-29", "2026-12-30"],
                "temperature_2m_max_member01": [15.8, 17.0],
                "temperature_2m_max_member02": [float("nan"), 18.0],
                "temperature_2m_min_member01": [6.5, 8.0],
                "temperature_2m_min_member02": [7.5, 8.2],
            }
        },
    ]

    highs = extract_ensemble_members(payload, "2026-12-29", "HIGH")
    assert highs == [15.2, 16.4, 15.8]

    lows = extract_ensemble_members(payload, "2026-12-29", "LOW")
    assert lows == [7.1, 6.5, 7.5]

    assert extract_ensemble_members(payload[0], "2026-12-28", "HIGH") == [12.0, 13.0, 11.5]
    assert extract_ensemble_members(payload[0], "2099-01-01", "HIGH") == []
    assert extract_ensemble_members({}, "2026-12-29", "HIGH") == []


def test_equal_three_model_weighting_ecmwf_gefs_icon() -> None:
    # Build Open-Meteo multi-model payload where ECMWF has 50 members at 18.0°C,
    # GEFS has 2 members at 14.0°C, and ICON has 2 members at 14.0°C.
    daily: dict[str, list] = {"time": ["2026-12-29"]}
    for i in range(1, 51):
        daily[f"temperature_2m_max_member{i:02d}_ecmwf_ifs025"] = [18.0]
    for i in range(1, 3):
        daily[f"temperature_2m_max_member{i:02d}_gfs_seamless"] = [14.0]
        daily[f"temperature_2m_max_member{i:02d}_icon_seamless"] = [14.0]

    groups = extract_ensemble_by_model({"daily": daily}, "2026-12-29", "HIGH")
    assert len(groups["ecmwf"]) == 50
    assert len(groups["gefs"]) == 2
    assert len(groups["icon"]) == 2

    event = _make_event(metar=None)
    all_members = [x for vals in groups.values() for x in vals]
    cal = calibrate_event_buckets(event, all_members, {}, model_groups=groups)

    assert cal.healthy_models == 3
    # Equal 1/3 weight per model: mean = (18 + 14 + 14) / 3 = 15.333°C (NOT 17.7°C from naive pooling!)
    assert cal.ensemble_mean == pytest.approx(15.333, abs=0.01)
    # >=18°C probability from ensemble is ~1/3 (~0.33), NOT 92.6%!
    assert cal.buckets[4].p_ens < 0.45
    assert cal.buckets[0].p_ens > 0.45


def test_calibrate_probabilities_sum_to_one_and_shrinkage() -> None:
    event = _make_event(metar=None)
    members = [18.4, 18.5, 18.6, 18.5, 18.5, 18.6, 18.4, 18.5]
    books = {
        b.yes_token_id: OrderBookSnapshot(
            token_id=b.yes_token_id,
            bids=[L2Level(price=max(0.01, b.gamma_yes_price - 0.01), size=50.0)],
            asks=[L2Level(price=min(0.99, b.gamma_yes_price + 0.01), size=50.0)],
        )
        for b in event.buckets
    }

    calibrated = calibrate_event_buckets(event, members, books)
    assert sum(b.p_ens for b in calibrated.buckets) == pytest.approx(1.0, abs=1e-4)
    assert sum(b.p_cal for b in calibrated.buckets) == pytest.approx(1.0, abs=1e-4)

    top_bucket = calibrated.buckets[4]
    assert top_bucket.p_ens > top_bucket.p_market
    assert top_bucket.p_market < top_bucket.p_cal < top_bucket.p_ens


def test_in_progress_boundary_folding_no_uniform_explosion() -> None:
    metar = MetarSummary(
        icao="EGLL",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-29 13:00",
        utc_offset_sec=0,
        obs_count_today=6,
        obs_max_raw=17.0,
        obs_max_rounded=17,
        day_status="IN_PROGRESS",
        has_next_day_routine=False,
    )
    # 1) obs_max=17.0 with [16.0]*50 puts ~96% on 17°C via boundary folding
    ev1 = _make_event(metar=metar)
    cal1 = calibrate_event_buckets(ev1, [16.0] * 50, {})
    assert cal1.buckets[0].status_tag == "DEAD"
    assert cal1.buckets[1].status_tag == "DEAD"
    assert cal1.buckets[2].status_tag == "DEAD"
    # Bucket 3 is 17°C (upper bound 17.5, z = (17.5-16.0)/0.85 = 1.76 -> Φ(1.76) ≈ 0.961)
    assert cal1.buckets[3].p_ens == pytest.approx(0.961, abs=0.03)

    # 2) Extreme cold bias [10.0]*50 with obs_max=17.0 MUST NOT trigger 1e-12 uniform 50/50 explosion!
    ev2 = _make_event(metar=metar)
    cal2 = calibrate_event_buckets(ev2, [10.0] * 50, {})
    assert cal2.buckets[3].p_ens > 0.99
    assert cal2.buckets[4].p_ens < 0.01


def test_seoul_late_evening_cooling_caps_higher_bucket_under_1pct() -> None:
    buckets = [
        BucketData("b0", "c0", "T<=3", "<=3°C", -math.inf, 3.0, "C", "y0", "n0", 5.0, True, True, gamma_yes_price=0.01),
        BucketData("b1", "c1", "T=4", "4°C", 4.0, 4.0, "C", "y1", "n1", 5.0, True, True, gamma_yes_price=0.95),
        BucketData("b2", "c2", "T=5", "5°C", 5.0, 5.0, "C", "y2", "n2", 5.0, True, True, gamma_yes_price=0.03),
        BucketData("b3", "c3", "T>=6", ">=6°C", 6.0, math.inf, "C", "y3", "n3", 5.0, True, True, gamma_yes_price=0.01),
    ]
    metar = MetarSummary(
        icao="RKSI",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-29 22:33",
        utc_offset_sec=9 * 3600,
        obs_count_today=20,
        latest_temp_c=-2.0,
        latest_temp_unit=-2.0,
        obs_max_raw=4.0,
        obs_max_rounded=4,
        day_status="IN_PROGRESS",
        has_next_day_routine=False,
    )
    event = _make_event(
        metar=metar,
        city="Seoul",
        icao="RKSI",
        tz_name="Asia/Seoul",
        buckets=buckets,
    )
    # Even if raw ensemble had members up to 4.5°C, late-evening 22:33 cooled to -2.0°C -> 5°C < 1%
    cal = calibrate_event_buckets(event, [4.2, 4.4, 4.5] * 20, {})
    assert cal.buckets[2].label == "5°C"
    assert cal.buckets[2].p_ens < 0.01


def test_unofficial_metar_never_marks_dead_or_locked_win() -> None:
    metar = MetarSummary(
        icao="VHHH",
        is_official=False,
        target_date="2026-12-29",
        local_now_str="2026-12-30 01:00",
        utc_offset_sec=8 * 3600,
        obs_count_today=24,
        obs_max_raw=16.4,
        obs_max_rounded=16,
        has_next_day_routine=True,
        day_status="COMPLETED_METAR",
    )
    event = _make_event(metar=metar, is_metar_official=False)
    cal = calibrate_event_buckets(event, [16.0] * 30, {})
    assert all(b.status_tag == "" for b in cal.buckets)


def test_unified_market_prob_ignores_dust_nobid_asks_and_renormalizes_alive() -> None:
    metar = MetarSummary(
        icao="EGLL",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-29 13:00",
        utc_offset_sec=0,
        obs_count_today=6,
        obs_max_raw=15.8,
        obs_max_rounded=16,  # eliminates <=14 and 15
        day_status="IN_PROGRESS",
    )
    event = _make_event(metar=metar)
    books = {
        # Alive 16°C: bid=0.58, ask=0.62 -> mid=0.60
        "y-b2": OrderBookSnapshot("y-b2", bids=[L2Level(0.58, 50.0)], asks=[L2Level(0.62, 50.0)]),
        # Alive 17°C: bid=0.38, ask=0.42 -> mid=0.40
        "y-b3": OrderBookSnapshot("y-b3", bids=[L2Level(0.38, 50.0)], asks=[L2Level(0.42, 50.0)]),
        # Alive >=18°C: NO bids, dust ask at 0.004 (<=0.005) -> MUST be ignored as 0.0!
        "y-b4": OrderBookSnapshot("y-b4", bids=[], asks=[L2Level(0.004, 100.0)]),
    }
    cal = calibrate_event_buckets(event, [16.0] * 40, books)

    # Dead buckets have p_market == 0.0
    assert cal.buckets[0].status_tag == "DEAD" and cal.buckets[0].p_market == 0.0
    assert cal.buckets[1].status_tag == "DEAD" and cal.buckets[1].p_market == 0.0
    # Dust no-bid ask bucket >=18°C MUST have p_market == 0.0 (not 0.004!)
    assert cal.buckets[4].p_market == 0.0
    # Alive buckets renormalized BEFORE shrinkage: 16°C = 0.60/(0.60+0.40) = 0.60, 17°C = 0.40
    assert cal.buckets[2].p_market == pytest.approx(0.60, abs=1e-4)
    assert cal.buckets[3].p_market == pytest.approx(0.40, abs=1e-4)
    assert sum(b.p_market for b in cal.buckets) == pytest.approx(1.0, abs=1e-4)


def test_nws_disagreement_downgrades_shrinkage_w_to_025() -> None:
    event = _make_event(metar=None, unit="F", icao="KLGA", city="New York")
    event.nws_temp = 50.0  # far from ensemble mean ~65 F -> nws_agrees=False
    groups = {"ecmwf": [65.0] * 30, "gefs": [65.0] * 30, "icon": [65.0] * 30}
    cal = calibrate_event_buckets(event, [], {}, model_groups=groups)
    assert cal.nws_agrees is False
    assert cal.shrinkage_w == pytest.approx(0.25, abs=1e-6)


def test_calibrate_dead_bucket_elimination_in_progress() -> None:
    metar = MetarSummary(
        icao="EGLL",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-29 14:00",
        utc_offset_sec=0,
        obs_count_today=6,
        obs_max_raw=15.6,
        obs_max_rounded=16,
        day_status="IN_PROGRESS",
        has_next_day_routine=False,
    )
    event = _make_event(metar=metar)
    members = [15.5, 16.0, 16.5, 17.0]

    calibrated = calibrate_event_buckets(event, members, {})
    assert calibrated.buckets[0].status_tag == "DEAD"
    assert calibrated.buckets[0].p_ens == 0.0
    assert calibrated.buckets[0].p_cal == 0.0
    assert calibrated.buckets[1].status_tag == "DEAD"
    assert calibrated.buckets[1].p_ens == 0.0
    assert calibrated.buckets[1].p_cal == 0.0

    alive = [b for b in calibrated.buckets if b.status_tag == ""]
    assert len(alive) == 3
    assert sum(b.p_ens for b in alive) == pytest.approx(1.0, abs=1e-4)
    assert sum(b.p_cal for b in alive) == pytest.approx(1.0, abs=1e-4)


def test_calibrate_completed_metar_locks_winner_and_losers() -> None:
    metar = MetarSummary(
        icao="EGLL",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-30 01:00",
        utc_offset_sec=0,
        obs_count_today=24,
        obs_max_raw=16.4,
        obs_max_rounded=16,
        has_next_day_routine=True,
        day_status="COMPLETED_METAR",
    )
    event = _make_event(metar=metar)
    calibrated = calibrate_event_buckets(event, [15.0, 15.2], {})

    for b in calibrated.buckets:
        if b.label == "16°C":
            assert b.status_tag == "LOCKED_WIN"
            assert b.p_ens == 1.0
            assert b.p_cal == 1.0
        else:
            assert b.status_tag == "LOCKED_LOSE"
            assert b.p_ens == 0.0
            assert b.p_cal == 0.0


def test_low_mode_elimination_and_locking() -> None:
    # IN_PROGRESS LOW: obs_min_rounded=15 -> 16°C and >=18°C (>15) are DEAD!
    metar_prog = MetarSummary(
        icao="EGLL",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-29 06:00",
        utc_offset_sec=0,
        obs_count_today=6,
        obs_min_raw=15.3,
        obs_min_rounded=15,
        day_status="IN_PROGRESS",
    )
    ev_prog = _make_event(metar=metar_prog, temp_mode="LOW")
    cal_prog = calibrate_event_buckets(ev_prog, [14.5, 15.0], {})
    assert cal_prog.buckets[0].status_tag == ""     # <=14°C alive
    assert cal_prog.buckets[1].status_tag == ""     # 15°C alive
    assert cal_prog.buckets[2].status_tag == "DEAD" # 16°C > 15 -> DEAD
    assert cal_prog.buckets[3].status_tag == "DEAD" # 17°C > 15 -> DEAD
    assert cal_prog.buckets[4].status_tag == "DEAD" # >=18°C > 15 -> DEAD

    # COMPLETED_METAR LOW: obs_min_rounded=15 -> 15°C is LOCKED_WIN
    metar_done = MetarSummary(
        icao="EGLL",
        is_official=True,
        target_date="2026-12-29",
        local_now_str="2026-12-30 01:00",
        utc_offset_sec=0,
        obs_count_today=24,
        obs_min_raw=15.2,
        obs_min_rounded=15,
        has_next_day_routine=True,
        day_status="COMPLETED_METAR",
    )
    ev_done = _make_event(metar=metar_done, temp_mode="LOW")
    cal_done = calibrate_event_buckets(ev_done, [14.0], {})
    for b in cal_done.buckets:
        if b.label == "15°C":
            assert b.status_tag == "LOCKED_WIN"
            assert b.p_cal == 1.0
        else:
            assert b.status_tag == "LOCKED_LOSE"
            assert b.p_cal == 0.0


def test_compute_brier_skill_score() -> None:
    assert compute_brier_skill_score([]) == (None, 0)
    assert compute_brier_skill_score([{"p_model": 0.7, "p_market": 0.5, "outcome": None}]) == (None, 0)

    perfect = [
        {"p_model": 1.0, "p_market": 0.5, "outcome": 1},
        {"p_model": 0.0, "p_market": 0.5, "outcome": 0},
    ]
    bss_perf, n_perf = compute_brier_skill_score(perfect)
    assert bss_perf == pytest.approx(100.0, abs=1e-6)
    assert n_perf == 2

    worse = [
        {"p_model": 0.1, "p_market": 0.6, "outcome": 1},
        {"p_model": 0.9, "p_market": 0.4, "outcome": 0},
    ]
    bss_bad, n_bad = compute_brier_skill_score(worse)
    assert bss_bad is not None and bss_bad < 0.0
    assert n_bad == 2
