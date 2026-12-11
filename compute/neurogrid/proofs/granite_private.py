"""Private proof of one complete pinned Granite Q18 decoder block."""

import argparse
from dataclasses import replace
import json
import secrets
import shutil
from tempfile import TemporaryDirectory
from pathlib import Path
from time import perf_counter

from neurogrid.proofs import compact, granite_layer as layer
from neurogrid.proofs.granite_worker import WorkerPool
from neurogrid.serialization import canonical, digest_file, write_json

PROTOCOL = "neurogrid-granite-private-block-q18-v1"
PLAN = layer.WIDE_PLAN
CHUNK = 512
SCALAR = 32
GATE_NAMES = tuple(s.outputs[0] for s in PLAN if isinstance(s, layer.Stage)
                   and s.kind.startswith("wide-silu"))
OUTPUTS = tuple(name for step in PLAN for name in layer.stage_outputs(step))
RAW_NAMES = tuple(f"raw-{s.name}" for s in PLAN if isinstance(s, layer.Projection))
HEX = frozenset("0123456789abcdef")


def read_record(path: Path) -> dict:
    raw = layer.read_bounded(path, 128 << 10, False)
    result = json.loads(raw)
    if not isinstance(result, dict) or raw.rstrip(b"\n") != canonical(result):
        raise ValueError(f"Noncanonical private block record {path.name}")
    return result


def counts(position: int) -> dict[str, int]:
    return layer.sizes(position, PLAN) | {f"raw-{p.name}": p.width for p in layer.PROJECTIONS}


def lane_bits(name: str) -> int:
    return layer.WIDE_GATE_BITS if name in GATE_NAMES or name.startswith("raw-") else layer.WIDE_LANE_BITS


def root_bytes(lanes: int) -> int:
    return (lanes + CHUNK - 1) // CHUNK * SCALAR


def decode_roots(obj: dict, expected: tuple, widths: dict) -> dict:
    if not isinstance(obj, dict) or set(obj) != set(expected):
        raise ValueError("Wrong tensors in private root set")
    roots = {}
    for name in expected:
        value = obj[name]
        if (not isinstance(value, str) or len(value) != 2 * root_bytes(widths[name]) or
                set(value) - HEX):
            raise ValueError(f"Invalid commitment encoding for {name}")
        roots[name] = bytes.fromhex(value)
    return roots


def encode_roots(roots: dict) -> dict:
    return {name: value.hex() for name, value in roots.items()}


def binding(binary: Path, tensors: dict, output: Path) -> dict:
    output.mkdir(mode=0o700)
    with TemporaryDirectory() as path:
        folder = Path(path)
        jobs = {}
        for name, data in tensors.items():
            job = folder / name
            job.mkdir()
            write_json(job / "binding.json", {"Lanes": len(data) // 8, "Bits": lane_bits(name)})
            (job / "tensor.bin").write_bytes(data)
            jobs[name] = job
        compact.command(binary, "private-bind", *jobs.values(), emit=False)
        roots = {}
        for name, job in jobs.items():
            size = root_bytes(len(tensors[name]) // 8)
            data = layer.read_bounded(job / "binding.bin", size * 2)
            roots[name] = data[:size]
            (output / f"{name}.blind").write_bytes(data[size:])
    write_json(output / "roots.json", encode_roots(roots))
    return roots


def projection_shape(p: layer.Projection, lookup: bool) -> dict:
    return {"K": p.fan_in, "N": p.width, "InputLanes": layer.MLP if p.source == "gated" else p.fan_in,
            "InputBits": p.lane_bits, "Lookup": lookup}


def key_name(step: layer.Stage | layer.Projection, lookup: bool) -> str:
    if isinstance(step, layer.Stage):
        return step.kind
    return f"projection-{step.fan_in}-{step.width}" + ("-bits" if not lookup else "-lookup")


def operation(step, phase: str) -> str:
    return f"private-{'stage' if isinstance(step, layer.Stage) else 'projection'}-{phase}"


def native_meta(job: Path, step, position: int, request: dict, lookup: bool) -> None:
    if isinstance(step, layer.Projection):
        write_json(job / "private-projection.json", projection_shape(step, lookup))
    else:
        ctx = layer.digest(canonical([PROTOCOL, "stage", request, step.name]))
        write_json(job / "stage.json", {"Kind": step.kind, "Context": ctx,
                   "Position": position if step.kind == "wide-attention" else 0})


def artifact_paths(lookup: bool) -> set[str]:
    return ({f"weights/{p.name}/{f}" for p in layer.PROJECTIONS for f in compact.MODEL} |
            {f"{key_name(step, lookup)}/rescale.vk" for step in PLAN})


def install_key(binary: Path, destination: Path, step, position: int, lookup: bool) -> None:
    name = key_name(step, lookup)
    private, public = destination / "private" / name, destination / "public" / name
    if (public / "rescale.vk").is_file() and all((private / f).is_file() for f in (*compact.PROVING_KEY, compact.KEY_PIN)):
        return
    with TemporaryDirectory(dir=destination) as path:
        job = Path(path)
        native_meta(job, step, position, {}, lookup)
        compact.command(binary, operation(step, "key"), job)
        private.mkdir(exist_ok=True)
        public.mkdir(exist_ok=True)
        for f in (*compact.PROVING_KEY, compact.KEY_PIN):
            (job / f).replace(private / f)
        (job / "rescale.vk").replace(public / "rescale.vk")


def setup(binary: Path, baseline: Path, destination: Path, lookup: bool = True) -> dict:
    start = perf_counter()
    original = layer.load_installation(baseline / "public")
    destination.mkdir(exist_ok=True)
    private, public = destination / "private", destination / "public"
    (private / "weights").mkdir(parents=True, exist_ok=True)
    (public / "weights").mkdir(parents=True, exist_ok=True)
    provenance = {"base": layer.digest(canonical(original)), "lookup": lookup}
    tag = private / "source.json"
    if tag.is_file() and read_record(tag) != provenance:
        raise ValueError("Setup destination already belongs to a different baseline or rounding backend")
    if (public / "manifest.json").is_file():
        load_installation(public)
        return {"seconds": perf_counter() - start,
                "public_bytes": sum(p.stat().st_size for p in public.rglob("*") if p.is_file())}
    if not tag.is_file():
        write_json(tag, provenance)
    parameters = {name: layer.read_bounded(baseline / "public" / "parameters" / f"{name}.bin", n * 8)
                  for name, n in layer.PARAMETERS.items()}
    parameter_dir = private / "parameters"
    if not (parameter_dir / "roots.json").is_file():
        with TemporaryDirectory(dir=destination) as path:
            work = Path(path) / "parameters"
            binding(binary, parameters, work)
            layer.save_tensors(work, parameters)
            work.replace(parameter_dir)
    for p in layer.PROJECTIONS:
        output = public / "weights" / p.name
        output.mkdir(exist_ok=True)
        for name in compact.MODEL:
            source = baseline / "public" / "weights" / p.name / name
            if not (output / name).is_file():
                compact.link_file(source, output / name)
        source = baseline / "private" / "weights" / f"{p.name}.bin"
        target = private / "weights" / f"{p.name}.bin"
        if not target.is_file():
            compact.reference_weight(source, target)
    for step in {key_name(s, lookup): s for s in PLAN}.values():
        install_key(binary, destination, step, original["position"], lookup)
    manifest = {"protocol": PROTOCOL, "revision": layer.REVISION, "layer": original["layer"],
                "position": original["position"], "weight_lane_policy": original["lane_bits"],
                "weights": original["weights"], "lookup": lookup,
                "parameters": read_record(parameter_dir / "roots.json"),
                "artifacts": {name: digest_file(public / name) for name in sorted(artifact_paths(lookup))}}
    write_json(public / "manifest.json", manifest)
    return {"seconds": perf_counter() - start, "public_bytes": sum(p.stat().st_size for p in public.rglob("*") if p.is_file())}


def load_installation(public: Path) -> dict:
    manifest = read_record(public / "manifest.json")
    if (set(manifest) != {"protocol", "revision", "layer", "position", "weight_lane_policy",
                         "weights", "lookup", "parameters", "artifacts"}
            or manifest["protocol"] != PROTOCOL or manifest["revision"] != layer.REVISION
            or type(manifest["layer"]) is not int or not 0 <= manifest["layer"] < layer.LAYERS
            or type(manifest["position"]) is not int or not 0 <= manifest["position"] < layer.WINDOW
            or type(manifest["lookup"]) is not bool
            or manifest["weight_lane_policy"] not in (layer.LANE_BITS, layer.WIDE_LANE_BITS)
            or set(manifest["weights"]) != {p.name for p in layer.PROJECTIONS}
            or set(manifest["artifacts"]) != artifact_paths(manifest["lookup"])):
        raise ValueError("Invalid trusted private block installation")
    decode_roots(manifest["parameters"], tuple(layer.PARAMETERS), counts(manifest["position"]))
    for path, expected in manifest["artifacts"].items():
        if digest_file(public / path) != expected:
            raise ValueError(f"Trusted verification artifact changed: {path}")
    return manifest


def issue(binary: Path, public: Path, trace: Path, openings: Path, request_path: Path) -> dict:
    manifest = load_installation(public)
    roots = binding(binary, layer.initial_state(manifest, trace), openings)
    return save_request(manifest, roots, request_path)


def issue_committed(public: Path, root_record: Path, request_path: Path) -> dict:
    """Issue a request from independently accepted roots without their openings."""
    manifest = load_installation(public)
    roots = decode_roots(read_record(root_record), layer.STATE, counts(manifest["position"]))
    return save_request(manifest, roots, request_path)


def save_request(manifest: dict, roots: dict, request_path: Path) -> dict:
    request = {"protocol": PROTOCOL, "manifest": layer.digest(canonical(manifest)),
               "nonce": secrets.token_hex(32), "input": encode_roots(roots)}
    with request_path.open("xb") as stream:
        stream.write(canonical(request) + b"\n")
    return request


def load_request(path: Path, manifest: dict) -> tuple[dict, dict]:
    request = read_record(path)
    if (set(request) != {"protocol", "manifest", "nonce", "input"} or request["protocol"] != PROTOCOL
            or request["manifest"] != layer.digest(canonical(manifest))
            or not isinstance(request["nonce"], str) or not layer.HEX.fullmatch(request["nonce"])):
        raise ValueError("Private block request does not match the installed checkpoint and circuit")
    return request, decode_roots(request["input"], layer.STATE, counts(manifest["position"]))


def stage_slices(step) -> tuple:
    if isinstance(step, layer.Projection):
        source = GATE_NAMES if step.source == "gated" else (step.source,)
        return tuple((name, slice(None)) for name in (*source, step.name, f"raw-{step.name}"))
    if step.kind.startswith("wide-silu"):
        start = step.offset // CHUNK * SCALAR
        end = start + root_bytes(step.lanes)
        return (tuple((name, slice(start, end)) for name in step.inputs) +
                tuple((name, slice(None)) for name in step.outputs))
    return tuple((name, slice(None)) for name in (*step.inputs, *step.outputs))


def job_context(step, manifest: dict, request: dict) -> dict:
    # The original static operator name identifies the installed matrix
    # commitments. The private tensor policy is separately pinned in the VK.
    template = replace(step, lane_bits=(step.lane_bits if manifest["weight_lane_policy"] == layer.WIDE_LANE_BITS
                                       else layer.LANE_BITS))
    bound = {"manifest": request["manifest"], "request": request,
             "kv_before": layer.digest(canonical([request["input"]["previous-key"],
                                                   request["input"]["previous-value"]]))}
    return layer.projection_scope(template, manifest["layer"], manifest["position"],
                                  manifest["weights"][step.name], bound)


def prepare_job(job: Path, step, public: Path, manifest: dict, request: dict, roots: dict) -> str:
    job.mkdir()
    native_meta(job, step, manifest["position"], request, manifest["lookup"])
    if isinstance(step, layer.Projection):
        write_json(job / "scope.json", job_context(step, manifest, request))
        compact.copy_files(public / "weights" / step.name, job, compact.MODEL)
    (job / "roots.bin").write_bytes(b"".join(roots[name][shift] for name, shift in stage_slices(step)))
    return key_name(step, manifest["lookup"])


def witness(job: Path, step, private: Path, state: dict, blinds: dict) -> None:
    (job / "blinds.bin").write_bytes(b"".join(blinds[name][shift] for name, shift in stage_slices(step)))
    if isinstance(step, layer.Projection):
        source = GATE_NAMES if step.source == "gated" else (step.source,)
        (job / "projection.in").write_bytes(b"".join(state[name] for name in (*source, step.name, f"raw-{step.name}")))
        compact.reference_weight(private / "weights" / f"{step.name}.bin", job / "right.bin")
    else:
        (job / "stage.in").write_bytes(layer.inputs_for(step, state))
        (job / "stage.out").write_bytes(b"".join(state[name] for name in step.outputs))


def proof_name(step) -> str:
    return "projection.proof" if isinstance(step, layer.Projection) else "stage.proof"


def proof_size(step) -> int:
    return 196 + (32 * step.fan_in if isinstance(step, layer.Projection) else 0)


def prove(binary: Path, installation: Path, request_path: Path, trace: Path, openings: Path,
          receipt: Path, *, workers: WorkerPool | None = None, handoff: Path | None = None) -> dict:
    start = perf_counter()
    private, public = installation / "private", installation / "public"
    manifest = load_installation(public)
    request, initial = load_request(request_path, manifest)
    dims = counts(manifest["position"])
    state = layer.initial_state(manifest, trace)
    sources = {name: openings for name in layer.STATE}
    parameters = private / "parameters"
    sources.update({name: parameters for name in layer.PARAMETERS})
    state.update({name: layer.read_bounded(parameters / f"{name}.bin", dim * 8)
                  for name, dim in layer.PARAMETERS.items()})
    for step in PLAN:
        state.update(layer.read_step(trace, step, dims))
        if isinstance(step, layer.Projection):
            state[f"raw-{step.name}"] = layer.read_bounded(trace / "raw" / f"{step.name}.bin", step.width * 8)
    if receipt.exists() or (handoff is not None and handoff.exists()):
        raise FileExistsError("Use fresh receipt and handoff output paths")
    with TemporaryDirectory(dir=receipt.parent) as folder:
        work = Path(folder)
        internal = work / "internal"
        emitted = binding(binary, {name: state[name] for name in (*OUTPUTS, *RAW_NAMES)}, internal)
        sources.update({name: internal for name in emitted})
        roots = decode_roots(manifest["parameters"], tuple(layer.PARAMETERS), dims) | initial | emitted
        blinds = {name: layer.read_bounded(root / f"{name}.blind", root_bytes(dims[name]))
                  for name, root in sources.items()}
        prepared = perf_counter()
        groups = {}
        for step in PLAN:
            job = work / step.name
            key = prepare_job(job, step, public, manifest, request, roots)
            witness(job, step, private, state, blinds)
            groups.setdefault((operation(step, "prove"), key), []).append(job)
        stats = {}
        for (action, key), jobs in groups.items():
            source = private / key
            pin = (source / compact.KEY_PIN).read_text(encoding="ascii").strip()
            rows = (workers.prove(action, jobs, source, pin) if workers else
                    compact.command(binary, action, *jobs, key_pin=pin, key_root=source, emit=False))
            stats.update({job.name: row for job, row in zip(jobs, rows, strict=True)})
            print(canonical({"phase": "private_group_proved", "key": key, "jobs": len(jobs),
                             "seconds": sum(row["seconds"] for row in rows)}).decode(), flush=True)
        result = work / "receipt"
        result.mkdir()
        write_json(result / "roots.json", encode_roots(emitted))
        for step in PLAN:
            shutil.copyfile(work / step.name / proof_name(step), result / f"{step.name}.proof")
        if handoff is not None:
            handoff.mkdir(mode=0o700)
            boundaries = {"activation": "output", "previous-key": "next-key", "previous-value": "next-value"}
            for target, source in boundaries.items():
                (handoff / f"{target}.bin").write_bytes(state[source])
                (handoff / f"{target}.blind").write_bytes(blinds[source])
            write_json(handoff / "roots.json", encode_roots({t: emitted[s] for t, s in boundaries.items()}))
        result.rename(receipt)
    return {"seconds": perf_counter() - start, "capture_commitments_seconds": prepared - start,
            "stages": stats, "segments": len(PLAN),
            "bytes": sum(path.stat().st_size for path in receipt.iterdir())}


def verify(binary: Path, public: Path, request_path: Path, receipt: Path) -> dict:
    start = perf_counter()
    manifest = load_installation(public)
    request, initial = load_request(request_path, manifest)
    dims = counts(manifest["position"])
    if {f.name for f in receipt.iterdir()} != {"roots.json", *(f"{s.name}.proof" for s in PLAN)}:
        raise ValueError("Private receipt contains unexpected artifacts")
    emitted = decode_roots(read_record(receipt / "roots.json"), (*OUTPUTS, *RAW_NAMES), dims)
    roots = decode_roots(manifest["parameters"], tuple(layer.PARAMETERS), dims) | initial | emitted
    stages = {}
    with TemporaryDirectory() as folder:
        work = Path(folder)
        groups = {}
        for step in PLAN:
            job = work / step.name
            key = prepare_job(job, step, public, manifest, request, roots)
            compact.copy_files(public / key, job, ("rescale.vk",))
            data = layer.read_bounded(receipt / f"{step.name}.proof", proof_size(step))
            (job / proof_name(step)).write_bytes(data)
            groups.setdefault(operation(step, "verify"), []).append(job)
        for action, jobs in groups.items():
            rows = compact.command(binary, action, *jobs, emit=False)
            stages.update({job.name: row for job, row in zip(jobs, rows, strict=True)})
    boundaries = {"activation": "output", "previous-key": "next-key", "previous-value": "next-value"}
    return {"seconds": perf_counter() - start, "revision": manifest["revision"], "layer": manifest["layer"],
            "position": manifest["position"], "nonce": request["nonce"], "segments": len(PLAN),
            "bytes": sum(path.stat().st_size for path in receipt.iterdir()), "stages": stages,
            "accepted": encode_roots({t: emitted[s] for t, s in boundaries.items()})}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    phases = parser.add_subparsers(dest="operation", required=True)
    for command, names in (
        ("setup", ("binary", "baseline", "destination")),
        ("issue", ("binary", "public", "trace", "openings", "request_path")),
        ("issue-committed", ("public", "root_record", "request_path")),
        ("prove", ("binary", "installation", "request_path", "trace", "openings", "receipt")),
        ("verify", ("binary", "public", "request_path", "receipt")),
    ):
        phase = phases.add_parser(command)
        for name in names:
            phase.add_argument(name, type=Path)
        if command == "setup":
            phase.add_argument("--lookup", action=argparse.BooleanOptionalAction, default=True)
        if command == "prove":
            phase.add_argument("--handoff", type=Path)
    args = parser.parse_args()
    operation_name = args.operation
    del args.operation
    handlers = {"setup": setup, "issue": issue, "issue-committed": issue_committed, "prove": prove, "verify": verify}
    result = handlers[operation_name](**vars(args))
    print(canonical(result).decode(), flush=True)


if __name__ == "__main__":
    main()
