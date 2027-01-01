"""가격 감시 핵심 로직 (네트워크 없음 → 단위 테스트 가능).

용어:
  leg   = (노선, 방향 out/ret, 날짜) 편도 검색 단위
  combo = (노선, 출발일, N박) 실제 여행 조합. 가격 = out leg + ret leg 합산
  unit  = 기준가 단위 = 노선 × 출발월 ("ICN-KIX|2026-09")
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import statistics
from dataclasses import dataclass

from .settings import Route, Settings

log = logging.getLogger(__name__)
from .state import State


# ---------------------------------------------------------------- legs & 샤딩

@dataclass(frozen=True)
class Leg:
    route: Route
    direction: str  # "out" | "ret"
    date: dt.date

    @property
    def key(self) -> str:
        return f"{self.route.key}|{self.direction}|{self.date.isoformat()}"

    @property
    def origin(self) -> str:
        return self.route.origin if self.direction == "out" else self.route.destination

    @property
    def dest(self) -> str:
        return self.route.destination if self.direction == "out" else self.route.origin


def is_excluded_departure(cfg: Settings, d: dt.date) -> bool:
    if d.weekday() in cfg.exclude_weekdays:
        return True
    return any(a <= d <= b for a, b in cfg.exclude_departures)


def all_legs(cfg: Settings, today: dt.date, with_empty: bool = False) -> list[Leg]:
    """오늘 이후, 기간 내 유효한 모든 leg. 제외 출발일은 검색에서 뺀다.

    운휴가 확인된 노선(`known_empty`)도 뺀다 (v2.78). 없는 비행기를 72건씩 물으며 줄을 막았다.
    재취항은 `reopen_probe`가 실행마다 한 건씩 확인한다.
    """
    legs: list[Leg] = []
    start = max(cfg.period_start, today + dt.timedelta(days=1))   # 오늘 출발은 뺀다 (v2.74)
    skip = set() if with_empty else set(cfg.known_empty or [])
    for route in cfg.routes:
        if route.key in skip:
            continue
        out_dates: set[dt.date] = set()
        ret_dates: set[dt.date] = set()
        d = start
        while d <= cfg.period_end:
            if not is_excluded_departure(cfg, d):
                for n in cfg.trip_nights:
                    r = d + dt.timedelta(days=n)
                    if r <= cfg.period_end:
                        out_dates.add(d)
                        ret_dates.add(r)
            d += dt.timedelta(days=1)
        legs += [Leg(route, "out", d) for d in sorted(out_dates)]
        legs += [Leg(route, "ret", d) for d in sorted(ret_dates)]
    return legs


def _leg_hash(leg: Leg) -> int:
    return hashlib.sha256(leg.key.encode()).digest()[0] * 256 + \
        hashlib.sha256(leg.key.encode()).digest()[1]


def shard_of(leg: Leg, shards: int) -> int:
    return _leg_hash(leg) % shards


def legs_for_run(cfg: Settings, today: dt.date, current_shard: int) -> list[Leg]:
    """이번 실행이 검색할 leg — 3단계 계층 (SPEC §5):

      임박(≤imminent_days)   : 매 실행 체크 (하루 12회)
      주시(≤attention_days)  : 하루 2회 체크
      원거리(그 외)          : 하루 1회 체크

    `offset = today.toordinal()` 을 해시에 더해 배정 슬롯이 매일 회전한다.
    → 특정 조합이 항상 같은 시각에만 체크되어 생기는 사각(항공사별
    고정 갱신 시각과의 어긋남)을 제거.
    """
    imminent_until = today + dt.timedelta(days=cfg.imminent_days)
    attention_until = today + dt.timedelta(days=cfg.attention_days)
    offset = today.toordinal()
    half = max(1, cfg.shards // 2)  # shards=12 → 6: 하루 12슬롯 중 2회 적중

    picked = []
    for leg in all_legs(cfg, today):
        if leg.date <= imminent_until:
            picked.append(leg)
        elif leg.date <= attention_until:
            if (_leg_hash(leg) + offset) % half == current_shard % half:
                picked.append(leg)
        else:
            if (_leg_hash(leg) + offset) % cfg.shards == current_shard:
                picked.append(leg)
    return picked


def current_shard_from_hour(hour_utc: int, shards: int) -> int:
    return (hour_utc // 2) % shards


# ---------------------------------------------------------------- combos

@dataclass
class Combo:
    route: Route                 # 가는 편 노선
    dep: dt.date
    nights: int
    price: int
    out_leg: dict
    ret_leg: dict
    ret_route: Route | None = None   # 오는 편 노선. None이면 route와 동일(왕복)
    city: str = ""                   # 기준가 단위용 도시 키 (build_combos가 채운다)
    rt_price: int | None = None      # 왕복 실가 (확인된 조합만)
    rt_last: int | None = None       # 기한이 지났더라도 마지막으로 본 왕복값 (v2.79)
    naver: dict | None = None        # 네이버 왕복 참고값 (v2.79). 순위·알림에는 쓰지 않는다
    rt_at: str = ""                  # 그 값을 언제 확인했는지 (오래된 것부터 갱신)

    @property
    def pay(self) -> int:
        """실제로 낼 금액 = 편도 2장과 왕복권 중 싼 쪽.

        일본발 편도는 현지 시장가라 왕복보다 훨씬 비싸다(실측 중앙값 1.4배,
        최대 13배). 편도 합산만 보면 표시가가 실구매가와 크게 벌어지고,
        **왕복이 싼 조합은 순위에서 밀려 후보에도 못 오른다** (v2.09).
        """
        return min(self.price, self.rt_price) if self.rt_price else self.price

    @property
    def seen_at(self) -> str:
        """지금 보여 주는 값(pay)을 확인한 시각. 편도 두 장이면 더 오래된 쪽 (v2.80)."""
        if self.rt_price and self.rt_price < self.price:
            return self.rt_at or ""
        return min(x.get("checked_at") or x.get("at") or "" for x in (self.out_leg, self.ret_leg))

    @property
    def last_pay(self) -> int:
        """마지막으로 알던 왕복값(기한 지난 것 포함)까지 친 값. 확인 순서에만 쓴다 (v2.79)."""
        return min(self.pay, self.rt_last) if self.rt_last else self.pay

    @property
    def back(self) -> Route:
        return self.ret_route or self.route

    @property
    def is_cross(self) -> bool:
        """오는 편 노선이 가는 편과 다른 교차 조합인가.

        주의: ret_leg는 노선 키 기준으로 저장돼 실제 비행 방향이 반대다.
        (GMP-NGO의 ret leg = NGO→GMP). 그래서 방향을 비교하지 말고
        ret_route를 채웠는지로만 판정한다 — 같은 노선이면 None이다.
        """
        return self.ret_route is not None

    @property
    def label(self) -> str:
        if not self.is_cross:
            return self.route.label
        b = self.back
        # 실제 비행 방향으로 적는다: 가는 편 origin→dest, 오는 편 dest→origin
        return (f"{self.route.origin}→{self.route.destination} / "
                f"{b.destination}→{b.origin}")

    @property
    def key(self) -> str:
        b = self.back
        rk = self.route.key if not self.is_cross else f"{self.route.key}>{b.key}"
        return f"{rk}|{self.dep.isoformat()}|{self.nights}n"

    @property
    def unit(self) -> str:
        """기준가 단위 = **도시 × 월**.

        예전엔 노선·교차조합마다 따로 잡아 오사카 9월 하나에 단위가 4개였다
        (인천왕복·김포왕복·교차 2종). 각자 기준가를 가지니 비싼 조합이
        "그 단위 기준 13% 싸다"며 알림이 나갔고, 정작 더 싼 조합은 조용했다.
        사용자는 '오사카'로 보는데 시스템이 넷으로 쪼개 본 것이다 (v2.07).
        """
        city = self.city or self.route.destination
        return f"{city}|{self.dep.strftime('%Y-%m')}"

    @property
    def ret(self) -> dt.date:
        return self.dep + dt.timedelta(days=self.nights)


def _seoul_group(cfg: Settings, route: Route) -> str:
    """목적지 도시 키. config의 city_groups로 하네다·나리타 같은 복수 공항을 묶는다."""
    for city, airports in (cfg.city_groups or {}).items():
        if route.destination in airports:
            return city
    return route.destination


def city_label(cfg: Settings, route: Route) -> str:
    """메시지 제목용 도시 이름. '인천-나고야' → '나고야'."""
    for city, airports in (cfg.city_groups or {}).items():
        if route.destination in airports:
            return city
    lb = route.label or route.destination
    return lb.split("-")[-1] if "-" in lb else lb


def build_combos(cfg: Settings, state: State, today: dt.date) -> list[Combo]:
    """왕복 조합 + (허용 시) 출발/도착 공항 교차 조합.

    교차 조합이 왜 필요한가 (v1.41):
      서울 사람에게 인천·김포는 바꿔 쓸 수 있는 공항이다. 실측(2026-07-26)에서
      `김포→나고야 / 나고야→인천` 조합이 같은 공항 왕복보다 1인 최대 184,600원
      쌌다. 김포발 피치가 저렴한데 나고야→김포는 18시 이후 편이 없어, 같은
      공항끼리만 묶으면 그 싼 가는 편이 통째로 버려지기 때문이다.
      교차하면 가격도 싸고 귀국 시각도 선호대로(18시 이후) 맞출 수 있다.
      **추가 검색은 0건** — 네 방향 다리를 이미 모두 수집하고 있다.
    """
    fresh = cfg.leg_freshness_days
    combos: list[Combo] = []
    excluded = set(cfg.exclude_airlines or ())
    nv = getattr(state, "naver_legs", None) or {}
    # 저장해 둔 왕복 실가를 조합에 붙인다. 신선도가 지난 것은 무시한다.
    rt_cache = {}
    _cut = (dt.datetime.now(dt.timezone.utc)
            - dt.timedelta(days=cfg.rt_freshness_days)).isoformat(timespec="seconds")
    for k, v in (getattr(state, "rt_prices", None) or {}).items():
        if v.get("at", "") >= _cut:
            rt_cache[k] = v
    # 구글 leg는 leg_freshness_days가 지나면 무시되는데 네이버는 검사가 없어
    # 한 번 모으면 영원히 쓰였다. 수집이 며칠 실패하면 사라진 가격으로 알림이
    # 나간다 → 같은 방식으로 만료시킨다 (v1.91).
    _nv_cutoff = (dt.datetime.now(dt.timezone.utc)
                  - dt.timedelta(days=cfg.naver_freshness_days)).isoformat()

    def cheaper(key: str, leg: dict | None) -> dict | None:
        """같은 다리에 구글·네이버가 다 있으면 싼 쪽을 쓰되, **진 쪽 가격도
        남긴다**. 네이버 특가석은 환불·변경 제약이 있어 더 비싸도 구글 쪽을
        고르고 싶을 수 있다. 판단 재료를 없애지 않는다 (v1.70).
        """
        n = nv.get(key)
        if not n or not n.get("price"):
            return leg
        if (n.get("at") or "") < _nv_cutoff:
            return leg          # 오래된 네이버 값은 쓰지 않는다
        if not leg or not leg.get("price"):
            out = dict(n)
            out.setdefault("source", "naver")
            return out
        win, lose = (leg, n) if leg["price"] <= n["price"] else (n, leg)
        out = dict(win)
        out.setdefault("source", "naver" if win is n else "google")
        out["alt_price"] = lose["price"]
        out["alt_source"] = "naver" if lose is n else "google"
        out["alt_seat"] = lose.get("seat", "")
        return out

    def blocked(leg: dict) -> bool:
        """설정 변경 직후에도 즉시 반영되도록, 저장된 다리도 여기서 거른다.
        (수집 단계에서 이미 빼지만 기존 데이터가 최대 leg_freshness_days 남는다)"""
        if not excluded:
            return False
        return (leg.get("carrier", "") or "").strip().upper() in excluded

    # (도시, 출발일) -> [(route, leg)] / (도시, 귀국일) -> [(route, leg)]
    outs: dict[tuple, list] = {}
    rets: dict[tuple, list] = {}

    for route in cfg.routes:
        city = _seoul_group(cfg, route)
        # 오늘 출발편은 뺀다. 12/24 저녁 고정판에 아침에 이미 떠난 편이 4줄 나갔다 (v2.74)
        d = max(cfg.period_start, today + dt.timedelta(days=1))
        while d <= cfg.period_end:
            if not is_excluded_departure(cfg, d):
                o = state.fresh_leg_price(
                    State.leg_key(route.key, "out", d.isoformat()), fresh)
                o = cheaper(State.leg_key(route.key, "out", d.isoformat()), o)
                if o and not blocked(o):
                    outs.setdefault((city, d), []).append((route, o))
            r = state.fresh_leg_price(
                State.leg_key(route.key, "ret", d.isoformat()), fresh)
            r = cheaper(State.leg_key(route.key, "ret", d.isoformat()), r)
            if r and not blocked(r):
                rets.setdefault((city, d), []).append((route, r))
            d += dt.timedelta(days=1)

    for (city, d), out_list in outs.items():
        for n in cfg.trip_nights:
            r_date = d + dt.timedelta(days=n)
            if r_date > cfg.period_end:
                continue
            for out_route, out_leg in out_list:
                for ret_route, ret_leg in rets.get((city, r_date), []):
                    same = (ret_route.key == out_route.key)
                    if not same and not cfg.cross_airports:
                        continue
                    _c = Combo(
                        route=out_route, dep=d, nights=n,
                        price=out_leg["price"] + ret_leg["price"],
                        out_leg=out_leg, ret_leg=ret_leg,
                        ret_route=None if same else ret_route,
                        city=city,
                    )
                    _rt = rt_cache.get(_c.key)
                    if _rt and _rt.get("price"):
                        _c.rt_price = _rt["price"]
                        _c.rt_at = _rt.get("at", "")
                    combos.append(_c)
    return merge_naver_rt(cfg, state, combos, today)


def merge_naver_rt(cfg: Settings, state: State, combos: list[Combo],
                   today: dt.date) -> list[Combo]:
    """네이버 국제선 왕복 값을 합친다 (v2.71).

    같은 조합의 구글 값이 있으면 쓰지 않는다 — 국제선은 구글이 기준이다 (v2.72).
    """
    nrt = getattr(state, "naver_rt", None) or {}
    if not (cfg.naver_intl and nrt):
        return combos
    now = dt.datetime.now(dt.timezone.utc)
    cut = (now - dt.timedelta(days=cfg.naver_rt_fresh_days)).isoformat()
    by_key = {c.key: c for c in combos}
    routes = {r.key: r for r in cfg.routes}
    for k, v in nrt.items():
        if not v.get("price") or v.get("at", "") < cut:
            continue
        rk, d, n = k.split("|")
        route, dep = routes.get(rk), dt.date.fromisoformat(d)
        nights = int(n[:-1])
        if (route is None or dep <= today or nights not in cfg.trip_nights
                or is_excluded_departure(cfg, dep)
                or dep + dt.timedelta(days=nights) > cfg.period_end):
            continue
        if k in by_key and v.get("at", "") >= (now - dt.timedelta(days=3)).isoformat():
            by_key[k].naver = v      # 참고로만 붙인다: 더 싸면 화면에 '네이버 …(카드조건)' (v2.79)
        if k in by_key:          # 국제선은 구글 우선 (사용자 결정). 네이버는 빈 곳만 채운다 (v2.72)
            continue
        base = {"airline": v.get("airline", ""), "carrier": "", "source": "naver",
                "at": v["at"], "card_cond": v.get("card_cond", False)}
        by_key[k] = Combo(
            route=route, dep=dep, nights=nights, price=v["price"],
            out_leg={**base, "price": v["price"] // 2,
                     "dep_time": v["out_dep"], "arr_time": v["out_arr"]},
            ret_leg={**base, "price": v["price"] - v["price"] // 2,
                     "dep_time": v["ret_dep"], "arr_time": v["ret_arr"]},
            city=_seoul_group(cfg, route))
    return list(by_key.values())


# ---------------------------------------------------------------- 기준가 & 알림

@dataclass
class Alert:
    kind: str          # "baseline" | "record"
    combo: Combo
    baseline: int
    prev_min: int | None
    # v1.26: 이 조합으로 직전에 알림 보냈던 가격. 없으면 이번이 첫 알림.
    prev_sent: int | None = None
    # v1.12: 알림 확정 후 왕복 재조회로 얻은 실제 왕복 총액. 조회 실패 시 None.
    # 판정(기준가/역대최저)은 여전히 combo.price(편도 합산) 기준 — 기준가와 같은
    # 척도라야 비교가 성립하므로 이 값은 표시 전용이다.
    rt_price: int | None = None


def preview_alerts(cfg: Settings, combos: list[Combo]) -> list[Alert]:
    """미리보기용: 기준가·중복억제를 무시하고 노선별 최저 조합만 뽑는다.

    "알림이 실제로 어떻게 오는지 지금 보고 싶다"는 용도. 판정 로직을 타지 않으므로
    상태를 바꾸지 않고, 호출부에서 저장 없이 전송만 한다.
    """
    from collections import defaultdict
    by_route: dict[str, list[Combo]] = defaultdict(list)
    for c in combos:
        by_route[c.route.key].append(c)
    out: list[Alert] = []
    for items in by_route.values():
        items.sort(key=lambda c: c.price)
        for c in items[: cfg.bundle_top_n]:
            out.append(Alert(kind="baseline", combo=c, baseline=c.price, prev_min=None))
    return out


def verify_pool(cfg: Settings, combos: list[Combo]) -> list[Combo]:
    """왕복 실가를 확인할 조합.

    편도 합산 순위만 보면 안 된다 — 오는 편 편도가 폭등한 조합은 합산이 커서
    뒤로 밀리지만 **왕복으로는 가장 쌀 수 있다**(실측: 나고야 8/8 편도합산
    1인 52만 vs 구글 왕복 18만). 두 갈래로 뽑는다:
      · **배율(오는편/가는편)이 임계 이상인 것 전부** — 왜곡이 실재하는 조합
      · 도시별 편도합산 최저 몇 개 — 이미 후보인 조합의 실가 확인
    배율 분포 실측: 1.5배↑ 45% · 2배↑ 21% · 3배↑ 7% (전체 833건 기준)
    """
    from collections import defaultdict

    def ratio(c: Combo) -> float:
        o = c.out_leg.get("price") or 1
        return (c.ret_leg.get("price") or 0) / o

    # **국내선은 왕복을 묻지 않는다** (v2.39).
    # 국내 LCC는 편도 단위로 팔아 왕복 = 편도 2장이다. 실측 김포-제주
    # 40건 중 왕복이 싼 건 2건(5%)뿐이고 평균 절감이 1인 1,000원이었다.
    # 반면 일본 노선은 44~100%가 왕복이 싸고 절감이 1.5만~36만원이다.
    # 조회 예산과 차단 위험을 그쪽에 몰아준다.
    # 네이버 왕복 값은 이미 왕복권 총액이라 구글에 다시 물을 필요가 없다 (v2.71)
    pool = [c for c in combos if not c.is_cross
            and not (c.out_leg.get("source") == c.ret_leg.get("source") == "naver")
            and not (cfg.verify_skip_domestic and c.route.domestic)]
    picked: dict[int, Combo] = {}

    for c in pool:
        if ratio(c) >= cfg.verify_skew_ratio:
            picked[id(c)] = c

    # 도시가 아니라 **도시×월**(= 기준가 단위)마다 최저 N개 (v2.57). 도시 단위로
    # 뽑으면 기간을 12월까지 늘린 뒤 싼 달(10월)이 N개를 다 차지해 11·12월 조합은
    # 왕복 확인을 아예 못 받는다. 알림·고정판은 월별로 보므로 확인도 월별이어야 한다.
    by_city: dict[str, list[Combo]] = defaultdict(list)
    for c in pool:
        by_city[c.unit].append(c)
    for items in by_city.values():
        for c in sorted(items, key=lambda x: x.last_pay)[: cfg.verify_per_city]:
            picked[id(c)] = c

    # **이미 아는 값은 다시 묻지 않는다.**
    # `rt_freshness_days` 동안 믿겠다고 해놓고 매 실행 재조회하면 예산이
    # 전부 재확인에 쓰인다 — 실측(v2.34) 풀 411건 중 모르는 것은 61건뿐이었고
    # 나머지 350건이 재조회였다. 상한을 240→450으로 올렸더니 풀 전체가
    # 매번 대상이 되면서 드러났다.
    #
    # 신선도는 **여기서 직접 본다.** `build_combos`가 오래된 값을 안 붙이니
    # `rt_price is None`만 봐도 되지만, 그건 다른 함수가 지켜주는 약속이다.
    # 이 함수만 떼어 봐도 옳아야 한다 (테스트가 이걸 잡았다).
    # 남은 것 중에서는 왜곡이 큰(배율 높은) 조합부터 — 편도합산과 실가가
    # 가장 많이 벌어지는 곳이 그쪽이다.
    return list(picked.values())


def verify_targets(cfg: Settings, combos: list[Combo]) -> list[Combo]:
    """그 풀 중 **이번에 실제로 물어볼 것.** 신선한 값은 뺀다.

    선정(`verify_pool`)과 조회 대상을 나눈 이유: 실행 요약에 '확보/대상'을
    보여주려면 분모(=풀 전체)를 알아야 하는데, 예전엔 한 함수가 둘을 섞어
    분모를 꺼낼 수 없었다 (v2.36).
    """
    def ratio(c: Combo) -> float:
        o = c.out_leg.get("price") or 1
        return (c.ret_leg.get("price") or 0) / o

    cut = (dt.datetime.now(dt.timezone.utc)
           - dt.timedelta(days=cfg.rt_freshness_days)).isoformat()
    todo = [c for c in verify_pool(cfg, combos)
            if not (c.rt_price and (c.rt_at or "") >= cut)]
    # 줄 세우기 (v2.79): **도시×월마다 싼 순위대로 돌아가며**, 다섯 번째마다 배율 큰 것 하나.
    # 전엔 배율(오는편/가는편) 큰 순이었다. 확인된 왕복값 628건으로 되짚어 보니 60건 물어 찾은
    # 도시×월 최저가가 배율 순 2/29, 순위 순 24/29였다. 배율 몫은 나고야 8/8 같은 왜곡을 위해 남긴다.
    # 순위는 **기한이 지난 왕복값까지** 쳐서 매긴다(last_pay). 왕복이 싸서 1등이던 것이 이틀 뒤
    # 편도 합산으로 돌아가 순위에서 밀리면 다시 확인받지도 못하기 때문이다.
    units: dict[str, list[Combo]] = {}
    for c in verify_pool(cfg, combos):
        units.setdefault(c.unit, []).append(c)
    rank: dict[int, tuple] = {}
    for cs in units.values():
        cs.sort(key=lambda c: (c.last_pay, c.key))
        for k, c in enumerate(cs):
            rank[id(c)] = (k, c.last_pay / max(cs[0].last_pay, 1), c.key)
    main = sorted(todo, key=lambda c: (c.rt_price is not None, c.rt_at if c.rt_price else "", rank[id(c)]))
    skew = sorted((c for c in todo if c.rt_price is None and ratio(c) >= cfg.verify_skew_ratio),
                  key=lambda c: (-ratio(c), c.key))
    out: list[Combo] = []
    used: set[int] = set()
    a, b = iter(main), iter(skew)
    while len(out) < min(len(todo), cfg.verify_max_queries):
        it = b if len(out) % 5 == 4 else a
        c = next((x for x in it if id(x) not in used), None)
        if c is None:
            c = next((x for x in a if id(x) not in used), None)
            if c is None:
                break
        used.add(id(c))
        out.append(c)
    return out


def top_refresh(cfg: Settings, combos: list[Combo], legs: list[Leg], per_unit: int = 3,
                fresh_hours: float = 3, cap: int = 130) -> tuple[list[Leg], list[Combo]]:
    """**보이는 것부터 다시 본다** (v2.80). 도시×월 상위 몇 개의 값을 이루는 (편도 다리, 왕복).

    12/24~1/1 편도 1,723쌍: 하루 안에 다시 봐도 절반이 5% 넘게 달라져 있었다(되돌아온 것은 12%
    → 읽기 흔들림이 아니라 진짜 변동). 전체를 고르게 도는 방식으로는 고정판 값이 중앙 28시간
    묵는다. 상위 것은 160쪽쯤이면 다 볼 수 있으니 매 실행 여기부터 쓴다. 오래되어 싸 보이는
    값도 상위로 올라온 순간 확인되므로 저절로 걸러진다.
    """
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=fresh_hours)).isoformat()
    by_key = {x.key: x for x in legs}
    units: dict[str, list[Combo]] = {}
    for c in combos:
        if not c.route.domestic:
            units.setdefault(c.unit, []).append(c)
    for cs in units.values():
        cs.sort(key=lambda c: (c.pay, c.key))
    out_l, out_r, used = [], [], set()
    for k in range(per_unit):
        for cs in units.values():
            if k >= len(cs) or len(out_l) + len(out_r) >= cap:
                continue
            c = cs[k]
            if c.seen_at >= cut:
                continue
            if c.rt_price and c.rt_price < c.price:
                if c.key not in used:
                    used.add(c.key)
                    out_r.append(c)
                continue
            for lk, lg in ((f"{c.route.key}|out|{c.dep.isoformat()}", c.out_leg),
                           (f"{c.back.key}|ret|{c.ret.isoformat()}", c.ret_leg)):
                if lk in by_key and lk not in used and (lg.get("checked_at") or "") < cut:
                    used.add(lk)
                    out_l.append(by_key[lk])
    return out_l, out_r


def mix_jobs(legs: list, rts: list, head: int = 6, n_leg: int = 5, n_rt: int = 3) -> list:
    """편도 5 : 왕복 3으로 섞는다 (v2.79). 맨 앞은 구글이 되는지 재는 편도 몇 건.

    구글은 한 번 열리면 약 240건 답하고 닫힌다(12/31~1/1 다섯 실행 239~251). 전엔 편도가 이
    몫을 다 써서 왕복 확인이 세 실행 내리 0건이었다. 편도는 한 바퀴가 1.5일이라 나눠도 남는다.
    """
    out, a, b = list(legs[:head]), iter(legs[head:]), iter(rts)
    while True:
        chunk = [x for _, x in zip(range(n_leg), a)] + [x for _, x in zip(range(n_rt), b)]
        if not chunk:
            return out
        out += chunk


def naver_check_jobs(cfg: Settings, state, combos: list[Combo], today: dt.date,
                     per_unit: int = 2) -> list[tuple]:
    """네이버로 값을 대볼 것: 도시×월 최저 몇 개 중 이틀 안에 안 본 것 (v2.79)."""
    from .naver_intl import key_of
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).isoformat()
    units: dict[str, list[Combo]] = {}
    for c in combos:
        if not (c.is_cross or c.route.domestic or c.route.key in (cfg.known_empty or [])):
            units.setdefault(c.unit, []).append(c)
    out = []
    for cs in units.values():
        for k, c in enumerate(sorted(cs, key=lambda c: (c.pay, c.key))[:per_unit]):
            at = (state.naver_rt.get(key_of(c.route.key, c.dep, c.nights)) or {}).get("tried_at", "")
            if at < cut:
                out.append((k, at, c.key, (c.route, c.dep, c.nights)))
    return [x[-1] for x in sorted(out, key=lambda x: x[:3])]


def empty_slots(cfg: Settings, state, today: dt.date) -> list[dict]:
    """노선·방향·월 단위로 **가격이 하나도 없는 구간** (v2.62).

    동계 스케줄(10/25~)로 가고시마·마카오 귀국편 시각이 선호 창 밖으로 옮겨
    11·12월이 2주 가까이 통째로 비어 있었는데, 실패가 아니라 '편 없음'이라
    아무 경고도 없었다. 다리 5개 이상인 달이 0건이면 표시한다.
    `known_empty`(운휴 확인된 노선)는 뺀다. 탈락한 편의 시각(`seen`)을 함께
    모아 무엇 때문에 비었는지 바로 보이게 한다.
    """
    from collections import defaultdict
    tot: dict = defaultdict(int)
    got: dict = defaultdict(int)
    conf: dict = defaultdict(int)
    seen: dict = defaultdict(lambda: defaultdict(int))
    skip = set(cfg.known_empty or [])
    for leg in all_legs(cfg, today):
        if leg.route.key in skip or f"{leg.route.key}|{leg.direction}" in skip:
            continue
        k = (leg.route.key, leg.direction, leg.date.month)
        tot[k] += 1
        e = state.legs.get(leg.key) or {}
        if e.get("price"):
            got[k] += 1
        conf[k] += bool(e.get("confirmed"))
        for s in e.get("seen") or []:
            seen[k][s] += 1
    out = []
    for k, n in sorted(tot.items()):
        # 못 찾은 게 아니라 **없다고 확인된** 다리가 대부분일 때만 (v2.70)
        if n >= 5 and got[k] == 0 and conf[k] >= n * 0.7:
            top = sorted(seen[k], key=lambda s: -seen[k][s])[:3]
            out.append({"route": k[0], "dir": k[1], "month": k[2], "legs": n,
                        "seen": top})
    return out


def order_legs(cfg: Settings, state, legs: list[Leg], today: dt.date) -> list[Leg]:
    """검색 순서: 가까운 날짜(주시 기간)와 먼 날짜를 **번갈아**, 각각 오래 시도 안 한 것부터 (v2.70).

    v2.65~69는 가까운 날짜를 먼저 다 봤는데, 실행당 500개쯤 보는 상황에서 가까운 것만
    570개라 먼 날짜 1,000여 개는 **영영 차례가 오지 않았다**.
    """
    until = today + dt.timedelta(days=cfg.attention_days)

    def tried(lg):
        e = state.legs.get(lg.key) or {}
        return (e.get("tried_at") or e.get("checked_at") or "", lg.date)
    near = sorted((x for x in legs if x.date <= until), key=tried)
    far = sorted((x for x in legs if x.date > until), key=tried)
    out: list[Leg] = []
    for i in range(max(len(near), len(far))):
        out += near[i:i + 1] + far[i:i + 1]
    return out


def known_good_first(state, legs: list[Leg], n: int = 6) -> list[Leg]:
    """**최근에 읽힌 노선**을 서로 다르게 n건 맨 앞에 (v2.78).

    구글이 되는지 안 되는지는 되는 것이 확인된 노선으로 재야 한다. 원래 안 되는 노선으로
    재면 구글이 멀쩡해도 '안 된다'가 나온다.
    """
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).isoformat()
    best: dict = {}
    for x in legs:
        e = state.legs.get(x.key) or {}
        at = e.get("checked_at") or ""
        if e.get("price") and at >= cut:
            k = (x.route.key, x.direction)
            if k not in best or at < best[k][0]:      # 어차피 볼 것 중 오래된 것부터
                best[k] = (at, x)
    front = [x for _, x in sorted(best.values(), key=lambda v: v[0])][:n]
    keys = {x.key for x in front}
    return front + [x for x in legs if x.key not in keys]


def reopen_probe(cfg: Settings, state, today: dt.date) -> list[Leg]:
    """운휴 노선마다 한 건: 다시 뜨는지 본다. 가격이 잡히면 그 노선 조합이 저절로 나온다 (v2.78)."""
    out = []
    for key in cfg.known_empty or []:
        xs = [x for x in all_legs(cfg, today, with_empty=True) if x.route.key == key]
        xs.sort(key=lambda x: ((state.legs.get(x.key) or {}).get("tried_at") or "", x.date))
        out += xs[:1]
    return out


def google_queue(cfg: Settings, state, legs: list[Leg], today: dt.date) -> list[Leg]:
    """크롬으로 볼 순서 (v2.78): 되는 노선 몇 건 → 빈 도시×월 → 오래된 것. 운휴 확인은 30번째쯤."""
    q = known_good_first(state, fill_first(cfg, state, order_legs(cfg, state, legs, today), today))
    keys = {x.key for x in q}
    return q[:30] + [x for x in reopen_probe(cfg, state, today) if x.key not in keys] + q[30:]


def audit_rules(cfg: Settings, combos: list[Combo], today: dt.date) -> tuple[list, dict]:
    """만들어진 조합을 **정한 규칙과 다시 대조**한다 (v2.74). (통과한 것, 위반별 건수).

    조합은 여러 단계(요청·크롬·네이버·예비)에서 온다. 단계마다 조건을 거르지만 하나라도
    빠뜨리면 조용히 새어 나온다. 화면·알림 직전에 한곳에서 다시 보고, 어긋난 것은 빼며,
    결과를 고정판 상태줄에 적는다. 규칙은 config.yaml에서 읽으므로 설정을 바꾸면 같이 바뀐다.
    """
    now = dt.datetime.now(dt.timezone.utc)
    ex = {str(a).upper() for a in cfg.exclude_airlines}

    def tm(s):
        try:
            return dt.time(*map(int, str(s)[:5].split(":")))
        except (TypeError, ValueError):
            return None

    def inside(route, way, t):
        return any(w and w[0] <= t <= w[1] for w in (
            cfg.effective_window(route.key, way), cfg.window_for(route.key, way),
            cfg.fallback_window_for(route.key, way)))
    ok, bad = [], {}
    for c in combos:
        o, b, back = c.out_leg, c.ret_leg, c.ret_route or c.route
        od, bd, ba = tm(o.get("dep_time")), tm(b.get("dep_time")), tm(b.get("arr_time"))
        why = []
        if not today < c.dep <= c.ret <= cfg.period_end:
            why.append("기간")
        if is_excluded_departure(cfg, c.dep):
            why.append("출발 요일")
        if c.nights not in cfg.trip_nights:
            why.append("박수")
        if (od and not inside(c.route, "out", od)) or (bd and not inside(back, "ret", bd)):
            why.append("시간대")
        if (cfg.return_arrive_same_day and not back.next_day_ok and ba and bd and ba < bd):
            why.append("자정 넘김")
        if any((x.get("carrier") or "").upper() in ex or "피치" in (x.get("airline") or "")
               or "PEACH" in (x.get("airline") or "").upper() for x in (o, b)) and ex:
            why.append("제외 항공사")
        for x in (o, b):
            at = x.get("checked_at") or x.get("at")
            lim = max(cfg.leg_freshness_days, cfg.naver_rt_fresh_days) + 1
            if at and (now - dt.datetime.fromisoformat(at)).total_seconds() > lim * 86400:
                why.append("오래된 값")
                break
        for w in why:
            bad[w] = bad.get(w, 0) + 1
        if not why:
            ok.append(c)
    return ok, bad


def fill_first(cfg: Settings, state, legs: list[Leg], today: dt.date,
               per_unit: int = 3) -> list[Leg]:
    """조합이 하나도 없는 **도시×월**의 다리를 맨 앞으로 (v2.73).

    고정판은 도시마다 달별로 최소 하나를 보여 주기로 했는데, 전체를 도는 데 며칠 걸리는
    동안 어떤 달은 통째로 비었다(12/24: 마카오 1·2월, 호치민·치앙마이 2월). 가는 편과
    그 짝(오는 편)을 함께 넣어야 조합이 된다. 못 읽은 것은 다음 실행에서 다시 앞세운다
    (2시간). '편 없음'이 확인된 것은 앞세우지 않는다.
    """
    have = {(c.city, c.dep.strftime("%Y-%m")) for c in build_combos(cfg, state, today)}
    cut = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
    by_key = {x.key: x for x in legs}

    def ready(x):
        e = state.legs.get(x.key) or {}
        return bool(e.get("price") or e.get("confirmed"))

    def dead(x):          # '조건 맞는 편 없음'이 확인된 다리 — 짝을 채워도 조합이 안 된다 (v2.74)
        e = state.legs.get(x.key) or {}
        return bool(e.get("confirmed")) and not e.get("price")
    units: dict = {}
    for x in legs:
        u = (_seoul_group(cfg, x.route), x.date.strftime("%Y-%m"))
        if x.direction != "out" or u in have:
            continue
        for n in cfg.trip_nights:
            back = by_key.get(f"{x.route.key}|ret|{(x.date + dt.timedelta(days=n)).isoformat()}")
            pair = [y for y in (x, back) if y is not None and not ready(y)]
            if back is not None and pair and not dead(x) and not dead(back) and all(
                    (state.legs.get(y.key) or {}).get("tried_at", "") < cut for y in pair):
                units.setdefault(u, []).append(((x.date.day * 7) % 31, len(pair), n, pair))
    front: list[Leg] = []
    for i in range(per_unit):
        for u, cands in units.items():
            cands.sort(key=lambda c: c[:3])
            if i < len(cands):
                front += [y for y in cands[i][3] if y not in front]
    seen = {x.key for x in front}
    return front + [x for x in legs if x.key not in seen]


def lap_progress(cfg: Settings, state, today: dt.date) -> tuple[int, int]:
    """한 바퀴 진행도: 최근 신선도 기한 안에 **결과를 확인한** 다리 / 전체 (v2.70)."""
    cut = (dt.datetime.now(dt.timezone.utc)
           - dt.timedelta(days=cfg.leg_freshness_days)).isoformat()
    legs = all_legs(cfg, today)
    done = sum(1 for x in legs
               if (e := state.legs.get(x.key) or {}).get("checked_at", "") >= cut
               and (e.get("price") or e.get("confirmed")))
    return done, len(legs)


def run_status(cfg: Settings, state, combos: list[Combo]) -> str:
    """실행이 제대로 돌았는지 **한 줄로.** 고정판 첫 통 제목 아래에 붙인다.

    왜 여기인가: 이 숫자들은 Actions 로그에만 있었고, **열어야만 보이는
    정보는 결국 확인하지 않는다.** 새 메시지로 보내면 하루 24통이라 그것대로
    소음이다. 고정판은 매 실행 조용히 갱신되므로 추가 메시지 0에 늘 최신이다.

    **세 항목 모두 같은 규칙**: `확보/대상 (+이번에 늘어난 것)`.
    분모가 있어야 '많다/적다'를 판단할 수 있고, 규칙이 같아야 읽을 때
    매번 다시 해석하지 않는다.
    """
    r = (state.meta.get("last_run") or {})
    m = state.meta

    def frac(name, got, total, plus=None):
        """`확보/대상 (+이번)`. **물어봤으면 0이어도 적는다.**

        '실패는 0이어도 적는다'고 해놓고 (+N)은 0일 때 숨기고 있었다.
        그래서 왕복 87건을 물어 전부 실패한 실행이 `왕복 525/603`으로만
        보였다 — 아무 일도 안 한 것과 구분이 안 된다 (v2.38).
        """
        s = f"{name} {got:,}/{total:,}" if total else f"{name} {got:,}"
        return s + (f"(+{plus:,})" if plus is not None else "")

    parts = []
    if r.get("legs"):
        parts.append("구글 응답 없음" if r.get("google_shut") and not r.get("gb_ok")
                     else frac("구글", r.get("legs_ok", 0), r["legs"]))
    if r.get("nvi_asked"):
        parts.append(f"네이버 국제선 +{r.get('nvi_ok', 0):,}")
    try:
        done, total = lap_progress(cfg, state, dt.datetime.now(
            dt.timezone(dt.timedelta(hours=9))).date())
        parts.append(f"한 바퀴 {done:,}/{total:,}")
    except Exception:  # noqa: BLE001 - 상태줄이 화면을 깨면 안 된다
        pass
    nv_total = int(m.get("naver_total", 0))
    if nv_total:
        # 네이버는 **이번 실행에서 실제로 돌았을 때만** (+N)을 붙인다.
        # 건너뛴 실행에 (+0)을 달면 '실패했나?'로 읽힌다.
        parts.append(frac("제주", len(getattr(state, "naver_legs", {}) or {}),
                          nv_total, r.get("naver_new"))
                     + f" {m.get('naver_runs', 0)}/{cfg.naver_runs_per_day}회")
    if r.get("rt_pool"):
        # 분자도 **풀 안**에서만 센다 (v2.55). 전엔 전체 조합에서 rt가 붙은 것을
        # 세어 풀(도시별 상위 + 배율 대상, 매 실행 바뀜)을 벗어난 조합의 옛 실가까지
        # 들어갔다 → `왕복 590/532`처럼 분자가 분모보다 컸다(실사용 보고).
        # 분모와 같은 집합에서 세야 '확보/대상'이 된다.
        known = sum(1 for c in verify_pool(cfg, combos) if c.rt_price is not None)
        # 물어본 게 있으면 결과가 0이어도 적는다 — 전부 실패한 실행이
        # '아무것도 안 한 실행'처럼 보이면 안 된다.
        got = r.get("rt_ok", 0) if r.get("rt_asked") else None
        parts.append(frac("왕복", known, r["rt_pool"], got))
    # 실패는 **0이어도 적는다.** 0을 봐야 정상임이 확인된다.
    # '실패'라고만 적으니 실행 자체가 실패한 것으로 읽혔다(12/24) → 무슨 숫자인지 적는다
    parts.append(f"못 읽음 {r.get('failed', 0):,}(다음에 재시도)" if r.get("failed") else "못 읽음 0")
    if r.get("gb_stuck"):
        parts.append("⚠ 계속 안 읽힘: " + ", ".join(r["gb_stuck"][:3]))
    if "rule_bad" in r:
        rb = r["rule_bad"]
        parts.append("규칙 점검 ✓" if not rb else
                     "⚠ 규칙 위반 제외 " + "·".join(f"{k} {v}" for k, v in rb.items()))
    if m.get("last_crash"):
        parts.append(f"⚠ 지난 실행 중단: {m['last_crash'].get('error', '')[:60]}")
    # 차단은 실패의 한 종류지만 대처가 다르다(코드 문제가 아님) — 따로 보인다 (v2.64)
    if r.get("blocked"):
        parts.append(f"구글 차단 {r['blocked']:,}"
                     + (f"·중단 {r['skipped']:,}" if r.get("skipped") else ""))
    line = "🔎 " + " · ".join(parts)
    # 빈 구간은 **있을 때만** 둘째 줄로 (v2.62). 노선·방향별로 달을 모은다.
    try:
        today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
        slots = empty_slots(cfg, state, today)
    except Exception:  # noqa: BLE001 - 상태줄이 화면을 깨면 안 된다
        slots = []
    if slots:
        from collections import OrderedDict
        grp: "OrderedDict" = OrderedDict()
        for s in slots:
            g = grp.setdefault((s["route"], s["dir"]), {"m": [], "seen": []})
            g["m"].append(s["month"])
            g["seen"] += [x for x in s["seen"] if x not in g["seen"]]
        label = {r.key: (r.label.split("-")[-1]) for r in cfg.routes}
        items = []
        for (rk, d), g in grp.items():
            seen = f" (뜨는 편 {', '.join(g['seen'][:2])})" if g["seen"] else ""
            items.append(f"{label.get(rk, rk)} {'가는편' if d == 'out' else '오는편'} "
                         f"{'·'.join(str(m) for m in g['m'])}월{seen}")
        line += "\n⚠ 빈 구간: " + " / ".join(items[:4]) + (
            f" 외 {len(items) - 4}" if len(items) > 4 else "")
    return line


def alert_selection(cfg: Settings, alerts: list[Alert]) -> dict:
    """도시별 표시 후보 top N. **engine과 notify가 이 함수 하나를 공유한다.**

    예전엔 같은 규칙이 두 곳에 복사돼 있었다 — 왕복 검증을 받는 대상과 실제
    화면에 실리는 대상이 어긋나면 알림에 검증 안 된 값이 나간다.

    잣대는 `combo.pay`다. 편도합산(`price`)으로 고르면 **왕복이 싼 조합이
    후보 top N에서 밀려 아예 안 보인다** — 화면엔 pay를 찍으면서 고르기는
    price로 하던 게 v2.27까지 남아 있던 마지막 구멍이었다.
    """
    from collections import defaultdict
    by_city: dict[str, list[Alert]] = defaultdict(list)
    for a in alerts:
        by_city[_seoul_group(cfg, a.combo.route)].append(a)
    return {k: sorted(v, key=lambda a: a.combo.pay)[: cfg.bundle_top_n]
            for k, v in by_city.items()}


def display_selection(cfg: Settings, alerts: list[Alert]) -> list[Alert]:
    """왕복 검증 쿼리를 '실제로 표시될 건'에만 쓰기 위한 평탄화 버전."""
    picked: list[Alert] = []
    for items in alert_selection(cfg, alerts).values():
        picked += items
    return picked


_METRIC = "pay-v2"   # 기준가가 어떤 금액 기준인지. 바뀌면 전부 다시 심는다.

# 발송 기록이 오염된 시점을 표시한다. 이 값이 다르면 한 번 비운다.
# v2.19 이전에는 **표시되지도 않은 알림 후보 전부**를 '보냄'으로 기록해,
# 메시지에 안 나간 조합이 재알림 문턱에 걸려 조용히 억제됐다 (누적 216건 중
# 대부분이 그런 기록이었다).
_SENT_EPOCH = "v2.20-shown-only"


def process(cfg: Settings, state: State, combos: list[Combo],
            today: dt.date) -> list[Alert]:
    """기준가 갱신 + 알림 판정. 관측 기간에는 수집만 하고 빈 리스트 반환."""
    first_run = state.first_run_date(today)
    observing = today < first_run + dt.timedelta(days=cfg.observation_days)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    # 1) unit별 오늘의 최저 콤보가격 기록
    # 지표가 바뀌면(편도합산 → 실제 낼 금액) 기존 기준가는 잣대가 다르다.
    # 그대로 두면 갑자기 전부 '싸졌다'가 되어 알림이 쏟아진다 (v2.09).
    if state.meta.get("sent_epoch") != _SENT_EPOCH:
        n = len(state.alerts_sent)
        state.alerts_sent.clear()
        state.meta["sent_epoch"] = _SENT_EPOCH
        log.info("발송 기록 초기화: 표시되지 않은 기록 %d건 폐기 (%s)",
                 n, _SENT_EPOCH)

    if state.meta.get("baseline_metric") != _METRIC:
        state.baselines.clear()
        state.meta["baseline_metric"] = _METRIC
        log.info("기준가 지표 변경(%s) → 전부 새로 심는다", _METRIC)

    todays_min: dict[str, int] = {}
    for c in combos:
        todays_min[c.unit] = min(todays_min.get(c.unit, c.pay), c.pay)

    for unit, price in todays_min.items():
        # 단위가 바뀌면(v2.07 도시 통합) 기준가가 전부 새로 생긴다. 그때 전부
        # "새로 찾은 조합"으로 알리면 수십 통이 쏟아지므로 이번 실행은 심기만 한다.
        fresh_unit = unit not in state.baselines
        b = state.baselines.setdefault(unit, {"daily_min": {}})
        if fresh_unit:
            b["_seeded"] = today.isoformat()
        dm = b["daily_min"]
        dm[today.isoformat()] = min(dm.get(today.isoformat(), price), price)
        cutoff = (today - dt.timedelta(days=cfg.baseline_recalc_window)).isoformat()
        b["daily_min"] = {d: p for d, p in dm.items() if d >= cutoff}

        # 역대 최저 (unit 단위)
        if "alltime_min" not in b or price < b["alltime_min"]:
            b["alltime_min_prev"] = b.get("alltime_min")
            b["alltime_min"] = price
            b["alltime_min_at"] = now_iso

        # 기준가: 관측기간엔 관측 최저로 수렴, 이후엔
        # 기준가는 최근 daily_min 중앙값으로 내려간다. 다만 **영영 도달 불가능한
        # 값에 갇히면 알림이 조용해진다** — 예: 네이버가 만든 낮은 값에 기준가가
        # 박힌 뒤 네이버 수집이 끊기면 그 단위는 다시 울리지 않는다.
        # → 최근 창 전체가 기준가를 한 번도 못 건드렸으면 중앙값까지 올린다 (v1.92).
        if observing or "baseline" not in b:
            b["baseline"] = min(b.get("baseline", price), price)
        else:
            recent = list(b["daily_min"].values())
            if recent:
                candidate = int(statistics.median(recent))
                if candidate < b["baseline"]:
                    b["baseline"] = candidate
                elif (len(recent) >= cfg.baseline_unstick_days
                      and min(recent) > b["baseline"]):
                    # 창 안의 어느 날도 기준가에 못 닿았다 → 시세가 올라간 것
                    b["baseline"] = candidate
                    b["unstuck_at"] = dt.datetime.now(
                        dt.timezone.utc).isoformat(timespec="seconds")

    if observing:
        return []

    # 2) 알림 판정
    alerts: list[Alert] = []
    for c in combos:
        b = state.baselines.get(c.unit)
        if not b or "baseline" not in b:
            continue
        # 새로 생긴 단위는 observation_days 동안 심기만 한다 (v2.45).
        # 전에는 첫날만 건너뛰었는데, 둘째 날은 왕복 실가가 채워지면서
        # pay가 내려가 "싸졌다"고 오판한다 — 시세가 아니라 데이터가 찬 것이다.
        # 가동 초기 전체 관측기간과 같은 길이를 단위별로도 둔다.
        seeded = b.get("_seeded")
        if seeded and today < (dt.date.fromisoformat(seeded)
                               + dt.timedelta(days=cfg.observation_days)):
            continue
        is_record = c.pay <= b["alltime_min"] and b.get("alltime_min_at") == now_iso \
            and todays_min.get(c.unit) == c.pay
        # 기준가와 같기만 해도 알리면 '특가 아닌 알림'이 대부분이 된다 (v1.42).
        # 새로 생긴 unit은 기준가 = 자기 가격이라 특히 그렇다.
        is_below_baseline = c.pay <= b["baseline"] * (
            1 - cfg.min_below_baseline_pct / 100)
        if not (is_record or is_below_baseline):
            continue
        # 중복 억제: 직전 알림가보다 min_redrop_pct 이상 더 싸졌을 때만 재알림.
        # (예전엔 1원만 내려도 다시 보내서 같은 조합이 반복 노출됐다)
        sent = state.alerts_sent.get(c.key)
        if sent:
            need = sent["price"] * (1 - cfg.min_redrop_pct / 100)
            if c.pay > need:
                continue
        alerts.append(Alert(
            kind="record" if is_record else "baseline",
            combo=c,
            baseline=b["baseline"],
            prev_min=b.get("alltime_min_prev"),
            prev_sent=sent["price"] if sent else None,
        ))

    # 3) 전송 확정분 기록 (실 전송은 notify 성공 후 caller가 확정해도 되지만
    #    실패 시 다음 실행에서 재시도되는 편이 안전해 여기서는 기록만 준비)
    return alerts


def mark_sent(state: State, alerts: list[Alert]) -> None:
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    for a in alerts:
        state.alerts_sent[a.combo.key] = {"price": a.combo.pay, "at": now}


# ---------------------------------------------------------------- 관측기간 리포트

def is_observing(cfg: Settings, state: State, today: dt.date) -> bool:
    first_run = state.first_run_date(today)
    return today < first_run + dt.timedelta(days=cfg.observation_days)


# ---------------------------------------------------------------- 한 바퀴 진행도

def note_shard(cfg: Settings, state: State, shard: int) -> tuple[int, int, bool]:
    """이번 실행의 샤드를 진행도에 기록.

    Returns: (이번 바퀴에 훑은 샤드 수, 전체 샤드 수, 방금 한 바퀴를 마쳤는가)

    샤드 커서는 매 실행 +1 되므로 shards번이면 전 조합을 한 번씩 본다. 다만
    실행이 생략·중복될 수 있어 단순 카운트 대신 '본 샤드 집합'으로 판정한다.
    """
    seen = set(state.meta.get("cycle_shards") or [])
    if not seen:
        state.meta["cycle_started_at"] = dt.datetime.now(
            dt.timezone.utc).isoformat(timespec="seconds")
    seen.add(shard)
    done = len(seen) >= cfg.shards
    state.meta["cycle_shards"] = [] if done else sorted(seen)
    if done:
        state.meta["last_cycle_done_at"] = dt.datetime.now(
            dt.timezone.utc).isoformat(timespec="seconds")
    return (cfg.shards if done else len(seen)), cfg.shards, done


def cycle_report(cfg: Settings, state: State, today: dt.date,
                 total_legs: int) -> str | None:
    """한 바퀴 완료 시각 헤더. 본문(도시별 최저 조합)은 notify가 붙인다.

    None이면 정책상 보내지 않는다는 뜻.
    """
    policy = cfg.cycle_report
    if policy == "off":
        return None
    if policy == "daily":
        if state.meta.get("last_cycle_report") == today.isoformat():
            return None
        # 한국 시각 기준 digest_hour 이후 첫 완주에만 보낸다.
        # 예전엔 '날짜가 바뀐 뒤 첫 완주'라 새벽 1시쯤 울렸다 (v1.46).
        kst_hour = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=9)).hour
        if kst_hour < cfg.digest_hour:
            return None
    state.meta["last_cycle_report"] = today.isoformat()

    started = state.meta.get("cycle_started_at")
    took = ""
    if started:
        try:
            d = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(started)
            mins = int(d.total_seconds() // 60)
            took = (f" · {mins // 60}시간 {mins % 60}분 걸림" if mins >= 60
                    else f" · {mins}분 걸림")
        except ValueError:
            pass
    return f"{total_legs:,}개 편도를 모두 확인했습니다{took}"


def _baseline_lines(cfg: Settings, state: State) -> list[str]:
    """노선·월별 현재 최저가 목록 (1인당)."""
    labels = {r.key: r.label for r in cfg.routes}
    out = []
    for unit in sorted(state.baselines):
        b = state.baselines[unit]
        if "baseline" not in b:
            continue
        route_key, month = unit.split("|")
        m = int(month.split("-")[1])
        per = round(b["baseline"] / max(cfg.adults, 1))
        out.append(f"· {labels.get(route_key, route_key)} {m}월: ₩{per:,}/인")
    return out


def observation_report(cfg: Settings, state: State, today: dt.date) -> str | None:
    """관측 기간 중 하루 1회 상황 메시지. 콤보(기준가)가 있으면 기준가 요약,
    아직 없으면 수집 현황을 보낸다 — 침묵으로 시스템 생사를 알 수 없는 상태 방지."""
    if not is_observing(cfg, state, today):
        return None
    if state.meta.get("last_obs_report") == today.isoformat():
        return None
    state.meta["last_obs_report"] = today.isoformat()

    labels = {r.key: r.label for r in cfg.routes}
    day_n = (today - state.first_run_date(today)).days + 1
    head = (f"📡 <b>관측 {day_n}일차</b> "
            f"(총 {cfg.observation_days}일, 이후 특가 알림 시작)")

    if state.baselines:  # 콤보가 생겨 기준가 형성 중
        lines = [head + " — 기준가 형성 중"]
        for unit in sorted(state.baselines):
            b = state.baselines[unit]
            if "baseline" not in b:
                continue
            route_key, month = unit.split("|")
            m = int(month.split("-")[1])
            lines.append(f"· {labels.get(route_key, route_key)} {m}월: "
                         f"현재 최저 ₩{b['baseline']:,}")
        if len(lines) > 1:
            return "\n".join(lines)

    # 콤보가 아직 없음 → 편도 수집 현황으로 대체
    per_route: dict[str, list[int]] = {r.key: [0, 0] for r in cfg.routes}  # [가격확보, 조회완료]
    for key, e in state.legs.items():
        rk = key.split("|")[0]
        if rk not in per_route:
            continue
        per_route[rk][1] += 1
        if e.get("price") is not None:
            per_route[rk][0] += 1
    total = sum(v[0] for v in per_route.values())
    lines = [head + " — 편도 가격 수집 중",
             f"수집된 편도 최저가 {total}건 · 왕복 조합은 짝이 모이면 자동 생성"]
    for rk in sorted(per_route, key=lambda k: -per_route[k][0]):
        got, seen = per_route[rk]
        note = " ⚠️ 데이터 없음" if seen >= 5 and got == 0 else ""
        lines.append(f"· {labels[rk]}: {got}건{note}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 오류 감시

def failure_alert_needed(cfg: Settings, state: State) -> str | None:
    """연속 N회 실행에서 실패율 초과 시 메시지 반환 (쿨다운 적용)."""
    runs = state.meta.get("recent_runs", [])[-cfg.failure_alert_streak:]
    if len(runs) < cfg.failure_alert_streak:
        return None
    bad = all(
        r["attempted"] > 0 and r["failed"] / r["attempted"] > cfg.failure_alert_threshold
        for r in runs
    )
    if not bad:
        return None
    # 하루 안에 제대로 읽은 실행이 있으면 경보가 아니다 (v2.76). 구글은 원래 열렸다 닫혔다 하고
    # 가격은 5일 유효하다. 전엔 1차 시도 숫자만 봐서 200건 넘게 읽은 실행에서도 경보를 5번 보냈다.
    good = state.meta.get("last_good_run")
    if good and dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(good) < dt.timedelta(hours=24):
        return None
    # 구글이 죽어도 네이버가 가격을 채우고 있으면 경보가 아니다 (v2.71)
    if (state.meta.get("last_run") or {}).get("nvi_ok", 0) >= 10:
        return None
    last = state.meta.get("last_failure_alert")
    if last:
        since = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last)
        if since < dt.timedelta(hours=cfg.failure_alert_cooldown_hours):
            return None
    state.meta["last_failure_alert"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    rate = runs[-1]["failed"] / runs[-1]["attempted"] * 100
    # 원인을 메시지에 바로 싣는다 (v2.64). 예전 문구는 "로그를 확인하라"였는데
    # 로그는 밖에서 볼 수 없어 원인을 몰랐다.
    kinds = ((state.meta.get("last_errors") or {}).get("kinds") or {})
    why = " · ".join(f"{k} {n}" for k, n in list(kinds.items())[:3])
    lr = state.meta.get("last_run") or {}
    if lr.get("blocked"):
        hint = ("구글이 실행 서버를 막고 있습니다(코드 문제 아님). 연속 차단 시 검색을 멈추고 "
                "직전 가격을 유지합니다. 보통 며칠 안에 풀립니다.")
    elif lr.get("google_shut"):
        hint = (f"구글을 크롬으로 열어도 {lr.get('gb_ok', 0)}건만 읽혔고({lr.get('gb_stopped') or '-'}), 네이버도 "
                f"{lr.get('nvi_ok', 0)}건만 읽혔습니다"
                + (f" ({lr['nvi_stopped']})" if lr.get("nvi_stopped") else "")
                + ". 저장된 가격을 유지합니다.")
    else:
        hint = "구글 응답 형식이 바뀌었을 수 있습니다. 코드 점검이 필요합니다."
    return (f"⚠️ 가격 조회가 계속 실패하고 있어요 (최근 실패율 {rate:.0f}%).\n"
            + (f"원인: {why}\n" if why else "") + hint)
