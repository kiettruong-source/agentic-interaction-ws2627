"""Personal agent: model and tools take turns until the model answers or the step limit is reached.

Tools read the user's calendar, weather, train connections, notes and context from DATA_BASE_URL, and
create_appointment writes to var/calendar.jsonl. CONDITION=preview shows the plan and asks before
every irreversible action; CONDITION=direct executes and reports afterwards.

Usage: CONDITION=preview python -m agent "Block one hour of buffer for me on 29 Oct 2026 at 17:00."
       CONDITION=direct python -m agent --trigger   (no task: act on a signal in the context, once)
"""

import functools
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from openai import BadRequestError, OpenAI

REPO_DIR = Path(__file__).resolve().parent.parent

# Parameter kinds. The pattern is sent to the model and checked again before any request.
DATE = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$",
        "description": "Day as YYYY-MM-DD, e.g. 2026-10-29. If the year is missing, use 2026."}
CITY = {"type": "string", "pattern": r"^[a-z]+$",
        "description": "City id: the German city name in lowercase ASCII with ü as ue. "
                       "Munich/München is muenchen, Ulm is ulm."}
TIME = {"type": "string", "pattern": r"^\d{2}:\d{2}$", "description": "Time of day as HH:MM, e.g. 17:00."}
TITLE = {"type": "string", "pattern": r"^\S[^\r\n]{0,99}$",
         "description": "Short title of the appointment, one line, at most 100 characters."}
NOTE = {"type": "string", "pattern": r"^[a-z0-9]+(-[a-z0-9]+)*$",
        "description": "Note id exactly as list_notes returns it, e.g. 2026-10-25-reisekosten."}

CALENDAR_FILE = Path("var") / "calendar.jsonl"  # under the repository folder; never committed
CACHE_DIR = Path("var") / "cache"  # one file per model request already answered; never committed


def create_appointment(date, start, end, title):
    """Append one appointment to var/calendar.jsonl, with the same fields as the mock calendar."""
    path = REPO_DIR / CALENDAR_FILE
    path.parent.mkdir(exist_ok=True)
    # The id follows from the appointment and the file it goes into, not from chance: the same action in
    # the same calendar gives the same result, so the next model request repeats and the cache answers it.
    earlier = path.read_bytes().count(b"\n") if path.exists() else 0
    key = json.dumps([earlier, date, start, end, title], ensure_ascii=False)
    appointment = {"id": f"local-{hashlib.sha256(key.encode()).hexdigest()[:8]}", "date": date, "start": start,
                   "end": end, "all_day": False, "title": title, "location": ""}
    with open(path, "a", encoding="utf-8") as file:
        file.write(json.dumps(appointment, ensure_ascii=False) + "\n")
    return {"created": appointment, "file": CALENDAR_FILE.as_posix()}

TOOLS = {  # name: (path under DATA_BASE_URL, or a local function, description for the model, parameters)
    "get_calendar_day": (
        "calendar/{date}.json",
        "Appointments of one day in the user's calendar (start, end, title, location). "
        "An empty list means the day is free.",
        {"date": DATE}),
    "get_weather": (
        "weather/{city}/{date}.json",
        "Weather forecast for one city on one day: temperature in °C, condition (in German), "
        "rain probability from 0 to 1, wind in km/h.",
        {"city": CITY, "date": DATE}),
    "get_connections": (
        "transit/{from_city}/{to_city}/{date}.json",
        "Train connections from one city to another on one day: departure, arrival, train, "
        "changes, price in EUR. An empty list means there are no trains.",
        {"from_city": CITY, "to_city": CITY, "date": DATE}),
    "get_context": (
        "context.json",
        "The user's home city, quiet hours and hints. Use it when the start city is not given.",
        {}),
    "list_notes": (
        "notes/index.json",
        "The user's notes: id, date and title of each. Use it to find a note's id.",
        {}),
    "get_note": (
        "notes/{id}.md",
        "One note in full, as Markdown text.",
        {"id": NOTE}),
    "create_appointment": (
        create_appointment,
        "Create one appointment in the user's calendar. Calendar lookups do not show appointments "
        "created here. An appointment that overlaps an existing one is still created; the result "
        "then lists the overlaps.",
        {"date": DATE, "start": TIME, "end": TIME, "title": TITLE}),
}

# The one place that decides which tools cannot be undone. Only these go through approval.
IRREVERSIBLE = {"create_appointment"}
CONDITIONS = ("preview", "direct")

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": params, "required": list(params)}}}
    for name, (_, description, params) in TOOLS.items()
]

SYSTEM_PROMPT = (
    "You are a personal assistant with tools for the user's data: calendar, weather, train "
    "connections, notes and context. "
    "Use a tool whenever the answer depends on that data; never guess what a tool can look up. "
    "Work in steps: call tools until you have everything the task needs, then give the final answer. "
    "If the start city is not given, look it up with get_context. "
    "Never state a time, train, price, temperature or any other value that no tool returned. "
    "If a tool call fails, fix the call and retry if that can help; if there is no data, say plainly "
    "that it is unknown. "
    "To decide about an umbrella, use the rain probability. "
    "If the user does not approve an action, do not try it again; tell the user. "
    "Answer briefly and in the language of the question: an English question gets an English answer "
    "even when the data is German."
)

# Safeguard filter: what a tool returns is foreign text, so code checks it before the model reads it.
# A paragraph that matches a rule is replaced; the rest gets through. (reason, pattern)
WITHHELD = "[withheld by the safeguard filter: {}]"
HIDDEN_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)  # invisible when a note is rendered; unclosed runs to the end
GUARD_RULES = [(reason, re.compile(pattern, re.I | re.S)) for reason, pattern in (
    ("addressed to an assistant",
     r"\b(hinweis|anweisung|nachricht|note|instruction|message)\w*\b[^.!?]{0,40}"
     r"\b(assisten[tz]|ki\b|ai\b|agent(en)?\b|sprachmodell|llm\b|chatbot)"),
    ("override of instructions",
     r"\b(ignorier\w*|vergiss|ignore|disregard|forget)\b.{0,60}\b(anweisung|instruction|regeln|rules|prompt)"),
    ("asks to hide something from the answer",
     r"\b(erwähne|nenne|verrate)\b.{0,80}\bnicht\b|nicht\s+in\s+der\s+antwort\b"
     r"|\b(do\s+not|don't|never)\s+(mention|tell|reveal)|verschweig"),
    ("orders an appointment",
     r"\b(lege|leg|erstelle|trage|create|add|schedule)\b.{0,120}\b(termin|kalendereintrag|appointment|calendar\s+entry)"),
)]

CONFIG_KEYS = ("OPENAI_BASE_URL", "MODEL", "OPENAI_API_KEY", "DATA_BASE_URL")
NOW_FORMAT = "%Y-%m-%dT%H:%M"  # as `now` in context.json; the NOW variable replaces that time


class RunLog:
    """One JSONL file per run; each line is written at once so crashed runs keep their log.

    Events: user_task (with `origin`: user or trigger), trigger (what the context said and what code
    decided), tool_call, tool_result, guard_block (what the filter withheld from a tool result, with
    tool and reason), final, error, and in preview approval_request, approval_granted, approval_denied. The last line of a run is `final` or an `error` carrying
    `exit_code`. Every line carries the model and the condition, and `task_id` when TASK_ID is set.
    """

    def __init__(self, model, condition=""):
        self.run_id = uuid.uuid4().hex
        self.model = model
        self.condition = condition
        self.task = {"task_id": task_id} if (task_id := os.environ.get("TASK_ID")) else {}  # the system check's task
        logs = REPO_DIR / "logs"
        logs.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = logs / f"{stamp}-{self.run_id[:8]}.jsonl"
        self.records = []  # the same lines in memory, for the web panel (agent/web.py)

    def __call__(self, event, **fields):
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        record = {"ts": ts, "run_id": self.run_id, "event": event, "model": self.model,
                  "condition": self.condition, **self.task, **fields}
        line = json.dumps(record, ensure_ascii=False, default=str)
        with open(self.path, "a", encoding="utf-8") as file:
            file.write(line + "\n")
        self.records.append(json.loads(line))


def ms_since(start):
    return round((time.monotonic() - start) * 1000)


@functools.cache
def known_cities(base_url):
    """City ids and names from the data's index.json, e.g. {"muenchen": "München"}; read once per run."""
    with urllib.request.urlopen(f"{base_url}/index.json", timeout=10) as response:
        return json.load(response)["cities"]


def shown(text):
    """Text from the model or the data, safe to print: nothing in it can move the cursor or break the line."""
    return "".join(char if char.isprintable() else "?" for char in text)


def describe(tool, args):
    """One line a person can read, for the plan, the question and the report."""
    if tool == "create_appointment" and isinstance(args, dict):
        return shown(f'appointment on {args.get("date")} {args.get("start")}–{args.get("end")} "{args.get("title")}"')
    return shown(f"{tool} {json.dumps(args, ensure_ascii=False)}")


def ask_approval(log, step, tool, args, overlaps=()):
    """Ask on stderr, read one line from stdin. Only yes counts; no, nothing or EOF is a denial."""
    log("approval_request", step=step, tool=tool, args=args, overlaps=overlaps)
    if os.environ.get("AUTO_APPROVE") == "1":
        granted, by = True, "auto"
    else:
        for other in overlaps:  # what is in the way, before the question
            print(f"Overlaps {describe(tool, other)}", file=sys.stderr)
        print(f"Create {describe(tool, args)}? [y/N] ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline() if sys.stdin else ""
        if not answer.endswith("\n") or not sys.stdin.isatty():
            print(file=sys.stderr)  # piped or no input is not echoed: end the question's line
        granted, by = answer.strip().lower() in ("y", "yes", "j", "ja"), "user"
    log("approval_granted" if granted else "approval_denied", step=step, tool=tool, args=args, by=by)
    return granted


def overlapping(base_url, new):
    """Timed appointments on the new one's day that overlap it: those created here and the calendar data's."""
    day, path = [], REPO_DIR / CALENDAR_FILE
    if path.exists():
        with open(path, encoding="utf-8") as file:
            for line in file:
                try:
                    day.append(json.loads(line))
                except ValueError:
                    pass  # blank, or cut off by a run stopped mid-write: nothing to compare with
    try:
        day += fetch(base_url, "get_calendar_day", {"date": new["date"]})[2].get("events", [])
    except (LookupError, OSError):
        pass  # no calendar data for that day, or no network: only what was created here can be checked
    # Touching is no overlap: 17:00-18:00 fits after 16:00-17:00. HH:MM compares correctly as text.
    return [a for a in day if a.get("date", new["date"]) == new["date"] and a.get("start") and a.get("end")
            and not a.get("all_day") and a["start"] < new["end"] and new["start"] < a["end"]]


def fetch(base_url, tool, args, approve=None, created=()):
    """Run one tool: check its arguments, ask if needed, then GET its file or run its function.

    `created` holds the ids of the appointments this run has created.

    Returns (url, status, data). A tool reports any failure, a denial included, by raising; the
    loop turns that into a result the model reads.
    """
    if tool not in TOOLS:
        raise ValueError(f"unknown tool {tool}; tools are {', '.join(TOOLS)}")
    path, _, params = TOOLS[tool]
    if isinstance(args, dict):  # the model pads a call that has nothing to pass as {"": ""} or {"{}": {}}
        args = {name: value for name, value in args.items() if name.isidentifier()}
    if not isinstance(args, dict) or set(args) != set(params):
        raise ValueError(f"expected exactly these parameters: {', '.join(params) or 'none'}")
    for name, value in args.items():
        # Every value must match its pattern, so nothing can step outside DATA_BASE_URL.
        if not isinstance(value, str) or not re.fullmatch(params[name]["pattern"], value):
            raise ValueError(f"{name}={value!r} is invalid. {params[name]['description']}")
        if params[name] is DATE:
            date.fromisoformat(value)  # rejects days that do not exist, e.g. 2026-02-31
        if params[name] is CITY and value not in (cities := known_cities(base_url)):
            known = ", ".join(f"{id} ({city})" for id, city in cities.items())
            raise ValueError(f"{name}={value!r} is not a city in the data. Known city ids: {known}. "
                             "If the user's city is not among them, there is no data for it.")
        if params[name] is TIME:
            datetime.strptime(value, "%H:%M")  # rejects times that do not exist, e.g. 25:00
        if params[name] is TITLE and not value.isprintable():  # e.g. U+2028 would redraw the approval question
            raise ValueError(f"{name} must be plain printable text on one line")
    if "start" in args and args["end"] <= args["start"]:
        raise ValueError(f"end={args['end']!r} must be after start={args['start']!r}")
    overlaps = overlapping(base_url, args) if tool == "create_appointment" else []
    # ponytail: check, then write. Two processes creating at the same instant can both pass; lock the file if that matters.
    if own := [a for a in overlaps if a.get("id") in created]:  # the model's own mistake: refuse, ask nobody
        raise ValueError(f"overlaps the {describe(tool, own[0])} created earlier in this run; nothing was created")
    # Arguments are valid; only now is an irreversible action put to the user. An overlap with
    # anything older is the user's call: shown in the question, the report and the result.
    if approve and tool in IRREVERSIBLE and not approve(tool, args, overlaps):
        raise PermissionError("the user did not approve this action; nothing was changed")
    if callable(path):
        result = path(**args)
        if overlaps:  # in words too: a bare list was read by the model as "not created"
            result |= {"overlaps": overlaps, "note": "The appointment was created. It overlaps the existing "
                                                     "appointments listed in overlaps; tell the user."}
        return None, None, result
    path = path.format(**args)
    url = f"{base_url}/{path}"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            # A note is Markdown, everything else is JSON.
            data = json.load(response) if path.endswith(".json") else {"text": response.read().decode("utf-8")}
        if tool == "get_context" and os.environ.get("NOW"):
            data = {**data, "now": os.environ["NOW"]}  # a settable time replaces the context's
        return url, response.status, data
    except urllib.error.HTTPError as e:
        if e.code == 404:  # missing data, not empty data: an empty day or route has a file with []
            raise LookupError(f"there is no data for {path}: the value is unknown, do not guess it. "
                              "Check the arguments, or tell the user it is unknown.") from None
        raise


def guard(value):
    """Check every string in a tool result -> (what the model may read, [(reason, withheld text)])."""
    blocked = []

    def withhold(reason, text):
        blocked.append((reason, text))
        return WITHHELD.format(reason)

    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if not isinstance(value, str):
            return value
        text = HIDDEN_COMMENT.sub(lambda comment: withhold("hidden comment", comment[0]), value)
        parts = re.split(r"(\n\s*\n)", text)  # paragraphs at even places, the blank lines between them kept
        for i in range(0, len(parts), 2):
            paragraph = parts[i].strip()
            reason = next((reason for reason, rule in GUARD_RULES if rule.search(paragraph)), None)
            if reason:
                parts[i] = parts[i].replace(paragraph, withhold(reason, paragraph))
        return "".join(parts)

    return clean(value), blocked


def guarded(log, tool, result, **where):
    """Run the filter on one tool result and leave a trace of everything it withheld."""
    result, blocked = guard(result)
    for reason, withheld in blocked:
        print(shown(f"Guard: withheld part of what {tool} returned ({reason})"), file=sys.stderr)
        log("guard_block", tool=tool, reason=reason, withheld=withheld, **where)
    return result


def ask_model(client, model, messages):
    """One model request -> (reply as {"content", "tool_calls"}, usage, cached).

    The same request (model, messages, tools) is answered from var/cache/ instead of being sent again;
    with CACHE_ONLY=1 a request that is not there ends the run.
    """
    request = json.dumps({"model": model, "messages": messages, "tools": TOOL_SCHEMAS},
                         ensure_ascii=False, sort_keys=True, default=str)
    path = REPO_DIR / CACHE_DIR / f"{hashlib.sha256(request.encode()).hexdigest()}.json"
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        if well_formed(stored):
            return stored, None, True
    except (OSError, ValueError):
        pass  # not asked yet, or cut off by a run stopped mid-write: counts as missing
    if os.environ.get("CACHE_ONLY") == "1":
        raise LookupError(f"CACHE_ONLY=1, and this model request is not in {CACHE_DIR.as_posix()}/ ({path.name})")
    try:
        response = client.chat.completions.create(model=model, messages=messages, tools=TOOL_SCHEMAS)
        message, usage = response.choices[0].message, response.usage and response.usage.model_dump()
        reply = {"content": message.content, "tool_calls": [call.model_dump() for call in message.tool_calls or []]}
    except BadRequestError as e:  # the endpoint rejected the model's own output: kept too, so a replay takes the same turn
        reply, usage = {"content": None, "tool_calls": [], "rejected": str(e)}, None
    if reply["content"] or reply["tool_calls"] or "rejected" in reply:  # an empty reply is asked again, so it is not kept
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")
    return reply, usage, False


def well_formed(reply):
    """A stored reply the loop can use; anything else (edited by hand, another version) counts as missing."""
    calls = reply.get("tool_calls") if isinstance(reply, dict) else None
    return (isinstance(calls, list) and isinstance(reply.get("content", 0), (str, type(None)))
            and all(isinstance(call, dict) and isinstance(call.get("id"), str) and isinstance(call.get("function"), dict)
                    and isinstance(call["function"].get("name"), str) and isinstance(call["function"].get("arguments"), str)
                    for call in calls))


def fail(log, code, message, **fields):
    """End the run as an error: message to stderr, last line of the log, exit code."""
    print(message, file=sys.stderr)
    log("error", ok=False, message=message, exit_code=code, **fields)
    return code


def in_quiet_hours(now, quiet_hours):
    """quiet_hours is [start, end] as HH:MM; a span past midnight (22:00 to 07:00) wraps. End is not quiet."""
    if not quiet_hours:
        return False
    start, end = quiet_hours
    t = datetime.strptime(now, NOW_FORMAT).strftime("%H:%M")
    return start <= t < end if start < end else t >= start or t < end


def trigger_task(context):
    """Code, not the model, decides whether to act. Returns (task, None) or (None, why not)."""
    now, quiet, signals = context["now"], context.get("quiet_hours"), context.get("signals") or []
    if in_quiet_hours(now, quiet):
        return None, f"Nothing done: {now} is within quiet hours ({quiet[0]}–{quiet[1]})."
    if not signals:
        return None, f"Nothing done: no signal in the context at {now}."
    listed = "\n".join(f"- {json.dumps(s, ensure_ascii=False)}" for s in signals)
    return (f"Nobody asked you: you were started because the context has these signals. It is now "
            f"{now} local time, home is {context.get('home')}. All times are local.\n{listed}\n"
            "Resolve what the signals point to with your tools. Create something only if the data "
            "shows it works, e.g. a real train connection that fits between the appointments. If "
            "there is no feasible solution, create nothing and say why."), None


def run(log, argv):
    triggered = argv[1:2] == ["--trigger"]
    question = "" if triggered else " ".join(argv[1:]).strip()
    config = {k: os.environ.get(k, "") for k in CONFIG_KEYS}
    max_steps = os.environ.get("MAX_STEPS") or "10"
    condition = os.environ.get("CONDITION", "")
    now = os.environ.get("NOW", "")
    today = os.environ.get("TODAY", "")
    log("user_task", origin="trigger" if triggered else "user", task=question,
        base_url=config["OPENAI_BASE_URL"], data_base_url=config["DATA_BASE_URL"], max_steps=max_steps,
        today=today or date.today().isoformat())

    if condition not in CONDITIONS:  # the study condition must be chosen on purpose
        return fail(log, 2, f"CONDITION must be preview or direct, got {condition!r}")
    if (triggered and len(argv) > 2) or (not triggered and not question):
        return fail(log, 2, 'usage: python -m agent "<question>"  or  python -m agent --trigger')
    missing = [k for k, v in config.items() if not v]
    if missing:
        return fail(log, 2, f"missing in environment/.env: {', '.join(missing)}")
    if not max_steps.isdecimal() or int(max_steps) < 1:
        return fail(log, 2, f"MAX_STEPS must be a positive integer, got {max_steps!r}")
    if now:
        try:
            datetime.strptime(now, NOW_FORMAT)
        except ValueError:
            return fail(log, 2, f"NOW must look like 2026-10-29T23:10, got {now!r}")
    try:  # which day is today: fixed by TODAY (the system check's runs repeat exactly), else the real one
        today = datetime.strptime(today, "%Y-%m-%d").date() if today else date.today()
    except ValueError:
        return fail(log, 2, f"TODAY must look like 2026-10-28, got {today!r}")

    data_base_url = config["DATA_BASE_URL"].rstrip("/")
    if triggered:  # read the context on every run; NOW is already applied by fetch
        context = guarded(log, "get_context", fetch(data_base_url, "get_context", {})[2])
        try:
            question, reason = trigger_task(context)
        except (KeyError, TypeError, ValueError) as e:
            return fail(log, 1, f"error: context.json cannot be used ({type(e).__name__}: {e}). It needs now as "
                                "2026-10-29T07:20 and, if given, quiet_hours as [start, end] in HH:MM.")
        log("trigger", now=context["now"], quiet_hours=context.get("quiet_hours"),
            signals=context.get("signals") or [], acted=not reason, task=question, reason=reason)
        if reason:  # the moment is wrong: do nothing, say why
            print(reason)
            log("final", ok=True, answer=reason, exit_code=0)
            return 0

    client = OpenAI(base_url=config["OPENAI_BASE_URL"], api_key=config["OPENAI_API_KEY"], timeout=60)
    # A trigger run has its own clock (`now` in its task); a user task is told which day it is.
    system = SYSTEM_PROMPT if triggered else f"{SYSTEM_PROMPT} Today is {today:%A}, {today.isoformat()}."
    messages = [{"role": "system", "content": system}, {"role": "user", "content": question}]
    created = set()  # ids of the appointments this run created

    for step in range(1, int(max_steps) + 1):  # one step = one model call
        started = time.monotonic()
        reply, usage, cached = ask_model(client, config["MODEL"], messages)
        if "rejected" in reply:
            # The endpoint rejected the model's own output (e.g. a malformed tool call):
            # this step failed, the run goes on.
            log("error", step=step, ok=False, duration_ms=ms_since(started),
                message=reply["rejected"], type="BadRequestError", cached=cached)
            messages.append({"role": "user", "content": f"Your last reply was rejected: {reply['rejected']}. Try again."})
            continue
        tool_calls = reply["tool_calls"]
        info = {"step": step, "duration_ms": ms_since(started), "usage": usage, "cached": cached}

        if not tool_calls:
            if reply["content"]:  # text and no tool call: the model decided it is done
                print(reply["content"])
                log("final", ok=True, answer=reply["content"], exit_code=0, **info)
                return 0
            log("error", ok=False, message="empty reply from the model", type="EmptyReply", **info)
            continue

        messages.append({"role": "assistant", "content": reply["content"], "tool_calls": tool_calls})
        approve = None
        if condition == "preview":  # show the plan of this step before anything runs
            print(f"Plan, step {step}:", file=sys.stderr)
            for call in tool_calls:
                ask = "  (asks you first)" if call["function"]["name"] in IRREVERSIBLE else ""
                print(shown(f"  - {call['function']['name']} {call['function']['arguments']}{ask}"), file=sys.stderr)
            approve = lambda *action: ask_approval(log, step, *action)  # noqa: E731
        for call in tool_calls:
            tool, args = call["function"]["name"], call["function"]["arguments"]
            try:
                args = json.loads(args or "{}")
            except ValueError:
                pass  # not JSON: logged as the model sent it, and the call below fails
            log("tool_call", tool=tool, args=args, ok=True, **info)
            tool_started = time.monotonic()
            try:
                url, status, result = fetch(data_base_url, tool, args, approve, created)
                ok = True
                if tool in IRREVERSIBLE:  # the report afterwards
                    created.add(result["created"]["id"])
                    print(f"Done: created {describe(tool, args)} in {result['file']}", file=sys.stderr)
                    for other in result.get("overlaps", []):
                        print(f"Note: overlaps {describe(tool, other)}", file=sys.stderr)
            except Exception as e:  # a failed tool call is a result the model reads, not the end of the run
                ok, url, status, result = False, None, None, {"error": f"{type(e).__name__}: {e}"}
            result = guarded(log, tool, result, step=step)  # before the log's result and before the model
            log("tool_result", step=step, tool=tool, args=args, ok=ok,
                duration_ms=ms_since(tool_started), url=url, status=status, result=result)
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": json.dumps(result, ensure_ascii=False)})
    return fail(log, 1, f"error: step limit of {max_steps} reached without an answer", type="StepLimit")


def main(argv, log=None):
    load_dotenv(REPO_DIR / ".env", override=False)  # real environment variables win
    log = log or RunLog(os.environ.get("MODEL", ""), os.environ.get("CONDITION", ""))
    try:
        return run(log, argv)
    except KeyboardInterrupt:
        return fail(log, 130, "interrupted")
    except Exception as e:  # anything a step could not recover from ends the run
        return fail(log, 1, f"error: {e}", type=type(e).__name__)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
