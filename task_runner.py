"""Running the one-shot Start of Day tasks in tasks.yaml: start, stop, progress, and "done today".

Unlike apps, a task ends. Each run writes its own log (logs/tasks/<id>_<time>.log), and the last run of every task
is kept in logs/tasks_state.json, so "done today" and the last result survive a launcher restart. Progress comes
from the log: the latest line containing "== k/n Title"; a task with a progress file (tasks.yaml `progress_file`,
progress.py) adds the time since its last output, its ETA, and whether it has stalled or been abandoned.

Stop asks first: each task runs in its own process group, which Stop sends CTRL_BREAK_EVENT, so a task can record
why it ended (Trend's Start of Day records "stopped" and a FAILED day). Only if it has not ended STOP_GRACE_S
later is it ended by force (taskkill /T /F).

GitHub is no longer a hard dependency of a press (team review, 20 Nov 2026, trade operations 9, architect 3): IBKR's
run lock now refuses a second run of a book in the book's own database, whoever starts it. When GitHub cannot be
asked for the day's claim, a PC that is the day's recorded holder (MachineSync\\daily_claim.json) starts anyway with
a warning on the page; any other PC is refused with an offer to start without the claim, which the page asks about
with a plain warning, and which then records this PC as the day's holder.

A task with `warn_unless_machine` (Start of Day: its v1 legs are built only on the VPS; review, 29 Nov 2026) is
refused on any other PC, before anything is claimed, with an offer the page asks about ("off_machine"), unless the
VPS's report of the legs is already here (machine_warning.py); "Run today here" on such a PC asks the same.
"""
import json
import os
import re
import subprocess
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import machine_warning
import progress
import reminder
from elsewhere import Elsewhere, hold_reason, latest_record, picked_up, read_record, record_view
from config import AUTO_SWITCH, TaskConfig, claim_day_rule
from machine_sync import claims as day_claims
from machine_sync import runlock as sync_lock
from machine_sync import startcheck
from machine_sync.daily import read_claims, record_claim
from machine_sync.settings import MACHINES, Settings, syncthing_folders
from process_control import pid_alive, send_ctrl_break

HERE = Path(__file__).resolve().parent
SYNC_DIR = Path(os.environ.get("USERPROFILE", r"C:\Users\User")) / "MachineSync"
SYNC_WAIT_S = 120  # a sync run takes seconds; its first run on a PC about a minute

PROGRESS = re.compile(r"== (\d+)/(\d+) (.+)")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
TAIL_BYTES = 64_000
SLACK = timedelta(seconds=60)
STOP_GRACE_S = 20
# no window, and a process group of its own, which Stop can send CTRL_BREAK_EVENT without reaching the launcher
START_FLAGS = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
AUTO_TICK_S = 60  # how often the tasks with `auto` are looked at
AUTO_RETRY_S = 300  # an automatic start that could not go ahead (GitHub, not in step) tries again this much later
HOLD_NO_REASON = "the reason is not in its record; see its log"


def _notify(text: str) -> None:
    """Send `text` to Stephen when the launcher's environment names a script that does (LAUNCHER_NOTIFY: a
    PowerShell script taking -Message, e.g. the VPS's C:\\IBC\\send-alert.ps1, which sends it on Telegram). Best
    effort, never waited for."""
    script = os.environ.get("LAUNCHER_NOTIFY")
    if not script:
        return
    try:
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                          script, "-Message", text], creationflags=subprocess.CREATE_NO_WINDOW,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def _aware(text: str) -> datetime:
    """A time from tasks_state.json: naive local before started_utc was kept."""
    out = datetime.fromisoformat(text)
    return out if out.tzinfo else out.astimezone()


def _run_start(run: dict) -> datetime:
    return _aware(run.get("started_utc") or run["started"])


def _tail(path: Path, max_bytes: int = TAIL_BYTES) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(max(0, path.stat().st_size - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _weekday_back(day: date) -> date:
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _next_weekday(day: date) -> date:
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def claim_day(task: TaskConfig, now: datetime) -> str:
    """The day a press at `now` claims (YYYY-MM-DD). With `claim_day` ("18:00 America/New_York"): the trade day of
    the run, the weekday after the latest weekday whose 18:00 New York has passed (IBKR's `default_trade_day`), so
    the paper cycle's presses from its first (16:00 Sydney) until 18:00 New York the next morning share Start of
    Day's day. That is 10:00 Sydney from November to March but 08:00 from April to October (09:00 in the weeks
    between): nothing here assumes the reconcile's time. Otherwise today's date in the task's time zone."""
    if not task.claim_day:
        return now.astimezone(progress.zone(task.timezone)).strftime("%Y-%m-%d")
    clock, zone = claim_day_rule(task.claim_day)
    there = now.astimezone(zone)
    decided = _weekday_back(there.date() - timedelta(days=0 if there.time() >= clock else 1))
    return _next_weekday(decided).isoformat()


def _claim_on_github(task: TaskConfig, day: str, machine: str, take_over: bool,
                     record: list[str] | None = None) -> day_claims.ClaimResult:
    return day_claims.claim(HERE, task.claim, day, machine, take_over=take_over, record=record)


def _prune_on_github() -> None:
    day_claims.prune(HERE)


class TaskRunner:
    def __init__(self, tasks: list[TaskConfig], log_dir: Path, stop_grace_s: float = STOP_GRACE_S,
                 claimer=_claim_on_github, sync_dir: Path = SYNC_DIR, pruner=None, notify=_notify, elsewhere=None):
        self.tasks = {t.id: t for t in tasks}
        # the holder's run of each daily task, for this PC's page when another PC holds the day (elsewhere.py)
        self.elsewhere = elsewhere or Elsewhere()
        self.notify = notify  # (text) -> None: what an automatic start did or could not do, for Stephen
        self.stop_grace_s = stop_grace_s
        self.claimer = claimer  # (task, day, machine, take_over, record=) -> ClaimResult
        # deletes old claims from GitHub after a claimed start, in the background; only beside the real claimer, so a
        # runner with a stand-in claimer (tests) never reaches GitHub
        self.pruner = pruner or (_prune_on_github if claimer is _claim_on_github else (lambda: None))
        self.sync_dir = Path(sync_dir)
        self.refusals: dict[str, str] = {}  # task id -> the PC holding today's claim, after a refused start
        # task id -> what the page may offer after a refused start: "take_over" (another PC holds the day),
        # "start_anyway" (this PC is not in step: allow_unsynced=True), "take_over_anyway" (the other PC may still
        # be running: force_take_over=True)
        # "start_without_claim": GitHub could not be asked and this PC is not the day's recorded holder
        # (without_claim=True)
        # "off_machine": this PC is not the one the task's `warn_unless_machine` names (off_machine=True)
        self.offers: dict[str, str] = {}
        self.reserve_offer: str | None = None  # after a refused reserve: "off_machine" (reserve's off_machine=True)
        self.warnings: dict[str, list[str]] = {}  # task id -> what the last start went ahead despite (the page shows)
        self.run_all_refusal: dict | None = None  # the start that stopped the last Run all, for the page to show
        self.start_lock = threading.Lock()
        self.sync_wait_s = SYNC_WAIT_S
        self.log_dir = log_dir / "tasks"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = log_dir / "tasks_state.json"
        self.procs: dict[str, subprocess.Popen] = {}
        self.lock = threading.Lock()
        self.queue: list[str] = []  # ids still to run in the current "Run all"
        self.runs: dict[str, dict] = {}
        if self.state_path.exists():
            try:
                self.runs = json.loads(self.state_path.read_text())
            except (OSError, ValueError) as exc:  # cut short by a reboot mid-write: start with no history
                print(f"[launcher] WARNING: task state unreadable ({exc}); starting without it")
        # task id -> what its automatic start did on its last day: {"day", "result" (started, left, failed),
        # "detail", "at", "retry_after"}; kept across a launcher restart, so a day is never started twice
        self.auto_path = log_dir / "auto_state.json"
        self.auto: dict[str, dict] = {}
        try:
            self.auto = json.loads(self.auto_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass

    # ----- state -----
    def _save(self) -> None:
        """Written whole, then swapped in: a reboot mid-write never leaves half a file, which the launcher could
        not read at its next start (review, 20 Nov 2026)."""
        part = self.state_path.with_name(self.state_path.name + ".part")
        part.write_text(json.dumps(self.runs, indent=2))
        os.replace(part, self.state_path)

    def _settle(self, task_id: str) -> None:
        """Turn a finished process into done/failed, or stopped when Stop asked it to end. A run whose process this
        launcher did not start (it was restarted mid-run) is followed by its pid; when that ends the result is
        unknown."""
        run = self.runs.get(task_id)
        if not run or run["state"] != "running":
            return
        proc = self.procs.get(task_id)
        if proc is not None:
            code = proc.poll()
            if code is None:
                return
            state = "stopped" if run.get("stopping") else "done" if code == 0 else "failed"
            run.update(state=state, exit_code=code)
            self.procs.pop(task_id)
        elif pid_alive(run["pid"], _run_start(run) + SLACK):
            return
        else:
            run.update(state="stopped" if run.get("stopping") else "unknown")
        run["finished"] = datetime.now().isoformat(timespec="seconds")
        self._save()

    # ----- the day's claim (one daily run per day across the PCs) -----
    def _machine(self) -> str | None:
        try:
            return (self.sync_dir / "machine.txt").read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def _day(self, task: TaskConfig, now: datetime | None = None) -> str:
        return claim_day(task, now or datetime.now(UTC))

    def _sync_cfg(self, machine: str) -> Settings:
        """The sync's view of this PC: home is the folder above MachineSync (in tests, a temp folder)."""
        home = self.sync_dir.parent
        return Settings(home=home, machine=machine,
                        syncthing_folders=syncthing_folders(home, os.environ.get("LOCALAPPDATA")))

    def _task_repos(self, cfg: Settings, task: TaskConfig) -> list[str]:
        return startcheck.task_repos(cfg, str(task.resolved_cwd()), task.resolved_cmd())

    def _check_in_step(self, task: TaskConfig, cfg: Settings) -> str | None:
        """None when this PC is in step, else why not (start anyway: the page asks again and passes allow_unsynced):
        every repo the task uses (and the launcher) is on its default branch, with no Git operation in progress,
        nothing unpushed and nothing split from GitHub (H1; edited tracked files are only a warning:
        _start_warnings); the sync updated the libraries of the task's repos after their last code change (L13)."""
        lines = startcheck.code_problems(cfg, self._task_repos(cfg, task))
        lines += startcheck.libraries_pending(cfg, startcheck.task_repos(cfg, str(task.resolved_cwd()),
                                                                         task.resolved_cmd(), launcher=False))
        if not lines:
            return None
        return (f"{task.label}: this PC is not in step with GitHub's main and the other PCs, so today's run would "
                "use other code or data:\n" + "\n".join(f"- {ln}" for ln in lines)
                + "\nFix that and start again, or start anyway.")

    def _holder_elsewhere(self, task: TaskConfig, machine: str, now: datetime | None = None) -> str | None:
        """The other PC recorded as holding the task's claim today (MachineSync\\daily_claim.json), if any."""
        day = self._day(task, now)
        return next((c["holder"] for c in read_claims(self.sync_dir)
                     if c["claim"] == task.claim and c["day"] == day and c["holder"] != machine), None)

    def _check_peer_idle(self, task: TaskConfig, cfg: Settings) -> str | None:
        """Before a take-over: None unless the sync of the PC holding the day (every other PC when that is not
        known) says it is on (ran within 15 minutes) or running a daily task (fencing: the claim alone cannot stop a
        run that is still going there)."""
        labels = {t.id: t.label for t in self.tasks.values()}
        holder = self._holder_elsewhere(task, cfg.machine)
        now = time.time()
        held = (task.claim, self._day(task)) if holder in cfg.peers and task.claim else None
        busy = {m: startcheck.peer_busy(cfg, now, labels, machine=m, claim=held)
                for m in ([holder] if holder in cfg.peers else cfg.peers)}
        busy = {m: lines for m, lines in busy.items() if lines}
        if not busy:
            return None
        names = " and ".join(f"the {m}" for m in busy)
        if len(busy) == 1:
            found = "; ".join(next(iter(busy.values())))
        else:
            found = "; ".join(f"the {m}: {line}" for m, lines in busy.items() for line in lines)
        return (f"{task.label}: not taken over: {names} may still be running today's daily run: "
                + found + ". Two runs on one day can send duplicate orders. Take over anyway only if "
                f"you have checked that the {'run there' if len(busy) == 1 else 'runs there'} ended (its launcher, "
                "or the execution dashboard).")

    def _start_warnings(self, task: TaskConfig, cfg: Settings) -> list[str]:
        """What a start goes ahead despite, shown with the run: edited tracked files in the task's repos; the other
        PC's newer data in the daily tasks' repos not here yet (M7: up to 5 files, each with why)."""
        warnings = startcheck.edit_warnings(cfg, self._task_repos(cfg, task))
        daily = {r for t in self.tasks.values() if t.claim for r in self._task_repos(cfg, t)}
        running_here = any(self.runs.get(t.id, {}).get("state") == "running" for t in self.tasks.values() if t.claim)
        if waiting := startcheck.data_pending(cfg, daily, time.time(), held_here=running_here):
            warnings.append(waiting)
        return warnings

    @staticmethod
    def _guarded(check, task: TaskConfig, cfg: Settings) -> str | None:
        """A start check that failed to run refuses (the page then offers to go ahead anyway), never crashes."""
        try:
            return check(task, cfg)
        except Exception as err:  # noqa: BLE001 - a check must not take the launcher's start down
            return f"{task.label}: could not check this ({type(err).__name__}: {err})."

    def _check_claim(self, task: TaskConfig, take_over: bool, machine: str,
                     record: list[str] | None = None, without_claim: bool = False) -> str | None:
        """None when this PC holds today's claim for the task (claiming it now if nobody does), else why not. GitHub
        unreachable: None when this PC is the day's recorded holder, or when the person chose to start without the
        claim (both with a warning for the page); else refused with that offer."""
        day = self._day(task)
        res = self.claimer(task, day, machine, take_over, record=record)
        if res.ok:
            record_claim(self.sync_dir, task.claim, day, machine, res.at or datetime.now().isoformat(timespec="seconds"))
            return None
        if res.holder:
            self.refusals[task.id] = res.holder
            self.offers[task.id] = "take_over"
            record_claim(self.sync_dir, task.claim, day, res.holder, res.at or "")
            when = f" at {res.at[11:16]}" if res.at and len(res.at) >= 16 else ""
            return (f"{task.label} for {day} was already started on {res.holder}{when}. "
                    "Use Take over only if that run has ended or that PC is off.")
        at = datetime.now().isoformat(timespec="seconds")
        if self._recorded_holder(task, day, machine):
            self._warn(task.id, f"GitHub could not be reached ({res.error}), so the day's claim was not checked "
                                f"there: started on this PC's own record that it holds {day} "
                                "(MachineSync\\daily_claim.json). IBKR's run lock still refuses a second run of the book.")
            return None
        if without_claim:
            record_claim(self.sync_dir, task.claim, day, machine, at)  # this PC's run of the day, as far as it knows
            self._warn(task.id, f"Started without the day's claim: GitHub could not be reached ({res.error}). "
                                f"Check that {self._peers(machine)} is running {day}'s daily tasks.")
            return None
        self.offers[task.id] = "start_without_claim"
        return (f"{task.label}: could not check GitHub for {day}'s claim ({res.error}), and this PC has no record "
                f"of holding it; not started. Start without the claim only if {self._peers(machine)} is running "
                f"{day}'s daily tasks: IBKR's run lock refuses a second run of the book on its database, but "
                "nothing stops a second Start of Day on another PC.")

    def _check_machine(self, task: TaskConfig, machine: str | None, confirmed: bool, day: str | None = None,
                       action: str = "Started") -> str | None:
        """None when the task may start on this PC (tasks.yaml `warn_unless_machine`, machine_warning.check): on the
        PC it names; elsewhere with a note kept with the run once that PC's report for the day is here; elsewhere
        after the person said yes (`confirmed`: a warning kept with the run, and on the console). Else the warning,
        for the page to ask about. With `day` ("Run today here" or a later day: action "Reserved"), that day's, and
        nothing is kept for a run."""
        found = machine_warning.check(task, machine, day or self._day(task))
        if found is None:
            return None
        here = f"the {machine}" if machine else "this PC"
        if not found.confirm:
            if day is None:
                self._warn(task.id, found.text)
            return None
        if confirmed:
            if day is None:
                self._warn(task.id, f"{action} on {here} after the warning: {found.text}")
            print(f"[launcher] WARNING: {task.label}: {action.lower()} on {here}, not the "
                  f"{task.warn_unless_machine.pc}, after the warning: {found.text}")
            return None
        pc = task.warn_unless_machine.pc
        if not machine:
            return f"This PC has no name (MachineSync\\machine.txt is missing), so it is not the {pc}. {found.text}"
        return f"This PC is the {machine}, not the {pc}. {found.text}"

    def _recorded_holder(self, task: TaskConfig, day: str, machine: str) -> bool:
        return any(c["claim"] == task.claim and c["day"] == day and c["holder"] == machine
                   for c in read_claims(self.sync_dir))

    def _warn(self, task_id: str, text: str) -> None:
        self.warnings.setdefault(task_id, []).append(text)

    @staticmethod
    def _peers(machine: str) -> str:
        """The other PCs, for a sentence: "neither the laptop nor the vps"."""
        return "neither " + " nor ".join(f"the {m}" for m in MACHINES if m != machine)

    def _held_elsewhere(self, task: TaskConfig, now: datetime) -> bool:
        day, machine = self._day(task, now), self._machine()
        return any(c["claim"] == task.claim and c["day"] == day and c["holder"] != machine
                   for c in read_claims(self.sync_dir))

    # ----- a day without a press: the automatic start, and "Run today here" -----
    def auto_armed(self, task: TaskConfig) -> bool:
        """This PC is the one the task's `auto` names, and its switch (MachineSync\\auto_start.on) is on."""
        return bool(task.auto) and self._machine() == task.auto.pc and (self.sync_dir / AUTO_SWITCH).exists()

    def auto_tick(self, now: datetime | None = None) -> list[str]:
        """One look at the tasks with `auto` (config.AutoConfig): start each one due now on this PC, as a press
        would (the day's claim, the start checks). A day another PC holds is left to it; a start refused for another
        reason (GitHub unreachable, this PC not in step) tries again AUTO_RETRY_S later and is never forced. Returns
        one line per thing done, also kept in logs/auto.log and sent with self.notify."""
        now = now or datetime.now(UTC)
        said = []
        for task_id, task in self.tasks.items():
            if not self.auto_armed(task):
                continue
            day = self._day(task, now)
            last = self.auto.get(task_id) or {}
            if last.get("day") == day and (last.get("result") in ("started", "left")
                                           or now.timestamp() < float(last.get("retry_after") or 0)):
                continue
            with self.lock:
                self._settle(task_id)
                running = self.runs.get(task_id, {}).get("state") == "running"
            prog = progress.read(task.resolved_progress_file())
            due = reminder.due(task, now, running, prog, day=day, at=[task.auto.at])
            if not due or due.get("stage") == "approval":  # the second press follows the approval (IBKR resume task)
                continue
            if holder := self._holder_elsewhere(task, task.auto.pc, now):
                said.append(self._auto_record(task, day, "left", f"{day} is the {holder}'s: not started here", now))
                continue
            err = self.start(task_id)
            local = now.astimezone(progress.zone(task.timezone))
            holder = self.refusals.get(task_id)
            if err is not None:  # nobody pressed: no offer (start anyway, take over, without the claim) is left for
                with self.lock:  # the page to show next to the task (review, 21 Nov 2026)
                    self.offers.pop(task_id, None)
                    self.warnings.pop(task_id, None)
                    self.refusals.pop(task_id, None)
            if err is None:
                said.append(self._auto_record(task, day, "started", f"started by itself at {local:%H:%M}", now))
            elif holder:
                said.append(self._auto_record(task, day, "left", f"{day} is the {holder}'s: not started here", now))
            else:
                first = last.get("day") != day or last.get("result") != "failed"
                said.append(self._auto_record(task, day, "failed", f"could not start by itself at {local:%H:%M}, "
                                              f"tries again in {AUTO_RETRY_S // 60} minutes: {err}", now,
                                              retry=True, tell=first))
        return said

    def _auto_record(self, task: TaskConfig, day: str, result: str, detail: str, now: datetime,
                     retry: bool = False, tell: bool = True) -> str:
        local = now.astimezone(progress.zone(task.timezone))
        entry = {"day": day, "result": result, "detail": detail, "at": local.isoformat(timespec="seconds")}
        if retry:
            entry["retry_after"] = now.timestamp() + AUTO_RETRY_S
        with self.lock:
            self.auto[task.id] = entry
            part = self.auto_path.with_name(self.auto_path.name + ".part")
            part.write_text(json.dumps(self.auto, indent=1), encoding="utf-8")
            os.replace(part, self.auto_path)
        line = f"{task.label} on the {task.auto.pc}: {detail}"
        with open(self.auto_path.with_name("auto.log"), "a", encoding="utf-8") as log:
            log.write(f"{local:%Y-%m-%d %H:%M:%S} {line}\n")
        if tell:
            try:
                self.notify(line)
            except Exception:  # noqa: BLE001 - a message that cannot be sent never stops the start
                pass
        return line

    def start_auto(self, every_s: float = AUTO_TICK_S) -> bool:
        """Look at the tasks with `auto` every `every_s` seconds, in the background (app.py, at start). False when no
        task has `auto`."""
        if not any(t.auto for t in self.tasks.values()):
            return False

        def loop() -> None:
            while True:
                try:
                    self.auto_tick()
                except Exception as err:  # noqa: BLE001 - the next look tries again
                    print(f"[launcher] WARNING: automatic start: {type(err).__name__}: {err}")
                time.sleep(every_s)

        threading.Thread(target=loop, daemon=True).start()
        return True

    def _day_task(self) -> TaskConfig | None:
        """The daily task whose day "today" means: the first with a claim and no `claim_day` rule (Start of Day: the
        date in its timezone). The IBKR cycle's presses claim the same day from its first press (about 15:00) until
        18:00 New York the next morning; before about 10:00 Sydney its day is still the night before's, which
        reserving and the page's "whose day" leave alone (review, 21 Nov 2026)."""
        claimed = [t for t in self.tasks.values() if t.claim]
        return next((t for t in claimed if not t.claim_day), claimed[0] if claimed else None)

    def reserve(self, day: str | None = None, now: datetime | None = None,
                off_machine: bool = False) -> tuple[str | None, str]:
        """"Run today here", or a later day: claim the daily tasks' day (Start of Day's: _day_task) for this PC without
        starting anything, so a PC that starts them by itself (`auto`) leaves that day to this one. On a PC that is
        not the one Start of Day's `warn_unless_machine` names, refused with that warning first (self.reserve_offer
        "off_machine"; off_machine=True: the person said yes). Returns (why not, or None; the day)."""
        now = now or datetime.now(UTC)
        self.reserve_offer = None
        task = self._day_task()
        if task is None:
            return "no task here is a daily task (tasks.yaml claim)", day or ""
        today = self._day(task, now)
        day = day or today
        try:
            date.fromisoformat(day)
        except ValueError:
            return f"{day!r} is not a date (YYYY-MM-DD)", day
        if day < today:
            return f"{day} has passed", day
        machine = self._machine()
        if not machine:
            return f"this PC has no sync tool installed ({self.sync_dir}\\machine.txt is missing)", day
        if refused := self._check_machine(task, machine, off_machine, day=day, action="Reserved"):
            self.reserve_offer = "off_machine"  # nothing claimed: the page asks, then reserves with off_machine
            return refused, day
        res = self.claimer(task, day, machine, False, record=[f"reserved by hand on {machine}: nothing started"])
        if res.ok:
            # the code freeze (machine_sync.daily.code_frozen) runs from the claim's time: from the day itself, for a
            # later day
            at = res.at or datetime.now().isoformat(timespec="seconds")
            record_claim(self.sync_dir, task.claim, day, machine, max(at, f"{day}T00:00:00"))
            return None, day
        if res.holder:
            record_claim(self.sync_dir, task.claim, day, res.holder, res.at or "")
            if res.holder == machine:
                return None, day
            return (f"{day} is already the {res.holder}'s. To run it here instead, press Start and take it over once "
                    "the run there has ended (or that PC is off).", day)
        return f"could not reach GitHub ({res.error}): nothing reserved", day

    def day_holder(self, now: datetime | None = None) -> dict | None:
        """The daily tasks' day (Start of Day's: _day_task) as this PC last saw it: {"day", "holder" (None: nobody
        yet), "here" (this PC)}."""
        now = now or datetime.now(UTC)
        task = self._day_task()
        if task is None:
            return None
        day, machine = self._day(task, now), self._machine()
        holder = next((c["holder"] for c in read_claims(self.sync_dir)
                       if c["claim"] == task.claim and c["day"] == day), None)
        return {"day": day, "holder": holder, "here": machine}

    # ----- actions -----
    def start(self, task_id: str, take_over: bool = False, allow_unsynced: bool = False,
              force_take_over: bool = False, without_claim: bool = False, off_machine: bool = False) -> str | None:
        """Starts the task unless it is already running, or (a task with `warn_unless_machine`) this PC is not the
        one it names and that PC's report for the day is not here (off_machine, the person's yes, starts it anyway;
        asked first, before the sync lock and the claim), or (a task with `claim`) another PC holds today's claim, or
        this PC is not in step (a repo the task uses is off its default branch, has edited tracked files, commits
        not on GitHub or is split from it: allow_unsynced starts it anyway). A take-over is refused while the other
        PC's sync says it is on or running a daily task (force_take_over, a second confirmation, overrides it). GitHub
        unreachable: the day's recorded holder starts with a warning; another PC needs without_claim. A
        daily task starts only between sync runs (MachineSync\\run.lock, held while claiming and starting), so the
        next sync run already sees it running. The claim goes to GitHub outside self.lock: the page's status stays
        live meanwhile. Returns an error message on failure, else None; self.offers says what the page may offer
        next."""
        task = self.tasks[task_id]
        with self.start_lock:  # one start at a time (the page and a Run all)
            with self.lock:
                self._settle(task_id)
                self.refusals.pop(task_id, None)
                self.offers.pop(task_id, None)
                self.warnings.pop(task_id, None)
                if self.runs.get(task_id, {}).get("state") == "running":
                    return f"{task.label} is already running"
            machine = self._machine()
            if task.claim and not machine:
                return (f"{task.label}: this PC has no sync tool installed ({self.sync_dir}\\machine.txt is missing), "
                        "so it cannot check that the other PC has not started today's run; not started.")
            # first: the person may say no, and nothing is claimed or waited for meanwhile
            if refused := self._check_machine(task, machine, off_machine):
                self.offers[task_id] = "off_machine"
                return refused
            if not task.claim:
                with self.lock:
                    return self._spawn(task_id, task, self.warnings.get(task_id))
            if not sync_lock.acquire(self.sync_dir, wait_s=self.sync_wait_s):
                pid = sync_lock.holder_pid(self.sync_dir)
                return (f"{task.label}: this PC's sync is busy (MachineSync\\run.lock"
                        f"{f', process {pid}' if pid else ''}) and did not finish in {self.sync_wait_s:.0f} s; "
                        "not started. Try again in a minute.")
            try:
                try:
                    cfg = self._sync_cfg(machine)
                except ValueError as err:  # machine.txt names no known PC (settings.MACHINES)
                    return f"{task.label}: {self.sync_dir}\\machine.txt is not right ({err}); not started."
                if not allow_unsynced and (refused := self._guarded(self._check_in_step, task, cfg)):
                    self.offers[task_id] = "start_anyway"
                    return refused
                if take_over and not force_take_over and (refused := self._guarded(self._check_peer_idle, task, cfg)):
                    self.offers[task_id] = "take_over_anyway"
                    return refused
                try:
                    warnings = self._start_warnings(task, cfg)
                except Exception as err:  # noqa: BLE001 - a warning that cannot be worked out is itself one
                    warnings = [f"could not check for edited files ({type(err).__name__}: {err})"]
                self.warnings[task_id] = [*self.warnings.get(task_id, []), *warnings]  # after the machine's note
                try:  # into the claim: the code it runs on
                    record = startcheck.code_record(cfg, self._task_repos(cfg, task))
                except Exception as err:  # noqa: BLE001 - the record is for later reading: never stops a start
                    record = [f"heads unavailable ({type(err).__name__}: {err})"]
                if refused := self._check_claim(task, take_over, machine, record, without_claim):
                    return refused
                with self.lock:  # the claim may have added a warning (GitHub unreachable)
                    failed = self._spawn(task_id, task, self.warnings.get(task_id))
            finally:
                sync_lock.release(self.sync_dir)
            if failed is None:  # housekeeping on GitHub: never on the start's path, never under run.lock
                threading.Thread(target=self._prune, daemon=True).start()
            return failed

    def _prune(self) -> None:
        try:
            self.pruner()
        except Exception:  # noqa: BLE001 - best effort: the next claimed start prunes again
            pass

    def _spawn(self, task_id: str, task: TaskConfig, warnings: list[str] | None = None) -> str | None:
        """Start the task's process (self.lock held). warnings: what the start went ahead despite (kept with the
        run for the page)."""
        now = datetime.now()
        log_path = self.log_dir / f"{task_id}_{now:%Y%m%d-%H%M%S}.log"
        env = {**os.environ, "PYTHONUNBUFFERED": "1", **task.env}
        try:
            with open(log_path, "w", encoding="utf-8") as log_file:
                proc = subprocess.Popen(
                    task.resolved_cmd(),
                    cwd=str(task.resolved_cwd()),
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=START_FLAGS,
                    env=env,
                )
        except OSError as e:
            return f"{task.label}: failed to start ({e})"
        self.procs[task_id] = proc
        self.runs[task_id] = {
            "state": "running",
            "started": now.isoformat(timespec="seconds"),
            "started_utc": now.astimezone(UTC).isoformat(timespec="seconds"),
            "finished": None,
            "exit_code": None,
            "pid": proc.pid,
            "log": log_path.name,
        }
        if warnings:
            self.runs[task_id]["warnings"] = list(warnings)
        self._save()
        return None

    def stop(self, task_id: str) -> None:
        """Asks the run to end (CTRL_BREAK_EVENT to its process group), and ends it by force if it is still going
        STOP_GRACE_S later. Returns at once; the row shows Stopping meanwhile."""
        with self.lock:
            self.queue.clear()  # stopping one task also ends a "Run all"
            run = self.runs.get(task_id)
            if not run or run["state"] != "running" or run.get("stopping"):
                return
            run["stopping"] = datetime.now().isoformat(timespec="seconds")
            self._save()
            args = (task_id, run["pid"], self.procs.get(task_id), _run_start(run) + SLACK)
        threading.Thread(target=self._stop, args=args, daemon=True).start()

    def _stop(self, task_id: str, pid: int, proc: subprocess.Popen | None, created_by: datetime) -> None:
        def ended() -> bool:
            return proc.poll() is not None if proc else not pid_alive(pid, created_by)

        asked = send_ctrl_break(pid)
        deadline = time.monotonic() + self.stop_grace_s
        while asked and not ended() and time.monotonic() < deadline:
            time.sleep(0.25)
        forced = not ended()
        if forced:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            if proc:
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    pass
        with self.lock:
            run = self.runs.get(task_id)
            if not run or run.get("pid") != pid:  # a newer run has started meanwhile
                return
            # asked: it ended within the grace time; forced: it did not; killed: it could not be asked
            run["stop"] = "asked" if not forced else "forced" if asked else "killed"
            if run["state"] == "running":
                run.update(
                    state="stopped",
                    finished=datetime.now().isoformat(timespec="seconds"),
                    exit_code=proc.poll() if proc else None,
                )
                self.procs.pop(task_id, None)
            self._save()

    def run_all(self) -> list[str]:
        """Runs, in tasks.yaml order, every task not yet done today; stops at the first one that does not finish
        done. Returns the ids queued."""
        with self.lock:
            if self.queue:
                return list(self.queue)
            self.queue = [t for t in self.tasks if not self._done_today(t)]
            queued = list(self.queue)
        threading.Thread(target=self._drain, daemon=True).start()
        return queued

    def _drain(self) -> None:
        while True:
            with self.lock:
                if not self.queue:
                    return
                task_id = self.queue[0]
            if refused := self.start(task_id):  # the page shows it as for a single start, with its offer
                with self.lock:
                    seq = (self.run_all_refusal or {}).get("seq", 0) + 1
                    self.run_all_refusal = {"seq": seq, "task_id": task_id, "errors": [refused],
                                            "offer": self.offers.get(task_id),
                                            "claimed_by": self.refusals.get(task_id)}
                break
            while True:
                time.sleep(2)
                with self.lock:
                    self._settle(task_id)
                    state = self.runs[task_id]["state"]
                if state != "running":
                    break
            with self.lock:
                if state != "done" or not self.queue:
                    self.queue.clear()
                    return
                self.queue.pop(0)
        with self.lock:
            self.queue.clear()

    # ----- views -----
    def _done_today(self, task_id: str) -> bool:
        run = self.runs.get(task_id)
        return bool(run and run["state"] == "done" and run["started"][:10] == datetime.now().date().isoformat())

    def log_text(self, task_id: str, lines: int = 300) -> str:
        run = self.runs.get(task_id)
        if not run:
            return ""
        return "\n".join(_tail(self.log_dir / run["log"]).splitlines()[-lines:])

    def reminders(self, previews: dict[str, str], now: datetime | None = None) -> list[dict]:
        """The reminders due now (reminder.py), for tasks with `remind`: Start of Day's, and the IBKR cycle's presses;
        `previews`: each task's preview line, for its latest start."""
        now = now or datetime.now(UTC)
        out = []
        with self.lock:
            for task_id, task in self.tasks.items():
                if not task.remind or (task.claim and self._held_elsewhere(task, now)):
                    continue  # the other PC runs today's daily tasks: no nagging here
                self._settle(task_id)
                running = self.runs.get(task_id, {}).get("state") == "running"
                prog = progress.read(task.resolved_progress_file())
                if due := reminder.due(task, now, running, prog, previews.get(task_id, ""), day=self._day(task, now)):
                    out.append(due)
        return out

    def _progress(self, task: TaskConfig, run: dict, now: datetime) -> dict | None:
        """The task's progress file, seen at `now`, when it is this run's: started while this run was going."""
        p = progress.read(task.resolved_progress_file())
        began = progress.when(p.get("started_utc")) if p else None
        if began is None:
            return None
        end = _aware(run["finished"]) if run.get("finished") else now
        if not _run_start(run) - SLACK <= began <= end:
            return None
        return progress.view(p, now, progress.zone(task.timezone))

    @staticmethod
    def _hold(task: TaskConfig, run: dict, prog: dict | None) -> str | None:
        """Why this PC's own Start of Day run held, for the page's "HOLD at HH:MM: <why>" in place of "Failed at step
        ..." (review, 29 Nov 2026: an exit-2 run showed no verdict; refused v1 legs now hold all three products,
        Trend DECISIONS 2026-11-29). Its record for the run's decision date (the run's progress file's, else the
        weekday before the start) says HOLD and was written during the run: exit 2, or exit 1 when the cycle failed
        after writing it. Exit 2 without such a record is still Trend's HOLD. None for any other run, or a task
        without `remind.record`."""
        if run.get("state") != "failed" or not (task.remind and task.remind.record):
            return None
        began = _run_start(run)
        t = (prog or {}).get("decision_date") or reminder.decision_date(
            began.astimezone(progress.zone(task.timezone)).date()).isoformat()
        doc = read_record(task, t) or {}
        written = progress.when(doc.get("finished"))
        ended = _aware(run["finished"]) if run.get("finished") else datetime.now(UTC)
        if (written and began - SLACK <= written <= ended + SLACK
                and str(doc.get("verdict") or "").upper() == "HOLD"):
            return hold_reason(doc) or HOLD_NO_REASON
        return HOLD_NO_REASON if run.get("exit_code") == 2 else None

    def _today_here(self, task: TaskConfig, today: date, now: datetime, machine: str | None) -> dict:
        """What today's day says on this PC, beside its own last run (10 Dec 2026: the page showed Start of Day
        "Failed" after its clones were rerun and delivered, and the IBKR cycle as a raw log line for hours):
        - `record`: Start of Day's record for today's decision date (elsewhere.record_view), whoever wrote it;
        - `cycle`: the IBKR cycle of today's trade day from its database (elsewhere.from_cycle), with `books`, the
          trade files its run picked up (IBKR's ingest markers)."""
        out: dict = {"record": None, "cycle": None, "last": None}
        t = reminder.decision_date(today).isoformat()
        if task.remind and task.remind.record:
            doc = read_record(task, t)
            if doc:
                out["record"] = {**record_view(doc, task), "t": t}
            else:  # nothing for today yet: the newest day any PC ran, for "Last done"
                out["last"] = latest_record(task, t)
        if task.elsewhere_cmd:
            day = self._day(task, now)
            view = self.elsewhere.view(task, day, today, machine or "this PC", now)
            if view and view.get("state") != "todo":
                dt = reminder.decision_date(date.fromisoformat(day)).isoformat()
                out["cycle"] = {**view, "books": picked_up(task, dt), "t": dt}
            else:  # no cycle for today yet: the newest night any PC ran, for "Last done"
                out["last"] = self.elsewhere.last_cycle(task, day)
        return out

    def status(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        out = []
        machine = self._machine()
        with self.lock:
            for task_id, task in self.tasks.items():
                self._settle(task_id)
                run = self.runs.get(task_id)
                item = {
                    "id": task_id,
                    "label": task.label,
                    "description": task.description,
                    "summary": task.summary,
                    "when": task.when,
                    "expected_minutes": task.expected_minutes,
                    "has_preview": bool(task.preview_cmd),
                    "done_today": self._done_today(task_id),
                    "again_label": task.again_label,
                    "queued": task_id in self.queue[1:],
                    "run": None,
                    # the task's automatic start: on which PC, from when, whether this PC is the one and switched on,
                    # and what it did on its last day
                    "auto": {"pc": task.auto.pc, "at": task.auto.at, "armed": self.auto_armed(task),
                             "last": self.auto.get(task_id)} if task.auto else None,
                    # another PC holds today's day: its run of this task, which the page shows instead of this PC's
                    # own history (Stephen, 23 Nov 2026; elsewhere.py)
                    "elsewhere": None,
                }
                holder = self._holder_elsewhere(task, machine, now) if task.claim else None
                today = now.astimezone(progress.zone(task.timezone)).date()
                if holder:
                    item["elsewhere"] = self.elsewhere.view(task, self._day(task, now), today, holder, now)
                else:
                    item.update(self._today_here(task, today, now, machine))
                if run:
                    text = _tail(self.log_dir / run["log"])
                    steps = PROGRESS.findall(text)
                    lines = [ln for ln in text.splitlines() if ln.strip()]
                    prog = self._progress(task, run, now)
                    item["run"] = {
                        **{k: run[k] for k in ("state", "started", "finished", "exit_code")},
                        "stopping": bool(run.get("stopping")) and run["state"] == "running",
                        "stop": run.get("stop"),  # how a stopped run ended: asked, forced or killed
                        "step": {"k": int(steps[-1][0]), "n": int(steps[-1][1]), "title": steps[-1][2].strip()}
                        if steps
                        else None,
                        "last_line": ANSI.sub("", lines[-1])[-300:] if lines else "",  # IBKR's coloured log
                        "progress": prog,
                        "warnings": run.get("warnings") or [],  # what its start went ahead despite
                        "hold": self._hold(task, run, prog),  # a Start of Day that held: why (None otherwise)
                    }
                    if prog and prog["step"]:  # the file is newer than the log's last step line
                        item["run"]["step"] = prog["step"]
                out.append(item)
            running_all = bool(self.queue)
            refusal = dict(self.run_all_refusal) if self.run_all_refusal else None
        return {"running_all": running_all, "stop_grace_s": self.stop_grace_s, "tasks": out,
                "run_all_refusal": refusal, "day": self.day_holder(now)}
