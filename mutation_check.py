"""시험이 살아 있는지 본다. 코드를 한 곳씩 일부러 깨고, 시험이 실패하는지 확인한다.

실행: python3 mutation_check.py
깬 곳마다 실패한 시험의 번호를 적는다. 실패하는 시험이 하나도 없으면 그 시험들은 그 잘못을 못 잡는다는 뜻이다.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))

MUTATIONS = [
    (
        "응답이 끊기면 실패로 보고 다시 보낼 수 있게 둔다",
        "service.py",
        'self._set(booking_id, "UNKNOWN", from_state="SENDING", unknown_since=self.clock.now, event="response_lost")',
        'self._set(booking_id, "APPROVED", from_state="SENDING", event="response_lost")',
    ),
    (
        "보내는 중에 죽은 요청을 다시 뜰 때 그냥 다시 보낸다",
        "service.py",
        'self._set(r["id"], "UNKNOWN", from_state="SENDING", unknown_since=now, event="recovered_as_unknown")',
        'self._set(r["id"], "APPROVED", from_state="SENDING", event="recovered_as_unknown")',
    ),
    (
        "보낼 권리를 한 요청만 갖게 하는 조건을 뺀다",
        "service.py",
        " first_sent_at=COALESCE(first_sent_at,?), last_sent_at=?, updated_at=? WHERE id=? AND state='APPROVED'\",",
        " first_sent_at=COALESCE(first_sent_at,?), last_sent_at=?, updated_at=? WHERE id=?\",",
    ),
    (
        "조회에 없으면 기다리지 않고 바로 접수되지 않은 것으로 본다",
        "service.py",
        'elif now - b["last_sent_at"] >= caps.lookup_settle_s:',
        "elif True:",
    ),
    (
        "중복 방지 보장의 기한을 보지 않고 다시 보낸다",
        "service.py",
        'caps.idempotency_ttl_s is None or now - b["first_sent_at"] <= caps.idempotency_ttl_s',
        "True",
    ),
    (
        "사용자가 안 됐다고 알리면 바로 안 됨으로 닫는다",
        "service.py",
        '        self._task(b["id"], "verify_user_report")',
        '        self._task(b["id"], "verify_user_report")\n        if not booked:\n            self._set(b["id"], "REJECTED", from_state=b["state"], event="closed_by_user")',
    ),
    (
        "병원이 보낸 확인을 진료과와 시간을 보지 않고 잇는다",
        "service.py",
        'sql = f"SELECT * FROM bookings WHERE {SLOT_COLS}"\n        args: list = [patient, hospital_id, dept, slot]',
        'sql = "SELECT * FROM bookings WHERE user_id=? AND hospital_id=?"\n        args: list = [patient, hospital_id]',
    ),
    (
        "같은 시간에 살아 있는 요청은 하나뿐이라는 유니크 제약을 뺀다",
        "store.py",
        "CREATE UNIQUE INDEX IF NOT EXISTS one_live_booking",
        "CREATE INDEX IF NOT EXISTS one_live_booking",
    ),
    (
        "승인 하나에 요청 하나라는 유니크 제약을 뺀다",
        "store.py",
        "approval_id TEXT NOT NULL UNIQUE REFERENCES approvals(approval_id),",
        "approval_id TEXT NOT NULL REFERENCES approvals(approval_id),",
    ),
]


def run_tests(cwd):
    p = subprocess.run([sys.executable, "-m", "unittest"], cwd=cwd, capture_output=True, text=True)
    failed = sorted(set(re.findall(r"^(?:FAIL|ERROR): test_(\d+)", p.stderr, flags=re.M)))
    return p.returncode == 0, failed


def main():
    ok, _ = run_tests(HERE)
    print("깨지 않은 코드:", "모두 통과" if ok else "실패(먼저 이것부터 고친다)")
    if not ok:
        return 1
    dead = 0
    for title, rel, old, new in MUTATIONS:
        with tempfile.TemporaryDirectory() as tmp:
            work = os.path.join(tmp, "work")
            shutil.copytree(HERE, work, ignore=shutil.ignore_patterns("__pycache__", ".git"))
            path = os.path.join(work, rel)
            src = open(path, encoding="utf-8").read()
            if src.count(old) != 1:
                print(f"깰 곳을 찾지 못함: {title}")
                return 1
            open(path, "w", encoding="utf-8").write(src.replace(old, new))
            passed, failed = run_tests(work)
        if passed:
            dead += 1
            print(f"잡지 못함  | {title}")
        else:
            print(f"시험 {', '.join(failed)} 실패 | {title}")
    print("못 잡은 것:", dead)
    return 1 if dead else 0


if __name__ == "__main__":
    sys.exit(main())
