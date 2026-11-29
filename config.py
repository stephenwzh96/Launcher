"""Loads apps.yaml and tasks.yaml into typed config objects."""
from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

MARCO_DIR = Path(__file__).resolve().parent.parent


def _resolve(token: str) -> str:
    if "/" in token or "\\" in token:
        return str((MARCO_DIR / token).resolve())
    return token


class ProcessConfig(BaseModel):
    cwd: str
    cmd: list[str]
    port: int
    log: str
    health: Literal["tcp", "http"] = "tcp"
    health_path: str = "/"
    env: dict[str, str] = Field(default_factory=dict)

    def resolved_cwd(self) -> Path:
        return (MARCO_DIR / self.cwd).resolve()

    def resolved_cmd(self) -> list[str]:
        return [_resolve(token) for token in self.cmd]


class AppConfig(BaseModel):
    id: str
    label: str
    open_port: int
    group: str = ""  # the page lists dashboards under their group, in the order the groups first appear
    processes: list[ProcessConfig]


def claim_day_rule(rule: str) -> tuple[time, ZoneInfo]:
    """A tasks.yaml `claim_day` ("18:00 America/New_York") as its clock time and time zone; ValueError otherwise."""
    clock, _, zone = rule.partition(" ")
    try:
        return time.fromisoformat(clock), ZoneInfo(zone.strip())
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError(f"claim_day {rule!r} is not 'HH:MM Area/City': {exc}") from None


class RemindConfig(BaseModel):
    """A banner on weekdays when a task has not been started by these times (tasks.yaml `remind`). Only a banner
    while the launcher is open: the task itself is still started by hand (Trend DECISIONS 2026-10-27).

    Two kinds. With `record` (Start of Day): no banner once a run for the day has left its record. With
    `heartbeat` (the IBKR cycle, team review 20 Nov 2026): the cycle's two presses, read from IBKR's heartbeat file:
    its first press not done, or its list waiting for approval and the second press (reminder.cycle_due)."""
    at: list[str]  # "HH:MM" in the task's timezone: the banner shows from the first; Dismiss hides it until the next
    # the file a run for decision date t leaves (relative to Marco/), with {t} for t as YYYY-MM-DD; t is the weekday
    # before today in the task's timezone (Monday's is Friday). No banner once it exists.
    record: str | None = None
    # IBKR's heartbeat file (relative to Marco/; IBKR_HEARTBEAT_FILE there): its last beat names the cycle and how its
    # run ended. The cycle is the task's claim day (its trade day) and `mode`.
    heartbeat: str | None = None
    mode: str = "paper"
    # with `heartbeat`: Start of Day's record for the trade day's decision date t ({t}); no banner until its verdict
    # is GO (before that Start of Day's own reminder stands; on a HOLD there is nothing to press)
    go: str | None = None

    @field_validator("at")
    @classmethod
    def _clock_times(cls, at: list[str]) -> list[str]:
        for text in at:
            time.fromisoformat(text)  # ValueError: not HH:MM
        return at

    @model_validator(mode="after")
    def _one_kind(self) -> "RemindConfig":
        if (self.record is None) == (self.heartbeat is None):
            raise ValueError("remind needs one of record (a run's file) or heartbeat (the IBKR cycle's)")
        return self


AUTO_SWITCH = "auto_start.on"  # in MachineSync: the PC named by `auto.pc` starts tasks by itself only while it exists


def _known_pc(pc: str, field: str) -> str:
    from machine_sync.settings import MACHINES

    if pc not in MACHINES:
        raise ValueError(f"{field} must be one of {MACHINES}, not {pc!r}")
    return pc


class AutoConfig(BaseModel):
    """The task starts by itself on one PC (tasks.yaml `auto`; three-machine design, 20 Nov 2026: the VPS runs the
    day unless another PC has claimed it). On a weekday in the task's timezone, from `at`, when the task is due by
    its reminder's own rules (Start of Day: no record for the day and no run going; the IBKR cycle: Start of Day said
    GO and the first press is not done; never the second press, which follows the approval through IBKR's resume
    task). Only on the PC named `pc`, and only while that PC has the switch file MachineSync\\auto_start.on, made by
    hand once it is ready (D65's readiness list). It starts as a press would: a day another PC has claimed (its "Run
    today here", or a press there) is left to it."""
    pc: str  # the PC that starts the task (machine_sync.settings.MACHINES)
    at: str  # "HH:MM" in the task's timezone

    @field_validator("pc")
    @classmethod
    def _known_pc(cls, pc: str) -> str:
        return _known_pc(pc, "auto.pc")

    @field_validator("at")
    @classmethod
    def _clock_time(cls, at: str) -> str:
        time.fromisoformat(at)  # ValueError: not HH:MM
        return at


class MachineWarnConfig(BaseModel):
    """A start of the task on any PC but `pc` asks first (tasks.yaml `warn_unless_machine`; review, 29 Nov 2026).
    Trend's Start of Day builds the six v1 macro legs only on the VPS (its v1 engine, C:\\V1Engine\\User); on the
    desktop or laptop its v1 panel is refused unless the VPS built that day's legs, and MTFA, MTFB and MTFC all HOLD.
    This PC is the one MachineSync\\machine.txt names. On `pc` itself nothing is asked, so its automatic start and
    its presses go ahead as before (machine_warning.py)."""
    pc: str  # the PC the task belongs on (machine_sync.settings.MACHINES)
    # the warning, for the page's question (which adds "Start anyway?"); {t}: the decision date, {pc}: the PC
    text: str
    # optional: the report `pc`'s run leaves for decision date t (relative to Marco/, {t} as YYYY-MM-DD), which
    # Machine sync brings to the other PCs; its `legs` each have a `status` (Trend's v1 engine report). Once it is
    # here with every leg "ok", a start elsewhere goes ahead with a note kept with the run instead of the question.
    built: str | None = None

    @field_validator("pc")
    @classmethod
    def _known_pc(cls, pc: str) -> str:
        return _known_pc(pc, "warn_unless_machine.pc")


class TaskConfig(BaseModel):
    """A one-shot Start of Day job from tasks.yaml."""
    id: str
    label: str
    description: str = ""
    summary: str = ""  # one line for the page; the description is shown on request
    when: str = ""  # when in the day it runs, as the page's time column shows it ("from 09:30")
    cwd: str
    cmd: list[str]
    expected_minutes: int | None = None
    # optional: a quick command (same cwd) whose output line says what today's run will do; shown before Start
    preview_cmd: list[str] | None = None
    # optional: a JSON file the task keeps current while it runs (schema sod_progress/1, progress.py); relative to
    # Marco/ like cwd, or absolute
    progress_file: str | None = None
    timezone: str | None = None  # the clock of the task's times (ETA, deliver-by, reminders); default this machine's
    remind: RemindConfig | None = None
    # optional: tasks sharing a claim name run on one PC per day; the launcher claims the day on GitHub before the
    # first of them starts (machine_sync/claims.py) and refuses on the other PC
    claim: str | None = None
    # optional, with `claim`: "HH:MM Area/City", the moment a weekday's run is decided. The task then claims the trade
    # day its run belongs to (the weekday after the latest weekday whose HH:MM has passed there) instead of today's
    # date, so a press after midnight stays on the day its run began. Without it: today's date in `timezone`.
    claim_day: str | None = None
    # optional: the button's word once today's run is done (default "Rerun"), for a task whose second press does
    # something else, as the IBKR paper cycle's trades the approved list
    again_label: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    # optional: the task starts by itself on one PC (AutoConfig); needs `claim` (one PC per day) and `remind` (when
    # it is due)
    auto: AutoConfig | None = None
    # optional: a quick read-only command (same cwd; "{day}" is the day its claim holds) whose last output line is a
    # JSON answer on that day's run on whichever PC holds it (elsewhere.py), shown on the other PCs' pages. Without
    # it, a task with `remind.record` is shown from its record and progress file.
    elsewhere_cmd: list[str] | None = None
    # optional: a start (or "Run today here") on any PC but the one named asks first (MachineWarnConfig)
    warn_unless_machine: MachineWarnConfig | None = None

    @field_validator("claim_day")
    @classmethod
    def _claim_day_rule(cls, rule: str | None) -> str | None:
        if rule is not None:
            claim_day_rule(rule)  # ValueError: the rule cannot be read; a wrong day would let both PCs run
        return rule

    @model_validator(mode="after")
    def _auto_needs_claim_and_remind(self) -> "TaskConfig":
        if self.auto and not (self.claim and self.remind):
            raise ValueError("auto needs claim (one PC per day) and remind (when the task is due)")
        return self

    @model_validator(mode="after")
    def _auto_on_its_own_pc(self) -> "TaskConfig":
        if self.auto and self.warn_unless_machine and self.auto.pc != self.warn_unless_machine.pc:
            # nobody is there to answer the question: the automatic start would be refused every day
            raise ValueError(f"auto.pc ({self.auto.pc}) must be warn_unless_machine.pc "
                             f"({self.warn_unless_machine.pc})")
        return self

    def resolved_cwd(self) -> Path:
        return (MARCO_DIR / self.cwd).resolve()

    def resolved_cmd(self) -> list[str]:
        return [_resolve(token) for token in self.cmd]

    def resolved_preview_cmd(self) -> list[str] | None:
        return [_resolve(token) for token in self.preview_cmd] if self.preview_cmd else None

    def resolved_elsewhere_cmd(self, day: str) -> list[str]:
        return [_resolve(token.replace("{day}", day)) for token in self.elsewhere_cmd or []]

    def resolved_progress_file(self) -> Path | None:
        return (MARCO_DIR / self.progress_file).resolve() if self.progress_file else None

    def resolved_record(self, t: str) -> Path | None:
        """The record a run for decision date t (YYYY-MM-DD) leaves, from `remind`."""
        return (MARCO_DIR / self.remind.record.format(t=t)).resolve() if self.remind and self.remind.record else None

    def resolved_heartbeat(self) -> Path | None:
        """IBKR's heartbeat file, from `remind`."""
        return (MARCO_DIR / self.remind.heartbeat).resolve() if self.remind and self.remind.heartbeat else None

    def resolved_go(self, t: str) -> Path | None:
        """Start of Day's record for decision date t, whose verdict gates the cycle's reminder, from `remind`."""
        return (MARCO_DIR / self.remind.go.format(t=t)).resolve() if self.remind and self.remind.go else None

    def resolved_built(self, t: str) -> Path | None:
        """The report the task's own PC leaves for decision date t, from `warn_unless_machine.built`."""
        rule = self.warn_unless_machine
        return (MARCO_DIR / rule.built.replace("{t}", t)).resolve() if rule and rule.built else None


def load_apps(path: Path) -> list[AppConfig]:
    raw = yaml.safe_load(path.read_text())
    return [AppConfig(**item) for item in raw]


def load_tasks(path: Path) -> list[TaskConfig]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text()) or []
    return [TaskConfig(**item) for item in raw]


def check_paths(apps: list[AppConfig], tasks: list[TaskConfig] = ()) -> list[str]:
    """Non-fatal sanity check: flags cwds/executables that don't exist yet
    (e.g. a venv deleted or a folder renamed by an update to that app)."""
    warnings = []
    for a in [*apps, *tasks]:
        for p in getattr(a, "processes", [a]):  # a task is its own single process
            cwd = p.resolved_cwd()
            if not cwd.exists():
                warnings.append(f"[{a.id}] cwd not found: {cwd}")
            first = p.cmd[0]
            if ("/" in first or "\\" in first):
                exe = _resolve(first)
                if not Path(exe).exists():
                    warnings.append(f"[{a.id}] executable not found: {exe}")
    return warnings
