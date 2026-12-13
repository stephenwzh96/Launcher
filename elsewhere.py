"""A daily task's run on the PC that holds today's day, as the other PCs' pages show it.

Stephen, 23 Nov 2026: "if desktop or laptop run the daily job the other 2 pc should show the updated daily status" (and
"make them consistent": the same on all three). Before, a PC that did not hold the day showed only its own history
("0 of 2 done today", "Last done 2026-11-20") while the VPS had run Start of Day and was trading.

Two sources, each a task's own:
- Start of Day (tasks.yaml `remind.record`): its record for the decision date t says GO or HOLD once it has ended, and
  its progress file says how far it is while it runs. Both are data files that Machine sync brings from the holder
  within about 5 minutes.
- The IBKR cycle (tasks.yaml `elsewhere_cmd`): a read-only command (IBKR's `python -m src.operations day`) reads the
  trade day's cycle from the shared database. It takes a few seconds, so it runs in the background and is cached for
  CMD_TTL_S; the page shows the last answer meanwhile. Its `status` is the status of the cycle's current step, not of
  the cycle: every step writes "done", and only `report` done is a finished night (week-48 review).
"""
from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import UTC, date, datetime, timedelta

import progress
import reminder
from config import TaskConfig

STALE_MIN = 15  # a progress file not written for this long is no longer news of a live run (Machine sync: 5 min)
STEP_STALE_MIN = 30  # a cycle between steps this long has stopped: a run moves on within minutes
CMD_TTL_S = 60
LAST_TTL_S = 600  # the newest past cycle changes once a day
LAST_BACK_DAYS = 10  # a long weekend plus holidays
CMD_TIMEOUT_S = 45
NO_WINDOW = 0x08000000  # Windows: no console flashes up for the background command
REASON_MAX = 240  # a HOLD's why on the page; the record keeps it whole


def _hhmm(at: datetime | None, task: TaskConfig) -> str:
    return at.astimezone(progress.zone(task.timezone)).strftime("%H:%M") if at else ""


def read_record(task: TaskConfig, t: str) -> dict | None:
    """Start of Day's record for decision date t (tasks.yaml `remind.record`): None when there is none, {} when it
    cannot be read."""
    record = task.resolved_record(t)
    if record is None or not record.exists():
        return None
    try:
        doc = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def latest_record(task: TaskConfig, before: str) -> dict | None:
    """The newest Start of Day record for a decision date up to `before`, whichever PC wrote it: {"t", "verdict",
    "finished"}, or None when there is none. On a day nobody has run yet (a weekend, or before the 09:30 start) a PC
    that never ran it itself showed its own last run ("Last done 2026-11-20") while the VPS had run every day to
    Thursday (Stephen, 13 Dec 2026)."""
    newest = task.resolved_record("0000-00-00")
    if newest is None or not newest.parent.exists():
        return None
    head, _, tail = newest.name.partition("0000-00-00")
    dates = sorted(
        (f.name[len(head):len(f.name) - len(tail)] for f in newest.parent.glob(f"{head}*{tail}")),
        reverse=True)
    for t in dates:
        try:
            date.fromisoformat(t)
        except ValueError:
            continue  # sod_progress.json and the like
        if t > before:
            continue
        doc = read_record(task, t)
        if doc:
            return {"t": t, "verdict": str(doc.get("verdict") or "").upper() or None,
                    "finished": doc.get("finished")}
    return None


def hold_reason(doc: dict) -> str | None:
    """Why a Start of Day record holds, in one line: its `reason` (Trend's `hold`), else the refused v1 panel's
    `v1.refused` (Trend DECISIONS 2026-11-29: refused v1 legs hold MTFA, MTFB and MTFC alike); None when it gives
    neither. Before, the page said HOLD and never why (review, 29 Nov 2026)."""
    v1 = doc.get("v1") if isinstance(doc.get("v1"), dict) else {}
    why = doc.get("reason") or doc.get("hold") or (f"the v1 legs are refused: {v1['refused']}" if v1.get("refused")
                                                    else None)
    if not why:
        return None
    why = " ".join(str(why).split()).rstrip(". ")
    return why if len(why) <= REASON_MAX else why[:REASON_MAX - 1].rstrip() + "…"


def products(doc: dict) -> tuple[str, list[str]]:
    """A GO record's books in one line, and the clones that have no trade file. MTFA, then each clone from the
    record's `clones` (GO, or HOLD with why). Before (10 Dec 2026) the page said only "GO", and on the PC that ran
    it a day whose clones were rerun by hand stayed "Failed" (the first run's exit 1)."""
    clones = doc.get("clones") if isinstance(doc.get("clones"), dict) else {}
    parts, short = ["MTFA GO"], []
    for name in sorted(clones):
        c = clones[name] if isinstance(clones[name], dict) else {}
        if str(c.get("verdict") or "").upper() == "GO":
            parts.append(f"{name} GO" + (" (retried alone)" if c.get("retried") else ""))
            continue
        why = " ".join(str(c.get("hold") or c.get("failed") or c.get("skipped") or "no trade file").split())
        parts.append(f"{name} HOLD ({why[:120]})")
        short.append(name)
    return ", ".join(parts), short


def notes(doc: dict) -> str:
    """What else a GO day carried, briefly: v1 inputs built on carried or partial data (Trend's record
    `v1.carried_inputs`, information only) and dashboard exports that failed."""
    out = []
    v1 = doc.get("v1") if isinstance(doc.get("v1"), dict) else {}
    carried = v1.get("carried_inputs")
    if isinstance(carried, list):
        def one(i: dict) -> str:
            age = i.get("age_days")
            old = f", {age} days old" if i.get("kind") == "carried" and isinstance(age, int) else ""
            return f"{i.get('leg', '')} {i.get('cid') or i.get('source') or ''} {i.get('kind', '')}".strip() + old

        names = [one(i) for i in carried if isinstance(i, dict)]
        if names:
            out.append("Old or partial data used (information only): " + "; ".join(names[:6])
                       + (" …" if len(names) > 6 else ""))
    failed = doc.get("export_failed")
    if isinstance(failed, dict) and failed:
        out.append(f"Dashboard export failed: {', '.join(sorted(failed))}")
    return ". ".join(out)


def record_view(doc: dict, task: TaskConfig, holder: str | None = None) -> dict:
    """Start of Day's record as the page shows it: done (every book GO), partial (MTFA GO, a clone not), failed
    (HOLD, or a run a step stopped). `holder`: another PC that ran it, named in the text."""
    on = f" on the {holder}" if holder else ""
    verdict = str(doc.get("verdict") or "").upper()
    at = _hhmm(progress.when(doc.get("finished")), task)
    when = f" at {at}" if at else ""
    if verdict == "HOLD":
        why = hold_reason(doc)
        return {"state": "failed",
                "text": f"HOLD{on}{when}: " + (f"{why}. No trade files today" if why else "no trade files today")
                        + ", IBKR keeps yesterday's positions"}
    if verdict != "GO":  # FAILED (a step stopped the run), or a record without a verdict: never a green Done
        envelope = "MTFA's trade file was written" if doc.get("envelope") else "no trade file"
        return {"state": "failed",
                "text": f"{verdict or 'Not finished'}{on}{when}: {envelope}; see its log"}
    books, short = products(doc)
    return {"state": "partial" if short else "done", "notes": notes(doc),
            "text": f"{'MTFA done' if short else 'Done'}{on}{when}: {books}"}


def from_record(task: TaskConfig, today: date, now: datetime, holder: str) -> dict:
    """Start of Day on `holder` for today's decision date: done (every book GO), partial (a clone not), failed
    (HOLD, with its why), running or not started."""
    t = reminder.decision_date(today).isoformat()
    doc = read_record(task, t)
    if doc is not None:
        return {"holder": holder, **record_view(doc, task, holder)}
    p = progress.read(task.resolved_progress_file())
    if p and p.get("decision_date") == t and p.get("state") == "running":
        last = (progress.when(p.get("last_output_utc")) or progress.when(p.get("step_started_utc"))
                or progress.when(p.get("started_utc")))
        idle = (now - last).total_seconds() / 60 if last else None
        k, n = p.get("step"), p.get("steps")
        step = f", step {k} of {n}: {p.get('step_title') or ''}".rstrip(": ") if isinstance(k, int) and isinstance(
            n, int) else ""
        if idle is not None and idle > STALE_MIN:
            return {"holder": holder, "state": "stalled",
                    "text": f"Running on the {holder}{step}, but no news for {int(idle)} min"}
        return {"holder": holder, "state": "running", "text": f"Running on the {holder}{step}"}
    return {"holder": holder, "state": "todo", "text": f"Not started on the {holder} yet"}


def from_cycle(answer: dict, task: TaskConfig, holder: str, now: datetime | None = None) -> dict:
    """The IBKR cycle on `holder`, from IBKR's `day` command: not started, waiting for approval, approved and waiting
    to start, trading, between steps, stopped, done or halted."""
    c = answer.get("cycle")
    if not c:
        return {"holder": holder, "state": "todo", "text": f"Not started on the {holder} yet"}
    now = now or datetime.now(UTC)
    step, status = c.get("step") or "", c.get("status") or ""
    approved = progress.when(c.get("approved_at"))
    updated = progress.when(c.get("updated_at"))
    who = str(c.get("approved_by") or "")
    if not approved:
        by = ""
    elif who.startswith("auto"):  # "auto: nothing to trade" - IBKR approves an empty list itself
        why = who.split(":", 1)[1].strip() if ":" in who else ""
        by = f"; {why or 'approved automatically'} ({_hhmm(approved, task)})"
    else:
        by = f"; approved by {who} at {_hhmm(approved, task)}"
    if status == "running" and step == "execute":  # hours at this step read as stuck (10 Dec 2026)
        return {"holder": holder, "state": "running",
                "text": f"Trading on the {holder}{by}. It follows the night's trading windows and the estimated "
                        "books, and ends after the night's reconcile (about 08:20)"}
    if status == "done" and step == "report":
        return {"holder": holder, "state": "done", "text": f"Done on the {holder} at {_hhmm(updated, task)}{by}"}
    if status == "done":  # a step done, the next not begun: moving on, or stopped there
        idle = (now - updated).total_seconds() / 60 if updated else None
        if idle is not None and idle > STEP_STALE_MIN:
            return {"holder": holder, "state": "stalled",
                    "text": f"Not finished on the {holder}: stopped after {step} at {_hhmm(updated, task)}; "
                            f"check the {holder}"}
        return {"holder": holder, "state": "running", "text": f"Running on the {holder}: {step} done{by}"}
    if status == "halted":
        why = str(c.get("halt") or "")[:160]
        return {"holder": holder, "state": "failed", "text": f"Halted on the {holder} at {step}: {why}"}
    if status == "waiting" and not approved:
        return {"holder": holder, "state": "running",
                "text": f"Waiting for your approval on the {holder} (Telegram, or MTFA Operations)"}
    if status == "waiting":  # approved, not yet started: the second press (or the resume task) starts it
        return {"holder": holder, "state": "running",
                "text": f"Approved at {_hhmm(approved, task)} on the {holder}, waiting for Start trading"}
    return {"holder": holder, "state": "running", "text": f"Running on the {holder}: {step}{by}"}


def picked_up(task: TaskConfig, t: str, books: tuple[str, ...] = ("MTFA", "MTFB", "MTFC")) -> dict[str, bool]:
    """Which books' trade files for decision date t the IBKR cycle on this PC picked up (IBKR's ingest markers,
    data/book/ingested/<book>_<t>.json under the task's cwd). On 10 Dec 2026 MTFC's file came 18 s after the pickup
    and the page did not say so."""
    folder = task.resolved_cwd() / "data" / "book" / "ingested"
    return {b: (folder / f"{b}_{t}.json").exists() for b in books}


class Elsewhere:
    """The holder's run of each task, for TaskRunner.status. `run` runs a command and returns its stdout (a fake in the
    tests)."""

    def __init__(self, run=None, ttl_s: float = CMD_TTL_S) -> None:
        self.run = run or _run
        self.ttl_s = ttl_s
        self.lock = threading.Lock()
        self.cache: dict[tuple[str, str], tuple[float, dict]] = {}  # (task id, day) -> (when, view)
        self.busy: set[tuple[str, str]] = set()

    def view(self, task: TaskConfig, day: str, today: date, holder: str, now: datetime | None = None,
             wait: bool = False) -> dict | None:
        """What the page shows for `task` while `holder` holds `day`; None for a task with neither source. With
        `wait` (the tests) a command is run at once instead of in the background."""
        now = now or datetime.now(UTC)
        if task.elsewhere_cmd:
            return self._from_cmd(task, day, holder, wait)
        if task.remind and task.remind.record:
            return from_record(task, today, now, holder)
        return None

    def _from_cmd(self, task: TaskConfig, day: str, holder: str, wait: bool) -> dict:
        key = (task.id, day)
        with self.lock:
            hit = self.cache.get(key)
            fresh = hit is not None and time.monotonic() - hit[0] < self.ttl_s
            start = not fresh and key not in self.busy
            if start:
                self.busy.add(key)
        if start:
            if wait:
                self._refresh(task, day, holder, key)
            else:
                threading.Thread(target=self._refresh, args=(task, day, holder, key), daemon=True).start()
        with self.lock:
            hit = self.cache.get(key)
        if hit is None:
            return {"holder": holder, "state": "todo", "text": f"Checking the {holder}'s run…"}
        return {**hit[1], "holder": holder}

    def last_cycle(self, task: TaskConfig, day: str, wait: bool = False) -> dict | None:
        """The newest cycle before trade day `day` in the shared database, whichever PC ran it: {"t", "verdict",
        "finished"} for the page's "Last done", None while it is being read or when none is found. On a day with no
        cycle yet (a weekend, or before 15:00) a PC that had not run the cycle itself since 20 Nov said "Last done
        2026-11-20" while the VPS ran it every night (Stephen, 13 Dec 2026). Read in the background, kept LAST_TTL_S."""
        key = (task.id, f"before {day}")
        with self.lock:
            hit = self.cache.get(key)
            fresh = hit is not None and time.monotonic() - hit[0] < LAST_TTL_S
            start = not fresh and key not in self.busy
            if start:
                self.busy.add(key)
        if start:
            if wait:
                self._read_last(task, day, key)
            else:
                threading.Thread(target=self._read_last, args=(task, day, key), daemon=True).start()
        with self.lock:
            hit = self.cache.get(key)
        return hit[1] if hit else None

    def _read_last(self, task: TaskConfig, day: str, key: tuple[str, str]) -> None:
        found = None
        try:
            for back in range(1, LAST_BACK_DAYS + 1):
                d = (date.fromisoformat(day) - timedelta(days=back)).isoformat()
                out = self.run(task.resolved_elsewhere_cmd(d), str(task.resolved_cwd()))
                lines = [ln for ln in (out or "").splitlines() if ln.strip()]
                c = json.loads(lines[-1]).get("cycle") if lines else None
                if c:
                    step, status = c.get("step") or "", c.get("status") or ""
                    verdict = ("done" if status == "done" and step == "report"
                               else "halted" if status == "halted" else f"{status} at {step}")
                    found = {"t": d, "verdict": verdict, "finished": c.get("updated_at")}
                    break
        except Exception:  # noqa: BLE001 - the page keeps this PC's own history; the next look tries again
            found = None
        with self.lock:
            self.cache[key] = (time.monotonic(), found)
            self.busy.discard(key)

    def _refresh(self, task: TaskConfig, day: str, holder: str, key: tuple[str, str]) -> None:
        try:
            out = self.run(task.resolved_elsewhere_cmd(day), str(task.resolved_cwd()))
            lines = [ln for ln in (out or "").splitlines() if ln.strip()]
            view = from_cycle(json.loads(lines[-1]), task, holder)
        except Exception as exc:  # noqa: BLE001 - the page says it could not tell; the next look tries again
            view = {"holder": holder, "state": "todo",
                    "text": f"The {holder} holds today; its run could not be read here: {_why(exc, holder)}"}
        with self.lock:
            self.cache[key] = (time.monotonic(), view)
            self.busy.discard(key)


def _why(exc: Exception, holder: str) -> str:
    """What stopped the read, as a person can act on it: a timeout is the database not answering, a refusal names
    its last line (a `db_mode` refusal, a missing env), anything else its type."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"the {holder}'s database did not answer in {CMD_TIMEOUT_S} s (the {holder} or Tailscale down?)"
    if isinstance(exc, subprocess.CalledProcessError):
        lines = [ln.strip() for ln in (exc.stderr or "").splitlines() if ln.strip()]
        return f"the read failed: {lines[-1][:160]}" if lines else f"the read failed (exit {exc.returncode})"
    return type(exc).__name__


def _run(cmd: list[str], cwd: str) -> str:
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=CMD_TIMEOUT_S, check=True,
                          creationflags=NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0)
    return done.stdout
