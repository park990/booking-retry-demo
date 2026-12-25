"""응답이 끊긴 예약을 다시 시도해도 병원에 예약이 한 건만 남는지 본다.

시험마다 마지막에 보는 값은 가짜 병원에 실제로 생긴 예약 수다.
실행: python3 -m unittest -v
"""
import os
import sqlite3
import tempfile
import threading
import unittest

from hospital import Capabilities, Clock, FakeHospital
from naive import NaiveService
from service import BookingService, SimulatedCrash

USER, HOSP, DEPT, SLOT = "user-1", "hospital-1", "내과", "2027-01-05 10:00"
HOUR = 3600.0


class Base(unittest.TestCase):
    def setUp(self):
        self.fresh()

    def fresh(self):
        """빈 DB와 새 시계로 다시 시작한다."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = os.path.join(tmp.name, "booking.db")
        self.clock = Clock()
        self.slot_at = self.clock.now + 72 * HOUR

    def world(self, lookup_lag_s=0.0, **caps):
        self.hospital = FakeHospital(Capabilities(**caps), self.clock, lookup_lag_s=lookup_lag_s)
        return self.server()

    def server(self, crash_at=None):
        """같은 DB로 서버를 새로 띄운다(서버 재시작)."""
        svc = BookingService(self.db, self.hospital, self.clock, crash_at=crash_at)
        self.addCleanup(svc.close)
        return svc

    def open(self, svc, dept=DEPT, slot=SLOT):
        return svc.open_approval(USER, HOSP, dept, slot, self.slot_at)

    def booked(self, dept=DEPT, slot=SLOT):
        return self.hospital.count(USER, dept, slot)


class 정상과_단순한_구현(Base):
    def test_01_정상이면_예약됨(self):
        svc = self.world()
        st = svc.approve(self.open(svc))
        self.assertEqual((st["view"], self.booked()), ("예약됨", 1))

    def test_02_단순한_구현은_응답이_끊기면_두_번_예약한다(self):
        """견줄 기준. 답이 없으면 실패로 적고 다시 누르면 새로 보내는 구현."""
        self.world()
        naive = NaiveService(self.hospital)
        self.hospital.plan = ["drop_after"]
        self.assertEqual(naive.book(USER, DEPT, SLOT), "FAILED")
        self.assertEqual(naive.book(USER, DEPT, SLOT), "CONFIRMED")
        self.assertEqual(self.booked(), 2)  # 이중 예약


    def test_03_요청_번호를_붙여도_보장이_없는_병원은_예약을_또_만든다(self):
        """그래서 보장이 없는 병원에는 같은 번호로도 다시 보내지 않는다."""
        self.world()
        self.hospital.plan = ["drop_after"]
        try:
            self.hospital.create("key-1", USER, DEPT, SLOT)
        except Exception:
            pass
        self.hospital.create("key-1", USER, DEPT, SLOT)
        self.assertEqual(self.booked(), 2)


class 응답이_끊겼을_때(Base):
    def test_04_병원은_처리했고_조회도_못_하는_경우_몇_번을_다시_눌러도_한_건(self):
        svc = self.world()  # 조회도 중복 방지 보장도 없는 병원
        self.hospital.plan = ["drop_after"]
        a = self.open(svc)
        self.assertEqual(svc.approve(a)["view"], "확인 중")
        for _ in range(5):  # 같은 화면에서 다시 누름
            self.assertEqual(svc.approve(a)["view"], "확인 중")
        again = self.server()  # 앱을 다시 열고 서버도 다시 떴다. 앱은 승인 번호를 잃었다
        a2 = self.open(again)
        self.assertEqual(a2, a)  # 예약 내용으로 같은 승인을 다시 찾는다
        self.assertEqual(again.approve(a2)["view"], "확인 중")
        self.assertEqual((self.hospital.create_calls, self.booked()), (1, 1))

    def test_05_요청이_닿지_않은_것이_확실하면_다시_보내도_된다(self):
        svc = self.world()
        self.hospital.plan = ["drop_before"]
        a = self.open(svc)
        self.assertEqual(svc.status(a)["state"], "OPEN")
        self.assertEqual(svc.approve(a)["state"], "APPROVED")  # 연결 실패: 보내지 않은 상태로 되돌아옴
        self.assertEqual(svc.approve(a)["view"], "예약됨")
        self.assertEqual(self.booked(), 1)

    def test_06_병원이_거절하면_안_됨이고_새_승인을_받을_수_있다(self):
        svc = self.world()
        self.hospital.plan = ["reject"]
        a = self.open(svc)
        st = svc.approve(a)
        self.assertEqual((st["view"], st["can_rebook"], self.booked()), ("안 됨", True, 0))
        self.assertNotEqual(self.open(svc), a)

    def test_07_우리는_성공으로_적었는데_앱만_답을_못_받은_경우(self):
        svc = self.world()
        a = self.open(svc)
        svc.approve(a)  # 앱은 이 답을 받지 못했다고 치자
        st = svc.approve(self.open(svc))
        self.assertEqual((st["view"], self.hospital.create_calls, self.booked()), ("예약됨", 1, 1))


class 서버가_중간에_죽었을_때(Base):
    def test_08_승인만_저장하고_죽으면_다시_떠서_보낸다(self):
        svc = self.world()
        a = self.open(svc)
        with self.assertRaises(SimulatedCrash):
            self.server(crash_at="before_claim").approve(a)
        again = self.server()
        again.recover()
        self.assertEqual((again.status(a)["view"], self.booked()), ("예약됨", 1))  # 누락 없음

    def test_09_병원을_부르기_직전에_죽은_경우와_직후에_죽은_경우는_같은_모양으로_남는다(self):
        states = []
        for crash_at, expect_booked in (("before_send", 0), ("after_send", 1)):
            with self.subTest(crash_at=crash_at):
                self.fresh()
                svc = self.world()
                a = self.open(svc)
                with self.assertRaises(SimulatedCrash):
                    self.server(crash_at=crash_at).approve(a)
                self.assertEqual(self.booked(), expect_booked)  # 실제로는 다르다
                again = self.server()
                again.recover()
                states.append(again.status(a)["state"])
                # 구별할 수 없으므로 자동으로는 다시 보내지 않는다
                self.assertEqual((self.hospital.create_calls, self.booked()), (expect_booked, expect_booked))
        self.assertEqual(states, ["UNKNOWN", "UNKNOWN"])

    def test_10_보장이_없는_병원에서는_사람이_확인해야_끝난다(self):
        svc = self.world()
        a = self.open(svc)
        with self.assertRaises(SimulatedCrash):
            self.server(crash_at="before_send").approve(a)  # 실제로는 병원에 닿지 않았다
        again = self.server()
        again.recover()
        self.clock.advance(601)
        again.sweep()
        bid = again.status(a)["booking_id"]
        self.assertIn((bid, "confirm_with_hospital"), again.tasks())
        again.operator_confirm(bid, booked=False, evidence="병원 접수 창구와 통화, 예약 없음")
        self.assertEqual(again.status(a)["view"], "안 됨")
        a2 = self.open(again)  # 안 됨이 확정된 뒤에만 새 승인이 열린다
        self.assertNotEqual(a2, a)
        self.assertEqual((again.approve(a2)["view"], self.booked()), ("예약됨", 1))

    def test_11_같은_요청_번호를_한_번만_처리한다고_보장하는_병원이면_자동으로_다시_보낸다(self):
        for crash_at in ("before_send", "after_send"):
            with self.subTest(crash_at=crash_at):
                self.fresh()
                svc = self.world(idempotent_create=True)
                a = self.open(svc)
                with self.assertRaises(SimulatedCrash):
                    self.server(crash_at=crash_at).approve(a)
                again = self.server()
                again.recover()
                self.assertEqual((again.status(a)["view"], self.booked()), ("예약됨", 1))

    def test_12_그_보장의_기한이_지났으면_다시_보내지_않는다(self):
        svc = self.world(idempotent_create=True, idempotency_ttl_s=HOUR)
        a = self.open(svc)
        with self.assertRaises(SimulatedCrash):
            self.server(crash_at="after_send").approve(a)
        self.clock.advance(2 * HOUR)
        again = self.server()
        again.recover()
        self.assertEqual((again.status(a)["view"], self.hospital.create_calls, self.booked()), ("확인 중", 1, 1))


class 조회를_지원하는_병원(Base):
    def test_13_조회로_예약을_확인한다(self):
        svc = self.world(lookup=True)
        self.hospital.plan = ["drop_after"]
        a = self.open(svc)
        self.assertEqual(svc.approve(a)["view"], "확인 중")
        svc.sweep()
        self.assertEqual((svc.status(a)["view"], self.hospital.create_calls, self.booked()), ("예약됨", 1, 1))

    def test_14_조회에_아직_없다는_것만으로는_새로_보내지_않는다(self):
        svc = self.world(lookup=True, lookup_settle_s=300, lookup_lag_s=120)  # 병원 조회에 2분 늦게 보인다
        self.hospital.plan = ["drop_after"]
        a = self.open(svc)
        svc.approve(a)
        self.clock.advance(30)
        svc.sweep()  # 조회 결과 없음
        self.assertEqual((svc.status(a)["view"], self.hospital.create_calls), ("확인 중", 1))
        self.clock.advance(120)
        svc.sweep()
        self.assertEqual((svc.status(a)["view"], self.hospital.create_calls, self.booked()), ("예약됨", 1, 1))

    def test_15_반영될_시간이_지나도록_없으면_접수되지_않은_것으로_보고_다시_보낸다(self):
        svc = self.world(lookup=True, lookup_settle_s=300)
        a = self.open(svc)
        with self.assertRaises(SimulatedCrash):
            self.server(crash_at="before_send").approve(a)  # 병원에 닿지 않았다
        again = self.server()
        again.recover()
        self.assertEqual((again.status(a)["view"], self.booked()), ("확인 중", 0))
        self.clock.advance(301)
        again.sweep()
        self.assertEqual((again.status(a)["view"], self.booked()), ("예약됨", 1))  # 누락 없음


class 같은_승인이_여러_번_들어올_때(Base):
    def test_16_동시에_스무_번_들어와도_병원에는_한_번만_보낸다(self):
        svc = self.world()
        a = self.open(svc)
        gate = threading.Barrier(20)
        errors = []

        def worker():
            s = BookingService(self.db, self.hospital, self.clock)  # 요청마다 따로 연결
            try:
                gate.wait()
                s.approve(a)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
            finally:
                s.close()

        threads = [threading.Thread(target=worker) for _ in range(20)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual((self.hospital.create_calls, self.booked()), (1, 1))

    def test_27_둘_다_보내기_전으로_읽었어도_한_곳만_보낸다(self):
        """16번의 경합을 순서를 고정해 재현한다. 두 요청이 모두 보내기 전 상태를 읽은 뒤에 보내려 한다."""
        svc = self.world()
        a = self.open(svc)
        other = self.server()
        b = svc._ensure_booking(a)
        self.hospital.during_create = lambda: other._send(b["id"])  # 첫 요청이 병원의 답을 기다리는 사이
        svc._send(b["id"])
        self.assertEqual((svc.status(a)["view"], self.hospital.create_calls, self.booked()), ("예약됨", 1, 1))

    def test_17_두_기기에서_승인_화면을_따로_열어도_승인은_하나다(self):
        svc = self.world()
        phone, tablet = self.server(), self.server()
        a1, a2 = self.open(phone), self.open(tablet)
        self.assertEqual(a1, a2)
        phone.approve(a1)
        tablet.approve(a2)
        self.assertEqual((self.hospital.create_calls, self.booked()), (1, 1))

    def test_18_AI가_예약_도구를_세_번_불러도_한_번만_실행된다(self):
        svc = self.world()
        self.hospital.plan = ["drop_after"]
        a = self.open(svc)  # 승인 번호는 서버가 승인 화면에서 내준다. 모델이 만들지 않는다
        views = [svc.approve(a)["view"] for _ in range(3)]  # 모델이 답을 못 받고 도구를 다시 부름
        self.assertEqual((views, self.hospital.create_calls, self.booked()), (["확인 중"] * 3, 1, 1))

    def test_19_진료과가_다르면_다른_요청이다(self):
        svc = self.world()
        svc.approve(self.open(svc, dept="내과"))
        svc.approve(self.open(svc, dept="안과"))
        self.assertEqual((self.booked("내과"), self.booked("안과")), (1, 1))


class 코드의_확인을_건너뛰어도(Base):
    def test_26_DB_제약이_두_번째_요청을_막는다(self):
        """승인 화면의 확인에 구멍이 생겨도 같은 시간의 요청이 둘이 되지 않는다."""
        svc = self.world()
        self.hospital.plan = ["drop_after"]
        a = self.open(svc)
        svc.approve(a)  # 확인 중인 요청이 하나 있다
        b = svc.con.execute("SELECT * FROM bookings").fetchone()
        with self.assertRaises(sqlite3.IntegrityError):  # 같은 승인으로 요청을 한 줄 더
            svc.con.execute(
                "INSERT INTO bookings(approval_id,request_key,user_id,hospital_id,dept,slot,slot_at,state,updated_at)"
                " VALUES(?,?,?,?,?,?,?,'REJECTED',?)",
                (a, "another-key", USER, HOSP, DEPT, SLOT, self.slot_at, self.clock.now),
            )
        # 확인을 거치지 않고 만든 두 번째 승인
        svc.con.execute(
            "INSERT INTO approvals(approval_id,user_id,hospital_id,dept,slot,slot_at,status,created_at)"
            " VALUES('bypass',?,?,?,?,?,'OPEN',?)",
            (USER, HOSP, DEPT, SLOT, self.slot_at, self.clock.now),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            svc.approve("bypass")
        self.assertEqual((b["state"], self.hospital.create_calls, self.booked()), ("UNKNOWN", 1, 1))


class 사람이_끼는_확인(Base):
    def unknown(self):
        svc = self.world()
        self.hospital.plan = ["drop_after"]
        a = self.open(svc)
        svc.approve(a)
        return svc, a, svc.status(a)["booking_id"]

    def test_20_사용자가_안_됐다고_알려도_그것만으로는_새_예약을_열지_않는다(self):
        svc, a, bid = self.unknown()
        svc.user_report(a, booked=False)  # 사용자가 잘못 알았을 수 있다
        self.assertEqual(svc.status(a)["view"], "확인 중")
        self.assertEqual(self.open(svc), a)  # 같은 시간의 새 승인이 생기지 않는다
        self.assertIn((bid, "verify_user_report"), svc.tasks())
        self.assertEqual((self.hospital.create_calls, self.booked()), (1, 1))

    def test_21_운영자는_근거를_남겨야_확정할_수_있다(self):
        svc, a, bid = self.unknown()
        with self.assertRaises(ValueError):
            svc.operator_confirm(bid, booked=True, evidence=" ")
        svc.operator_confirm(bid, booked=True, evidence="병원 예약 담당자와 통화, 1월 5일 10시 내과 확인")
        self.assertEqual((svc.status(a)["view"], svc.tasks()), ("예약됨", []))
        self.assertIn("operator_confirm", svc.events(bid))

    def test_22_병원이_보낸_확인은_내용이_다_맞을_때만_잇는다(self):
        svc, a, bid = self.unknown()
        self.assertFalse(svc.hospital_notice("H9999", USER, HOSP, "안과", SLOT))  # 다른 진료과의 확인
        self.assertFalse(svc.hospital_notice("H9999", USER, HOSP, DEPT, "2027-01-06 10:00"))  # 다른 날의 확인
        self.assertEqual(svc.status(a)["view"], "확인 중")
        self.assertTrue(svc.hospital_notice("H0001", USER, HOSP, DEPT, SLOT))
        st = svc.status(a)
        self.assertEqual((st["view"], st["hospital_ref"], self.booked()), ("예약됨", "H0001", 1))

    def test_23_안_됨으로_닫고_새로_예약한_뒤에_처음_예약의_확인이_오면_묻히지_않는다(self):
        svc, a, bid = self.unknown()  # 병원에는 처음 예약 H0001이 있다
        svc.operator_confirm(bid, booked=False, evidence="전화로 확인했으나 담당자가 잘못 안내함")
        a2 = self.open(svc)
        svc.approve(a2)  # 새 예약 H0002
        self.assertEqual(self.booked(), 2)  # 사람의 잘못된 확인으로 생긴 이중 예약
        self.assertTrue(svc.hospital_notice("H0001", USER, HOSP, DEPT, SLOT))
        bid2 = svc.status(a2)["booking_id"]
        self.assertIn((bid2, "possible_double_booking"), svc.tasks())  # 하나를 취소하라고 운영자에게 올린다

    def test_24_안_됨으로_닫았는데_병원의_확인이_오면_병원의_확인을_따른다(self):
        svc, a, bid = self.unknown()
        svc.operator_confirm(bid, booked=False, evidence="전화 확인")
        self.assertTrue(svc.hospital_notice("H0001", USER, HOSP, DEPT, SLOT))
        self.assertEqual((svc.status(a)["view"], self.booked()), ("예약됨", 1))
        self.assertEqual(self.open(svc), a)  # 새 승인을 열지 않는다

    def test_25_예약_시각이_지나도록_확정하지_못하면_닫고_사용자에게_알린다(self):
        svc, a, bid = self.unknown()
        self.clock.advance(73 * HOUR)
        svc.sweep()
        self.assertEqual(svc.status(a)["view"], "확정하지 못함")
        self.assertIn("notify_user_unconfirmed", svc.events(bid))
        self.assertEqual((self.hospital.create_calls, self.booked()), (1, 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
