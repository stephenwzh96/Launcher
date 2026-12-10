"""Starting a dashboard (process_control.start_process): a server that ends at once is a failed start that says why
(10 Dec 2026: "'vite' is not recognized" left the page silent). Run from the launcher folder:
.venv\\Scripts\\python.exe -m unittest discover tests"""
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from config import ProcessConfig
from process_control import start_process


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class AppStartCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="appstart-"))

    def proc(self, code: str) -> ProcessConfig:
        return ProcessConfig(cwd=str(self.tmp), cmd=[sys.executable, "-c", code], port=free_port(), log="app.log")

    def test_a_process_that_ends_at_once_is_a_failed_start_with_its_last_lines(self) -> None:
        err = start_process(self.proc("print(\"'vite' is not recognized\"); raise SystemExit(1)"), self.tmp, 5)
        self.assertIsNotNone(err)
        self.assertIn("stopped at once (exit 1)", err)
        self.assertIn("'vite' is not recognized", err)

    def test_a_server_that_comes_up_is_a_start(self) -> None:
        proc = self.proc("")
        server = ("import socket,time; s=socket.socket(); s.bind(('127.0.0.1', %d)); s.listen(); time.sleep(8)"
                  % proc.port)
        proc = ProcessConfig(cwd=str(self.tmp), cmd=[sys.executable, "-c", server], port=proc.port, log="app.log")
        self.assertIsNone(start_process(proc, self.tmp, 5))

    def test_a_process_still_starting_after_the_wait_is_not_a_failure(self) -> None:
        self.assertIsNone(start_process(self.proc("import time; time.sleep(3)"), self.tmp, 0.5))


if __name__ == "__main__":
    unittest.main()
