"""Red-team unit tests for Polymarket METAR official parsing, DST, truncation guard, and rounding rules."""

from __future__ import annotations

import datetime as dt
import math

import pytest

from polyweather.data_feeds.metar_client import (
    c_to_f,
    extract_metar_icao,
    parse_metar_temp_c,
    round_half_up,
    summarize_metar,
)


@pytest.mark.parametrize(
    ("val", "expected"),
    [
        (13.9, 14),
        (17.4, 17),
        (16.5, 17),
        (-1.7, -2),
        (-8.5, -8),   # CRITICAL: round half UP toward +infinity, NOT -9!
        (-0.5, 0),
        (0.5, 1),
        (64.94, 65),
        (64.04, 64),
        (66.2, 66),
    ],
)
def test_round_half_up(val: float, expected: int) -> None:
    assert round_half_up(val) == expected


@pytest.mark.parametrize(
    ("temp_c", "expected_f", "expected_rounded"),
    [
        (-22.5, -8.5, -8),    # CRITICAL: -22.5 C -> -8.5 F -> -8 F (NOT -9 F!)
        (18.3, 64.94, 65),
        (17.8, 64.04, 64),
        (19.0, 66.2, 66),
    ],
)
def test_c_to_f_and_round_half_up(temp_c: float, expected_f: float, expected_rounded: int) -> None:
    f_val = c_to_f(temp_c)
    assert f_val == pytest.approx(expected_f, abs=1e-6)
    assert round_half_up(f_val) == expected_rounded


@pytest.mark.parametrize(
    "raw_speci",
    [
        "SPECI KLGA 291815Z 27012KT 10SM FEW050 18/11 A3001 RMK AO2 T01830111",
        "   SPECI KLGA 291815Z 27012KT 10SM FEW050 18/11 A3001 RMK AO2 T01830111",
        "speci KLGA 291815Z 27012KT 10SM FEW050 18/11 A3001 RMK AO2 T01830111",
        "  SpEcI EGLL 291815Z 27012KT 9999 FEW050 18/11 Q1015",
    ],
)
def test_parse_metar_speci_case_insensitive_skipped(raw_speci: str) -> None:
    assert parse_metar_temp_c(raw_speci) == (None, False)


def test_parse_metar_t_group_overrides_body_and_normalizes_neg_zero() -> None:
    raw_pos = "METAR KLGA 291751Z 25010KT 10SM CLR 14/13 A3000 RMK AO2 SLP159 T01390133"
    assert parse_metar_temp_c(raw_pos) == (13.9, True)

    raw_neg = "METAR CYYZ 291800Z 31015KT 10SM FEW030 M02/M02 A3010 RMK AO2 T10171022"
    assert parse_metar_temp_c(raw_neg) == (-1.7, True)

    # T1000xxxx encodes -0.0 C -> MUST normalize to positive 0.0 (no -0.0 sign bit)
    raw_neg_zero = "METAR KLGA 291800Z 31015KT 10SM FEW030 00/M01 A3010 RMK AO2 T10001011"
    val, used_t = parse_metar_temp_c(raw_neg_zero)
    assert val == 0.0
    assert math.copysign(1.0, val) == 1.0
    assert used_t is True


def test_parse_metar_rmk_rwy_isolation_and_missing_dewpoint() -> None:
    # Body 18/ with missing dewpoint + RMK RWY 04/22 MUST parse 18.0, never 04/22
    assert parse_metar_temp_c("METAR KJFK 291750Z 21008KT 9999 SCT030 18/ Q1015 RMK RWY 04/22") == (18.0, False)
    assert parse_metar_temp_c("METAR UUEE 291750Z 21008KT 9999 SCT030 M05/ Q1015 RMK RWY 04/22") == (-5.0, False)
    assert parse_metar_temp_c("METAR ZBAA 291700Z 00000KT 8000 18/// Q1018") == (18.0, False)

    # Missing temperature ///// with RMK RWY 09/27 MUST return (None, False), NEVER 9.0!
    assert parse_metar_temp_c("METAR EGLL 291750Z 21008KT 9999 ///// Q1015 RMK RWY 09/27") == (None, False)
    assert parse_metar_temp_c("METAR EGLL 291750Z 21008KT 9999 ////// Q1015 RMK RWY 04/22") == (None, False)


def test_parse_metar_body_fallback() -> None:
    assert parse_metar_temp_c("METAR EGLL 291750Z 21008KT 9999 SCT030 18/12 Q1015") == (18.0, False)
    assert parse_metar_temp_c("METAR UUEE 291730Z 34005MPS 9999 BKN020 M11/M17 Q1022") == (-11.0, False)


def test_parse_metar_empty_or_unparseable() -> None:
    assert parse_metar_temp_c("") == (None, False)
    assert parse_metar_temp_c("METAR KLGA 291751Z AUTO") == (None, False)


def test_extract_metar_icao_and_rejects_acronyms() -> None:
    url_desc = "Resolves using https://aviationweather.gov/api/data/metar?ids=KLGA&format=json"
    assert extract_metar_icao(url_desc) == "KLGA"
    paren_desc = "Highest temperature at London Heathrow (EGLL) on Dec 29."
    assert extract_metar_icao(paren_desc) == "EGLL"
    assert extract_metar_icao("No station mentioned here") is None

    # Must reject timezone / agency acronyms in parentheses
    assert extract_metar_icao("Forecast provided by (NOAA) at 12:00") is None
    assert extract_metar_icao("Berlin Central European Summer Time (CEST)") is None
    assert extract_metar_icao("Wellington New Zealand Daylight Time (NZDT)") is None
    assert extract_metar_icao("Data from (NOAA) for Paris (LFPB)") == "LFPB"


def test_summarize_metar_completed_with_next_day_routine_and_speci_skip() -> None:
    # Station in UTC-5 (KLGA). Target date: 2026-12-28. Current time: 2026-12-29 06:00 UTC (01:00 local).
    target = dt.date(2026, 12, 28)
    utc_offset_sec = -5 * 3600
    now_utc = dt.datetime(2026, 12, 29, 6, 0, tzinfo=dt.timezone.utc)

    rows = [
        {
            "obsTime": int(dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc).timestamp()),  # 07:00 local
            "rawOb": "METAR KLGA 281200Z 26008KT 10SM CLR M02/M05 A3000 RMK T10171050",  # -1.7 C -> 28.94 F -> 29 F
        },
        {
            "obsTime": int(dt.datetime(2026, 12, 28, 19, 0, tzinfo=dt.timezone.utc).timestamp()),  # 14:00 local
            "rawOb": "METAR KLGA 281900Z 26010KT 10SM FEW050 18/11 A3001 RMK T01830111",  # 18.3 C -> 64.94 F -> 65 F
        },
        {
            "obsTime": int(dt.datetime(2026, 12, 28, 19, 25, tzinfo=dt.timezone.utc).timestamp()),  # SPECI hotter spike!
            "rawOb": "speci KLGA 281925Z 26012KT 10SM SCT040 25/10 A3001 RMK T02500100",  # MUST BE IGNORED
        },
        {
            "obsTime": int(dt.datetime(2026, 12, 29, 5, 51, tzinfo=dt.timezone.utc).timestamp()),  # 00:51 local next day!
            "rawOb": "METAR KLGA 290551Z 25007KT 10SM CLR 10/06 A3005 RMK T01000061",
        },
    ]

    summary = summarize_metar(
        icao="KLGA",
        is_official=True,
        target_date=target,
        unit="F",
        utc_offset_sec=utc_offset_sec,
        metar_rows=rows,
        now_utc=now_utc,
    )

    assert summary.speci_skipped == 1
    assert summary.obs_count_today == 2
    assert summary.has_next_day_routine is True
    assert summary.day_status == "COMPLETED_METAR"
    assert summary.obs_max_raw == pytest.approx(64.94, abs=1e-4)
    assert summary.obs_max_rounded == 65
    assert summary.obs_min_raw == pytest.approx(28.94, abs=1e-4)
    assert summary.obs_min_rounded == 29  # hardcoded non-tautological assertion: -1.7C = 28.94F -> 29F
    assert summary.latest_used_t_group is True
    assert any(obs.is_speci for obs in summary.recent_obs)


def test_summarize_metar_in_progress_same_day() -> None:
    target = dt.date(2026, 12, 29)
    utc_offset_sec = 0
    now_utc = dt.datetime(2026, 12, 29, 14, 0, tzinfo=dt.timezone.utc)

    rows = [
        {
            "obsTime": int(dt.datetime(2026, 12, 29, 10, 50, tzinfo=dt.timezone.utc).timestamp()),
            "rawOb": "METAR EGLL 291050Z 22010KT 9999 SCT030 14/10 Q1016",
        },
        {
            "obsTime": int(dt.datetime(2026, 12, 29, 13, 50, tzinfo=dt.timezone.utc).timestamp()),
            "rawOb": "METAR EGLL 291350Z 22012KT 9999 FEW035 17/10 Q1015 RMK T01650100",  # 16.5 C -> 17 C
        },
    ]

    summary = summarize_metar(
        icao="EGLL",
        is_official=True,
        target_date=target,
        unit="C",
        utc_offset_sec=utc_offset_sec,
        metar_rows=rows,
        now_utc=now_utc,
    )

    assert summary.day_status == "IN_PROGRESS"
    assert summary.has_next_day_routine is False
    assert summary.speci_skipped == 0
    assert summary.obs_count_today == 2
    assert summary.obs_max_rounded == 17
    assert summary.obs_min_rounded == 14
    assert summary.latest_temp_c == 16.5
    assert summary.latest_used_t_group is True


def test_summarize_metar_dst_spring_forward_and_fall_back_nyc() -> None:
    # 1) Spring forward: 2027-03-14 (EDT begins 02:00 EST -> 03:00 EDT; UTC-5 -> UTC-4)
    # 2027-03-15 04:51 UTC is 2027-03-15 00:51 EDT (next day!), whereas fixed -5h EST would think 23:51 Mar 14.
    rows_spring = [
        {
            "obsTime": int(dt.datetime(2027, 3, 14, 18, 0, tzinfo=dt.timezone.utc).timestamp()),  # 14:00 EDT Mar 14
            "rawOb": "METAR KLGA 141800Z 25010KT 10SM CLR 15/05 A3000 RMK T01500050",  # 59 F
        },
        {
            "obsTime": int(dt.datetime(2027, 3, 15, 4, 51, tzinfo=dt.timezone.utc).timestamp()),  # 00:51 EDT Mar 15
            "rawOb": "METAR KLGA 150451Z 25008KT 10SM CLR 25/05 A3002 RMK T02500050",  # 77 F (next day, must NOT affect Mar 14 max)
        },
    ]
    s_spring = summarize_metar(
        icao="KLGA",
        is_official=True,
        target_date=dt.date(2027, 3, 14),
        unit="F",
        utc_offset_sec=-5 * 3600,  # deliberately stale pre-DST offset
        tz_name="America/New_York",
        metar_rows=rows_spring,
        now_utc=dt.datetime(2027, 3, 15, 5, 30, tzinfo=dt.timezone.utc),  # 01:30 EDT Mar 15
    )
    assert s_spring.has_next_day_routine is True
    assert s_spring.day_status == "COMPLETED_METAR"
    assert s_spring.obs_count_today == 1
    assert s_spring.obs_max_rounded == 59

    # 2) Fall back: 2026-11-01 (EDT->EST at 02:00 EDT -> 01:00 EST; UTC-4 -> UTC-5)
    # 2026-11-02 04:30 UTC is 2026-11-01 23:30 EST (STILL Nov 1!), whereas fixed -4h EDT would think Nov 2 00:30.
    rows_fall = [
        {
            "obsTime": int(dt.datetime(2026, 11, 1, 4, 30, tzinfo=dt.timezone.utc).timestamp()),  # 00:30 EDT Nov 1
            "rawOb": "METAR KLGA 010430Z 25006KT 10SM CLR 10/04 A3005 RMK T01000040",  # 50 F
        },
        {
            "obsTime": int(dt.datetime(2026, 11, 2, 4, 30, tzinfo=dt.timezone.utc).timestamp()),  # 23:30 EST Nov 1
            "rawOb": "METAR KLGA 020430Z 25006KT 10SM CLR 12/04 A3005 RMK T01220040",  # 54 F
        },
    ]
    s_fall = summarize_metar(
        icao="KLGA",
        is_official=True,
        target_date=dt.date(2026, 11, 1),
        unit="F",
        utc_offset_sec=-4 * 3600,  # deliberately stale pre-fall-back offset
        tz_name="America/New_York",
        metar_rows=rows_fall,
        now_utc=dt.datetime(2026, 11, 2, 4, 45, tzinfo=dt.timezone.utc),  # 23:45 EST Nov 1
    )
    assert s_fall.day_status == "IN_PROGRESS"
    assert s_fall.has_next_day_routine is False
    assert s_fall.obs_count_today == 2
    assert s_fall.obs_max_rounded == 54


def test_summarize_metar_fetch_window_truncation_guard_tokyo() -> None:
    # Tokyo (UTC+9): target_date = 2026-12-28 starts at 2026-12-27 15:00 UTC.
    # If hours=48 fetch ran at 2026-12-30 06:00 UTC, fetch_window_start_utc = 2026-12-28 06:00 UTC
    # which drops 00:00-14:59 JST on Dec 28 -> MUST NOT declare COMPLETED_METAR!
    target = dt.date(2026, 12, 28)
    now_utc = dt.datetime(2026, 12, 30, 6, 0, tzinfo=dt.timezone.utc)
    rows = [
        {
            "obsTime": int(dt.datetime(2026, 12, 28, 7, 0, tzinfo=dt.timezone.utc).timestamp()),  # 16:00 JST Dec 28
            "rawOb": "METAR RJTT 280700Z 02010KT 9999 FEW030 11/02 Q1020",
        },
        {
            "obsTime": int(dt.datetime(2026, 12, 29, 0, 0, tzinfo=dt.timezone.utc).timestamp()),  # 09:00 JST Dec 29
            "rawOb": "METAR RJTT 290000Z 02008KT 9999 CLR 09/01 Q1022",
        },
    ]

    truncated_summary = summarize_metar(
        icao="RJTT",
        is_official=True,
        target_date=target,
        unit="C",
        utc_offset_sec=9 * 3600,
        tz_name="Asia/Tokyo",
        metar_rows=rows,
        now_utc=now_utc,
        fetch_window_start_utc=now_utc - dt.timedelta(hours=48),
    )
    assert truncated_summary.day_status != "COMPLETED_METAR"

    # When window covers 2026-12-28 00:00 JST (2026-12-27 15:00 UTC), COMPLETED_METAR is allowed
    full_summary = summarize_metar(
        icao="RJTT",
        is_official=True,
        target_date=target,
        unit="C",
        utc_offset_sec=9 * 3600,
        tz_name="Asia/Tokyo",
        metar_rows=rows,
        now_utc=now_utc,
        fetch_window_start_utc=dt.datetime(2026, 12, 27, 14, 0, tzinfo=dt.timezone.utc),
    )
    assert full_summary.day_status == "COMPLETED_METAR"


def test_summarize_metar_cor_deduplication_by_obs_time() -> None:
    target = dt.date(2026, 12, 29)
    ts_same = int(dt.datetime(2026, 12, 29, 18, 51, tzinfo=dt.timezone.utc).timestamp())
    now_utc = dt.datetime(2026, 12, 29, 20, 0, tzinfo=dt.timezone.utc)

    # Non-COR and COR sharing identical obsTime -> COR wins, obs_count_today == 1
    rows_a = [
        {"obsTime": ts_same, "rawOb": "METAR KLGA 291851Z 25010KT 10SM CLR 15/10 A3000"},
        {"obsTime": ts_same, "rawOb": "METAR COR KLGA 291851Z 25010KT 10SM CLR 18/10 A3000 RMK T01830100"},
    ]
    s_a = summarize_metar(
        icao="KLGA",
        is_official=True,
        target_date=target,
        unit="F",
        utc_offset_sec=-5 * 3600,
        metar_rows=rows_a,
        now_utc=now_utc,
    )
    assert s_a.obs_count_today == 1
    assert s_a.obs_max_rounded == 65
    assert s_a.latest_temp_c == 18.3

    # Reverse order: COR first, stale non-COR second -> COR still wins
    rows_b = list(reversed(rows_a))
    s_b = summarize_metar(
        icao="KLGA",
        is_official=True,
        target_date=target,
        unit="F",
        utc_offset_sec=-5 * 3600,
        metar_rows=rows_b,
        now_utc=now_utc,
    )
    assert s_b.obs_count_today == 1
    assert s_b.obs_max_rounded == 65
    assert s_b.latest_temp_c == 18.3
