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
COOL = (6, 12, 24, 48)        # 탭이 연속으로 허탕일 때 쉬는 시간
TRIES = 3                     # 한 건을 최대 몇 번 (실패한 건 맨 뒤로)
RETRY_AFTER = 180             # 다시 보기까지 최소 간격
PROBE = 4                     # 실행 방식 하나를 판단하는 건수
STOP_AFTER, STOP_RATE = 24, 0.10

# (이름, playwright 채널). 둘 다 가상 화면에 창을 띄우는 보통 브라우저다.
METHODS = (("chrome", "chrome"), ("chromium", "chromium"))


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


@dataclass
class Stats:
    asked: int = 0
    ok: int = 0
    pages: int = 0
    why: Counter = field(default_factory=Counter)
    src: Counter = field(default_factory=Counter)
    methods: dict = field(default_factory=dict)
    method: str = ""
    stopped: str = ""
    min: float = 0.0
    sec: list = field(default_factory=list)
    diag: list = field(default_factory=list)

    def as_meta(self) -> dict:
        return {"gb_asked": self.asked, "gb_ok": self.ok, "gb_pages": self.pages,
                "gb_method": self.method, "gb_methods": self.methods,
                "gb_why": dict(self.why), "gb_src": dict(self.src),
                "gb_stopped": self.stopped, "gb_min": self.min,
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
          text: (document.body ? document.body.innerText : "").slice(0, 400)};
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
               prefer: str, st: Stats, setup=None, headless: bool = False,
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

    async def one(page, name: str) -> bool | None:
        job = take()
        if job is None:
            return None
        job.tries += 1
        st.pages += 1
        st.asked += job.tries == 1
        a = time.monotonic()
        try:
            items, why, info = await read_page(page, job)
        except CheckPage:
            raise
        except Exception as e:  # noqa: BLE001
            items, why, info = None, f"오류 {type(e).__name__}", {"text": str(e)[:200]}
        good = bool(items)
        if good:
            good = on_items(job, items, why) is not False
            if not good:
                why = "값 의심"
        m = st.methods.setdefault(name, [0, 0])
        m[0] += 1
        m[1] += good
        if good:
            st.ok += 1
            st.src[why] += 1
            st.sec.append(time.monotonic() - a)
        else:
            st.why[why] += 1
            if sum(d["why"] == why for d in st.diag) < 2:
                st.diag.append({"why": why, "method": name, "key": job.key,
                                "url": str(page.url)[:200], "title": info.get("title"),
                                "text": info.get("text"),
                                "cards": (info.get("cards") or [])[:2]})
            if job.tries < TRIES:
                job.not_before = time.monotonic() + RETRY_AFTER
                q.append(job)
        return good

    async with async_playwright() as pw:
        order = sorted(methods, key=lambda x: x[0] != prefer)
        best, opened = None, {}
        try:
            # 방식 고르기: 몇 건씩 해 보고 되는 쪽으로. 지난번에 되던 것부터
            for name, ch in order:
                if opened and ch == "chromium":
                    break           # 크롬이 떴으면 충분하다. chromium은 12건 중 0건이었다 (v2.73)
                try:
                    br, ctx = await _open(pw, ch, headless)
                    if setup:
                        await setup(ctx)
                    page = await ctx.new_page()
                except Exception as e:  # noqa: BLE001
                    st.why[f"{name} 실행 실패"] += 1
                    st.diag.append({"why": f"{name} 실행 실패", "text": str(e)[:300]})
                    continue
                opened[name] = (br, ctx, page)
                for _ in range(PROBE):
                    if time.monotonic() > end - WAIT_SEC or await one(page, name) is None:
                        break
                    await asyncio.sleep(random.uniform(*GAP))
                n, k = st.methods.get(name, [0, 0])
                if best is None or k / max(n, 1) > best[1]:
                    best = (name, k / max(n, 1))
                if n and k >= n / 2:
                    break
            if best is None:
                st.stopped = "브라우저를 못 띄움"
                return
            st.method = best[0]
            for name in list(opened):
                if name != best[0]:
                    await opened.pop(name)[0].close()
            _, ctx, page = opened[best[0]]

            async def tab(pg):
                miss = 0
                while not st.stopped:
                    if time.monotonic() > end - WAIT_SEC:
                        st.stopped = "시간 상한"
                        return
                    if st.pages >= STOP_AFTER and st.ok < STOP_RATE * st.pages:
                        st.stopped = f"성공률 낮음 ({st.ok}/{st.pages})"
                        return
                    r = await one(pg, best[0])
                    if r is None:
                        if not q:
                            return
                        await asyncio.sleep(2)      # 다시 볼 때까지 기다리는 것만 남음
                        continue
                    miss = 0 if r else miss + 1
                    cool = COOL[min(miss, len(COOL)) - 1] if miss else 0
                    await asyncio.sleep(cool + random.uniform(*GAP))
            pages = [page] + [await ctx.new_page() for _ in range(tabs - 1)]
            res = await asyncio.gather(*(tab(p) for p in pages), return_exceptions=True)
            for e in res:
                if isinstance(e, CheckPage):
                    raise e
                if isinstance(e, BaseException):
                    st.stopped = st.stopped or f"{type(e).__name__}: {str(e)[:120]}"
        except CheckPage as e:
            st.stopped = f"중단: {e}"
        finally:
            for br, *_ in opened.values():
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
