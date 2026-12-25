"""견줘 보기 위한 흔한 구현: 답이 없으면 실패로 적고, 다시 누르면 새로 보낸다."""
from __future__ import annotations

import uuid


class NaiveService:
    def __init__(self, hospital):
        self.hospital = hospital
        self.requests: list[dict] = []

    def book(self, user_id: str, dept: str, slot: str) -> str:
        req = {"key": uuid.uuid4().hex, "state": "SENDING"}
        self.requests.append(req)
        try:
            req["ref"] = self.hospital.create(req["key"], user_id, dept, slot)
            req["state"] = "CONFIRMED"
        except Exception:
            req["state"] = "FAILED"  # 병원이 처리했을 수도 있는데 실패로 적는다
        return req["state"]
