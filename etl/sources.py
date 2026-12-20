"""원천 두 가지: 문서 폴더, 그룹웨어 API.

그룹웨어 데이터는 그룹웨어 DB를 직접 읽지 않고 API로 가져온다. 4편에서 비서 계정(assistant)에게 그룹웨어 스키마 권한을
주지 않은 경계를 ETL도 똑같이 지킨다. 사용자마다 볼 수 있는 일정·결재가 달라서 사용자 전원으로 한 번씩 묻고 id로 합친다.
"""

from __future__ import annotations

import os

import httpx

GROUPWARE_URL = os.getenv("GROUPWARE_URL", "http://127.0.0.1:8100")


def fetch_groupware(base: str | None = None, client: httpx.Client | None = None) -> dict:
    base = base or GROUPWARE_URL
    c = client or httpx.Client(base_url=base, timeout=15)
    try:
        users = c.get("/api/users").json()
        events, approvals = {}, {}
        for u in users:
            h = {"X-User": u["id"]}
            for e in c.get("/api/events", headers=h).json():
                events[e["id"]] = e
            for role in ("drafter", "approver"):
                for a in c.get("/api/approvals", params={"role": role}, headers=h).json():
                    approvals[a["id"]] = a
        return {"users": users, "events": [events[k] for k in sorted(events)],
                "approvals": [approvals[k] for k in sorted(approvals)]}
    finally:
        if client is None:
            c.close()
