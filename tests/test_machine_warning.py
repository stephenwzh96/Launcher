"""A start on a PC that is not the one a task belongs on asks first (tasks.yaml `warn_unless_machine`; review, 29 Nov
2026): Start of Day's v1 legs are built only on the VPS, so on the desktop or laptop all three products HOLD unless
the VPS built the day's legs. Run from the launcher folder: .venv\\Scripts\\python.exe -m unittest discover tests"""
import json
import shutil
import sys
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from pydantic import ValidationError

import machine_warning
from config import AUTO_SWITCH, AutoConfig, MachineWarnConfig, RemindConfig, TaskConfig, load_tasks
from machine_sync.claims import ClaimResult
from machine_sync.daily import read_claims
from reminder import decision_date
from task_runner import TaskRunner

SYD = ZoneInfo("Australia/Sydney")
MONDAY = "2026-11-23"  # its Start of Day decides Friday 20 Nov
LEGS = ("GR", "INF", "TOT", "MP2Y", "RISK", "REER")
TEXT = ("The v1 legs are built only on the VPS. On this PC all three products will HOLD unless the VPS has built "
        "today's legs (Trend's data/indicators/v1/engine_{t}.json).")


class FakeClaimer:
    def __init__(self, result: ClaimResult | None = None) -> None:
        self.result, self.calls = result, []

    def __call__(self, task, day, machine, take_over, record=None):
        self.calls.append({"day": day, "machine": machine, "take_over": take_over})
        if self.result is None:
            raise AssertionError("no claim expected")
        return self.result


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="machinewarn-"))
        self.sync_dir = self.tmp / "MachineSync"
        self.sync_dir.mkdir()
        self.legs = self.tmp / "v1"
        self.legs.mkdir()
        self.runners: list[TaskRunner] = []

    def tearDown(self) -> None:
        for r in self.runners:
            for proc in r.procs.values():
                proc.wait(timeout=30)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def machine(self, name: str) -> None:
        (self.sync_dir / "machine.txt").write_text(f"{name}\n")

    def sod(self, **kw) -> TaskConfig:
        fields = {"claim": "daily", "timezone": "Australia/Sydney",
                  "remind": RemindConfig(at=["11:00"], record=str(self.tmp / "sod_{t}.json")),
                  "warn_unless_machine": MachineWarnConfig(pc="vps", text=TEXT,
                                                           built=str(self.legs / "engine_{t}.json"))}
        return TaskConfig(id="sod", label="MTFA Start of Day", cwd=".", cmd=[sys.executable, "-c", "pass"],
                          **{**fields, **kw})

    def report(self, t: str, status: dict | None = None, **extra) -> Path:
        """Trend's v1 engine report for t (tools/v1_engine.py): every leg's status."""
        legs = {x: {"status": "ok"} for x in LEGS} if status is None else status
        path = self.legs / f"engine_{t}.json"
        path.write_text(json.dumps({"t": t, "legs": legs, "jpmaqs_modules_loaded": [], **extra}), encoding="utf-8")
        return path

    def runner(self, claimer, *tasks) -> TaskRunner:
        r = TaskRunner(list(tasks) or [self.sod()], self.tmp / "logs", claimer=claimer, sync_dir=self.sync_dir,
                       pruner=lambda: None, notify=lambda text: None)
        self.runners.append(r)
        return r

    @staticmethod
    def today_t() -> str:
        """The decision date of a press now (Start of Day's day is today's date in Sydney)."""
        return decision_date(datetime.now(SYD).date()).isoformat()


class DecisionTest(Case):
    """machine_warning.check: the VPS is never asked; another PC is, until the VPS's report for t is here."""

    def test_the_vps_is_never_asked(self) -> None:
        self.assertIsNone(machine_warning.check(self.sod(), "vps", MONDAY))
        self.report("2026-11-20", {"TOT": {"status": "failed"}})  # not even when its own legs failed: that is a HOLD
        self.assertIsNone(machine_warning.check(self.sod(), "vps", MONDAY))

    def test_another_pc_must_confirm_while_the_report_is_not_here(self) -> None:
        for pc in ("desktop", "laptop", None):
            found = machine_warning.check(self.sod(), pc, MONDAY)
            self.assertTrue(found.confirm, pc)
            self.assertIn("The v1 legs are built only on the VPS. On this PC all three products will HOLD", found.text)
            self.assertIn("data/indicators/v1/engine_2026-11-20.json", found.text)  # Monday decides Friday
            self.assertTrue(found.text.endswith("This PC has no engine_2026-11-20.json yet."), found.text)

    def test_another_pc_with_the_report_and_every_leg_ok_gets_a_note_only(self) -> None:
        """The run there reads the very legs the VPS built: no question, which would teach a click-through; a note
        with the run says where its legs came from."""
        self.report("2026-11-20")
        found = machine_warning.check(self.sod(), "desktop", MONDAY)
        self.assertFalse(found.confirm)
        self.assertEqual(found.text, "Not the vps: its engine_2026-11-20.json is here with every leg ok, so this run "
                                     "reads the legs the vps built")

    def test_a_report_for_another_day_does_not_count(self) -> None:
        self.report("2026-11-19")
        self.assertTrue(machine_warning.check(self.sod(), "desktop", MONDAY).confirm)

    def test_a_report_with_a_leg_not_ok_still_asks_and_says_which(self) -> None:
        self.report("2026-11-20", {**{x: {"status": "ok"} for x in LEGS}, "TOT": {"status": "failed: Norgate"}})
        found = machine_warning.check(self.sod(), "desktop", MONDAY)
        self.assertTrue(found.confirm)
        self.assertIn("has legs that are not ok: TOT failed: Norgate.", found.text)

    def test_a_report_that_cannot_be_read_lists_no_legs_or_loaded_jpmaqs_still_asks(self) -> None:
        path = self.legs / "engine_2026-11-20.json"
        path.write_text("{half a file", encoding="utf-8")
        self.assertIn("cannot be read", machine_warning.check(self.sod(), "laptop", MONDAY).text)
        self.report("2026-11-20", {})
        self.assertIn("lists no legs", machine_warning.check(self.sod(), "laptop", MONDAY).text)
        self.report("2026-11-20", jpmaqs_modules_loaded=["macrosynergy.download"])
        found = machine_warning.check(self.sod(), "laptop", MONDAY)
        self.assertTrue(found.confirm)
        self.assertIn("loaded JPMaQS modules", found.text)

    def test_without_built_another_pc_always_asks(self) -> None:
        task = self.sod().model_copy(update={"warn_unless_machine": MachineWarnConfig(pc="vps", text="Only {pc}: {t}.")})
        found = machine_warning.check(task, "desktop", MONDAY)
        self.assertEqual((found.confirm, found.text), (True, "Only vps: 2026-11-20."))

    def test_a_task_without_the_field_is_never_asked(self) -> None:
        plain = TaskConfig(id="x", label="x", cwd=".", cmd=["x"])
        self.assertIsNone(machine_warning.check(plain, "desktop", MONDAY))


class StartTest(Case):
    """TaskRunner.start: refused on another PC before anything is claimed, with the page's offer."""

    def test_the_vps_starts_as_before(self) -> None:
        self.machine("vps")
        claimer = FakeClaimer(ClaimResult(True, "vps", "2026-11-23T09:30:00"))
        r = self.runner(claimer)
        self.assertIsNone(r.start("sod"))
        self.assertEqual(r.runs["sod"]["state"], "running")
        self.assertNotIn("warnings", r.runs["sod"])
        self.assertEqual(len(claimer.calls), 1)

    def test_another_pc_is_refused_before_the_claim_then_starts_once_confirmed(self) -> None:
        self.machine("desktop")
        r = self.runner(FakeClaimer())  # any claim before the answer fails the test
        err = r.start("sod")
        self.assertTrue(err.startswith("This PC is the desktop, not the vps. The v1 legs are built only on the VPS."),
                        err)
        self.assertIn(f"engine_{self.today_t()}.json", err)
        self.assertEqual(r.offers["sod"], "off_machine")
        self.assertNotIn("sod", r.runs)
        self.assertFalse((self.sync_dir / "run.lock").exists())  # never waited for the sync either

        r.claimer = FakeClaimer(ClaimResult(True, "desktop", "2026-11-23T10:05:00"))
        with mock.patch("builtins.print") as console:
            self.assertIsNone(r.start("sod", off_machine=True))
        self.assertEqual(r.runs["sod"]["state"], "running")
        noted = r.runs["sod"]["warnings"]
        self.assertTrue(noted[0].startswith("Started on the desktop after the warning: The v1 legs are built only"))
        self.assertTrue(any("[launcher] WARNING: MTFA Start of Day: started on the desktop, not the vps" in str(c.args)
                            for c in console.call_args_list))  # loud on the launcher's console too
        shown = {t["id"]: t for t in r.status()["tasks"]}["sod"]["run"]["warnings"]
        self.assertEqual(shown, noted)  # the row's "Started with: ..."

    def test_take_over_asks_both_questions(self) -> None:
        """Another PC (here the VPS) holds the day: the machine's question, then the take-over's."""
        self.machine("laptop")
        r = self.runner(FakeClaimer(ClaimResult(False, "vps", "2026-11-23T09:30:05")))
        self.assertIsNotNone(r.start("sod"))
        self.assertEqual(r.offers["sod"], "off_machine")
        with mock.patch("builtins.print"):
            self.assertIn("already started on vps", r.start("sod", off_machine=True))
        self.assertEqual(r.offers["sod"], "take_over")

    def test_another_pc_with_the_vps_report_here_starts_with_a_note(self) -> None:
        self.machine("desktop")
        self.report(self.today_t())
        r = self.runner(FakeClaimer(ClaimResult(True, "desktop", "2026-11-23T10:05:00")))
        self.assertIsNone(r.start("sod"))
        self.assertEqual(r.runs["sod"]["warnings"][0],
                         f"Not the vps: its engine_{self.today_t()}.json is here with every leg ok, so this run "
                         "reads the legs the vps built")

    def test_a_task_without_a_claim_is_asked_too(self) -> None:
        self.machine("desktop")
        r = self.runner(FakeClaimer(), self.sod(claim=None, remind=None))
        self.assertIsNotNone(r.start("sod"))
        self.assertEqual(r.offers["sod"], "off_machine")
        with mock.patch("builtins.print"):
            self.assertIsNone(r.start("sod", off_machine=True))
        self.assertIn("after the warning", r.runs["sod"]["warnings"][0])

    def test_run_all_stops_with_the_question(self) -> None:
        self.machine("desktop")
        r = self.runner(FakeClaimer())
        self.assertEqual(r.run_all(), ["sod"])
        deadline = time.time() + 10
        while r.status()["running_all"] and time.time() < deadline:
            time.sleep(0.1)
        refusal = r.status()["run_all_refusal"]
        self.assertEqual((refusal["task_id"], refusal["offer"]), ("sod", "off_machine"))
        self.assertNotIn("sod", r.runs)


class NonInteractiveTest(Case):
    """The VPS's automatic 09:30 start and its reminders are never held up; nobody can answer a question there."""

    def test_the_vps_starts_by_itself(self) -> None:
        self.machine("vps")
        (self.sync_dir / AUTO_SWITCH).write_text("on\n")
        task = self.sod(auto=AutoConfig(pc="vps", at="09:30"))
        r = self.runner(FakeClaimer(ClaimResult(True, "vps", "2026-11-23T09:35:00")), task)
        said = r.auto_tick(datetime(2026, 11, 23, 9, 35, tzinfo=SYD))
        self.assertEqual(said, ["MTFA Start of Day on the vps: started by itself at 09:35"])
        self.assertEqual(r.runs["sod"]["state"], "running")

    def test_the_reminder_is_unchanged(self) -> None:
        self.machine("desktop")
        r = self.runner(FakeClaimer())
        due = r.reminders({}, now=datetime(2026, 11, 23, 11, 5, tzinfo=SYD))
        self.assertEqual([d["task_id"] for d in due], ["sod"])  # the banner; its Start asks as any press does

    def test_auto_must_name_the_pc_the_task_belongs_on(self) -> None:
        with self.assertRaises(ValidationError):
            self.sod(auto=AutoConfig(pc="desktop", at="09:30"))
        with self.assertRaises(ValidationError):
            MachineWarnConfig(pc="nas", text="x")


class ReserveTest(Case):
    """ "Run today here" and "Reserve a day" hand the day to this PC (the VPS then leaves it): asked the same."""

    def test_another_pc_is_asked_before_anything_is_claimed(self) -> None:
        self.machine("desktop")
        r = self.runner(FakeClaimer())
        err, day = r.reserve()
        self.assertEqual(day, datetime.now(SYD).strftime("%Y-%m-%d"))
        self.assertTrue(err.startswith("This PC is the desktop, not the vps. The v1 legs are built only"), err)
        self.assertEqual(r.reserve_offer, "off_machine")
        self.assertEqual(read_claims(self.sync_dir), [])

        r.claimer = FakeClaimer(ClaimResult(True, "desktop", f"{day}T08:10:00"))
        with mock.patch("builtins.print"):
            self.assertEqual(r.reserve(off_machine=True), (None, day))
        self.assertIsNone(r.reserve_offer)
        self.assertEqual([(c["day"], c["holder"]) for c in read_claims(self.sync_dir)], [(day, "desktop")])
        self.assertNotIn("sod", r.warnings)  # nothing kept for a run that has not started

    def test_a_later_day_is_asked_with_its_own_decision_date(self) -> None:
        self.machine("laptop")
        err, _ = self.runner(FakeClaimer()).reserve("2099-01-05")
        self.assertIn(f"engine_{decision_date(date(2099, 1, 5)).isoformat()}.json", err)

    def test_the_vps_reserves_as_before(self) -> None:
        self.machine("vps")
        claimer = FakeClaimer(ClaimResult(True, "vps", "2026-11-23T08:10:00"))
        r = self.runner(claimer)
        self.assertIsNone(r.reserve()[0])
        self.assertIsNone(r.reserve_offer)


class RealTasksFileTest(unittest.TestCase):
    def test_start_of_day_belongs_on_the_vps_and_the_cycle_has_no_question(self) -> None:
        tasks = {t.id: t for t in load_tasks(Path(__file__).resolve().parent.parent / "tasks.yaml")}
        sod = tasks["aijpmt1a-refresh"]
        self.assertEqual(sod.warn_unless_machine.pc, "vps")
        self.assertEqual(sod.warn_unless_machine.pc, sod.auto.pc)
        self.assertTrue(sod.resolved_built("2026-11-20").as_posix().endswith(
            "/Trend/AIJPMT1A_build/data/indicators/v1/engine_2026-11-20.json"))
        found = machine_warning.check(sod.model_copy(update={"warn_unless_machine": sod.warn_unless_machine.model_copy(
            update={"built": None})}), "desktop", MONDAY)
        self.assertEqual(found.text, "The v1 legs are built only on the VPS. On this PC all three products will HOLD "
                                     "unless the VPS has built today's legs (Trend's "
                                     "data/indicators/v1/engine_2026-11-20.json).")
        self.assertIsNone(tasks["ibkr-paper-cycle"].warn_unless_machine)


if __name__ == "__main__":
    unittest.main()
