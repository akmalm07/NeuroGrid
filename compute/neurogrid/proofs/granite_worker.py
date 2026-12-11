"""Persistent native processes keyed by the trusted installation, never by a receipt."""

from collections import OrderedDict
import json
import os
from pathlib import Path
import subprocess


class WorkerPool:
    def __init__(self, binary: Path, limit: int = 10):
        if limit < 1:
            raise ValueError("Persistent worker limit must be positive")
        self.binary = binary
        self.limit = limit
        self.processes = OrderedDict()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        for process in self.processes.values():
            self.close(process)
        self.processes.clear()

    @staticmethod
    def close(process: subprocess.Popen) -> None:
        with process:
            process.stdin.close()

    def prove(self, operation: str, jobs: list[Path], key: Path, pin: str) -> list[dict]:
        identity = operation, str(key.resolve()), pin
        process = self.processes.pop(identity, None)
        if process is None:
            if len(self.processes) == self.limit:
                self.close(self.processes.popitem(last=False)[1])
            env = os.environ | {"NEUROGRID_COMPACT_KEY_ROOT": identity[1],
                                "NEUROGRID_COMPACT_KEY_PIN": pin}
            process = subprocess.Popen([str(self.binary), "prover-worker", operation],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       text=True, encoding="utf-8", env=env)
        self.processes[identity] = process
        reports = []
        try:
            process.stdin.write(json.dumps([str(job.resolve()) for job in jobs]) + "\n")
            process.stdin.flush()
            for line in process.stdout:
                report = json.loads(line)
                if report["phase"] == "worker_done":
                    if report["error"]:
                        raise ValueError(report["error"])
                    if len(reports) != len(jobs):
                        raise RuntimeError("Native worker returned incomplete proving reports")
                    return reports
                reports.append(report)
        except (OSError, ValueError, RuntimeError):
            self.close(self.processes.pop(identity))
            raise
        self.close(self.processes.pop(identity))
        raise RuntimeError("Native worker exited before completing the proving job")
