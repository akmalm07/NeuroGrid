"""Run the private pilot and measure fresh processes on Linux."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
from statistics import median
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter

from neurogrid.proofs.granite_transport import loopback


def measure(*args):
    # GNU time launches the child from a small fresh process. Measuring a child
    # of the Python runner directly can include the runner's resident high-water mark.
    with TemporaryDirectory() as scratch:
        rss = Path(scratch) / "rss"
        started = perf_counter()
        process = subprocess.run(("/usr/bin/time", "-f", "%M", "-o", rss, *args),
                                 capture_output=True, text=True, check=False)
        elapsed = perf_counter() - started
        if process.returncode:
            raise RuntimeError(f"{args[1]} failed: {process.stdout}{process.stderr}")
        peak_bytes = int(rss.read_text().strip()) * 1024
    return {
        "wall_seconds": elapsed,
        "peak_resident_bytes": peak_bytes,
        "result": json.loads(process.stdout) if process.stdout.strip() else None,
    }


def benchmark(prover: Path, verifier: Path, root: Path, repetitions: int) -> dict:
    root.mkdir()
    keys = root / "keys"
    setup = measure(prover, "setup", keys)
    public = root / "verifier-only"
    shutil.copytree(keys / "public", public)
    worker_keys = {}
    for mode in ("first", "second"):
        directory = root / f"{mode}-worker-keys"
        directory.mkdir()
        worker_keys[mode] = directory
        for extension in ("r1cs", "pk"):
            shutil.copyfile(keys / "private" / f"{mode}.{extension}", directory / f"{mode}.{extension}")
    runs = []
    for index in range(repetitions):
        work = root / f"run-{index}"
        issue = measure(prover, "issue", work, "2")
        capture = measure(prover, "capture", work)
        job_transfers = {mode: loopback(work / mode / "job.bin") for mode in worker_keys}
        offline = public / f"run-{index}"
        offline.mkdir()
        shutil.copyfile(work / "request.bin", offline / "request.bin")
        whole = work / "whole.receipt"
        whole_proof = measure(prover, "prove", "whole", keys / "private", work / "whole/job.bin", whole)
        started = perf_counter()
        with ThreadPoolExecutor(2) as workers:
            futures = {
                mode: workers.submit(measure, prover, "prove", mode, worker_keys[mode],
                                     work / mode / "job.bin", work / f"{mode}.fragment")
                for mode in ("first", "second")
            }
            parts = {mode: task.result() for mode, task in futures.items()}
        parallel_seconds = perf_counter() - started
        split = work / "split.receipt"
        assemble = measure(prover, "assemble", work / "first.fragment", work / "second.fragment", split)
        verifications = {}
        transfers = {}
        for mode, source in (("whole", whole), ("split", split)):
            receipt = offline / f"{mode}.receipt"
            shutil.copyfile(source, receipt)
            transfers[mode] = loopback(receipt)
            checked = measure(verifier, mode, public, offline / "request.bin", receipt)
            if checked["result"]["tokens"] != capture["result"]["reply"]:
                raise ValueError("Independent verifier accepted the wrong reply")
            verifications[mode] = checked
        runs.append({
            "issue": issue, "capture": capture, "whole": whole_proof, "workers": parts,
            "parallel_seconds": parallel_seconds, "assemble": assemble,
            "job_transfers": job_transfers, "transfers": transfers, "verify": verifications,
        })
    return {
        "prompt": 2, "repetitions": repetitions, "setup": setup, "runs": runs,
        "summary": {
            "whole_prove_wall_seconds": median(item["whole"]["wall_seconds"] for item in runs),
            "split_prove_wall_seconds": median(item["parallel_seconds"] for item in runs),
            "whole_verify_wall_seconds": median(item["verify"]["whole"]["wall_seconds"] for item in runs),
            "split_verify_wall_seconds": median(item["verify"]["split"]["wall_seconds"] for item in runs),
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prover", type=Path)
    parser.add_argument("verifier", type=Path)
    parser.add_argument("scratch", type=Path)
    parser.add_argument("--repetitions", type=int, default=7)
    args = parser.parse_args()
    if not Path("/usr/bin/time").is_file() or args.repetitions < 1:
        parser.error("Run on Linux with GNU time and at least one repetition")
    print(json.dumps(benchmark(args.prover.resolve(), args.verifier.resolve(),
                               args.scratch.resolve(), args.repetitions), indent=2))
