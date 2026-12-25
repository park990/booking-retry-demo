"""병원 쪽 연동의 모양과, 시험에 쓰는 가짜 병원 서버."""
from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass


class ConnectFailed(Exception):
    """요청이 병원에 닿지 않은 것이 확실한 실패(연결 거부 등)."""


class ResponseLost(Exception):
    """요청은 나갔지만 답을 받지 못했다. 병원이 처리했는지 알 수 없다."""


class Rejected(Exception):
    """병원이 분명하게 거절했다(자리 없음 등)."""


class Clock:
    """시험에서 시간을 손으로 넘기기 위한 시계."""

    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class Capabilities:
    """병원 연동이 무엇을 약속하는가. 복구 방법은 이것에 따라 달라진다."""

    # 같은 요청 번호는 한 번만 처리하고 처음 결과를 돌려준다고 병원이 보장한다.
    idempotent_create: bool = False
    # 그 보장이 유지되는 시간(초). None이면 기한이 없다.
    idempotency_ttl_s: float | None = None
    # 요청 번호로 예약을 조회할 수 있다.
    lookup: bool = False
    # 예약이 조회에 보이기까지 걸릴 수 있는 시간(초). 이 시간이 지나야 "없음"을 믿는다.
    lookup_settle_s: float = 0.0


class FakeHospital:
    """병원 서버 흉내. 다음 예약 요청이 어떻게 끝날지를 plan에 차례로 적어 둔다.

    ok          정상 처리하고 답을 준다
    drop_before 요청이 닿기 전에 연결이 실패한다(병원은 아무것도 모른다)
    drop_after  병원은 예약을 만들었지만 답이 오는 길에 끊긴다
    reject      병원이 분명하게 거절한다
    """

    def __init__(self, caps: Capabilities, clock: Clock, lookup_lag_s: float = 0.0):
        self.caps = caps
        self.clock = clock
        self.lookup_lag_s = lookup_lag_s
        self.plan: list[str] = []
        self.reservations: list[dict] = []
        self.create_calls = 0
        self._seq = itertools.count(1)
        self._lock = threading.RLock()
        self.during_create = None  # 시험용: 병원이 요청을 처리하는 사이에 끼워 넣을 일

    def create(self, request_key: str, patient: str, dept: str, slot: str) -> str:
        with self._lock:
            return self._create(request_key, patient, dept, slot)

    def _create(self, request_key: str, patient: str, dept: str, slot: str) -> str:
        mode = self.plan.pop(0) if self.plan else "ok"
        if mode == "drop_before":
            raise ConnectFailed("connection refused")
        self.create_calls += 1
        if self.during_create is not None:
            hook, self.during_create = self.during_create, None
            hook()
        if mode == "reject":
            raise Rejected("no slot")
        found = None
        if self.caps.idempotent_create:
            for r in self.reservations:
                fresh = (
                    self.caps.idempotency_ttl_s is None
                    or self.clock.now - r["created_at"] <= self.caps.idempotency_ttl_s
                )
                if r["request_key"] == request_key and fresh:
                    found = r
                    break
        if found is None:
            # 보장이 없는 병원은 같은 요청 번호가 와도 예약을 또 만든다.
            found = {
                "ref": f"H{next(self._seq):04d}",
                "request_key": request_key,
                "patient": patient,
                "dept": dept,
                "slot": slot,
                "created_at": self.clock.now,
            }
            self.reservations.append(found)
        if mode == "drop_after":
            raise ResponseLost("read timeout")
        return found["ref"]

    def lookup(self, request_key: str) -> str | None:
        if not self.caps.lookup:
            raise NotImplementedError("이 병원은 예약 조회를 지원하지 않는다")
        for r in self.reservations:
            if r["request_key"] == request_key and self.clock.now - r["created_at"] >= self.lookup_lag_s:
                return r["ref"]
        return None

    def count(self, patient: str, dept: str, slot: str) -> int:
        """병원에 실제로 생긴 예약 수. 시험이 마지막에 보는 값이다."""
        return sum(1 for r in self.reservations if (r["patient"], r["dept"], r["slot"]) == (patient, dept, slot))
