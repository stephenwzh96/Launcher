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
from elsewhere import Elsewhere, from_cycle, from_record, latest_record, picked_up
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
        self.assertEqual(view, {"holder": "vps", "state": "done", "text": "Done on the vps at 10:30: MTFA GO",
                                "notes": ""})

    def test_a_hold_record_is_failed_and_says_why_and_what_it_means(self) -> None:
        """Review, 29 Nov 2026: the other PCs said HOLD and never why. The record's `reason` is Trend's `hold`; refused
        v1 legs hold MTFA, MTFB and MTFC alike (Trend DECISIONS 2026-11-29)."""
        self.record("HOLD", reason="the v1 legs are refused: GR: stale for ['EUR'].",
                    v1={"refused": "GR: stale for ['EUR']"})
        view = from_record(self.sod(), MONDAY, NOW, "laptop")
        self.assertEqual(view, {"holder": "laptop", "state": "failed", "text":
                                "HOLD on the laptop at 10:30: the v1 legs are refused: GR: stale for ['EUR']. "
                                "No trade files today, IBKR keeps yesterday's positions"})

    def test_a_hold_without_a_reason_names_the_refused_v1_panel_or_only_what_it_means(self) -> None:
        self.record("HOLD", reason=None, v1={"engine": "skipped: no engine copy", "refused": "TOT: stale\nfor ['USD']"})
        self.assertEqual(from_record(self.sod(), MONDAY, NOW, "vps")["text"],
                         "HOLD on the vps at 10:30: the v1 legs are refused: TOT: stale for ['USD']. "
                         "No trade files today, IBKR keeps yesterday's positions")
        self.record("HOLD")
        self.assertEqual(from_record(self.sod(), MONDAY, NOW, "vps")["text"],
                         "HOLD on the vps at 10:30: no trade files today, IBKR keeps yesterday's positions")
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
        self.assertEqual(trading["state"], "running")
        self.assertTrue(trading["text"].startswith(
            "Trading on the vps; approved by Stephen via Telegram at 15:02. It follows the night's trading windows"))
        nothing = from_cycle(self.cycle_answer(approved_at="2026-11-23T04:07:04+00:00",
                                               approved_by="auto: nothing to trade"), task, "vps")
        self.assertTrue(nothing["text"].startswith("Trading on the vps; nothing to trade (15:07). "))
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
        self.assertTrue(first["text"].startswith("Trading on the vps. "))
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
                    self.assertEqual(item["elsewhere"]["text"], f"Done on the {holder} at 10:30: MTFA GO",
                                     (machine, holder))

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
        self.assertEqual((run["state"], run["hold"]), ("failed", "the v1 legs are refused: GR: stale for ['EUR']"))
        # a cycle that fails after writing its HOLD record (exit 1) still held: no envelope
        self.assertEqual(self.own_run(1, began, ended)["hold"], "the v1 legs are refused: GR: stale for ['EUR']")

    def test_a_record_this_run_did_not_write_is_not_its_why(self) -> None:
        began, ended = datetime(2026, 11, 23, 13, 0, tzinfo=SYD), datetime(2026, 11, 23, 14, 6, tzinfo=SYD)
        self.record("HOLD", finished=(began - timedelta(hours=2)).isoformat(), reason="an earlier run's HOLD")
        self.assertEqual(self.own_run(2, began, ended)["hold"], "the reason is not in its record; see its log")
        self.assertIsNone(self.own_run(1, began, ended)["hold"])  # refused to run (say): a plain failure
        self.record("FAILED", finished=(ended - timedelta(seconds=20)).isoformat(), reason="Data QA failed")
        self.assertIsNone(self.own_run(1, began, ended)["hold"])
        self.record("GO", finished=(ended - timedelta(seconds=20)).isoformat())
        self.assertIsNone(self.own_run(0, began, ended)["hold"])

    # ----- 10 Dec 2026: the page shows what today's records say, on the PC that holds the day too -----
    def test_a_go_record_names_every_book_and_a_clone_without_a_file(self) -> None:
        clones = {"MTFB": {"verdict": "GO", "retried": "first try failed"},
                  "MTFC": {"verdict": "HOLD", "hold": "the MTFC run failed (retried alone): exit 1"}}
        self.record("GO", clones=clones)
        view = from_record(self.sod(), MONDAY, NOW, "vps")
        self.assertEqual(view["state"], "partial")
        self.assertEqual(view["text"], "MTFA done on the vps at 10:30: MTFA GO, MTFB GO (retried alone), "
                                       "MTFC HOLD (the MTFC run failed (retried alone): exit 1)")
        self.record("GO", clones={"MTFB": {"verdict": "GO"}, "MTFC": {"verdict": "GO"}})
        self.assertEqual(from_record(self.sod(), MONDAY, NOW, "vps")["text"],
                         "Done on the vps at 10:30: MTFA GO, MTFB GO, MTFC GO")

    def test_old_or_partial_data_is_noted(self) -> None:
        carried = [{"leg": "GR", "cid": "CAD", "kind": "carried", "age_days": 13},
                   {"leg": "GR", "cid": "SEK", "kind": "partial", "age_days": 1}]
        self.record("GO", v1={"carried_inputs": carried}, export_failed={"MTFB": "exit 1"})
        self.assertEqual(from_record(self.sod(), MONDAY, NOW, "vps")["notes"],
                         "Old or partial data used (information only): GR CAD carried, 13 days old; GR SEK partial. "
                         "Dashboard export failed: MTFB")

    def test_the_holders_own_page_shows_the_record_over_a_failed_run(self) -> None:
        """The run ended with exit 1 (the clones had no files); the clones were then rerun and the record says GO
        for all three. The page reads the record, not only the run's exit."""
        began, ended = datetime(2026, 11, 23, 9, 30, tzinfo=SYD), datetime(2026, 11, 23, 14, 23, tzinfo=SYD)
        self.record("GO", finished="2026-11-23T04:07:22+00:00",
                    clones={"MTFB": {"verdict": "GO"}, "MTFC": {"verdict": "GO"}})
        runner = self.runner_on("vps", "vps")
        (runner.log_dir / "sod.log").write_text("== 23/23 Run record\n", encoding="utf-8")
        runner.runs["sod"] = {"state": "failed", "exit_code": 1, "pid": 0, "log": "sod.log",
                              "started": began.astimezone().replace(tzinfo=None).isoformat(timespec="seconds"),
                              "started_utc": began.astimezone(UTC).isoformat(timespec="seconds"),
                              "finished": ended.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")}
        item = runner.status(ended + timedelta(hours=1))["tasks"][0]
        self.assertIsNone(item["elsewhere"])
        self.assertEqual(item["record"]["state"], "done")
        self.assertEqual(item["record"]["text"], "Done at 15:07: MTFA GO, MTFB GO, MTFC GO")

    def test_the_newest_record_from_any_pc_up_to_today(self) -> None:
        """Sunday 13 Dec 2026: no record for today, the VPS ran to Thursday; a later date (a stray) and the
        progress file are not a day's record."""
        for t, verdict in (("2026-12-09", "GO"), ("2026-12-10", "HOLD"), ("2026-12-20", "GO")):
            Path(str(self.records).format(t=t)).write_text(
                json.dumps({"verdict": verdict, "finished": f"{t}T04:00:00+00:00"}), encoding="utf-8")
        self.prog.write_text("{}", encoding="utf-8")
        self.assertEqual(latest_record(self.sod(), "2026-12-11"),
                         {"t": "2026-12-10", "verdict": "HOLD", "finished": "2026-12-10T04:00:00+00:00"})
        self.assertIsNone(latest_record(self.sod(), "2026-12-08"))

    def test_a_pc_that_never_ran_it_shows_the_newest_record_when_today_has_none(self) -> None:
        Path(str(self.records).format(t="2026-11-19")).write_text(
            json.dumps({"verdict": "GO", "finished": "2026-11-20T04:00:00+00:00"}), encoding="utf-8")
        item = self.runner_on("desktop", None).status(NOW)["tasks"][0]
        self.assertIsNone(item["record"])
        self.assertEqual(item["last"]["t"], "2026-11-19")

    def test_the_newest_past_cycle_from_the_database(self) -> None:
        """Sunday 13 Dec 2026: no cycle on 13 or 12 Dec; the 11th's is done."""
        asked = []

        def run(cmd, cwd):
            d = cmd[cmd.index("--day") + 1]
            asked.append(d)
            cycle = {"step": "report", "status": "done", "updated_at": "2026-12-11T04:01:56+00:00"} \
                if d == "2026-12-11" else None
            return json.dumps({"day": d, "cycle": cycle})

        ew = Elsewhere(run=run)
        self.assertEqual(ew.last_cycle(self.cycle(), "2026-12-13", wait=True),
                         {"t": "2026-12-11", "verdict": "done", "finished": "2026-12-11T04:01:56+00:00"})
        self.assertEqual(asked, ["2026-12-12", "2026-12-11"])
        self.assertEqual(ew.last_cycle(self.cycle(), "2026-12-13")["t"], "2026-12-11")  # cached
        self.assertEqual(asked, ["2026-12-12", "2026-12-11"])

    def test_no_past_cycle_or_a_failed_read_is_none(self) -> None:
        self.assertIsNone(Elsewhere(run=lambda c, w: '{"cycle": null}').last_cycle(self.cycle(), "2026-12-13", wait=True))

        def boom(cmd, cwd):
            raise RuntimeError("down")
        self.assertIsNone(Elsewhere(run=boom).last_cycle(self.cycle(), "2026-12-13", wait=True))

    def test_the_cycle_says_which_trade_files_it_picked_up(self) -> None:
        folder = self.tmp / "data" / "book" / "ingested"
        folder.mkdir(parents=True)
        for book in ("MTFA", "MTFB"):
            (folder / f"{book}_2026-11-20.json").write_text("{}")
        task = TaskConfig(**{**self.cycle().model_dump(), "cwd": str(self.tmp)})
        self.assertEqual(picked_up(task, "2026-11-20"), {"MTFA": True, "MTFB": True, "MTFC": False})


if __name__ == "__main__":
    unittest.main()
