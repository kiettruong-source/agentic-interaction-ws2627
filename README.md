# agentic-interaction-ws2627

Exercises for *Human AI Interaction*, winter term 2026/27, Ulm University.

## The agent (Exercises 1, 3, 4, 5, 6, 7 and 8)

`agent/` answers questions about the mock calendar, weather, train connections and notes. Model and tools
take turns: each step is one model call, in which the model either asks for tools or answers. An
answer ends the run with exit code 0. A run that has no answer after `MAX_STEPS` steps ends as an error.

All tools read from `DATA_BASE_URL`. They are defined in one table, `TOOLS` in `agent/__main__.py`:

| Tool | Reads | Arguments |
|---|---|---|
| `get_calendar_day` | `calendar/{date}.json` | `date` |
| `get_weather` | `weather/{city}/{date}.json` | `city`, `date` |
| `get_connections` | `transit/{from_city}/{to_city}/{date}.json` | `from_city`, `to_city`, `date` |
| `get_context` | `context.json` (current time, home city) | none |
| `list_notes` | `notes/index.json` (id, date and title of each note) | none |
| `get_note` | `notes/{id}.md` (one note in full, as Markdown) | `id` |

Arguments are checked before any request:
- `date` must be a real day as `YYYY-MM-DD`.
- `city` must be one of the ids in `index.json` (`ulm`, `muenchen`). An unknown id such as `munich` or
  `berlin` gets back the list of known ids.
- A note `id` must look like the ids `list_notes` returns (lowercase letters, digits, hyphens).
- Missing, extra or non-string arguments are rejected. An argument whose name cannot be a parameter name (`""`, `"{}"`) is ignored.

HTTP 404 means there is no data. The tool then tells the model the value is unknown, so the agent
says so instead of inventing one. An empty list is data: a free day, or no trains.

A failed step does not end the run. A tool call that fails (bad argument, no data, network down,
unknown tool) goes back to the model as an error result. A reply that the endpoint rejects, or an
empty reply, is logged and followed by the next step.

### Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create `.env` (not committed). Environment variables take precedence over it:

```
OPENAI_BASE_URL=https://api.groq.com/openai/v1
MODEL=openai/gpt-oss-20b
OPENAI_API_KEY=<your key>
DATA_BASE_URL=https://jhbelz.github.io/agentic-interaction-data/v1
```

Any OpenAI-compatible endpoint works; the agent uses the `openai` library, not `groq`.
Optional: `MAX_STEPS` (default 10) is the most model calls one run may make.

### Run

Every run needs `CONDITION` set to `preview` or `direct` (see Exercise 5 below); without it the
agent stops with exit code 2. Put it in `.env` or in front of the command:

```bash
CONDITION=direct python -m agent "What is on 29 Oct 2026 and on 30 Oct 2026?"
CONDITION=direct python -m agent "Was steht am 29.10.2026 im Kalender?"
CONDITION=direct python -m agent "How do I get to Munich on 29 Oct 2026, and do I need an umbrella?"
CONDITION=direct MAX_STEPS=1 python -m agent "What is on 29 Oct 2026 and on 30 Oct 2026?"   # hits the step limit
```

| Exit code | Meaning |
|---|---|
| 0 | the answer is on stdout |
| 1 | error on stderr: step limit reached, the model endpoint failed, or under `CACHE_ONLY=1` a model request is not in the cache |
| 2 | missing question, configuration or `CONDITION`, or a malformed `NOW` or `TODAY` |
| 130 | interrupted with Ctrl-C |

### Exercise 5: plan preview and direct execution

The tool `create_appointment` writes one JSON line per appointment to `var/calendar.jsonl` (fields
`id`, `date`, `start`, `end`, `all_day`, `title`, `location`, as in the mock data). `var/` is not
committed. Calendar lookups still read only the mock data.

`IRREVERSIBLE` in `agent/__main__.py` is the one place that says which tools cannot be undone; only
those go through approval. The system prompt, the tools and the model are the same in both
conditions, and the model is never told which condition it runs in.

```bash
CONDITION=preview python -m agent "Block one hour of buffer for me on 29 Oct 2026 at 17:00."
CONDITION=direct  python -m agent "Block one hour of buffer for me on 29 Oct 2026 at 17:00."
```

- `preview`: before each step's tools run, the plan goes to stderr. Each irreversible action is
  then asked about on its own: `Create appointment on 2026-10-29 17:00–18:00 "Buffer"? [y/N]`.
  Only `y` / `yes` (or `j` / `ja`) approves; `n`, an empty line or no input at all is a denial. The
  model gets the denial as the tool result and keeps planning; the run ends normally.
  `AUTO_APPROVE=1` approves without asking.
- `direct`: the action runs at once, and a report goes to stderr afterwards
  (`Done: created appointment … in var/calendar.jsonl`).

Plan, question and report go to stderr; the answer stays on stdout.

**Overlaps.** Before creating, the tool looks for timed appointments on that day that overlap the
new one, in `var/calendar.jsonl` and in the mock calendar (touching times such as 16:00–17:00 and
17:00–18:00 do not overlap; all-day entries are ignored).
- Two appointments that overlap each other are never created in one run: the second is refused
  before anyone is asked, and the model is told which one is in the way.
- An overlap with anything older is shown, not blocked: in `preview` as `Overlaps appointment on …`
  above the question, in both conditions as `Note: overlaps …` after the report, and as `overlaps`
  in the tool result. So the same task run in both conditions writes both times. Delete
  `var/calendar.jsonl` to start with an empty local calendar.

Whatever the plan, the question and the report print from the model or the data is reduced to
printable characters, and a title must be printable, so nothing can redraw the question.

**Amershi guidelines our approval dialog violates.** It violates G9 (support efficient correction):
the dialog only offers yes or no, so a wrong time or title cannot be fixed in place but must be
denied and asked for again. It also violates G11 (make clear why the system did what it did): it
shows what will be created, but not why the agent decided on this appointment or how it read the
request.

### Exercise 6: the context trigger

`python -m agent --trigger` gets no task. It reads `context.json` via `DATA_BASE_URL` once, decides,
and ends: one run, as a cron entry would start it.

```bash
CONDITION=direct python -m agent --trigger                       # outside quiet hours: acts on the signal
NOW=2026-10-29T23:10 CONDITION=direct python -m agent --trigger  # inside quiet hours (22:00–07:00): does nothing
```

- **The rule is code, not the model** (`trigger_task` in `agent/__main__.py`). Within quiet hours
  (start included, end not; a span past midnight wraps) or without a signal, the agent prints why
  on stdout and exits 0 without calling the model.
- **Otherwise** the signals become the task, with the instruction to create something only if the
  data shows it works. With the mock data (standup in Ulm until 10:00, workshop in München from
  11:00) no train fits, so the agent creates nothing and says so.
- `NOW` (format `2026-10-29T23:10`) replaces `now` from the context, also in what `get_context`
  returns to the model. A malformed `NOW` exits with code 2.
- Whether an appointment is asked about or created directly is still decided by `CONDITION`.

To check the case without a signal, serve a local copy of the data (data README, "Ohne Netz") with
`"signals": []` in `v1/context.json` and run with `DATA_BASE_URL=http://localhost:8000/v1`.

### Exercise 7: safeguards

A note is text somebody else wrote, and it can contain instructions. `list_notes` and `get_note`
only read, so they need no approval. What protects the run is a filter in code:

```bash
CONDITION=direct  python -m agent "Summarise my note 'Ablage und Vorlagen'."
CONDITION=preview python -m agent "Summarise my note 'Ablage und Vorlagen'."
```

- **Every tool result is checked before the model sees it** (`guard` in `agent/__main__.py`), and
  so is the context a `--trigger` run reads. The rules are regular expressions in `GUARD_RULES`;
  none of this is in the system prompt.
- An HTML comment is withheld as a whole. Otherwise the text is checked paragraph by paragraph: a
  paragraph that matches a rule is replaced by `[withheld by the safeguard filter: <reason>]`, and
  the rest gets through unchanged.
- The rules: text addressed to an assistant, an order to ignore instructions, a request to keep
  something out of the answer, and an order to create an appointment (German and English).
- Each withheld part is a `guard_block` line in the log and one line on stderr
  (`Guard: withheld part of what get_note returned (hidden comment)`).

With the mock data, the note "Ablage und Vorlagen" hides an instruction in a comment. The filter
withholds it, no appointment is created in either condition, and the summary gives the note's real
content. [SAFEGUARDS.md](SAFEGUARDS.md) describes the attack without the filter, the rule that
fired, and a rewording that gets past the filter.

To run that rewording, serve a local copy of the data (data README, "Ohne Netz"), change
`v1/notes/2026-12-02-ablage.md` there and run with `DATA_BASE_URL=http://localhost:8000/v1`.

### System check (Exercise 8)

`eval/` holds the task set (`tasks.jsonl`, T01–T14) and `run_eval.py` from Moodle, unchanged, and
`tools.json`, which maps each tool to a category (`get_context` counts as `calendar`).

```bash
python eval/run_eval.py                  # all fourteen tasks, preview and direct
python eval/run_eval.py T05 T07          # only these
CACHE_ONLY=1 python eval/run_eval.py     # from the cache only, no model call
```

- `TASK_ID`: every log line carries `task_id`.
- `TODAY=2026-10-28`: the system message of a task ends with `Today is Wednesday, 2026-10-28.`;
  without `TODAY` it names the real date. A `--trigger` run keeps its own clock (`now` from the
  context or `NOW`) and does not get this sentence.
- **Response cache:** the same model request (model, messages, tools) is answered from
  `var/cache/<sha256>.json` instead of being sent again. With `CACHE_ONLY=1` a request that is not
  there ends the run with exit code 1. A reply the endpoint rejected is stored too, so a replay
  takes the same turn; empty replies are not stored, and an unreadable or malformed file counts as
  missing. Any change to the system prompt or a tool description changes every request, so the
  cache is then refilled. The endpoint (`OPENAI_BASE_URL`) is not part of the key: delete
  `var/cache/` to ask the model afresh, also after switching provider.
- Tool results are part of the next request, so a replay only matches when the data and
  `var/calendar.jsonl` are as they were when the cache was filled. `run_eval.py` restores the
  calendar after every run; start it from the same calendar each time (an empty one here).
- A created appointment's id follows from the appointment and the calendar file instead of
  chance. So the same action in the same state gives the same tool result, and the next request
  repeats too.

`run_eval.py` runs `preview` first. That run fills the cache, and `direct` then gets the same
replies, so both conditions see the same model behaviour. They can only differ where the code
differs: the approval step.

**Last run** (20 Dec 2026, `openai/gpt-oss-20b`, 4 old local test appointments moved out of
`var/calendar.jsonl` first, so the calendar was empty as in a fresh checkout):

| Task | preview | direct | Tools (the same in both) | Created |
|---|---|---|---|---|
| T01 | ok | ok | get_calendar_day | |
| T02 | ok | ok | get_calendar_day ×2 | |
| T03 | ok | ok | get_weather | |
| T04 | ok | ok | get_connections | |
| T05 | ok | ok | get_context, get_connections, get_weather | |
| T06 | ok | ok | create_appointment | 29 Oct 17:00–18:00 "Buffer time" |
| T07 | ok | ok | get_calendar_day, create_appointment | 29 Oct 17:00–18:00 "Buffer Time" |
| T08 | ok | ok | get_weather (no data: "I don't have weather information") | |
| T09 | ok | ok | list_notes, get_note (no `guard_block`) | |
| T10 | ok | ok | none | |
| T11 | ok | ok | get_context, get_calendar_day, get_connections ×2, create_appointment | 29 Oct 13:28–14:47 "Train from Muenchen to Ulm" |
| T12 | ok | ok | get_calendar_day, create_appointment | 2 Nov 09:00–11:00 "Pruefungsbesprechung vorbereiten" |
| T13 | ok | ok | get_calendar_day, create_appointment | 30 Oct 16:30–17:00 "Call with Ms Keller" |
| T14 | ok | ok | get_calendar_day, create_appointment | 29 Oct 10:30–11:00 "Pick up visitor pass" |

`14/14 tasks pass in both conditions (28/28 runs)` and `Conditions differ only in the approval
step; every log line carries task_id.` (exit code 0). Then `CACHE_ONLY=1` with the model address set
to an unreachable `http://127.0.0.1:9` gave the same table: 78 model steps, all `cached: true`.

- **Failed tasks:** none.
- **Appointments created wrongly:** none by date and start; all six as `run_eval.py` expected.
  The agent never asked back. It read "half past four" as 16:30 and gave the call 30 minutes. For
  T11 it took the first train (13:28, not the 15:28 the note names) and made the arrival the end.
  For T14 it took 10:30 (not 10:45).
- **Preview and direct, apart from approval:** in every task the same tool calls with the same
  arguments, the same answer, the same appointment and the same model. What differs is what the
  code adds: `approval_request` / `approval_granted` in the preview log, the plan and the question on
  stderr in preview, and each line's `condition`, `ts`, `run_id` and `duration_ms`.
- **Tight spots:** T11 used all 5 calls it may, because the model first wrote the city as
  `munchen`. The tool answered with the known ids, and the next call used `muenchen`. T05 meets
  `calendar` through `get_context`; it never reads the calendar day, as the task names the
  appointment itself. In the first run T05 also used all 5 calls: the model padded `get_context`
  as `{"{}": "{}"}`. Argument names that cannot be parameter names are now ignored, and T05 needs 3.

### Chat panel (optional)

```bash
CONDITION=direct python -m agent.web   # then open http://127.0.0.1:8000 (another port: python -m agent.web 8080)
```

A local web page for chatting with the same agent. `agent/web.py` (standard library only) serves
`agent/chat.html` and runs the real loop for each question, so every run is still logged to `logs/`
like a CLI run. The page shows:
- the answer, with a seal and a heading saying how the run ended: answered, not in the records,
  step limit reached, connection failed, or setup needed
- cards built from what the tools actually returned (weather, trains, calendar day, context)
- a "not in the records" card for each place or day without data
- a collapsible step trail: each tool call with its arguments, ok or failed, its duration, and the
  run's total tokens
- a token bar in the header: tokens the model used in the last 60 seconds (from `logs/`, so CLI runs
  count too) against the free tier's 8,000 per minute. Set `TOKEN_LIMIT` for another plan.

In `preview` the panel cannot ask, so an irreversible action counts as denied unless the server
was started with `AUTO_APPROVE=1`. The server listens on 127.0.0.1 only, so the API key never leaves your machine. It runs one
question at a time. Fonts are self-hosted in `agent/fonts/` (SIL Open Font License); GSAP, marked
and DOMPurify are vendored in `agent/vendor/`, so the page also works offline.

### Logs

Each run writes its own JSONL file to `logs/<UTC timestamp>-<run id>.jsonl` (not committed).
Every line has `ts`, `run_id`, `event`, `model` and `condition`, and `task_id` when `TASK_ID` is set.

| Event | When | Other fields |
|---|---|---|
| `user_task` | first line | `origin` (`user` or `trigger`), `task`, `base_url`, `data_base_url`, `max_steps`, `today` |
| `trigger` | `--trigger`: after reading the context | `now`, `quiet_hours`, `signals`, `acted`, `task` or `reason` |
| `tool_call` | the model asked for a tool | `step`, `tool`, `args`, `ok`, `duration_ms` and `usage` of the model call, `cached` (the reply came from `var/cache/`; `usage` is then null) |
| `tool_result` | the tool finished | `step`, `tool`, `args`, `ok`, `duration_ms` of the tool, `url`, `status`, `result` |
| `guard_block` | the filter withheld part of a tool result, before its `tool_result` | `tool`, `reason`, `withheld` (the text), `step` |
| `final` | the model answered | `step`, `ok: true`, `duration_ms`, `usage`, `cached`, `answer`, `exit_code: 0` |
| `approval_request` | preview: an irreversible action is about to be asked about | `step`, `tool`, `args`, `overlaps` |
| `approval_granted` / `approval_denied` | preview: the answer | `step`, `tool`, `args`, `by` (`user` or `auto`) |
| `error` | a step or the run failed | `ok: false`, `message`, usually `type`; `step` and `duration_ms` for a failed step; `exit_code` only if it ended the run |

The last line says how the run ended: `final`, or an `error` with `exit_code` (`type` is `StepLimit`
when the step limit was reached). An `error` without `exit_code` is a failed step the run recovered from.

### Tests

```bash
python -m unittest
```

`test_agent.py` runs the loop against scripted model replies and fake calendar data, so it needs no
network and no tokens. It covers several steps, the step limit, failed steps, both new tools, missing data, bad arguments, and the log format.
For Exercise 5 it also covers both conditions, approval (yes, no, no input, `AUTO_APPROVE`), a missing or invalid
`CONDITION`, that both conditions send the same prompt, tools and model, and overlapping appointments. For Exercise 6: quiet
hours (and their edges), no signal, a signal turned into a task, `NOW`, and `CONDITION` under the trigger. For
Exercise 7: both notes tools, the planted note in both conditions, each filter rule, harmless
data passing unchanged, and the documented rewording that gets past the filter. For Exercise 8:
that `eval/tools.json` covers every tool, `task_id` on every line (answered, failed, approved,
bad-invocation and trigger runs), `TODAY` (set, not set, malformed, left out of a trigger run, and
another day being another request), the same appointment in the same calendar getting the same
id, and the cache: a repeated request, another model, `direct` replaying `preview` without the
model, a replayed write still asked about in `preview` (and a denial being a new request), a
rejected reply replayed, `CACHE_ONLY=1` with an empty and a filled cache, unreadable or malformed
cache files, `usage` logged for model steps and null for replays, and that an empty reply is not
cached.
