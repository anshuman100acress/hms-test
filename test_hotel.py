import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from hotel import APIError, Client, Hotel
from policy import allocations, match, notice, response
from simulate import Simulation, booking, rehearse


class Policies(unittest.TestCase):
    def setUp(self):
        self.rooms = Simulation().rooms

    def choice(self, guest, rooms, future=()):
        return [
            r["room"] for _, r in allocations([guest], list(future), [self.rooms[n] for n in rooms])
        ]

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
