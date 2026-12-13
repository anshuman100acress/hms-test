"""Deterministic hotel policies. All times here are hotel minutes."""

import re
from dataclasses import dataclass, field

SIZE = {"single": 1, "double": 2, "family": 3}
FLOORS = {
    "ground": 1,
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "top": 4,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
}
NUM = r"(?:[1-4](?:st|nd|rd|th)?|ground|first|second|third|fourth|top|one|two|three|four)"


def minutes(value):
    match = re.search(r"(?<!\d)(\d{1,2}):([0-5]\d)(?!\d)\s*([ap]m)?", str(value), re.IGNORECASE)
    if not match:
        return None
    hour = int(match[1])
    if match[3]:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match[3].lower() == "pm" else 0)
    return hour * 60 + int(match[2]) if hour < 24 else None


def normalize(text):
    return re.sub(r"\s+", " ", (text or "").lower().replace("’", "'").replace("-", " "))


def floors(text):
    found = re.findall(rf"\b({NUM}) floor\b|\bfloor\s*({NUM})\b", text)
    words = [a or b for a, b in found]
    return {int(w[0]) if w[0].isdigit() else FLOORS[w] for w in words}


def room_numbers(text):
    return {int(x) for x in re.findall(r"\b[1-4]0[1-5]\b", text)}


def preference(booking, room):
    """Lower is better. Hard capacity and accessibility are checked separately."""
    text = normalize(booking.get("comment"))
    if not text:
        return 0
    floor = int(room["floor"])
    number = int(room["room"])
    size = SIZE[room["type"]]
    penalty = 0
    for part in re.split(r"[.;,]|\bbut\b", text):
        avoid = bool(
            re.search(
                r"\b(avoid|nothing|not|no|except|never|away from|anything but|don't want|can't stay on)\b",
                part,
            )
        )
        levels = floors(part)
        limit = re.search(
            r"(?:above|below|higher than|lower than) (?:the )?(?:floor )?(" + NUM + r")\b", part
        )
        if limit:
            word = limit[1]
            base = int(word[0]) if word[0].isdigit() else FLOORS[word]
            levels = set(range(base + 1, 5) if re.search("above|higher", part) else range(1, base))
        if "same floor" in part and room_numbers(part):
            levels = {n // 100 for n in room_numbers(part)}

        if levels and ((floor in levels) == avoid):
            penalty += 200
        numbers = room_numbers(part)
        if numbers and "same floor" not in part and ((number in numbers) == avoid):
            penalty += 200
        ending = re.search(r"end(?:s|ing)? (?:in |with )?([1-5])", part)
        if ending and ((number % 10 == int(ending[1])) == avoid):
            penalty += 200
        if re.search(r"higher|high floor|upper|up high|as high|upstairs|above the ground", part):
            penalty += (floor - 1 if avoid else 4 - floor) * 40
        if re.search(r"lower|low floor|downstairs|as low|near (?:the )?(?:lobby|reception)", part):
            penalty += (4 - floor if avoid else floor - 1) * 40
        if re.search(
            r"step free|wheelchair|no stairs|avoid stairs|can't .*stairs|cannot .*stairs|mobility",
            part,
        ):
            penalty += 300 * (floor != 1)
        if re.search(r"no (?:room )?preference|any room|any floor", part):
            continue
        # A comparison may mention the old room type, not the requested one.
        if re.search(r"\b(?:bigger|larger|wider|more spacious) (?:bed|room)\b", part):
            if not re.search(r"\b(?:no|not|don't|do not|won't|without)\b", part):
                target = min(SIZE["family"], SIZE.get(booking.get("room_type"), 1) + 1)
                penalty += 180 * (size < target)
            continue
        for kind, rank in SIZE.items():
            if re.search(rf"\b{kind}\b", part):
                penalty += 180 * ((size == rank) == avoid)
        if re.search(r"extra (?:bed|space)|two beds|twin beds", part):
            penalty += 180 * (size < 2)
    return penalty


def suitable(booking, room):
    return SIZE.get(room["type"], 0) >= SIZE.get(booking.get("room_type"), 99) and (
        not booking.get("step_free") or int(room["floor"]) == 1
    )


def match(costs):
    """Rectangular Hungarian algorithm. One column per room plus wait options."""
    if not costs:
        return []
    n, m = len(costs), len(costs[0])
    u, v, owner, prev = [0] * (n + 1), [0] * (m + 1), [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        owner[0] = i
        j = 0
        dist, used = [float("inf")] * (m + 1), set()
        while owner[j]:
            used.add(j)
            row = owner[j]
            delta = float("inf")
            for k in range(1, m + 1):
                if k in used:
                    continue
                value = costs[row - 1][k - 1] - u[row] - v[k]
                if value < dist[k]:
                    dist[k], prev[k] = value, j
                if dist[k] < delta:
                    delta, nxt = dist[k], k
            for k in range(m + 1):
                if k in used:
                    u[owner[k]] += delta
                    v[k] -= delta
                else:
                    dist[k] -= delta
            j = nxt
        while j:
            owner[j] = owner[prev[j]]
            j = prev[j]
    return [(owner[k] - 1, k - 1) for k in range(1, m + 1) if owner[k]]


def allocations(waiting, future, rooms, *, blocked=frozenset()):
    """Include future demand in planning, but only assign guests who need rooms now."""
    people = waiting + future
    costs = []
    for i, b in enumerate(people):
        row = []
        for r in rooms:
            if not suitable(b, r) or (str(b["booking_id"]), int(r["room"])) in blocked:
                row.append(10**9)
                continue
            upgrade = SIZE[r["type"]] - SIZE[b["room_type"]]
            scarce = int(r["floor"]) == 1 and not b.get("step_free")
            row.append(preference(b, r) + 12 * upgrade + 5 * scarce)
        # A current arrival outweighs all forecasts. Within a group prefer earlier arrivals.
        wait = 1_000_000 - 1000 * i if i < len(waiting) else 5000
        costs.append(row + [wait] * len(people))
    return sorted((i, rooms[j]) for i, j in match(costs) if i < len(waiting) and j < len(rooms))


@dataclass
class Plan:
    clear: set = field(default_factory=set)
    reserve: int = 0
    floor: int | None = None
    kind: str | None = None
    deadline: int | None = None
    release_at: int | None = None
    understood: bool = False

    def holds(self, rooms):
        """Keep the requested number of vacant rooms available for cleaning/use."""
        eligible = [
            r
            for r in rooms
            if int(r["room"]) not in self.clear
            and (not self.floor or int(r["floor"]) == self.floor)
            and (not self.kind or r["type"] == self.kind)
        ]
        eligible.sort(
            key=lambda r: (
                bool(r.get("occupied_by")),
                not r["clean"],
                not r.get("cleaner_inside"),
                int(r["floor"]) == 1,
                SIZE[r["type"]],
                int(r["room"]),
            )
        )
        return self.clear | {int(r["room"]) for r in eligible[: self.reserve]}


def notice(text):
    """Only automate recognizable requests. Always show the operator the original."""
    t = normalize(text)
    times = re.findall(r"\b\d{1,2}:\d\d\b", t)
    plan = Plan(deadline=minutes(times[0]) if times else None)
    levels, numbers = floors(t), room_numbers(t)
    if re.search(r"\b(?:not|don't|never) (?:move|clear|empty|evacuate|vacate)", t):
        return plan
    if not re.search(
        r"ready|vacan|empty|clear|clean|out of (?:service|use|order)|clos|evacuat|unoccupied|free|move|keep .*open|cannot be used|block",
        t,
    ):
        return plan
    count = re.search(
        r"\b(\d{1,2}|one|two|three|four|five) (?:clean |vacant |empty |free |step free |accessible |single |double |family |spare |and |ready |ground floor |first floor ){0,5}rooms?\b",
        t,
    )
    quantity = 0
    if count:
        quantity = int(count[1]) if count[1].isdigit() else {**FLOORS, "five": 5}[count[1]]
    if numbers:
        if quantity and quantity < len(numbers):
            return plan
        plan.clear = numbers
    elif count:
        plan.reserve = quantity
        plan.floor = 1 if re.search("step free|accessible", t) else next(iter(levels), None)
        plan.kind = next((k for k in SIZE if k in t), None)
    elif levels and re.search(
        r"entire|whole|all|clos|evacuat|clear|out of|no (?:guests|one)|every|move|empty", t
    ):
        plan.clear = {100 * f + i for f in levels for i in range(1, 6)}
    # Only infer an end when the duration is tied to the inspection time.
    # A readiness deadline alone says nothing about when a room can reopen.
    duration = re.search(
        r"\b(?:at|from|by) (\d{1,2}:\d\d) (?:and (?:stay|remain) "
        r"(?:that way|so|empty and clean|clean and empty) )?for "
        r"(an?|one|two|three|four|\d+) (?:hotel )?(hour|minute)s?\b",
        t,
    )
    if duration and len(times) == 1:
        value, unit = duration[2], duration[3]
        length = (
            int(value)
            if value.isdigit()
            else {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4}[value]
        )
        if length > 0:
            plan.release_at = plan.deadline + length * (60 if unit == "hour" else 1)
    plan.understood = bool(plan.clear or plan.reserve)
    return plan


def response(message):
    t = normalize(message["text"])

    def has(pattern):
        return bool(re.search(pattern, t))

    danger = has(
        r"smoke|smoking|sparks?|sparking|fire\b|burning|gas (?:smell|leak)|smell .*gas|electric shock|exposed (?:wire|cable)|danger|unsafe|hurt|injur|slip|trip hazard|broken glass|flood|water .*floor|wet floor|fall(?:en|ing)?\b|fell\b|shatter|emergency|bleed|stuck in|won't lock|can't lock|doesn't lock|loose (?:rail|wire)|scald|carbon monoxide|ceiling .*collapse|cut myself|cut my|shards|bare wire|gas in|electrocut|hot to (?:the )?touch|trapped|threat|break in|unconscious"
    )
    refund = has(
        r"refund|money back|reimburs|compensat|discount|waive|return .*money|partial credit|chargeback|some money|money returned|give .*money .*back|reduce .*bill|take .*off .*bill|repay|back .*paid"
    )
    noise = has(r"nois|loud|bang|music|shout|can't sleep|cannot sleep|too much sound|keep .*awake")
    late = has(
        r"late (?:arrival|check ?in)|(?:arriv|check ?in|reach|be there|get there|coming|running|flight|train).*(?:late|delay|after|tonight|midnight|(?:1[89]|2[0-3]):\d\d)|delayed|running behind|hold .*room"
    )
    early = has(r"\bearly\b|\bearlier\b|before (?:check ?in|noon|midday)") and not has(
        r"early check ?out|leav(?:e|ing) early"
    )
    lost = has(
        r"lost|misplaced|left (?:my|a |an |something|behind|our|the .* in)|forgot|missing|can't find|cannot find|found .*item"
    )
    fault = has(
        r"brok|leak|drip|clog|block(?:ed|age)|jammed|stuck|not work|n't work|stopped work|not (?:turn|switch|flush|drain|cool|heat|lock|open|clos)|won't (?:turn|switch|flush|drain|cool|heat|lock|open|clos|start)|no (?:hot )?water|no (?:electricity|power|heat)|cold shower|only cold|out of order|fault|not working|not getting hot|outlet .*smok|gas leak|smell .*gas|gas smell|broken glass|air con.*(?:warm|hot)|shower .*cold|drain.*slow|dead battery|flicker|repair|fix\b|damaged|malfunction|bust|crack|overflow|loose|sparking|sparks|exposed wire|burning smell|not functioning|doesn't (?:turn|flush|drain|cool|heat|lock|open|close)|water .*ceiling"
    )
    issue = fault or has(
        r"dirty|unclean|too (?:cold|hot)|smell|bed ?bugs|stain|mould|mold|room .*problem|towels? (?:are )?missing"
    )
    question = has(
        r"breakfast|wi ?fi|password|\bparking\b|check ?out time|what time|directions|where (?:is|are)|how (?:do|can) i|restaurant|luggage storage|shuttle|open hours"
    )
    topics, lines = [], []
    if danger:
        topics.append("safety")
        lines.append(
            "Please move away from the danger immediately. If anyone is at risk, call local emergency services now. I'm alerting the manager urgently."
        )
    if issue:
        topics.append("room_problem")
        lines.append(
            "I'm sorry about the room issue. "
            + ("I'll request maintenance." if fault else "I'll flag this for housekeeping.")
        )
    if noise:
        topics.append("noise")
        lines.append("I'm sorry for the disturbance. I'll ask the team to check the noise.")
    if late:
        topics.append("late_arrival")
        lines.append(
            "Thanks for letting us know about your late arrival. Please keep reception updated on your timing."
        )
    if early:
        topics.append("early_checkin")
        lines.append(
            "Early check-in depends on a suitable clean room being available. Please check with reception on arrival."
        )
    if refund:
        topics.append("refund")
        lines.append(
            "I'll refer your request to the manager. Only the manager can decide on reimbursement."
        )
    if lost:
        topics.append("lost_property")
        lines.append(
            "Please share a description and where you last saw the item so reception can check lost property."
        )
    if question or not topics:
        topics.append("question")
        lines.append(
            "Reception can confirm the details for you. Please contact the front desk for the latest information."
        )
    return {
        "message_id": message["message_id"],
        "topics": topics,
        "text": " ".join(lines),
        "escalate": danger or refund,
    }, fault
