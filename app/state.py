"""저장소 내 JSON 상태 관리.

data/
  legs.json         편도(다리) 최신 가격: "ICN-KIX|out|2026-09-12" -> {...}
  baselines.json    노선×월 기준가: "ICN-KIX|2026-09" -> {...}
  alerts_sent.json  중복 억제: 콤보키 -> {price, at}
  meta.json         first_run, 실패 통계 등
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from .settings import ROOT

DATA = ROOT / "data"

LEG_HISTORY_DAYS = 30


def _load(name: str) -> dict:
    p = DATA / name
    if not p.exists():
        return {}
    return json.loads(p.read_text(encoding="utf-8"))


def _save(name: str, obj: dict) -> None:
    DATA.mkdir(exist_ok=True)
    (DATA / name).write_text(
        json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True),
        encoding="utf-8",
    )


class State:
    def __init__(self) -> None:
        self.legs: dict = _load("legs.json")
        self.baselines: dict = _load("baselines.json")
        self.alerts_sent: dict = _load("alerts_sent.json")
        self.meta: dict = _load("meta.json")
        # 노선·방향별 직항 출발 시각 분포 (시간창 판단 근거, v1.36)
        self.time_hist: dict = _load("time_hist.json")
        # 네이버 수집분. 구글 legs와 섞지 않고 따로 둔다 — 출처를 잃지 않고,
        # 한쪽이 실패해도 다른 쪽이 남는다 (v1.69).
        self.naver_legs: dict = _load("naver_legs.json")
        self.naver_rt: dict = _load("naver_rt.json")      # 국제선 왕복 (v2.71)
        # 왕복 실가. 메모리에만 두면 매 실행 240건을 새로 조회하고, 조회 못 한
        # 조합은 계속 편도합산(부풀려진 값)으로 표시된다 (v2.21).
        self.rt_prices: dict = _load("rt_prices.json")

    # ---------- legs ----------
    @staticmethod
    def leg_key(route_key: str, direction: str, date: str) -> str:
        return f"{route_key}|{direction}|{date}"

    def record_leg(self, key: str, *, price: int | None, airline: str = "",
                   dep_time: str = "", arr_time: str = "", carrier: str = "",
                   off_window: bool = False, seen: list | None = None,
                   now: dt.datetime | None = None) -> None:
        """price=None 이면 '조건 만족 편 없음'으로 기록.

        seen: 조건에 걸려 탈락한 직항편 출발 시각들(`17:20`, `23:45(+1)`=익일 도착).
        편이 없을 때만 남는다 — 무엇이 몇 시에 뜨는지 데이터로 보이게 (v2.62).
        """
        now = now or dt.datetime.now(dt.timezone.utc)
        today = now.date().isoformat()
        entry = self.legs.get(key, {"history": {}})
        entry.update({
            "price": price, "airline": airline, "carrier": carrier,
            "off_window": off_window,
            "dep_time": dep_time, "arr_time": arr_time,
            "checked_at": now.isoformat(timespec="seconds"),
        })
        entry["tried_at"] = entry["checked_at"]
        # 응답을 제대로 받고 '조건에 맞는 편 없음'을 확인한 경우만 confirmed (v2.70)
        entry["confirmed"] = True
        if price is None and seen:
            entry["seen"] = list(seen)
        else:
            entry.pop("seen", None)
        if price is not None:
            hist = entry.setdefault("history", {})
            prev = hist.get(today)
            hist[today] = price if prev is None else min(prev, price)
            cutoff = (now.date() - dt.timedelta(days=LEG_HISTORY_DAYS)).isoformat()
            entry["history"] = {d: p for d, p in hist.items() if d >= cutoff}
        self.legs[key] = entry

    def mark_tried(self, key: str, now: dt.datetime | None = None) -> None:
        """조회는 했으나 **응답을 못 믿을 때** — 직전 가격은 그대로 두고 시도 시각만 (v2.70).

        예전엔 '응답에 항공편 없음'을 '편 없음'으로 기록해 멀쩡한 가격을 지웠다
        (12/22 세 실행에서 266건).
        """
        now = now or dt.datetime.now(dt.timezone.utc)
        self.legs.setdefault(key, {"history": {}, "price": None})["tried_at"] = \
            now.isoformat(timespec="seconds")

    def restore_lost(self, path) -> int:
        """v2.66~69가 잘못 지운 가격을 한 번만 되살리고 파일을 지운다 (v2.70).

        원래 확인 시각을 유지하므로 신선도 기한(3일)이 지나면 자연히 빠진다.
        """
        if not path.exists():
            return 0
        n = 0
        for k, e in json.loads(path.read_text(encoding="utf-8")).items():
            cur = self.legs.get(k) or {}
            if not cur.get("price") and not cur.get("confirmed"):
                self.legs[k] = {**e, "tried_at": cur.get("checked_at") or e["checked_at"]}
                n += 1
        path.unlink()
        return n

    def fresh_leg_price(self, key: str, max_age_days: int) -> dict | None:
        e = self.legs.get(key)
        if not e or e.get("price") is None:
            return None
        checked = dt.datetime.fromisoformat(e["checked_at"])
        age = dt.datetime.now(dt.timezone.utc) - checked
        if age > dt.timedelta(days=max_age_days):
            return None
        return e

    def prune_past_legs(self, today: dt.date) -> None:
        keep = today.isoformat()
        self.legs = {k: v for k, v in self.legs.items()
                     if k.split("|")[2] >= keep}
        # 네이버 수집분도 같이 정리한다. 안 하면 지난 날짜가 계속 쌓인다 (v1.91).
        self.naver_legs = {k: v for k, v in self.naver_legs.items()
                           if k.split("|")[2] >= keep}
        # 왕복 실가도 마찬가지 (v2.41). 키가 `노선|출발일|N박`이라 [1]이 날짜다.
        # 실측 684건 중 121건(18%)이 지나간 출발일이었다 — 실행마다 커밋되는
        # 파일이라 쌓일수록 저장소만 커진다.
        rt = getattr(self, "rt_prices", None)
        if rt:
            self.rt_prices = {k: v for k, v in rt.items()
                              if k.split("|")[1] >= keep}

    # ---------- meta ----------
    def first_run_date(self, today: dt.date) -> dt.date:
        if "first_run" not in self.meta:
            self.meta["first_run"] = today.isoformat()
        return dt.date.fromisoformat(self.meta["first_run"])

    def board_ids(self) -> dict:
        return self.meta.setdefault("board_ids", {})

    def merge_time_hist(self, hist: dict) -> None:
        """실행별 시간 분포를 data/time_hist.json 에 누적한다.

        왜 파일로 남기나: 이 값은 원래 로그에만 있었는데, 로그를 옮겨오는
        과정이 번번이 실패했다. 저장소에 파일로 두면 언제든 바로 확인할 수 있고
        여러 실행이 쌓여 표본도 커진다. 초기화하려면 파일을 지우면 된다.

        hist: {(origin, dest): {hour: count}}
        """
        cur = self.time_hist
        for (o, d), hours in hist.items():
            slot = cur.setdefault(f"{o}-{d}", {})
            for h, c in hours.items():
                slot[str(h)] = slot.get(str(h), 0) + c
        cur["_runs"] = cur.get("_runs", 0) + 1
        cur["_updated"] = dt.datetime.now(dt.timezone.utc).isoformat(
            timespec="seconds")

    def record_run_stats(self, *, attempted: int, failed: int) -> None:
        runs = self.meta.setdefault("recent_runs", [])
        runs.append({
            "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "attempted": attempted, "failed": failed,
        })
        self.meta["recent_runs"] = runs[-10:]

    def save(self) -> None:
        _save("legs.json", self.legs)
        _save("baselines.json", self.baselines)
        _save("alerts_sent.json", self.alerts_sent)
        _save("meta.json", self.meta)
        _save("time_hist.json", self.time_hist)
        _save("naver_legs.json", self.naver_legs)
        _save("naver_rt.json", self.naver_rt)
        _save("rt_prices.json", self.rt_prices)
