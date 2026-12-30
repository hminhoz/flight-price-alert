"""Google Flights(fast-flights) 편도 검색 래퍼.

설계 메모:
- 왕복 검색은 '가는 편' 목록만 반환하므로 오는 편 시간 조건을 걸 수 없다.
  → 방향별 편도 검색 후 합산하는 구조 (SPEC §6 참고).
- fast-flights 3.x 는 currency=KRW, FlightQuery(max_stops=0) 를 지원한다.
- 비공식 스크래핑이므로 모든 파싱은 방어적으로: 실패한 항목은 버리고 진행.
"""
from __future__ import annotations

import datetime as dt
import logging
import random
import threading
from collections import Counter
import re
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass
class LegResult:
    price: int              # 지정 통화 총액 (성인 N명)
    airline: str
    dep_time: str           # "06:30" (24h)
    arr_time: str
    date: str               # YYYY-MM-DD
    carrier: str = ""       # 항공사 IATA 코드 (7C, OZ, KE...). 알림 링크 필터용
    off_window: bool = False  # 선호 시간대에 편이 없어 양보 시간대에서 잡은 편


_AMPM = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)?", re.IGNORECASE)


def parse_time(raw) -> dt.time | None:
    """구글 원본 [시, 분] 배열, 정수(시), '6:30 AM'/'18:05' 문자열을 모두 24h time으로.

    fast-flights는 구글 내부 payload의 시각을 가공 없이 넘긴다: [6, 30] 또는
    분이 0이면 [6] 형태 (v1.7에서 소스 확인). 문자열 케이스도 방어적으로 유지.
    """
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        if not raw:
            return None
        try:
            h = int(raw[0]) if raw[0] is not None else 0  # 구글은 0시를 null로 보냄
            m = int(raw[1]) if len(raw) > 1 and raw[1] is not None else 0
        except (TypeError, ValueError):
            return None
        return dt.time(h, m) if (0 <= h <= 23 and 0 <= m <= 59) else None
    if isinstance(raw, (int, float)):
        h = int(raw)
        return dt.time(h, 0) if 0 <= h <= 23 else None
    m = _AMPM.search(str(raw).replace("\u202f", " ").replace("\u00a0", " "))
    if not m:
        return None
    h, mi, ampm = int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper()
    if ampm == "PM" and h != 12:
        h += 12
    if ampm == "AM" and h == 12:
        h = 0
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return dt.time(h, mi)


def parse_price(raw) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    digits = re.sub(r"[^\d]", "", str(raw))
    return int(digits) if digits else None


_diag_logged: set[tuple[str, str]] = set()


_EXCLUDED: set = set()


def set_excluded_airlines(codes) -> None:
    """후보에서 뺄 항공사 코드. main이 설정에서 읽어 한 번 세팅한다."""
    _EXCLUDED.clear()
    _EXCLUDED.update(str(c).strip().upper() for c in (codes or []))


def is_excluded(code: str, name: str = "") -> bool:
    if not _EXCLUDED:
        return False
    if (code or "").strip().upper() in _EXCLUDED:
        return True
    # 코드를 못 얻은 경우를 위한 이름 보조 (피치 등)
    n = (name or "").strip().upper()
    return any(x in n for x in _EXCLUDED if len(x) > 2)


def search_leg(
    origin: str,
    dest: str,
    date: str,
    *,
    adults: int,
    window: tuple[dt.time, dt.time],
    preferred_window: tuple[dt.time, dt.time] | None = None,
    currency: str = "KRW",
    direct_only: bool = True,
    retries: int = 3,
    same_day: bool = False,
) -> LegResult | None:
    """해당 날짜·방향의 조건 만족 최저가 1건 반환. 조건 만족 편이 없으면 None.

    same_day=True 면 **도착이 출발과 같은 날**인 편만 고른다 (오는 편용, v2.48).

    반환 None 과 예외를 구분한다:
      - None: 검색은 성공했으나 조건(시간대/직항) 만족 항공편 없음
      - raises SearchError: 검색 자체가 실패 (재시도 소진)
    """
    from fast_flights import FlightsNotFound
    _soft = (FlightsNotFound, IndexError, TypeError)  # 구글이 오류/이형 페이지를 준 경우

    last_err: Exception | None = None
    soft_fails = 0
    stops = 0 if direct_only else None
    for attempt in range(retries):
        try:
            used_fallback = False
            try:
                results = _do_fetch(origin, dest, date, adults, currency, max_stops=stops)
            except _soft:
                # (v1.8) 직항 필터 쿼리 실패 → 무필터 재조회, 직항 선별은 우리가 직접
                try:
                    used_fallback = True
                    results = _do_fetch(origin, dest, date, adults, currency, max_stops=None)
                except _soft:
                    # 직항 필터·무필터 둘 다 비었다 = 응답을 못 믿는다. 예전엔 한국 시장
                    # 재조회 + 전체 반복으로 다리 하나에 최대 18번 요청했다 (v2.70 제거).
                    raise NoFlightData(f"{origin}-{dest} {date}")
            best = _pick_best(results, window, direct_only, date, origin, dest,
                              same_day=same_day)
            if best is not None:
                # 넓힌 창을 쓰는 노선(가고시마·삿포로)은 그 창 안에서 최저가를
                # 고른다. 그 노선들은 애초에 선호 시간대 편이 7~11%뿐이라
                # 오전 우선 규칙을 씌우면 오버라이드를 준 이유와 모순된다.
                # 다만 선호 시간 밖이면 반드시 표시해 사용자가 판단하게 한다.
                if preferred_window is not None:
                    pt = parse_time_str(best.dep_time)
                    if pt is not None and not (
                            preferred_window[0] <= pt <= preferred_window[1]):
                        best.off_window = True
                return best
            if not used_fallback:
                return None  # 필터 쿼리가 정상 응답 + 조건 맞는 편 없음 → 신뢰
            # 폴백 응답이 경유편 위주(직항 누락)였을 수 있어 한 번 더 본다.
            # 단 v1.24 관대 파서 도입 뒤 직항 쿼리 성공률이 크게 올라
            # 이 경로 자체가 드물다. 기회는 1회로 제한 (v1.30).
            if attempt >= 1:
                return None
            time.sleep(1.0 + random.uniform(0, 1.0))
        except Blocked:
            raise                # 차단은 재시도하지 않는다 — 두드릴수록 길어진다 (v2.64)
        except (NoResultBlock, Transient, NoFlightData, DeadlineReached):
            raise                # 페이지 단위 짧은 재시도를 이미 3번 했다 (v2.68)
        except _soft:
            soft_fails += 1
            if soft_fails >= 2:
                note_error("응답에 항공편 없음")
                raise NoFlightData(f"{origin}-{dest} {date}")
            time.sleep(2 + random.uniform(0, 2))
        except Exception as e:  # noqa: BLE001 - 비공식 라이브러리, 광범위 방어
            last_err = e
            wait = (2 ** attempt) + random.uniform(0, 1)
            log.warning("search fail %s-%s %s (try %d/%d): %s",
                        origin, dest, date, attempt + 1, retries, e)
            time.sleep(wait)
    if last_err is not None:
        if not isinstance(last_err, NoResultBlock):
            note_error(f"오류 {type(last_err).__name__}")
        raise SearchError(f"{origin}-{dest} {date}: {last_err}") from last_err
    if soft_fails:
        raise NoFlightData(f"{origin}-{dest} {date}")
    return None  # 폴백 경유편만 반복 → 조건불일치로 기록


_fallback_logged: set[tuple[str, str]] = set()


def _do_fetch(origin, dest, date, adults, currency, max_stops, korea_market=False):
    """편도 조회 1회. 테스트에서 이 함수를 바꿔치기해 시나리오를 주입한다."""
    from fast_flights import FlightQuery, Passengers, create_query
    q = create_query(
        flights=[FlightQuery(date=date, from_airport=origin, to_airport=dest,
                             max_stops=max_stops)],
        trip="one-way",
        passengers=Passengers(adults=adults),
        language="ko" if korea_market else "en-US",
        currency=currency,
    )
    return _run_query(q, korea_market)


class Blocked(RuntimeError):
    """구글이 결과 대신 차단·확인 페이지를 줬다 (v2.64).

    12월 중순부터 실행마다 편도 검색의 70~100%가 실패했다. 실행에 따라 0%도
    되고 60%도 되는 걸 보면(같은 코드·같은 날짜) 실행 서버 IP 단위로 막히는 것.
    예전엔 응답 상태를 보지 않고 본문을 파서에 넣어, 차단 페이지가 '파싱 오류'로
    둔갑해 다리마다 3번씩 재시도하며 차단을 더 깊게 만들었다.
    """

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


_err_kinds: Counter = Counter()
_err_lock = threading.Lock()


def note_error(kind: str) -> None:
    with _err_lock:
        _err_kinds[kind] += 1


def error_kinds() -> dict:
    """이번 실행의 실패 종류별 건수. data/meta.json에 남긴다 — Actions 로그는
    밖에서 못 보니 데이터에 있어야 원인을 안다 (v2.64)."""
    with _err_lock:
        return dict(_err_kinds.most_common())


REQUEST_TIMEOUT = 20      # 초
# 구글 동의(consent) 쿠키 — 없으면 일부 지역 IP에서 결과 없는 동의 화면이 온다.
# 값은 fli 라이브러리(0.11.1)가 쓰는 것. 구글이 바꾸면 갱신할 것 (v2.68).
SOCS_COOKIE = "CAISNQgQEitib3FfaWRlbnRpdHlmcm9udGVuZHVpc2VydmVyXzIwMjQwMzE3LjA5X3AwGgJlbiADGgYIgLC_rwY"
PAGE_ATTEMPTS = 2
PAGE_BACKOFF = (1.5,)


class Transient(RuntimeError):
    """곧 다시 하면 풀리는 응답(확인 페이지). 짧게 쉬고 같은 요청을 다시 한다."""

    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind
_last_page: dict = {}     # 마지막 응답의 상태·주소 (진단용)
_diag_pages: list = []    # 결과 블록 없는 응답 요약, 실행당 최대 3건 (v2.66)


class NoResultBlock(RuntimeError):
    """응답에 항공편 데이터 블록(ds:1)이 없다 — 구글 페이지 구조가 바뀌었거나 다른 페이지."""


def diag_pages() -> list:
    with _err_lock:
        return list(_diag_pages)

_BLOCK_MARKS = ("unusual traffic", "/sorry/", "detected unusual", "captcha",
                "비정상적인 트래픽", "consent.google")


def _get(params: dict) -> str:
    """구글 항공권 페이지 1회 요청. **상태·차단 여부를 확인한 뒤** 본문을 준다."""
    from primp import Client
    # 시간 제한을 둔다 (v2.65). 기본값은 무제한이라 응답 없는 요청 하나가 작업자를
    # 붙잡을 수 있다.
    client = Client(impersonate="chrome_145", impersonate_os="macos",
                    referer=True, cookie_store=True, timeout=REQUEST_TIMEOUT)
    try:
        res = client.get("https://www.google.com/travel/flights/search", params=params,   # v2.72
                         cookies={"SOCS": SOCS_COOKIE} if SOCS_COOKIE else None)
    except Exception as e:  # noqa: BLE001
        note_error(f"연결 {type(e).__name__}")
        raise
    code = getattr(res, "status_code", 200) or 200
    url = str(getattr(res, "url", "") or "")
    # "Verifying..." 봇 확인(/sgsync)은 **일시적** (v2.68). 12/22 진단 4건 중 2건이 이것.
    # fli(구글 항공권 라이브러리, 2026-11-25 실측): 같은 요청을 새 쿠키로 다시 하면
    # 바로 풀린다. 우리는 요청마다 클라이언트를 새로 만드니 쿠키가 늘 새것 — 재시도만 하면 된다.
    if "/sgsync" in url:
        raise Transient("verifying")
    if code == 429 or code == 403 or "/sorry/" in url:
        note_error(f"차단 HTTP {code}")
        raise Blocked(f"HTTP {code} {url[:80]}")
    if code >= 500:
        note_error(f"구글 HTTP {code}")
        raise RuntimeError(f"HTTP {code}")
    html = res.text
    _last_page["status"], _last_page["url"] = code, url
    head = html[:20000].lower()
    if "consent.google" in url or any(m in head for m in _BLOCK_MARKS):
        if "ds:1" not in html:          # 정상 결과 페이지엔 데이터 블록이 있다
            note_error("차단 확인페이지")
            raise Blocked(f"확인 페이지 ({url[:60]})")
    return html


def _run_query(q, korea_market=False):
    """쿼리 1건 실행. 기본 파서가 죽으면 관대 파서로 한 번 더 시도한다.

    korea_market=True면 gl=KR 파라미터를 붙여 한국 시장 기준 응답을 요청한다
    (시각·가격은 숫자 payload라 언어와 무관하게 파싱됨).

    관대 파서 폴백 (v1.20): fast-flights 기본 파서는 안 쓰는 메타데이터를
    고정 인덱스로 읽다가 취항사 많은 노선에서 IndexError로 죽는다. 그때
    app/gparse.py 가 가격·시각만 다시 뽑는다. 구글이 진짜 오류를 준
    경우에는 관대 파서도 None을 주므로 기존 재시도 흐름이 그대로 살아 있다.
    """
    # 요청은 직접 한다 (v2.64). 라이브러리의 fetch_flights_html은 같은 primp
    # 호출이지만 상태 코드를 버려 차단을 알아챌 수 없었다.
    params = dict(q.params())
    if korea_market:
        params["gl"] = "KR"
    return _parse_both(_fetch_page(params))


# ---- 구글 요청 제한 대응: 막히면 쉰다 (v2.70) ----
# 12/22 실행 4개를 3분 단위로 쪼개 보니 같은 실행(같은 IP) 안에서 성공률이
# 0/45 → 0/51 → 31/46 처럼 파도를 쳤다. 형식 변경이 아니라 요청 제한이다.
# 막힌 동안 계속 두드리면 시간만 버리고 제한만 길어진다. 쓸 수 없는 응답이 이어지면
# 모든 작업자가 함께 쉬고, 다시 몇 건만 보내 풀렸는지 본다.
GATE_AFTER = 8                 # 쓸 수 없는 응답이 연속 이만큼이면 쉰다
RATE_AFTER, RATE_MIN = 24, 0.35  # 이만큼 받아 봤는데 성공률이 이보다 낮아도 접는다
GIVE_UP_AFTER = 16             # 연속 이만큼이면 이번 실행에선 구글을 접는다 (v2.71)
GATE_PAUSES = (20, 40, 60)     # 초. 점점 길게, 최대 1분 (더 길면 풀린 구간을 놓친다)
_gate = {"bad": 0, "level": 0, "until": 0.0, "deadline": None, "paused": 0.0, "count": 0}
_gate_lock = threading.Lock()


class DeadlineReached(RuntimeError):
    """단계의 시간 상한에 닿았다 — 실패가 아니라 '아직 안 함'."""


def gate_reset(deadline: float | None = None) -> None:
    """단계(편도/왕복)를 시작할 때 부른다. deadline은 time.monotonic() 기준."""
    with _gate_lock:
        _gate.update(bad=0, level=0, until=0.0, deadline=deadline, row=0, shut=False, n=0, good=0)


def gate_shut() -> None:
    """요청 방식을 이번 실행에서 쓰지 않는다 — 한 건도 보내지 않는다 (v2.76)."""
    with _gate_lock:
        _gate["shut"] = True


def google_shut() -> bool:
    return bool(_gate.get("shut"))


def gate_stats() -> dict:
    with _gate_lock:
        return {"pauses": _gate["count"], "paused_min": round(_gate["paused"] / 60, 1)}


def _gate_wait() -> None:
    while True:
        with _gate_lock:
            now = time.monotonic()
            dl, until = _gate["deadline"], _gate["until"]
            if _gate.get("shut"):
                raise DeadlineReached("구글 응답 없음")
        if dl is not None and now >= dl:
            raise DeadlineReached()
        if now >= until:
            return
        time.sleep(min(until - now, 5, *( [max(dl - now, 0.01)] if dl is not None else [])))


def _gate_note(ok: bool) -> None:
    with _gate_lock:
        _gate["n"] = _gate.get("n", 0) + 1
        _gate["good"] = _gate.get("good", 0) + bool(ok)
        # 가끔 하나씩 성공하면 '연속' 조건에 안 걸려 30분을 다 쓴다(12/22~23 실측: 15%).
        # 비율로도 접는다. 정상일 때는 대부분 성공하므로 걸리지 않는다 (v2.71).
        if _gate["n"] >= RATE_AFTER and _gate["good"] < RATE_MIN * _gate["n"]:
            _gate["shut"] = True
        if ok:
            _gate["bad"] = _gate["level"] = _gate["row"] = 0
            return
        _gate["bad"] += 1
        _gate["row"] = _gate.get("row", 0) + 1
        if _gate["row"] >= GIVE_UP_AFTER:
            _gate["shut"] = True
            return
        now = time.monotonic()
        if _gate["bad"] >= GATE_AFTER and now >= _gate["until"]:
            pause = GATE_PAUSES[min(_gate["level"], len(GATE_PAUSES) - 1)]
            _gate["until"] = now + pause
            _gate["level"] += 1
            _gate["paused"] += pause
            _gate["count"] += 1
            _gate["bad"] = GATE_AFTER - 4      # 쉰 뒤엔 4건만 더 막혀도 다시 쉰다
            log.info("구글 요청 제한으로 보임 → %d초 쉼 (%d번째)", pause, _gate["count"])


def _fetch_page(params: dict) -> str:
    """항공편이 든 페이지를 받는다. 쓸 수 없는 응답이면 짧게 쉬고 **한 번만** 더 (v2.70).

    쓸 수 없는 응답 = 확인 페이지 · 결과 블록 없음 · 구글 오류응답 · 목록이 빈 결과.
    빈 결과는 진짜 직항 없음일 수도 있어 그대로 돌려주고 판단은 위에서 한다.
    """
    from .gparse import extract_payload, page_summary, parse_sections
    html, why = "", ""
    for a in range(PAGE_ATTEMPTS):
        _gate_wait()
        try:
            html = _get(params)
        except Transient:
            html, why = "", "확인 페이지"
        except Blocked:
            _gate_note(False)
            raise
        else:
            pl = extract_payload(html)
            if pl is False:
                why = "결과 블록 없음"
            elif pl is None:
                why = "구글 오류응답"
            else:
                try:
                    items = parse_sections([s for i in (2, 3) if len(pl) > i
                                            for s in (pl[i] or []) if isinstance(s, list)])
                except Exception:  # noqa: BLE001
                    items = None
                if items:
                    _gate_note(True)
                    note_error("재요청으로 복구" if a else "정상 응답")
                    return html
                # 12/16 새 빌드: 검색 조건을 무시하고 항공권 **첫 화면**을 준다 (v2.71)
                why = ("새 페이지(첫 화면)" if "Find Cheap Flights Worldwide" in html[:200_000]
                       or (isinstance(pl, list) and len(pl) <= 2) else "빈 결과")
                with _err_lock:
                    if sum(1 for d in _diag_pages if d.get("kind") == "빈 결과") < 2:
                        d = page_summary(html, _last_page.get("status"),
                                         _last_page.get("url", ""))
                        d["kind"] = "빈 결과"
                        d["payload"] = str(pl)[:1500]
                        _diag_pages.append(d)
        note_error(f"응답: {why}")
        _gate_note(False)
        if a + 1 < PAGE_ATTEMPTS:
            time.sleep(PAGE_BACKOFF[min(a, len(PAGE_BACKOFF) - 1)])
    if why in ("확인 페이지", "구글 오류응답"):
        raise Transient(why)
    return html


def fetch_by_tfs(tfs: str, currency: str = "KRW", korea: bool = True):
    """직접 만든 tfs로 조회한다 (라이브러리가 못 만드는 필터를 심을 때).

    시간 필터 필드는 fast_flights 스키마에 없어 tfs를 손으로 만든다.
    응답 파싱은 기존 경로를 그대로 쓴다 (app/tfs.py 참고).
    """
    params = {"tfs": tfs, "curr": currency, "hl": "ko"}
    if korea:
        params["gl"] = "KR"
    return _parse_both(_fetch_page(params))


def _parse_both(html):
    """같은 응답을 기본·관대 두 파서로 읽고 더 많이 건진 쪽을 쓴다 (v1.24).

    - 기본 파서는 `payload[3][0]`(추천 항공편) 한 구획만 읽는다.
    - 관대 파서는 뒤쪽 구획(그 외 항공편)까지 긁으므로 보통 더 많다.
    항공편이 많은 노선(김포-제주 등)에서 오전 편이 통째로 안 잡히던 원인이라
    항목 수가 많은 쪽을 채택한다. 요청은 여전히 1회다.
    """
    from fast_flights.parser import parse
    from .gparse import parse_tolerant

    from .gparse import extract_payload, page_summary
    # 결과 블록이 아예 없으면 두 파서 모두 소용없다 — 원인을 남기고 분명한 오류로 (v2.66).
    # 예전엔 라이브러리 안에서 `'NoneType' object has no attribute 'text'`로 죽어
    # 무슨 일인지 알 수 없었다.
    if extract_payload(html) is False:
        # 새 형식 페이지: 다른 데이터 블록에서 찾아본다 (v2.67)
        from .gparse import scan_blocks
        try:
            got = scan_blocks(html)
        except Exception:  # noqa: BLE001
            got = None
        if got:
            note_error("새 형식에서 복구")
            return got
        with _err_lock:
            # 크기별로 2건씩 남긴다 — 12/22 진단은 3건이 다 1.36MB였고, 85KB짜리
            # 응답은 무엇인지 못 봤다.
            big = len(html) >= 200_000
            same = [d for d in _diag_pages if (d["len"] >= 200_000) == big]
            if len(same) < 2:
                _diag_pages.append(page_summary(html, _last_page.get("status"),
                                                _last_page.get("url", "")))
        raise NoResultBlock(f"len={len(html)}")
    std = std_err = None
    try:
        std = parse(html)
    except Exception as e:  # noqa: BLE001
        std_err = e
    try:
        tol = parse_tolerant(html)
    except Exception:  # noqa: BLE001
        tol = None

    n_std, n_tol = len(std or []), len(tol or [])
    if n_tol > n_std:
        if n_std == 0 and std_err is not None:
            _log_once("recover", "TOLERANT 기본 파서 실패(%s)를 관대 파서가 복구 · %d건",
                      type(std_err).__name__, n_tol)
        else:
            _log_once("wider", "TOLERANT 구획 추가 수집: 기본 %d건 → 관대 %d건", n_std, n_tol)
        return tol
    if std is not None:
        return std
    if std_err is not None:
        raise std_err
    return []


_logged_once: set = set()


def _log_once(key: str, fmt: str, *args) -> None:
    if key in _logged_once:
        return
    _logged_once.add(key)
    log.info(fmt, *args)


_rt_shape: dict = {"legs1": 0, "legs2": 0, "other": 0}
_rt_lock = threading.Lock()


def roundtrip_shape() -> dict:
    """왕복 응답이 가는 편만(legs=1) 왔는지, 오는 편까지(legs=2) 왔는지 집계.

    v2.15에서 _do_fetch_rt를 갈아끼울 때 이 함수가 함께 지워져 main.py의
    import가 깨졌고, 40분을 다 쓴 뒤 맨 끝에서 ImportError로 죽었다 (v2.17).
    """
    with _rt_lock:
        return dict(_rt_shape)


def _note_rt_shape(n: int) -> None:
    with _rt_lock:
        _rt_shape["legs1" if n == 1 else ("legs2" if n == 2 else "other")] += 1


def _do_fetch_rt(origin, dest, dep_date, ret_date, adults, currency,
                 max_stops, korea_market=False, out_window=None, ret_window=None):
    """왕복 조회 1회. 반환 항목의 price는 왕복 총액이다.

    **가는 편·오는 편 출발 시각을 요청에 심는다** (v2.15). 구글 tfs의
    FlightData 필드 8·9가 출발 범위임을 2026-07-29 실측으로 확인했다.
    예전에는 응답에 오는 편이 안 담겨(legs=1, 실측 3,439건 전부) 귀국 시각을
    검증할 수 없었는데, 이제 **요청 단계에서 걸러진 결과만 받는다.**
    """
    from . import tfs as TFS
    legs = [
        TFS.flight_data(dep_date, origin, dest, max_stops=max_stops,
                        dep_window=(out_window[0].hour, out_window[1].hour)
                        if out_window else None),
        TFS.flight_data(ret_date, dest, origin, max_stops=max_stops,
                        dep_window=(ret_window[0].hour, ret_window[1].hour)
                        if ret_window else None),
    ]
    q = TFS.build_tfs(legs, adults=adults, trip=1)
    return fetch_by_tfs(q, currency, korea=korea_market)


def search_roundtrip(
    origin: str,
    dest: str,
    dep_date: str,
    ret_date: str,
    *,
    adults: int,
    out_window: tuple[dt.time, dt.time] | None = None,
    ret_window: tuple[dt.time, dt.time] | None = None,
    currency: str = "KRW",
    direct_only: bool = True,
    diag: bool = False,
) -> int | None:
    """해당 날짜쌍의 실제 왕복 총액 최저가. 실패하면 None (예외 안 던짐).

    왜 필요한가 (v1.12):
      편도 합산 방식은 '오는 편'을 일본 시장 편도 요금으로 잡는다. 구글이 이를
      환산해 주는데, 실측상 한국 발권 왕복 총액보다 크게 비싸다(노선별 1.5~2배).
      따라서 편도 합산가는 '변동 감지 신호'로는 쓸 수 있어도 알림에 표시할
      금액으로는 부적절하다. 알림이 확정된 조합만 왕복으로 재조회해 실구매가에
      가까운 금액을 얻는다. 실행당 몇 건뿐이라 부하 영향은 없다.

    한계: 왕복 쿼리는 '가는 편' 목록만 반환하므로 오는 편 출발 시각은 검증할 수
    없다. 시간 조건 충족 여부는 편도 검색 결과가 이미 보장하고, 이 값은 금액
    참조용이다.
    """
    stops = 0 if direct_only else None
    for korea_market in (False, True):
        try:
            results = _do_fetch_rt(origin, dest, dep_date, ret_date,
                                   adults, currency, stops, korea_market,
                                   out_window=out_window, ret_window=ret_window)
        except (Blocked, DeadlineReached):
            return None          # 차단이면 시장을 바꿔도 같은 IP다 (v2.64)
        except Exception as e:  # noqa: BLE001 - 검증 실패는 알림을 막지 않는다
            log.info("RTVERIFY %s-%s %s/%s 실패(korea=%s): %s",
                     origin, dest, dep_date, ret_date, korea_market, str(e)[:120])
            continue
        if diag:
            # 왕복 응답의 항목 구조를 확인한다. 왕복은 항목 하나에 가는 편+오는 편이
            # 함께 담길 수 있어(legs=2), 편도용 직항 판정(legs==1)이 오작동할 소지가
            # 있다. 2026-07-25 왕복가가 편도합산보다 비싸게 나온 원인 후보.
            shapes = [(len(getattr(i, "flights", None) or []),
                       parse_price(getattr(i, "price", None)))
                      for i in (results or [])[:8]]
            log.info("RTDIAG %s-%s %s: 항목 %d개, (구간수,가격) %s",
                     origin, dest, dep_date, len(results or []), shapes)
            if results:
                log.info("RTDIAG 샘플=%s", repr(results[0])[:500])
        best = None
        for item in results or []:
            try:
                legs = getattr(item, "flights", None) or []
                with _rt_lock:
                    k = "legs1" if len(legs) == 1 else (
                        "legs2" if len(legs) == 2 else "other")
                    _rt_shape[k] += 1
                # 왕복 응답은 legs가 1(가는 편만) 또는 2(가는 편+오는 편)일 수 있다.
                # 각 방향이 직항이면 되므로 2까지 허용한다.
                if direct_only and len(legs) not in (1, 2):
                    continue
                price = parse_price(getattr(item, "price", None))
                if not price or price <= 0:
                    continue
                # 시간 조건은 **요청 단계에서 이미 걸렸다**(tfs 필드 8·9, v2.15).
                # 아래는 응답에 오는 편이 담긴 드문 경우의 보조 확인이다.
                if ret_window is not None and len(legs) == 2:
                    rt_t = parse_time(
                        getattr(getattr(legs[1], "departure", None), "time", None))
                    if rt_t is None or not (ret_window[0] <= rt_t <= ret_window[1]):
                        continue
                if out_window is not None:
                    t = parse_time(getattr(getattr(legs[0], "departure", None), "time", None))
                    if t is None or not (out_window[0] <= t <= out_window[1]):
                        continue
                if best is None or price < best:
                    best = price
            except Exception:
                continue
        if best is not None:
            return best
        # 예외 없이 **0건**인 경우도 남긴다. 예외만 기록하니 삿포로·가고시마가
        # 한 달 넘게 매번 0건이어도 로그에 아무 흔적이 없었다 (v2.47).
        log.info("RTVERIFY %s-%s %s/%s 결과 0건(korea=%s, 항목 %d)",
                 origin, dest, dep_date, ret_date, korea_market, len(results or []))
    return None


class SearchError(RuntimeError):
    pass


class NoFlightData(RuntimeError):
    """검색은 됐으나 해당 날짜/노선에 파싱 가능한 가격 데이터가 없음."""


# 실제 운항편이 몇 시에 몰려 있는지 집계한다 (v1.32).
# 시간창 override의 정당성을 감으로가 아니라 데이터로 판단하기 위한 것.
# 시간창에 걸려 탈락한 편까지 포함해 '직항 전체'의 출발 시각을 센다.
_time_hist: dict[tuple[str, str], "Counter"] = {}
_hist_lock = threading.Lock()


def time_histogram() -> dict:
    """{(origin, dest): {시(0~23): 편수}}. 실행 단위로 누적된다."""
    with _hist_lock:
        return {k: dict(v) for k, v in _time_hist.items()}


def _note_departure(origin: str, dest: str, hour: int) -> None:
    with _hist_lock:
        _time_hist.setdefault((origin, dest), Counter())[hour] += 1


def parse_time_str(s: str | None) -> dt.time | None:
    """'16:20' → time(16, 20). 저장된 dep_time을 되읽을 때 쓴다."""
    try:
        h, m = str(s).split(":")
        return dt.time(int(h), int(m))
    except Exception:  # noqa: BLE001
        return None


# 조건에 걸려 **탈락한 직항편의 시각**을 다리별로 남긴다 (v2.62).
# 동계 스케줄(10/25~)로 가고시마·마카오 귀국편 시각이 바뀌어 11·12월이 통째로
# 비었는데, 저장된 데이터엔 "편 없음"만 있어 무엇이 몇 시에 뜨는지 알 수 없었다.
# Actions 로그는 밖에서 볼 수 없으니 **데이터에 남겨야** 진단이 된다.
_rejected: dict = {}
_rej_lock = threading.Lock()


def pop_rejected(origin: str, dest: str, date: str) -> list:
    with _rej_lock:
        return _rejected.pop((origin, dest, date), [])


def _pick_best(results, window, direct_only, date, origin="?", dest="?",
               count_hist: bool = True, same_day: bool = False) -> LegResult | None:
    lo, hi = window
    best: LegResult | None = None
    n_items = n_direct = n_price = n_time = n_next = 0
    seen: set = set()
    for item in results or []:
        try:
            n_items += 1
            legs = getattr(item, "flights", None) or []
            if direct_only and len(legs) != 1:
                n_direct += 1
                continue
            price = parse_price(getattr(item, "price", None))
            if not price or price <= 0:
                n_price += 1
                continue
            first = legs[0]
            if is_excluded(getattr(item, "type", "") or "",
                           str(getattr((getattr(item, "airlines", None) or [None])[0],
                                       "name", "") or "")):
                continue
            dep = getattr(getattr(first, "departure", None), "time", None)
            arr = getattr(getattr(first, "arrival", None), "time", None)
            t = parse_time(dep)
            if t is not None and count_hist:
                _note_departure(origin, dest, t.hour)
            if t is None or not (lo <= t <= hi):
                n_time += 1
                if t is not None:
                    seen.add(f"{t:%H:%M}")
                continue
            # **익일 도착 배제** (v2.48). 사용자 목표는 "돌아오는 날 밤 12시 전
            # 인천 도착"인데 18시 이후 출발 규칙은 일본(2시간)에서만 그 뜻이었다.
            # 동남아는 비행 4.5~5.5시간 + 시차 1~2시간이라 21~23시 출발이 전부
            # 다음 날 새벽 도착이었다(실측 방콕·하노이·다낭·호치민 100%, 홍콩
            # 19시 이후 100%). 출발 현지시각 < 도착 한국시각이면 당일이다 —
            # 이 노선들은 비행+시차가 4.5~8시간이라 자정을 넘기면 반드시
            # 도착 시각이 출발 시각보다 작아진다.
            at = parse_time(arr)
            if same_day and at is not None and at < t:
                n_next += 1
                seen.add(f"{t:%H:%M}(+1)")
                continue
            airlines = getattr(item, "airlines", None) or []
            a0 = airlines[0] if airlines else None
            name = getattr(a0, "name", None) or (str(a0) if a0 is not None else "?")
            # item.type 이 IATA 코드다 (경유편은 'multi'). 링크 필터에 쓴다.
            code = getattr(item, "type", "") or ""
            if is_excluded(code, str(name)):
                continue          # 제외 항공사는 후보에서 뺀다
            cand = LegResult(
                price=price, airline=str(name),
                carrier="" if code == "multi" else str(code),
                dep_time=t.strftime("%H:%M"),
                arr_time=(parse_time(arr).strftime("%H:%M") if parse_time(arr) else "?"),
                date=date,
            )
            if best is None or cand.price < best.price:
                best = cand
        except Exception:  # 항목 하나 파싱 실패는 무시하고 계속
            continue
    if best is None and seen:
        with _rej_lock:
            _rejected[(origin, dest, date)] = sorted(seen)[:8]
    # 진단: 결과는 있는데 조건 통과가 0건이면, 왜 탈락했는지 + 원본 샘플을 노선당 1회 기록
    if best is None and n_items and (origin, dest) not in _diag_logged:
        _diag_logged.add((origin, dest))
        sample = repr(results[0])[:400]
        log.info("DIAG %s-%s %s: 항목 %d개 전원 탈락 (직항아님 %d · 가격파싱 %d · 시간창밖 %d · "
                 "익일도착 %d, 시간창 %s~%s) 샘플=%s",
                 origin, dest, date, n_items, n_direct, n_price, n_time, n_next,
                 lo.strftime("%H:%M"), hi.strftime("%H:%M"), sample)
    return best


def pick_leg(items, leg, *, window, preferred_window=None, direct_only=True,
             same_day=False) -> tuple[LegResult | None, bool]:
    """이미 받은 항공편에서 조건에 맞는 최저가 (v2.72). (결과, 믿을 수 있나).

    직항 검색인데 직항이 한 편도 없으면 조건이 무시된 응답일 수 있어 믿지 않는다.
    """
    if direct_only and not any(len(getattr(i, "flights", None) or []) == 1 for i in items):
        return None, False
    best = _pick_best(items, window, direct_only, leg.date.isoformat(),
                      leg.origin, leg.dest, same_day=same_day)
    if best is not None and preferred_window is not None:
        t = parse_time_str(best.dep_time)
        if t is not None and not (preferred_window[0] <= t <= preferred_window[1]):
            best.off_window = True
    return best, True


def pick_roundtrip(items, out_window=None, direct_only=True) -> int | None:
    """왕복 검색 화면(가는 편 목록, 값은 왕복 총액)에서 최저가. 시각 조건은 요청에 심었다 (v2.72)."""
    prices = []
    for it in items or []:
        legs = getattr(it, "flights", None) or []
        if (direct_only and len(legs) != 1) or not legs:
            continue
        a = (getattr(it, "airlines", None) or [""])[0]
        if is_excluded(str(getattr(it, "type", "") or ""), str(getattr(a, "name", a) or "")):
            continue
        t = parse_time(legs[0].departure.time)
        if out_window and (t is None or not (out_window[0] <= t <= out_window[1])):
            continue
        p = parse_price(it.price)
        if p:
            prices.append(p)
    return min(prices, default=None)


def polite_delay(rng: tuple[float, float]) -> None:
    time.sleep(random.uniform(*rng))
