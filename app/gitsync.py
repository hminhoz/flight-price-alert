"""대기했다 시작한 실행이 옛 상태로 돌지 않게 한다 (v2.75).

GitHub Actions는 실행을 **예약된 시점**의 커밋으로 받는다. 앞 실행이 끝나길 기다렸다
시작해도 마찬가지라, 앞 실행이 저장한 가격을 모른 채 40분을 돌고 마지막 저장에서 충돌해
전부 잃었다(12/24 #935: 57분 도는 #934 뒤에서 대기 → X). 워크플로 파일은 사용자가 손으로
고쳐야 해서 여기서 막는다.

1. 시작할 때 최신 main을 받아 그 위에서 돈다. 코드가 바뀌었으면 새 코드로 다시 시작한다.
2. 그래도 저장 때 data/가 겹치면 **방금 수집한 쪽**으로 합치게 해 둔다(저장 단계의
   `git pull --rebase`가 이 설정을 쓴다).
실패해도 예외를 내지 않는다 — 예전처럼 도는 것이 안 도는 것보다 낫다.
"""
from __future__ import annotations

import logging
import os
import pathlib
import subprocess

log = logging.getLogger(__name__)
_FLAG = "FPA_SYNCED"


def _git(*a: str) -> str:
    r = subprocess.run(["git", *a], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"git {a[0]}: {(r.stderr or r.stdout).strip()[-200:]}")
    return r.stdout.strip()


def _merge_rule() -> None:
    """data/ 충돌은 새로 만든 커밋 쪽으로. (rebase에서 %B = 옮기는 커밋 = 이번 실행)"""
    _git("config", "merge.newest.name", "keep this run's data")
    _git("config", "merge.newest.driver", "cp %B %A")
    p = pathlib.Path(_git("rev-parse", "--git-path", "info/attributes"))
    p.parent.mkdir(parents=True, exist_ok=True)
    old = p.read_text() if p.exists() else ""
    if "merge=newest" not in old:
        p.write_text(old + "\ndata/** merge=newest\n")


def prepare() -> bool:
    """최신 main으로 옮겼으면 True (부른 쪽이 새 코드로 다시 시작한다). Actions에서만 동작."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get(_FLAG):
        return False
    os.environ[_FLAG] = "1"
    try:
        _merge_rule()
        if _git("rev-parse", "--abbrev-ref", "HEAD") != "main":
            return False
        before = _git("rev-parse", "HEAD")
        _git("fetch", "--quiet", "--depth=20", "origin", "+refs/heads/main:refs/remotes/origin/main")
        after = _git("rev-parse", "refs/remotes/origin/main")
        if before == after:
            return False
        _git("reset", "--quiet", "--hard", after)
        os.environ["FPA_SYNC_NOTE"] = f"{before[:7]}→{after[:7]}"
        log.info("대기하는 동안 저장된 것이 있어 최신으로 옮김: %s", os.environ["FPA_SYNC_NOTE"])
        return True
    except Exception as e:  # noqa: BLE001
        log.info("최신 상태 확인 실패(그대로 진행): %s", str(e)[:200])
        return False
