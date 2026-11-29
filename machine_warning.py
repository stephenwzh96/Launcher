"""Whether a start on this PC needs a person's say-so first (tasks.yaml `warn_unless_machine`, config.MachineWarnConfig).

Review of 29 Nov 2026: Trend's Start of Day builds the six v1 macro legs only on the VPS (its v1 engine,
C:\\V1Engine\\User). On the desktop or laptop its v1 panel is refused unless the VPS built that day's legs, so MTFA,
MTFB and MTFC all HOLD (exit 2), a lost trading day, and the launcher said nothing before the press: a plain Start,
Take over, or "Run today here" (after which the VPS leaves the day to this PC).

This PC is the one MachineSync\\machine.txt names (written by the sync's install: desktop, laptop or vps); the PC a
task belongs on is its `warn_unless_machine.pc`, as `auto.pc` names the PC that starts it by itself. Three answers:
- on that PC, or for a task without the field: nothing to say, so the VPS's automatic 09:30 start, its reminders and
  its presses go ahead as before;
- on any other PC, while that PC's report for the decision date (`built`: Trend's data/indicators/v1/engine_<t>.json,
  brought by Machine sync) is not here, cannot be read, or has a leg that is not ok: the warning. The page asks
  before it starts or reserves anything; a start without the person's yes is refused (Run all stops there with the
  question, an API call without `off_machine` is refused);
- on any other PC once that report is here with every leg ok: no question, only a note kept with the run. That run
  reads the very legs the VPS built, so it is not the lost day the warning is for, and a question asked when nothing
  is wrong teaches people to click through it. Trend's v1 panel still checks the legs themselves (a leg file not
  synced yet, a stale leg); a refusal there is a HOLD with its reason on the row, as before.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import reminder
from config import TaskConfig

OK = "ok"  # a leg's status in Trend's engine report once it was built and appended for t (Trend data/indicators/v1.py)
STATUS_MAX = 80


@dataclass(frozen=True)
class MachineWarning:
    confirm: bool  # True: the page asks first (the start is refused without off_machine); False: a note with the run
    text: str


def decision_date(day: str) -> str:
    """The decision date t of a press that claims `day` (YYYY-MM-DD): the weekday before it."""
    return reminder.decision_date(date.fromisoformat(day)).isoformat()


def built_problem(path: Path) -> str | None:
    """Why the report at `path` does not show the legs built for its day, as a sentence; None when every leg in it is
    ok (as Trend's v1 panel requires: data/indicators/v1.py engine_problems)."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return f"This PC has no {path.name} yet"
    except (OSError, ValueError):
        return f"This PC's {path.name} cannot be read"
    legs = doc.get("legs") if isinstance(doc, dict) else None
    if not isinstance(legs, dict) or not legs:
        return f"This PC's {path.name} lists no legs"
    bad = {x: str(s.get("status") if isinstance(s, dict) else s)[:STATUS_MAX]
           for x, s in legs.items() if not (isinstance(s, dict) and s.get("status") == OK)}
    if bad:
        return f"This PC's {path.name} has legs that are not ok: " + "; ".join(f"{x} {s}" for x, s in bad.items())
    if doc.get("jpmaqs_modules_loaded"):
        return f"This PC's {path.name} says its run loaded JPMaQS modules, so its legs were not exported"
    return None


def check(task: TaskConfig, machine: str | None, day: str) -> MachineWarning | None:
    """What a start of `task` on `machine` (MachineSync\\machine.txt; None: not named) for `day` (the day its press
    or "Run today here" claims) needs, per the module docstring: None, the warning to confirm, or a note."""
    rule = task.warn_unless_machine
    if rule is None or machine == rule.pc:
        return None
    t = decision_date(day)
    text = " ".join(rule.text.replace("{t}", t).replace("{pc}", rule.pc).split())
    path = task.resolved_built(t)
    if path is None:
        return MachineWarning(True, text)
    why = built_problem(path)
    if why is None:
        return MachineWarning(False, f"Not the {rule.pc}: its {path.name} is here with every leg ok, so this run "
                                     f"reads the legs the {rule.pc} built")
    return MachineWarning(True, f"{text} {why}.")
