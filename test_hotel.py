import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from hotel import APIError, Client, Hotel
from policy import allocations, match, minutes, notice, response
from simulate import Simulation, booking, rehearse

INSPECTION = (
    "A safety inspector is coming. Rooms 202 and 305 must be empty and clean at 16:42 "
    "and stay that way for one hour. Guests in those rooms need to be moved."
)


class Policies(unittest.TestCase):
    def setUp(self):
        self.rooms = Simulation().rooms

    def choice(self, guest, rooms, future=()):
        return [
            r["room"] for _, r in allocations([guest], list(future), [self.rooms[n] for n in rooms])
        ]

    def test_mixed_arrival_times(self):
        for value, expected in [
            ("6:45pm", 1125),
            ("7:30 PM", 1170),
            ("12:00am", 0),
            ("12:00pm", 720),
            ("18:00", 1080),
            ("13:05pm", None),
            ("25:10", None),
        ]:
            with self.subTest(value=value):
                self.assertEqual(minutes(value), expected)

    def test_capacity_and_access(self):
        self.assertEqual(self.choice(booking(1, "family", step_free=True), [101, 103, 205]), [])
        self.assertEqual(self.choice(booking(1, "double"), [101, 401, 405]), [405])

    def test_preserve_only_accessible_family_room(self):
        self.assertEqual(
            self.choice(
                booking(1, "family", comment="Floor 1 please"),
                [105, 305],
                [booking(2, "family", step_free=True)],
            ),
            [305],
        )
        self.assertEqual(self.choice(booking(1), [105], [booking(2, step_free=True)]), [105])

    def test_bigger_bed_and_booking_size(self):
        comment = "My sister is joining me now, so we need a bigger bed than I booked."
        self.assertEqual(self.choice(booking(1, comment=comment), [301, 303, 305]), [303])
        self.assertEqual(
            self.choice(
                booking(1, "double", comment="We need a larger room than the double I booked."),
                [303, 305],
            ),
            [305],
        )
        self.assertEqual(
            self.choice(booking(1, comment="I don't need a bigger bed."), [301, 303]), [301]
        )
        self.assertEqual(
            self.choice(booking(1, comment=comment, step_free=True), [101, 303]), [101]
        )
        self.assertEqual(self.choice(booking(1, comment=comment), [301]), [301])

    def test_joint_choice(self):
        result = allocations(
            [booking(1, comment="Room 105"), booking(2, "family", step_free=True)],
            [],
            [self.rooms[105], self.rooms[201]],
        )
        self.assertEqual([(i, r["room"]) for i, r in result], [(0, 201), (1, 105)])
        self.assertEqual(match([]), [])

    def test_comments(self):
        for comment, expected in [
            ("Avoid floor 2", 301),
            ("Room ending in 2 please", 202),
            ("Same floor as 303", 301),
            ("Nothing above floor 2", 202),
            ("No stairs please", 101),
            ("High floor", 301),
        ]:
            with self.subTest(comment=comment):
                self.assertEqual(
                    self.choice(booking(1, comment=comment), [202, 301, 101]), [expected]
                )

    def test_message_topics(self):
        cases = [
            ("The socket is sparking! Someone could get hurt.", {"safety", "room_problem"}, True),
            ("Can I get a refund for the noise?", {"noise", "refund"}, False),
            ("My flight is delayed. Can I still check in late?", {"late_arrival"}, False),
            ("Can we check in early?", {"early_checkin"}, False),
            ("I left my bag behind.", {"lost_property"}, False),
            ("Is there parking?", {"question"}, False),
            ("The heating isn't working", {"room_problem"}, True),
            ("Wi-Fi password? Also I lost my keys.", {"question", "lost_property"}, False),
            ("I can smell gas in my room", {"safety", "room_problem"}, True),
            ("The room is too hot", {"room_problem"}, False),
        ]
        for text, topics, repair in cases:
            with self.subTest(text=text):
                reply, fault = response({"message_id": 9, "text": text})
                self.assertEqual(set(reply["topics"]), topics)
                self.assertEqual(reply["escalate"], bool({"refund", "safety"} & topics))
                self.assertEqual(fault, repair)
                self.assertTrue(reply["text"])

    def test_count_notice_uses_vacant_rooms_first(self):
        plan = notice("On floor 3 we need two clean double rooms by 17:00")
        self.rooms[303]["occupied_by"] = "A"
        self.assertEqual(plan.holds(list(self.rooms.values())), {303, 304})
        plan.reserve = 1
        self.assertEqual(plan.holds(list(self.rooms.values())), {304})

    def test_inspection_duration(self):
        plan = notice(INSPECTION)
        self.assertEqual(plan.clear, {202, 305})
        self.assertEqual(plan.deadline, 16 * 60 + 42)
        self.assertEqual(plan.release_at, 17 * 60 + 42)
        self.assertEqual(
            notice(INSPECTION.replace("one hour", "45 minutes")).release_at, 17 * 60 + 27
        )
        self.assertIsNone(notice("Room 305 must be clean by 16:42.").release_at)
        self.assertIsNone(
            notice("Room 305 must be empty by 16:42. Someone will call for one hour.").release_at
        )

    def test_notices(self):
        self.assertEqual(notice("Clear the entire 3rd floor by 17:25").clear, set(range(301, 306)))
        plan = notice("Please have two clean double rooms ready on floor 2 by 18:05")
        self.assertEqual(plan.holds(list(self.rooms.values())), {203, 204})
        self.assertEqual(plan.deadline, 1085)
        self.assertFalse(notice("Don't move anyone from room 304.").understood)
        self.assertFalse(notice("The lift is broken. Contact reception.").understood)


class Runner(unittest.TestCase):
    def setUp(self):
        self.sim = Simulation()
        self.runner = Hotel(self.sim, lambda *args: None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Isolate checkpoints and manual controls from any live run.
        original = Path.cwd()
        import os

        os.chdir(tmp.name)
        self.addCleanup(os.chdir, original)

    def test_inspection_releases_only_after_full_hour_even_after_resume(self):
        self.sim.now = 16 * 60 + 42
        self.sim.rooms[202]["clean"] = True
        self.sim.emit("notice", text=INSPECTION)
        self.runner.work()
        self.runner.save()
        restored = Hotel(self.sim, lambda *args: None)
        restored.restore()
        for n in (105, 205, 405):
            self.sim.rooms[n]["occupied_by"] = "resident-" + str(n)
        self.sim.now = 17 * 60 + 41
        self.sim.bookings["F"] = booking("F", "family", status="waiting")
        self.sim.emit("booking.created", **self.sim.bookings["F"])
        self.sim.emit("guest.arrived", booking_id="F")
        restored.work()
        self.assertIsNone(self.sim.rooms[305]["occupied_by"])
        self.sim.now += 1
        restored.work()
        self.assertEqual(self.sim.rooms[305]["occupied_by"], "F")
        self.sim.now += 1
        restored.work()
        self.assertEqual(self.sim.rooms[305]["occupied_by"], "F")

    def test_retry_temporary_read_error_only(self):
        calls = []

        def flaky(path, body=None):
            calls.append(path)
            if len(calls) == 1 or body is not None:
                raise APIError(503, "Unavailable")
            return self.sim(path, body)

        self.runner.api = flaky
        with patch("hotel.time.sleep"):
            self.runner.poll()
            with self.assertRaises(APIError):
                self.runner.post("assign", {"booking_id": "D", "room": 301})
        self.assertEqual(calls, ["events?after=0", "events?after=0", "assign"])

    def test_full_day(self):
        sim = rehearse(lambda *args: None)
        self.assertEqual([t for t, path, _ in sim.actions if path == "repair"], [485, 530])
        self.assertEqual(
            [body["message_id"] for _, path, body in sim.actions if path == "reply"], [2, 1, 3]
        )

    def test_catch_up(self):
        for i in range(102):
            self.sim.emit("booking.created", **booking(i))
        self.sim.emit("booking.changed", booking_id=1, changes={"step_free": True})
        self.sim.emit("booking.cancelled", booking_id=1)
        self.runner.poll()
        self.assertEqual(self.runner.cursor, 104)
        self.assertEqual(len(self.runner.bookings), 102)
        self.assertIn("1", self.runner.departed)
        self.assertTrue(self.runner.bookings["1"]["step_free"])

    def test_booking_pages_recover_six_missing_arrivals(self):
        # Eight older bookings on page one, then more stays and six prebooked arrivals.
        residents = [booking(f"resident-{i}", status="in_house") for i in range(16)]
        guests = [
            booking(f"guest-{i}", kind, arrival, status="booked", step_free=(i == 0))
            for i, (arrival, kind) in enumerate(
                [
                    ("13:20", "double"),
                    ("14:08", "single"),
                    ("14:38", "family"),
                    ("16:25", "single"),
                    ("17:13", "double"),
                    ("20:12", "single"),
                ]
            )
        ]
        pages = [residents[:8], residents[8:], guests]

        def paged(path, body=None):
            if not path.startswith("bookings"):
                return self.sim(path, body)
            page = int(path.split("=")[1]) if "?" in path else 1
            return {
                "bookings": pages[page - 1],
                "next_page": page + 1 if page < 3 else None,
                "hotel_time": self.runner.clock,
            }

        self.runner.api = paged
        for b in guests:
            self.sim.now = minutes(b["arrival_time"])
            bid = b["booking_id"]
            self.sim.bookings[bid] = b | {"status": "waiting"}
            self.sim.emit("guest.arrived", booking_id=bid)
            self.runner.work()
            self.assertIsNotNone(self.sim.bookings[bid]["room"], bid)
        self.assertEqual(len(self.runner.bookings), 22)
        self.assertEqual(len({self.sim.bookings[b["booking_id"]]["room"] for b in guests}), 6)

    def test_duplicate_booking_page_does_not_loop(self):
        calls = []

        def repeated_page(path, body=None):
            calls.append(path)
            return {"bookings": self.sim.report, "next_page": len(calls) + 1}

        self.runner.api = repeated_page
        self.runner.report()
        self.assertEqual(calls, ["bookings", "bookings?page=2"])
        self.assertEqual(len(self.runner.bookings), len(self.sim.report))

    def test_report_with_page_count_and_stale_change(self):
        pages = {"bookings": [booking("X")], "bookings?page=2": [booking("B", "single")]}
        self.runner.api = lambda path, body=None: {"bookings": pages[path], "total_pages": 2}
        self.runner.event(
            {
                "type": "booking.changed",
                "data": {"booking_id": "B", "changes": {"room_type": "family"}},
            }
        )
        self.runner.report()
        self.assertEqual(self.runner.bookings["B"]["room_type"], "family")
        self.assertEqual(self.runner.bookings["B"]["guest"], "Guest B")

    def test_arrival_without_report_uses_available_event_fields(self):
        self.sim.report = []
        b = self.sim.bookings["B"]
        b["status"] = "waiting"
        self.sim.emit("guest.arrived", booking_id="B", room_type="family", step_free=True)
        self.runner.work()
        self.assertEqual(b["room"], 105)

    def test_null_change_cannot_erase_access_and_size(self):
        self.sim.bookings["B"]["status"] = "waiting"
        self.sim.emit(
            "booking.changed", booking_id="B", changes={"room_type": None, "step_free": None}
        )
        self.sim.emit("guest.arrived", booking_id="B")
        self.runner.work()
        self.assertEqual(self.sim.rooms[105]["occupied_by"], "B")

    def test_no_details_can_only_use_accessible_family_room(self):
        self.sim.report = []
        self.sim.bookings["B"]["status"] = "waiting"
        self.sim.emit("guest.arrived", booking_id="B")
        self.sim.rooms[105]["occupied_by"] = "resident"
        self.runner.work()
        self.assertIsNone(self.sim.bookings["B"]["room"])
        self.sim.now += 15
        self.sim.rooms[105]["occupied_by"] = None
        self.runner.work()
        self.assertEqual(self.sim.bookings["B"]["room"], 105)
        self.assertNotIn("room_type", self.runner.bookings["B"])

    def test_restart(self):
        self.sim.emit(
            "message.received", booking_id="A", message_id=77, text="Can I have a refund?"
        )
        self.runner.work()
        self.runner.save()
        other = Hotel(self.sim, lambda *args: None)
        other.restore()
        other.work()
        self.assertEqual(other.cursor, 1)
        self.assertEqual(len(self.sim.replies), 1)
        self.assertEqual(set(other.cleaning), {101, 102})

    def test_override(self):
        self.sim.emit("notice", text="Clear room 304 now.")
        Path("override.json").write_text('{"clear":[101,102]}')
        self.runner.work()
        self.assertEqual(self.runner.plan.clear, {101, 102})
        Path("override.json").write_text("{")
        self.runner.work()
        self.assertEqual(self.runner.plan.clear, {101, 102})
        Path("override.json").unlink()
        self.runner.work()
        self.assertEqual(self.runner.plan.clear, {304})

    def single_vacancy(self):
        for n, r in self.sim.rooms.items():
            if n != 301:
                r["occupied_by"] = f"resident-{n}"
        for bid in ("C", "D"):
            self.sim.bookings[bid]["status"] = "waiting"

    def test_expired_guest_cannot_starve_next_arrival(self):
        self.single_vacancy()
        self.sim.emit("guest.arrived", booking_id="C")
        self.sim.now += 30
        self.sim.emit("guest.arrived", booking_id="D")
        self.runner.work()
        self.assertEqual(self.sim.rooms[301]["occupied_by"], "D")
        self.assertIn("C", self.runner.departed)

    def test_booking_report_does_not_expire_a_late_arrival(self):
        self.single_vacancy()
        self.sim.now = 12 * 60
        self.sim.report = [self.sim.bookings["D"].copy()]
        self.runner.work()
        self.assertEqual(self.sim.rooms[301]["occupied_by"], "D")

    def test_rejection_does_not_block_room_for_another_guest(self):
        self.single_vacancy()
        self.sim.emit("guest.arrived", booking_id="C")
        self.sim.now += 1
        self.sim.emit("guest.arrived", booking_id="D")

        def reject_first(path, body=None):
            if path == "assign" and body["booking_id"] == "C":
                raise APIError(409, "Cannot assign this booking")
            return self.sim(path, body)

        self.runner.api = reject_first
        self.runner.work()
        self.runner.work()
        self.assertEqual(self.sim.rooms[301]["occupied_by"], "D")

    def test_retry_another_room_after_rejection(self):
        self.sim.bookings["C"]["status"] = "waiting"
        self.sim.emit("guest.arrived", booking_id="C")

        def reject_first(path, body=None):
            if path == "assign" and body["room"] == 401:
                raise APIError(409, "Unavailable")
            return self.sim(path, body)

        self.runner.api = reject_first
        self.runner.work()
        self.runner.work()
        self.assertEqual(self.sim.rooms[402]["occupied_by"], "C")

    def test_guest_can_still_check_in_after_29_minutes(self):
        self.single_vacancy()
        self.sim.emit("guest.arrived", booking_id="C")
        self.sim.now += 29
        self.runner.work()
        self.assertEqual(self.sim.rooms[301]["occupied_by"], "C")

    def test_waiting_for_accessible_room_is_logged(self):
        self.single_vacancy()
        self.sim.emit("guest.arrived", booking_id="B")
        logs = []
        self.runner.log = lambda *args: logs.append(args)
        self.runner.work()
        self.runner.work()
        waits = [line for line in logs if line[1] == "Waiting for room"]
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0][2], "B")
        self.assertEqual(waits[0][3]["compatible_free"], [])
        self.assertIsNone(self.sim.rooms[301]["occupied_by"])

    def test_no_cleaning_occupied(self):
        self.sim.rooms[101]["occupied_by"] = "someone"
        self.runner.work()
        self.assertEqual(set(self.runner.cleaning), {102, 202})

    def test_no_double_assign(self):
        self.sim.rooms[304].update(occupied_by="A")
        self.sim.emit("guest.arrived", booking_id="A")
        self.runner.work()
        self.assertFalse(any(path == "assign" for _, path, _ in self.sim.actions))


class Transport(unittest.TestCase):
    def test_bearer_json_and_rate_limit(self):
        client = Client("test-only")
        with (
            patch.object(
                client.opener,
                "open",
                side_effect=lambda *a, **kw: io.BytesIO(b'{"hotel_time":"08:00"}'),
            ) as send,
            patch("hotel.time.sleep") as sleep,
            patch("hotel.time.monotonic", return_value=10),
        ):
            client("rooms")
            client("clean", {"room": 102})
            req = send.call_args.args[0]
            self.assertEqual(req.get_header("Authorization"), "Bearer test-only")
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(json.loads(req.data), {"room": 102})
            self.assertGreater(sleep.call_args.args[0], 0.2)

    def test_retry_after(self):
        client = Client("test-only")
        error = HTTPError(
            "https://example.org", 429, "wait", {"Retry-After": "3"}, io.BytesIO(b"test-only")
        )
        with (
            patch.object(client.opener, "open", side_effect=error),
            patch("hotel.time.monotonic", return_value=1),
        ):
            with self.assertRaises(APIError) as failure:
                client("rooms")
            self.assertNotIn("test-only", str(failure.exception))
            self.assertEqual(client.next_call, 4)
