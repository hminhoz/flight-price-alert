"""네이버 국제선 왕복 수집기 — 2026-12-16 이후의 주 수집원 (v2.71).

왜: 구글이 12/16에 항공권 페이지를 새 빌드로 바꿔 검색 조건(tfs)을 무시하고 첫 화면만
준다. 공개 라이브러리(fli·fast-flights)도 같은 방식이라 고친 판이 없다. 네이버 국제선은
9/30 탐침에서 같은 실행 환경으로 18/18 읽혔다.

구글과 다른 점: 편도 다리가 아니라 **왕복 조합(노선·출발일·박수) 하나가 페이지 하나**다.
한 줄에 가는 편·오는 편·왕복 총액(1인)이 다 있어 별도 왕복 확인이 필요 없다.
교차 조합(인천 출발/김포 귀국)은 조회할 수 없다.
"""
from __future__ import annotations

import datetime as dt
import logging
import random
import time

from . import naver as NV

log = logging.getLogger(__name__)

RESET_EVERY = 3          # 연속 검색 차단 대책: 3건마다 세션 새로 (9/30 실측으로 정함)
REST_SEC = 300           # 그때 한 번 쉬는 시간
STOP_AFTER_EMPTY = 6     # 서로 다른 노선이 연속 이만큼 0행이면 막힌 것으로 본다

_ROWS_JS = """async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const pick = () => Array.from(document.querySelectorAll("[class*=combination_inner]"))
    .filter(e => (e.innerText || "").includes("원"));
  for (let a = 0; a < 14 && !pick().length; a++) await sleep(1000);
  // 결과는 흘러 들어온다. 개수가 멎을 때까지 내려가며 기다린다 (최대 약 14초)
  let prev = -1, still = 0;
  for (let s = 0; s < 20 && still < 3; s++) {
    window.scrollTo(0, document.body.scrollHeight);
    await sleep(700);
    const n = pick().length;
    still = n === prev ? still + 1 : 0; prev = n;
    if (n >= 400) break;
  }
  const out = new Set();
  for (const e of pick())
    out.add(e.innerText.split("\\n").map(x => x.trim()).filter(Boolean).join(" | ").slice(0, 460));
  return {rows: Array.from(out).slice(0, 400), title: document.title,
          text: (document.body.innerText || "").slice(0, 600)};
}"""


def key_of(route_key: str, dep: dt.date, nights: int) -> str:
    return f"{route_key}|{dep.isoformat()}|{nights}n"      # Combo.key와 같은 형식


def candidates(cfg, today: dt.date) -> list[tuple]:
    from .engine import is_excluded_departure
    out = []
    for r in cfg.routes:
        if r.domestic or r.key in set(cfg.known_empty or []):
            continue
        d = max(cfg.period_start, today + dt.timedelta(days=1))
        while d <= cfg.period_end:
            if not is_excluded_departure(cfg, d):
                out += [(r, d, n) for n in cfg.trip_nights
                        if d + dt.timedelta(days=n) <= cfg.period_end]
            d += dt.timedelta(days=1)
    return out


def _iso_ago(hours: float) -> str:
    return (dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(hours=hours)).isoformat(timespec="seconds")


def plan(cfg, known: dict, today: dt.date) -> list[tuple]:
    """이번에 볼 순서. 하루에 전부 볼 수 없으니 **고르게 넓히면서 싼 것은 자주 본다**.

    · 넓히기: 도시×월마다 하나씩 돌아가며, 안 본 것 → 오래된 것 순
    · 다시 보기: 도시×월별 최저 3개 중 확인한 지 20시간 넘은 것
    넓히기 3 : 다시 보기 1 비율. 20시간 안에 시도한 것은 다시 보지 않는다.
    """
    from .engine import _seoul_group
    cut = _iso_ago(20)
    units: dict = {}
    for c in candidates(cfg, today):
        units.setdefault((_seoul_group(cfg, c[0]), c[1].strftime("%Y-%m")), []).append(c)

    def e(c):
        return known.get(key_of(c[0].key, c[1], c[2])) or {}
    hot, wide = [], []
    for cs in units.values():
        best = sorted((c for c in cs if e(c).get("price")), key=lambda c: e(c)["price"])[:3]
        hot += [c for c in best if e(c).get("tried_at", "") < cut]
        rest = [c for c in cs if c not in best and e(c).get("tried_at", "") < cut]
        # 같은 시도 시각(=안 본 것)끼리는 날짜를 흩어 달 전체를 먼저 성기게 덮는다
        rest.sort(key=lambda c: (e(c).get("tried_at", ""), (c[1].day * 7) % 31, c[2]))
        wide.append(rest)
    # 도시×월을 돌아가며 하나씩
    spread = [col[i] for i in range(max(map(len, wide), default=0))
              for col in wide if i < len(col)]
    hot.sort(key=lambda c: e(c).get("tried_at", ""))
    out: list = []
    h = iter(hot)
    for i, c in enumerate(spread):
        if i % 3 == 0:
            x = next(h, None)
            if x:
                out.append(x)
        out.append(c)
    return out + list(h)


def choose(cfg, route, rows: list) -> tuple[dict | None, list]:
    """조건(직항·시간창·당일 도착·제외 항공사)에 맞는 최저가와, 탈락한 귀국 시각들."""
    from .search import is_excluded
    ow = cfg.effective_window(route.key, "out")
    rw = cfg.effective_window(route.key, "ret")
    ok, seen = [], set()
    for text in rows:
        legs = NV._LEG.findall(text or "")
        r = NV.parse_intl(text)
        if not r or not r["direct"] or len(legs) < 4:
            continue
        if r["out_from"] != route.origin or r["out_to"] != route.destination:
            continue
        if r["ret_from"] != route.destination or r["ret_to"] != route.origin:
            continue        # 네이버가 김포/인천을 섞어 주는 줄은 버린다 (공항이 바뀐다)
        if "피치" in r["airline"] and cfg.exclude_airlines or is_excluded("", r["airline"]):
            continue
        r["out_arr"] = NV._to_time(*legs[1][:2])
        r["ret_arr"] = NV._to_time(*legs[3][:2])
        o, b = r["out_dep"], r["ret_dep"]
        if None in (o, b, r["out_arr"], r["ret_arr"]):
            continue
        nextday = r["ret_arr"] < b
        if not (ow[0] <= o <= ow[1]):
            continue
        if not (rw[0] <= b <= rw[1]) or (
                nextday and cfg.return_arrive_same_day and not route.next_day_ok):
            seen.add(f"{b:%H:%M}" + ("(+1)" if nextday else ""))
            continue
        # 실적 조건 = 못 살 수도 있는 값. 특정 카드 전용도 '카드조건'으로 표시한다
        r["spend"] = r["card_cond"]
        r["card_cond"] = "모든 결제수단" not in text
        ok.append(r)
    # 누구나 낼 수 있는 값 먼저, 실적 조건부는 그것밖에 없을 때만
    ok.sort(key=lambda r: (r["spend"], r["price"]))
    return (ok[0] if ok else None), sorted(seen)[:8]


def record(known: dict, key: str, cfg, best: dict | None, seen: list, got_rows: bool) -> str:
    """결과 기록. 0행은 '모름'이라 이전 값을 지우지 않고 시도 시각만 남긴다."""
    now = _iso_ago(0)
    e = known.setdefault(key, {"price": None})
    e["tried_at"] = now
    if not got_rows:
        return "모름"
    e.clear()
    e.update(price=None, at=now, tried_at=now)
    if not best:
        if seen:
            e["seen"] = seen
        return "없음"
    e.update(price=best["price"] * cfg.adults, airline=best["airline"],
             out_dep=f"{best['out_dep']:%H:%M}", out_arr=f"{best['out_arr']:%H:%M}",
             ret_dep=f"{best['ret_dep']:%H:%M}", ret_arr=f"{best['ret_arr']:%H:%M}",
             card_cond=best["card_cond"])
    return "가격"


def _browser_reader(adults: int):
    """(읽기 함수, 닫기 함수). 읽기 함수는 (노선, 출발일, 박수) → {rows,title,text}."""
    from . import naver_browser_probe as PB
    if not PB._ensure_playwright():
        raise RuntimeError("playwright 준비 실패")
    from playwright.sync_api import sync_playwright
    disp = PB._start_display()
    pw = sync_playwright().start()
    browser = pw.chromium.launch(
        headless=not disp,
        args=["--no-sandbox", "--disable-blink-features=AutomationControlled",
              "--disable-dev-shm-usage", "--window-size=1400,1000"])
    st = {"ctx": None, "page": None, "n": 0}

    def fresh():
        if st["ctx"]:
            try:
                st["ctx"].close()
            except Exception:  # noqa: BLE001
                pass
        st["ctx"] = browser.new_context(
            locale="ko-KR", timezone_id="Asia/Seoul",
            viewport={"width": 1400, "height": 1000},
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/139.0.0.0 Safari/537.36"))
        st["ctx"].add_init_script(PB._STEALTH)
        st["page"] = st["ctx"].new_page()

    def read(route, dep, nights):
        if st["n"] % RESET_EVERY == 0:
            fresh()
        st["n"] += 1
        page = st["page"]
        ret = dep + dt.timedelta(days=nights)
        page.goto(PB._url(route.origin, route.destination, f"{dep:%Y%m%d}",
                          f"{ret:%Y%m%d}", adults, False),
                  wait_until="domcontentloaded", timeout=40000)
        page.wait_for_timeout(4000)
        for sel in ("[class*=searchBox_btn_search]", "button[class*=btn_search]"):
            try:
                el = page.locator(sel).first
                if el.count():
                    el.click(timeout=5000)
                    break
            except Exception:  # noqa: BLE001
                continue
        return page.evaluate(_ROWS_JS)

    def close():
        for f in (browser.close, pw.stop):
            try:
                f()
            except Exception:  # noqa: BLE001
                pass
    return read, close


def collect(cfg, known: dict, today: dt.date, budget_sec: float,
            delay: tuple = (8, 16), reader=None, jobs: list | None = None) -> dict:
    """known을 **그 자리에서** 채운다(중간에 죽어도 모은 것은 남는다). 통계를 돌려준다."""
    jobs = plan(cfg, known, today) if jobs is None else jobs
    st = {"asked": 0, "ok": 0, "none": 0, "unsure": 0, "total": len(candidates(cfg, today)),
          "stopped": "", "diag": []}
    if not jobs or budget_sec < 120:
        st["stopped"] = "볼 것 없음" if not jobs else "시간 부족"
        return st
    t0 = time.monotonic()
    read, close = reader or _browser_reader(cfg.adults)
    empty = 0
    try:
        for i, (route, dep, n) in enumerate(jobs):
            if time.monotonic() - t0 > budget_sec - 45:      # 한 건 최대 소요만큼 남긴다
                st["stopped"] = "시간 상한"
                break
            if i:
                time.sleep(random.uniform(*delay))
            try:
                page = read(route, dep, n) or {}
            except Exception as e:  # noqa: BLE001 - 한 건 실패가 전체를 막지 않는다
                page = {"rows": [], "title": "오류", "text": f"{type(e).__name__}: {str(e)[:200]}"}
            rows = page.get("rows") or []
            best, seen = choose(cfg, route, rows)
            res = record(known, key_of(route.key, dep, n), cfg, best, seen, bool(rows))
            st["asked"] += 1
            st[{"가격": "ok", "없음": "none", "모름": "unsure"}[res]] += 1
            empty = 0 if rows else empty + 1
            if not rows and len(st["diag"]) < 3:
                st["diag"].append({"key": key_of(route.key, dep, n), "title": page.get("title"),
                                   "text": page.get("text")})
            if empty >= STOP_AFTER_EMPTY and not st.get("rested") \
                    and budget_sec - (time.monotonic() - t0) > REST_SEC + 300:
                # 잠깐 막힌 것일 수 있다. 한 번만 쉬고 3건 더 본다
                log.info("네이버 연속 %d건 0행 → %d초 쉬고 한 번 더", empty, REST_SEC)
                st["rested"] = True
                time.sleep(REST_SEC)
                empty = STOP_AFTER_EMPTY - 3
                continue
            if empty >= STOP_AFTER_EMPTY:
                st["stopped"] = "연속 0행 (막힘으로 보임)"
                break
    finally:
        close()
    st["min"] = round((time.monotonic() - t0) / 60, 1)
    log.info("네이버 국제선: %d건 조회 · 가격 %d · 조건 맞는 편 없음 %d · 모름 %d · %s분 %s",
             st["asked"], st["ok"], st["none"], st["unsure"], st["min"], st["stopped"])
    return st


def prune(known: dict, today: dt.date, max_age_days: int = 14) -> dict:
    cut = _iso_ago(24 * max_age_days)
    return {k: v for k, v in known.items()
            if k.split("|")[1] > today.isoformat() and v.get("tried_at", "") >= cut}
