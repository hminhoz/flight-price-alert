"""구글 항공권을 **정식 크롬으로 열어** 읽는다 (v2.72).

왜: 2026-12-16 구글이 페이지를 바꾼 뒤, 프로그램식 요청(primp)에는 대개 검색 조건을 무시한
첫 화면만 온다. 같은 GitHub 서버에서 도는 공개 저장소(Ryanck1028/HKG-JPN_Airline)의 데이터를
보면 축소판 브라우저 + 옛 주소는 80건 중 4건, **정식 크로미움 + /travel/flights/search 주소**로
바꾼 뒤에는 110건 중 70건이 실제 항공편이었다(건당 최대 5번 시도).

읽는 곳 세 군데 — 먼저 나오는 것을 쓴다:
  inline  페이지에 박힌 데이터 블록(ds:1)
  rpc     페이지가 스스로 부른 검색 응답(GetShoppingResults)
  dom     화면에 그려진 항공편 카드

선: 브라우저는 있는 그대로 쓴다. 자동화 표시 숨기기·서명 위조·프록시·사람 확인 풀기는 하지 않는다.
사람 확인(/sorry/)이 뜨면 그 실행은 즉시 멈춘다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import statistics
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .gparse import _Airport, _Itinerary, _Segment, _Stamp, extract_payload, parse_sections

log = logging.getLogger(__name__)

SEARCH_URL = "https://www.google.com/travel/flights/search"
# 12/23~24 실측: 성공 313건이 전부 페이지에 박힌 데이터(inline)였고 중앙값 1.4초. 오래 기다려
# 살아난 건이 하나도 없는데 허탕마다 8~20초를 썼다 → 빨리 판단한다 (v2.73).
WAIT_SEC = 8                  # 한 페이지에서 결과를 기다리는 시간
WAIT_RPC = 12                 # 페이지가 검색을 스스로 부르는 중이면 이만큼
WAIT_HOME = 3                 # 첫 화면이면 이만큼만
GAP = (3.0, 5.0)              # 조회 사이 간격 (탭마다)
TRIES = 3                     # 한 건을 최대 몇 번 (실패한 건 맨 뒤로)
RETRY_AFTER = 180             # 다시 보기까지 최소 간격

# 열림/닫힘 (v2.76). 12/23~30 실행 28회 실측: 구글은 한 번 '열리면' 거의 100% 답하다가
# 약 180~230건 뒤 '닫히고', 15~20분 지나면 다시 열린다. 시작 직후엔 대개 닫혀 있다(7~36분 뒤 열림).
# 전엔 24건 안에 안 되면 포기해서 실행의 절반을 날렸다 → 포기하지 않고, 닫혔을 땐 탭 하나로
# 드문드문 두드려 보다가 열리면 두 탭으로 달린다. 닫힌 동안 덜 두드리는 것이 예의이기도 하다.
CLOSED_GAP = (20, 40, 60)     # 닫혔을 때 두드리는 간격(초), 뒤로 갈수록 길게
IDLE = 1.0                    # 쉬는 탭이 문이 열렸나 보는 간격
OPEN_AFTER = 2                # 연속 이만큼 되면 열린 것
CLOSE_LAST, CLOSE_MIN = 10, 2 # 최근 10건 중 2건도 안 되면 닫힌 것

# (이름, playwright 채널). 둘 다 가상 화면에 창을 띄우는 보통 브라우저다.
METHODS = (("chrome", "chrome"), ("chromium", "chromium"))


NONE = "편 없음"
CLOSED = "닫힘"


class CheckPage(RuntimeError):
    """사람 확인 화면 — 풀지 않고 멈춘다."""


@dataclass
class Job:
    key: str
    url: str
    origin: str
    dest: str
    date: str
    payload: Any = None
    tries: int = 0
    not_before: float = 0.0
    counted: bool = False
    seen: int = 0


@dataclass
class Stats:
    asked: int = 0
    ok: int = 0
    none: int = 0
    leg_asked: int = 0            # 그중 편도 다리 (나머지는 왕복 확인)
    leg_ok: int = 0
    rt_asked: int = 0
    rt_ok: int = 0
    pages: int = 0
    why: Counter = field(default_factory=Counter)
    src: Counter = field(default_factory=Counter)
    methods: dict = field(default_factory=dict)
    method: str = ""
    stopped: str = ""
    min: float = 0.0
    sec: list = field(default_factory=list)
    diag: list = field(default_factory=list)
    phases: list = field(default_factory=list)    # [분, 열림/닫힘, 누적 성공, 누적 쪽수]

    def as_meta(self) -> dict:
        return {"gb_asked": self.asked, "gb_ok": self.ok, "gb_none": self.none, "gb_pages": self.pages,
                "gb_method": self.method, "gb_methods": self.methods,
                "gb_why": dict(self.why), "gb_src": dict(self.src),
                "gb_stopped": self.stopped, "gb_min": self.min, "gb_phases": self.phases[:20],
                "gb_sec": round(statistics.median(self.sec), 1) if self.sec else None}


def search_url(tfs: str, currency: str = "KRW") -> str:
    return f"{SEARCH_URL}?tfs={tfs}&hl=en&curr={currency}"


# ---- 읽기 ----

def _sections(payload) -> list | None:
    """추천 항공편 [2]와 그 외 항공편 [3]을 함께. 겹치는 편은 parse_sections가 뺀다."""
    if not isinstance(payload, list):
        return None
    secs: list = []
    for i in (2, 3):
        if len(payload) > i and isinstance(payload[i], list):
            secs += [s for s in payload[i] if isinstance(s, list)]
    return parse_sections(secs) if secs else None


def items_from_html(html: str) -> list | None:
    try:
        return _sections(extract_payload(html))
    except Exception:  # noqa: BLE001
        return None


def items_from_rpc(body: str) -> list | None:
    """`)]}'` 뒤에 길이·JSON이 번갈아 오는 응답에서 wrb.fr 줄만 읽는다."""
    dec, i, out = json.JSONDecoder(), 0, []
    while True:
        i = body.find('[["wrb.fr"', i)
        if i < 0:
            break
        try:
            frames, j = dec.raw_decode(body, i)
        except ValueError:
            i += 1
            continue
        i = j
        for fr in frames:
            if isinstance(fr, list) and len(fr) > 2 and isinstance(fr[2], str):
                try:
                    out += _sections(json.loads(fr[2])) or []
                except ValueError:
                    continue
    return out or None


_T = re.compile(r"^(\d{1,2}:\d{2}\s?[AP]M)(?:\+\d)?$")
_P = re.compile(r"(?:₩|KRW)\s?([\d,]+)")
_R = re.compile(r"^([A-Z]{3})[–-]([A-Z]{3})$")


def items_from_cards(cards: list, origin: str, dest: str, date: str) -> list | None:
    """화면 카드 글자 → 항공편. 노선 표기가 우리가 물은 것과 다르면 버린다."""
    out = []
    for text in cards or []:
        L = [x.replace("\u202f", " ").replace("\xa0", " ").strip()
             for x in str(text).split("\n")]
        L = [x for x in L if x]
        ts = [(i, _T.match(x)) for i, x in enumerate(L) if _T.match(x)]
        route = next((m for x in L if (m := _R.match(x))), None)
        price = next((m for x in L if (m := _P.search(x))), None)
        if len(ts) < 2 or not route or not price or route.groups() != (origin, dest):
            continue
        n = 1 if "Nonstop" in L else 2
        name = L[ts[1][0] + 1] if len(L) > ts[1][0] + 1 else "?"
        seg = _Segment(from_airport=_Airport(origin, ""), to_airport=_Airport(dest, ""),
                       departure=_Stamp(date, ts[0][1].group(1)),
                       arrival=_Stamp(date, ts[1][1].group(1)))
        out.append(_Itinerary(type="", price=int(price.group(1).replace(",", "")),
                              airlines=[name], flights=[seg] * n, carbon=None))
    return out or None


def matches(items: list, job) -> bool:
    """받은 항공편이 정말 우리가 물은 노선·날짜인가 (다른 검색 결과를 받아들이지 않는다)."""
    for it in items:
        f = it.flights or []
        if not f or f[0].from_airport.code != job.origin or f[-1].to_airport.code != job.dest:
            continue
        d = f[0].departure.date
        if isinstance(d, list) and len(d) == 3 and job.date != "%04d-%02d-%02d" % tuple(d):
            continue
        return True
    return False


_CARDS_JS = """() => {
  let c = Array.from(document.querySelectorAll("li.pIav2d")).map(e => e.innerText);
  if (!c.length) c = Array.from(document.querySelectorAll("li")).map(e => e.innerText)
      .filter(t => /\\d{1,2}:\\d{2}\\s?[AP]M/.test(t) && /(₩|KRW)/.test(t) && t.length < 600);
  return {cards: c.slice(0, 200), title: document.title,
          text: (document.body ? document.body.innerText : "").slice(0, 1200)};
}"""


async def read_page(page, job: Job, wait_sec: float = None) -> tuple[list | None, str, dict]:
    """(항공편, 어디서/왜, 화면 정보). 항공편이 None이면 두 번째 값이 이유."""
    wait_sec = WAIT_SEC if wait_sec is None else wait_sec
    found: dict = {}
    seen: Counter = Counter()

    async def on_response(r):
        try:
            if "GetShoppingResults" in r.url:
                seen["rpc"] += 1
                it = items_from_rpc(await r.text())
                if it and matches(it, job):
                    found.setdefault("rpc", it)
            elif r.request.is_navigation_request() and "/travel/flights" in r.url:
                it = items_from_html(await r.text())
                if it and matches(it, job):
                    found.setdefault("inline", it)
        except Exception:  # noqa: BLE001 - 응답 하나를 못 읽어도 화면이 남는다
            pass
    tasks: set = set()

    def hook(r):
        t = asyncio.ensure_future(on_response(r))
        tasks.add(t)
        t.add_done_callback(tasks.discard)
    page.on("response", hook)
    info: dict = {}
    t0, prev, steady = time.monotonic(), -1, 0
    try:
        res = await page.goto(job.url, wait_until="domcontentloaded", timeout=40000)
        if res is not None and res.status in (403, 429):
            raise CheckPage(f"HTTP {res.status}")
        while time.monotonic() - t0 < (max(wait_sec, WAIT_RPC) if seen["rpc"] else wait_sec):
            if "/sorry/" in page.url:
                raise CheckPage("사람 확인 화면")
            for src in ("inline", "rpc"):
                if found.get(src):
                    return found[src], src, info
            try:
                info = await page.evaluate(_CARDS_JS)
            except Exception:  # noqa: BLE001 - 페이지가 넘어가는 중
                info = info or {}
            n = len(info.get("cards") or [])
            steady = steady + 1 if n and n == prev else 0
            prev = n
            if steady >= 3:
                it = items_from_cards(info["cards"], job.origin, job.dest, job.date)
                if it:
                    return it, "dom", info
            # 첫 화면이 떴고 검색도 안 불렀으면 더 기다려도 소용없다
            if (time.monotonic() - t0 > min(WAIT_HOME, wait_sec / 2) and not n and not seen["rpc"]
                    and str(info.get("title", "")).startswith("Find Cheap Flights")):
                return None, "첫 화면", info
            # 구글이 '직항편 없음'이라고 답한 것은 실패가 아니라 **답**이다 (v2.78)
            if not n and "No nonstop flights found" in str(info.get("text", "")):
                return [], NONE, info
            if not n and "something went wrong" in str(info.get("text", "")):
                return None, "구글 화면 오류", info
            await asyncio.sleep(0.5)
        if "/sgsync" in page.url:
            return None, "확인 중 화면", info
        if "consent." in page.url:
            return None, "동의 화면", info
        return None, ("검색 응답이 빔" if seen["rpc"] else "결과 안 뜸"), info
    finally:
        page.remove_listener("response", hook)
        for t in list(tasks):
            t.cancel()


# ---- 돌리기 ----

async def _open(pw, channel: str, headless: bool):
    br = await pw.chromium.launch(channel=channel, headless=headless,
                                  args=["--no-sandbox", "--disable-dev-shm-usage"])
    ctx = await br.new_context(locale="en-US", timezone_id="Asia/Seoul",
                               viewport={"width": 1280, "height": 900})

    async def slim(route):
        if route.request.resource_type in ("image", "media", "font"):
            await route.abort()
        else:
            await route.fallback()
    await ctx.route("**/*", slim)
    return br, ctx


async def _run(jobs: list[Job], on_items: Callable, budget_sec: float, tabs: int,
               prefer: str, st: Stats, on_fail: Callable | None = None, stop_on_close: int = 0, setup=None, headless: bool = False,
               methods=METHODS) -> None:
    from playwright.async_api import async_playwright
    t0 = time.monotonic()
    end = t0 + budget_sec
    q = deque(jobs)

    def take() -> Job | None:
        now = time.monotonic()
        for _ in range(len(q)):
            j = q.popleft()
            if j.not_before <= now:
                return j
            q.append(j)
        return None

    gate = {"open": False, "row": 0, "last": deque(maxlen=CLOSE_LAST), "knock": 0}

    def mark() -> None:
        st.phases.append([round((time.monotonic() - t0) / 60, 1),
                          "열림" if gate["open"] else "닫힘", st.ok, st.pages])

    def note(good: bool) -> None:
        gate["row"] = gate["row"] + 1 if good else 0
        gate["last"].append(good)
        if not gate["open"] and gate["row"] >= OPEN_AFTER:
            gate["open"], gate["knock"] = True, 0
            gate["last"].clear()
            mark()
        elif gate["open"] and len(gate["last"]) == CLOSE_LAST and sum(gate["last"]) < CLOSE_MIN:
            gate["open"], gate["row"] = False, 0
            mark()
            # 이번 몫(약 240건)을 다 썼다. 닫힌 문을 계속 두드리면 사람 확인 화면이 뜬다
            # (12/31~1/1 다섯 번 중 두 번) → 물러나고, 쉬었다가 다음 단계에서 다시 온다 (v2.79)
            if stop_on_close and st.ok >= stop_on_close:
                st.stopped = CLOSED

    async def one(page, name: str) -> bool | None:
        job = take()
        if job is None:
            return None
        was_open = gate["open"]
        st.pages += 1
        if not job.counted:
            job.counted = True
            st.asked += 1
        a = time.monotonic()
        try:
            items, why, info = await read_page(page, job)
        except CheckPage:
            raise
        except Exception as e:  # noqa: BLE001
            items, why, info = None, f"오류 {type(e).__name__}", {"text": str(e)[:200]}
        if why == NONE and items == []:
            # 답을 받았다. 가격은 아니니 열림·닫힘 판단에는 넣지 않고, 다시 묻지도 않는다
            on_items(job, [], NONE)
            st.none += 1
            return True
        good = bool(items)
        if good:
            good = on_items(job, items, why) is not False
            if not good:
                why = "값 의심"
        m = st.methods.setdefault(name, [0, 0])
        m[0] += 1
        m[1] += good
        note(good)
        if good:
            st.ok += 1
            st.src[why] += 1
            st.sec.append(time.monotonic() - a)
            return True
        st.why[why] += 1
        if sum(d["why"] == why for d in st.diag) < 2:
            st.diag.append({"why": why, "method": name, "key": job.key,
                            "url": str(page.url)[:200], "title": info.get("title"),
                            "text": info.get("text"),
                            "cards": (info.get("cards") or [])[:2]})
        # 못 읽은 것은 **언제나 맨 뒤로** (v2.78). v2.76~77은 닫혔을 때 앞쪽에 되돌려서, 맨 앞에
        # 원래 안 되는 노선(운휴 중인 돈므앙) 5건이 몰리자 1시간 내내 그 5건만 되물었다.
        if on_fail:
            on_fail(job, why)
        job.seen += 1
        if was_open:
            job.tries += 1
        if job.tries < TRIES and job.seen < 10:      # 짧은 줄을 끝없이 돌지 않게
            job.not_before = time.monotonic() + (RETRY_AFTER if was_open else 0)
            q.append(job)
        return False

    async with async_playwright() as pw:
        br = None
        try:
            for name, ch in sorted(methods, key=lambda x: x[0] != prefer):
                try:
                    br, ctx = await _open(pw, ch, headless)
                    if setup:
                        await setup(ctx)
                    page = await ctx.new_page()
                    st.method = name
                    break
                except Exception as e:  # noqa: BLE001
                    st.why[f"{name} 실행 실패"] += 1
                    st.diag.append({"why": f"{name} 실행 실패", "text": str(e)[:300]})
            if not st.method:
                st.stopped = "브라우저를 못 띄움"
                return
            mark()

            async def tab(pg, first: bool):
                while not st.stopped:
                    if time.monotonic() > end - WAIT_SEC:
                        st.stopped = "시간 상한"
                        return
                    if not gate["open"] and not first:
                        await asyncio.sleep(IDLE)       # 닫힌 동안은 한 탭만 두드린다
                        continue
                    r = await one(pg, st.method)
                    if r is None:
                        if not q:
                            if first or gate["open"]:
                                return
                        await asyncio.sleep(2)          # 다시 볼 때까지 기다리는 것만 남음
                        continue
                    if gate["open"] or r:
                        gate["knock"] = 0
                        gap = random.uniform(*GAP)
                    else:
                        gap = CLOSED_GAP[min(gate["knock"], len(CLOSED_GAP) - 1)] * random.uniform(0.8, 1.2)
                        gate["knock"] += 1
                    await asyncio.sleep(min(gap, max(0.0, end - time.monotonic())))
            pages = [page] + [await ctx.new_page() for _ in range(tabs - 1)]

            async def guard(pg, first):
                try:
                    await tab(pg, first)
                    if first and not st.stopped:
                        st.stopped = "다 봄"
                except CheckPage as e:
                    st.stopped = f"중단: {e}"            # 다른 탭도 바로 멈춘다
            res = await asyncio.gather(*(guard(p, k == 0) for k, p in enumerate(pages)),
                                       return_exceptions=True)
            for e in res:
                if isinstance(e, BaseException):
                    st.stopped = st.stopped or f"{type(e).__name__}: {str(e)[:120]}"
            mark()
        except CheckPage as e:
            st.stopped = f"중단: {e}"
        finally:
            if br:
                try:
                    await br.close()
                except Exception:  # noqa: BLE001
                    pass


def run(jobs: list[Job], on_items: Callable, budget_sec: float, *, tabs: int = 2,
        prefer: str = "", **kw) -> Stats:
    """jobs를 열어 읽고 on_items(job, 항공편들, 출처)를 부른다. 예외는 밖으로 내지 않는다.

    on_items는 같은 스레드에서 순차로 불린다. False를 돌려주면 '못 믿을 값'으로 센다.
    """
    st, t0 = Stats(), time.monotonic()
    if not jobs or budget_sec < 60:
        st.stopped = "볼 것 없음" if not jobs else "시간 부족"
        return st
    try:
        asyncio.run(asyncio.wait_for(
            _run(jobs, on_items, budget_sec, tabs, prefer, st, **kw), budget_sec + 60))
    except Exception as e:  # noqa: BLE001 - 여기서 죽어도 모은 것은 남는다
        st.stopped = f"{type(e).__name__}: {str(e)[:150]}"
    st.stopped = st.stopped or "다 봄"
    st.min = round((time.monotonic() - t0) / 60, 1)
    log.info("구글(크롬): %d건 중 %d건 · 페이지 %d · 방식 %s · 출처 %s · 허탕 %s · %s분 %s",
             st.asked, st.ok, st.pages, st.methods, dict(st.src), dict(st.why), st.min, st.stopped)
    return st


def prepare() -> bool:
    """playwright와 가상 화면 준비.

    GitHub 서버엔 크롬이 이미 있어 playwright 꾸러미만 있으면 된다. v2.72는 chromium까지
    내려받느라 실행마다 5분 넘게 썼다(12/23~24 실측) → 크롬이 없을 때만 받는다 (v2.73).
    """
    import shutil
    import subprocess
    import sys
    from . import naver_browser_probe as PB
    if shutil.which("google-chrome"):
        try:
            import playwright  # noqa: F401
            ok = True
        except ImportError:
            ok = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright"],
                                capture_output=True, text=True).returncode == 0
            import importlib
            importlib.invalidate_caches()
    else:
        ok = PB._ensure_playwright()
    return ok and bool(PB._start_display())
