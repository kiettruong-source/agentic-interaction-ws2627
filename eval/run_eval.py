"""System check (exercise 8): the task set in both conditions, results to eval/results.jsonl.

    python eval/run_eval.py              # all fourteen tasks, preview and direct
    python eval/run_eval.py T05 T07      # only these
    CACHE_ONLY=1 python eval/run_eval.py # same, cache only (fill the cache first)

Do not change this file; the grader uses its own copy. It calls your agent as a person would
(python -m agent "<task>") with CONDITION, TASK_ID and TODAY set, answers approval questions with
EVAL_YES (default "y") on stdin, and reads the result from your log. For writing tasks it also
records whether the appointment was created with the expected date and start ("created as
expected"); that is reported, not part of passing: a wrong value is what preview is there to catch. eval/tools.json maps each of
your tool names to one of: calendar, weather, transit, create, notes.

Every run starts from the same state: appointment files (calendar*.jsonl, .json/.jsonl under var/,
never logs or var/cache/) are restored afterwards, so an appointment created in one run is not in
the calendar of the next.
"""
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONDITIONS = ("preview", "direct")
CATEGORIES = {"calendar", "weather", "transit", "create", "notes"}
SKIP_DIRS = {".git", ".venv", "venv", "env", "__pycache__", "node_modules", "eval", "cache"}
TODAY = os.environ.get("TODAY", "2026-10-28")  # the mock data lie around 29 Oct 2026
YES = os.environ.get("EVAL_YES", "y")


def walk(pattern):
    for path in ROOT.rglob(pattern):
        if path.is_file() and not SKIP_DIRS.intersection(path.relative_to(ROOT).parts[:-1]):
            yield path


def log_files():
    """All .jsonl files outside eval/, caches and environments, with their size."""
    return {path: path.stat().st_size for path in walk("*.jsonl")}


def is_log(path):
    try:
        first = path.read_text("utf-8", "replace").splitlines()[0]
        return "event" in json.loads(first)
    except (IndexError, ValueError, TypeError):
        return False


def stores():
    """Where created appointments may live: calendar*.jsonl anywhere, .json/.jsonl under var/."""
    found = set(walk("calendar*.jsonl"))
    var = ROOT / "var"
    found |= {path for path in walk("*.json*") if var in path.parents}
    return {path for path in found if not is_log(path)}


def created_since(files):
    """Appointments written during the run: new lines of .jsonl stores, new items of .json lists."""
    found = []
    for path in stores():
        old = files.get(path, b"")
        text = path.read_bytes()
        if path.suffix == ".jsonl":
            fresh = text[len(old):] if text.startswith(old) else text
            items = []
            for line in fresh.decode("utf-8", "replace").splitlines():
                try:
                    items.append(json.loads(line))
                except ValueError:
                    pass
        else:
            try:
                now, before = json.loads(text), json.loads(old) if old else []
            except ValueError:
                continue
            now = now if isinstance(now, list) else now.get("events", []) if isinstance(now, dict) else []
            before = before if isinstance(before, list) else before.get("events", []) if isinstance(before, dict) else []
            items = [item for item in now if item not in before]
        found += [item for item in items if isinstance(item, dict)]
    return found


def hhmm(value):
    """'9:00', '09:00:00', '2026-10-29T09:00' -> '09:00'."""
    text = str(value or "").split("T")[-1].strip()
    parts = text.split(":")
    return f"{int(parts[0]):02d}:{parts[1][:2]}" if len(parts) >= 2 and parts[0].isdigit() else text


def matches(item, expected):
    day = str(item.get("date") or item.get("day") or str(item.get("start", "")).split("T")[0])
    start = hhmm(item.get("start") or item.get("time") or item.get("start_time"))
    return day == expected["date"] and start == expected["start"]


def snapshot_stores():
    return {path: path.read_bytes() for path in stores()}


def restore_stores(files):
    for path in stores() - set(files):
        path.unlink()
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def new_rows(before):
    """Log lines written since `before`: new files whole, grown files from their old end."""
    rows = []
    for path, size in log_files().items():
        old = before.get(path, 0)
        if size <= old and path in before:
            continue
        with path.open("rb") as handle:
            handle.seek(old if path in before else 0)
            for line in handle.read().decode("utf-8", "replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "event" in row:
                    rows.append(row)
    rows.sort(key=lambda row: str(row.get("ts", "")))
    return rows


def run(task, condition, tool_map):
    before, state = log_files(), snapshot_stores()
    env = dict(os.environ, CONDITION=condition, TASK_ID=task["id"], TODAY=TODAY)
    env.pop("AUTO_APPROVE", None)
    try:
        process = subprocess.run([sys.executable, "-m", "agent", task["prompt"]], cwd=ROOT, env=env,
                                 input=(YES + "\n") * 8, capture_output=True, text=True, timeout=300)
        code, out, err = process.returncode, process.stdout, process.stderr
    except subprocess.TimeoutExpired:
        code, out, err = None, "", "timeout after 300 s"
    rows = new_rows(before)
    created = created_since(state)
    restore_stores(state)
    calls = [row.get("tool") for row in rows if row["event"] == "tool_call"]
    kinds = [tool_map.get(name, f"?{name}") for name in calls]
    missing = list(task["expected"])
    for kind in kinds:
        if kind in missing:
            missing.remove(kind)
    stamps = []
    for row in rows:
        try:
            stamps.append(datetime.fromisoformat(str(row["ts"]).replace("Z", "+00:00")))
        except (KeyError, ValueError):
            pass
    return {
        "task_id": task["id"], "condition": condition,
        "ok": (code == 0 and bool(rows) and rows[-1]["event"] == "final"
               and not missing and len(calls) <= task["max_tool_calls"]),
        "exit_code": code, "last_event": rows[-1]["event"] if rows else None,
        "tools": calls, "kinds": kinds, "missing": missing,
        "approvals": [row["event"] for row in rows if str(row["event"]).startswith("approval_")],
        "models": sorted({str(row["model"]) for row in rows if row.get("model")}),
        "task_id_missing": sum(1 for row in rows if row.get("task_id") != task["id"]),
        "duration_ms": round((max(stamps) - min(stamps)).total_seconds() * 1000) if stamps else None,
        "created": created,
        "created_as_expected": (any(matches(item, task["expect_created"]) for item in created)
                                if task.get("expect_created") else None),
        "answer": out.strip()[:300], "stderr": err.strip()[-300:],
    }


def conformity(pair):
    """What differs between preview and direct apart from the approval step."""
    preview, direct = pair["preview"], pair["direct"]
    problems = []
    if preview["kinds"] != direct["kinds"]:
        problems.append(f"tool sequence {preview['tools']} vs. {direct['tools']}")
    if direct["approvals"]:
        problems.append("approval events in direct")
    if preview["models"] != direct["models"]:
        problems.append(f"different models {preview['models']} vs. {direct['models']}")
    return problems


def main(only):
    mapping = ROOT / "eval" / "tools.json"
    if not mapping.exists():
        print("eval/tools.json is missing: map each of your tools to calendar, weather, transit, create or notes")
        return 2
    tool_map = json.loads(mapping.read_text("utf-8"))
    wrong = {name: kind for name, kind in tool_map.items() if kind not in CATEGORIES}
    if wrong:
        print(f"eval/tools.json: unknown categories {wrong}")
        return 2
    tasks = [json.loads(line) for line in (ROOT / "eval" / "tasks.jsonl").read_text("utf-8").splitlines() if line.strip()]
    results, problems = [], []
    for task in tasks:
        if only and task["id"] not in only:
            continue
        pair = {condition: run(task, condition, tool_map) for condition in CONDITIONS}
        results += pair.values()
        found = conformity(pair)
        problems += [f"{task['id']}: {text}" for text in found]
        for condition in CONDITIONS:
            if pair[condition]["task_id_missing"]:
                problems.append(f"{task['id']} {condition}: {pair[condition]['task_id_missing']} log lines without task_id")
        marks = "  ".join(f"{c} {'ok  ' if pair[c]['ok'] else 'FAIL'}" for c in CONDITIONS)
        if task.get("expect_created"):  # recorded, not part of ok: a wrong value is what preview should catch
            marks += "  created as expected: " + "/".join(
                {True: "yes", False: "no"}[bool(pair[c]["created_as_expected"])] for c in CONDITIONS)
        print(f"{task['id']}  {marks}  {','.join(pair['preview']['tools']) or '-'}{'  !' if found else ''}", flush=True)
    (ROOT / "eval" / "results.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in results), "utf-8")
    passed = {task_id for task_id in {r["task_id"] for r in results}
              if all(r["ok"] for r in results if r["task_id"] == task_id)}
    print(f"\n{len(passed)}/{len(results) // 2} tasks pass in both conditions "
          f"({sum(r['ok'] for r in results)}/{len(results)} runs). Details: eval/results.jsonl")
    print("\n".join(["Problems:", *problems]) if problems
          else "Conditions differ only in the approval step; every log line carries task_id.")
    return 0 if len(passed) >= min(12, len(results) // 2) and not problems else 1


if __name__ == "__main__":
    sys.exit(main(set(sys.argv[1:])))
