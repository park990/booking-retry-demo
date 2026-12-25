"""예약 요청의 상태를 지키는 서버 쪽 코드.

상태
  APPROVED   승인을 저장했고 아직 병원에 보내기 시작하지 않았다(보내지 않은 것이 확실하다)
  SENDING    보내기 시작했다고 먼저 적어 둔 상태
  UNKNOWN    결과를 모른다(응답이 끊겼거나, 보내는 중에 서버가 죽었다)
  CONFIRMED  병원의 답이나 조회, 병원이 보낸 확인, 운영자의 확인으로 예약이 확정됐다
  REJECTED   예약되지 않은 것이 확정됐다. 이때만 같은 시간의 새 승인을 받을 수 있다
  EXPIRED    예약 시각이 지나도록 확정하지 못했다
"""
from __future__ import annotations

import uuid

from hospital import Clock, ConnectFailed, Rejected, ResponseLost
from store import connect

USER_VIEW = {
    "OPEN": "승인 전",
    "APPROVED": "확인 중",
    "SENDING": "확인 중",
    "UNKNOWN": "확인 중",
    "CONFIRMED": "예약됨",
    "REJECTED": "안 됨",
    "EXPIRED": "확정하지 못함",
}
SLOT_COLS = "user_id=? AND hospital_id=? AND dept=? AND slot=?"


class SimulatedCrash(Exception):
    """시험에서 서버가 그 자리에서 죽은 것을 흉내 낸다."""


class BookingService:
    def __init__(self, db_path: str, hospital, clock: Clock, escalate_after_s: float = 600.0, crash_at: str | None = None):
        self.con = connect(db_path)
        self.hospital = hospital
        self.clock = clock
        self.escalate_after_s = escalate_after_s
        self.crash_at = crash_at  # before_claim | before_send | after_send

    def close(self) -> None:
        self.con.close()

    # ---------------------------------------------------------------- 화면이 부르는 것
    def open_approval(self, user_id: str, hospital_id: str, dept: str, slot: str, slot_at: float) -> str:
        """승인 화면을 띄울 때 부른다. 예약 내용이 같으면 몇 번을 불러도 같은 승인 번호가 돌아온다.

        앱이 승인 번호를 잃어버려도(다시 설치, 다른 기기) 서버가 내용으로 같은 승인을 다시 찾아 준다.
        """
        key = (user_id, hospital_id, dept, slot)
        con = self.con
        con.execute("BEGIN IMMEDIATE")
        try:
            row = con.execute(
                f"SELECT approval_id FROM bookings WHERE {SLOT_COLS} AND state NOT IN ('REJECTED','EXPIRED')", key
            ).fetchone()
            if row is None:
                row = con.execute(f"SELECT approval_id FROM approvals WHERE {SLOT_COLS} AND status='OPEN'", key).fetchone()
            if row is None:
                approval_id = uuid.uuid4().hex
                con.execute(
                    "INSERT INTO approvals(approval_id,user_id,hospital_id,dept,slot,slot_at,status,created_at)"
                    " VALUES(?,?,?,?,?,?,'OPEN',?)",
                    (approval_id, *key, slot_at, self.clock.now),
                )
            else:
                approval_id = row["approval_id"]
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        return approval_id

    def approve(self, approval_id: str) -> dict:
        """승인 버튼, 재시도, AI의 도구 호출이 모두 이 함수로 들어온다. 몇 번을 불러도 병원에는 한 번만 보낸다."""
        booking = self._ensure_booking(approval_id)
        if self.crash_at == "before_claim":
            raise SimulatedCrash("승인을 저장한 직후")
        if booking["state"] == "APPROVED":
            self._send(booking["id"])
        return self.status(approval_id)

    def status(self, approval_id: str) -> dict:
        b = self.con.execute("SELECT * FROM bookings WHERE approval_id=?", (approval_id,)).fetchone()
        if b is None:
            return {"state": "OPEN", "view": USER_VIEW["OPEN"], "hospital_ref": None, "can_rebook": False}
        return {
            "booking_id": b["id"],
            "state": b["state"],
            "view": USER_VIEW[b["state"]],  # 화면에는 예약됨, 확인 중, 안 됨만 보인다
            "hospital_ref": b["hospital_ref"],
            "can_rebook": b["state"] in ("REJECTED", "EXPIRED"),
        }

    def user_report(self, approval_id: str, booked: bool) -> None:
        """사용자가 병원에 물어본 결과를 알려 준다. 기록하고 운영자에게 올릴 뿐 상태는 바꾸지 않는다."""
        b = self._by_approval(approval_id)
        self.con.execute("UPDATE bookings SET user_report=? WHERE id=?", ("booked" if booked else "not_booked", b["id"]))
        self._event(b["id"], "user_report", "booked" if booked else "not_booked")
        self._task(b["id"], "verify_user_report")

    # ---------------------------------------------------------------- 병원과 운영자가 부르는 것
    def hospital_notice(self, ref: str, patient: str, hospital_id: str, dept: str, slot: str, request_key: str | None = None) -> bool:
        """병원이 보낸 예약 확인(콜백이나 확인 문자)을 요청에 잇는다. 예약자, 병원, 진료과, 시간이 모두 맞을 때만 받는다."""
        sql = f"SELECT * FROM bookings WHERE {SLOT_COLS}"
        args: list = [patient, hospital_id, dept, slot]
        if request_key:
            sql += " AND request_key=?"
            args.append(request_key)
        rows = self.con.execute(sql + " ORDER BY id", args).fetchall()
        if not rows:
            return False  # 다른 예약의 확인이다. 어느 요청에도 잇지 않는다
        if any(r["hospital_ref"] == ref for r in rows):
            return True  # 이미 반영한 확인
        pending = [r for r in rows if r["state"] in ("SENDING", "UNKNOWN")]
        if pending:
            b = pending[0]
            self._set(b["id"], "CONFIRMED", from_state=b["state"], hospital_ref=ref, event="confirmed_by_hospital_notice")
            self._close_tasks(b["id"])
            return True
        live = [r for r in rows if r["state"] == "CONFIRMED"]
        if live:
            # 이미 다른 예약 번호로 확정돼 있다. 병원에 예약이 둘일 수 있으니 사람이 하나를 취소해야 한다
            self._event(live[0]["id"], "late_confirmation_conflict", ref)
            self._task(live[0]["id"], "possible_double_booking")
            return True
        # 안 됨으로 닫았는데 병원의 확인이 왔다. 병원의 확인이 운영자의 판단보다 앞선다
        b = rows[-1]
        self._set(b["id"], "CONFIRMED", from_state=b["state"], hospital_ref=ref, event="late_confirmation_overrides")
        return True

    def operator_confirm(self, booking_id: int, booked: bool, evidence: str) -> None:
        """운영자가 병원에 확인한 결과로 확정한다. 근거를 함께 남긴다."""
        if not evidence.strip():
            raise ValueError("근거 없이 확정할 수 없다")
        new = "CONFIRMED" if booked else "REJECTED"
        if not self._set(booking_id, new, from_state="UNKNOWN", event="operator_confirm", detail=evidence):
            raise ValueError("결과를 모르는 요청만 운영자가 확정할 수 있다")
        self._close_tasks(booking_id)

    # ---------------------------------------------------------------- 서버가 스스로 도는 것
    def recover(self) -> None:
        """서버가 다시 뜰 때 한 번 돈다."""
        con, now = self.con, self.clock.now
        # 보내는 중에 죽은 요청은 나갔는지 알 수 없다. 보내기 직전에 죽었든 직후에 죽었든 DB에는 같은 모양으로 남는다.
        for r in con.execute("SELECT id FROM bookings WHERE state='SENDING'").fetchall():
            self._set(r["id"], "UNKNOWN", from_state="SENDING", unknown_since=now, event="recovered_as_unknown")
        # 승인만 저장되고 보내기 시작하지 않은 요청은 닿지 않은 것이 확실하므로 보낸다.
        for r in con.execute("SELECT id FROM bookings WHERE state='APPROVED'").fetchall():
            self._send(r["id"])
        for r in con.execute("SELECT id FROM bookings WHERE state='UNKNOWN'").fetchall():
            self.resolve(r["id"])

    def resolve(self, booking_id: int) -> str:
        """결과를 모르는 요청을 병원이 약속한 방법으로만 확인한다."""
        b = self._get(booking_id)
        if b["state"] != "UNKNOWN":
            return b["state"]
        caps, now = self.hospital.caps, self.clock.now
        if caps.lookup:
            ref = self.hospital.lookup(b["request_key"])
            if ref:
                self._set(booking_id, "CONFIRMED", from_state="UNKNOWN", hospital_ref=ref, event="confirmed_by_lookup")
                self._close_tasks(booking_id)
            elif now - b["last_sent_at"] >= caps.lookup_settle_s:
                # 반영될 시간이 지나도록 없으면 접수되지 않은 것으로 확정하고 같은 요청 번호로 다시 보낸다
                self._set(booking_id, "APPROVED", from_state="UNKNOWN", event="confirmed_absent")
                self._send(booking_id)
            # 조회에 아직 없다는 것만으로는 새로 보내지 않는다
        elif caps.idempotent_create and (
            caps.idempotency_ttl_s is None or now - b["first_sent_at"] <= caps.idempotency_ttl_s
        ):
            self._set(booking_id, "APPROVED", from_state="UNKNOWN", event="resend_with_same_key")
            self._send(booking_id)
        return self._get(booking_id)["state"]

    def sweep(self) -> None:
        """정해 둔 간격으로 돈다. 오래 확인 중인 요청은 운영자에게 올리고, 예약 시각이 지나면 닫는다."""
        now = self.clock.now
        for b in self.con.execute("SELECT * FROM bookings WHERE state='UNKNOWN'").fetchall():
            if self.resolve(b["id"]) != "UNKNOWN":
                continue
            if now >= b["slot_at"]:
                self._set(b["id"], "EXPIRED", from_state="UNKNOWN", event="notify_user_unconfirmed")
            elif now - b["unknown_since"] >= self.escalate_after_s:
                self._task(b["id"], "confirm_with_hospital")

    # ---------------------------------------------------------------- 안쪽
    def _ensure_booking(self, approval_id: str):
        con = self.con
        con.execute("BEGIN IMMEDIATE")
        try:
            b = con.execute("SELECT * FROM bookings WHERE approval_id=?", (approval_id,)).fetchone()
            if b is None:
                a = con.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
                if a is None:
                    raise KeyError("없는 승인 번호")
                con.execute(
                    "INSERT INTO bookings(approval_id,request_key,user_id,hospital_id,dept,slot,slot_at,state,updated_at)"
                    " VALUES(?,?,?,?,?,?,?,'APPROVED',?)",
                    (approval_id, uuid.uuid4().hex, a["user_id"], a["hospital_id"], a["dept"], a["slot"], a["slot_at"], self.clock.now),
                )
                con.execute("UPDATE approvals SET status='USED' WHERE approval_id=?", (approval_id,))
                b = con.execute("SELECT * FROM bookings WHERE approval_id=?", (approval_id,)).fetchone()
                con.execute("INSERT INTO events(booking_id,at,kind) VALUES(?,?,'approved')", (b["id"], self.clock.now))
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        return b

    def _send(self, booking_id: int) -> None:
        now = self.clock.now
        # 보낼 권리는 한 요청만 갖는다. 병원을 부르기 전에 "보내는 중"을 먼저 적는다.
        cur = self.con.execute(
            "UPDATE bookings SET state='SENDING', send_count=send_count+1,"
            " first_sent_at=COALESCE(first_sent_at,?), last_sent_at=?, updated_at=? WHERE id=? AND state='APPROVED'",
            (now, now, now, booking_id),
        )
        if cur.rowcount != 1:
            return  # 다른 요청이 이미 보내는 중이거나 끝났다
        b = self._get(booking_id)
        self._event(booking_id, "sending", f"{b['send_count']}번째")
        if self.crash_at == "before_send":
            raise SimulatedCrash("병원을 부르기 직전")
        try:
            ref = self.hospital.create(b["request_key"], b["user_id"], b["dept"], b["slot"])
        except ConnectFailed:
            # 닿지 않은 것이 확실하다. 다시 보낼 수 있는 상태로 되돌린다
            self._set(booking_id, "APPROVED", from_state="SENDING", event="not_sent")
            return
        except Rejected:
            self._set(booking_id, "REJECTED", from_state="SENDING", event="rejected_by_hospital")
            return
        except ResponseLost:
            # 실패로 적지 않는다. 병원이 처리했을 수 있다
            self._set(booking_id, "UNKNOWN", from_state="SENDING", unknown_since=self.clock.now, event="response_lost")
            return
        if self.crash_at == "after_send":
            raise SimulatedCrash("병원이 처리한 직후, 결과를 적기 전")
        self._set(booking_id, "CONFIRMED", from_state="SENDING", hospital_ref=ref, event="confirmed")

    def _set(self, booking_id: int, state: str, from_state: str, event: str, detail: str | None = None, **cols) -> bool:
        sets = ", ".join(["state=?", "updated_at=?"] + [f"{k}=?" for k in cols])
        cur = self.con.execute(
            f"UPDATE bookings SET {sets} WHERE id=? AND state=?",
            (state, self.clock.now, *cols.values(), booking_id, from_state),
        )
        if cur.rowcount == 1:
            self._event(booking_id, event, detail)
        return cur.rowcount == 1

    def _get(self, booking_id: int):
        return self.con.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()

    def _by_approval(self, approval_id: str):
        b = self.con.execute("SELECT * FROM bookings WHERE approval_id=?", (approval_id,)).fetchone()
        if b is None:
            raise KeyError("아직 승인하지 않은 요청")
        return b

    def _event(self, booking_id: int, kind: str, detail: str | None = None) -> None:
        self.con.execute("INSERT INTO events(booking_id,at,kind,detail) VALUES(?,?,?,?)", (booking_id, self.clock.now, kind, detail))

    def _task(self, booking_id: int, kind: str) -> None:
        self.con.execute(
            "INSERT OR IGNORE INTO operator_tasks(booking_id,kind,created_at) VALUES(?,?,?)", (booking_id, kind, self.clock.now)
        )

    def _close_tasks(self, booking_id: int) -> None:
        self.con.execute("UPDATE operator_tasks SET done=1 WHERE booking_id=?", (booking_id,))

    # 시험과 운영 화면이 읽는 것
    def tasks(self) -> list[tuple[int, str]]:
        return [(r["booking_id"], r["kind"]) for r in self.con.execute("SELECT * FROM operator_tasks WHERE done=0 ORDER BY id")]

    def events(self, booking_id: int) -> list[str]:
        return [r["kind"] for r in self.con.execute("SELECT kind FROM events WHERE booking_id=? ORDER BY id", (booking_id,))]
