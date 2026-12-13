# Hotel day runner

Runs the CBIT pretend hotel from a terminal with Python 3.10 or newer. No package installation, external AI account or web server is needed. Run commands from this directory. On Windows you can substitute `py -3` for `python3`.

## Rehearse offline

```sh
python3 -m unittest -v
python3 simulate.py
```

The simulator advances from 06:00 to 22:00 in five-minute steps. Its 20 rooms, bookings, messages, and notice are invented for testing. It rejects overbooking, cleaning occupied rooms, duplicate replies and exceeding staffing limits. The demo checks that rooms 301 and 304 are empty and clean by 15:00. It cannot predict an interview score.

## Live practice

1. Open a terminal in this folder. Check access with `python3 hotel.py --status`. Paste the key at the hidden prompt. The program also accepts an existing `HOTEL_API_KEY` environment variable. Never paste a key into the source, command line, GitHub or your recording. A response that no day is active may be normal before starting.
2. Prepare `python3 hotel.py --new` and leave it waiting at the hidden key prompt. Start **a practice day** on the interview page, then immediately paste the key and press Enter. If using an environment variable, start the command just after clicking. The program controls whichever day is active. It cannot start a day or distinguish practice from final using the documented API.
3. Run just one instance. Keep the computer awake and connected. Watch for `NOTICE`, `rejected` and `API error`. The runner stops on a finished status. If interrupted, use `python3 hotel.py --resume` in the same directory for the **same day only**. If there was no checkpoint yet, start with `--new`.
4. Review the score and mistakes on the interview page. Compare them with the local `hotel-*.jsonl` action log. Rehearse again if needed. Before another day, move any old `override.json` aside. Use `--new` to replace the previous checkpoint.
5. Only when ready, start the one-time final on the interview page and use the same new-day command. Stay available for the full hour. Submit the GitHub URL and record your own explanation through the interview page.

## Diagnose a waiting guest

Look in the local `hotel-*.jsonl` file on the computer running Python. The interview score page lists outcomes. The local log records decisions.

- `Booking report` logs the page count, unique booking count and response field names. If the report keeps returning only a few old stays, capture that line with the arrival and wait logs so the response format can be checked.
- `Arrival event` records the booking ID and the arrival time received from the hotel. Keep a private copy of `state.json` with the corresponding log before starting another day if you need to investigate a score.
- `Waiting for room` shows the booking ID, minutes waiting, room requirements, compatible rooms left after assignment, notice holds, cleaning and repairs. The runner logs this at most once every five hotel minutes per waiting guest.
- A missing `room_type` means the runner lacks booking details. In this case an empty `compatible_free` list does **not** mean that the hotel is full. After 12 hotel minutes, if details are still missing, the runner requires family capacity for an unknown room type and floor 1 for unknown accessibility. If both are missing, only room 105 qualifies. A `Conservative room decision` uses these temporary requirements without modifying the underlying booking.
- `rejected` records an API refusal. For three real seconds the matcher avoids that one booking and room combination. It can try another room or use the room for another guest on the next cycle.
- `Arrival wait expired` marks the 30-minute limit for a guest still without a room. The runner stops scheduling that arrival. It uses the arrival event time, or the first observation of a waiting guest when no arrival event is available.

## Handle the notice

Read the original text in the terminal immediately. The runner acts on recognized notices as soon as they arrive. It can clear named rooms or a floor, or hold a number of rooms by type and floor. It prefers vacant rooms, moves guests only for a hold, and prioritizes cleaning the held rooms. Check the `ready`, `pending` and `required` counts. Deadlines in the log are minutes after midnight. When a notice gives a clear duration such as “at 16:42 and stay that way for one hour”, the runner releases the hold on the first cycle at or after 17:42. Check `release_minutes` in the notice log. If no duration is recognized, the hold stays in force until changed or the day ends.

If the interpretation is wrong, save **one** JSON object as `override.json` alongside the script. The runner rereads it every cycle. For example, to clear 301 and 304, use

```json
{"clear": [301, 304]}
```

To keep two double rooms available on floor 2, use

```json
{"reserve": 2, "kind": "double", "floor": 2}
```

Use `{}` to release holds when allowed. Deleting the override restores the original automatic plan. Overrides replace the plan and cannot reverse earlier moves. For unfamiliar instructions, the program prints the notice for manual review. Handle other actions through the documented API if needed. Avoid simultaneous clients sharing the request budget.

## How decisions work

- **Events and reports.** A cursor drains pages of up to 50 events. The runner follows booking report pagination hints, stops on repeated pages, and combines records by booking ID. Booking changes override the hourly report. Arrival forecasts accept both 24-hour and AM/PM times. Cancellations and checkouts remove guests from consideration. Live rooms determine occupancy, cleanliness and active cleaners.
- **Rooms.** A minimum-cost matching algorithm considers waiting guests together with the next two hours of expected arrivals. Each guest can be matched to one room or wait. Too-small rooms and upper floors for step-free guests are excluded. Waiting is much more expensive for an actual arrival than a forecast. Among workable choices the program considers comments, unnecessary upgrades and preserving floor 1. It only posts assignments for arrived guests and necessary relocations.
- **Staff and messages.** At most two cleaners and one repair job are scheduled at a time. Completion events free staff. Safety replies go first. Multiple topics can apply. Only safety and requests for reimbursement escalate. The program never approves refunds. General questions are referred to reception when hotel facts are unavailable.
- **Reliability.** Requests are sequential with at least 230 ms between starts. A GET that receives HTTP 503 gets one retry after half a second. Writes skip this immediate retry. Persistent network failures back off and rate limits honor integer Retry-After delays. The checkpoint saves the event cursor and queues after each completed cycle. Interrupted writes can leave uncertainty about whether the server accepted an action. Check live state after a restart.
- **Limitations.** English rules can miss paraphrases or misunderstand a notice. Real API data may differ from the sample shapes inferred from the brief, especially booking changes and occupant identifiers. A fully occupied hotel, missing booking details, or too many simultaneous jobs can prevent meeting deadlines. Practice against the real service before the final.

## Review your run

Use the actual log to find a room choice, a message decision and the notice outcome. Explain which alternatives were available, why you chose each action, and what the next room snapshot or the score confirmed. The offline rehearsal is separate evidence.

Keep `state.json`, the action logs, manual overrides and any credentials private. They are ignored by Git. Publish only the source, tests, README and .gitignore after checking the staged files.
