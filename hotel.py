"""Run after starting a day on the interview page. Python 3.10+, no dependencies."""

import argparse
import getpass
import json
import os
import time
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from policy import Plan, allocations, minutes, notice, response, suitable

BASE = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
STATE = Path("state.json")
WAIT_LIMIT = 30  # Hotel minutes after arrival


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never forward the Authorization header elsewhere.


class APIError(Exception):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(f"HTTP {code}: {detail}")


class Client:
    def __init__(self, key):
        self.key = key
        self.opener = build_opener(NoRedirect)
        self.next_call = 0

    def __call__(self, path, body=None):
        req = Request(
            BASE + "/" + path,
            headers={
                "Authorization": "Bearer " + self.key,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            data=json.dumps(body).encode() if body is not None else None,
        )
        time.sleep(max(0, self.next_call - time.monotonic()))
        self.next_call = time.monotonic() + 0.23
        try:
            with self.opener.open(req, timeout=6) as result:
                data = json.load(result)
        except HTTPError as exc:
            detail = exc.read(512).decode(errors="replace").replace(self.key, "[redacted]")
            if exc.code == 429:
                delay = exc.headers.get("Retry-After", "2")
                self.next_call = time.monotonic() + (float(delay) if delay.isdigit() else 2)
            raise APIError(exc.code, detail) from None
        if data.get("error") or data.get("success") is False or data.get("ok") is False:
            raise APIError(200, str(data.get("error", data.get("message", "rejected"))))
        return data


def finished(data):
    return (
        data.get("finished") is True
        or data.get("day_finished") is True
        or str(data.get("status", "")).lower() in ("finished", "completed", "ended", "done")
    )


def busy(room):
    return room.get("occupied_by") not in (None, "", False)


def next_report_path(data, page_index, count):
    """Follow pagination hints only on the fixed bookings endpoint."""
    meta = data.get("pagination")
    if not isinstance(meta, dict):
        meta = data
    for key in ("offset", "cursor", "after"):
        token = meta.get("next_" + key)
        if token not in (None, "", False):
            return "bookings?" + urlencode({key: token})
    token = meta.get("next_page", meta.get("next"))
    if isinstance(token, str) and ("?" in token or "=" in token):
        query = urlsplit(token).query if "?" in token else token
        params = {
            k: v
            for k, v in parse_qsl(query)
            if k in ("page", "offset", "limit", "after", "cursor", "page_size")
        }
        if params:
            return "bookings?" + urlencode(params)
    if token and not isinstance(token, bool):
        return "bookings?" + urlencode({"page": token})
    page = meta.get("page", page_index)
    if not str(page).isdigit():
        page = page_index
    last = meta.get("total_pages", meta.get("pages"))
    total = meta.get("total")
    if (
        meta.get("has_more")
        or token is True
        or (isinstance(last, int) and int(page) < last)
        or (isinstance(total, int) and count < total)
    ):
        if "offset" in meta:
            return "bookings?" + urlencode({"offset": count})
        return "bookings?" + urlencode({"page": int(page) + 1})
    return None


class Hotel:
    def __init__(self, api, log=print, *, manual=True):
        self.manual = manual
        self.api, self.log = api, log
        self.now, self.clock = 360, "06:00"
        self.cursor = 0
        self.bookings, self.changes, self.arrivals, self.departed = {}, {}, {}, set()
        self.dirty, self.cleaning, self.repairs, self.repairing = {}, {}, {}, {}
        self.messages, self.answered = {}, set()
        self.unlocated = {}
        self.last_wait_log = {}
        self.last_report, self.plan, self.alert = -100, Plan(), ""
        self.cooldown, self.last_override = {}, None
        self.progress = None

    def read(self, endpoint, body=None):
        try:
            data = self.api(endpoint, body)
        except APIError as exc:
            # Repeat a transient read once without discarding the rest of the cycle.
            # A write may have succeeded even if its response failed.
            if exc.code != 503 or body is not None:
                raise
            self.log(self.clock, "Retrying GET after HTTP 503", endpoint)
            time.sleep(0.5)
            data = self.api(endpoint)
        if "hotel_time" in data:
            self.clock = data["hotel_time"]
            self.now = minutes(self.clock) or self.now
        return data

    def post(self, path, body):
        if path == "assign":
            token = (path, (str(body["booking_id"]), int(body["room"])))
        else:
            token = (path, str(body.get("message_id", body.get("room"))))
        if self.cooldown.get(token, 0) > time.monotonic():
            return False
        try:
            self.read(path, body)
        except APIError as exc:
            if exc.code in (401, 403, 429) or exc.code >= 500:
                raise
            self.log(self.clock, "rejected", path, body, str(exc))
            self.cooldown[token] = time.monotonic() + 3
            return bool(path == "reply" and "already" in str(exc).lower())
        self.log(self.clock, path, body)
        return True

    def report(self):
        records = {}
        path = "bookings"
        seen = set()
        while path and path not in seen:
            try:
                data = self.read(path)
            except APIError as exc:
                if not seen or exc.code not in (400, 404, 422):
                    raise
                self.log(self.clock, "Booking page unavailable", exc.code)
                break
            seen.add(path)
            rows = data["bookings"]
            size = len(records)
            records.update((str(entry["booking_id"]), entry) for entry in rows)
            if len(records) == size:
                break
            path = next_report_path(data, len(seen), len(records))
        self.log(
            self.clock,
            "Booking report",
            {"pages": len(seen), "bookings": len(records), "fields": sorted(data.keys())},
        )
        for bid, entry in records.items():
            b = self.bookings.setdefault(bid, {})
            b.update(
                {
                    k: v
                    for k, v in entry.items()
                    if k not in ("room_type", "step_free") or v is not None
                }
            )
            b.update(self.changes.get(bid, {}))
            status = str(b.get("status", "")).lower()
            if status in ("arrived", "waiting", "waiting_for_room"):
                # The scheduled time may be hours before a late arrival.
                # Prefer the event time, otherwise use the first observation.
                self.arrivals.setdefault(bid, self.now)
            if status in ("cancelled", "canceled", "checked_out", "left", "no_show"):
                self.departed.add(bid)
        self.last_report = self.now

    def event(self, event):
        kind, d = event["type"], event["data"]
        when = minutes(event.get("occurred_at")) or self.now
        if kind in ("booking.created", "booking.changed"):
            d = d.get("booking", d)
            bid = str(d["booking_id"])
            patch = d.get("changes", d.get("changed", d))
            if "field" in d:
                patch = {d["field"]: d.get("new_value", d.get("value"))}
            if not isinstance(patch, dict):
                self.log(self.clock, "Check booking change", d)
                return
            patch = {
                k: v.get("new", v.get("to")) if isinstance(v, dict) else v
                for k, v in patch.items()
                if k not in ("status", "room")
            }
            # Partial changes must not replace known room requirements with nulls.
            patch = {
                k: v
                for k, v in patch.items()
                if k not in ("room_type", "step_free") or v is not None
            }
            self.changes.setdefault(bid, {}).update(patch)
            self.bookings.setdefault(bid, {"booking_id": d["booking_id"]}).update(patch)
        elif kind in ("booking.cancelled", "guest.checked_out"):
            self.departed.add(str(d["booking_id"]))
            if kind == "guest.checked_out":
                self.dirty[int(d["room"])] = when
        elif kind == "guest.arrived":
            bid = str(d["booking_id"])
            booking = self.bookings.setdefault(bid, {"booking_id": d["booking_id"]})
            for key in ("room_type", "step_free", "comment", "guest"):
                if d.get(key) is not None and booking.get(key) is None:
                    booking[key] = d[key]
            if self.arrivals.get(bid) != when and bid not in self.departed:
                self.arrivals[bid] = when
                self.log(self.clock, "Arrival event", bid, event.get("occurred_at"))
        elif kind == "message.received":
            mid = str(d["message_id"])
            if mid not in self.answered:
                self.messages[mid] = d
        elif kind == "cleaning.finished":
            self.cleaning.pop(int(d["room"]), None)
            self.dirty.pop(int(d["room"]), None)
        elif kind == "repair.finished":
            self.repairing.pop(int(d["room"]), None)
        elif kind == "notice":
            self.alert = d["text"]
            self.plan = notice(self.alert)
            self.last_override = None
            self.log(
                self.clock,
                "NOTICE",
                self.alert,
                self.plan,
                "Review override.json now" if self.plan.understood else "MANUAL ACTION REQUIRED",
            )
        else:
            self.log(self.clock, "Unknown event", event)

    def poll(self):
        while True:
            data = self.read("events?" + urlencode({"after": self.cursor}))
            events = data["events"]
            for event in events:
                self.event(event)
            nxt = data.get("next")
            if nxt is None and events:
                nxt = events[-1]["event_id"]
            if nxt is None or nxt == self.cursor:
                break
            self.cursor = nxt
            if len(events) < 50 and not data.get("has_more"):
                break

    def override(self):
        path = Path("override.json")
        try:
            content = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            content = ""
        except (OSError, UnicodeError) as exc:
            self.log(self.clock, "Cannot read manual override", str(exc))
            return
        if content == self.last_override:
            return
        self.last_override = content
        if not content:
            self.plan = notice(self.alert)
            return
        try:
            p = Plan(**json.loads(content))
            p.clear = {int(x) for x in p.clear}
            if not p.clear <= {100 * f + i for f in range(1, 5) for i in range(1, 6)}:
                raise ValueError("Unknown room")
            if type(p.reserve) is not int or not 0 <= p.reserve <= 20:
                raise ValueError("Invalid reserve count")
            if p.release_at is not None and (
                type(p.release_at) is not int or not 0 <= p.release_at <= 1440
            ):
                raise ValueError("Invalid release time")
            if p.floor not in (None, 1, 2, 3, 4) or p.kind not in (
                None,
                "single",
                "double",
                "family",
            ):
                raise ValueError("Check floor and kind")
            self.plan = p
            self.log(self.clock, "Manual plan", p)
        except (ValueError, TypeError) as exc:
            self.log(self.clock, "Invalid override, retaining previous plan", str(exc))

    def handle_messages(self, occupants):
        for mid, msg in sorted(
            self.messages.items(), key=lambda pair: "safety" not in response(pair[1])[0]["topics"]
        ):
            reply, fault = response(msg)
            bid = str(msg["booking_id"])
            if fault:
                number = (
                    msg.get("room") or occupants.get(bid) or self.bookings.get(bid, {}).get("room")
                )
                if number:
                    self.repairs.setdefault(int(number), self.now)
                else:
                    self.unlocated[bid] = self.now
                    self.log(self.clock, "Check repair location", bid, msg["text"])
            if self.post("reply", reply):
                self.answered.add(mid)
                del self.messages[mid]
        for bid in list(self.unlocated):
            if bid in occupants:
                self.repairs.setdefault(occupants[bid], self.unlocated.pop(bid))
        self.repairing = {n: t for n, t in self.repairing.items() if self.now - t < 46}
        for n in list(self.repairs):
            if n in self.repairing:
                del self.repairs[n]
            elif not self.repairing and self.post("repair", {"room": n}):
                self.repairing[n] = self.now
                del self.repairs[n]

    def log_wait(self, bid, free, holds):
        """Record blocked arrivals at most once per five hotel minutes."""
        if self.now - self.last_wait_log.get(bid, -100) < 5:
            return
        self.last_wait_log[bid] = self.now
        booking = self.bookings[bid]
        self.log(
            self.clock,
            "Waiting for room",
            bid,
            {
                "minutes": self.now - self.arrivals[bid],
                "room_type": booking.get("room_type"),
                "step_free": booking.get("step_free"),
                "compatible_free": [r["room"] for r in free if suitable(booking, r)],
                "held": sorted(holds),
                "cleaning": sorted(self.cleaning),
                "repairing": sorted(self.repairing),
            },
        )

    def work(self):
        self.poll()
        missing = any(
            (not self.bookings[k].get("room_type") or self.bookings[k].get("step_free") is None)
            and not self.bookings[k].get("room")
            for k in self.arrivals
            if k not in self.departed
        )
        if self.now // 60 != self.last_report // 60 or (
            missing and self.now - self.last_report >= 10
        ):
            self.report()
        if self.manual:
            self.override()
        rooms = self.read("rooms")["rooms"]
        occupants = {str(r["occupied_by"]): int(r["room"]) for r in rooms if busy(r)}
        for bid, b in self.bookings.items():
            if b.get("guest") in occupants:
                occupants.setdefault(bid, occupants[b["guest"]])
        self.handle_messages(occupants)

        if self.plan.release_at is not None and self.now >= self.plan.release_at:
            self.log(self.clock, "Notice hold ended", self.plan.release_at)
            self.plan = Plan()
            self.progress = None
        holds = self.plan.holds(rooms)
        if self.alert and (self.plan.clear or self.plan.reserve):
            ready = {
                int(r["room"])
                for r in rooms
                if not busy(r)
                and r["clean"]
                and not r.get("cleaner_inside")
                and int(r["room"]) in holds
            }
            progress = (
                sorted(ready),
                sorted(holds - ready),
                self.plan.reserve + len(self.plan.clear),
            )
            if progress != self.progress:
                self.log(
                    self.clock,
                    "Notice check",
                    {
                        "ready": progress[0],
                        "pending": progress[1],
                        "required": progress[2],
                        "deadline_minutes": self.plan.deadline,
                        "release_minutes": self.plan.release_at,
                    },
                )
                self.progress = progress
        free, dirty = [], []
        for r in rooms:
            n = int(r["room"])
            if r.get("cleaner_inside"):
                self.cleaning[n] = self.now
            elif r["clean"] or self.now - self.cleaning.get(n, -100) >= 32:
                self.cleaning.pop(n, None)
            if busy(r) or n in self.cleaning:
                continue
            if not r["clean"]:
                self.dirty.setdefault(n, self.now)
                dirty.append(n)
            elif n not in holds and n not in self.repairing and n not in self.repairs:
                free.append(r)
        dirty.sort(key=lambda n: (n not in holds, self.dirty[n], n))
        for n in dirty:
            if len(self.cleaning) >= 2:
                break
            if self.post("clean", {"room": n}):
                self.cleaning[n] = self.now

        waiting, future = [], []
        for bid, b in self.bookings.items():
            if bid in self.departed:
                continue
            arrived = bid in self.arrivals and bid not in occupants
            if arrived and self.now - self.arrivals[bid] >= WAIT_LIMIT:
                self.departed.add(bid)
                self.log(self.clock, "Arrival wait expired", bid)
                continue
            if not b.get("room_type") or b.get("step_free") is None:
                # Leave time for late details, then match against the strictest
                # possible requirements without changing the booking record.
                if not arrived or self.now - self.arrivals[bid] < 12:
                    if arrived:
                        self.log_wait(bid, free, holds)
                    continue
                b = b | {
                    "room_type": b.get("room_type") or "family",
                    "step_free": b.get("step_free") is not False,
                }
            if bid in occupants:
                if occupants[bid] in holds:
                    waiting.append(b)
            elif bid in self.arrivals:
                waiting.append(b)
            elif self.now <= (minutes(b.get("arrival_time")) or -1) <= self.now + 120:
                future.append(b)
        waiting.sort(key=lambda b: self.arrivals.get(str(b["booking_id"]), self.now))
        # Retry after a fresh snapshot. A rejection excludes only the failed
        # pairing so other guests and alternative rooms remain eligible.
        now = time.monotonic()
        self.cooldown = {k: end for k, end in self.cooldown.items() if end > now}
        blocked = {key for path, key in self.cooldown if path == "assign"}
        assigned = {}
        for i, r in allocations(waiting, future, free, blocked=blocked):
            b = waiting[i]
            bid = str(b["booking_id"])
            self.log(
                self.clock,
                "Room decision" if b is self.bookings[bid] else "Conservative room decision",
                bid,
                "from",
                occupants.get(bid),
                "to",
                r["room"],
                b["room_type"],
                "step_free",
                b.get("step_free"),
                b.get("comment"),
            )
            if self.post("assign", {"booking_id": b["booking_id"], "room": r["room"]}):
                if bid in occupants:
                    self.dirty[occupants[bid]] = self.now
                self.bookings[bid]["room"] = r["room"]
                assigned[bid] = r["room"]

        used = set(assigned.values())
        remaining = [r for r in free if r["room"] not in used]
        for b in waiting:
            bid = str(b["booking_id"])
            if bid not in occupants and bid not in assigned:
                self.log_wait(bid, remaining, holds)

    def save(self):
        # One local checkpoint per day. No authentication data is serialized.
        data = {
            k: v
            for k, v in vars(self).items()
            if k not in ("api", "log", "plan", "last_override", "cooldown")
        }
        temp = STATE.with_suffix(".json.tmp")
        temp.write_text(json.dumps(data, default=list))
        temp.replace(STATE)

    def restore(self):
        data = json.loads(STATE.read_text())
        for name in ("answered", "departed"):
            data[name] = set(data[name])
        for name in ("dirty", "cleaning", "repairs", "repairing"):
            data[name] = {int(k): v for k, v in data[name].items()}
        excluded = {"api", "log", "plan", "last_override", "cooldown"}
        for name in (vars(self).keys() & data.keys()) - excluded:
            setattr(self, name, data[name])
        self.plan = notice(self.alert)
        if self.alert:
            self.log("Restored notice", self.alert, self.plan)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume", action="store_true", help="Resume the same active day from state.json"
    )
    mode.add_argument("--status", action="store_true", help="Read status only")
    mode.add_argument(
        "--new", action="store_true", help="Replace previous checkpoint on first successful cycle"
    )
    args = parser.parse_args()
    if STATE.exists() and not (args.resume or args.status or args.new):
        parser.error("Checkpoint exists. Choose --resume for this day or --new for a new day.")
    if args.resume and not STATE.exists():
        parser.error("No state.json to resume")
    if not args.resume and not args.status and Path("override.json").exists():
        parser.error("Move the old override.json aside before starting another day")
    key = (os.getenv("HOTEL_API_KEY") or getpass.getpass("Hotel key (hidden): ")).strip()
    if not key:
        parser.error("A hotel key is required")
    api = Client(key)
    if hasattr(os, "umask"):
        os.umask(0o077)

    def log(*items):
        line = json.dumps(items, default=str).replace(key, "[redacted]")
        print(line, flush=True)
        with open(log_path, "a", encoding="utf-8") as out:
            out.write(line + "\n")

    log_path = time.strftime("hotel-%Y%m%d-%H%M%S.jsonl")
    hotel = Hotel(api, log)
    if args.resume:
        hotel.restore()
    last_status, failures = -1, 0
    while True:
        try:
            if time.monotonic() >= last_status:
                status = hotel.read("status")
                log("Status", status)
                if args.status or finished(status):
                    return
                last_status = time.monotonic() + 8
            hotel.work()
            hotel.save()
            failures = 0
            time.sleep(0.65)
        except (
            TimeoutError,
            APIError,
            URLError,
            ConnectionError,
            IncompleteRead,
            json.JSONDecodeError,
        ) as exc:
            log("API error", str(exc))
            if args.status or (isinstance(exc, APIError) and exc.code in (401, 403)):
                raise SystemExit(1)
            failures += 1
            time.sleep(min(8, 2 ** (failures - 1)))
            last_status = -1


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped. For the same day, restart with --resume.")
