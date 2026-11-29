"""A daily task's run on the PC that holds the day, as the other PCs' pages show it (elsewhere.py; Stephen, 23 Nov
2026: "if desktop or laptop run the daily job the other 2 pc should show the updated daily status"). Run from the
launcher folder: .venv\\Scripts\\python.exe -m unittest discover tests"""
import json
import shutil
import sys
import tempfile
import unittest
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from config import RemindConfig, TaskConfig
from elsewhere import Elsewhere, from_cycle, from_record
from machine_sync.daily import record_claim
from task_runner import TaskRunner

SYD = ZoneInfo("Australia/Sydney")
MONDAY = date(2026, 11, 23)  # its Start of Day decides Friday 20 Nov
NOW = datetime(2026, 11, 23, 18, 45, tzinfo=SYD)


class ElsewhereCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="elsewhere-"))
        self.records = self.tmp / "sod_{t}.json"
        self.prog = self.tmp / "sod_progress.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sod(self) -> TaskConfig:
        return TaskConfig(id="sod", label="MTFA Start of Day", cwd=".", cmd=[sys.executable, "-c", "pass"],
                          claim="daily", timezone="Australia/Sydney", progress_file=str(self.prog),
                          remind=RemindConfig(at=["11:00"], record=str(self.records)))

    def cycle(self) -> TaskConfig:
        return TaskConfig(id="cycle", label="IBKR paper cycle", cwd=".", cmd=[sys.executable, "-c", "pass"],
                          claim="daily", claim_day="18:00 America/New_York", timezone="Australia/Sydney",
                          elsewhere_cmd=["prog", "day", "--day", "{day}"])

    def record(self, verdict: str, finished: str = "2026-11-22T23:30:43+00:00", **fields) -> None:
        Path(str(self.records).format(t="2026-11-20")).write_text(
            json.dumps({"verdict": verdict, "finished": finished, **fields}), encoding="utf-8")

    def progress(self, last: datetime, state: str = "running", t: str = "2026-11-20") -> None:
        self.prog.write_text(json.dumps({
            "schema": "sod_progress/1", "state": state, "decision_date": t, "step": 7, "steps": 16,
            "step_title": "Indicator QDF", "started_utc": (last - timedelta(minutes=20)).isoformat(),
            "last_output_utc": last.isoformat(),
        }), encoding="utf-8")

    # ----- Start of Day, from its record and progress file -----
    def test_a_go_record_is_done_with_its_time(self) -> None:
        self.record("GO")
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view, {"holder": "vps", "state": "done", "text": "Done on the vps at 10:30: GO"})

    def test_a_hold_record_is_a_hold_not_a_failure_and_says_why_and_what_it_means(self) -> None:
        """Review, 29 Nov 2026: the other PCs said HOLD and never why. The record's `reason` is Trend's `hold`. Design
        spec, 29 Nov 2026: a HOLD (it clears by itself or on a rerun) is its own state, amber on the page, never the
        filled red of a failure."""
        self.record("HOLD", reason="no close of t for M1 (to 2026-11-19).")
        view = from_record(self.sod(), MONDAY, NOW, "laptop")
        self.assertEqual(view, {"holder": "laptop", "state": "hold", "text":
                                "HOLD on the laptop at 10:30: no close of t for M1 (to 2026-11-19). "
                                "No trade files today, IBKR keeps yesterday's positions"})

    def test_refused_v1_legs_are_critical_and_say_what_to_do(self) -> None:
        """Refused v1 legs hold MTFA, MTFB and MTFC alike (Trend DECISIONS 2026-11-29) and need a person: the legs
        rebuilt and Start of Day rerun. So they are not an amber HOLD but critical, with the words "v1 legs refused"
        (design spec, 29 Nov 2026)."""
        self.record("HOLD", reason="the v1 legs are refused: GR: stale for ['EUR'].",
                    v1={"refused": "GR: stale for ['EUR']"})
        view = from_record(self.sod(), MONDAY, NOW, "laptop")
        self.assertEqual(view, {"holder": "laptop", "state": "refused", "text":
                                "v1 legs refused on the laptop at 10:30: GR: stale for ['EUR']. All three products "
                                "hold, IBKR keeps yesterday's positions; the legs must be rebuilt and Start of Day "
                                "rerun"})
        # Trend names a missing close first: both are said, the refusal still decides the look
        self.record("HOLD", reason="no close of t for M1 (to 2026-11-19)", v1={"refused": "TOT: stale\nfor ['USD']"})
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view["state"], "refused")
        self.assertIn("v1 legs refused on the vps at 10:30: TOT: stale for ['USD']; also no close of t for M1 "
                      "(to 2026-11-19). All three products hold", view["text"])

    def test_a_hold_without_a_reason_names_the_refused_v1_panel_or_only_what_it_means(self) -> None:
        self.record("HOLD", reason=None, v1={"engine": "skipped: no engine copy", "refused": "TOT: stale\nfor ['USD']"})
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view["state"], "refused")
        self.assertTrue(view["text"].startswith("v1 legs refused on the vps at 10:30: TOT: stale for ['USD']. All "),
                        view["text"])
        self.record("HOLD")
        self.assertEqual(from_record(self.sod(), MONDAY, NOW, "vps"),
                         {"holder": "vps", "state": "hold",
                          "text": "HOLD on the vps at 10:30: no trade files today, IBKR keeps yesterday's positions"})
        self.record("HOLD", reason="no close of t for " + ", ".join(f"M{i} (to 2026-11-19)" for i in range(40)))
        text = from_record(self.sod(), MONDAY, NOW, "vps")["text"]
        self.assertIn("no close of t for M0 (to 2026-11-19), M1", text)
        self.assertIn("…. No trade files today", text)  # a long why is cut; the record keeps it whole
        self.assertLess(len(text), 330)

    def test_a_run_in_progress_shows_its_step(self) -> None:
        self.progress(NOW - timedelta(minutes=2))
        view = from_record(self.sod(), MONDAY, NOW, "desktop")
        self.assertEqual(view, {"holder": "desktop", "state": "running",
                                "text": "Running on the desktop, step 7 of 16: Indicator QDF"})

    def test_a_progress_file_gone_quiet_is_stalled(self) -> None:
        self.progress(NOW - timedelta(minutes=40))
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view["state"], "stalled")
        self.assertIn("no news for 40 min", view["text"])

    def test_nothing_yet_or_an_older_days_progress_is_not_started(self) -> None:
        self.assertEqual(from_record(self.sod(), MONDAY, NOW, "vps")["state"], "todo")
        self.progress(NOW - timedelta(minutes=1), t="2026-11-19")  # last Thursday's run
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view, {"holder": "vps", "state": "todo", "text": "Not started on the vps yet"})

    # ----- the IBKR cycle, from IBKR's `day` command -----
    def cycle_answer(self, **c) -> dict:
        base = {"id": "2026-11-23-paper", "step": "execute", "status": "running", "updated_at": None,
                "approved_at": None, "approved_by": None, "halt": None}
        return {"day": "2026-11-23", "mode": "paper", "cycle": {**base, **c}}

    def test_cycle_states(self) -> None:
        task = self.cycle()
        self.assertEqual(from_cycle({"cycle": None}, task, "vps")["state"], "todo")
        waiting = from_cycle(self.cycle_answer(step="approve", status="waiting"), task, "vps")
        self.assertEqual(waiting["state"], "running")
        self.assertIn("Waiting for your approval on the vps", waiting["text"])
        trading = from_cycle(self.cycle_answer(approved_at="2026-11-23T04:02:22+00:00",
                                               approved_by="Stephen via Telegram"), task, "vps")
        self.assertEqual(trading, {"holder": "vps", "state": "running", "text":
                                   "Running on the vps: execute; approved by Stephen via Telegram at 15:02"})
        done = from_cycle(self.cycle_answer(step="report", status="done", updated_at="2026-11-23T21:21:00+00:00"),
                          task, "vps")
        self.assertEqual(done["state"], "done")
        self.assertIn("Done on the vps at 08:21", done["text"])
        halted = from_cycle(self.cycle_answer(status="halted", halt="gateway unreachable"), task, "laptop")
        self.assertEqual(halted, {"holder": "laptop", "state": "failed",
                                  "text": "Halted on the laptop at execute: gateway unreachable"})

    def test_a_step_done_is_not_the_night_done(self) -> None:
        """Week-48 review: every step writes "done"; only the report's is a finished night. A step done long ago is a
        run that stopped there; an approved list not yet started says so; FAILED is never a green Done."""
        task = self.cycle()
        at = datetime(2026, 11, 23, 21, 10, tzinfo=UTC)  # 08:10 Sydney
        moving = from_cycle(self.cycle_answer(step="execute", status="done", updated_at="2026-11-23T21:01:00+00:00",
                                              approved_at="2026-11-23T04:02:22+00:00"), task, "vps", at)
        self.assertEqual(moving["state"], "running")
        self.assertIn("execute done", moving["text"])
        stopped = from_cycle(self.cycle_answer(step="execute", status="done", updated_at="2026-11-23T20:01:00+00:00"),
                             task, "vps", at)
        self.assertEqual(stopped["state"], "stalled")
        self.assertIn("stopped after execute at 07:01", stopped["text"])
        ready = from_cycle(self.cycle_answer(step="approve", status="waiting",
                                             approved_at="2026-11-23T04:02:22+00:00"), task, "vps", at)
        self.assertIn("Approved at 15:02 on the vps, waiting for Start trading", ready["text"])

    def test_a_failed_start_of_day_is_never_done(self) -> None:
        self.record("FAILED")
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view["state"], "failed")
        self.assertIn("FAILED on the vps", view["text"])

    def test_the_command_gets_the_day_and_its_answer_is_cached(self) -> None:
        calls = []

        def run(cmd, cwd):
            calls.append(cmd)
            return "noise\n" + json.dumps(self.cycle_answer()) + "\n"

        ew = Elsewhere(run=run, ttl_s=60)
        first = ew.view(self.cycle(), "2026-11-23", MONDAY, "vps", wait=True)
        again = ew.view(self.cycle(), "2026-11-23", MONDAY, "vps", wait=True)
        self.assertEqual(first["text"], "Running on the vps: execute")
        self.assertEqual(again, first)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][-3:], ["day", "--day", "2026-11-23"])

    def test_a_command_that_fails_says_so_and_tries_again_later(self) -> None:
        def run(cmd, cwd):
            raise TimeoutError("database not reachable")

        ew = Elsewhere(run=run, ttl_s=0)
        view = ew.view(self.cycle(), "2026-11-23", MONDAY, "vps", wait=True)
        self.assertEqual(view["state"], "todo")
        self.assertIn("could not be read here: TimeoutError", view["text"])

    # ----- the page's status: the same on every PC -----
    def runner_on(self, machine: str, holder: str | None) -> TaskRunner:
        sync = self.tmp / f"sync-{machine}"
        sync.mkdir(exist_ok=True)
        (sync / "machine.txt").write_text(f"{machine}\n")
        if holder:
            record_claim(sync, "daily", "2026-11-23", holder, "2026-11-23T09:30:00")
        return TaskRunner([self.sod()], self.tmp / f"logs-{machine}", claimer=lambda *a, **k: None, sync_dir=sync,
                          pruner=lambda: None, notify=lambda _: None)

    def test_each_pc_that_does_not_hold_the_day_shows_the_holders_run(self) -> None:
        self.record("GO")
        now = datetime(2026, 11, 23, 12, 0, tzinfo=SYD)
        for holder in ("vps", "desktop", "laptop"):
            for machine in ("vps", "desktop", "laptop"):
                item = self.runner_on(machine, holder).status(now)["tasks"][0]
                if machine == holder:
                    self.assertIsNone(item["elsewhere"], (machine, holder))
                else:
                    self.assertEqual(item["elsewhere"]["text"], f"Done on the {holder} at 10:30: GO", (machine, holder))

    def test_no_holder_yet_shows_nothing_elsewhere(self) -> None:
        item = self.runner_on("desktop", None).status(datetime(2026, 11, 23, 9, 0, tzinfo=SYD))["tasks"][0]
        self.assertIsNone(item["elsewhere"])

    # ----- this PC's own run that held (Trend's exit 2: no envelope) -----
    def own_run(self, code: int, started: datetime, finished: datetime) -> dict:
        """The page's view of this PC's last Start of Day run, ended with exit `code` (as tasks_state.json keeps it:
        local times without an offset, and the start in UTC)."""
        runner = self.runner_on("vps", None)
        (runner.log_dir / "sod.log").write_text("== 23/23 Run record\n", encoding="utf-8")
        runner.runs["sod"] = {
            "state": "done" if code == 0 else "failed", "exit_code": code, "pid": 0, "log": "sod.log",
            "started": started.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"),
            "started_utc": started.astimezone(UTC).isoformat(timespec="seconds"),
            "finished": finished.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"),
        }
        return runner.status(finished + timedelta(minutes=5))["tasks"][0]["run"]

    def test_this_pcs_held_run_says_why_from_its_own_record(self) -> None:
        """Review, 29 Nov 2026: an exit-2 run showed "Failed at step ..." with no verdict. Monday's run decides
        Friday 20 Nov; the record it wrote says why."""
        began, ended = datetime(2026, 11, 23, 9, 30, tzinfo=SYD), datetime(2026, 11, 23, 14, 6, tzinfo=SYD)
        self.record("HOLD", finished=(ended - timedelta(seconds=20)).isoformat(),
                    reason="the v1 legs are refused: GR: stale for ['EUR']", v1={"refused": "GR: stale for ['EUR']"})
        run = self.own_run(2, began, ended)
        # the run's own state stays failed (its exit code); `hold` and `v1_refused` decide how the page shows it
        self.assertEqual((run["state"], run["hold"], run["v1_refused"]),
                         ("failed", "the v1 legs are refused: GR: stale for ['EUR']", "GR: stale for ['EUR']"))
        # a cycle that fails after writing its HOLD record (exit 1) still held: no envelope
        self.assertEqual(self.own_run(1, began, ended)["hold"], "the v1 legs are refused: GR: stale for ['EUR']")
        # a HOLD for another reason is a plain HOLD (amber on the page), not refused legs (critical)
        self.record("HOLD", finished=(ended - timedelta(seconds=20)).isoformat(),
                    reason="no close of t for M1 (to 2026-11-19)")
        run = self.own_run(2, began, ended)
        self.assertEqual((run["hold"], run["v1_refused"]), ("no close of t for M1 (to 2026-11-19)", None))

    def test_a_record_this_run_did_not_write_is_not_its_why(self) -> None:
        began, ended = datetime(2026, 11, 23, 13, 0, tzinfo=SYD), datetime(2026, 11, 23, 14, 6, tzinfo=SYD)
        self.record("HOLD", finished=(began - timedelta(hours=2)).isoformat(), reason="an earlier run's HOLD",
                    v1={"refused": "an earlier run's legs"})
        run = self.own_run(2, began, ended)
        self.assertEqual((run["hold"], run["v1_refused"]), ("the reason is not in its record; see its log", None))
        self.assertIsNone(self.own_run(1, began, ended)["hold"])  # refused to run (say): a plain failure
        self.record("FAILED", finished=(ended - timedelta(seconds=20)).isoformat(), reason="Data QA failed")
        self.assertIsNone(self.own_run(1, began, ended)["hold"])
        self.record("GO", finished=(ended - timedelta(seconds=20)).isoformat())
        self.assertIsNone(self.own_run(0, began, ended)["hold"])


if __name__ == "__main__":
    unittest.main()
