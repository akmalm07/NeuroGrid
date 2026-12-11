"""Benchmark one real Granite block and identical-coverage projection circuits."""

import argparse
from contextlib import contextmanager
from ctypes import CDLL, Structure, byref, c_uint, c_ulonglong, c_void_p
import json
import os
from pathlib import Path
from threading import Event, Thread
from time import perf_counter

from neurogrid.proofs import compact, granite_layer as layer, granite_private as private
from neurogrid.proofs.granite_worker import WorkerPool
from neurogrid.serialization import write_json


def resident_tree() -> int:
    stats = {}
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            data = dict(line.split(":", 1) for line in status.read_text().splitlines() if ":" in line)
            stats[int(status.parent.name)] = int(data["PPid"]), int(data.get("VmRSS", "0").split()[0]) * 1024
        except (OSError, ValueError, KeyError):
            continue
    pids = {os.getpid()}
    for pid, (parent, _) in stats.items():
        while parent and parent != pid:
            if parent in pids:
                pids.add(pid)
                break
            parent = stats.get(parent, (0, 0))[0]
    return sum(stats.get(pid, (0, 0))[1] for pid in pids)


class DeviceMemory(Structure):
    _fields_ = [(name, c_ulonglong) for name in ("total", "free", "used")]


@contextmanager
def vram_meter(enabled):
    if not enabled:
        yield None
        return
    nvml = CDLL("libnvidia-ml.so.1")

    def check(result):
        if result != 0:
            raise RuntimeError(f"NVML error {result}")

    check(nvml.nvmlInit_v2())
    try:
        handle = c_void_p()
        check(nvml.nvmlDeviceGetHandleByIndex_v2(c_uint(0), byref(handle)))

        def used():
            memory = DeviceMemory()
            check(nvml.nvmlDeviceGetMemoryInfo(handle, byref(memory)))
            return memory.used

        yield used
    finally:
        check(nvml.nvmlShutdown())


@contextmanager
def monitor(vram=None):
    result = {"aggregate_peak_resident_bytes": resident_tree()}
    if vram:
        initial = vram()
        result.update(device_initial_vram_bytes=initial, device_peak_vram_bytes=initial)
    stop = Event()
    errors = []

    def sample():
        try:
            while not stop.wait(0.05):
                result["aggregate_peak_resident_bytes"] = max(result["aggregate_peak_resident_bytes"], resident_tree())
                if vram:
                    result["device_peak_vram_bytes"] = max(result["device_peak_vram_bytes"], vram())
        except (OSError, RuntimeError) as exc:
            errors.append(exc)

    thread = Thread(target=sample)
    thread.start()
    try:
        yield result
    finally:
        stop.set()
        thread.join()
    if errors:
        raise errors[0]


def block(args):
    verifier = args.verify_binary or args.binary
    if args.variant == "private":
        prove, verify = private.prove, private.verify
        public = args.installation / "public"
        openings = args.openings or args.output / "opening"
        request = args.request or args.output / "issued.json"
        if args.request is None:
            private.issue(verifier, public, args.trace, openings, request)
        inputs = (args.binary, args.installation, request, args.trace, openings)
    else:
        prove, verify = layer.prove, layer.verify
        public = args.installation / "public"
        request = args.request
        inputs = (args.binary, args.installation, request, args.trace)
    measured = {}
    with vram_meter(args.gpu) as vram, WorkerPool(args.binary) as workers:
        modes = ("cold", "warm") if args.variant == "private" else ("baseline", "cold", "warm")
        for mode in modes:
            receipt = args.output / mode
            with monitor(vram) as proving_rss:
                start = perf_counter()
                info = prove(*inputs, receipt, workers=None if mode == "baseline" else workers)
                proving_wall = perf_counter() - start
            measured[mode] = (receipt, info, proving_rss, proving_wall)
            print(json.dumps({"mode": mode, "proving_wall_seconds": proving_wall,
                              "proving_memory": proving_rss}), flush=True)
    for mode, (receipt, info, proving_rss, proving_wall) in measured.items():
        # Verification has its own process and memory sample. All proving
        # processes have exited so retained proving keys cannot enter the sample.
        with monitor() as verification_rss:
            checked = verify(verifier, public, request, receipt)
        result = {
            "proving": info, "verification": checked, "proving_wall_seconds": proving_wall,
            "proving_memory": proving_rss, "verification_memory": verification_rss,
            "key_seconds": sum(row["key_load_seconds"] for row in info["stages"].values()),
            "receipt_bytes": sum(file.stat().st_size for file in receipt.iterdir()),
            "cpu_only": not args.gpu, "peak_vram_bytes": proving_rss.get("device_peak_vram_bytes"),
        }
        write_json(args.output / f"{mode}.json", result)
        print(json.dumps({key: result[key] for key in ("proving_wall_seconds", "key_seconds",
                                                      "receipt_bytes", "proving_memory")} | {"mode": mode}), flush=True)


def rounding(args):
    public, secret = args.installation / "public", args.installation / "private"
    manifest = private.load_installation(public)
    step = next(s for s in private.PLAN if s.name == "gate-3")
    names = (step.source, step.name, f"raw-{step.name}")
    roots_dir = args.output / "bindings"
    state = {step.source: (args.trace / f"{step.source}.bin").read_bytes(),
             step.name: (args.trace / f"{step.name}.bin").read_bytes(),
             names[2]: (args.trace / "raw" / f"{step.name}.bin").read_bytes()}
    roots = private.binding(args.binary, state, roots_dir)
    blinds = {name: (roots_dir / f"{name}.blind").read_bytes() for name in names}
    # The scope includes identical request data in both variants. The private
    # transcript also domain-separates the two circuit variants.
    request = {"manifest": layer.digest(private.canonical(manifest)), "input": {"previous-key": "", "previous-value": ""}}
    local = args.output / "keys"
    (local / "private").mkdir(parents=True)
    (local / "public").mkdir()
    for mode in ("bits", "lookup"):
        lookup = mode == "lookup"
        spec = manifest | {"lookup": lookup}
        setup_start = perf_counter()
        private.install_key(args.binary, local, step, manifest["position"], lookup)
        setup_seconds = perf_counter() - setup_start
        job = args.output / mode
        key = private.prepare_job(job, step, public, spec, request, roots)
        private.witness(job, step, secret, state, blinds)
        key_root = local / "private" / key
        pin = (key_root / compact.KEY_PIN).read_text().strip()
        with monitor() as proving_rss:
            ran, = compact.command(args.binary, "private-projection-prove", job, key_pin=pin, key_root=key_root)
        verifier = args.output / f"{mode}-verifier"
        private.prepare_job(verifier, step, public, spec, request, roots)
        compact.copy_files(local / "public" / key, verifier, ("rescale.vk",))
        compact.copy_files(job, verifier, ("projection.proof",))
        with monitor() as verification_rss:
            checked, = compact.command(args.binary, "private-projection-verify", verifier)
        result = {"mode": mode, "setup_seconds": setup_seconds, "proof": ran,
                  "verification": checked, "proving_memory": proving_rss, "verification_memory": verification_rss,
                  "cpu_only": True, "peak_vram_bytes": None}
        write_json(args.output / f"{mode}.json", result)
        print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant", choices=("open", "private", "rounding"))
    for arg in ("binary", "installation", "trace", "output"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--request", type=Path, help="Already issued request")
    parser.add_argument("--openings", type=Path, help="Opening directory for an existing private request")
    parser.add_argument("--gpu", action="store_true", help="Sample device-wide VRAM on GPU 0 via NVML")
    parser.add_argument("--verify-binary", type=Path, help="Native CPU verifier executable")
    args = parser.parse_args()
    if args.variant == "open" and args.request is None:
        parser.error("Open baseline requires --request")
    if args.variant == "private" and (args.request is None) != (args.openings is None):
        parser.error("An existing private request requires both --request and --openings")
    if args.gpu and (args.variant != "private" or args.verify_binary is None):
        parser.error("GPU measurement requires the private block and --verify-binary")
    args.output.mkdir()
    (rounding if args.variant == "rounding" else block)(args)


if __name__ == "__main__":
    main()
