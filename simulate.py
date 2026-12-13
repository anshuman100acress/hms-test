"""A small, independent, offline hotel API for rehearsing the runner."""

from collections import Counter
from copy import deepcopy
from urllib.parse import parse_qs, urlsplit

from hotel import Hotel, finished


def clock(t):
    return f"{t // 60:02}:{t % 60:02}"


def booking(bid, kind="single", arrival="06:30", **options):
    return {
        "booking_id": bid,
        "guest": f"Guest {bid}",
        "room_type": kind,
        "children": 0,
        "step_free": False,
        "nights": 1,
        "status": "booked",
        "room": None,
        "comment": "",
        "arrival_time": arrival,
    } | options


class Simulation:
    def __init__(self):
        self.now = 360
        self.rooms = {
            100 * f + i: {
                "room": 100 * f + i,
                "floor": f,
                "type": kind,
                "occupied_by": None,
                "clean": True,
                "cleaner_inside": False,
            }
            for f in range(1, 5)
            for i, kind in enumerate(("single", "single", "double", "double", "family"), 1)
        }
        self.bookings = {
            b["booking_id"]: b
            for b in [
                booking("A", "double", comment="Please give me room 304."),
                booking("B", "family", arrival="07:00", step_free=True),
                booking("C", "single", comment="I would love the top floor."),
                booking("D", "single", arrival="08:00"),
                booking("E", "single", arrival="09:00"),
            ]
        }
        for n in (101, 102, 202):
            self.rooms[n]["clean"] = False
        self.events, self.actions, self.jobs, self.replies = [], [], {}, {}
        self.report = list(deepcopy(self.bookings).values())
        self.notice_met = False

    def emit(self, kind, **data):
        self.events.append(
            {
                "event_id": len(self.events) + 1,
                "type": kind,
                "occurred_at": clock(self.now),
                "data": data,
            }
        )

    def tick(self):
        for (kind, n), due in list(self.jobs.items()):
            if self.now >= due:
                if kind == "clean":
                    self.rooms[n].update(clean=True, cleaner_inside=False)
                self.emit("cleaning.finished" if kind == "clean" else "repair.finished", room=n)
                del self.jobs[kind, n]
        if self.now % 60 == 0:
            self.report = list(deepcopy(self.bookings).values())
        if self.now == 375:
            self.bookings["D"]["room_type"] = "double"
            self.emit("booking.changed", booking_id="D", changes={"room_type": "double"})
            self.emit("booking.cancelled", booking_id="E")
            self.bookings["E"]["status"] = "cancelled"
        if self.now == 400:
            self.bookings["F"] = booking("F", arrival="06:45", comment="Room 301 please.")
            self.emit("booking.created", **self.bookings["F"])
        for bid, b in self.bookings.items():
            if b["arrival_time"] == clock(self.now) and b["status"] != "cancelled":
                self.emit("guest.arrived", booking_id=bid)
                b["status"] = "waiting"
        if self.now == 485:
            for mid, bid, text in [
                (1, "A", "The shower is broken, and I'd like my money back."),
                (2, "B", "The socket is sparking! Someone could get hurt."),
                (3, "C", "There's loud music next door. What time is breakfast?"),
            ]:
                self.emit("message.received", message_id=mid, booking_id=bid, text=text)
        if self.now == 600:
            b = self.bookings["C"]
            self.rooms[b["room"]].update(occupied_by=None, clean=False)
            self.emit("guest.checked_out", booking_id="C", room=b["room"])
            b.update(status="checked_out", room=None)
        if self.now == 800:
            assert self.rooms[304]["occupied_by"] == "A"
            assert self.rooms[301]["occupied_by"] == "F"
            self.emit("notice", text="Rooms 301 and 304 must be empty and clean by 15:00.")
        if self.now == 900:
            self.notice_met = all(
                self.rooms[n]["clean"] and not self.rooms[n]["occupied_by"] for n in (301, 304)
            )

    def __call__(self, path, body=None):
        result = {"hotel_time": clock(self.now)}
        if path == "status":
            result["finished"] = self.now >= 1320
        elif path == "rooms":
            result["rooms"] = list(self.rooms.values())
        elif path == "bookings":
            result["bookings"] = self.report
        elif path.startswith("events?"):
            start = int(parse_qs(urlsplit(path).query)["after"][0])
            result["events"] = self.events[start : start + 50]
            result["next"] = start + len(result["events"])
        elif path == "reply":
            assert body["message_id"] not in self.replies
            self.replies[body["message_id"]] = body
        else:
            n = body["room"]
            r = self.rooms[n]
            if path == "assign":
                b = self.bookings[body["booking_id"]]
                assert b["status"] in ("waiting", "staying")
                assert r["clean"] and not r["occupied_by"] and not r["cleaner_inside"]
                assert {"single": 1, "double": 3, "family": 5}[b["room_type"]] <= n % 10
                assert not b["step_free"] or n < 200
                if b["room"]:
                    assert b["room"] in (301, 304) and self.now >= 800
                    self.rooms[b["room"]].update(occupied_by=None, clean=False)
                r["occupied_by"] = body["booking_id"]
                b.update(room=n, status="staying")
            elif path == "clean":
                assert not r["occupied_by"] and not r["clean"] and not r["cleaner_inside"]
                assert sum(job == "clean" for job, _ in self.jobs) < 2
                r["cleaner_inside"] = True
                self.jobs[path, n] = self.now + 30
            elif path == "repair":
                assert not any(job == "repair" for job, _ in self.jobs)
                self.jobs[path, n] = self.now + 45
            else:
                raise AssertionError(path)
        if body:
            self.actions.append((self.now, path, body))
        return deepcopy(result)


def rehearse(log=print):
    sim = Simulation()
    runner = Hotel(sim, log, manual=False)
    while not finished(sim("status")):
        sim.tick()
        runner.work()
        sim.now += 5
    assert sim.notice_met and not sim.jobs and all(r["clean"] for r in sim.rooms.values())
    assert sim.bookings["B"]["room"] == 105
    assert sim.bookings["C"]["status"] == "checked_out"
    assert sim.bookings["E"]["room"] is None
    assert all(sim.bookings[b]["status"] == "staying" for b in "ABDF")
    assert [sim.replies[i]["escalate"] for i in (1, 2, 3)] == [True, True, False]
    assert {body["room"] for _, path, body in sim.actions if path == "repair"} == {105, 304}
    return sim


if __name__ == "__main__":
    result = rehearse()
    print("Offline day completed at 22:00. Notice deadline met.")
    print(dict(Counter(path for _, path, _ in result.actions)))
