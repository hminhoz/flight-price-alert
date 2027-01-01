"""항공권 최저가 알림 - 실행 진입점.

환경변수:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID  (필수, GitHub Secrets)
  SHARD_OVERRIDE  이번 실행이 담당할 샤드 강제 지정 (테스트용)
  DRY_RUN=1       텔레그램 전송 대신 콘솔 출력
  MAX_LEGS        이번 실행 검색 상한 (테스트용)
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import pathlib
import sys

from app import engine, notify
from app.search import (Blocked, DeadlineReached, NoFlightData, NoResultBlock,
                        SearchError, Transient, diag_pages, error_kinds,
                        gate_reset, gate_shut, gate_stats, google_shut,
                        polite_delay, pop_rejected, search_leg,
                        search_roundtrip)
from app.settings import load
from app.state import State

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# HTTP 클라이언트 소음 차단 (v1.37).
# primp/httpx 등이 요청마다 수백 글자짜리 구글 tfs URL을 통째로 찍는다.
# 432 leg 실행이면 이런 줄만 600개 넘어 로그가 수 MB가 되고, 정작 필요한
# 통계·진단 줄이 묻힌다. 로그를 통째로 복사하기도 어려워진다.
# 오류는 WARNING 이상이라 그대로 보인다. 되살리려면 아래 줄을 지울 것.
for _noisy in ("primp", "httpx", "httpcore", "urllib3", "requests",
               "urllib3.connectionpool"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

log = logging.getLogger("main")


_RUN = {"t0": None, "state": None}
SCHEDULE_GAP_H = 1.5     # 예약 실행은 앞 실행이 끝난 뒤 이만큼 지나야 돈다 (v2.80)
REST_MIN = 15           # 구글이 닫힌 뒤 물러나 있는 시간(분) (v2.79)
GOOD_RUN = 50           # 한 실행에서 이만큼 읽으면 제대로 된 실행 (v2.76)
RUN_BUDGET_MIN = 62     # 실행 전체 상한(분). 워크플로 제한 75분 − 준비·커밋 여유 (v2.69)


def _left_min() -> float:
    import time as _t
    return RUN_BUDGET_MIN - (_t.monotonic() - _RUN["t0"]) / 60 if _RUN["t0"] else RUN_BUDGET_MIN


def _gb_ratio(ratios: dict, src: str, new: int, old) -> bool:
    """직전 값과의 비율을 남긴다. 화면에서 읽은 값이 40% 넘게 싸면 믿지 않는다
    (1인 값을 2인 값으로 잘못 읽는 사고 방지)."""
    if not old:
        return True
    r = new / old
    ratios.setdefault(src, []).append(round(r, 2))
    return not (src == "dom" and r < 0.6)


def google_browser_legs(cfg, state, todo, stats, reserve_min: float = 26,
                        rts: list | None = None, front: tuple = ((), ()), second: bool = False):
    """편도 다리(+왕복 확인)를 크롬으로 조회해 state에 기록한다 (v2.72).

    reserve_min: 뒤에 남길 분. rts: 같은 몫 안에서 함께 물을 왕복 조합 (v2.79).
    front: 먼저 볼 (편도, 왕복) — 고정판 상위 것들 (v2.80). second: 쉬고 난 둘째 몫 —
    고정판 상위 중 새로 올라온 것과 왕복 위주.
    """
    from app import engine, gbrowser as GB, tfs as TFS
    from app.search import pick_leg, pop_rejected
    if not GB.prepare():
        st = GB.Stats()
        st.stopped = "브라우저 준비 실패"
        return st
    ratios: dict = {}
    def leg_job(x):
        return GB.Job(x.key, GB.search_url(TFS.build_tfs(
            [TFS.flight_data(x.date.isoformat(), x.origin, x.dest,
                             max_stops=0 if cfg.direct_only else None)],
            adults=cfg.adults, trip=2), cfg.currency), x.origin, x.dest, x.date.isoformat(), x)

    head = 2 if second else 6             # 맨 앞 몇 건은 구글이 되는지 재는 용도
    keys = {x.key for x in todo[:head]} | {x.key for x in front[0]} | {c.key for c in front[1]}
    jobs = ([leg_job(x) for x in todo[:head]]
            + engine.mix_jobs([leg_job(x) for x in front[0] if x.key not in {y.key for y in todo[:head]}],
                              [_rt_job(cfg, c) for c in front[1]], head=0)
            + engine.mix_jobs([leg_job(x) for x in todo if x.key not in keys],
                              [_rt_job(cfg, c) for c in rts or [] if c.key not in keys],
                              head=0, n_leg=2 if second else 5, n_rt=5 if second else 3))
    seen = {"leg": set(), "leg_ok": set(), "rt": set(), "rt_ok": set()}

    route_n: dict = {}

    def tally(leg, i):
        route_n.setdefault(f"{leg.route.key} {'가는편' if leg.direction == 'out' else '오는편'}",
                           [0, 0, 0])[i] += 1

    def on_fail(job, why):
        if isinstance(job.payload, engine.Combo):
            seen["rt"].add(job.key)
            _rt_failed(state, job.key)
            return
        seen["leg"].add(job.key)
        state.mark_tried(job.key)         # 다음 실행에서도 맨 앞을 막지 않게 (v2.78)
        tally(job.payload, 2)

    def on_items(job, items, src):
        kind = "rt" if isinstance(job.payload, engine.Combo) else "leg"
        seen[kind].add(job.key)
        good = (_rt_store(cfg, state, job.payload, items, src) if kind == "rt"
                else on_leg(job, items, src))
        if good:
            seen[kind + "_ok"].add(job.key)
        return good

    def on_leg(job, items, src):
        leg = job.payload
        if src == GB.NONE:
            tally(leg, 1)
            if (state.legs.get(leg.key) or {}).get("price"):
                state.mark_tried(leg.key)      # 있던 가격을 이 답 하나로 지우지는 않는다
            else:
                state.record_leg(leg.key, price=None, seen=[])   # 가격이 없던 건에만
            stats[leg.route.key][1] += 1
            return True
        pref = cfg.window_for(leg.route.key, leg.direction)
        wide = cfg.fallback_window_for(leg.route.key, leg.direction)
        best, sure = pick_leg(
            items, leg, window=wide or pref, preferred_window=pref if wide else None,
            direct_only=cfg.direct_only,
            same_day=(cfg.return_arrive_same_day and leg.direction == "ret"
                      and not leg.route.next_day_ok))
        if not sure:
            return False
        if best is None:
            state.record_leg(leg.key, price=None,
                             seen=pop_rejected(leg.origin, leg.dest, leg.date.isoformat()))
            stats[leg.route.key][1] += 1
            return True
        if not _gb_ratio(ratios, src, best.price, (state.legs.get(leg.key) or {}).get("price")):
            return False
        state.record_leg(leg.key, price=best.price, airline=best.airline,
                         dep_time=best.dep_time, arr_time=best.arr_time,
                         carrier=best.carrier, off_window=best.off_window)
        stats[leg.route.key][0] += 1
        tally(leg, 0)
        return True

    # 남길 시간: 왕복 확인 12 + 제주(네이버) 10 + 정리 4분
    st = GB.run(jobs, on_items, min(cfg.google_browser_max_min, _left_min() - reserve_min) * 60, tabs=cfg.google_tabs,
                prefer=state.meta.get("google_method", ""), on_fail=on_fail,
                stop_on_close=60 if second else 100)
    st.leg_asked, st.leg_ok = len(seen["leg"]), len(seen["leg_ok"])
    st.rt_asked, st.rt_ok = len(seen["rt"]), len(seen["rt_ok"])
    # 다른 노선은 되는데 혼자 계속 안 읽히는 노선은 숨기지 않고 상태줄에 적는다 (v2.78)
    if second:
        for k, v in (state.meta.get("google_routes") or {}).items():
            route_n[k] = [a + b for a, b in zip(v, route_n.get(k, [0, 0, 0]))]
    state.meta["google_routes"] = route_n
    state.meta["google_stuck"] = sorted(k for k, (a, b, c) in route_n.items()
                                        if st.ok >= 30 and c >= 6 and not a and not b)
    if st.ok:
        state.meta["google_method"] = st.method
    state.meta["google_ratio"] = {k: {"n": len(v), "mid": sorted(v)[len(v) // 2]}
                                  for k, v in ratios.items()}
    return st


def http_canary(cfg, legs, n: int = 3) -> bool:
    """요청 방식이 되살아났는지 실행 끝에 3건만 본다. 2건 이상 되면 다음 실행부터 다시 쓴다 (v2.76)."""
    import time as _t
    ok = 0
    gate_reset(None)
    for leg in legs[:n]:
        try:
            search_leg(leg.origin, leg.dest, leg.date.isoformat(), adults=cfg.adults,
                       window=cfg.window_for(leg.route.key, leg.direction), currency=cfg.currency,
                       direct_only=cfg.direct_only, retries=1)
            ok += 1
        except Exception:  # noqa: BLE001
            pass
        _t.sleep(2)
    log.info("요청 방식 확인: %d/%d", ok, n)
    return ok >= 2


def _rt_job(cfg, c):
    """왕복 확인 한 건. 가는·오는 편 시각 조건은 주소에 심는다 (v2.72)."""
    from app import gbrowser as GB, tfs as TFS
    w = [cfg.effective_window(c.route.key, d) for d in ("out", "ret")]
    a, b = c.route.origin, c.route.destination
    stop = 0 if cfg.direct_only else None
    legs = [TFS.flight_data(c.dep.isoformat(), a, b, max_stops=stop,
                            dep_window=(w[0][0].hour, w[0][1].hour)),
            TFS.flight_data(c.ret.isoformat(), b, a, max_stops=stop,
                            dep_window=(w[1][0].hour, w[1][1].hour))]
    return GB.Job(c.key, GB.search_url(TFS.build_tfs(legs, adults=cfg.adults, trip=1),
                                       cfg.currency), a, b, c.dep.isoformat(), c)


def _rt_store(cfg, state, c, items, src) -> bool:
    from app.search import pick_roundtrip
    p = pick_roundtrip(items, cfg.effective_window(c.route.key, "out"), cfg.direct_only)
    if not p or (src == "dom" and p < 0.35 * c.price):
        return False
    c.rt_price = p
    state.rt_prices[c.key] = {"price": p, "at": dt.datetime.now(
        dt.timezone.utc).isoformat(timespec="seconds")}
    (state.meta.get("rt_tried") or {}).pop(c.key, None)
    return True


def _rt_failed(state, key: str) -> None:
    """못 읽은 왕복은 12시간 동안 뒤로 — 안 되는 한 건이 늘 맨 앞을 막지 않게 (v2.79)."""
    state.meta.setdefault("rt_tried", {})[key] = dt.datetime.now(
        dt.timezone.utc).isoformat(timespec="seconds")


def rt_targets(cfg, state, cs) -> list:
    from app import engine
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=12)).isoformat()
    tried = {k: v for k, v in (state.meta.get("rt_tried") or {}).items() if v >= cut}
    state.meta["rt_tried"] = tried
    for c in cs:
        if not c.is_cross:
            c.rt_last = (state.rt_prices.get(c.key) or {}).get("price")
    todo = [c for c in engine.verify_targets(cfg, cs) if not c.is_cross]
    return [c for c in todo if c.key not in tried] + [c for c in todo if c.key in tried]


def google_browser_roundtrips(cfg, state, cs) -> int:
    """왕복 실가를 크롬으로 확인한다 — 두 번째 몫 (v2.72, v2.79)."""
    from app import engine, gbrowser as GB
    targets = rt_targets(cfg, state, cs)
    st = GB.run([_rt_job(cfg, c) for c in targets],
                lambda j, items, src: _rt_store(cfg, state, j.payload, items, src),
                min(25, _left_min() - 4) * 60, tabs=cfg.google_tabs,
                prefer=state.meta.get("google_method", ""), stop_on_close=60,
                on_fail=lambda j, why: _rt_failed(state, j.key))
    lr = state.meta.setdefault("last_run", {})
    lr.update({
        "rt_asked": lr.get("rt_asked", 0) + st.asked, "rt_ok": lr.get("rt_ok", 0) + st.ok,
        "rt2_ok": st.ok, "rt_pages": st.pages, "rt_stopped": st.stopped,
        "rt_phases": st.phases[:20],
        "rt_cheaper": sum(1 for c in cs if c.rt_price and c.rt_price < c.price),
        "rt_pool": len([c for c in engine.verify_pool(cfg, cs) if not c.is_cross])})
    return st.ok


def main() -> int:
    import time as _t
    _RUN["t0"] = _t.monotonic()
    cfg = load()
    state = State()
    _RUN["state"] = state
    from app.state import DATA
    _n = state.restore_lost(DATA / "legs_restore.json")
    if _n:
        log.info("잘못 지워진 가격 %d건 복원", _n)
    now = dt.datetime.now(dt.timezone.utc)
    # 한국 기준 날짜로 동작 (출발 임박 판정 등)
    today = (now + dt.timedelta(hours=9)).date()

    if today > cfg.period_end:
        log.info("여행 가능 기간 종료. 할 일 없음.")
        return 0

    # DRY_RUN 값으로 세 가지 모드를 가른다 (워크플로우 수정 없이 쓰기 위함):
    #   빈값     → 실전
    #   "1"      → 테스트 (전송·저장 없음)
    #   "preview"→ 미리보기 (기준가 무시하고 현재 최저가를 실제로 1회 전송, 저장 없음)
    #   "digest" → 도시별 지금 최저가 한 통만 전송 (저장 없음). 조용한 날 확인용
    _raw = (os.environ.get("DRY_RUN") or "").strip().lower()
    _parts = _raw.split()
    _mode = _parts[0] if _parts else ""
    _arg = _parts[1] if len(_parts) > 1 else ""
    dry = _mode == "1"
    preview = _mode == "preview"
    digest = _mode == "digest"
    naver_probe = _mode == "naver"
    tfs_probe = _mode == "tfs"        # 시간 필터 필드 의미 확인 (일회성 진단)
    # 하이픈·공백·대소문자 어떻게 넣어도 받는다 (입력 실수로 조용히 평범한
    # 실행이 돼버리는 일이 있었다)
    naver_run = _mode.replace("_", "-") in ("naver-run", "naverrun", "naverrun")        or _raw.replace(" ", "-").replace("_", "-") == "naver-run"
    # 깃허브 입력에서도 월을 받는다. 텔레그램 /digest 8 과 같은 동작.
    #   "digest 8" → 8월만 자세히 · "8" 또는 "8월" → 8월만 가볍게 한 통
    # `1`은 테스트 플래그이므로 월로 해석하지 않는다.
    # 예전엔 DRY_RUN=1 이 '1월 요약'으로 빠져 테스트가 안 됐다 (v2.16).
    manual_month = None if dry else notify.parse_month(_mode, _arg)
    brief = bool(manual_month) and not digest

    state.prune_past_legs(today)
    state.first_run_date(today)

    # 샤드는 실행 시각이 아닌 저장된 커서로 순환: GitHub이 예약 슬롯을 건너뛰거나
    # 지연시켜도 "실행할 때마다 다음 샤드"라서 검색 누락이 생기지 않는다. (v1.6)
    if "SHARD_OVERRIDE" in os.environ:
        shard = int(os.environ["SHARD_OVERRIDE"]) % cfg.shards
    else:
        shard = (int(state.meta.get("shard_cursor", -1)) + 1) % cfg.shards
    state.meta["shard_cursor"] = shard
    legs = engine.legs_for_run(cfg, today, shard)
    legs = engine.order_legs(cfg, state, legs, today)
    max_legs = os.environ.get("MAX_LEGS")
    if max_legs:
        legs = legs[: int(max_legs)]
    # ---- 텔레그램 명령 확인 (지난 실행 이후 밀린 것) ----
    wants_digest = False       # /digest → 자세히(여러 통, 날짜마다 링크)
    wants_brief = False        # /8월 → 가볍게(한 통, 요약)
    digest_month = None
    if not dry:
        try:
            cmds, new_offset = notify.poll_commands(
                int(state.meta.get("tg_offset", 0)))
            state.meta["tg_offset"] = new_offset
            for _chat, cmd, arg in cmds:
                m = notify.parse_month(cmd, arg)
                if cmd in ("digest", "시세", "now", "board"):
                    wants_digest = True
                    digest_month = m or digest_month
                elif m:
                    # 월만 던진 건 훑어보려는 것 → 가벼운 한 통으로
                    wants_brief = True
                    digest_month = m
                elif cmd in ("help", "start", "도움말"):
                    notify.send(
                        "🤖 <b>쓸 수 있는 명령</b>\n"
                        "/8 또는 /8월 — 그 달 출발만 가볍게 한 통\n"
                        "/digest — 도시별로 자세히 (날짜마다 링크, 여러 통)\n"
                        "/digest 8 — 8월만 자세히\n"
                        "/help — 이 안내\n\n"
                        "명령은 <b>다음 실행 때</b> 처리됩니다 (최대 1시간). "
                        "바로 보고 싶으면 고정해둔 📌 메시지를 확인하세요 — "
                        "실행마다 조용히 갱신됩니다.")
            if cmds:
                log.info("텔레그램 명령 %d건 수신: %s",
                         len(cmds), [c for _, c in cmds])
        except Exception as e:  # noqa: BLE001 - 명령 처리 실패가 본 작업을 막지 않는다
            log.info("명령 확인 실패: %s", str(e)[:150])

    from app.search import set_excluded_airlines
    set_excluded_airlines(cfg.exclude_airlines)
    from app import naver as _NV
    _NV.set_allow_card_condition(cfg.naver_card_condition)
    if cfg.exclude_airlines:
        log.info("제외 항공사: %s", ", ".join(cfg.exclude_airlines))

    # 보기 전용 모드(digest / 월 요약)는 **검색을 건너뛴다** (v1.56).
    # 이미 저장된 데이터를 다르게 그려줄 뿐이라 새로 뒤질 이유가 없다.
    # 예전엔 663건을 8분간 검색하고 그 결과를 저장도 안 한 채 버렸다.
    if brief or digest or naver_probe or naver_run or tfs_probe:
        legs = []
        log.info("보기 전용 모드 → 검색 건너뜀 (저장된 데이터로 즉시 응답)")

    done_n, total_n, cycle_done = engine.note_shard(cfg, state, shard)
    # 어떤 모드로 도는지 로그 맨 앞에 남긴다. 입력이 먹혔는지 추측하지 않도록.
    log.info("실행 모드: 입력=%r → %s", _raw,
             "테스트(1)" if dry else "미리보기" if preview else
             "다이제스트" if digest else "네이버탐침" if naver_probe else
             "네이버수집" if naver_run else
             (f"{manual_month}월 요약" if brief else "실전"))

    log.info("shard=%d 검색 대상 %d개 leg · 이번 바퀴 진행 %d/%d%s",
             shard, len(legs), done_n, total_n, " (완주)" if cycle_done else "")
    for r in cfg.routes:
        if cfg.has_window_override(r.key):
            for d, ko in (("out", "가는 편"), ("ret", "오는 편")):
                fb = cfg.fallback_window_for(r.key, d)
                if fb:
                    pref = cfg.window_for(r.key, d)
                    log.info("  넓힌 시간창 %s %s: %s~%s (선호 %s~%s 밖이면 표시)",
                             r.key, ko, fb[0].strftime("%H:%M"),
                             fb[1].strftime("%H:%M"),
                             pref[0].strftime("%H:%M"), pref[1].strftime("%H:%M"))

    # ---- 검색 ----
    from collections import defaultdict
    stats: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0, 0])  # [가격확보, 조건불일치, 실패, 데이터없음]
    last_errors: dict[str, str] = {}
    attempted = failed = blocked = skipped = 0
    # **차단 감지 시 멈춘다** (v2.64). 연속 N건 차단이면 남은 다리는 검색하지
    # 않는다 — 두드릴수록 차단이 길어지고, 실행 시간만 늘어 다음 예약 실행까지
    # 밀린다. 안 찾은 다리는 직전 가격을 그대로 쓴다(신선도 기한 안에서).
    brk = {"streak": 0, "stop": False, "why": ""}
    # **검색 시간 상한** (v2.65). 12/17 기간을 2월까지 늘려 다리가 320→1,840으로 늘었는데
    # 상한이 없어 실패 다리마다 재시도하다 워크플로 제한 75분에 걸려 죽었다 — 죽으면
    # 상태 저장(커밋)도 안 된다. STATUS 함정 3번 재발. 상한 안에서 못 간 다리는 다음 실행 몫.
    import time as _time
    _t0 = _time.monotonic()
    _budget = cfg.search_budget_min * 60
    gate_reset(_t0 + _budget)
    # 요청 방식은 12/23~30 28회 동안 성과가 거의 0이었고, 시작하자마자 수십 건을 빠르게 보내
    # 뒤따르는 크롬 조회까지 의심받게 했을 수 있다 → 되는 것이 확인된 뒤에만 쓴다 (v2.76).
    # 확인은 실행 끝에 3건만(http_canary).
    if cfg.google_browser and not state.meta.get("google_http_ok"):
        gate_shut()
    got_keys: set = set()        # 요청 방식으로 답을 받은 다리
    unsure: list = []            # 응답을 못 믿은 다리 — 시간이 남으면 한 번 더 (v2.70)

    def work(leg):
        """네트워크 작업만 담당. 상태 기록은 메인 스레드에서 한다."""
        if brk["stop"]:
            return leg, None, "skip"
        if _time.monotonic() - _t0 > _budget:
            if not brk["stop"]:
                brk["stop"], brk["why"] = True, f"시간 상한 {cfg.search_budget_min}분"
            return leg, None, "skip"
        polite_delay(cfg.request_delay_sec)
        preferred = cfg.window_for(leg.route.key, leg.direction)
        widened = cfg.fallback_window_for(leg.route.key, leg.direction)
        try:
            return leg, search_leg(
                leg.origin, leg.dest, leg.date.isoformat(),
                adults=cfg.adults, window=widened or preferred,
                preferred_window=preferred if widened else None,
                currency=cfg.currency,
                direct_only=cfg.direct_only, retries=min(cfg.retry, 2),
                same_day=(cfg.return_arrive_same_day and leg.direction == "ret"
                          and not leg.route.next_day_ok),
            ), None
        except DeadlineReached:
            brk["stop"] = True
            brk["why"] = ("구글 응답 없음" if google_shut()
                          else f"시간 상한 {cfg.search_budget_min}분")
            return leg, None, "skip"
        except Exception as e:  # noqa: BLE001 - 분류는 아래에서
            return leg, None, e

    def absorb(leg, res, err):
        nonlocal failed, blocked, skipped
        if err == "skip":
            skipped += 1
            return
        # 차단이든 다른 오류든 **연속 실패면 멈춘다** (v2.65). v2.64는 차단으로 확인된
        # 것만 셌는데, 12/17 실행은 차단 판정에 안 걸리는 실패로 75분을 다 썼다.
        # 단 '결과 블록 없음'(페이지 형식 문제)은 세지 않는다 (v2.66) — 12/17 실측 그 실패는
        # 실행에 따라 일부 성공이 섞였다(89건 중 52건). 연속 12건에서 끊으면 그 성공까지
        # 버린다. 이 경우는 시간 상한이 실행을 지킨다.
        # 응답을 못 믿는 경우: 직전 가격을 지우지 않는다. '편 없음'이 아니라 '모름'이다.
        if isinstance(err, (NoFlightData, NoResultBlock, Transient)):
            failed += 1
            stats[leg.route.key][3] += 1
            last_errors[leg.route.key] = f"{type(err).__name__}: {str(err)[:100]}"
            state.mark_tried(leg.key)
            unsure.append(leg)
            return
        if err is not None:
            state.mark_tried(leg.key)
            brk["streak"] += 1
            if brk["streak"] >= cfg.block_stop_after and not brk["stop"]:
                brk["stop"] = True
                brk["why"] = f"연속 실패 {brk['streak']}건"
                log.warning("연속 실패 %d건 → 남은 검색 중단 (직전 가격 유지)",
                            brk["streak"])
        else:
            brk["streak"] = 0
        if isinstance(err, Blocked):
            blocked += 1
            failed += 1
            stats[leg.route.key][2] += 1
            last_errors[leg.route.key] = f"차단: {err.why}"[:140]
            return
        if err is None:
            got_keys.add(leg.key)
            if res:
                state.record_leg(leg.key, price=res.price, airline=res.airline,
                                 dep_time=res.dep_time, arr_time=res.arr_time,
                                 carrier=res.carrier, off_window=res.off_window)
                stats[leg.route.key][0] += 1
            else:
                state.record_leg(leg.key, price=None,
                                 seen=pop_rejected(leg.origin, leg.dest,
                                                   leg.date.isoformat()))
                stats[leg.route.key][1] += 1
        elif isinstance(err, SearchError):
            failed += 1
            stats[leg.route.key][2] += 1
            last_errors[leg.route.key] = str(err)[:140]
        else:
            failed += 1
            stats[leg.route.key][2] += 1
            last_errors[leg.route.key] = f"{type(err).__name__}: {str(err)[:120]}"

    def sweep(todo):
        nonlocal attempted
        # 상태 기록은 메인 스레드가 순차로 하므로 자료구조 경합이 없다.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
            for leg, res, err in pool.map(work, todo):
                attempted += 1
                absorb(leg, res, err)

    log.info("동시 검색 %d개로 진행", cfg.concurrency)
    sweep(legs)
    if unsure and not brk["stop"]:
        # 전부 훑고 시간이 남았으면 못 믿은 다리만 한 번 더. 같은 다리를 두 번 세지 않게 뺀다.
        again, unsure[:] = list(unsure), []
        attempted -= len(again)
        failed -= len(again)
        _sk = skipped
        log.info("응답이 불확실했던 %d건 재시도", len(again))
        sweep(again)
        failed += skipped - _sk         # 시간이 모자라 못 한 재시도는 여전히 '시도했으나 실패'
        skipped = _sk
    attempted -= skipped          # 중단으로 건너뛴 다리는 시도가 아니다
    # ---- 구글을 크롬으로 (v2.72) — 요청 방식으로 못 받은 다리 ----
    gb = None
    if cfg.google_browser and (skipped or failed) and os.environ.get("NO_VERIFY") != "1":
        gb_todo = engine.google_queue(cfg, state, [x for x in legs if x.key not in got_keys], today)
        _pre = engine.build_combos(cfg, state, today) if cfg.verify_roundtrip else []
        gb = google_browser_legs(cfg, state, gb_todo, stats, rts=rt_targets(cfg, state, _pre),
                                 front=engine.top_refresh(cfg, _pre, legs))
        gb_end = _time.monotonic()
        if gb.asked:
            attempted, failed = len(got_keys) + gb.leg_asked, gb.leg_asked - gb.leg_ok
            skipped = len(legs) - attempted
        if google_shut():
            state.meta["google_http_ok"] = False
    state.record_run_stats(attempted=attempted, failed=failed)
    # `legs_new`(처음 보는 노선·날짜)는 감시 대상 날짜가 고정이라 초기 이후
    # 영원히 0이었다 → 폐기. 대신 **가격을 실제로 확보한 건수**를 센다 (v2.36).
    state.meta.setdefault("last_run", {}).update({
        "legs": attempted, "legs_ok": sum(v[0] for v in stats.values()),
        "failed": failed, "blocked": blocked, "skipped": skipped,
        "stopped": brk["why"], "google_shut": google_shut(), **gate_stats(),
        "rt_asked": gb.rt_asked if gb else 0, "rt_ok": gb.rt_ok if gb else 0, "rt1_ok": gb.rt_ok if gb else 0,
        "rt2_ok": 0, "rt_pages": 0, "rt_stopped": "", "rt_phases": [], "rt_cheaper": 0,      # 확인을 건너뛰면 지난 값이 남던 것
        "synced": os.environ.get("FPA_SYNC_NOTE", ""),
        "search_min": round((_time.monotonic() - _t0) / 60, 1),
        "gb3_ok": 0, "gb3_pages": 0, "gb3_stopped": "", "gb3_phases": [], "nvc_asked": 0, "nvc_ok": 0,
        **(gb.as_meta() if gb else {"gb_asked": 0, "gb_ok": 0, "gb_pages": 0}),
    })
    if gb:
        state.meta["google_browser_diag"] = gb.diag[:8]
    # 실패 원인을 **데이터에 남긴다** (v2.64). Actions 로그는 밖에서 볼 수 없어
    # 12월 실패 때 원인을 데이터로 짐작할 수밖에 없었다.
    state.meta["last_errors"] = {
        "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "kinds": error_kinds(), "by_route": dict(sorted(last_errors.items())),
    }
    # 결과 블록 없는 응답의 실물 요약 (v2.66) — 페이지 형식 문제를 고칠 근거
    pages = diag_pages()
    if pages:
        import json as _json
        from pathlib import Path as _P
        _P("data/google_page_diag.json").write_text(
            _json.dumps({"at": state.meta["last_errors"]["at"], "pages": pages},
                        ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("검색 완료: %d 시도 → 가격확보 %d / 조건불일치 %d / 실패 %d / 데이터없음 %d",
             attempted, sum(v[0] for v in stats.values()), sum(v[1] for v in stats.values()),
             failed, sum(v[3] for v in stats.values()))
    for rk in sorted(stats):
        got, miss, ng, nd = stats[rk]
        log.info("  %-8s 가격확보 %3d · 조건불일치 %3d · 실패 %3d · 데이터없음 %3d",
                 rk, got, miss, ng, nd)
    for rk, msg in sorted(last_errors.items()):
        log.info("  ⤷ %s 마지막 에러: %s", rk, msg)

    # 시간창 점검용: 실제 직항편이 몇 시에 몰려 있고, 지금 창이 몇 %를 담는지.
    # override를 감이 아니라 데이터로 정하기 위한 근거 (v1.32).
    from app.search import time_histogram
    hist = time_histogram()
    if hist:
        # 로그로만 두면 옮겨 보기가 번거로워 파일로도 누적한다 (v1.36).
        # data/time_hist.json 을 열면 언제든 확인 가능. 지우면 초기화.
        state.merge_time_hist(hist)
        log.info("시간 분포 (직항 출발 시각 · 현재 시간창이 담는 비율)")
        for (o, d), hours in sorted(hist.items()):
            route = next((r for r in cfg.routes
                          if (r.origin, r.destination) == (o, d)), None)
            direction = "out"
            if route is None:
                route = next((r for r in cfg.routes
                              if (r.destination, r.origin) == (o, d)), None)
                direction = "ret"
            if route is None:
                continue
            lo, hi = cfg.window_for(route.key, direction)
            total = sum(hours.values())
            inside = sum(c for h, c in hours.items() if lo.hour <= h <= hi.hour)
            bar = " ".join(f"{h:02d}시:{hours[h]}" for h in sorted(hours))
            log.info("  %s-%s(%s) 창 %02d~%02d시 · %d/%d편(%.0f%%) · %s",
                     o, d, "가는편" if direction == "out" else "오는편",
                     lo.hour, hi.hour, inside, total,
                     inside / total * 100 if total else 0, bar)

    # ---- 네이버 보조 수집 (하루 1회, 예산 안에서) ----
    # 국내선에서만 이득이 확인돼 제주만 대상. 브라우저를 띄워야 해 무겁다.
    # 실패해도 구글 파이프라인은 그대로 간다.
    naver_ran = False
    if cfg.naver_routes and not dry and not (brief or digest or naver_probe):
        from app import naver_collect as NVC
        kst_hour = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).hour
        _nv_room = _left_min() - cfg.verify_budget_min - 3
        if not naver_run and _nv_room < 5:
            log.info("네이버 건너뜀: 실행 남은 시간 부족 (%.0f분)", _left_min())
        elif naver_run or NVC.due_now(state.meta, today, kst_hour, cfg.naver_hour,
                                    cfg.naver_runs_per_day):
            try:
                pairs, dates_by, windows = [], {}, {}
                for rk in cfg.naver_routes:
                    route = next((r for r in cfg.routes if r.key == rk), None)
                    if route is None:
                        continue
                    o, d = route.origin, route.destination
                    if "out" in cfg.naver_directions:
                        pairs.append((o, d, "out", rk))
                    if "ret" in cfg.naver_directions:
                        pairs.append((d, o, "ret", rk))
                    windows[(rk, "out")] = cfg.window_for(rk, "out")
                    windows[(rk, "ret")] = cfg.window_for(rk, "ret")
                    outs, rets = [], []
                    day = max(cfg.period_start, today)
                    while day <= cfg.period_end:
                        if not engine.is_excluded_departure(cfg, day):
                            outs.append(day)
                        rets.append(day)
                        day += dt.timedelta(days=1)
                    dates_by[(o, d, "out")] = outs
                    dates_by[(d, o, "ret")] = rets
                _fresh_cut = (dt.datetime.now(dt.timezone.utc)
                              - dt.timedelta(days=cfg.naver_freshness_days)
                              ).isoformat()
                got, remain, total, dstat = NVC.collect(
                    pairs, dates_by, cfg.adults, windows,
                    budget_sec=(cfg.naver_budget_min * 60 if naver_run else
                                max(5, min(cfg.naver_budget_min, _nv_room)) * 60),
                    known=state.naver_legs, fresh_cut=_fresh_cut,
                    delay=cfg.naver_delay_sec,
                    reset_every=cfg.naver_reset_every,
                    stop_after_fail=cfg.naver_stop_after_fail)
                if got:
                    _nv_before = len(state.naver_legs)
                    state.naver_legs.update(got)
                    state.meta.setdefault("last_run", {})["naver_new"] = \
                        len(state.naver_legs) - _nv_before
                naver_ran = True
                state.meta["naver_remain"] = remain
                state.meta["naver_dstat"] = {k: list(v) for k, v in dstat.items()}
                state.meta["naver_total"] = total
                if state.meta.get("naver_day") != today.isoformat():
                    state.meta["naver_day"] = today.isoformat()
                    state.meta["naver_runs"] = 0
                # **아무것도 할 게 없어 건너뛴 실행은 할당량을 쓰지 않는다.**
                # 그래야 `naver_runs_per_day`가 '기회 상한'이라는 말이 참이 된다.
                if dstat:
                    state.meta["naver_runs"] = \
                        int(state.meta.get("naver_runs", 0)) + 1
                state.meta["naver_last_run"] = today.isoformat()
                log.info("네이버 반영 %d건 (누적 %d/%d) · 미수집 %d건 · 오늘 %d/%d회",
                         len(got), len(state.naver_legs), total, remain,
                         state.meta["naver_runs"], cfg.naver_runs_per_day)
            except Exception as e:  # noqa: BLE001 - 보조 소스 실패가 본 작업을 막지 않는다
                log.info("네이버 수집 오류: %s", str(e)[:200])

    if naver_run:
        # 수동 수집은 아무 메시지도 안 보내 "됐는지 안 됐는지" 알 수 없었다.
        # 무엇을 얼마나 모았고 구글 대비 어떤지 요약해 보낸다 (v1.73).
        import collections as _c
        nvl = state.naver_legs
        by_dir = _c.Counter(k.split("|")[1] for k in nvl)
        win = lose = 0
        gaps = []
        for k, v in nvl.items():
            g = state.legs.get(k)
            if not (g and g.get("price") and v.get("price")):
                continue
            if v["price"] < g["price"]:
                win += 1
                gaps.append(g["price"] - v["price"])
            else:
                lose += 1
        rem = int(state.meta.get("naver_remain", 0))
        tot = int(state.meta.get("naver_total", 0)) or 145
        msg = ["🧪 <b>네이버 수집</b>" if naver_ran
               else "🧪 <b>네이버 수집 — 이번엔 실행되지 않았습니다</b>",
               f"가는 편 {by_dir.get('out', 0)}건 · 오는 편 {by_dir.get('ret', 0)}건 "
               f"(누적 {len(nvl)}건)"]
        if not naver_ran:
            # 왜 안 돌았는지 바로 알 수 있게. 조용히 끝나면 "돌렸는데 왜?"가 된다.
            msg.append(f"모드가 naver-run이 아니거나 노선 설정이 비어 있습니다 "
                       f"(오늘 자동 수집 {state.meta.get('naver_runs', 0)}/"
                       f"{cfg.naver_runs_per_day}회 사용)")
        if rem:
            msg.append(f"{tot}건 중 {rem}건 미수집 — 다음 실행이 이어받아요")
        else:
            msg.append(f"전체 {tot}건 수집 완료")
        # 방향별 성적을 메시지에 싣는다. 로그에만 두면 어느 쪽이 왜 실패하는지
        # 확인할 방법이 없다 (오는 편이 91건 내내 0이던 것을 못 잡았다, v1.78).
        ds = state.meta.get("naver_dstat") or {}
        for d_, v in sorted(ds.items()):
            q, rws, ok_ = (list(v) + [0, 0, 0])[:3]
            if d_.startswith("세션"):
                msg.append(f"{d_}: {q}건 중 {ok_}건 성공")
            elif "·" in d_:        # URL 형식별 성적 (어느 형식이 통하는지)
                msg.append(f"[{d_.replace('out', '가는편').replace('ret', '오는편')}] "
                           f"시도 {q} · 읽은 행 평균 {rws / max(q, 1):.0f}")
            else:
                msg.append(f"{'가는 편' if d_ == 'out' else '오는 편'}: 시도 {q} · "
                           f"읽은 행 평균 {rws / max(q, 1):.0f} · 조건 통과 {ok_}")
        if win + lose:
            avg = round(sum(gaps) / len(gaps) / max(cfg.adults, 1)) if gaps else 0
            msg.append(f"구글 대비 승 {win} · 패 {lose}"
                       + (f" · 이겼을 때 평균 {avg:,}원/인 절감" if avg else ""))
        notify.send("\n".join(msg))
        state.save()
        log.info("네이버 수동 수집 종료 · 저장 완료")
        return 0

    # ---- 네이버 국제선 왕복: **예비** (v2.72). 구글이 거의 안 된 실행에서만, 짧게 ----
    _g_ok = int((state.meta.get("last_run") or {}).get("legs_ok", 0))
    state.meta.setdefault("last_run", {}).update(
        {f"nvi_{k}": 0 for k in ("asked", "ok", "none", "unsure", "min")} | {"nvi_stopped": ""})
    if (cfg.naver_intl and _g_ok < 20 and not dry
            and not (brief or digest or naver_probe or tfs_probe)):
        from app import naver_intl as NVI
        room = min(cfg.naver_intl_max_min, _left_min() - 4)
        state.naver_rt = NVI.prune(state.naver_rt, today)
        try:
            ns = NVI.collect(cfg, state.naver_rt, today, room * 60, tuple(cfg.naver_delay_sec))
        except Exception as e:  # noqa: BLE001 - 수집 실패가 저장·화면을 막지 않는다
            log.info("네이버 국제선 오류: %s", str(e)[:200])
            ns = {"asked": 0, "ok": 0, "stopped": f"{type(e).__name__}: {str(e)[:150]}", "diag": []}
        state.meta.setdefault("last_run", {}).update({
            f"nvi_{k}": ns.get(k) for k in ("asked", "ok", "none", "unsure", "total", "min", "stopped")})
        state.meta["naver_intl_diag"] = ns.get("diag") or []
        # 수집원이 바뀌면 값의 성격이 조금 달라진다(9/30 실측 ±4%). 그 차이를 '싸졌다'로
        # 알리지 않게 모든 기준가를 관측기간(2일)만큼 다시 지켜본다. 한 번만.
        if ns.get("ok") and not state.meta.get("naver_intl_since"):
            state.meta["naver_intl_since"] = today.isoformat()
            for b in state.baselines.values():
                b["_seeded"] = today.isoformat()

    # ---- 쉬는 동안 네이버와 값 대보기 (v2.79) ----
    # 구글이 몫을 다 쓰고 닫히면 15분쯤 물러나 있는다. 그 시간에 도시×월 최저 것들만 네이버로
    # 확인한다 — 일반 결제는 구글과 비슷하지만(중앙 +2%) 카드 조건은 9%쯤 쌌다(1/1, 하루 안 비교).
    gb_second = False
    if gb and gb.stopped == "닫힘" and not (dry or brief or digest or naver_probe or tfs_probe):
        rest = lambda: min(REST_MIN - (_time.monotonic() - gb_end) / 60, _left_min() - 16)
        if cfg.naver_card_note and rest() >= 2:
            from app import naver_intl as NVI
            try:
                state.naver_rt = NVI.prune(state.naver_rt, today)
                ns = NVI.collect(cfg, state.naver_rt, today, min(10, rest()) * 60,
                                 tuple(cfg.naver_delay_sec), jobs=engine.naver_check_jobs(
                                     cfg, state, engine.build_combos(cfg, state, today), today))
                state.meta.setdefault("last_run", {}).update(
                    nvc_asked=ns["asked"], nvc_ok=ns["ok"], nvc_stopped=ns["stopped"])
            except Exception as e:  # noqa: BLE001 - 참고값 실패가 본 작업을 막지 않는다
                log.info("네이버 대보기 오류: %s", str(e)[:200])
        if rest() > 0:
            log.info("구글이 닫혀 %.1f분 더 쉰다", rest())
            _time.sleep(rest() * 60)
        # 둘째 몫 (v2.80): 첫 몫에서 값이 바뀌어 **새로 상위로 올라온 것**을 먼저, 그다음 왕복 위주
        if _left_min() > 4 + 3:
            _mid = engine.build_combos(cfg, state, today)
            g3 = google_browser_legs(
                cfg, state, engine.google_queue(cfg, state, legs, today), stats, reserve_min=4,
                rts=rt_targets(cfg, state, _mid), front=engine.top_refresh(cfg, _mid, legs), second=True)
            gb_second = True
            lr = state.meta.setdefault("last_run", {})
            _mid = engine.build_combos(cfg, state, today)
            lr.update(gb3_ok=g3.ok, gb3_pages=g3.pages, gb3_stopped=g3.stopped, gb3_min=g3.min,
                      gb3_phases=g3.phases[:20], legs=lr.get("legs", 0) + g3.leg_asked,
                      legs_ok=sum(v[0] for v in stats.values()),
                      failed=lr.get("failed", 0) + g3.leg_asked - g3.leg_ok,
                      skipped=max(0, lr.get("skipped", 0) - g3.leg_asked),
                      rt_asked=lr.get("rt_asked", 0) + g3.rt_asked, rt_ok=lr.get("rt_ok", 0) + g3.rt_ok,
                      rt2_ok=g3.rt_ok, rt_stopped=g3.stopped,
                      rt_cheaper=sum(1 for c in _mid if c.rt_price and c.rt_price < c.price),
                      rt_pool=len([c for c in engine.verify_pool(cfg, _mid) if not c.is_cross]))

    # ---- 구글 이어서 (v2.76) — 아직 안 열렸으면 남은 시간을 여기에 다 쓴다. 왕복 확인은
    # 어차피 다리 값이 있어야 의미가 있다. 사람 확인 화면이 떴던 실행에서는 하지 않는다.
    lr = state.meta.setdefault("last_run", {})
    for k in [k for k in lr if k.startswith("gb2_")]:
        lr.pop(k)                     # 지난 실행의 값이 남아 있던 것
    if (gb and gb.asked and gb.ok < 20 and not gb.stopped.startswith("중단")
            and _left_min() > 5 + 3):
        # 앞에서 못 읽은 것은 시도 시각이 찍혀 뒤로 가 있다 → 순서를 다시 짠다 (v2.78)
        gb_todo = engine.google_queue(cfg, state, [x for x in legs if x.key not in got_keys], today)
        g2 = google_browser_legs(cfg, state, gb_todo, stats, reserve_min=5)
        log.info("구글 이어서: %d/%d", g2.ok, g2.asked)
        lr.update(gb2_asked=g2.asked, gb2_ok=g2.ok, gb2_stopped=g2.stopped, gb2_min=g2.min,
                  gb2_phases=g2.phases[:20], legs=lr.get("legs", 0) + g2.leg_asked, gb_ok=gb.ok + g2.ok,
                  legs_ok=sum(v[0] for v in stats.values()),
                  failed=lr.get("failed", 0) + g2.leg_asked - g2.leg_ok,
                  skipped=max(0, lr.get("skipped", 0) - g2.leg_asked))
        gb.ok, gb.asked = gb.ok + g2.ok, gb.asked + g2.asked
        if g2.stopped.startswith("중단"):
            gb.stopped = g2.stopped

    lr["gb_stuck"] = (state.meta.get("google_stuck") or []) if gb else []
    # 최종 숫자로 이번 실행을 기록한다 (경보는 이걸 본다, v2.76)
    if state.meta.get("recent_runs") and lr.get("legs"):
        state.meta["recent_runs"][-1].update(attempted=lr["legs"], failed=lr.get("failed", 0))
    if lr.get("legs_ok", 0) >= GOOD_RUN:
        state.meta["last_good_run"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    # ---- 판정 & 알림 ----
    combos, _bad = engine.audit_rules(cfg, engine.build_combos(cfg, state, today), today)
    state.meta.setdefault("last_run", {})["rule_bad"] = _bad
    if _bad:
        log.info("규칙 위반으로 뺀 조합: %s", _bad)

    def dry_skip_network() -> bool:
        """DRY_RUN 중에도 왕복 검증은 실제로 돌려봐야 진단이 되므로 기본은 실행.
        NO_VERIFY=1 이면 건너뛴다 (오프라인 테스트용)."""
        return os.environ.get("NO_VERIFY") == "1"

    def deliver(msg: str) -> bool:
        if dry:
            print("\n----- DRY RUN 메시지 -----\n" + msg)
            return True
        return notify.send(msg)

    # 최초 가동 시 시작 메시지 1회 (텔레그램 연결 즉시 검증 목적)
    if not state.meta.get("startup_sent"):
        n_legs = len(engine.all_legs(cfg, today))
        if deliver(
            "🚀 <b>항공권 최저가 알림 가동 시작</b>\n"
            f"노선 {len(cfg.routes)}개 · 감시 조합 {n_legs}개 leg\n"
            f"첫 {cfg.observation_days}일은 관측 기간이라 매일 요약만 보내고, "
            "이후 특가 알림이 시작됩니다."
        ):
            state.meta["startup_sent"] = True

    # ---- 왕복 실가 검증 (v1.12) ----
    # 판정은 편도 합산 기준 그대로. 메시지에 노출될 조합만 왕복으로 재조회해
    # 표시 금액을 실구매가에 가깝게 만든다. 실패해도 알림은 그대로 나간다.
    def _dt_now() -> str:
        return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    def verify_combos(cs):
        """왕복 실가를 확인해 조합에 붙인다. **판정 전에** 해야 한다.

        편도 합산만으로 순위를 매기면, 오는 편 편도가 폭등한 조합은 뒤로 밀려
        후보에도 못 오른다. 실측: 나고야 8/8~8/12는 편도합산 1인 52만이라
        60개 중 한참 뒤였지만 구글 왕복으로는 18만이었다 (v2.09).
        """
        if not (cs and cfg.verify_roundtrip) or dry_skip_network():
            return 0
        if gb_second:
            return 0        # 둘째 몫에서 이미 왕복까지 봤다 (v2.80)
        if gb and gb.stopped.startswith("중단"):
            log.info("사람 확인 화면이 떠서 왕복 확인도 이번엔 하지 않는다")
            return 0
        if gb and gb.ok >= 5 and not (naver_probe or tfs_probe or brief or digest):
            return google_browser_roundtrips(cfg, state, cs)
        if brk["stop"] and brk["why"].startswith(("연속 실패", "구글 응답 없음")):
            log.info("편도 검색이 연속 실패로 중단돼 왕복 확인도 건너뜀")
            return 0
        if naver_probe or tfs_probe or brief or digest:
            return 0        # 보기·탐침 모드엔 왕복 확인이 필요 없다 — 10분 낭비 (v2.59)
        # 교차 조합(김포 출발/인천 귀국 등)은 왕복 상품 자체가 없다.
        targets = [c for c in engine.verify_targets(cfg, cs) if not c.is_cross]

        def one(c):
            try:
                return c, search_roundtrip(
                    c.route.origin, c.route.destination,
                    c.dep.isoformat(), c.ret.isoformat(),
                    adults=cfg.adults,
                    # 선호 창이 아니라 **양보 창까지 합친 창**을 넘긴다. 선호 창만
                    # 넘기면 삿포로·가고시마는 왕복 조회가 항상 0건이었다 (v2.47).
                    out_window=cfg.effective_window(c.route.key, "out"),
                    ret_window=cfg.effective_window(c.route.key, "ret"),
                    currency=cfg.currency, direct_only=cfg.direct_only,
                )
            except Exception:  # noqa: BLE001 - 검증 실패가 알림을 막지 않는다
                return c, None

        # **시간 상한을 반드시 둔다.** 상한 없이 391건을 돌렸다가 실행이
        # 40분을 넘겼다. 주의: `with ThreadPoolExecutor`는 블록을 나갈 때
        # 제출된 작업을 **모두 기다린다** — 그래서 future.cancel()로는 못 막는다.
        # 마감이 지나면 **새로 제출하지 않는** 방식이어야 실제로 멈춘다 (v2.17).
        import time as _t
        from concurrent.futures import (FIRST_COMPLETED, ThreadPoolExecutor,
                                        wait as _wait)
        started = _t.monotonic()
        budget = max(60, min(cfg.verify_budget_min, _left_min() - 4) * 60)   # 실행 상한 안에서 (v2.69)
        gate_reset(started + budget)
        ok = done_n = 0
        it = iter(targets)
        with ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
            inflight = {}
            while True:
                while (len(inflight) < cfg.concurrency
                       and _t.monotonic() - started < budget):
                    nxt = next(it, None)
                    if nxt is None:
                        break
                    inflight[pool.submit(one, nxt)] = nxt
                if not inflight:
                    break
                fin, _pending = _wait(list(inflight), return_when=FIRST_COMPLETED)
                for fut in fin:
                    inflight.pop(fut, None)
                    done_n += 1
                    try:
                        c, price = fut.result()
                    except Exception:  # noqa: BLE001
                        continue
                    if price:            # 실패가 기존 값을 지우지 않게 (v2.70)
                        c.rt_price = price
                        ok += 1
                        state.rt_prices[c.key] = {
                            "price": price,
                            "at": _dt_now(),
                        }
        left = len(targets) - done_n
        if left:
            log.info("왕복 검증 예산(%d분) 소진 → %d건은 다음 실행으로",
                     cfg.verify_budget_min, left)
        from app.search import roundtrip_shape
        sh = roundtrip_shape()
        tot = sum(sh.values()) or 1
        log.info("왕복 실가 확인: %d/%d건 · 편도합산보다 싼 것 %d건 · "
                 "응답 구성 legs1 %d(%.0f%%) legs2 %d(%.0f%%) 기타 %d",
                 ok, len(targets),
                 sum(1 for c in targets if c.rt_price and c.rt_price < c.price),
                 sh["legs1"], sh["legs1"] / tot * 100,
                 sh["legs2"], sh["legs2"] / tot * 100, sh["other"])
        cheaper = sum(1 for c in targets if c.rt_price and c.rt_price < c.price)
        state.meta.setdefault("last_run", {}).update({
            "rt_asked": len(targets), "rt_ok": ok, "rt_cheaper": cheaper,
            "rt_pool": len([c for c in engine.verify_pool(cfg, cs)
                            if not c.is_cross]),
        })
        state.meta["rt_shape"] = sh
        state.meta["rt_stats"] = {
            "targets": len(targets), "ok": ok, "cheaper": cheaper,
            "gain_sum": sum((c.price - c.rt_price) for c in targets
                            if c.rt_price and c.rt_price < c.price),
        }
        return ok

    # 왕복 실가를 **판정 전에** 붙인다. 편도 합산만으로 줄을 세우면 오는 편
    # 편도가 폭등한 조합이 뒤로 밀려 후보에도 못 오른다 (v2.09).
    verify_combos(combos)
    alerts = engine.process(cfg, state, combos, today)
    log.info("콤보 %d개, 알림 후보 %d건", len(combos), len(alerts))

    def verify_roundtrips(alerts_):
        """미리보기용 — 조합에 이미 붙은 왕복 실가를 알림 객체로 옮긴다."""
        for a in alerts_ or []:
            a.rt_price = a.combo.rt_price


    # ---- tfs 시간 필터 필드 의미 확인 (DRY_RUN=tfs) ----
    # 구글 UI URL에서 FlightData 안에 8·9·10·11 네 칸이 시간 관련임을 확인했다.
    # 어느 칸이 출발이고 어느 칸이 도착인지는 **쏴 보고** 정한다.
    if tfs_probe:
        from app import tfs as TFS
        from app.search import fetch_by_tfs, parse_time
        cases = [
            ("필터 없음", None),
            ("8·9 = 6,13", (6, 13, None, None)),
            ("10·11 = 6,13", (None, None, 6, 13)),
            ("8·9 = 18,23", (18, 23, None, None)),
        ]
        lines = ["🧪 <b>tfs 시간 필터 진단</b>", "인천→오사카 편도 2026-09-17"]
        probe_rows = []
        for label, times in cases:
            q = TFS.build_tfs(
                [TFS.flight_data("2026-09-17", "ICN", "KIX", times=times)],
                adults=cfg.adults, trip=2)
            try:
                res = fetch_by_tfs(q, cfg.currency) or []
            except Exception as e:  # noqa: BLE001
                probe_rows.append({"label": label, "times": times,
                                   "error": str(e)[:200]})
                lines.append(f"· {label}: 실패 {str(e)[:60]}")
                continue
            deps, arrs = [], []
            for it in res:
                fl = (getattr(it, "flights", None) or [None])[0]
                if not fl:
                    continue
                d = parse_time(getattr(getattr(fl, "departure", None), "time", None))
                a = parse_time(getattr(getattr(fl, "arrival", None), "time", None))
                if d:
                    deps.append(d.hour)
                if a:
                    arrs.append(a.hour)
            rng = lambda v: f"{min(v)}~{max(v)}시" if v else "없음"
            probe_rows.append({
                "label": label, "times": times, "n": len(res),
                "dep_min": min(deps) if deps else None,
                "dep_max": max(deps) if deps else None,
                "arr_min": min(arrs) if arrs else None,
                "arr_max": max(arrs) if arrs else None,
                "dep_hours": sorted(set(deps)), "arr_hours": sorted(set(arrs)),
            })
            lines.append(f"· <b>{label}</b> {len(res)}편 · "
                         f"출발 {rng(deps)} · 도착 {rng(arrs)}")
        notify.send("\n".join(lines))
        # 텔레그램으로만 보내면 내용을 옮겨 받기가 번번이 실패했다.
        # 파일로도 남기면 저장소에서 바로 확인할 수 있다.
        try:
            import json as _json
            from pathlib import Path as _P
            _P("data").mkdir(exist_ok=True)
            _P("data/tfs_probe.json").write_text(
                _json.dumps(probe_rows, ensure_ascii=False, indent=1),
                encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.info("tfs 진단 파일 기록 실패: %s", str(e)[:120])
        log.info("tfs 진단 전송 완료")
        return 0

    # ---- 네이버 브라우저 탐침 (DRY_RUN=naver) ----
    # 구글 가격이 이미 있는 날짜쌍으로 시험해야 "뚫리나"와 "다른 게 있나"를
    # 한 번에 알 수 있다. 결과는 data/naver_probe.json 에 남긴다.
    if naver_probe:
        from pathlib import Path as _P
        from app import naver_browser_probe as nvb
        best: dict = {}
        for c in combos:
            k = c.route.key
            if k not in best or c.price < best[k].price:
                best[k] = c
        # 국제선을 한 노선(오사카)만 보고 판단하면 성급하다.
        # 국내선 1 + 서로 다른 국제선 도시 4곳으로 교차검증한다 (v1.68).
        picked, seen_city = [], set()
        dom = [c for c in best.values() if getattr(c.route, "domestic", False)]
        if dom:
            picked.append(min(dom, key=lambda x: x.price))
        for c in sorted(best.values(), key=lambda x: x.price):
            if getattr(c.route, "domestic", False):
                continue
            city = engine._seoul_group(cfg, c.route)
            if city in seen_city:
                continue
            seen_city.add(city)
            picked.append(c)
            if len(picked) >= 5:
                break
        # 오는 편(CJU→GMP)이 왜 0행인지 **페이지를 직접 본 적이 없다.**
        # 숫자만 보고 다섯 번을 고쳤다. 실패하는 방향을 탐침에 명시적으로 넣는다.
        # 오는 편이 8월만 되고 9월부터 전멸한다. 원인 불명 → **추측하지 말고
        # 성공 날짜와 실패 날짜를 나란히 열어 차이를 본다** (v1.85).
        # v2.57: 동남아 6도시 탐침. 7/26 국제선 탐침은 일본만(오사카 +10% ·
        # 후쿠오카 -2% → 이득 없음) 봤고 동남아는 미측정이다. 비엣젯·에어아시아처럼
        # 자사 직판이 강한 LCC는 네이버 쪽이 쌀 수 있다. 도시마다 **현재 화면값(pay)
        # 최저 조합 3개**를 골라 같은 날짜쌍으로 네이버를 연다. 비교 기준은 편도합산이
        # 아니라 pay(편도합산·왕복실가 중 싼 쪽) — 구글 왕복이 이미 싼데 편도합산과
        # 비교하면 네이버가 싸 보이는 착시가 난다. 18건 × 약 25초 ≈ 8분.
        cases = []
        probe_codes = ("HKG", "MFM", "HAN", "DAD", "SGN", "BKK")
        for code in probe_codes:
            cs = sorted((c for c in combos if not c.is_cross
                         and c.route.destination == code), key=lambda x: x.pay)[:3]
            for c in cs:
                cases.append({
                    "origin": c.route.origin, "dest": c.route.destination,
                    "dep": c.dep.strftime("%Y%m%d"), "ret": c.ret.strftime("%Y%m%d"),
                    "domestic": False, "google_price": c.pay,
                    "google_kind": "왕복" if c.rt_price and c.rt_price <= c.price else "편도합산",
                    "label": f"{c.route.label} {c.dep:%m/%d}~{c.ret:%m/%d}",
                })
        log.info("네이버 탐침 %d건 시작", len(cases))
        res = nvb.run(cases, cfg.adults, _P("data/naver_probe.json"),
                      reset_every=3, delay=tuple(cfg.naver_delay_sec))
        # 수집한 행을 파서에 태워 **구글과 같은 조건으로** 비교한다.
        from app import naver as NV
        lines = ["🧪 <b>네이버 검증</b>", res.get("note", "")]
        for r, c in zip(res.get("cases", []), cases):
            rows = (r.get("rows") or {}).get("texts") or []
            dom = c["domestic"]
            route_key = f"{c['origin']}-{c['dest']}"
            best = NV.pick_best(
                rows, domestic=dom,
                out_window=cfg.window_for(route_key, "out"),
                ret_window=None if dom else cfg.window_for(route_key, "ret"),
                direct_only=cfg.direct_only)
            g_per = round(c["google_price"] / max(cfg.adults, 1))
            g_kind = c.get("google_kind", "")
            n_raw = len(rows)
            drop = sum(1 for x in rows if NV.has_spend_condition(x))
            lines.append("")
            lines.append(f"<b>{r['label']}</b> · 행 {n_raw}개(실적조건 {drop}개 제외)")
            if not best:
                lines.append(f"조건 맞는 값 없음 · 구글 {g_per:,}원/인")
                continue
            if dom:
                nv_per = best["price"] * 2      # 편도 → 왕복 환산
                lines.append(f"네이버 {nv_per:,}원/인 (편도 {best['price']:,}×2, "
                             f"{best['seat']}) / 구글 {g_per:,}원/인")
            else:
                nv_per = best["price"]
                lines.append(f"네이버 {nv_per:,}원/인 / 구글 {g_per:,}원/인"
                             f"{f' ({g_kind})' if g_kind else ''}")
            gap = (nv_per - g_per) / max(g_per, 1) * 100
            lines.append(f"→ 네이버가 {abs(gap):.0f}% {'싸다' if gap < 0 else '비싸다'}"
                         f" · {best['airline']}")
        notify.send("\n".join(lines))
        log.info("네이버 탐침 종료 · data/naver_probe.json 기록")
        return 0

    # ---- 깃허브 입력이 월만 준 경우: 가벼운 한 통 ----
    if brief:
        stamp = (dt.datetime.now(dt.timezone.utc)
                 + dt.timedelta(hours=9)).strftime("%m/%d %H:%M")
        for _m in notify.format_board(cfg, combos, stamp, today, manual_month,
                                      narrow=bool(state.meta.get("board_narrow"))):
            notify.send(_m)
        log.info("월 요약 전송 (%s월) · 상태 저장하지 않음", manual_month)
        return 0

    # ---- 다이제스트: 수동 모드이거나 텔레그램 /digest 요청이 있을 때 ----
    if wants_brief and not digest:
        stamp = (dt.datetime.now(dt.timezone.utc)
                 + dt.timedelta(hours=9)).strftime("%m/%d %H:%M")
        for _m in notify.format_board(cfg, combos, stamp, today, digest_month,
                                      narrow=bool(state.meta.get("board_narrow"))):
            notify.send(_m)
        log.info("텔레그램 월 요약 처리 완료 (%s월)", digest_month)

    if wants_digest and not digest:
        # 부제는 두지 않는다 — 제목이 이미 "전체 시세 · N월 출발"이라 같은 말이다.
        for _m in notify.format_digest(cfg, combos, "", today, digest_month):
            notify.send(_m)
        log.info("텔레그램 요청 처리 완료 (월=%s)", digest_month or "전체")

    if digest:
        for _m in notify.format_digest(cfg, combos, "", today, manual_month):
            notify.send(_m)
        log.info("다이제스트 전송 완료 (월=%s) · 상태 저장하지 않음",
                 manual_month or "전체")
        return 0

    # ---- 미리보기 모드: 기준가와 무관하게 지금 최저가를 실제로 보내본다 ----
    if preview:
        pv = engine.preview_alerts(cfg, combos)
        log.info("미리보기 모드: 노선별 최저 %d건 전송 예정", len(pv))
        if not pv:
            log.info("콤보가 아직 없어 보낼 것이 없음")
            return 0
        verify_roundtrips(pv)
        notify.send("🔎 <b>미리보기</b>\n"
                    "기준가와 무관하게 <b>지금 최저가</b>를 보여드립니다.\n"
                    "실제 특가 알림이 아니고, 기록도 남기지 않습니다.")
        for msg in notify.format_alerts(cfg, pv, combos):
            notify.send(msg)
        log.info("미리보기 전송 완료 · 상태 저장하지 않음")
        return 0

    verify_roundtrips(alerts)

    if alerts:
        sent_ok = True
        # **표시된 것만** 보냄으로 기록한다. 예전엔 알림 후보 전부를 기록해,
        # 메시지에 안 나간 조합까지 "이미 알렸다"고 억제됐다 (v2.19).
        shown: list = []
        sent_ok = True
        for msg in notify.format_alerts(cfg, alerts, combos, used=shown):
            if not notify.send(msg):
                sent_ok = False
        if sent_ok:
            engine.mark_sent(state, shown)  # 전송 실패 시 다음 실행에서 재시도

    # 관측 기간 중에는 하루 1회 형성 중인 기준가 요약 전송
    obs = engine.observation_report(cfg, state, today)
    if obs:
        deliver(obs)

    # 관측 기간이라 알림이 아직 없을 때, DRY_RUN 실행이면 왕복 조회가 실제로
    # 되는지 미리 확인한다. 7/28 첫 알림까지 기다리지 않고 검증하기 위함 (v1.12.1).
    # 전송·저장 없이 로그만 남긴다.
    if dry and not alerts and combos and cfg.verify_roundtrip:
        log.info("=== 왕복 검증 사전 점검 (DRY_RUN) ===")
        # 노선별 최저가 1건씩. 전체 최저 3건만 뽑으면 한 노선에 몰려서
        # (2026-07-25 1차 점검이 전부 나고야였음) 노선 간 차이를 못 본다.
        cheapest_per_route: dict[str, object] = {}
        for c in combos:
            cur = cheapest_per_route.get(c.route.key)
            if cur is None or c.price < cur.price:
                cheapest_per_route[c.route.key] = c
        ok = 0
        for c in [x for x in sorted(cheapest_per_route.values(),
                                    key=lambda x: x.route.key) if not x.is_cross]:
            rt = search_roundtrip(
                c.route.origin, c.route.destination,
                c.dep.isoformat(), c.ret.isoformat(),
                adults=cfg.adults,
                out_window=cfg.effective_window(c.route.key, "out"),
                ret_window=cfg.effective_window(c.route.key, "ret"),
                currency=cfg.currency, direct_only=cfg.direct_only,
                diag=True,
            )
            if rt:
                ok += 1
                gap = (rt - c.price) / c.price * 100
                log.info("  %s %s~%s %d박: 편도2장 %d / 왕복티켓 %d (왕복이 %+.0f%%)",
                         c.route.key, c.dep, c.ret, c.nights, c.price, rt, gap)
            else:
                log.info("  %s %s~%s %d박: 왕복 조회 실패 (편도합산 %d)",
                         c.route.key, c.dep, c.ret, c.nights, c.price)
            polite_delay(cfg.request_delay_sec)
        log.info("=== 사전 점검 결과: %d건 중 %d건 확보 ===",
                 len(cheapest_per_route), ok)

    # ---- 고정판 갱신 (알림 없이 조용히) ----
    if cfg.live_board and not dry:
        stamp = (dt.datetime.now(dt.timezone.utc)
                 + dt.timedelta(hours=9)).strftime("%m/%d %H:%M")
        try:
            def _board():
                return notify.upsert_board(
                    notify.format_board(cfg, combos, stamp, today,
                                        status=engine.run_status(cfg, state, combos),
                                        narrow=bool(state.meta.get("board_narrow"))),
                    state.board_ids())
            notify.REJECTED_LONG.clear()
            state.meta["board_ids"] = _board()
            if notify.REJECTED_LONG and not state.meta.get("board_narrow"):
                # 텔레그램이 길다고 거절 → 예전 묶음으로 바로 다시, 앞으로도 그렇게 (v2.77)
                log.info("고정판 묶음이 길어 거절됨 → 예전 방식으로 되돌림")
                state.meta["board_narrow"] = True
                state.meta["board_ids"] = _board()
            log.info("고정판 갱신 완료")
        except Exception as e:  # noqa: BLE001 - 고정판 실패가 알림을 막지 않는다
            log.info("고정판 갱신 실패: %s", str(e)[:150])

    # 한 바퀴(전 조합 1회 훑기) 완료 보고
    if cycle_done:
        sub = engine.cycle_report(cfg, state, today, len(engine.all_legs(cfg, today)))
        if sub:
            for _m in notify.format_digest(cfg, combos, sub, today):
                deliver(_m)
            log.info("한 바퀴 완료 보고 전송")
        else:
            log.info("한 바퀴 완료 (보고는 정책상 생략)")

    err = engine.failure_alert_needed(cfg, state)
    if err:
        deliver(err)

    # DRY_RUN은 아무것도 바꾸지 않는다 (v1.12.2 버그 수정).
    # 이전에는 테스트 실행이 상태를 저장해서 두 가지 사고를 냈다:
    #   1. 관측 리포트를 "보냈음"으로 기록 → 그날 실제 텔레그램 리포트가 누락
    #   2. 알림을 "전송했음"으로 기록 → 진짜 실행이 중복으로 보고 건너뜀
    if dry:
        log.info("DRY_RUN: 상태를 저장하지 않고 종료 (수집분 폐기, 다음 실행에서 재수집)")
        return 0

    if (cfg.google_browser and google_shut() and legs and _left_min() > 1
            and not (gb and gb.stopped.startswith("중단"))):
        state.meta["google_http_ok"] = http_canary(cfg, legs)
    state.meta.setdefault("last_run", {})["total_min"] = round(RUN_BUDGET_MIN - _left_min(), 1)
    state.meta.pop("last_crash", None)
    if not (brief or digest or naver_probe or tfs_probe):
        state.meta["last_end"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    state.save()
    return 0


def too_soon(meta: dict, event: str, now: dt.datetime | None = None) -> bool:
    """예약 실행인데 앞 실행이 끝난 지 얼마 안 됐나 (v2.80).

    예약을 촘촘히 걸어 GitHub이 건너뛰는 몫을 메우더라도 구글을 연달아 두드리지 않게 한다.
    수동 실행(workflow_dispatch)은 언제나 돈다.
    """
    if event != "schedule" or not meta.get("last_end"):
        return False
    gone = (now or dt.datetime.now(dt.timezone.utc)) - dt.datetime.fromisoformat(meta["last_end"])
    return dt.timedelta(0) <= gone < dt.timedelta(hours=SCHEDULE_GAP_H)


def _run_guarded() -> int:
    """어디서 죽어도 **수집분과 원인을 저장한다** (v2.69).

    12/22 22시 실행이 62분 만에 실패(X)했는데 로그를 밖에서 볼 수 없고, 죽으면
    커밋도 안 돼 원인도 30분치 수집도 사라졌다. 예외를 잡아 meta.last_crash에
    위치·오류를 남기고 상태를 저장한 뒤 정상 종료해 커밋 단계가 돌게 한다.
    """
    import traceback
    try:
        return main()
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        log.error("실행 중 예외 — 수집분과 원인을 저장하고 종료\n%s", tb)
        st = _RUN.get("state")
        if st is not None and (os.environ.get("DRY_RUN") or "").strip() == "":
            st.meta["last_crash"] = {
                "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                "error": f"{type(e).__name__}: {str(e)[:300]}",
                "trace": tb[-2500:],
                "min": round(RUN_BUDGET_MIN - _left_min(), 1),
            }
            try:
                st.save()
            except Exception:  # noqa: BLE001
                log.exception("상태 저장도 실패")
        return 0


if __name__ == "__main__":
    # 앞 실행을 기다렸다 시작했으면 최신 가격·코드로 다시 시작한다 (v2.75)
    from app import gitsync
    if gitsync.prepare():
        sys.stdout.flush()
        os.execv(sys.executable, [sys.executable, *sys.argv])
    try:
        import json as _json
        _meta = _json.loads((pathlib.Path(__file__).parent / "data" / "meta.json").read_text())
    except Exception:  # noqa: BLE001
        _meta = {}
    if too_soon(_meta, os.environ.get("GITHUB_EVENT_NAME", "")):
        log.info("앞 실행이 끝난 지 %.1f시간이 안 돼 이번 예약은 쉰다", SCHEDULE_GAP_H)
        sys.exit(0)
    sys.exit(_run_guarded())
