"""네트워크 없이 전체 로직 검증.

시나리오:
  Day1~3  관측 기간 — 가격 수집, 알림 없음, 기준가 형성
  Day4    평범한 가격 — 알림 없음
  Day5    특가 등장 — 알림 발생 (record)
  Day5b   같은 가격 재실행 — 중복 억제로 알림 없음
  Day6    더 낮은 특가 — 재알림
"""
from __future__ import annotations

import datetime as dt
import sys
import pathlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import engine  # noqa: E402
from app.settings import load  # noqa: E402
from app.state import State  # noqa: E402
from app.notify import format_alerts  # noqa: E402


CFG = load()
# **기준일은 실제 오늘.** 고정 날짜(2026-08-01)로 두었더니 8월 4일부터
# 전체 테스트가 달력 때문에 깨졌다 — `fresh_leg_price`가 실제 현재 시각으로
# 나이를 재기 때문에, 시간이 흐르면 테스트가 채운 leg가 '묵은 것'이 된다.
# 파이프라인 시험 구간은 오늘을 기준으로 삼고, 출발일도 상대값으로 만든다.
TODAY0 = dt.date.today()


def _pick_dep0() -> list:
    """시험용 출발일 2개. **제외 요일(일·월·화)·제외일·감시 기간을 피해** 고른다.
    고정 날짜로 두면 달력이 흐르다 깨진다 — 실제로 8/4부터 2주간 전체 테스트가
    죽어 있었는데 아무도 몰랐다."""
    from app import engine as _e
    d = max(TODAY0, CFG.period_start) + dt.timedelta(days=14)
    end = CFG.period_end - dt.timedelta(days=max(CFG.trip_nights) + 1)
    ok = []
    while d <= end and len(ok) < 2:
        if not _e.is_excluded_departure(CFG, d):
            ok.append(d)
        d += dt.timedelta(days=1)
    if len(ok) < 2:
        raise RuntimeError("감시 기간 안에 시험 가능한 출발일이 부족하다")
    return ok


DEP0, DEP1 = _pick_dep0()


def fake_fill_legs(state: State, day: dt.date, out_price: int, ret_price: int,
                   route_key: str = "ICN-NGO") -> None:
    """해당 노선의 9월 일부 날짜 leg를 가짜 가격으로 채운다."""
    now = dt.datetime.combine(day, dt.time(12), tzinfo=dt.timezone.utc)
    for d in [DEP0, DEP1]:
        state.record_leg(State.leg_key(route_key, "out", d.isoformat()),
                         price=out_price, airline="Jeju Air",
                         dep_time="07:30", arr_time="09:10", now=now)
        for n in CFG.trip_nights:
            r = d + dt.timedelta(days=n)
            state.record_leg(State.leg_key(route_key, "ret", r.isoformat()),
                             price=ret_price, airline="Jeju Air",
                             dep_time="19:40", arr_time="21:30", now=now)


def run_day(state: State, day: dt.date, out_p: int, ret_p: int):
    fake_fill_legs(state, day, out_p, ret_p)
    combos = engine.build_combos(CFG, state, day)
    alerts = engine.process(CFG, state, combos, day)
    return combos, alerts


def main():
    state = State.__new__(State)
    state.legs, state.baselines, state.alerts_sent, state.meta = {}, {}, {}, {}

    # 관측 기간 (120,000 + 130,000 = 250,000) — 길이는 config를 따른다
    obs = CFG.observation_days
    for i in range(obs):
        day = TODAY0 + dt.timedelta(days=i)
        combos, alerts = run_day(state, day, 120_000, 130_000)
        assert combos, "콤보 생성 실패"
        assert alerts == [], f"관측 기간에 알림 발생: day{i+1}"
    unit = f"NGO|{DEP0:%Y-%m}"   # v2.07: 기준가 단위는 도시×월. 월을 박아두면 달이 넘어갈 때 깨진다 (v2.56)
    assert state.baselines[unit]["baseline"] == 250_000
    print(f"OK 관측기간 {obs}일: 기준가 {state.baselines[unit]['baseline']:,}원, 알림 0건")

    # 관측 직후: 평범한 가격 (260,000) → 알림 없음
    _, alerts = run_day(state, TODAY0 + dt.timedelta(days=obs), 125_000, 135_000)
    assert alerts == [], "평범한 가격에 알림 발생"
    print("OK 관측직후 평상가: 알림 0건")

    # 특가 (99,000 + 101,000 = 200,000) → record 알림
    _, alerts = run_day(state, TODAY0 + dt.timedelta(days=obs + 1), 99_000, 101_000)
    assert alerts, "특가에 알림 미발생"
    assert all(a.kind == "record" for a in alerts)
    msgs = format_alerts(CFG, alerts, combos)
    assert len(msgs) == 1 and "싸짐" in msgs[0] and "100,000" in msgs[0]
    engine.mark_sent(state, alerts)
    print(f"OK 특가: 알림 {len(alerts)}건 (묶음 1개 메시지)")
    print("\n----- 메시지 미리보기 -----")
    import re
    print(re.sub(r"<[^>]+>", "", msgs[0]))
    print("-----\n")

    # 같은 가격 재실행 → 중복 억제
    _, alerts = run_day(state, TODAY0 + dt.timedelta(days=obs + 1), 99_000, 101_000)
    assert alerts == [], "중복 억제 실패"
    print("OK 동일가 재실행: 알림 0건 (중복 억제)")

    # 더 낮은 특가 (190,000) → 재알림
    _, alerts = run_day(state, TODAY0 + dt.timedelta(days=obs + 2), 95_000, 95_000)
    assert alerts, "더 낮은 특가에 재알림 미발생"
    print(f"OK 추가 하락: 재알림 {len(alerts)}건")

    # 샤딩 검증: 전 leg가 6개 샤드에 고르게 분배 + 임박분 포함 여부
    legs = engine.all_legs(CFG, TODAY0)
    dist = [0] * CFG.shards
    for leg in legs:
        dist[engine.shard_of(leg, CFG.shards)] += 1
    per_run = len(engine.legs_for_run(CFG, TODAY0, 0))
    print(f"\nOK 샤딩: 전체 {len(legs)}개 leg, 샤드 분포 {dist}, "
          f"1회 실행 검색량 ≈ {per_run}건")

    test_window_override()
    test_widened_window_marks_off_preference()
    test_off_window_mark_is_short()
    test_time_hist_persisted()
    test_roundtrip_verification()
    test_display_selection()

    test_tolerant_parser()
    test_preview_alerts()
    test_per_person_and_link()
    test_price_ordering()
    test_cross_airport_combos()
    test_weak_alert_suppressed()
    test_header_matches_cheapest_shown()
    test_digest()
    test_live_board()
    test_board_ids_compact()
    test_exclude_airlines()
    test_poll_commands()
    test_month_filter()
    test_run_mode_parsing()
    test_naver_parser()
    test_naver_leg_merge()
    test_naver_schedule()
    test_naver_job_order()
    test_call_signatures()
    test_all_imports_resolve()
    test_mark_sent_only_shown()
    test_rt_price_persisted()
    test_links_match_payment()
    test_mixed_source_links()
    test_unit_is_city()
    test_verify_targets_catch_skew()
    test_tfs_time_filter()
    test_baseline_unstick()
    test_new_vs_drop_badge()
    test_fresh_rt_is_not_asked_again()
    test_naver_skips_fresh()
    test_domestic_skips_roundtrip()
    test_no_telegram_command_patterns()
    test_rules_are_enforced_not_remembered()
    test_near_dates_linked()
    test_time_histogram()
    test_bundle_gap_filter()
    test_cycle_progress()
    test_airport_note_same_seoul_side_cross()
    test_board_grouped_by_country()
    test_roundtrip_uses_effective_window()
    test_return_arrives_same_day()
    test_run_status_rt_fraction_same_set()
    test_verify_pool_per_city_month()
    test_board_min_one_per_month()
    test_naver_intl_airline_skips_badges()
    test_empty_slots_and_seen_times()
    test_bali_route()
    test_taipei_two_airports()
    test_block_detection_and_stop()
    test_no_result_block_diag()
    test_new_format_scan()
    test_page_retry_and_verifying()
    test_crash_is_saved()
    test_naver_intl()
    test_google_browser_reading()
    test_google_waits_until_open()
    test_dead_route_never_blocks_queue()
    test_roundtrip_share_and_naver_hint()
    test_top_refresh_and_age()
    test_no_false_failure_alert()
    test_gitsync()
    test_audit_rules()
    test_fill_first()
    test_unsure_keeps_price_and_order()

    print("\n=== 전체 통과 ===")




































































def test_links_match_payment():
    """링크가 **실제 구매 방식**과 일치해야 한다 (v2.22).

    예전엔 편도 2장이 싼데도 왕복 링크를 줬다. 눌러도 그 가격이 화면에 없어
    "왕복권으로 구매" 같은 안내가 필요했는데, 링크가 맞으면 문구가 불필요하다.
    """
    import base64
    import re as _re
    cfg = load()
    route = [r for r in cfg.routes if r.key == "ICN-NGO"][0]

    def _rv(b, k):
        v = s2 = 0
        while True:
            x = b[k]; k += 1
            v |= (x & 0x7F) << s2
            if not x & 0x80:
                return v, k
            s2 += 7

    def trip_of(u):
        """tfs에서 여정 종류(필드 19)를 읽는다. 1=왕복 2=편도"""
        tfs = u.split("tfs=")[1].split("&")[0]
        raw = base64.urlsafe_b64decode(tfs + "=" * (-len(tfs) % 4))
        i, trip = 0, None
        while i < len(raw):
            key, i = _rv(raw, i)
            fno, wt = key >> 3, key & 7
            if wt == 0:
                v, i = _rv(raw, i)
                if fno == 19:
                    trip = v
            elif wt == 2:
                ln, i = _rv(raw, i)
                i += ln
            else:
                break
        return trip

    def mk(rt):
        c = engine.Combo(
            route=route, dep=dt.date(2026, 8, 8), nights=4, price=380_000,
            out_leg={"price": 100_000, "dep_time": "07:30", "airline": "A"},
            ret_leg={"price": 280_000, "dep_time": "18:00", "airline": "A"},
            city="NGO")
        c.rt_price = rt
        return c

    def goog_of(msg):
        return [u for u in _re.findall(r'href="([^"]+)"', msg)
                if "google.com" in u]

    # 왕복이 싼 경우 → 날짜 **범위 전체**가 왕복 링크 하나
    c = mk(300_000)
    a = engine.Alert(kind="baseline", combo=c, baseline=500_000, prev_min=None)
    g = goog_of(format_alerts(cfg, [a], [c])[0])
    assert len(g) == 1 and trip_of(g[0]) == 1, (len(g), [trip_of(u) for u in g])

    # 편도가 싼 경우 → **각 날짜**가 그 편의 편도 링크
    c = mk(None)
    a = engine.Alert(kind="baseline", combo=c, baseline=500_000, prev_min=None)
    msg = format_alerts(cfg, [a], [c])[0]
    g = goog_of(msg)
    assert len(g) == 2, len(g)
    assert all(trip_of(u) == 2 for u in g), [trip_of(u) for u in g]
    # 날짜 자체가 링크여야 한다 (아래에 따로 링크 줄을 두지 않는다)
    assert '">8/8(토)</a>' in msg and '">8/12(수)</a>' in msg, msg
    print("OK 링크: 날짜가 링크 · 왕복이면 범위 1개 · 편도면 날짜별 2개")




# ---------------------------------------------------------------- v1.11 / v1.12



def test_widened_window_marks_off_preference():
    """넓힌 창 노선은 그 안에서 최저가를 고르되, 선호 시간 밖이면 표시한다.

    가고시마 out은 실측 1/14(7%), 삿포로 ret은 2/18(11%)만 선호 시간 안이다.
    이런 노선에 '오전 우선'을 강제하면 오버라이드를 준 이유와 모순되고,
    드물게 있는 비싼 오전 편을 '특가'라며 알리게 된다.
    대신 선호 시간 밖이면 알림에 반드시 표시해 사용자가 판단하게 한다.
    """
    import datetime as _dt
    from app import search as S

    class _T:
        def __init__(self, h):
            self.time = [h, 0]

    class _Seg:
        def __init__(self, h):
            self.departure, self.arrival = _T(h), _T(h + 2)
            self.from_airport = type("A", (), {"code": "ICN", "name": "I"})()
            self.to_airport = type("A", (), {"code": "KOJ", "name": "K"})()

    class _It:
        def __init__(self, h, price):
            self.flights, self.price, self.airlines = [_Seg(h)], price, ["KE"]
            self.type = "KE"

    pref = (_dt.time(6, 0), _dt.time(13, 0))
    wide = (_dt.time(6, 0), _dt.time(17, 0))
    orig = S._do_fetch
    try:
        # 넓힌 창 안 최저가를 고르고, 선호 밖이므로 표시
        S._do_fetch = lambda *a, **k: [_It(9, 500_000), _It(16, 400_000)]
        r = S.search_leg("ICN", "KOJ", "2026-08-01", adults=2, window=wide,
                         preferred_window=pref, retries=1)
        assert r and r.price == 400_000 and r.off_window, r

        # 최저가가 선호 시간 안이면 표시하지 않는다
        S._do_fetch = lambda *a, **k: [_It(9, 300_000), _It(16, 400_000)]
        r = S.search_leg("ICN", "KOJ", "2026-08-01", adults=2, window=wide,
                         preferred_window=pref, retries=1)
        assert r and r.price == 300_000 and not r.off_window, r

        # 넓힌 창이 없는 일반 노선은 선호 창이 절대 기준 (16시 편은 아예 후보 밖)
        S._do_fetch = lambda *a, **k: [_It(16, 100_000)]
        r = S.search_leg("ICN", "NGO", "2026-08-01", adults=2, window=pref,
                         preferred_window=None, retries=1)
        assert r is None, r
    finally:
        S._do_fetch = orig
    print("OK 넓힌 창: 그 안 최저가 채택 · 선호 밖이면 표시 · 일반 노선 불변")


def test_preview_alerts():
    """미리보기가 기준가·중복억제와 무관하게 노선별 최저를 뽑는지 (v1.22)."""
    cfg = load()
    route = cfg.routes[0]
    combos = [engine.Combo(route=route, dep=dt.date(2026, 9, 10) + dt.timedelta(days=i),
                           nights=3, price=900_000 - i * 1000,
                           out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
                           ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"})
              for i in range(6)]
    pv = engine.preview_alerts(cfg, combos)
    assert len(pv) == cfg.bundle_top_n, len(pv)
    assert min(a.combo.price for a in pv) == min(c.price for c in combos)
    # 기준가를 조합가와 같게 세팅하므로 메시지에 '기준가' 줄이 자연스럽게 나온다
    msg = format_alerts(cfg, pv, combos)[0]
    assert "원</b>/인" in msg
    print(f"OK 미리보기: 콤보 {len(combos)}개 → 노선별 최저 {len(pv)}건")


def test_per_person_and_link():
    """금액은 1인당 우선 표기, 링크는 항공사 코드로 좁혀지는지 (v1.23)."""
    from app.links import google_flights_url
    cfg = load()
    route = cfg.routes[0]
    combo = engine.Combo(
        route=route, dep=dt.date(2026, 9, 10), nights=3, price=800_000,
        out_leg={"price": 300_000, "airline": "Jeju Air", "dep_time": "07:30",
                 "carrier": "7C"},
        ret_leg={"price": 500_000, "airline": "Jeju Air", "dep_time": "19:40",
                 "carrier": "7C"})
    a = engine.Alert(kind="baseline", combo=combo, baseline=850_000, prev_min=None)
    msg = format_alerts(cfg, [a])[0]
    assert "400,000원</b>/인" in msg, msg      # 800,000 / 성인 2명 (굵게)
    assert "<a href=" in msg, msg              # 링크

    # 항공사 코드가 들어가면 링크가 달라져야 한다
    with_code = google_flights_url(route, combo.dep, combo.ret, cfg.adults, ["7C"])
    without = google_flights_url(route, combo.dep, combo.ret, cfg.adults, [])
    assert with_code != without and "tfs=" in with_code
    # 코드를 모르면 필터 없는 링크 + 다른 라벨
    combo.out_leg["carrier"] = combo.ret_leg["carrier"] = ""
    msg2 = format_alerts(cfg, [a])[0]
    assert "<a href=" in msg2, msg2
    print("OK 1인당 표기 + 항공사 필터 링크")


def test_price_ordering():
    """표시 순서가 실제 강조 금액(편도·왕복 중 싼 쪽) 오름차순인지 (v1.25)."""
    cfg = load()
    r1, r2 = cfg.routes[0], cfg.routes[1]

    def mk(route, day, one_way, rt):
        c = engine.Combo(route=route, dep=dt.date(2026, 9, day), nights=3,
                         price=one_way,
                         out_leg={"price": 1, "dep_time": "07:30",
                                  "airline": "X", "carrier": "7C"},
                         ret_leg={"price": 1, "dep_time": "19:40",
                                  "airline": "X", "carrier": "7C"})
        a = engine.Alert(kind="baseline", combo=c, baseline=one_way, prev_min=None)
        a.rt_price = rt
        return a

    # 같은 노선 안: 편도 기준으론 800<850 이지만 실제 금액은 500<800
    alerts = [mk(r1, 10, 800_000, 1_200_000),   # 표시 800,000
              mk(r1, 11, 850_000, 500_000),     # 표시 500,000
              # 다른 노선은 더 싸다 → 메시지가 먼저 나가야 한다
              mk(r2, 12, 400_000, None)]        # 표시 400,000
    msgs = format_alerts(cfg, alerts)
    assert len(msgs) == 2, msgs
    assert engine.city_label(cfg, r2) in msgs[0], "더 싼 도시의 메시지가 먼저 와야 한다"

    body = msgs[1]
    i_cheap = body.index("250,000")   # 500,000 / 2명
    i_exp = body.index("400,000")     # 800,000 / 2명 (편도 2장)
    assert i_cheap < i_exp, f"싼 항목이 위에 와야 한다:\n{body}"
    print("OK 정렬: 노선 간·노선 내 모두 실제 금액 오름차순")


def test_new_vs_drop_badge():
    """첫 알림엔 🆕, 재알림엔 얼마나 더 내렸는지 표시 (v1.26)."""
    cfg = load()
    c = engine.Combo(route=cfg.routes[0], dep=dt.date(2026, 9, 10), nights=3,
                     price=800_000,
                     out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
                     ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"})
    first = engine.Alert(kind="baseline", combo=c, baseline=850_000, prev_min=None)
    msg = format_alerts(cfg, [first])[0]
    assert "🔻" not in msg, "첫 알림에는 하락 표시가 없어야 한다"

    again = engine.Alert(kind="baseline", combo=c, baseline=850_000,
                         prev_min=None, prev_sent=900_000)
    msg = format_alerts(cfg, [again])[0]
    # 화살표와 금액만. 설명 문장은 두지 않는다 (v2.27)
    assert "🔻50,000" in msg, msg          # 100,000 / 2명
    assert "지난 알림보다" not in msg, "설명 문장이 남아 있다"
    assert msg.count("\n") <= 6, "하락 표시가 줄을 하나 더 잡아먹는다"
    print("OK 재알림 표시: 첫 알림은 조용, 재알림은 🔻금액만")


def test_bundle_gap_filter():
    """가격 차이가 미미한 옆 날짜는 묶음에서 빠지는지 (v1.27)."""
    cfg = load()
    r = cfg.routes[0]

    def mk(day, price):
        c = engine.Combo(route=r, dep=dt.date(2026, 9, day), nights=3, price=price,
                         out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
                         ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"})
        return engine.Alert(kind="baseline", combo=c, baseline=price, prev_min=None)

    # 1% 차이 3개 → 1줄만 남아야 한다 (기본 임계 3%)
    msg = format_alerts(cfg, [mk(10, 800_000), mk(11, 808_000), mk(12, 816_000)])[0]
    assert msg.split("다른 날짜")[0].count("3박") == 1, msg

    # 10% 차이면 둘 다 보여야 한다
    msg = format_alerts(cfg, [mk(10, 800_000), mk(11, 880_000)])[0]
    assert msg.split("다른 날짜")[0].count("3박") == 2, msg
    print("OK 묶음 간격: 1% 차이는 1줄로 정리, 10% 차이는 각각 노출")


def test_cycle_progress():
    """샤드를 다 훑으면 완주로 잡고, 보고 정책이 지켜지는지 (v1.28)."""
    cfg = load()
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta = {}, {}, {}, {}
    today = dt.date(2026, 8, 1)

    # 샤드를 하나씩 돌면 마지막에 완주
    for i in range(cfg.shards):
        n, total, done = engine.note_shard(cfg, st, i)
        assert total == cfg.shards
        assert done == (i == cfg.shards - 1), (i, done)
    assert st.meta["cycle_shards"] == [], "완주 후에는 진행도가 초기화돼야 한다"

    # 샤드가 여러 개면, 같은 샤드가 반복돼도 완주로 오인하지 않는다
    # (샤드가 1이면 매 실행이 곧 완주이므로 이 검사는 해당 없음)
    if cfg.shards > 1:
        st.meta["cycle_shards"] = []
        for _ in range(cfg.shards + 2):
            _, _, done = engine.note_shard(cfg, st, 0)
            assert not done, "같은 샤드 반복은 완주가 아니다"
    else:
        st.meta["cycle_shards"] = []
        _, _, done = engine.note_shard(cfg, st, 0)
        assert done, "샤드가 1이면 한 번 실행이 곧 완주여야 한다"

    # 보고 정책 (v1.47부터 기본은 off — 고정판이 그 역할을 대신한다)
    import copy
    d = copy.copy(cfg)
    d.cycle_report = "daily"
    d.digest_hour = 0                     # 시각 조건은 여기서 검증하지 않는다
    first = engine.cycle_report(d, st, today, 1017)
    assert first and "1,017" in first, first
    assert engine.cycle_report(d, st, today, 1017) is None, "하루 두 번 보고됨"

    # off면 아예 보내지 않는다. YAML이 따옴표 없는 off를 False로 읽어
    # 두 분기를 모두 비껴가 매번 발송되던 버그가 있었다 (v1.47)
    from app.settings import _cycle_policy
    assert _cycle_policy(False) == "off" and _cycle_policy("off") == "off"
    o = copy.copy(cfg)
    o.cycle_report = "off"
    st.meta.pop("last_cycle_report", None)
    assert engine.cycle_report(o, st, today, 1017) is None, "off인데 발송됨"
    print("OK 한 바퀴: 완주 판정·중복 방지·하루 1회 보고")



def test_rules_are_enforced_not_remembered():
    """**규칙 감시 테스트.** 세 화면이 규범을 지키는지 구조로 확인한다.

    왜 필요한가: v2.18의 정렬 수정이 알림에만 들어가 고정판·전체시세는
    8버전 동안 어긋난 순서로 나갔다. 문서에 적어두는 것만으로는 안 지켜진다.
    아래 셋 중 하나라도 깨지면 이 테스트가 잡는다.
    """
    import app.notify as N
    from app import engine as E
    cfg = load()
    kix = [r for r in cfg.routes if r.destination == "KIX"]
    assert len(kix) >= 2, "인천·김포가 함께 있는 노선으로 시험해야 한다"

    def mk(route, day, price, rt=None, nights=3):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, day), nights=nights,
            price=price, rt_price=rt,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "A", "carrier": "7C"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "A", "carrier": "7C"})

    # **후보 수가 top N보다 많아야** 선별이 실제로 무언가를 걸러낸다.
    # (3개만 두면 어떤 잣대로 골라도 다 통과해 테스트가 무의미해진다 — 실제로
    #  처음 짠 감시 테스트가 그래서 회귀를 못 잡았다.)
    # 가장 싼 조합(pay 20만)을 **편도합산으로는 꼴찌**로 만들어 둔다.
    assert cfg.bundle_top_n == 3, "이 시험은 top N=3을 전제로 한다"
    a1 = mk(kix[0], 2, 400_000)
    a2 = mk(kix[1], 9, 450_000)
    a3 = mk(kix[0], 16, 500_000)
    a4 = mk(kix[1], 23, 900_000, rt=200_000)     # price 꼴찌 · pay 1등
    combos = [a1, a2, a3, a4]
    assert [c.pay for c in combos] == [400_000, 450_000, 500_000, 200_000]

    def prices(msg):
        import re as _re
        plain = _re.sub(r"<[^>]+>", "", msg)
        return [int(x.replace(",", ""))
                for x in _re.findall(r"^([\d,]{6,})", plain, _re.M)]

    # ── 규칙 1: 세 화면 모두 pay 오름차순 ─────────────────────────────
    alerts = [engine.Alert(kind="baseline", combo=c, baseline=700_000,
                           prev_min=None) for c in combos]
    screens = {
        "알림": format_alerts(cfg, alerts, combos, dt.date(2026, 8, 1)),
        "고정판": N.format_board(cfg, combos, "07/31 15:00", dt.date(2026, 8, 1)),
        "전체시세": N.format_digest(cfg, combos, "", dt.date(2026, 8, 1)),
    }
    for name, msgs in screens.items():
        for m in msgs:
            got = prices(m)
            assert got == sorted(got), f"{name} 정렬 깨짐: {got}"
        # 인천·김포가 한 도시 블록으로 합쳐져 함께 정렬돼야 한다
        joined = "\n".join(msgs)
        assert joined.count("오사카") + joined.count("KIX") >= 1, name

    # ── 규칙 2: 왕복이 싼 조합이 후보에서 밀리지 않는다 ────────────────
    # price로 고르면 가장 싼 a3(pay 30만)이 top3 밖으로 밀릴 수 있다.
    shown = []
    format_alerts(cfg, alerts, combos, dt.date(2026, 8, 1), used=shown)
    cheapest = min(combos, key=lambda c: c.pay)
    assert any(a.combo is cheapest for a in shown), \
        "가장 싼(왕복) 조합이 표시되지 않았다 — 선별을 price로 하고 있다"

    # ── 규칙 3: engine의 검증 대상과 notify의 표시 대상이 같다 ─────────
    picked = {id(a.combo) for a in E.display_selection(cfg, alerts)}
    assert {id(a.combo) for a in shown} <= picked, \
        "표시된 건이 왕복 검증 대상 밖이다 — 선별 규칙이 두 벌로 갈라졌다"

    # ── 규칙 4: 세 화면이 실제로 공용 부품을 거친다 ────────────────────
    real = N.entry_lines
    calls = {"n": 0}
    try:
        N.entry_lines = lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1),
                                         real(*a, **k))[1]
        for fn in (lambda: format_alerts(cfg, alerts, combos, dt.date(2026, 8, 1)),
                   lambda: N.format_board(cfg, combos, "x", dt.date(2026, 8, 1)),
                   lambda: N.format_digest(cfg, combos, "", dt.date(2026, 8, 1))):
            before = calls["n"]
            fn()
            assert calls["n"] > before, "공용 항목 형식을 쓰지 않는 화면이 있다"
    finally:
        N.entry_lines = real

    print("OK 규칙 감시: 세 화면 pay 오름차순 · 선별 한 벌 · 공용 부품 경유")



def test_fresh_rt_is_not_asked_again():
    """**신선한 왕복 실가는 다시 묻지 않는다** (v2.34).

    `rt_freshness_days` 동안 믿겠다고 해놓고 매 실행 재조회하면 조회 예산이
    전부 재확인에 쓰인다. 실측: 대상 411건 중 모르는 것은 61건뿐이었고
    나머지 350건이 이미 아는 신선한 값이었다. 상한을 240→450으로 올려
    풀 전체가 대상이 되면서 드러났다.
    """
    import datetime as _dt
    cfg = load()
    cfg.verify_skip_domestic = False     # 이 시험의 관심사는 신선도뿐
    route = [r for r in cfg.routes if r.key == "GMP-CJU"][0]
    now = _dt.datetime.now(_dt.timezone.utc)

    def mk(nights, rt_price=None, age_days=None):
        at = ""
        if age_days is not None:
            at = (now - _dt.timedelta(days=age_days)).isoformat()
        return engine.Combo(
            route=route, dep=_dt.date(2026, 9, 10), nights=nights, price=900_000,
            out_leg={"price": 100_000, "dep_time": "07:00"},
            ret_leg={"price": 800_000, "dep_time": "19:00"},
            city="CJU", rt_price=rt_price, rt_at=at)

    fresh = mk(3, 500_000, age_days=0)                        # 방금 확인
    stale = mk(4, 500_000, age_days=cfg.rt_freshness_days + 1)  # 기한 지남
    unknown = mk(5)                                            # 모름

    got = engine.verify_targets(cfg, [fresh, stale, unknown])
    assert fresh not in got, "신선한 값을 다시 물었다 — 예산이 재확인에 샌다"
    assert stale in got and unknown in got, "오래됐거나 모르는 것은 물어야 한다"
    assert got[0] is unknown, "모르는 것이 먼저여야 한다"
    print("OK 왕복 검증 대상: 신선한 것 제외 · 모르는 것 우선")



def test_naver_skips_fresh():
    """**네이버도 신선한 것은 다시 긁지 않는다** (v2.37).

    왕복 실가(v2.34)와 같은 문제가 네이버 수집에도 있었다 — 정렬만 하고
    제외를 안 해서, 남은 게 1건뿐인 날에도 25분 예산을 다 써서 이미 가진
    값을 다시 수집했다. 네이버는 브라우저를 띄우고 요청이 늘수록 차단
    위험이 커지므로 이쪽이 더 나쁘다.
    """
    import datetime as _dt
    from app import naver_collect as NVC

    now = _dt.datetime.now(_dt.timezone.utc)
    cut = (now - _dt.timedelta(days=3)).isoformat()
    day = _dt.date(2026, 9, 10)
    pairs = [("GMP", "CJU", "out", "GMP-CJU")]
    dates = {("GMP", "CJU", "out"): [day]}
    known = {f"GMP-CJU|out|{day.isoformat()}": {"price": 1, "at": now.isoformat()}}

    calls = []

    class FakeProbe:
        @staticmethod
        def _ensure_playwright():
            calls.append("launch")      # 여기 오면 브라우저를 띄운 것
            return False

        @staticmethod
        def _start_display():
            return None

    # 전부 신선 → **브라우저를 띄우지도 않아야 한다**
    out, remain, total, dstat = NVC.collect(
        pairs, dates, 2, {}, known=known, probe_mod=FakeProbe, fresh_cut=cut)
    assert calls == [], "신선한데도 브라우저를 띄웠다 — 25분이 재수집에 샌다"
    assert total == 1, "대상 총량(분모)은 그대로여야 한다"
    assert remain == 0 and not out

    # 만료됐으면 다시 긁는다
    old = {f"GMP-CJU|out|{day.isoformat()}":
           {"price": 1, "at": (now - _dt.timedelta(days=5)).isoformat()}}
    NVC.collect(pairs, dates, 2, {}, known=old,
                probe_mod=FakeProbe, fresh_cut=cut)
    assert calls == ["launch"], "만료된 값을 다시 긁지 않았다"
    print("OK 네이버 수집: 신선한 것 건너뜀 · 만료된 것만 다시")



def test_domestic_skips_roundtrip():
    """**국내선은 왕복 실가를 묻지 않는다** (v2.39).

    국내 LCC는 편도 단위로 팔아 왕복 = 편도 2장이다. 실측 김포-제주 40건 중
    왕복이 싼 건 2건(5%)·평균 절감 1인 1,000원. 반면 일본 노선은 44~100%가
    왕복이 싸고 절감이 1.5만~36만원이다. 조회 예산과 차단 위험을 그쪽에 몰아준다.
    """
    import datetime as _dt
    cfg = load()
    dom = [r for r in cfg.routes if r.domestic][0]
    intl = [r for r in cfg.routes if not r.domestic][0]

    def mk(route):
        return engine.Combo(
            route=route, dep=_dt.date(2026, 9, 10), nights=3, price=900_000,
            out_leg={"price": 100_000, "dep_time": "07:00"},
            ret_leg={"price": 800_000, "dep_time": "19:00"},
            city=route.destination)

    d, i = mk(dom), mk(intl)
    got = engine.verify_pool(cfg, [d, i])
    assert d not in got, "국내선에 왕복 조회 예산을 쓰고 있다"
    assert i in got, "국제선은 반드시 물어야 한다"

    cfg.verify_skip_domestic = False      # 되돌릴 수 있어야 한다
    assert d in engine.verify_pool(cfg, [d, i])
    print("OK 왕복 대상: 국내선 제외 · 스위치로 되돌릴 수 있음")



def test_no_telegram_command_patterns():
    """**`/숫자`가 봇 명령어로 오인식되는 패턴을 만들지 않는다** (v2.44).

    텔레그램은 이모지·공백 뒤의 `/19` 같은 것을 봇 명령어로 자동 인식한다 —
    파랗게 되고 누르면 채팅창에 입력된다. `16:20⚠/19:05`(⚠가 시각 뒤)가
    정확히 그랬다(실사용 보고, 가고시마). ⚠는 시각 앞에 붙는다.
    슬래시 앞은 항상 숫자여야 한다.
    """
    import re as _re, datetime as _dt
    from app import notify as N
    cfg = load()
    route = [r for r in cfg.routes if not r.domestic][0]
    c = engine.Combo(
        route=route, dep=_dt.date(2026, 9, 10), nights=3, price=400_000,
        out_leg={"price": 1, "dep_time": "16:20", "off_window": True},
        ret_leg={"price": 1, "dep_time": "19:05", "off_window": True})
    a = engine.Alert(kind="baseline", combo=c, baseline=500_000, prev_min=None)
    texts = (format_alerts(cfg, [a], [c])
             + N.format_board(cfg, [c], "x", _dt.date(2026, 8, 1))
             + N.format_digest(cfg, [c], "", _dt.date(2026, 8, 1)))
    for m in texts:
        plain = _re.sub(r"<[^>]+>", "", m)
        bad = _re.findall(r"(?:^|[^0-9A-Za-z])/[0-9A-Za-z]", plain, _re.M)
        assert not bad, f"명령어 오인식 패턴: {bad} in {plain[:200]}"
    print("OK 텔레그램 명령어 오인식 없음 (⚠는 시각 앞)")


def test_near_dates_linked():
    """근처 날짜 목록의 각 줄이 눌러서 갈 수 있는 링크인지 (v1.31)."""
    cfg = load()
    r = cfg.routes[0]

    def mk(day, price):
        return engine.Combo(
            route=r, dep=dt.date(2026, 9, day), nights=3, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "제주항공",
                     "carrier": "7C"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "제주항공",
                     "carrier": "7C"})

    top = mk(10, 800_000)
    a = engine.Alert(kind="baseline", combo=top, baseline=850_000, prev_min=None)
    near = [mk(12, 820_000), mk(14, 840_000)]
    msg = format_alerts(cfg, [a], [top] + near, today=dt.date(2026, 8, 1))[0]

    # v2.27부터 구역 자체가 없다 — 한 메시지 = 하나의 오름차순 목록.
    body = msg
    assert "다른 날짜" not in msg, "구역을 나누면 금액이 다시 처음부터 시작한다"
    assert body.count("<a href=") >= len(near), msg   # 편도면 날짜 2개가 링크
    assert "9/12" in body, body                         # 날짜·요일
    assert "410,000" in body, body                      # 820,000 / 2명
    assert "D-" not in body, "D-day는 빼기로 했다"

    # 메시지 전체가 오름차순이어야 한다 (13만 → 16만 → 13만 사태 방지)
    import re as _re
    shown = [int(x.replace(",", "")) for x in
             _re.findall(r"([\d,]+)원/인", _re.sub(r"</?b>", "", msg))]
    assert shown == sorted(shown), f"금액이 오름차순이 아니다: {shown}"
    print("OK 근처 날짜: 본문에 오름차순 통합 · 링크·시각·항공사 포함")


def test_time_histogram():
    """시간창에 걸려 탈락한 편까지 포함해 출발 시각이 집계되는지 (v1.32)."""
    import datetime as _dt
    from app import search as S

    class _T:
        def __init__(self, h, m=0):
            self.time = [h, m]

    class _Seg:
        def __init__(self, h):
            self.departure, self.arrival = _T(h), _T(h + 2)
            self.from_airport = type("A", (), {"code": "ICN", "name": "I"})()
            self.to_airport = type("A", (), {"code": "NGO", "name": "N"})()

    class _It:
        def __init__(self, h, price):
            self.flights, self.price, self.airlines = [_Seg(h)], price, ["Jeju Air"]
            self.type = "7C"

    S._time_hist.clear()
    window = (_dt.time(6, 0), _dt.time(13, 0))
    # 07시(창 안) · 15시·19시(창 밖) → 셋 다 집계되어야 한다
    S._pick_best([_It(7, 300_000), _It(15, 200_000), _It(19, 100_000)],
                 window, True, "2026-08-01", "ICN", "NGO")
    hours = S.time_histogram()[("ICN", "NGO")]
    assert hours == {7: 1, 15: 1, 19: 1}, hours

    # 창 안 편만 채택돼야 한다 (더 싼 15시·19시를 고르면 안 됨)
    best = S._pick_best([_It(7, 300_000), _It(15, 200_000)], window, True,
                        "2026-08-01", "ICN", "NGO")
    assert best is not None and best.price == 300_000, best
    print("OK 시간 분포: 탈락편 포함 집계 · 채택은 창 안에서만")


def test_off_window_mark_is_short():
    """선호 시간 밖 표시는 시각 옆 ⚠ 한 글자로 (v1.35).

    v2.52: ⚠는 저장된 플래그가 아니라 **지금 설정의 선호 창**으로 판정한다.
    창을 바꾼 뒤 다음 실전 실행까지 옛 ⚠가 digest·고정판에 남았기 때문.
    """
    import re as _re
    from app import notify as N
    cfg = load()

    def mk(key, out_t, ret_t, flag=False):
        r = [x for x in cfg.routes if x.key == key][0]
        return engine.Combo(route=r, dep=dt.date(2026, 9, 12), nights=3, price=900_000,
                            out_leg={"price": 1, "airline": "대한항공", "dep_time": out_t,
                                     "carrier": "KE", "off_window": flag},
                            ret_leg={"price": 1, "airline": "대한항공", "dep_time": ret_t,
                                     "carrier": "KE", "off_window": flag})

    def body(c):
        a = engine.Alert(kind="baseline", combo=c, baseline=950_000, prev_min=None)
        return _re.sub(r"<[^>]+>", "", format_alerts(cfg, [a])[0])

    # 일반 노선에서 창 밖 시각 → 그쪽에만 ⚠ (시각 앞, v2.44). 플래그는 없어도 된다
    m = body(mk("ICN-KIX", "16:20", "18:55"))
    assert "⚠16:20/18:55" in m, m
    assert "선호 시간대 밖입니다" not in m
    # 가고시마 16:20·삿포로 16:20은 각자의 선호 창 안 → 저장된 ⚠ 플래그가 남아 있어도 안 붙는다
    m = body(mk("ICN-MYJ", "07:00", "15:50", flag=True))      # v2.63 가고시마 → 마쓰야마
    assert "07:00/15:50" in m and "⚠" not in m, m
    c = mk("ICN-CTS", "07:10", "16:20", flag=True)
    m = body(c)
    assert "07:10/16:20" in m and "⚠" not in m, m
    # 세 화면이 같은 판정을 쓴다
    for txt in (N.format_board(cfg, [c], "x") + N.format_digest(cfg, [c], "")):
        assert "⚠" not in txt, txt[:200]
    # 교차 조합은 **오는 편 노선**의 창으로 판정한다 (v2.53). 돈므앙으로 가고
    # 수완나품에서 오면 오는 편 창은 방콕(11~16시)이지 돈므앙(전역 18시~)이 아니다.
    dmk = [x for x in cfg.routes if x.key == "ICN-DMK"][0]
    bkk = [x for x in cfg.routes if x.key == "ICN-BKK"][0]
    x = engine.Combo(route=dmk, dep=dt.date(2026, 10, 23), nights=3, price=1_000_000,
                     out_leg={"price": 1, "airline": "Thai AirAsia", "dep_time": "12:05", "carrier": "FD"},
                     ret_leg={"price": 1, "airline": "Asiana Airlines", "dep_time": "12:25", "carrier": "OZ"},
                     ret_route=bkk, city=engine._seoul_group(cfg, dmk))
    m = body(x)
    assert "12:05/12:25" in m and "⚠" not in m, m
    # 항공사 별명은 6자 이내 (v2.53) — `타이에어아시아/아시아나`가 줄을 넘겼다
    assert "에어아시아/아시아나" in m, m
    for name in list(N._AIRLINE_BY_CODE.values()) + list(N._AIRLINE_BY_NAME.values()):
        assert len(name) <= N.AIRLINE_MAX_LEN, name
    # 실데이터에서 걸렸던 것(v2.54): 선푸꾸옥(9G)·에티오피아(ET). 미등록은 일반어만 떼고 남긴다
    assert N._ko_air("Sun PhuQuoc Airways", "9G") == "선푸꾸옥"
    assert N._ko_air("Ethiopian", "ET") == "에티오피아"
    assert N._ko_air("Some New Airways", "ZZ") == "Some New"
    print("OK 선호시간 밖 표시: 설정 창으로 판정 · 옛 플래그 무시 · 세 화면 동일")


def test_time_hist_persisted():
    """시간 분포가 실행마다 누적 저장되는지 (v1.36).

    이 값은 원래 로그에만 있어 옮겨 보기가 번번이 실패했다.
    data/time_hist.json 에 쌓아두면 저장소에서 바로 확인할 수 있다.
    """
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta, st.time_hist = {}, {}, {}, {}, {}

    st.merge_time_hist({("ICN", "KOJ"): {8: 1, 16: 13}})
    st.merge_time_hist({("ICN", "KOJ"): {16: 5}, ("GMP", "CJU"): {6: 4}})

    koj = st.time_hist["ICN-KOJ"]
    assert koj == {"8": 1, "16": 18}, koj          # 실행 간 누적
    assert st.time_hist["GMP-CJU"] == {"6": 4}
    assert st.time_hist["_runs"] == 2, st.time_hist
    assert "_updated" in st.time_hist
    print("OK 시간 분포 저장: 실행 간 누적 · 노선별 분리")


def test_cross_airport_combos():
    """인천/김포 교차 조합이 만들어지고, 어느 공항인지 반드시 표시되는지 (v1.41).

    실측 근거: `김포→나고야 / 나고야→인천`이 같은 공항 왕복보다 1인 최대
    184,600원 쌌다. 김포발 피치가 싼데 나고야→김포는 18시 이후 편이 없어
    같은 공항끼리만 묶으면 그 가는 편이 버려지기 때문. 추가 검색은 0건이다.
    """
    cfg = load()
    # 특정 노선을 박아두면 노선 구성이 바뀔 때 테스트가 깨진다.
    # 같은 도시에 서울발 노선이 둘 이상인 곳을 찾아 쓴다.
    groups: dict = {}
    for r in cfg.routes:
        groups.setdefault(engine._seoul_group(cfg, r), []).append(r)
    pair = next((v for v in groups.values() if len(v) >= 2), None)
    assert pair, "교차 가능한 도시가 없다 (노선 구성 확인 필요)"
    gmp, icn = pair[0], pair[1]

    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta, st.time_hist = {}, {}, {}, {}, {}
    today = dt.date(2026, 8, 1)
    dep, ret = dt.date(2026, 9, 10), dt.date(2026, 9, 13)
    now = dt.datetime.now(dt.timezone.utc)
    # 김포 출발은 싸고, 김포로 돌아오는 편은 없음 → 인천 귀국만 가능
    st.record_leg(State.leg_key(gmp.key, "out", dep.isoformat()),
                  price=200_000, airline="Jin Air", dep_time="11:20",
                  carrier="LJ", now=now)
    st.record_leg(State.leg_key(icn.key, "out", dep.isoformat()),
                  price=400_000, airline="Jin Air", dep_time="07:30",
                  carrier="LJ", now=now)
    st.record_leg(State.leg_key(icn.key, "ret", ret.isoformat()),
                  price=300_000, airline="Jeju Air", dep_time="19:00",
                  carrier="7C", now=now)

    combos = engine.build_combos(cfg, st, today)
    pairs = {(c.route.key, c.back.key): c for c in combos
             if c.dep == dep and c.nights == 3}
    assert (gmp.key, icn.key) in pairs, "교차 조합이 안 만들어졌다"
    assert (icn.key, icn.key) in pairs, "같은 공항 조합도 있어야 한다"

    cross = pairs[(gmp.key, icn.key)]
    same = pairs[(icn.key, icn.key)]
    assert cross.is_cross and not same.is_cross
    assert cross.price == 500_000 < same.price == 700_000, (cross.price, same.price)
    # 중복 억제용 key는 달라야 하지만, **기준가 단위는 같아야 한다**
    # (v2.07: 같은 도시·같은 달이면 하나의 잣대로 비교한다)
    assert cross.key != same.key, "중복 억제 키가 겹치면 안 된다"
    assert cross.unit == same.unit, "같은 도시·달인데 기준가 단위가 갈렸다"

    # 메시지에 공항이 반드시 드러나야 한다 (엉뚱한 공항으로 가면 비행기를 놓친다)
    a = engine.Alert(kind="baseline", combo=cross, baseline=600_000, prev_min=None)
    msg = format_alerts(cfg, [a], combos)[0]
    from app.notify import _ko
    assert f"{_ko(gmp.origin)} 출발" in msg and f"{_ko(icn.origin)} 귀국" in msg, msg
    assert engine.city_label(cfg, gmp) in msg.splitlines()[0], msg.splitlines()[0]
    print("OK 교차 조합: 생성·키 분리·공항 명시")


def test_weak_alert_suppressed():
    """기준가와 사실상 같은 가격은 알리지 않는다 (v1.42).

    실측에서 알림 90건 중 55건이 기준가 대비 1% 미만이었다. 특가가 아닌데
    알림이 가면 진짜 특가가 묻힌다. 역대 최저 갱신은 이 조건과 무관하게 알린다.
    """
    cfg = load()
    assert cfg.min_below_baseline_pct > 0, "임계가 0이면 이 보호가 무력하다"
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta, st.time_hist = {}, {}, {}, {}, {}
    st.meta["first_run"] = "2026-07-01"          # 관측 기간 종료 상태
    st.meta["baseline_metric"] = engine._METRIC
    today = dt.date(2026, 8, 1)
    route = cfg.routes[0]

    def combo(price):
        return engine.Combo(route=route, dep=dt.date(2026, 9, 10), nights=3,
                            price=price,
                            out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
                            ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"})

    unit = combo(1_000_000).unit
    # 기준가는 최근 daily_min의 중앙값이므로, 여러 날치를 채워야 현실적이다.
    # 하루치만 두면 새 최저가가 곧바로 기준가가 돼 비교 자체가 성립하지 않는다.
    hist = {(today - dt.timedelta(days=i)).isoformat(): 1_000_000
            for i in range(1, 8)}

    def reset():
        st.baselines[unit] = {"daily_min": dict(hist), "baseline": 1_000_000,
                              "alltime_min": 900_000,
                              "alltime_min_at": "2026-07-01T00:00:00"}
        st.alerts_sent = {}

    reset()   # 기준가와 같은 값 → 알림 없음
    assert engine.process(cfg, st, [combo(1_000_000)], today) == []
    reset()   # 1% 낮음 → 임계(2%) 미달이라 알림 없음
    assert engine.process(cfg, st, [combo(990_000)], today) == []
    reset()   # 5% 낮음 → 알림
    al = engine.process(cfg, st, [combo(950_000)], today)
    assert len(al) == 1, al
    print("OK 약한 알림 차단: 기준가 대비 임계 미만은 발송하지 않음")


def test_header_matches_cheapest_shown():
    """제목의 'N원부터'가 메시지에 실린 것 중 최저가와 일치하는지 (v1.44).

    알림 항목만 보고 제목을 정하면, 더 싼 근처 날짜가 바로 아래 있는데도
    제목이 비싼 값을 말한다. 실측 나고야에서 제목 368,688원 / 본문 282,139원.
    """
    import re as _re
    cfg = load()
    r = cfg.routes[0]

    def mk(day, price, nights=3):
        return engine.Combo(
            route=r, dep=dt.date(2026, 9, day), nights=nights, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "제주항공",
                     "carrier": "7C"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "제주항공",
                     "carrier": "7C"})

    alert_combo = mk(10, 800_000)
    a = engine.Alert(kind="baseline", combo=alert_combo, baseline=900_000,
                     prev_min=None)
    cheaper = mk(14, 600_000)          # 알림은 아니지만 더 싸다
    msg = format_alerts(cfg, [a], [alert_combo, cheaper])[0]

    head = msg.splitlines()[0]
    shown = [int(x.replace(",", "")) for x in
             _re.findall(r"([\d,]+)원", _re.sub(r"</?b>", "", msg))]
    assert f"{300_000:,}원</b>/인" in head, head   # 600,000 / 2명
    assert min(shown) == 300_000, (head, shown)

    # 같은 날 같은 값이면 박 수가 긴 쪽만 (3박·4박 중복 제거)
    dup3, dup4 = mk(16, 620_000, 3), mk(16, 620_000, 4)
    msg2 = format_alerts(cfg, [a], [alert_combo, dup3, dup4])[0]
    assert msg2.count("9/16") == 1, msg2
    assert "4박" in [l for l in msg2.splitlines() if "9/16" in l][0], msg2
    # 제목 금액은 본문 최저와 같아야 한다 (근처 날짜가 더 쌀 수 있다)
    print("OK 제목 금액: 실제 최저와 일치 · 같은 날 같은 값은 긴 박 수만")


def test_digest():
    """조용한 날 볼 수 있는 도시별 최저가 요약 (v1.45).

    한 번 알린 조합은 더 싸지기 전엔 다시 알리지 않으므로, 알림이 없는 날에
    현재 시세를 확인할 창구가 필요하다.
    """
    from app.notify import format_digest
    cfg = load()
    r1, r2 = cfg.routes[0], cfg.routes[1]

    def mk(route, day, price):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, day), nights=3, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "제주항공",
                     "carrier": "7C"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "제주항공",
                     "carrier": "7C"})

    combos = [mk(r1, 10, 900_000), mk(r1, 12, 700_000), mk(r2, 11, 500_000)]
    msgs = format_digest(cfg, combos, "테스트", dt.date(2026, 8, 1))
    msg = "\n".join(msgs)

    # 도시가 제목, 그 밑에 날짜 여러 줄. 싼 도시부터.
    assert msg.count("</b>") >= 2, msg   # 도시 헤더 둘
    i2 = msg.index(engine.city_label(cfg, r2))
    i1 = msg.index(engine.city_label(cfg, r1))
    assert i2 < i1, "더 싼 도시가 먼저 와야 한다"
    assert "250,000" in msg and "350,000" in msg, msg
    assert "450,000" in msg, "도시 안에서는 여러 날짜를 보여준다"
    # 편도가 싼 조합은 날짜 두 개가 각각 링크 → 항목당 1~2개
    assert msg.count("<a href=") >= 3, "날짜마다 링크"

    # 도시별 표시 개수는 설정을 따른다
    many = [mk(r1, d, 900_000 - d * 1000) for d in range(1, 9)]
    msg3 = "\n".join(format_digest(cfg, many, "", dt.date(2026, 8, 1)))
    assert msg3.count("<a href=") >= cfg.digest_top_n, msg3

    # 텔레그램 4096자 제한을 넘으면 나눠 보낸다 (실측 8도시×3날짜 = 6,400자)
    from app.notify import TELEGRAM_LIMIT
    big = [mk(r, d, 500_000 + i * 1000)
           for i, r in enumerate(cfg.routes) for d in range(1, 6)]
    parts = format_digest(cfg, big, "긴 경우", dt.date(2026, 8, 1))
    assert len(parts) > 1, "안 나뉘었다"
    for pmsg in parts:
        assert len(pmsg) < TELEGRAM_LIMIT, len(pmsg)
    # 도시가 통째로 한 통 안에 있어야 한다 (블록이 쪼개지면 안 됨)
    joined = "\n".join(parts)
    for r in cfg.routes:
        assert engine.city_label(cfg, r) in joined

    # 콤보가 없어도 죽지 않는다
    empty = format_digest(cfg, [], "", dt.date(2026, 8, 1))
    assert len(empty) == 1 and "아직 비교할 조합이 없습니다" in empty[0]
    print(f"OK 다이제스트: 도시 제목 + 날짜 {cfg.digest_top_n}개·싼 순·링크·빈 데이터 방어")


def test_live_board():
    """고정판은 반드시 한 통에 들어가야 한다 (v1.47).

    수정(editMessageText)으로 갱신하는 구조라 여러 통으로 나눌 수 없다.
    노선이 늘어도 4096자를 넘지 않는지 지킨다.
    """
    from app.notify import format_board, TELEGRAM_LIMIT
    cfg = load()

    def mk(route, day, price):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, day), nights=3, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "제주항공",
                     "carrier": "7C"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "제주항공",
                     "carrier": "7C"})

    # 전 노선 × 넉넉한 날짜로 최악을 가정해도 한 통에 들어가야 한다
    big = [mk(r, d, 300_000 + i * 7000 + d * 100)
           for i, r in enumerate(cfg.routes) for d in range(1, 15)]
    parts = format_board(cfg, big, "07/26 14:07", dt.date(2026, 8, 1))
    from app import notify as N
    n_city = len({engine._seoul_group(cfg, r) for r in cfg.routes})
    assert len(parts) == -(-n_city // N.BOARD_CITIES), (len(parts), n_city)    # 도시 2개씩 (v2.77)
    for pm in parts:
        assert N.visible_len(pm) < TELEGRAM_LIMIT and len(pm) < 10_000, (N.visible_len(pm), len(pm))
    # 가격이 달라져도 통 수는 그대로 → 지우고 다시 보내는 일이 없다
    few = format_board(cfg, [c for c in big if c.dep.day < 3], "07/26 14:07", dt.date(2026, 8, 1))
    assert len(few) == len(parts)
    # 거절되면 돌아갈 예전 묶음: 원문까지 4096자 안
    for pm in format_board(cfg, big, "07/26 14:07", dt.date(2026, 8, 1), narrow=True):
        assert len(pm) < TELEGRAM_LIMIT
    assert N.visible_len('<a href="https://x.y/zzz">가나</a> &amp; <b>1</b>') == 6
    from types import SimpleNamespace as NS
    keep = N.requests.post
    try:
        N.requests.post = lambda *a, **k: NS(status_code=400, text='{"description":"Bad Request: ENTITIES_TOO_LONG"}')
        N.REJECTED_LONG.clear()
        N._post("t", "sendMessage", {"text": "가" * 5000})
        assert N.REJECTED_LONG == ["sendMessage"]
        N._post("t", "sendMessage", {"text": "짧음"})
        assert len(N.REJECTED_LONG) == 1
    finally:
        N.requests.post = keep
        N.REJECTED_LONG.clear()
    board = "\n".join(parts)

    # v1.98: **모든 날짜에 링크**. 그래서 여러 통으로 나눈다.
    cities = {engine._seoul_group(cfg, r) for r in cfg.routes}
    assert board.count("<a href=") >= len(cities) * cfg.board_top_n
    assert "📌" in board.splitlines()[0]

    # 자동 맞춤: 여유가 있으면 많이, 없으면 줄인다 (v1.48)
    small = [mk(r, d, 300_000 + d * 100) for r in cfg.routes[:2] for d in range(1, 15)]
    b_small = "\n".join(format_board(cfg, small, "07/26 14:07", dt.date(2026, 8, 1)))

    # 빈 데이터에도 죽지 않는다
    assert "아직" in format_board(cfg, [], "07/26 14:07", dt.date(2026, 8, 1))[0]
    print(f"OK 고정판: {len(parts)}통 · 모든 날짜 링크 · 도시당 {cfg.board_top_n}개")


def test_board_ids_compact():
    """고정판 상태는 해시만 남긴다 (v1.49).

    전문을 meta.json에 넣으면 실행마다 4KB가 커밋에 쌓인다. 실제로 그렇게
    돌고 있었고, 수정 성공 시 그 값을 갱신하지도 않아 비교가 무용지물이었다.
    """
    import os
    from app import notify as N

    calls = []

    seq = [112]
    pinned = []
    fail_delete = [False]
    edited = []
    unpinned = []

    def fake_post(token, method, payload):
        calls.append(method)
        if method == "pinChatMessage":
            pinned.append(payload["message_id"])
            return {"ok": True}
        if method == "unpinChatMessage":
            unpinned.append(payload["message_id"])
            return {"ok": True}
        if method == "deleteMessage" and fail_delete[0]:
            return None                    # 48시간 지난 메시지: 텔레그램이 거부
        if method == "editMessageText":
            edited.append(payload["text"])
            return {"ok": True}
        if method != "sendMessage":
            return {"ok": True}
        seq[0] += 1
        return {"message_id": seq[0]}

    old_post, old_env = N._post, dict(os.environ)
    os.environ["TELEGRAM_BOT_TOKEN"] = "t"
    os.environ["TELEGRAM_CHAT_ID"] = "999"
    N._post = fake_post
    try:
        # 최초 생성도 '새로 보낸' 경우다 → 첫 통을 고정한다
        ids = N.upsert_board("첫 내용", {})
        assert ids["999"] == [113], ids
        assert calls == ["sendMessage", "pinChatMessage"] and pinned == [113], \
            (calls, pinned)
        calls.clear(); pinned.clear()

        # 내용 동일 → 호출 없음
        ids = N.upsert_board("첫 내용", ids)
        assert calls == [], calls

        calls.clear()                      # 내용 변경 → 수정
        ids = N.upsert_board("바뀐 내용", ids)
        assert calls == ["editMessageText"], calls

        # 통 수가 바뀌면 **전부 지우고 다시 보낸다** (v2.29).
        # 새 통만 덧붙이면 1/3은 위쪽에, 나머지는 한참 아래에 떨어져
        # 고정판이 대화방에서 흩어진다. 남는 통은 옛 내용 그대로 남는다.
        calls.clear()
        ids = N.upsert_board(["바뀐 내용", "둘째 통"], ids)
        assert calls == ["deleteMessage", "sendMessage", "sendMessage",
                         "unpinChatMessage", "pinChatMessage", "pinChatMessage"], calls
        assert ids["999"] == [114, 115], ids          # 연달아 발송돼 붙어 있다
        # 모든 통을 고정하되 **거꾸로** — 📌를 누르면 1/2 → 2/2 순서가 되게 (v2.46)
        assert pinned == [115, 114], "새로 보냈으면 모든 통을 마지막부터 고정해야 한다"
        assert unpinned == [113], "옛 통은 하나씩 고정 해제"

        calls.clear(); pinned.clear()      # 내용만 바뀌면 고정은 건드리지 않는다
        ids = N.upsert_board(["다시 바뀐 내용", "둘째 통"], ids)
        assert "pinChatMessage" not in calls and pinned == [], calls

        calls.clear()                      # 줄어들 때도 남는 통을 지운다
        ids = N.upsert_board("한 통으로", ids)
        assert calls.count("deleteMessage") == 2 and len(ids["999"]) == 1, (calls, ids)

        # 48시간 지난 통은 삭제가 거부된다 → 옛 시세가 남지 않게 안내문으로 수정 (v2.45)
        calls.clear()
        fail_delete[0] = True
        ids = N.upsert_board(["한 통", "두 통"], ids)
        i = calls.index("deleteMessage")
        assert calls[i + 1] == "editMessageText", calls
        assert edited[-1] == "(옛 고정판 — 새 고정판은 상단 📌를 누르세요)", edited
        assert len(ids["999"]) == 2 and pinned[-1] == ids["999"][0]   # 1통이 마지막 고정
        fail_delete[0] = False

        # 전문은 저장하지 않는다 (해시만)
        assert not any(str(k).endswith(":text") for k in ids), ids
        assert all(len(str(v)) < 60 for v in ids.values()), ids
        # 예전 형식(:text)이 남아 있어도 정리된다
        ids2 = N.upsert_board("또 바뀜", {**ids, "999:text": "x" * 4000})
        assert not any(str(k).endswith(":text") for k in ids2)
    finally:
        N._post = old_post
        os.environ.clear()
        os.environ.update(old_env)
    print("OK 고정판 상태: 해시만 저장 · 동일 내용 생략 · 재발송 시 자동 고정")


def test_exclude_airlines():
    """제외 항공사는 수집·조합 양쪽에서 빠져야 한다 (v1.50).

    수집에서만 막으면 이미 저장된 다리가 leg_freshness_days 동안 남아
    설정을 바꿔도 며칠간 계속 노출된다. 그래서 조합 단계에서도 거른다.
    """
    from app import search as S
    cfg = load()
    assert "MM" in cfg.exclude_airlines, cfg.exclude_airlines

    S.set_excluded_airlines(cfg.exclude_airlines)
    try:
        assert S.is_excluded("MM", "Peach Aviation")
        assert S.is_excluded("", "Peach")          # 코드 없어도 이름으로
        assert not S.is_excluded("7C", "Jeju Air")
        assert not S.is_excluded("TW", "Trinity Airways")
    finally:
        S.set_excluded_airlines([])

    # 저장된 다리도 조합에서 빠진다
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta, st.time_hist = {}, {}, {}, {}, {}
    route = cfg.routes[0]
    dep, ret = dt.date(2026, 9, 10), dt.date(2026, 9, 13)
    now = dt.datetime.now(dt.timezone.utc)
    st.record_leg(State.leg_key(route.key, "out", dep.isoformat()),
                  price=100_000, airline="Peach", dep_time="07:30",
                  carrier="MM", now=now)
    st.record_leg(State.leg_key(route.key, "ret", ret.isoformat()),
                  price=100_000, airline="Jeju Air", dep_time="19:00",
                  carrier="7C", now=now)
    assert engine.build_combos(cfg, st, dt.date(2026, 8, 1)) == [], "제외 항공사가 조합에 남았다"

    # 제외 항공사가 아니면 정상 생성
    st.record_leg(State.leg_key(route.key, "out", dep.isoformat()),
                  price=100_000, airline="Jin Air", dep_time="07:30",
                  carrier="LJ", now=now)
    assert engine.build_combos(cfg, st, dt.date(2026, 8, 1)), "정상 조합까지 막혔다"
    print("OK 제외 항공사: 수집·조합 양쪽에서 차단, 코드·이름 모두 인식")


def test_poll_commands():
    """텔레그램 명령은 허용된 방에서 온 것만, offset은 전진해야 한다 (v1.52)."""
    import os
    from app import notify as N

    payload = {"result": [
        {"update_id": 10, "message": {"chat": {"id": 999}, "text": "/digest"}},
        {"update_id": 11, "message": {"chat": {"id": 999}, "text": "안녕"}},
        {"update_id": 12, "message": {"chat": {"id": 555}, "text": "/digest"}},
        {"update_id": 13, "message": {"chat": {"id": 999}, "text": "/Help@mybot"}},
    ]}

    class _R:
        status_code = 200

        @staticmethod
        def json():
            return payload

    old_get, old_env = N.requests.get, dict(os.environ)
    os.environ["TELEGRAM_BOT_TOKEN"] = "t"
    os.environ["TELEGRAM_CHAT_ID"] = "999"
    N.requests.get = lambda *a, **k: _R()
    try:
        cmds, nxt = N.poll_commands(0)
        assert nxt == 14, nxt                       # 마지막 update_id + 1
        assert cmds == [("999", "digest", ""), ("999", "help", "")], cmds
        # 남의 방(555)에서 온 명령은 무시 — 아무나 조회를 돌리게 두면 안 된다
        assert all(c == "999" for c, _, _ in cmds)

    finally:
        N.requests.get = old_get
        os.environ.clear()
        os.environ.update(old_env)

    # 월 인자 해석
    assert N.parse_month("8월", "") == 8
    assert N.parse_month("digest", "8") == 8
    assert N.parse_month("digest", "8월") == 8
    assert N.parse_month("digest", "") is None
    assert N.parse_month("13", "") is None      # 없는 달은 무시
    print("OK 텔레그램 명령: 허용 방만 · @봇이름 처리 · offset 전진 · 월 인자")


def test_month_filter():
    """월 요약은 그 달 출발만, 한 통에 (v1.53)."""
    from app.notify import format_board, format_digest, TELEGRAM_LIMIT
    cfg = load()
    r = cfg.routes[0]

    def mk(month, day, price):
        return engine.Combo(
            route=r, dep=dt.date(2026, month, day), nights=3, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "제주항공",
                     "carrier": "7C"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "제주항공",
                     "carrier": "7C"})

    combos = [mk(8, 12, 500_000), mk(9, 12, 400_000), mk(10, 12, 300_000)]
    b8 = "\n".join(format_board(cfg, combos, "07/26 15:40", dt.date(2026, 8, 1), month=8))
    assert "8월 출발" in b8 and "8/12" in b8, b8
    assert "9/12" not in b8 and "10/12" not in b8, b8
    pass

    # 해당 월 조합이 없으면 그렇게 알려준다
    b12 = format_board(cfg, combos, "07/26 15:40", dt.date(2026, 8, 1), month=12)[0]
    assert "12월 출발 조합이 아직 없습니다" in b12, b12
    d12 = format_digest(cfg, combos, "", dt.date(2026, 8, 1), month=12)
    assert len(d12) == 1 and "12월 출발 조합이 아직 없습니다" in d12[0]
    print("OK 월 요약: 해당 월만 · 한 통 · 없으면 안내")


def test_run_mode_parsing():
    """깃허브 dry_run 입력과 텔레그램 명령이 같은 규칙으로 해석되는지 (v1.55).

    텔레그램에만 월 지정을 붙이고 깃허브 입력을 안 맞춰서, 같은 기능인데
    한쪽에서만 되던 상태였다.
    """
    from app.notify import parse_month

    def interpret(raw: str):
        parts = raw.strip().lower().split()
        mode = parts[0] if parts else ""
        arg = parts[1] if len(parts) > 1 else ""
        month = parse_month(mode, arg)
        return {
            "dry": mode == "1",
            "preview": mode == "preview",
            "digest": mode == "digest",
            "month": month,
            "brief": bool(month) and mode != "digest",
        }

    assert interpret("") == {"dry": False, "preview": False, "digest": False,
                             "month": None, "brief": False}
    assert interpret("1")["dry"] is True
    assert interpret("preview")["preview"] is True
    assert interpret("digest") == {"dry": False, "preview": False, "digest": True,
                                   "month": None, "brief": False}
    assert interpret("digest 8")["digest"] and interpret("digest 8")["month"] == 8
    assert interpret("digest 8")["brief"] is False
    assert interpret("8")["brief"] and interpret("8")["month"] == 8
    assert interpret("8월")["brief"] and interpret("8월")["month"] == 8
    assert interpret("13")["month"] is None      # 없는 달은 실전으로 떨어진다
    # 보기 전용 모드는 검색도 저장도 하지 않아야 한다 (v1.56).
    # main.py에서 이 순서가 지켜지는지 소스로 확인한다 — 순서가 뒤집히면
    # 조회 한 번에 고정판이 덮어써지거나 수집분이 날아간다.
    src = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text()
    i_skip = src.index("보기 전용 모드 → 검색 건너뜀")
    i_search = src.index("검색 완료: %d 시도")
    i_brief = src.index("월 요약 전송")
    i_board = src.index("고정판 갱신 완료")
    # naver-run 모드가 자체 저장을 하므로 '마지막' 저장 지점을 본다
    i_save = src.rindex("state.save()")
    assert i_skip < i_search, "검색 건너뛰기가 검색보다 뒤에 있다"
    assert i_brief < i_board < i_save, "월 요약이 고정판·저장보다 뒤에 있다"
    print("OK 실행 모드 해석: 깃허브·텔레그램 동일 규칙 · 보기 전용은 검색·저장 없음")


def test_naver_parser():
    """네이버 결과행 파서 — 탐침으로 확보한 실물 문자열 기준 (v1.67).

    실적 조건이 붙은 가격은 버린다: 카드 이용실적을 채워야 살 수 있는 값이라
    대부분 실제로는 그 가격에 못 산다. 알림에 띄우면 "가서 보니 더 비싸다"가 된다.
    """
    import datetime as _dt
    from app import naver as NV

    # ── 국내선 (실물) ──
    dom = "파라타항공 | 06:00GMP | 07:15CJU | 01시간 15분 | 특가석편도 51,200원~"
    r = NV.parse_domestic(dom)
    assert r and r["airline"] == "파라타항공", r
    assert r["from"] == "GMP" and r["to"] == "CJU"
    assert r["dep"] == _dt.time(6, 0) and r["arr"] == _dt.time(7, 15)
    assert r["seat"] == "특가석" and r["price"] == 51_200

    # ── 국제선 (실물) ──
    intl = ("제주항공 | 07:10ICN | 09:05KIX | 직항, 01시간 55분 | 09:00KIX | "
            "11:00ICN | 직항, 02시간 00분 | 성인 | 왕복 | 192,300 | 원~")
    r = NV.parse_intl(intl)
    assert r and r["airline"] == "제주항공", r
    assert r["out_from"] == "ICN" and r["out_dep"] == _dt.time(7, 10)
    assert r["ret_from"] == "KIX" and r["ret_dep"] == _dt.time(9, 0)
    assert r["direct"] is True and r["price"] == 192_300

    # ── 실적 조건은 버린다 (실물 문구) ──
    cond = ("제주항공 | 07:10ICN | 09:05KIX | 직항, 01시간 55분 | 09:00KIX | "
            "11:00ICN | 직항, 02시간 00분 | 성인/하나카드(이용실적 충족시) | "
            "왕복 | 192,300 | 원~ | 로그인 후 특가확인")
    assert NV.has_spend_condition(cond)
    # v2.08: 조건부도 받되 표시를 남긴다. 끄면 예전처럼 버린다.
    NV.set_allow_card_condition(False)
    assert NV.parse_intl(cond) is None, "끈 상태인데 조건부가 통과됐다"
    NV.set_allow_card_condition(True)
    r = NV.parse_intl(cond)
    assert r and r["card_cond"] is True, "조건부 표시가 안 붙었다"
    # 카드로 결제만 하면 되는 건 조건이 아니다
    ok = cond.replace("(이용실적 충족시)", "")
    r2 = NV.parse_intl(ok)
    assert r2 and r2["card_cond"] is False, r2

    # ── 시간창·직항 필터 ──
    NV.set_allow_card_condition(False)
    rows = [
        intl,                                             # 07:10 출발 / 09:00 귀국
        intl.replace("07:10ICN", "15:20ICN").replace("192,300", "150,000"),
        cond.replace("192,300", "100,000"),               # 조건부 — 끈 상태이므로 제외
    ]
    best = NV.pick_best(rows, domestic=False,
                        out_window=(_dt.time(6, 0), _dt.time(13, 0)),
                        ret_window=(_dt.time(8, 0), _dt.time(23, 59)))
    assert best and best["price"] == 192_300, best   # 15:20편·조건부는 탈락

    # 국내선 시간창
    rows_d = [dom, dom.replace("06:00GMP", "15:00GMP").replace("51,200", "40,000")]
    bd = NV.pick_best(rows_d, domestic=True,
                      out_window=(_dt.time(6, 0), _dt.time(13, 0)))
    assert bd and bd["price"] == 51_200, bd
    NV.set_allow_card_condition(load().naver_card_condition)   # 설정값으로 복구
    print("OK 네이버 파서: 실물 파싱·카드조건 표시/제외 전환·시간창 필터")


def test_naver_leg_merge():
    """네이버 다리는 더 쌀 때만 쓰이고, 구글 값을 덮어쓰지 않는다 (v1.69)."""
    cfg = load()
    route = [r for r in cfg.routes if r.key == "GMP-CJU"][0]
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta = {}, {}, {}, {}
    st.time_hist, st.naver_legs = {}, {}
    today = dt.date(2026, 8, 1)
    dep, ret = dt.date(2026, 9, 10), dt.date(2026, 9, 13)
    now = dt.datetime.now(dt.timezone.utc)
    ok = engine.is_excluded_departure(cfg, dep)
    assert not ok, "테스트 날짜가 제외 요일이면 전제가 깨진다"

    st.record_leg(State.leg_key("GMP-CJU", "out", dep.isoformat()),
                  price=300_000, airline="구글편", dep_time="07:00",
                  carrier="7C", now=now)
    st.record_leg(State.leg_key("GMP-CJU", "ret", ret.isoformat()),
                  price=300_000, airline="구글편", dep_time="19:00",
                  carrier="7C", now=now)

    fresh_at = now.isoformat(timespec="seconds")

    # 네이버가 더 비싸면 무시
    st.naver_legs = {State.leg_key("GMP-CJU", "out", dep.isoformat()):
                     {"price": 400_000, "airline": "네이버편",
                      "dep_time": "07:30", "source": "naver", "at": fresh_at}}
    c = [x for x in engine.build_combos(cfg, st, today)
         if x.dep == dep and x.nights == 3][0]
    assert c.out_leg["airline"] == "구글편", c.out_leg

    # 네이버가 더 싸면 채택하고 출처를 남긴다
    st.naver_legs = {State.leg_key("GMP-CJU", "out", dep.isoformat()):
                     {"price": 200_000, "airline": "네이버편",
                      "dep_time": "07:30", "source": "naver", "at": fresh_at}}
    c = [x for x in engine.build_combos(cfg, st, today)
         if x.dep == dep and x.nights == 3][0]
    assert c.out_leg["airline"] == "네이버편" and c.out_leg["source"] == "naver"
    assert c.price == 200_000 + 300_000, c.price
    # 원본 구글 데이터는 그대로 남아 있어야 한다
    g = st.legs[State.leg_key("GMP-CJU", "out", dep.isoformat())]
    assert g["price"] == 300_000 and "source" not in g, g

    # 오래된 네이버 값은 쓰지 않는다 (v1.91).
    # 구글 leg는 만료되는데 네이버만 영원히 살아 있으면, 수집이 며칠 실패했을 때
    # 사라진 가격으로 알림이 나간다.
    old = (now - dt.timedelta(days=cfg.naver_freshness_days + 1)
           ).isoformat(timespec="seconds")
    st.naver_legs = {State.leg_key("GMP-CJU", "out", dep.isoformat()):
                     {"price": 100_000, "airline": "묵은네이버",
                      "dep_time": "07:30", "source": "naver", "at": old}}
    c = [x for x in engine.build_combos(cfg, st, today)
         if x.dep == dep and x.nights == 3][0]
    assert c.out_leg["airline"] == "구글편", "만료된 네이버 값이 쓰였다"
    # 수집 시각이 아예 없는 값도 신뢰하지 않는다
    st.naver_legs[State.leg_key("GMP-CJU", "out", dep.isoformat())].pop("at")
    c = [x for x in engine.build_combos(cfg, st, today)
         if x.dep == dep and x.nights == 3][0]
    assert c.out_leg["airline"] == "구글편", "시각 없는 네이버 값이 쓰였다"

    # 지난 날짜는 네이버 쪽도 정리된다
    st.naver_legs["GMP-CJU|out|2026-01-01"] = {"price": 1, "at": fresh_at}
    st.prune_past_legs(today)
    assert "GMP-CJU|out|2026-01-01" not in st.naver_legs, "과거 네이버 데이터가 남았다"
    print("OK 네이버 병합: 더 쌀 때만 채택 · 만료·과거 정리 · 구글 원본 보존")


def test_naver_schedule():
    """네이버 수집이 하루 여러 번 자동으로 이어받는지 (v1.74).

    '하루 1회'로 두었더니 145건을 한 번에 못 채워 뒷부분이 영영 밀렸고,
    수동 트리거를 매번 입력해야 해 실제로는 거의 안 돌았다.
    """
    from app.naver_collect import due_now
    cfg = load()
    today = dt.date(2026, 7, 26)
    n = cfg.naver_runs_per_day
    assert n >= 2, "1회면 한 바퀴를 못 채운다"

    # 시작 시각 전에는 쉰다
    assert not due_now({}, today, cfg.naver_hour - 1, cfg.naver_hour, n)
    # 오늘 첫 실행은 항상 수집
    assert due_now({}, today, cfg.naver_hour, cfg.naver_hour, n)
    # 한도 안이면 계속 이어받는다
    assert due_now({"naver_day": today.isoformat(), "naver_runs": n - 1},
                   today, 12, cfg.naver_hour, n)
    # 한도를 채우면 멈춘다
    assert not due_now({"naver_day": today.isoformat(), "naver_runs": n},
                       today, 12, cfg.naver_hour, n)
    # 날짜가 바뀌면 초기화
    assert due_now({"naver_day": "2026-07-25", "naver_runs": n},
                   today, 12, cfg.naver_hour, n)
    print(f"OK 네이버 일정: 하루 {n}회까지 자동 이어받기 · 날짜 바뀌면 초기화")


def test_naver_job_order():
    """네이버 수집은 **못 모은 것부터** 돈다 (v1.77).

    순번 커서를 쓰던 방식은 앞쪽(가는 편 53건)만 반복하고 뒤쪽(오는 편 92건)은
    예산이 모자라 영영 못 채웠다. 실제로 오는 편이 92건 중 1건이었다.
    """
    import datetime as _dt

    def order(jobs, known):
        js = list(jobs)
        js.sort(key=lambda j: known.get(
            f"{j[3]}|{j[2]}|{j[4].isoformat()}", {}).get("at", ""))
        return [f"{j[2]}:{j[4].day}" for j in js]

    d = _dt.date(2026, 9, 1)
    jobs = [("GMP", "CJU", "out", "GMP-CJU", d),
            ("GMP", "CJU", "out", "GMP-CJU", d + _dt.timedelta(1)),
            ("CJU", "GMP", "ret", "GMP-CJU", d),
            ("CJU", "GMP", "ret", "GMP-CJU", d + _dt.timedelta(1))]
    known = {
        f"GMP-CJU|out|{d.isoformat()}": {"at": "2026-07-26T10:00:00"},
        f"GMP-CJU|out|{(d + _dt.timedelta(1)).isoformat()}": {"at": "2026-07-26T09:00:00"},
    }
    got = order(jobs, known)
    # 못 모은 오는 편 둘이 먼저, 그다음 오래된 out(09시)부터
    assert got[:2] == ["ret:1", "ret:2"], got
    assert got[2] == "out:2" and got[3] == "out:1", got
    print("OK 네이버 순서: 미수집 우선 · 그다음 오래된 것부터")


def test_call_signatures():
    """main.py가 넘기는 인자를 함수가 실제로 받는지 (v1.89).

    2026-07-27 CI가 12초 만에 죽었다:
      · `collect() got an unexpected keyword argument 'delay'` — 시그니처 수정이
        한쪽에만 반영됐다
      · `UnboundLocalError: msg` — 변수 정의보다 앞에 코드를 넣었다
    둘 다 문법은 통과하므로 ast.parse로는 못 잡는다. 호출부와 정의를 대조한다.
    """
    import ast as _ast
    import inspect
    from app import naver_collect as NVC

    src = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text()
    tree = _ast.parse(src)

    # main.py 안의 NVC.collect(...) 호출에서 쓰는 키워드를 모은다
    used = set()
    from app import naver_intl as NVI
    for node in _ast.walk(tree):         # 국제선 수집기(NVI.collect)도 같은 방식으로 (v2.79)
        if (isinstance(node, _ast.Call) and getattr(node.func, "attr", "") == "collect"
                and getattr(getattr(node.func, "value", None), "id", "") == "NVI"):
            bad = {k.arg for k in node.keywords if k.arg} - set(inspect.signature(NVI.collect).parameters)
            assert not bad, f"NVI.collect가 안 받는 인자: {bad}"
    for node in _ast.walk(tree):
        if getattr(getattr(getattr(node, "func", None), "value", None), "id", "") == "NVI":
            continue
        if not isinstance(node, _ast.Call):
            continue
        f = node.func
        name = getattr(f, "attr", None) or getattr(f, "id", None)
        if name != "collect":
            continue
        used |= {kw.arg for kw in node.keywords if kw.arg}
    assert used, "main.py에서 collect 호출을 찾지 못했다 (테스트 전제 붕괴)"

    have = set(inspect.signature(NVC.collect).parameters)
    missing = used - have
    assert not missing, f"collect가 안 받는 인자를 넘기고 있다: {sorted(missing)}"

    # 반환값 개수도 맞아야 한다 (tuple 언패킹 실패는 런타임에야 터진다)
    for node in _ast.walk(tree):
        if (isinstance(node, _ast.Assign) and isinstance(node.value, _ast.Call)
                and getattr(node.value.func, "attr", "") == "collect"
                and isinstance(node.targets[0], _ast.Tuple)):
            n = len(node.targets[0].elts)
            doc = inspect.getsource(NVC.collect)
            assert "-> tuple[dict, int, int, dict]" in doc and n == 4, (
                f"collect 반환값 {n}개로 받는데 정의와 다르다")
    print(f"OK 호출 시그니처: collect 인자 {len(used)}개·반환 4개 일치")


def test_baseline_unstick():
    """도달 불가능해진 기준가는 다시 올라간다 (v1.92).

    네이버가 만든 낮은 값에 기준가가 박힌 뒤 수집이 끊기면, 그 노선·월은
    영영 알림이 안 나간다. 최근 창 전체가 기준가를 못 건드렸으면 풀어준다.
    """
    cfg = load()
    n = cfg.baseline_unstick_days
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta = {}, {}, {}, {}
    st.time_hist, st.naver_legs = {}, {}
    st.meta["first_run"] = "2026-07-01"
    st.meta["baseline_metric"] = engine._METRIC   # 지표 초기화 방지
    today = dt.date(2026, 8, 20)
    route = cfg.routes[0]

    def combo(price, day=10):
        return engine.Combo(route=route, dep=dt.date(2026, 9, day), nights=3,
                            price=price,
                            out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
                            ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"})

    unit = combo(1).unit
    # 기준가는 250,000인데 최근 N일 내내 300,000대만 나왔다
    hist = {(today - dt.timedelta(days=i)).isoformat(): 300_000 + i * 100
            for i in range(1, n + 1)}
    st.baselines[unit] = {"daily_min": dict(hist), "baseline": 250_000,
                          "alltime_min": 250_000,
                          "alltime_min_at": "2026-07-01T00:00:00"}
    engine.process(cfg, st, [combo(305_000)], today)
    b = st.baselines[unit]
    assert b["baseline"] > 250_000, f"갇힌 기준가가 안 풀렸다: {b['baseline']}"
    assert "unstuck_at" in b

    # 창 안에서 한 번이라도 닿았으면 올리지 않는다
    st.baselines[unit] = {"daily_min": {**hist,
                                        today.isoformat(): 240_000},
                          "baseline": 250_000, "alltime_min": 240_000,
                          "alltime_min_at": "2026-07-01T00:00:00"}
    engine.process(cfg, st, [combo(260_000)], today)
    assert st.baselines[unit]["baseline"] <= 250_000, "닿았는데도 올렸다"
    print(f"OK 기준가 잠금 해제: 최근 {n}일 미달성 시 상향 · 닿으면 유지")


def test_mixed_source_links():
    """**날짜 = 그 편을 사는 곳으로 가는 링크** (v2.27).

    예전엔 날짜를 늘 구글로 보내고 값이 네이버에서 왔으면 줄 끝에
    `네이버(가는편)` 꼬리표를 달았다 — 눌러도 그 가격이 없는 링크였다.
    이제 링크 자체가 예약처를 가리키고, 꼬리표는 "구글이 아닌 곳에서
    사야 한다"는 사실만 말한다. 실측 조합 796개 중 52개가 혼합이다.
    """
    from app.notify import entry_lines, _buy_note
    cfg = load()
    route = [r for r in cfg.routes if r.key == "GMP-CJU"][0]

    def mk(src_out, src_ret):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, 10), nights=3, price=200_000,
            out_leg={"price": 100_000, "dep_time": "06:00", "airline": "A",
                     "carrier": "7C", **({"source": src_out} if src_out else {})},
            ret_leg={"price": 100_000, "dep_time": "21:00", "airline": "B",
                     "carrier": "LJ", **({"source": src_ret} if src_ret else {})})

    # 둘 다 네이버 → 날짜 범위 하나가 네이버로
    c = mk("naver", "naver")
    head, body = entry_lines(cfg, c)
    assert head.count("<a href=") == 1 and "flight.naver" in head, head
    assert _buy_note(cfg, c) == " · 네이버", _buy_note(cfg, c)

    # 둘 다 구글 → 네이버 링크도 꼬리표도 없다
    c = mk(None, None)
    head, body = entry_lines(cfg, c)
    assert "flight.naver" not in head and _buy_note(cfg, c) == ""

    # 섞이면 → 날짜마다 각자의 예약처로, 꼬리표는 '따로 발권'
    c = mk("naver", None)
    head, body = entry_lines(cfg, c)
    assert head.count("<a href=") == 2, head
    # v2.43: 편도 2장은 구분자가 `+`다. 텔레그램 화면에선 링크 1개/2개가
    # 밑줄로 구분되지 않아(실사용 보고) 구분자 자체를 기호로 쓴다.
    assert "</a> + <a" in head, "편도 2장인데 + 구분자가 아니다: " + head
    rt1 = mk(None, None); rt1.rt_price = 150_000     # 왕복권이 싼 조합
    h2, _ = entry_lines(cfg, rt1)
    assert "~" in h2 and " + " not in h2, "왕복권 1장인데 +가 붙었다: " + h2
    out_link, ret_link = head.split("</a>")[0], head.split("</a>")[1]
    assert "flight.naver" in out_link, "가는 편이 네이버인데 링크가 구글"
    assert "google" in ret_link, "오는 편이 구글인데 링크가 네이버"
    note = _buy_note(cfg, c)
    assert "따로 발권" in note, note
    # v2.40: `네이버`·`구글` 글자가 각자의 예약처 링크다.
    # 날짜 링크만으론 어느 날짜가 네이버인지 알 수 없다는 피드백에서 나왔다.
    assert '>네이버</a>' in note and '>구글</a>' in note, note
    nv_part, gg_part = note.split("·<a")
    assert "flight.naver" in nv_part, "네이버 글자가 네이버로 가지 않는다"
    assert "google" in gg_part, "구글 글자가 구글로 가지 않는다"
    # v2.42: 네이버 글자는 **네이버가 파는 그 편이 앞 구간**이어야 한다.
    # 늘 가는 편을 앞에 두면 "둘 다 눌러도 가는 편만 나온다"가 된다(실사용 보고).
    # 이 조합은 가는 편이 네이버 → 네이버 URL 앞 구간이 GMP발이어야 한다.
    import re as _re
    first_seg = _re.search(r"naver[.]com/flights/\w+/([A-Z]{3})-", nv_part)
    assert first_seg.group(1) == "GMP", nv_part[:120]

    c_ret_nv = mk(None, "naver")     # 오는 편이 네이버 → CJU발이 앞 구간
    note2 = _buy_note(cfg, c_ret_nv)
    first_seg2 = _re.search(r"naver[.]com/flights/\w+/([A-Z]{3})-", note2)
    assert first_seg2.group(1) == "CJU", note2[:120]
    assert "(가는편)" not in body, "편 표시는 링크가 대신한다"

    # 알림·고정판·전체시세 세 곳이 같은 항목 형식을 쓴다
    import datetime as _dt
    mixed = mk("naver", None)
    a = engine.Alert(kind="baseline", combo=mixed, baseline=250_000, prev_min=None)
    from app.notify import format_board, format_digest
    texts = (format_alerts(cfg, [a], [mixed])
             + format_board(cfg, [mixed], "07/31 14:00", _dt.date(2026, 8, 1))
             + format_digest(cfg, [mixed], "", _dt.date(2026, 8, 1)))
    for m in texts:
        assert "flight.naver" in m, m[:200]
    print("OK 혼합 출처: 날짜가 각자 예약처로 · 꼬리표는 따로 발권만")


def test_unit_is_city():
    """기준가 단위는 **도시 × 월** 하나여야 한다 (v2.07).

    예전엔 오사카 9월 하나에 단위가 4개였다(인천왕복·김포왕복·교차 2종).
    각자 기준가를 가지니 **비싼 조합이 "그 단위 기준 13% 싸다"며 알림**이
    나갔고 더 싼 조합은 조용했다. 사용자는 '오사카'로 보는데 시스템은
    넷으로 쪼개 봤다.
    """
    cfg = load()
    gmp = [r for r in cfg.routes if r.key == "GMP-KIX"][0]
    icn = [r for r in cfg.routes if r.key == "ICN-KIX"][0]

    def mk(route, back=None, price=500_000):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, 10), nights=3, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"},
            ret_route=back,
            city=engine._seoul_group(cfg, route))

    units = {mk(icn).unit, mk(gmp).unit, mk(icn, gmp).unit, mk(gmp, icn).unit}
    assert len(units) == 1, f"오사카 9월인데 단위가 {len(units)}개: {units}"
    assert units.pop() == "KIX|2026-09"

    # 도시가 다르면 단위도 다르다
    ngo = [r for r in cfg.routes if r.key == "ICN-NGO"][0]
    assert mk(ngo).unit != mk(icn).unit

    # 새로 생긴 단위는 그날 알리지 않는다 (심기만 한다)
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta = {}, {}, {}, {}
    st.time_hist, st.naver_legs = {}, {}
    st.meta["first_run"] = "2026-07-01"
    st.meta["baseline_metric"] = engine._METRIC
    today = dt.date(2026, 8, 20)
    assert engine.process(cfg, st, [mk(icn, price=100_000)], today) == [], "새 단위가 알렸다"
    assert st.baselines[mk(icn).unit].get("_seeded") == today.isoformat()

    # 둘째 날도 안 알린다 — 왕복 실가가 채워지며 pay가 내려가는 건 시세가 아니라
    # 데이터가 찬 것이다 (v2.45, 동남아 7노선 추가 때). observation_days 뒤부터.
    d2 = today + dt.timedelta(days=1)
    assert engine.process(cfg, st, [mk(icn, price=50_000)], d2) == [], "새 단위가 둘째 날 알렸다"
    d3 = today + dt.timedelta(days=cfg.observation_days)
    got = engine.process(cfg, st, [mk(icn, price=30_000)], d3)
    assert len(got) == 1, "관측기간이 지났는데 안 알렸다"
    print("OK 기준가 단위: 도시×월 하나 · 새 단위는 observation_days 동안 알리지 않음")


def test_verify_targets_catch_skew():
    """왕복 검증 대상에 **배율이 큰 조합**이 들어가야 한다 (v2.09).

    편도 합산 순위만 보면, 오는 편 편도가 폭등한 조합은 뒤로 밀려 후보에도
    못 오른다. 실측: 나고야 8/8~8/12는 편도합산 1인 52만이라 60개 중 한참
    뒤였지만 구글 왕복으로는 18만이었다.
    """
    cfg = load()
    route = cfg.routes[0]

    def mk(day, out_p, ret_p):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, day), nights=3,
            price=out_p + ret_p,
            out_leg={"price": out_p, "dep_time": "07:30", "airline": "X"},
            ret_leg={"price": ret_p, "dep_time": "19:40", "airline": "X"},
            city=engine._seoul_group(cfg, route))

    cheap = [mk(d, 100_000, 120_000) for d in range(1, 6)]      # 합산 220,000
    skew = mk(10, 100_000, 900_000)                              # 합산 1,000,000
    targets = engine.verify_targets(cfg, cheap + [skew])
    assert skew in targets, "배율 큰 조합이 검증 대상에서 빠졌다"
    assert any(c in targets for c in cheap), "싼 조합도 함께 봐야 한다"

    # 왕복 실가가 붙으면 '실제 낼 금액'이 그걸 따른다
    assert skew.pay == 1_000_000
    skew.rt_price = 300_000
    assert skew.pay == 300_000, "왕복이 싼데 편도 합산을 쓰고 있다"
    print("OK 왕복 검증 대상: 싼 것 + 배율 큰 것 · pay는 싼 쪽을 따른다")


def test_tfs_time_filter():
    """tfs에 출발 시각 필터를 심는다 (v2.15).

    2026-07-29 실측으로 필드 의미 확정:
      8·9   = 출발 시각 범위   (6,13을 걸면 출발 6~13시만 옴)
      10·11 = 도착 시각 범위   (6,13을 걸면 도착 9~13시만 옴)
    왕복 요청은 FlightData가 둘이라 **가는 편·오는 편 각각** 걸 수 있다.
    이걸로 "왕복은 귀국 시각을 못 건다"는 제약이 사라졌다.
    """
    import base64
    from app import tfs as T

    def fields(b64):
        pad = b64 + "=" * (-len(b64) % 4)
        raw = base64.urlsafe_b64decode(pad)
        out, i = [], 0
        def rv(bs, j):
            v = s = 0
            while True:
                x = bs[j]; j += 1
                v |= (x & 0x7F) << s
                if not x & 0x80: return v, j
                s += 7
        while i < len(raw):
            key, i = rv(raw, i)
            fno, wt = key >> 3, key & 7
            if wt == 0:
                v, i = rv(raw, i)
                out.append((fno, v))
            elif wt == 2:
                ln, i = rv(raw, i)
                out.append((fno, raw[i:i + ln])); i += ln
            else:
                break
        return out

    legs = [T.flight_data("2026-09-17", "ICN", "KIX", dep_window=(6, 13)),
            T.flight_data("2026-09-21", "KIX", "ICN", dep_window=(18, 23))]
    q = T.build_tfs(legs, adults=2, trip=1)
    top = fields(q)
    datas = [v for f, v in top if f == 3]
    assert len(datas) == 2, "왕복인데 FlightData가 2개가 아니다"
    out_f = dict((f, v) for f, v in fields(base64.urlsafe_b64encode(datas[0]).decode()))
    ret_f = dict((f, v) for f, v in fields(base64.urlsafe_b64encode(datas[1]).decode()))
    assert out_f.get(8) == 6 and out_f.get(9) == 13, out_f
    assert ret_f.get(8) == 18 and ret_f.get(9) == 23, ret_f
    assert dict((f, v) for f, v in top).get(19) == 1, "왕복 표시가 아니다"
    print("OK tfs 시간 필터: 가는 편 6~13 · 오는 편 18~23 심어짐")


def test_all_imports_resolve():
    """main.py가 app에서 가져오는 이름이 **실제로 존재하는지** (v2.17).

    2026-07-30: `app/search.py`의 코드 블록을 갈아끼울 때 `roundtrip_shape`를
    함께 지웠는데 main.py는 계속 import했다. 함수 안쪽 import라 실행 도중에야
    터져서, **40분을 다 쓴 뒤 맨 끝에서 ImportError**로 죽고 데이터가 하나도
    남지 않았다. 문법 검사로는 못 잡는다 — 이름을 대조해야 한다.
    """
    import ast as _ast
    import importlib

    src = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text()
    missing = []
    for node in _ast.walk(_ast.parse(src)):
        if not isinstance(node, _ast.ImportFrom) or not node.module:
            continue
        if not node.module.startswith("app"):
            continue
        mod = importlib.import_module(node.module)
        for alias in node.names:
            if hasattr(mod, alias.name):
                continue
            try:                     # `from app import tfs` 같은 하위 모듈
                importlib.import_module(f"{node.module}.{alias.name}")
            except ImportError:
                missing.append(f"{node.module}.{alias.name}")
    assert not missing, f"main.py가 없는 이름을 가져온다: {missing}"
    print(f"OK import 대조: main.py의 app 참조 전부 존재")


def test_mark_sent_only_shown():
    """**표시된 알림만** 보냄으로 기록해야 한다 (v2.19).

    예전엔 알림 후보 전부를 기록했다. 메시지엔 도시별 3개만 나가는데 후보
    100건을 다 기록하니, 안 나간 85건이 "이미 알렸다"고 억제됐다. 나중에
    진짜 최저가가 되어도 재알림 문턱이 이미 올라가 있었다.
    실측 흔적: 김포-하네다 누적 36건인데 가격이 887k→933k→1010k로 널뛰었다.
    """
    cfg = load()
    route = cfg.routes[0]

    def mk(day, price):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, day), nights=3, price=price,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"},
            city=engine._seoul_group(cfg, route))

    # 후보를 bundle_top_n보다 많이 만든다 (가격 차이는 gap 필터를 넘도록 넉넉히)
    n_cand = cfg.bundle_top_n + 4
    alerts = [engine.Alert(kind="baseline", combo=mk(d + 1, 300_000 + d * 40_000),
                           baseline=600_000, prev_min=None)
              for d in range(n_cand)]
    shown: list = []
    msgs = format_alerts(cfg, alerts, [a.combo for a in alerts], used=shown)
    assert msgs, "메시지가 없다"
    assert len(shown) <= cfg.bundle_top_n, (len(shown), cfg.bundle_top_n)
    assert len(shown) < len(alerts), "후보 전부가 표시됐다면 이 검사가 무의미하다"

    # 기록은 표시분만
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta = {}, {}, {}, {}
    st.time_hist, st.naver_legs = {}, {}
    engine.mark_sent(st, shown)
    assert len(st.alerts_sent) == len(shown), (len(st.alerts_sent), len(shown))
    # 오염된 옛 기록은 한 번 자동으로 비워진다
    st2 = State.__new__(State)
    st2.legs, st2.baselines, st2.meta = {}, {}, {}
    st2.time_hist, st2.naver_legs = {}, {}
    st2.alerts_sent = {"낡은키|2026-09-10|3n": {"price": 1, "at": "2026-07-01"}}
    st2.meta["first_run"] = "2026-07-01"
    engine.process(cfg, st2, [mk(1, 300_000)], dt.date(2026, 8, 20))
    assert st2.alerts_sent == {} or "낡은키|2026-09-10|3n" not in st2.alerts_sent
    assert st2.meta.get("sent_epoch") == engine._SENT_EPOCH
    # 두 번째 실행에서는 비우지 않는다
    st2.alerts_sent["새키|2026-09-10|3n"] = {"price": 1, "at": "x"}
    engine.process(cfg, st2, [mk(1, 300_000)], dt.date(2026, 8, 20))
    assert "새키|2026-09-10|3n" in st2.alerts_sent, "정상 기록까지 지웠다"
    print(f"OK 발송 기록: 후보 {len(alerts)}건 중 {len(shown)}건만 기록 · 옛 기록 1회 정리")


def test_rt_price_persisted():
    """왕복 실가는 저장돼 다음 실행에도 쓰여야 한다 (v2.21).

    메모리에만 두면 매 실행 240건을 새로 묻고, 못 물어본 593건은 계속
    편도합산(부풀려진 값)으로 표시된다. 실측: 나고야 알림 287,600원인데
    저장이 없어 다시 계산하면 349,783원이 나왔다.
    """
    import datetime as _dt
    cfg = load()
    route = [r for r in cfg.routes if r.key == "GMP-CJU"][0]
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta = {}, {}, {}, {}
    st.time_hist, st.naver_legs, st.rt_prices = {}, {}, {}
    today = _dt.date(2026, 8, 1)
    dep, ret = _dt.date(2026, 9, 10), _dt.date(2026, 9, 13)
    now = _dt.datetime.now(_dt.timezone.utc)
    st.record_leg(State.leg_key(route.key, "out", dep.isoformat()),
                  price=200_000, airline="A", dep_time="07:00",
                  carrier="7C", now=now)
    st.record_leg(State.leg_key(route.key, "ret", ret.isoformat()),
                  price=800_000, airline="A", dep_time="19:00",
                  carrier="7C", now=now)

    c0 = [x for x in engine.build_combos(cfg, st, today)
          if x.dep == dep and x.nights == 3][0]
    assert c0.rt_price is None and c0.pay == 1_000_000

    # 저장해 두면 다음 조합 생성에서 붙는다
    st.rt_prices[c0.key] = {"price": 400_000,
                            "at": now.isoformat(timespec="seconds")}
    c1 = [x for x in engine.build_combos(cfg, st, today)
          if x.dep == dep and x.nights == 3][0]
    assert c1.rt_price == 400_000 and c1.pay == 400_000, (c1.rt_price, c1.pay)

    # 오래된 값은 무시한다
    old = (now - _dt.timedelta(days=cfg.rt_freshness_days + 1))
    st.rt_prices[c0.key]["at"] = old.isoformat(timespec="seconds")
    c2 = [x for x in engine.build_combos(cfg, st, today)
          if x.dep == dep and x.nights == 3][0]
    assert c2.rt_price is None, "신선도 지난 값을 썼다"

    # 검증 대상은 **아직 모르는 것부터**
    known = engine.Combo(route=route, dep=dep, nights=4, price=900_000,
                         out_leg={"price": 100_000, "dep_time": "07:00"},
                         ret_leg={"price": 800_000, "dep_time": "19:00"},
                         city="CJU", rt_price=500_000)
    unknown = engine.Combo(route=route, dep=dep, nights=3, price=900_000,
                           out_leg={"price": 100_000, "dep_time": "07:00"},
                           ret_leg={"price": 800_000, "dep_time": "19:00"},
                           city="CJU")
    # 이 시험의 관심사는 **줄 세우기 순서**이지 국내선 정책이 아니다.
    # v2.39부터 국내선은 왕복을 묻지 않으므로 스위치를 꺼서 분리한다.
    cfg.verify_skip_domestic = False
    order = engine.verify_targets(cfg, [known, unknown])
    assert order and order[0] is unknown, "이미 아는 것을 먼저 물었다"

    # 아는 것끼리는 **오래된 것부터**
    older = engine.Combo(route=route, dep=dep, nights=4, price=900_000,
                         out_leg={"price": 100_000, "dep_time": "07:00"},
                         ret_leg={"price": 800_000, "dep_time": "19:00"},
                         city="CJU", rt_price=500_000, rt_at="2026-07-01T00:00:00")
    newer = engine.Combo(route=route, dep=dep, nights=3, price=900_000,
                         out_leg={"price": 100_000, "dep_time": "07:00"},
                         ret_leg={"price": 800_000, "dep_time": "19:00"},
                         city="CJU", rt_price=500_000, rt_at="2026-07-30T00:00:00")
    order2 = engine.verify_targets(cfg, [newer, older])
    assert order2.index(older) < order2.index(newer), "오래된 것을 나중에 물었다"
    print("OK 왕복 실가 저장: 재사용·신선도·미조회 우선")


def test_tolerant_parser():
    """안 쓰는 필드가 빠진 페이로드에서도 가격·시각을 뽑는지 (v1.20).

    기본 파서는 payload[7][1][0](항공동맹 메타)과 flight[22](탄소)를 고정
    인덱스로 읽다가 취항사 많은 노선에서 IndexError로 결과를 통째로 버린다.
    둘 다 이 프로젝트가 안 쓰는 값이므로 관대 파서는 무시해야 한다.
    """
    import json
    from app.gparse import parse_tolerant

    seg = [None, None, None, "ICN", "Incheon", "Kansai", "KIX", None, [6, 55],
           None, [9, 0], 125, None, None, None, None, None, "A350", None, None,
           [2026, 8, 25], [2026, 8, 25]]
    flight = ["OZ", ["Asiana Airlines"], [seg]]          # flight[22] 없음
    payload = [None, None, None, [[[flight, [[None, 412000]]]]],
               None, None, None, [None, []]]            # payload[7][1][0] 없음
    html = ('<html><script class="ds:1">AF_initDataCallback({key:1, data:%s, '
            'sideChannel:{}});</script></html>' % json.dumps(payload))

    res = parse_tolerant(html)
    assert res and len(res) == 1, res
    it = res[0]
    assert it.price == 412000 and it.airlines == ["Asiana Airlines"]
    s = it.flights[0]
    assert s.from_airport.code == "ICN" and s.to_airport.code == "KIX"
    assert s.departure.time == [6, 55]

    # 구글이 실제로 오류를 준 응답은 None → 기존 재시도·폴백 흐름 유지
    err = ('<html><script class="ds:1">AF_initDataCallback({key:1, '
           'data: errorHasStatus: true,});</script></html>')
    assert parse_tolerant(err) is None

    # 뒤쪽 구획(그 외 항공편)까지 긁는지 + 중복 제거 (v1.24)
    def mk(price, hh):
        s = [None, None, None, "GMP", "Gimpo", "Jeju", "CJU", None, [hh, 0],
             None, [hh + 1, 10], 70, None, None, None, None, None, "738",
             None, None, [2026, 8, 1], [2026, 8, 1]]
        return [["7C", ["Jeju Air"], [s]], [[None, price]]]

    multi = [None, None, None,
             [[mk(257400, 15)],                 # 추천 구획
              [mk(198000, 7), mk(257400, 15)]], # 그 외 구획 (겹침 1건 포함)
             None, None, None, [None, []]]
    html2 = ('<html><script class="ds:1">AF_initDataCallback({key:1, data:%s, '
             'sideChannel:{}});</script></html>' % json.dumps(multi))
    got = parse_tolerant(html2)
    assert got is not None and len(got) == 2, got      # 중복 1건 제거
    assert min(i.price for i in got) == 198000, got     # 오전 7시 편을 건졌다
    print("OK 관대 파서: 전 구획 수집·중복 제거 · 오류 응답은 None 유지")


# ---------------------------------------------------------------- v1.11 / v1.12

def test_window_override():
    """노선별 값은 '넓힌 창'이고, 선호 창은 전역값 그대로여야 한다 (v1.34).

    넓힌 창은 검색 범위로 쓰고, 선호 창은 '이 편이 선호 시간 밖인가'를
    판정해 알림에 표시하는 기준으로 쓴다.
    """
    cfg = load()
    # 선호 창은 노선과 무관하게 전역값 — 단 `preferred: true`로 자기 선호 창을
    # 가진 노선(동남아 오는 편, v2.48)은 예외다. 그 노선엔 양보 창이 없다.
    for r in cfg.routes:
        for d, glob in (("out", cfg.outbound_window), ("ret", cfg.return_window)):
            if cfg.route_preferred.get(r.key, {}).get(d):
                assert cfg.fallback_window_for(r.key, d) is None, (r.key, d)
                assert cfg.window_for(r.key, d) != glob, (r.key, d)
                continue
            assert cfg.window_for(r.key, d) == glob, (r.key, d)

    relaxed = [r.key for r in cfg.routes if cfg.has_window_override(r.key)]
    assert relaxed, "노선 창이 설정된 노선이 없다 (테스트 전제 붕괴)"
    for key in relaxed:
        for d, glob in (("out", cfg.outbound_window), ("ret", cfg.return_window)):
            fb = cfg.fallback_window_for(key, d)
            if fb is None:
                continue
            # 양보 창은 선호 창을 포함하면서 더 넓어야 의미가 있다
            assert fb[0] <= glob[0] and fb[1] >= glob[1], (key, d, fb, glob)
            assert fb != glob, f"{key} {d}: 넓힌 창이 전역값과 같아 무의미"

    # 삿포로·가고시마는 v2.50부터 **선호 창**이다 — 실측 잡힌 편이 거의 전부
    # 선호 밖(⚠)이라 표시가 정보가 아니라 소음이었다. 양보 창은 없어야 한다.
    myj = cfg.window_for("ICN-MYJ", "ret")
    cts = cfg.window_for("ICN-CTS", "ret")
    assert myj[0] == dt.time(15, 0) and cfg.fallback_window_for("ICN-MYJ", "ret") is None
    tsa = cfg.window_for("GMP-TSA", "ret")
    assert tsa[0] == dt.time(14, 0) and cfg.fallback_window_for("GMP-TSA", "ret") is None
    koj = cfg.window_for("ICN-KOJ", "ret")                  # v2.67 재추가
    assert koj[0] == dt.time(15, 0) and cfg.window_for("ICN-KOJ", "out")[1] == dt.time(16, 0)
    assert cts[0] < cfg.return_window[0] and cfg.fallback_window_for("ICN-CTS", "ret") is None
    # 삿포로 latest는 실측 당일 도착 한계(소요 최대 3h15 → 20:45) 안 (v2.51)
    assert cts[1] <= dt.time(20, 45), cts
    print(f"OK 노선 창: 마쓰야마 오는편 {myj[0]:%H:%M}~ · 쑹산 오는편 {tsa[0]:%H:%M}~ · "
          f"삿포로 오는편 {cts[0]:%H:%M}~ (선호 창, ⚠ 없음)")




def test_roundtrip_verification():
    """왕복 실가가 있으면 그 금액이, 없으면 참고치 표시가 나가는지."""
    cfg = load()
    route = cfg.routes[0]
    combo = engine.Combo(route=route, dep=dt.date(2026, 9, 10), nights=3,
                         price=800_000,
                         out_leg={"price": 300_000, "airline": "Jeju Air",
                                  "dep_time": "07:30"},
                         ret_leg={"price": 500_000, "airline": "Jeju Air",
                                  "dep_time": "19:40"})
    a = engine.Alert(kind="record", combo=combo, baseline=850_000,
                     prev_min=900_000)

    # 왕복가 미확보 → 편도 2장만 표시
    msg = format_alerts(cfg, [a])[0]
    assert "왕복권" not in msg, msg

    # 왕복이 더 비싼 경우 → 편도 2장이 대표 금액, 왕복은 비교용 한 줄
    a.rt_price = 1_200_000
    msg = format_alerts(cfg, [a])[0]
    assert "400,000원</b>/인" in msg, msg              # 더 싼 쪽(편도 2장)
    assert msg.count("<a href=") >= 2, msg   # 편도면 날짜 두 개가 각각 링크

    # 왕복이 더 싼 경우 → 왕복이 대표 금액 (노선마다 갈리므로 양방향 필요)
    a.rt_price = 600_000
    msg = format_alerts(cfg, [a])[0]
    assert "300,000원</b>/인" in msg, msg
    assert "<a href=" in msg, msg
    print("OK 금액 표시: 실제 낼 금액을 대표로, 대안 구매법은 비교 한 줄")


def test_display_selection():
    """왕복 쿼리를 낭비하지 않도록, 실제 노출될 알림만 선별되는지."""
    cfg = load()
    route = cfg.routes[0]
    alerts = []
    for i in range(cfg.bundle_top_n + 3):
        c = engine.Combo(route=route, dep=dt.date(2026, 9, 10) + dt.timedelta(days=i),
                         nights=3, price=900_000 - i * 1000,
                         out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
                         ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"})
        alerts.append(engine.Alert(kind="baseline", combo=c, baseline=950_000,
                                   prev_min=None))
    picked = engine.display_selection(cfg, alerts)
    assert len(picked) == cfg.bundle_top_n, len(picked)
    # 본문에 실린 조합은 검증 대상의 부분집합이어야 한다.
    # (v1.27부터 가격 차이가 미미한 항목은 본문에서 빠지므로 '일치'가 아니라
    #  '포함'이 조건이다. 검증받지 않은 항목이 표시되는 일만 없으면 된다)
    msg = format_alerts(cfg, alerts)[0]
    picked_days = {f"{a.combo.dep.month}/{a.combo.dep.day}" for a in picked}
    shown = {f"{a.combo.dep.month}/{a.combo.dep.day}" for a in alerts
             if f"{a.combo.dep.month}/{a.combo.dep.day}" in msg}
    assert shown and shown <= picked_days, (shown, picked_days)
    cheapest = min(a.combo.price for a in alerts)
    assert min(a.combo.price for a in picked) == cheapest, "최저가가 선별에서 누락"
    print(f"OK 검증 대상 선별: 알림 {len(alerts)}건 → 왕복 쿼리 {len(picked)}건")




def test_airport_note_same_seoul_side_cross():
    """서울 쪽 공항이 같고 현지 공항만 다른 교차는 '왕복'으로 적는다 (v2.45).

    방콕은 인천-수완나품 / 인천-돈므앙이라 교차해도 서울 쪽은 인천뿐이다.
    '⇄ 인천 출발 / 인천 귀국'은 같은 말을 두 번 하는 셈이다.
    도쿄(김포-하네다 / 인천-나리타)처럼 서울 쪽이 다르면 종전 표기 그대로.
    """
    from app.notify import _airport_note
    cfg = load()
    bkk = [r for r in cfg.routes if r.key == "ICN-BKK"][0]
    dmk = [r for r in cfg.routes if r.key == "ICN-DMK"][0]
    hnd = [r for r in cfg.routes if r.key == "GMP-HND"][0]
    nrt = [r for r in cfg.routes if r.key == "ICN-NRT"][0]

    def mk(route, back):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, 10), nights=3, price=1,
            out_leg={"price": 1, "dep_time": "07:30", "airline": "X"},
            ret_leg={"price": 1, "dep_time": "19:40", "airline": "X"},
            ret_route=back, city=engine._seoul_group(cfg, route))

    assert _airport_note(mk(bkk, dmk)) == " · 인천 왕복 (수완나품 입 / 돈므앙 출)"
    assert _airport_note(mk(bkk, None)) == " · 인천 왕복"
    assert _airport_note(mk(hnd, nrt)) == " · ⇄ 김포 출발 / 인천 귀국 (하네다 입 / 나리타 출)"
    print("OK 교차 표기: 서울 쪽 같으면 '왕복', 다르면 '⇄ 출발/귀국'")


def test_board_grouped_by_country():
    """고정판·전체시세는 나라별로 묶고, 나라 안에서만 싼 도시부터 (v2.46).

    전에는 도시 전체를 싼 순으로 늘어놓아 일본 도시 사이에 다른 나라가 끼었다.
    나라 순서는 config `countries`의 순서. 한 나라가 통을 넘어가면 다음 통
    첫머리에 나라 줄을 다시 붙인다.
    """
    import re
    from app.notify import format_board, pack
    cfg = load()
    assert list(cfg.countries)[:2] == ["🇰🇷 국내", "🇯🇵 일본"], cfg.countries

    def r(key):
        return [x for x in cfg.routes if x.key == key][0]

    def mk(route, price):
        return engine.Combo(
            route=route, dep=dt.date(2026, 9, 10), nights=3, price=price,
            out_leg={"price": price // 2, "dep_time": "07:30", "airline": "X"},
            ret_leg={"price": price - price // 2, "dep_time": "19:40", "airline": "X"},
            ret_route=None, city=engine._seoul_group(cfg, route))

    # 방콕이 제일 싸고 후쿠오카가 제일 비싸도 나라 순서가 우선이다
    combos = [mk(r("ICN-BKK"), 100_000), mk(r("ICN-FUK"), 300_000),
              mk(r("ICN-KIX"), 200_000), mk(r("GMP-CJU"), 250_000),
              mk(r("ICN-HAN"), 150_000)]
    text = "\n".join(re.sub(r"<[^>]+>", "", m) for m in format_board(cfg, combos, "x"))
    order = [n for n in ["🇰🇷 국내", "🇯🇵 일본", "🇻🇳 베트남", "🇹🇭 태국"] if n in text]
    assert order == ["🇰🇷 국내", "🇯🇵 일본", "🇻🇳 베트남", "🇹🇭 태국"], text
    assert text.index("🇰🇷 국내") < text.index("🇯🇵 일본") < text.index("🇻🇳 베트남") < text.index("🇹🇭 태국")
    # 일본 안에서는 싼 오사카가 후쿠오카보다 먼저
    assert text.index("오사카") < text.index("후쿠오카"), text
    # 나라 줄은 **한 통 안에서** 한 번만. 다음 통으로 넘어가면 다시 붙는다 (v2.77 도시 2개씩)
    parts = format_board(cfg, combos, "x")
    assert len(parts) == 3 and all(m.count("🇯🇵 일본") <= 1 for m in parts), text
    same = format_board(cfg, [c for c in combos if c.route.destination in ("FUK", "KIX")], "x")
    assert len(same) == 1 and same[0].count("🇯🇵 일본") == 1

    # 통을 넘어가면 다음 통 첫머리에 나라 줄을 다시 붙인다
    big = "x" * 3000
    msgs = pack(cfg, "T", [("🇯🇵 일본", big), ("🇯🇵 일본", big), ("🇹🇭 태국", "y")])
    assert len(msgs) == 2 and all("🇯🇵 일본" in m for m in msgs), [m[:40] for m in msgs]
    assert msgs[1].index("🇯🇵 일본") < msgs[1].index("🇹🇭 태국")
    print("OK 나라별 묶음: 나라 순서 → 나라 안 싼 도시부터 · 통 넘어가면 나라 줄 반복")


def test_roundtrip_uses_effective_window():
    """왕복 실가 조회는 선호 창 ∪ 양보 창을 넘긴다 (v2.47).

    선호 창(전역)만 넘기면 양보 창으로 잡히는 노선은 왕복 조회가 항상 0건이다.
    실측: 7/31 이후 삿포로·가고시마 왕복 실가 0건, 매 실행 58건 헛질문.
    """
    import pathlib
    cfg = load()
    g_out, g_ret = cfg.window_for("ICN-KIX", "out"), cfg.window_for("ICN-KIX", "ret")
    assert cfg.effective_window("ICN-KIX", "ret") == g_ret          # override 없음 → 전역
    cts = cfg.effective_window("ICN-CTS", "ret")
    assert cts == (dt.time(14, 0), dt.time(20, 30)), cts            # 14:00~20:30 (v2.51)
    myj = cfg.effective_window("ICN-MYJ", "ret")
    assert myj == (dt.time(15, 0), g_ret[1]), myj                   # 15시~ (v2.63)
    # 왕복 조회 호출부가 실제로 effective_window를 쓴다 (window_for로 되돌리면 재발)
    src = pathlib.Path(__file__).resolve().parent.parent / "main.py"
    body = src.read_text()
    calls = [seg for seg in body.split("search_roundtrip(")[1:]]
    assert len(calls) >= 2
    for seg in calls:
        head = seg[:700]
        assert "effective_window" in head and "window_for(" not in head, head[:200]
    print("OK 왕복 조회 시간창: 노선 창 그대로 (삿포로 14시~ · 마쓰야마 15시~)")


def test_return_arrives_same_day():
    """오는 편은 인천 도착이 당일이어야 한다 (v2.48).

    사용자 목표는 "돌아오는 날 밤 12시 전 도착". 18시 이후 출발 규칙은 일본
    (2시간)에서만 그 뜻이었고, 동남아는 21~23시 출발이 전부 익일 새벽 도착이었다
    (실측 방콕·하노이·다낭·호치민 100%). 출발 현지시각 < 도착 한국시각이면 당일.
    """
    from types import SimpleNamespace as NS
    from app.search import _pick_best
    cfg = load()
    assert cfg.return_arrive_same_day

    def item(price, dep, arr):
        leg = NS(departure=NS(time=dep), arrival=NS(time=arr))
        return NS(flights=[leg], price=price, type="7C", airlines=[NS(name="Jeju Air")])

    win = (dt.time(11, 0), dt.time(23, 59))
    results = [item(100_000, "23:10", "06:30"),   # 싸지만 익일 도착
               item(150_000, "12:40", "19:50"),   # 당일 도착
               item(140_000, "21:30", "05:00")]   # 익일 도착
    got = _pick_best(results, win, True, "2026-09-10", "BKK", "ICN",
                     count_hist=False, same_day=True)
    assert got and got.dep_time == "12:40" and got.price == 150_000, got
    # 규칙을 끄면 예전처럼 최저가(익일 도착)가 뽑힌다 — 규칙이 실제로 작동함을 확인
    old = _pick_best(results, win, True, "2026-09-10", "BKK", "ICN",
                     count_hist=False, same_day=False)
    assert old and old.dep_time == "23:10", old
    # 일본 저녁 편(21:15 → 23:30)은 당일이라 통과
    jp = _pick_best([item(120_000, "21:15", "23:30")], (dt.time(18, 0), dt.time(23, 59)),
                    True, "2026-09-10", "KIX", "ICN", count_hist=False, same_day=True)
    assert jp and jp.dep_time == "21:15", jp

    # 동남아 노선 창: 당일 도착 한계 안 (홍콩 ~18:59 · 하노이/다낭 ~17:30 · 호치민/방콕 ~16:30)
    # 실측 최악 소요+시차로 계산한 당일 도착 한계(홍콩 19:20 · 마카오 19:25 · 하노이 17:25 ·
    # 다낭 17:05 · 호치민 16:45 · 방콕 16:30)보다 latest가 이르거나 같아야 한다.
    limit = {"ICN-HKG": (19, 20), "ICN-MFM": (19, 25), "ICN-HAN": (17, 25),
             "ICN-DAD": (17, 5), "ICN-SGN": (16, 45), "ICN-BKK": (16, 30)}
    lim = {"ICN-HKG": (14, 0, 18, 59), "ICN-MFM": (14, 0, 19, 20), "ICN-HAN": (12, 0, 17, 0),
           "ICN-DAD": (13, 0, 17, 0), "ICN-SGN": (12, 0, 16, 30), "ICN-BKK": (11, 0, 16, 0)}
    for key, (h1, m1, h2, m2) in lim.items():
        w = cfg.window_for(key, "ret")
        assert w == (dt.time(h1, m1), dt.time(h2, m2)), (key, w)
        assert w[1] <= dt.time(*limit[key]), (key, w[1], limit[key])
        assert cfg.effective_window(key, "ret") == w             # 왕복 조회도 같은 창
    # main이 오는 편에만 same_day를 켠다
    import pathlib
    body = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text()
    assert 'same_day=(cfg.return_arrive_same_day and leg.direction == "ret"' in body
    assert "not leg.route.next_day_ok" in body          # 발리만 예외 (v2.62)
    print("OK 당일 도착 규칙: 익일 도착 편 배제 · 동남아 오는 편 창은 낮 시간대")


def test_run_status_rt_fraction_same_set():
    """상태줄 `왕복 확보/대상`의 분자·분모는 같은 집합(확인 풀)에서 센다 (v2.55).

    풀 밖 조합에 붙은 옛 실가까지 세면 `590/532`처럼 분자가 커진다.
    """
    cfg = load()
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.time_hist = {}, {}, {}, {}
    st.naver_legs, st.rt_prices = {}, {}
    st.meta = {"last_run": {"legs": 10, "legs_ok": 10, "rt_pool": 1, "rt_asked": 1, "rt_ok": 1}}
    kix = [x for x in cfg.routes if x.key == "ICN-KIX"][0]

    def mk(i, price, rt):
        return engine.Combo(route=kix, dep=dt.date(2026, 9, 10 + i), nights=3, price=price,
                            out_leg={"price": price // 2, "dep_time": "07:30"},
                            ret_leg={"price": price - price // 2, "dep_time": "19:40"},
                            city="KIX", rt_price=rt, rt_at="2026-09-01T00:00:00+00:00")

    # 풀은 도시별 상위 verify_per_city개. 그보다 많은 조합 전부에 rt를 붙여도
    # 분자는 풀 크기를 넘지 못한다.
    n = cfg.verify_per_city + 5
    combos = [mk(i, 300_000 + i * 1000, 250_000) for i in range(n)]
    pool = engine.verify_pool(cfg, combos)
    s = engine.run_status(cfg, st, combos)
    import re
    m = re.search(r"왕복 ([\d,]+)/", s)
    assert m, s
    known = int(m.group(1).replace(",", ""))
    assert known == len(pool) <= n - 5, (known, len(pool), s)
    print("OK 상태줄 왕복 분자/분모: 같은 집합(확인 풀)에서 센다")


def test_verify_pool_per_city_month():
    """왕복 확인 풀은 도시×월마다 최저 N개 (v2.57).

    도시 단위면 싼 달이 N개를 독점해 뒤 달은 확인을 못 받는다.
    """
    cfg = load()
    kix = [x for x in cfg.routes if x.key == "ICN-KIX"][0]

    def mk(dep, price):
        return engine.Combo(route=kix, dep=dep, nights=3, price=price,
                            out_leg={"price": price // 2, "dep_time": "07:30"},
                            ret_leg={"price": price - price // 2, "dep_time": "19:40"},
                            city="KIX")

    n = cfg.verify_per_city
    # 10월 조합이 전부 12월보다 싸다 (배율은 1.0이라 배율 조건엔 안 걸림)
    oct_ = [mk(dt.date(2026, 10, 1) + dt.timedelta(days=i), 200_000 + i) for i in range(n + 5)]
    dec_ = [mk(dt.date(2026, 12, 1) + dt.timedelta(days=i), 400_000 + i) for i in range(n + 5)]
    pool = engine.verify_pool(cfg, oct_ + dec_)
    months = {c.unit.split("|")[1] for c in pool}
    assert months == {"2026-10", "2026-12"}, months
    assert sum(1 for c in pool if c.unit.endswith("2026-12")) == n, len(pool)
    print("OK 왕복 확인 풀: 도시×월마다 최저 N개 (뒤 달도 확인받는다)")


def test_board_min_one_per_month():
    """고정판·전체시세는 도시당 top_n 안에 **달마다 최소 1개** (v2.58).

    12월까지 늘리자 싼 달이 6개를 독점해 11·12월이 화면에서 사라졌다.
    알림의 유사 날짜(similar)는 이 규칙을 쓰지 않는다 — 그건 같은 달 이웃 날짜다.
    """
    import re
    from app import notify as N
    cfg = load()
    kix = [x for x in cfg.routes if x.key == "ICN-KIX"][0]

    def mk(dep, price):
        return engine.Combo(route=kix, dep=dep, nights=3, price=price,
                            out_leg={"price": price // 2, "dep_time": "07:30", "airline": "X"},
                            ret_leg={"price": price - price // 2, "dep_time": "19:40", "airline": "X"},
                            city="KIX")

    oct_ = [mk(dt.date(2026, 10, 1 + i), 200_000 + i * 1000) for i in range(10)]
    nov_ = [mk(dt.date(2026, 11, 1 + i), 300_000 + i * 1000) for i in range(10)]
    dec_ = [mk(dt.date(2026, 12, 1 + i), 400_000 + i * 1000) for i in range(10)]
    combos = oct_ + nov_ + dec_
    n = cfg.board_top_n
    picked = N.pick_dates(combos, n, min_per_month=True)
    months = [c.dep.month for c in picked]
    assert len(picked) == n and {10, 11, 12} <= set(months), months
    assert months.count(10) == n - 2                     # 나머지는 싼 10월이 채운다
    assert [c.pay for c in picked] == sorted(c.pay for c in picked)   # 표시는 싼 순
    # 규칙을 안 켜면 종전대로 전부 10월
    assert {c.dep.month for c in N.pick_dates(combos, n)} == {10}
    # 실제 고정판·전체시세 렌더에도 세 달이 보인다
    for txt in N.format_board(cfg, combos, "x") + N.format_digest(cfg, combos, ""):
        clean = re.sub(r"<[^>]+>", "", txt)
        assert "11/" in clean and "12/" in clean, clean[:300]
    print("OK 고정판 월별 최소 1개: 싼 달이 독점하지 않는다")


def test_naver_intl_airline_skips_badges():
    """네이버 국제선 행 머리의 배지는 항공사명이 아니다 (v2.59, 9/30 탐침에서 `CO2 43%`)."""
    from app import naver as NV
    row = ("예약 많은 | CO2 43% | 대한항공 | 08:05ICN | 10:55HKG | 직항, 03시간 50분 | "
           "17:55HKG | 22:45ICN | 직항, 03시간 50분 | 성인/모든 결제수단 | 왕복 | 490,400 | 원")
    r = NV.parse_intl(row)
    assert r and r["airline"] == "대한항공", r
    print("OK 네이버 국제선 항공사명: 배지 건너뜀")


def test_empty_slots_and_seen_times():
    """빈 구간 감지와 탈락 편 시각 기록 (v2.62).

    동계 스케줄로 가고시마·마카오 귀국편이 창 밖으로 옮겨 11·12월이 통째로
    비었는데 경고가 없었다. 실패가 아니라 '편 없음'이라 조용했다.
    """
    from types import SimpleNamespace as NS
    from app import search as S
    cfg = load()
    # 1) 탈락한 편의 시각이 남는다 (창 밖 · 익일 도착 둘 다)
    def item(price, dep, arr):
        leg = NS(departure=NS(time=dep), arrival=NS(time=arr))
        return NS(flights=[leg], price=price, type="KE", airlines=[NS(name="Korean Air")])
    got = S._pick_best([item(300_000, "17:20", "19:15"), item(250_000, "23:45", "06:45")],
                       (dt.time(18, 0), dt.time(23, 59)), True, "2026-11-10", "KOJ", "ICN",
                       count_hist=False, same_day=True)
    assert got is None
    assert S.pop_rejected("KOJ", "ICN", "2026-11-10") == ["17:20", "23:45(+1)"]
    assert S.pop_rejected("KOJ", "ICN", "2026-11-10") == []          # 한 번 꺼내면 비움

    # 2) 한 노선·방향·달이 통째로 0이면 빈 구간, known_empty는 제외
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.meta, st.time_hist = {}, {}, {}, {}, {}
    st.naver_legs, st.rt_prices = {}, {}
    today = dt.date.today()          # run_status가 실제 오늘로 판정하므로 맞춘다
    tm = (today + dt.timedelta(days=40)).month
    for leg in engine.all_legs(cfg, today):
        if leg.route.key == "ICN-MYJ" and leg.direction == "ret" and leg.date.month == tm:
            st.record_leg(leg.key, price=None, seen=["17:20"])
        else:
            st.record_leg(leg.key, price=100_000)
    slots = engine.empty_slots(cfg, st, today)
    assert [(s["route"], s["dir"], s["month"]) for s in slots] == [("ICN-MYJ", "ret", tm)], slots
    assert slots[0]["seen"] == ["17:20"]
    s = engine.run_status(cfg, st, [])
    assert f"빈 구간: 마쓰야마 오는편 {tm}월 (뜨는 편 17:20)" in s, s
    # 가격이 생기면 seen은 지워진다
    k = next(l.key for l in engine.all_legs(cfg, today)
             if l.route.key == "ICN-MYJ" and l.direction == "ret" and l.date.month == tm)
    st.record_leg(k, price=1)
    assert "seen" not in st.legs[k]
    print("OK 빈 구간 감지 · 탈락 편 시각 기록")


def test_bali_route():
    """발리: 오후 출발·밤 귀국(익일 아침 도착) 허용, 화면에 (익일) 표시 (v2.62)."""
    import re
    from app import notify as N
    cfg = load()
    dps = [r for r in cfg.routes if r.key == "ICN-DPS"][0]
    assert dps.next_day_ok
    assert cfg.window_for("ICN-DPS", "out") == (dt.time(15, 0), dt.time(18, 30))
    assert cfg.window_for("ICN-DPS", "ret") == (dt.time(22, 0), dt.time(23, 59))
    assert cfg.fallback_window_for("ICN-DPS", "ret") is None
    assert {r.key for r in cfg.routes if r.next_day_ok} == {"ICN-DPS", "ICN-CNX"}, "발리·치앙마이 외엔 금지"
    c = engine.Combo(route=dps, dep=dt.date(2026, 11, 11), nights=4, price=1_200_000,
                     out_leg={"price": 600_000, "dep_time": "16:10", "arr_time": "22:20",
                              "airline": "Korean Air", "carrier": "KE"},
                     ret_leg={"price": 600_000, "dep_time": "23:45", "arr_time": "08:05",
                              "airline": "Korean Air", "carrier": "KE"},
                     city=engine._seoul_group(cfg, dps))
    txt = "\n".join(re.sub(r"<[^>]+>", "", m) for m in N.format_board(cfg, [c], "x"))
    assert "16:10/23:45(익일) 대한항공" in txt, txt
    assert "⚠" not in txt and "(익일)은 다음날 아침 인천 도착" in txt
    assert "🇮🇩 인도네시아" in txt and "발리" in txt
    print("OK 발리: 오후 출발 · 밤 귀국 익일 도착 · (익일) 표시")


def test_taipei_two_airports():
    """타이베이: 인천-타오위안·김포-쑹산을 한 도시로, 교차 허용, 대만으로 묶음 (v2.63)."""
    import re
    from app import notify as N
    cfg = load()
    tpe = [r for r in cfg.routes if r.key == "ICN-TPE"][0]
    tsa = [r for r in cfg.routes if r.key == "GMP-TSA"][0]
    assert engine._seoul_group(cfg, tpe) == engine._seoul_group(cfg, tsa) == "타이베이"

    def mk(route, back, price):
        return engine.Combo(route=route, dep=dt.date(2026, 11, 12), nights=3, price=price,
                            out_leg={"price": price // 2, "dep_time": "09:05", "airline": "Jeju Air", "carrier": "7C"},
                            ret_leg={"price": price - price // 2, "dep_time": "14:00", "airline": "T'Way Air", "carrier": "TW"},
                            ret_route=back, city="타이베이")
    a, b = mk(tpe, None, 500_000), mk(tpe, tsa, 450_000)
    assert a.unit == b.unit == "타이베이|2026-11"
    txt = "\n".join(re.sub(r"<[^>]+>", "", m) for m in N.format_board(cfg, [a, b], "x"))
    assert "🇹🇼 대만" in txt and "타이베이" in txt, txt
    assert "⇄ 인천 출발 / 김포 귀국 (타오위안 입 / 쑹산 출)" in txt, txt
    # 일본 목록에서 가고시마가 빠지고 마쓰야마가 들어갔다
    assert "MYJ" in cfg.countries["🇯🇵 일본"] and "KOJ" in cfg.countries["🇯🇵 일본"]
    assert "CNX" in cfg.countries["🇹🇭 태국"]
    print("OK 타이베이: 두 공항 한 도시 · 교차 · 대만 묶음")


def test_block_detection_and_stop():
    """구글 차단을 알아채고, 재시도하지 않고, 원인을 남긴다 (v2.64).

    12월 중순 실행마다 70~100% 실패. 응답 상태를 안 봐서 차단 페이지가
    파싱 오류로 둔갑, 다리마다 3번 재시도하며 차단을 키웠다.
    """
    from types import SimpleNamespace as NS
    from app import search as S
    import primp

    class FakeClient:
        def __init__(self, *a, **k): pass
        def get(self, url, params=None, cookies=None):
            FakeClient.cookies = cookies
            return FakeClient.res

    orig, calls = primp.Client, []
    primp.Client = FakeClient
    try:
        # 1) 429 → Blocked, 재시도 없음
        FakeClient.res = NS(status_code=429, url="https://www.google.com/sorry/index", text="")
        orig_get = S._get
        def counting(params):
            calls.append(1)
            return orig_get(params)
        S._get = counting
        try:
            S.search_leg("ICN", "KIX", "2027-01-10", adults=2,
                         window=(dt.time(6), dt.time(13)), retries=3)
            assert False, "차단인데 예외가 없다"
        except S.Blocked as e:
            assert "429" in e.why
        assert len(calls) == 1, f"차단을 {len(calls)}번 두드렸다"
        S._get = orig_get
        # 2) 200이지만 확인 페이지 → Blocked
        FakeClient.res = NS(status_code=200, url="https://www.google.com/travel/flights",
                            text="<html>Our systems have detected unusual traffic</html>")
        try:
            S._get({})
            assert False
        except S.Blocked:
            pass
        # 3) 정상 결과 페이지는 통과 (데이터 블록 ds:1이 있으면 문구가 있어도 정상)
        FakeClient.res = NS(status_code=200, url="https://www.google.com/travel/flights",
                            text="<script class=\"ds:1\">captcha-free</script>")
        assert "ds:1" in S._get({})
    finally:
        primp.Client = orig
        S._get = orig_get if 'orig_get' in dir() else S._get
    kinds = S.error_kinds()
    assert kinds.get("차단 HTTP 429", 0) >= 1 and kinds.get("차단 확인페이지", 0) >= 1, kinds

    # 4) 상태줄·실패 알림에 차단이 원인으로 보인다
    cfg = load()
    st = State.__new__(State)
    st.legs, st.baselines, st.alerts_sent, st.time_hist = {}, {}, {}, {}
    st.naver_legs, st.rt_prices = {}, {}
    st.meta = {"last_run": {"legs": 40, "legs_ok": 0, "failed": 40, "blocked": 12, "skipped": 280},
               "last_errors": {"kinds": {"차단 HTTP 429": 12}},
               "recent_runs": [{"at": "x", "attempted": 40, "failed": 40}] * 3}
    s = engine.run_status(cfg, st, [])
    assert "구글 차단 12·중단 280" in s, s
    msg = engine.failure_alert_needed(cfg, st)
    assert msg and "차단 HTTP 429 12" in msg and "코드 문제 아님" in msg, msg
    # 5) main이 연속 차단에서 멈추고, 멈추면 왕복 확인도 건너뛴다
    import pathlib
    body = (pathlib.Path(__file__).resolve().parent.parent / "main.py").read_text()
    assert 'brk["streak"] >= cfg.block_stop_after' in body
    assert 'if brk["stop"]:\n            return leg, None, "skip"' in body
    # v2.65: 차단이 아닌 실패도 연속이면 멈춘다 · 검색 시간 상한 · 요청 타임아웃
    assert 'if isinstance(err, (NoFlightData, NoResultBlock, Transient)):' in body
    assert 'state.record_leg(leg.key, price=None)' not in body, '못 믿을 응답으로 가격을 지우면 안 된다 (v2.70)'
    assert '_time.monotonic() - _t0 > _budget' in body
    assert 'engine.order_legs(cfg, state, legs, today)' in body
    assert cfg.search_budget_min * 60 + 15 * 60 + cfg.naver_budget_min * 60 < 72 * 60
    import inspect
    assert "timeout=REQUEST_TIMEOUT" in inspect.getsource(S._get)
    print("OK 구글 차단: 감지 · 재시도 안 함 · 연속이면 중단 · 원인 기록")


def test_no_result_block_diag():
    """응답에 결과 블록(ds:1)이 없을 때 (v2.66, 12/17 실제 실패).

    - class 없이 `AF_initDataCallback({key: 'ds:1'`만 있으면 그걸 찾아 읽는다
    - 아예 없으면 분명한 오류(NoResultBlock) + 진단 요약을 남긴다
    """
    import json as _json
    from app import gparse as G, search as S
    payload = [None, None, None, [[]]]
    html = ("<html><head><title>Google Flights</title></head><body>"
            "<script nonce=\"x\">AF_initDataCallback({key: 'ds:1', hash: '1', data:"
            + _json.dumps(payload) + ", sideChannel: {}});</script></body></html>")
    assert G.extract_payload(html) == payload            # class 없어도 찾는다
    bad = "<html><head><title>Something else</title></head><body>hi</body></html>"
    assert G.extract_payload(bad) is False
    S._diag_pages.clear()
    try:
        S._parse_both(bad)
        assert False, "결과 블록이 없는데 통과했다"
    except S.NoResultBlock:
        pass
    d = S.diag_pages()
    assert d and d[0]["title"] == "Something else" and d[0]["has_ds1_text"] is False, d
    print("OK 결과 블록 없음: class 없는 스크립트도 탐색 · 진단 요약 저장")


def test_new_format_scan():
    """ds:1 없이 ds:0만 온 새 형식 페이지에서 항공편 목록을 찾아 읽는다 (v2.67).

    12/22 진단: 실패 응답 3/3이 ds:0 하나만 있는 1.36MB 페이지. 목록 위치를
    박지 않고 '항공편 목록처럼 생긴 노드'를 찾는다.
    """
    import json as _json
    from app import gparse as G, search as S
    seg = [None, None, None, "ICN", "Incheon", "Kansai", "KIX", None, [6, 55],
           None, [9, 0], 125, None, None, None, None, None, "A350", None, None,
           [2026, 8, 25], [2026, 8, 25]]
    it1 = [["OZ", ["Asiana Airlines"], [seg]], [[None, 412000]]]
    seg2 = list(seg); seg2[8] = [10, 5]
    it2 = [["KE", ["Korean Air"], [seg2]], [[None, 398000]]]
    # 엉뚱한 곳에 숨긴다 + 미끼(공항 코드가 아닌 목록)
    data = [["meta", [1, 2, 3]], None, [[None, [["x", ["y"], [["a"]]], [[None, 5]]]]],
            [None, [None, [[it1, it2]]]]]
    html = ("<html><script class=\"ds:0\" nonce=\"n\">AF_initDataCallback({key: 'ds:0', "
            "hash: '1', data:" + _json.dumps(data) + ", sideChannel: {}});</script></html>")
    assert G.extract_payload(html) is False                 # ds:1은 없다
    got = S._parse_both(html)
    assert got and sorted(i.price for i in got) == [398000, 412000], got
    assert got[0].flights[0].from_airport.code == "ICN"
    # 진단에 블록 생김새가 남는다
    shape = G.block_shape(html)["ds:0"]
    assert shape["code_paths"] and shape["code_paths"][0][1] == "ICN", shape
    print("OK 새 형식(ds:0만): 항공편 목록 탐색 · 진단에 블록 생김새")


def _fake_result_page():
    import json as _j
    seg = [None, None, None, "ICN", "Incheon", "Kansai", "KIX", None, [9, 30], None, [11, 0], 90,
           None, None, None, None, None, "A321", None, None, [2027, 1, 10], [2027, 1, 10]]
    it = [["7C", ["Jeju Air"], [seg]], [[None, 123000]]]
    return ('<script class="ds:1">AF_initDataCallback({key:1, data:'
            + _j.dumps([None, None, None, [[it]]]) + ', sideChannel:{}});</script>')


def test_page_retry_and_verifying():
    """쓸 수 없는 응답은 한 번만 더 요청하고, 이어지면 모두 함께 쉰다 (v2.68 → v2.70)."""
    from types import SimpleNamespace as NS
    from app import search as S
    import primp, time as _t
    good = _fake_result_page()
    shell = '<html><title>Google Flights</title><script class="ds:0">x</script></html>'
    empty = '<script class="ds:1">AF_initDataCallback({key:1, data:[null,null,null,null], sideChannel:{}});</script>'
    U = "https://www.google.com/travel/flights"
    ver = NS(status_code=200, url="https://www.google.com/sgsync?url=x", text="Verifying...")
    seq = []

    class FakeClient:
        def __init__(self, *a, **k): pass
        def get(self, url, params=None, cookies=None):
            return seq.pop(0)

    orig = primp.Client, S.PAGE_BACKOFF, S.GATE_PAUSES
    primp.Client, S.PAGE_BACKOFF, S.GATE_PAUSES = FakeClient, (0,), (0.2, 0.4)
    S.gate_reset()
    try:
        seq[:] = [ver, NS(status_code=200, url=U, text=good)]
        assert S._fetch_page({}) == good and not seq
        seq[:] = [ver, ver]
        try:
            S._fetch_page({}); assert False
        except S.Transient:
            pass
        assert not seq, "요청은 최대 2번"
        # 블록은 있는데 목록이 빈 응답: 다리는 '모름'(NoFlightData)이고 요청은 4번을 넘지 않는다
        seq[:] = [NS(status_code=200, url=U, text=empty)] * 10
        try:
            S.search_leg("ICN", "KIX", "2027-01-10", adults=2,
                         window=(dt.time(6), dt.time(13)), retries=2)
            assert False
        except S.NoFlightData:
            pass
        assert 10 - len(seq) <= 4, f"다리 하나에 요청 {10 - len(seq)}번"
        # 막힌 응답이 이어지면 쉰다 → 정상 응답이 오면 풀린다
        before = S.gate_stats()["pauses"]
        seq[:] = [NS(status_code=200, url=U, text=shell)] * 8 + [NS(status_code=200, url=U, text=good)]
        S.gate_reset()
        for _ in range(4):
            S._fetch_page({})
        assert S.gate_stats()["pauses"] == before + 1
        t0 = _t.monotonic()
        assert S._fetch_page({}) == good
        assert _t.monotonic() - t0 > 0.1, "쉬지 않고 바로 두드렸다"
        assert S._gate["bad"] == 0 and S._gate["level"] == 0
        # 상한에 닿으면 실패가 아니라 DeadlineReached
        S.gate_reset(_t.monotonic() - 1)
        try:
            S._fetch_page({}); assert False
        except S.DeadlineReached:
            pass
    finally:
        primp.Client, S.PAGE_BACKOFF, S.GATE_PAUSES = orig
        S.gate_reset()
    print("OK 요청 제한 대응: 재요청 1번 · 이어지면 함께 쉼 · 풀리면 재개")


def test_naver_intl():
    """네이버 국제선 왕복: 실물 줄 해석 → 조건 → 저장 → 조합 → 화면 (v2.71)."""
    from app import naver as NV, naver_intl as NI, notify, search as S
    cfg = load()
    NV.set_allow_card_condition(cfg.naver_card_condition)
    today = dt.date.today()
    r = next(x for x in cfg.routes if x.origin == "ICN" and x.destination == "HKG")
    late = "홍콩익스프레스 | 09:40ICN | 12:30HKG | 직항, 03시간 50분 | 21:00HKG | 01:40ICN | +1일 | 직항, 03시간 40분 | 성인/모든 결제수단 | 왕복 | 200,000 | 원~"
    good = "홍콩익스프레스 | 09:40ICN | 12:30HKG | 직항, 03시간 50분 | 16:00HKG | 20:30ICN | 직항, 03시간 30분 | 성인/모든 결제수단 | 왕복 | 260,000 | 원~"
    other = good.replace("20:30ICN", "20:30GMP").replace("260,000", "150,000")
    best, seen = NI.choose(cfg, r, [late, other, good])
    assert best["price"] == 260_000 and best["card_cond"] is False, best
    assert any("+1" in s for s in seen)
    # 시간창 안에서 떠나도 자정을 넘겨 오면 탈락, 익일 허용 노선(발리)만 통과
    over = good.replace("16:00HKG | 20:30ICN |", "18:30HKG | 00:10ICN | +1일 |").replace("260,000", "100,000")
    b2, s2 = NI.choose(cfg, r, [over, good])
    assert b2["price"] == 260_000 and "18:30(+1)" in s2, (b2, s2)
    nd = next(x for x in cfg.routes if x.next_day_ok)
    w = cfg.effective_window(nd.key, "ret")
    h = f"{w[1]:%H}:00"
    ow_ = f"{cfg.effective_window(nd.key, 'out')[0]:%H}:30"
    row = (f"제주항공 | {ow_}{nd.origin} | 20:00{nd.destination} | 직항, 07시간 10분 | {h}{nd.destination} | "
           f"07:30{nd.origin} | +1일 | 직항, 07시간 00분 | 성인/모든 결제수단 | 왕복 | 500,000 | 원~")
    assert NI.choose(cfg, nd, [row])[0], (w, row)
    # 실제 전체 후보: 도시×월을 섞어 앞부분만 봐도 모든 묶음이 들어온다
    jobs = NI.plan(cfg, {}, today)
    assert len(jobs) == len(NI.candidates(cfg, today)) == len({NI.key_of(a.key, b, c) for a, b, c in jobs})
    units = {(engine._seoul_group(cfg, a), b.strftime("%Y-%m")) for a, b, _ in jobs}
    head = {(engine._seoul_group(cfg, a), b.strftime("%Y-%m")) for a, b, _ in jobs[:len(units)]}
    assert head == units
    # 수집: 0행은 이전 값을 지우지 않고, 연속 0행이면 멈춘다
    dep = next(b for a, b, c in jobs if a.key == r.key and c == cfg.trip_nights[0])
    known: dict = {}
    k = NI.key_of(r.key, dep, cfg.trip_nights[0])
    assert NI.record(known, k, cfg, best, [], True) == "가격"
    assert known[k]["price"] == 260_000 * cfg.adults
    assert NI.record(known, k, cfg, None, [], False) == "모름" and known[k]["price"]
    NI.REST_SEC, _rs = 0, NI.REST_SEC
    st_ = NI.collect(cfg, {}, today, 9999, (0, 0), reader=(lambda *a: {"rows": []}, lambda: None))
    NI.REST_SEC = _rs
    assert st_["asked"] == NI.STOP_AFTER_EMPTY + 3 and st_["ok"] == 0 and st_["diag"]
    # 조합: 구글 다리가 하나도 없어도 만들어지고, 네이버 링크로 나간다
    st = State.__new__(State)
    st.legs, st.meta, st.naver_legs, st.rt_prices, st.naver_rt = {}, {}, {}, {}, known
    cs = engine.build_combos(cfg, st, today)
    assert [c.key for c in cs] == [k] and cs[0].pay == 260_000 * cfg.adults
    txt = "\n".join(notify.entry_lines(cfg, cs[0]))
    assert "flight.naver.com" in txt and "google" not in txt and "260,000" in txt, txt
    assert "09:40" in txt and "16:00" in txt
    assert engine.verify_pool(cfg, cs) == []      # 이미 왕복 총액이라 다시 묻지 않는다
    # 같은 조합의 구글 값이 있으면 더 비싸도 구글 (국제선은 구글이 기준, v2.72)
    for x, d_ in (("out", dep), ("ret", dep + dt.timedelta(days=cfg.trip_nights[0]))):
        st.record_leg(f"{r.key}|{x}|{d_.isoformat()}", price=400_000, airline="Jeju Air",
                      dep_time="09:00" if x == "out" else "16:00", arr_time="20:00", carrier="7C")
    both = [c for c in engine.build_combos(cfg, st, today) if c.key == k]
    assert len(both) == 1 and both[0].pay == 800_000 and both[0].out_leg.get("source") != "naver"
    st.legs = {}
    # 오래된 값은 쓰지 않는다
    known[k]["at"] = NI._iso_ago(24 * cfg.naver_rt_fresh_days + 1)
    assert engine.build_combos(cfg, st, today) == []
    # 구글: 드문드문 성공해도 비율로 접고, 다음 실행에서 다시 연다
    S.gate_reset(None)
    for i in range(S.RATE_AFTER):
        S._gate_note(i % 6 == 0)
    assert S.google_shut()
    S.gate_reset(None)
    for i in range(60):
        S._gate_note(i % 5 != 0)
    assert not S.google_shut()
    S.gate_reset(None)
    print("OK 네이버 국제선: 조건·저장·조합·링크 · 0행이면 유지·중단 · 구글 비율 포기")


def test_google_browser_reading():
    """크롬으로 연 구글 화면 읽기 (v2.72): 데이터 블록 · 검색 응답 · 화면 카드 · 엉뚱한 결과 거르기."""
    import json as _j
    from app import gbrowser as GB, search as S
    def fl(o, d, h, p, day=10):
        return [["7C", ["Jeju Air"], [[None, None, None, o, "x", "y", d, None, [h, 30], None,
                [h + 2, 50], 90, None, None, None, None, None, "A", None, None,
                [2027, 1, day], [2027, 1, day]]]], [[None, p]]]
    pl = [None, None, [[fl("ICN", "KIX", 9, 400_000), fl("ICN", "KIX", 11, 450_000)]], [[fl("ICN", "KIX", 15, 300_000),
                                                         fl("ICN", "KIX", 9, 400_000)]]]
    html = ("<script class='ds:1'>AF_initDataCallback({key: 'ds:1', data:" + _j.dumps(pl)
            + ", sideChannel: {}});</script>")
    it = GB.items_from_html(html)
    assert sorted(x.price for x in it) == [300_000, 400_000, 450_000]          # 두 칸 합치고 중복 제거
    from app.gparse import parse_tolerant
    assert len(parse_tolerant(html)) == 3
    rpc = ")]}'\n\n99\n" + _j.dumps([["wrb.fr", None, _j.dumps(pl)]]) + "\n25\n[[\"di\",9]]"
    assert len(GB.items_from_rpc(rpc)) == 3
    assert GB.items_from_rpc(")]}'\n" + _j.dumps([["wrb.fr", None, None, None, None, [13]]])) is None
    J = lambda date="2027-01-10", d="KIX": GB.Job("k", "u", "ICN", d, date)
    assert GB.matches(it, J()) and not GB.matches(it, J("2027-01-11")) and not GB.matches(it, J(d="NRT"))
    card = "9:05\u202fAM\n–\n10:55 AM\nJeju Air\n1 hr 50 min\nICN–KIX\nNonstop\n₩410,000"
    late = "6:30 PM\n–\n12:20 AM+1\nPeach\n2 hr\nICN–KIX\nNonstop\n₩310,000"
    home = "Osaka\nICN–KIX\nNonstop\nfrom ₩200,000"
    c = GB.items_from_cards([card, late, home, card.replace("KIX", "NRT")], "ICN", "KIX", "2027-01-10")
    assert [(x.price, x.airlines[0]) for x in c] == [(410_000, "Jeju Air"), (310_000, "Peach")]
    from types import SimpleNamespace as NS
    leg = NS(origin="ICN", dest="KIX", date=dt.date(2027, 1, 10))
    full = (dt.time(0), dt.time(23, 59))
    S.set_excluded_airlines(["MM", "PEACH"])
    best, sure = S.pick_leg(c, leg, window=full)
    assert sure and best.price == 410_000 and best.dep_time == "09:05"
    S.set_excluded_airlines([])
    assert S.pick_leg(c, leg, window=full, same_day=True)[0].price == 410_000      # 익일 도착 탈락
    c[0].flights = c[0].flights * 2
    c[1].flights = c[1].flights * 2
    assert S.pick_leg(c, leg, window=full) == (None, False)      # 직항 조건이 무시된 응답은 안 믿는다
    assert S.pick_roundtrip(it, (dt.time(6), dt.time(13))) == 400_000
    r: dict = {}
    import main as M
    assert M._gb_ratio(r, "dom", 50, 100) is False and M._gb_ratio(r, "inline", 50, 100)
    assert r["dom"] == [0.5]
    assert "/travel/flights/search?tfs=" in GB.search_url("abc")
    print("OK 구글 크롬 읽기: 세 경로 · 노선·날짜 대조 · 익일·제외 항공사 · 절반값 방지")


def test_google_waits_until_open():
    """닫혀 있으면 한 탭으로 드문드문, 열리면 두 탭으로, 다시 닫히면 다시 기다린다 (v2.76)."""
    import asyncio, types
    from app import gbrowser as GB
    keep = {k: getattr(GB, k) for k in ("read_page", "_open", "GAP", "CLOSED_GAP", "WAIT_SEC", "IDLE")}
    mods = {k: sys.modules.get(k) for k in ("playwright", "playwright.async_api")}

    class PW:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
    fake = types.ModuleType("playwright.async_api")
    fake.async_playwright = PW
    sys.modules["playwright"], sys.modules["playwright.async_api"] = types.ModuleType("playwright"), fake
    live = {"now": 0, "max_closed": 0, "max_open": 0, "n": 0}

    class Ctx:
        async def new_page(self): return types.SimpleNamespace(url="")

    class Br:
        async def close(self): pass

    async def op(*a): return Br(), Ctx()

    async def rp(page, job, wait_sec=None):
        live["n"] += 1
        opened = 31 <= live["n"] <= 90          # 앞 30쪽은 닫힘 → 60쪽 열림 → 닫힘
        live["now"] += 1
        await asyncio.sleep(0.002)
        k = "max_open" if 40 <= live["n"] <= 85 else "max_closed" if live["n"] <= 30 else None
        if k:
            live[k] = max(live[k], live["now"])
        live["now"] -= 1
        if live["n"] == 140:
            raise GB.CheckPage("사람 확인 화면")
        return ([1], "inline", {}) if opened else (None, "첫 화면", {})
    try:
        GB.read_page, GB._open, GB.GAP, GB.CLOSED_GAP, GB.WAIT_SEC, GB.IDLE = rp, op, (0, 0), (0.001,), 1, 0.0005
        st = GB.run([GB.Job(str(i), "u", "A", "B", "d") for i in range(300)], lambda *a: True, 60, tabs=2)
    finally:
        for k, v in keep.items():
            setattr(GB, k, v)
        for k, v in mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    assert st.ok == 60, st.as_meta()                  # 30쪽 허탕에도 포기하지 않았다
    assert [p[1] for p in st.phases] == ["닫힘", "열림", "닫힘", "닫힘"], st.phases
    assert live["max_closed"] == 1 and live["max_open"] == 2, live
    assert st.stopped.startswith("중단") and live["n"] <= 141     # 사람 확인이 뜨면 바로 멈춘다
    # 몫을 쓰고 닫히면 물러난다 (v2.79)
    import inspect
    src = inspect.getsource(GB._run)
    assert "stop_on_close and st.ok >= stop_on_close" in src
    # 요청 방식은 문을 닫아 두면 한 건도 나가지 않는다
    from app import search as S
    S.gate_reset(None); S.gate_shut()
    old, S._get = S._get, lambda *a, **k: (_ for _ in ()).throw(AssertionError("요청이 나갔다"))
    try:
        S.search_leg("ICN", "KIX", "2027-01-10", adults=2, window=(dt.time(0), dt.time(23, 59)))
        assert False
    except S.DeadlineReached:
        pass
    finally:
        S._get = old
        S.gate_reset(None)
    print("OK 구글 기다리기: 닫힘=한 탭 · 열림=두 탭 · 포기 안 함 · 사람 확인이면 중단")


def test_dead_route_never_blocks_queue():
    """원래 안 되는 노선이 줄 맨 앞에 몰려도 나머지를 읽는다 (v2.78). 12/31 세 실행이 0건이던 원인."""
    import asyncio, types
    from app import gbrowser as GB
    keep = {k: getattr(GB, k) for k in ("read_page", "_open", "GAP", "CLOSED_GAP", "WAIT_SEC", "IDLE", "RETRY_AFTER")}
    mods = {k: sys.modules.get(k) for k in ("playwright", "playwright.async_api")}

    class PW:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass

    class Ctx:
        async def new_page(self): return types.SimpleNamespace(url="")

    class Br:
        async def close(self): pass

    async def op(*a): return Br(), Ctx()

    async def rp(page, job, wait_sec=None):
        await asyncio.sleep(0)
        if job.key.startswith("dead"):
            return None, "구글 화면 오류", {}
        if job.key.startswith("none"):
            return [], GB.NONE, {}
        return [1], "inline", {}
    fake = types.ModuleType("playwright.async_api")
    fake.async_playwright = PW
    sys.modules["playwright"], sys.modules["playwright.async_api"] = types.ModuleType("playwright"), fake
    got, bad = [], []
    try:
        (GB.read_page, GB._open, GB.GAP, GB.CLOSED_GAP, GB.WAIT_SEC, GB.IDLE, GB.RETRY_AFTER) = (
            rp, op, (0, 0), (0.0001,), 1, 0.0001, 0)
        names = [f"dead{i}" for i in range(20)] + ["none1", "none2"] + [f"good{i}" for i in range(80)]
        st = GB.run([GB.Job(n, "u", "A", "B", "d") for n in names],
                    lambda j, it, src: got.append((j.key, src, len(bad))) or True, 60, tabs=2,
                    on_fail=lambda j, why: bad.append(j.key))
    finally:
        for k, v in keep.items():
            setattr(GB, k, v)
        for k, v in mods.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    assert st.ok == 80 and st.none == 2, st.as_meta()
    assert len(set(bad)) == 20 and st.stopped == "다 봄"
    assert ("none1", GB.NONE) in [g[:2] for g in got]
    # 안 되는 20건을 한 번씩만 지나고 바로 되는 것으로 (같은 것을 되묻지 않는다)
    assert next(n for k, _, n in got if k.startswith("good")) == 20, got[:4]

    # 줄 세우기: 운휴 노선은 빼고, 되는 노선이 서로 다르게 앞에, 운휴 확인은 한 건만
    cfg, today = load(), dt.date.today()
    s = State.__new__(State)
    s.legs, s.meta, s.naver_legs, s.rt_prices, s.naver_rt = {}, {}, {}, {}, {}
    legs = engine.all_legs(cfg, today)
    assert cfg.known_empty and not any(x.route.key in cfg.known_empty for x in legs)
    good = [x for x in legs if x.route.key in ("ICN-KIX", "ICN-FUK", "ICN-NRT")]
    for x in good:
        s.record_leg(x.key, price=200_000, airline="Jeju Air", dep_time="09:00", arr_time="11:00", carrier="7C")
    q = engine.google_queue(cfg, s, legs, today)
    head = [(x.route.key, x.direction) for x in q[:6]]
    assert len(set(head)) == 6 and {k for k, _ in head} == {"ICN-KIX", "ICN-FUK", "ICN-NRT"}, head
    assert sum(x.route.key in cfg.known_empty for x in q) == len(cfg.known_empty)
    assert len(q) == len({x.key for x in q}) == len(legs) + len(cfg.known_empty)
    # 못 읽은 것은 시도 시각이 찍혀 다음 줄에서 뒤로 간다
    first = engine.order_legs(cfg, s, [x for x in legs if x not in good], today)[0]
    s.mark_tried(first.key)
    assert engine.order_legs(cfg, s, [x for x in legs if x not in good], today)[0].key != first.key
    print("OK 안 되는 노선: 줄을 막지 않음 · '편 없음'은 답으로 · 운휴는 한 건만 확인")


def test_roundtrip_share_and_naver_hint():
    """왕복 확인이 굶지 않는다 · 싼 순위부터 묻는다 · 네이버 참고값 (v2.79)."""
    from app import notify as N
    import main as M
    cfg, today = load(), dt.date.today()
    # 한 몫(240건) 안에 왕복이 80건 넘게 들어간다, 앞 6건은 편도
    mixed = engine.mix_jobs([f"L{i}" for i in range(900)], [f"R{i}" for i in range(300)])
    assert all(x[0] == "L" for x in mixed[:6]) and len(set(mixed)) == 1200
    assert 80 <= sum(x[0] == "R" for x in mixed[:240]) <= 95
    assert engine.mix_jobs([], ["R1"]) == ["R1"] and engine.mix_jobs(["L1"], []) == ["L1"]

    rt = next(x for x in cfg.routes if x.key == "ICN-KIX")
    rt2 = next(x for x in cfg.routes if x.key == "ICN-FUK")
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    first = dt.date(2027, 2, 3)          # 수요일

    def mk(r, i, price, skew=1.0):
        o = {"price": int(price / (1 + skew)), "dep_time": "09:00", "arr_time": "11:00", "airline": "Jeju Air", "checked_at": now}
        b = {**o, "price": price - o["price"], "dep_time": "18:00", "arr_time": "20:00"}
        return engine.Combo(route=r, dep=first + dt.timedelta(days=i), nights=3, price=price, out_leg=o,
                            ret_leg=b, city=engine._seoul_group(cfg, r))
    cs = ([mk(rt, i, 400_000 + i * 10_000) for i in range(20)]
          + [mk(rt2, i, 900_000 + i * 10_000) for i in range(20)] + [mk(rt2, 21, 2_500_000, 9.0)])
    q = engine.verify_targets(cfg, cs)
    assert {c.price for c in q[:2]} == {400_000, 900_000}, [c.price for c in q[:4]]   # 도시마다 1등부터
    assert q[4].price == 2_500_000                                                     # 다섯 번째는 왜곡 큰 것
    # 못 읽은 왕복은 다음에 맨 앞을 막지 않는다
    st = State.__new__(State)
    st.legs, st.meta, st.naver_legs, st.rt_prices, st.naver_rt = {}, {}, {}, {}, {}
    M._rt_failed(st, q[0].key)
    q2 = M.rt_targets(cfg, st, cs)
    assert q2[0].key != q[0].key and q2[-1].key == q[0].key and len(q2) == len(q)
    # 기한 지난 왕복값이 제일 쌌던 것은 편도합이 비싸도 먼저 다시 본다
    old = cs[15]
    st.rt_prices[old.key] = {"price": 300_000, "at": "2026-12-01T00:00:00+00:00"}
    assert old in M.rt_targets(cfg, st, cs)[:2]
    st.rt_prices.clear()
    old.rt_last = None
    # 네이버로 대볼 것: 도시×월마다 두 개, 이틀 안에 본 것은 뺀다
    jobs = engine.naver_check_jobs(cfg, st, cs, today)
    assert len(jobs) == 4 and {j[0].key for j in jobs[:2]} == {"ICN-KIX", "ICN-FUK"}
    from app.naver_intl import key_of
    k = key_of(*[jobs[0][0].key, jobs[0][1], jobs[0][2]])
    st.naver_rt[k] = {"tried_at": now, "at": now, "price": 300_000, "card_cond": True, "airline": "x",
                      "out_dep": "09:00", "out_arr": "11:00", "ret_dep": "18:00", "ret_arr": "20:00"}
    assert len(engine.naver_check_jobs(cfg, st, cs, today)) == 3
    # 표시: 싸면 밑줄 하나, 순위·가격은 구글 그대로
    c = next(x for x in cs if x.key == k)
    plain = "\n".join(N.entry_lines(cfg, c))
    assert "↳" not in plain
    engine.merge_naver_rt(cfg, st, cs, today)
    txt = "\n".join(N.entry_lines(cfg, c))
    assert "↳" in txt and "네이버 150,000" in txt and "카드조건" in txt and c.pay != 300_000, txt
    c.naver = {**c.naver, "price": int(c.pay * 0.99)}
    assert "↳" not in "\n".join(N.entry_lines(cfg, c))
    print("OK 왕복 몫 보장 · 싼 순위부터 · 못 읽은 왕복은 뒤로 · 네이버 참고값")


def test_top_refresh_and_age():
    """고정판 상위 것을 매 실행 먼저 다시 본다 · 오래된 값엔 시각 표시 · 잦은 예약은 쉰다 (v2.80)."""
    from app import notify as N
    import main as M
    cfg, today = load(), dt.date.today()
    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda h: (now - dt.timedelta(hours=h)).isoformat(timespec="seconds")
    legs = engine.all_legs(cfg, today)
    rt = next(x for x in cfg.routes if x.key == "ICN-KIX")
    days = [x.date for x in legs if x.route.key == rt.key and x.direction == "out"
            and x.date.month == 2 and (x.date + dt.timedelta(days=3)).month == 2][:5]

    def mk(d, price, h, **kw):
        o = {"price": price // 2, "dep_time": "09:00", "arr_time": "11:00", "airline": "Jeju Air", "checked_at": ago(h)}
        return engine.Combo(route=rt, dep=d, nights=3, price=price, out_leg=o,
                            ret_leg={**o, "dep_time": "18:00", "arr_time": "20:00"},
                            city=engine._seoul_group(cfg, rt), **kw)
    cs = [mk(days[0], 400_000, 30), mk(days[1], 600_000, 30, rt_price=420_000, rt_at=ago(20)),
          mk(days[2], 440_000, 1), mk(days[3], 460_000, 50)]
    fl, fr = engine.top_refresh(cfg, cs, legs)
    assert [x.key for x in fl] == [f"ICN-KIX|out|{days[0]}", f"ICN-KIX|ret|{days[0] + dt.timedelta(days=3)}"]
    assert fr == [cs[1]]                    # 왕복이 싼 것은 왕복으로, 방금 본 3등과 4등은 안 본다
    assert sum(map(len, engine.top_refresh(cfg, cs, legs, cap=1))) <= 2
    age = lambda c: "\n".join(N.entry_lines(cfg, c))
    assert "30시간 전" in age(cs[0]) and "20시간 전" in age(cs[1]) and "2일 전" in age(cs[3])
    assert "전" not in age(cs[2]).replace("오전", "")
    # 둘째 몫은 왕복 위주
    m = engine.mix_jobs(["L"] * 70, ["R"] * 70, head=0, n_leg=2, n_rt=5)[:70]
    assert m.count("R") == 50
    # 예약 간격
    meta = {"last_end": ago(1)}
    assert M.too_soon(meta, "schedule") and not M.too_soon(meta, "workflow_dispatch")
    assert not M.too_soon({"last_end": ago(2)}, "schedule") and not M.too_soon({}, "schedule")
    print("OK 상위 먼저 갱신 · 값 나이 표시 · 둘째 몫 왕복 위주 · 예약 간격")


def test_no_false_failure_alert():
    """하루 안에 제대로 읽은 실행이 있으면 실패 경보를 보내지 않는다 (v2.76)."""
    cfg = load()
    st = State.__new__(State)
    now = dt.datetime.now(dt.timezone.utc)
    runs = [{"at": "x", "attempted": 24, "failed": 24}] * 5
    st.meta = {"recent_runs": list(runs), "last_good_run": (now - dt.timedelta(hours=20)).isoformat()}
    assert engine.failure_alert_needed(cfg, st) is None and "last_failure_alert" not in st.meta
    st.meta["last_good_run"] = (now - dt.timedelta(hours=25)).isoformat()
    assert "실패" in engine.failure_alert_needed(cfg, st)
    print("OK 실패 경보: 하루 안에 성공이 있으면 조용히")


def test_gitsync():
    """대기 중 다른 실행이 저장했을 때: 최신으로 옮겨 새 코드로 재시작 · 충돌은 이번 값 (v2.75)."""
    import os, shutil, subprocess, tempfile
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    w = tempfile.mkdtemp()
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GITHUB_ACTIONS": "true"}
    env.pop("FPA_SYNCED", None)

    def g(*a, d):
        r = subprocess.run(["git", *a], cwd=d, env=env, capture_output=True, text=True)
        assert r.returncode == 0, (a, r.stderr)
        return r.stdout.strip()

    def put(d, name, s):
        os.makedirs(os.path.dirname(f"{d}/{name}"), exist_ok=True)
        open(f"{d}/{name}", "w").write(s)
    stub = ("import sys, os\nfrom app import gitsync\nif gitsync.prepare():\n"
            "    os.execv(sys.executable, [sys.executable, *sys.argv])\nprint('%s', open('data/a.json').read())\n")
    try:
        g("init", "-q", "--bare", "-b", "main", "o.git", d=w)
        g("clone", "-q", "o.git", "a", d=w)
        a, b = f"{w}/a", f"{w}/b"
        g("checkout", "-q", "-B", "main", d=a)
        put(a, "main.py", stub % "옛코드")
        put(a, "app/__init__.py", "")
        shutil.copy(f"{root}/app/gitsync.py", f"{a}/app/gitsync.py")
        put(a, "data/a.json", "1")
        g("add", "-A", d=a); g("commit", "-qm", "1", d=a); g("push", "-q", "origin", "main", d=a)
        g("clone", "-q", "o.git", "b", d=w)
        put(a, "main.py", stub % "새코드")
        put(a, "data/a.json", "2")
        g("commit", "-qam", "2", d=a); g("push", "-q", "origin", "main", d=a)
        run = lambda: subprocess.run([sys.executable, "main.py"], cwd=b, env=env,
                                     capture_output=True, text=True).stdout.strip()
        assert run() == "새코드 2"          # 옮기고 → 새 코드로 → 최신 데이터
        assert run() == "새코드 2"          # 이미 최신이면 그대로
        put(a, "data/a.json", "3")
        g("commit", "-qam", "3", d=a); g("push", "-q", "origin", "main", d=a)
        put(b, "data/a.json", "9")
        g("commit", "-qam", "9", d=b); g("pull", "-q", "--rebase", d=b)
        assert open(f"{b}/data/a.json").read() == "9"      # 충돌하면 이번 실행 값
    finally:
        shutil.rmtree(w, ignore_errors=True)
    print("OK 대기한 실행: 최신으로 옮겨 재시작 · 저장 충돌은 이번 값으로")


def test_audit_rules():
    """규칙을 하나씩 어긴 조합이 전부 걸러지는가 (v2.74)."""
    from dataclasses import replace
    cfg, today = load(), dt.date.today()
    route = next(x for x in cfg.routes if x.origin == "ICN" and x.destination == "HKG")
    dep = today + dt.timedelta(days=1)
    while engine.is_excluded_departure(cfg, dep):
        dep += dt.timedelta(days=1)
    ow, rw = cfg.effective_window(route.key, "out"), cfg.effective_window(route.key, "ret")
    at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    o = {"price": 1, "airline": "Jeju Air", "carrier": "7C", "dep_time": f"{ow[0]:%H:%M}", "arr_time": "12:00", "checked_at": at}
    b = {**o, "dep_time": f"{rw[0]:%H:%M}", "arr_time": "23:00"}
    good = engine.Combo(route=route, dep=dep, nights=cfg.trip_nights[0], price=2, out_leg=o, ret_leg=b,
                        city=engine._seoul_group(cfg, route))
    assert engine.audit_rules(cfg, [good], today) == ([good], {})
    sunday = dep + dt.timedelta(days=(6 - dep.weekday()) % 7)
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=9)).isoformat()
    for name, c in (("기간", replace(good, dep=today)), ("출발 요일", replace(good, dep=sunday)),
                    ("박수", replace(good, nights=2)), ("시간대", replace(good, out_leg={**o, "dep_time": "23:30"})),
                    ("자정 넘김", replace(good, ret_leg={**b, "arr_time": "00:40"})),
                    ("제외 항공사", replace(good, out_leg={**o, "carrier": "MM"})),
                    ("오래된 값", replace(good, ret_leg={**b, "checked_at": old}))):
        ok, bad = engine.audit_rules(cfg, [c, good], today)
        assert ok == [good] and bad.get(name) == 1, (name, bad)
    assert all(x.date > today for x in engine.all_legs(cfg, today))
    print("OK 규칙 자동 점검: 7가지 위반 모두 걸러냄 · 오늘 출발 제외")


def test_fill_first():
    """조합이 없는 도시×월의 가는 편·오는 편 짝이 맨 앞으로 (v2.73)."""
    cfg, today = load(), dt.date.today()
    st = State.__new__(State)
    st.legs, st.meta, st.naver_legs, st.rt_prices, st.naver_rt = {}, {}, {}, {}, {}
    legs = [x for x in engine.all_legs(cfg, today)]
    out = engine.fill_first(cfg, st, legs, today)
    assert sorted(x.key for x in out) == sorted(x.key for x in legs)       # 빠지거나 겹치지 않는다
    keys = {x.key for x in out[:12]}
    a = out[0]
    assert a.direction == "out" and any(
        f"{a.route.key}|ret|{(a.date + dt.timedelta(days=n)).isoformat()}" in keys for n in cfg.trip_nights)
    unit = (engine._seoul_group(cfg, a.route), a.date.strftime("%Y-%m"))
    # 그 도시×월에 조합이 생기면 더는 앞세우지 않는다
    for x in out[:2]:
        st.record_leg(x.key, price=300_000, airline="Jeju Air",
                      dep_time="09:00" if x.direction == "out" else "16:00", arr_time="20:00", carrier="7C")
    assert any((c.city, c.dep.strftime("%Y-%m")) == unit for c in engine.build_combos(cfg, st, today))
    out2 = engine.fill_first(cfg, st, legs, today)
    n_units = len({(engine._seoul_group(cfg, x.route), x.date.strftime("%Y-%m")) for x in legs})
    assert unit not in {(engine._seoul_group(cfg, x.route), x.date.strftime("%Y-%m"))
                        for x in out2[:n_units] if x.direction == "out"}
    print("OK 빈 도시×월 먼저: 짝으로 앞세움 · 채워지면 뒤로")


def test_unsure_keeps_price_and_order():
    """못 믿을 응답이 가격을 지우지 않고, 먼 날짜도 차례가 온다 (v2.70)."""
    import json as _j, pathlib, tempfile
    cfg = load()
    st = State.__new__(State)
    st.legs, st.meta, st.naver_legs, st.rt_prices = {}, {}, {}, {}
    today = dt.date.today()
    legs = engine.all_legs(cfg, today)
    k = legs[0].key
    st.record_leg(k, price=100_000, dep_time="09:00")
    st.mark_tried(k)
    assert st.legs[k]["price"] == 100_000 and st.legs[k]["tried_at"]
    # 순서: 앞쪽 절반만 봐도 먼 날짜가 섞인다. 방금 시도한 다리는 자기 줄의 맨 뒤
    far = lambda x: x.date > today + dt.timedelta(days=cfg.attention_days)
    o = engine.order_legs(cfg, st, legs, today)
    assert len(o) == len(legs) and {x.key for x in o} == {x.key for x in legs}
    if sum(map(far, legs)) > 100:
        assert 90 <= sum(map(far, o[:200])) <= 110
    assert o[0].key != k
    # 확인된 '편 없음'만 빈 구간 경고·한 바퀴에 센다
    assert engine.empty_slots(cfg, st, today) == []
    assert engine.lap_progress(cfg, st, today) == (1, len(legs))
    # 복원: 잘못 지워진 것만, 확인된 '없음'은 건드리지 않고, 파일은 지운다
    a, b = legs[1].key, legs[2].key
    st.legs[a] = {"price": None, "checked_at": "2026-12-22T00:00:00+00:00"}
    st.record_leg(b, price=None)
    f = pathlib.Path(tempfile.mkdtemp()) / "r.json"
    e = {"price": 5, "checked_at": "2026-12-22T00:00:00+00:00"}
    f.write_text(_j.dumps({a: e, b: e}))
    assert st.restore_lost(f) == 1 and st.legs[a]["price"] == 5 and st.legs[b]["price"] is None
    assert not f.exists()
    print("OK 못 믿을 응답: 가격 유지 · 먼 날짜도 번갈아 · 지워진 가격 복원")


def test_crash_is_saved():
    """실행 중 예외가 나도 수집분·원인을 저장하고 정상 종료한다 (v2.69).

    12/22 실행이 62분 만에 X로 끝났는데 커밋이 안 돼 원인도 30분치 수집도 잃었다.
    """
    import os, importlib, sys as _sys
    _sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    M = importlib.import_module("main")
    saved = {}

    class FakeState:
        meta = {}
        def save(self):
            saved["meta"] = dict(self.meta)

    orig, env = M.main, os.environ.get("DRY_RUN")
    def boom():
        M._RUN["state"] = FakeState()
        raise ValueError("테스트 오류")
    M.main = boom
    os.environ["DRY_RUN"] = ""
    try:
        assert M._run_guarded() == 0
    finally:
        M.main = orig
        if env is None:
            os.environ.pop("DRY_RUN", None)
        else:
            os.environ["DRY_RUN"] = env
    c = saved["meta"]["last_crash"]
    assert c["error"] == "ValueError: 테스트 오류" and "boom" in c["trace"], c
    assert M.RUN_BUDGET_MIN <= 65
    print("OK 실행 중 예외: 원인·수집분 저장 후 정상 종료")


if __name__ == "__main__":
    main()
