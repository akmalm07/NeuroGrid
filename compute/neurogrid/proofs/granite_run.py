"""Prompt-to-reply verification over public-opening Granite Q18 receipts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
import argparse
import json
import re
import secrets
import shutil
from tempfile import TemporaryDirectory
import time

from neurogrid.metrics import peak_memory
from neurogrid.models.manifest import REVISION, WINDOW
from neurogrid.proofs import granite_boundary as boundary, granite_layer as layer
from neurogrid.serialization import canonical, write_json

PROTOCOL = "neurogrid-granite-run-q18-public-v1"
EOS = 100257
UNIT = re.compile(r"p([0-9]{2})-(?:l([0-9]{2})|head)")
JSON_LIMIT = 1 << 20


def json_at(path: Path):
    result = json.loads(layer.read_bounded(path, JSON_LIMIT, exact=False))
    if not isinstance(result, dict):
        raise ValueError(f"Expected an object in {path.name}")
    return result


def unit(position: int, layer_id: int | None) -> str:
    return f"p{position:02d}-" + (f"l{layer_id:02d}" if layer_id is not None else "head")


def pin(data: object) -> str:
    return layer.digest(canonical(data))


def empty_cache(layer_id: int) -> str:
    return layer.cache_root(layer_id, 0, b"", b"")


def layer_claim(manifest: dict, request: dict, activation: str, cache: str) -> dict:
    nonce = layer.digest(canonical([PROTOCOL, request, manifest["position"], manifest["layer"]]))
    return layer.bound_request(manifest, nonce, activation, cache)


@contextmanager
def staged_directory(target: Path):
    """Publish a complete directory on the same volume, leaving no partial receipt."""
    with TemporaryDirectory(prefix=".pending-", dir=target.parent) as directory:
        staging = Path(directory) / "data"
        yield staging
        if target.exists():
            raise FileExistsError(target)
        staging.rename(target)


def setup(binary: Path, checkpoint: Path, installation: Path, positions: int, *, wide: bool = True) -> dict:
    if type(positions) is not int or not 1 <= positions <= WINDOW:
        raise ValueError("Invalid Granite run setup length")
    installation.mkdir(exist_ok=True)
    public = installation / "public"
    units = installation / "units"
    public.mkdir(exist_ok=True)
    units.mkdir(exist_ok=True)
    model_path = public / "run.json"
    if model_path.exists():
        raise FileExistsError(model_path)
    manifests = {}
    start = time.perf_counter()
    first = units / unit(0, 0)
    for position in range(positions):
        for index in range(layer.LAYERS):
            name = unit(position, index)
            target = units / name
            if not target.exists():
                with staged_directory(target) as location:
                    reuse = units / unit(position, 0) if index else (first if position else None)
                    same = units / unit(0, index) if position else None
                    layer.setup(binary, checkpoint, location, index, position, reuse=reuse, same_layer=same,
                                batched=True, wide=wide)
            model = layer.load_installation(target / "public")
            if ((model["position"], model["layer"]) != (position, index)
                    or model["protocol"] != (layer.WIDE_PROTOCOL if wide else layer.BATCHED_PROTOCOL)):
                raise ValueError("A resumed installation contains a misplaced layer")
            if not (public / name).exists():
                with staged_directory(public / name) as location:
                    shutil.copytree(target / "public", location, copy_function=layer.compact.link_file)
            if layer.load_installation(public / name) != model:
                raise ValueError("A resumed public layer differs from the worker installation")
            manifests[name] = pin(model)

    target = units / "boundary"
    if not target.exists():
        with staged_directory(target) as location:
            boundary.setup(binary, checkpoint, location, first)
    if not (public / "boundary").exists():
        with staged_directory(public / "boundary") as location:
            shutil.copytree(target / "public", location, copy_function=layer.compact.link_file)
    model = boundary.load(public / "boundary")
    if model != boundary.load(target / "public"):
        raise ValueError("A resumed public boundary differs from the worker installation")
    write_json(model_path, {"protocol": PROTOCOL, "revision": REVISION, "positions": positions,
                           "boundary": pin(model), "units": manifests})
    return {"phase": "granite_run_setup", "positions": positions, "layers": len(manifests),
            "seconds": time.perf_counter() - start, **peak_memory()}


def installation_manifest(public: Path) -> dict:
    manifest = json_at(public / "run.json")
    if (set(manifest) != {"protocol", "revision", "positions", "boundary", "units"}
            or manifest["protocol"] != PROTOCOL or manifest["revision"] != REVISION
            or type(manifest["positions"]) is not int or not 1 <= manifest["positions"] <= WINDOW
            or not layer.HEX.fullmatch(manifest["boundary"])
            or set(manifest["units"]) != {unit(pos, index) for pos in range(manifest["positions"])
                                         for index in range(layer.LAYERS)}):
        raise ValueError("Invalid Granite run installation")
    return manifest


def validate_tokens(tokens: list[int]) -> None:
    if (not isinstance(tokens, list) or not 1 <= len(tokens) <= WINDOW
            or any(type(token) is not int or not 0 <= token < boundary.VOCAB for token in tokens)):
        raise ValueError("Invalid Granite token IDs")


def validate_request(manifest: dict, request: dict) -> None:
    if (set(request) != {"protocol", "installation", "nonce", "prompt", "max_tokens"}
            or request["protocol"] != PROTOCOL or request["installation"] != pin(manifest)
            or not isinstance(request["nonce"], str) or not layer.HEX.fullmatch(request["nonce"])
            or type(request["max_tokens"]) is not int or not 1 <= request["max_tokens"] <= WINDOW):
        raise ValueError("Granite run request differs from its independently retained installation")
    validate_tokens(request["prompt"])
    if len(request["prompt"]) + request["max_tokens"] - 1 > manifest["positions"]:
        raise ValueError("Generation exceeds the installed proof positions")


def issue(public: Path, prompt: list[int], max_tokens: int, target: Path) -> dict:
    manifest = installation_manifest(public)
    request = {"protocol": PROTOCOL, "installation": pin(manifest), "nonce": secrets.token_hex(32),
               "prompt": prompt, "max_tokens": max_tokens}
    validate_request(manifest, request)
    with target.open("xb") as stream:
        stream.write(canonical(request))
    return request


def open_issued(public: Path, request_file: Path) -> tuple[dict, dict]:
    manifest = installation_manifest(public)
    request = json_at(request_file)
    validate_request(manifest, request)
    return manifest, request


def installed_boundary(public: Path, manifest: dict) -> dict:
    model = boundary.load(public / "boundary")
    if pin(model) != manifest["boundary"]:
        raise ValueError("Granite boundary is not the issued trusted checkpoint installation")
    return model


def open_model(public: Path, request_file: Path) -> tuple[dict, dict, dict]:
    manifest, request = open_issued(public, request_file)
    return manifest, request, installed_boundary(public, manifest)


def installed_layer(public: Path, manifest: dict, position: int, index: int) -> tuple[Path, dict]:
    name = unit(position, index)
    installed = public / name
    model = layer.load_installation(installed)
    if ((model["position"], model["layer"]) != (position, index)
            or model["protocol"] not in (layer.WIDE_PROTOCOL, layer.BATCHED_PROTOCOL)
            or pin(model) != manifest["units"].get(name)):
        raise ValueError("Layer is not the issued Granite model, position and order")
    return installed, model


def token_at(request: dict, reply: list[int], position: int) -> int:
    prompt = request["prompt"]
    return prompt[position] if position < len(prompt) else reply[position - len(prompt)]


def publish_job(spool: Path, name: str, receipt: Path, claim: dict) -> None:
    # The producer creates all trace files before publishing the canonical job.
    # Workers use only the configured roots and the fixed unit identifier.
    source = receipt / "traces" / name
    with staged_directory(spool / name) as target:
        target.mkdir()
        shutil.copytree(source, target / "trace", copy_function=layer.compact.link_file)
        write_json(target / "job.json", claim)
    shutil.rmtree(source)


def worker(binary: Path, installation: Path, request_file: Path, spool: Path,
           name: str, output: Path) -> dict:
    match = UNIT.fullmatch(name)
    if match is None:
        raise ValueError("Invalid Granite proof unit")
    position = int(match[1])
    index = int(match[2]) if match[2] is not None else None
    manifest, request = open_issued(installation / "public", request_file)
    if position >= len(request["prompt"]) + request["max_tokens"] - 1 or (
            index is not None and index >= layer.LAYERS) or (
            index is None and position < len(request["prompt"]) - 1):
        raise ValueError("Proof unit is outside the requested computation")
    claim = json_at(spool / name / "job.json")
    trace = spool / name / "trace"
    with staged_directory(output / name) as target:
        if index is None:
            if (set(claim) != {"input"} or not isinstance(claim["input"], str)
                    or not layer.HEX.fullmatch(claim["input"])):
                raise ValueError("Invalid output head task")
            model = installed_boundary(installation / "public", manifest)
            report = boundary.prove(binary, installation / "units" / "boundary", model, request,
                                    position, claim["input"], trace, target)
        else:
            _, model = installed_layer(installation / "public", manifest, position, index)
            if (not all(isinstance(claim.get(key), str) and layer.HEX.fullmatch(claim[key])
                        for key in ("input", "kv_before"))
                    or claim != layer_claim(model, request, claim["input"], claim["kv_before"])):
                raise ValueError("Layer task is outside the issued transcript")
            private_unit = installation / "units" / name
            if layer.load_installation(private_unit / "public") != model:
                raise ValueError("Worker layer installation differs from the pinned public copy")
            with TemporaryDirectory() as scratch:
                request_copy = Path(scratch) / "request.json"
                write_json(request_copy, claim)
                report = layer.prove(binary, private_unit, request_copy, trace, target)
    return report | {"unit": name}


def worker_loop(binary: Path, installation: Path, request_file: Path, spool: Path, output: Path,
                *, shard: int, shards: int, idle_seconds: float) -> dict:
    if not 0 <= shard < shards or not 0 < idle_seconds < float("inf"):
        raise ValueError("Invalid Granite worker shard or timeout")
    _, request = open_issued(installation / "public", request_file)
    issued = pin(request)
    start = idle_since = time.perf_counter()
    completed = set()
    while True:
        found = {entry.name for entry in spool.iterdir() if entry.is_dir() and UNIT.fullmatch(entry.name)} \
            if spool.is_dir() else set()
        owned = {name for name in found if int(layer.digest(name.encode())[:16], 16) % shards == shard}
        for name in sorted(owned - completed):
            if not (output / name).exists():
                print(json.dumps(worker(binary, installation, request_file, spool, name, output)), flush=True)
            completed.add(name)
            idle_since = time.perf_counter()
        done = spool / "complete" / "job.json"
        if done.is_file():
            marker = json_at(done)
            if marker != {"request": issued, "units": sorted(found)}:
                # A directory listing taken just before completion can miss a
                # just-published unit. A later scan will see the complete set.
                if marker.get("request") != issued:
                    raise ValueError("Granite completion marker belongs to a different request")
            else:
                return {"phase": "granite_worker_loop", "shard": shard, "shards": shards,
                        "units": sorted(completed), "seconds": time.perf_counter() - start}
        if time.perf_counter() - idle_since >= idle_seconds:
            raise TimeoutError("Granite worker spool did not make progress before the idle timeout")
        time.sleep(0.25)


def capture(binary: Path, installation: Path, request_file: Path, spool: Path, output: Path,
            *, workers: int = 0, max_pending: int = 0) -> dict:
    if workers < 0 or max_pending < 0:
        raise ValueError("Invalid Granite proof worker settings")
    manifest, request, model = open_model(installation / "public", request_file)
    start = time.perf_counter()
    output.mkdir()
    (output / "receipts").mkdir()
    (output / "embeddings").mkdir()
    (output / "traces").mkdir()
    spool.mkdir()
    reply = []
    caches = [(b"", b"")] * layer.LAYERS
    pending, reports = [], []
    published = []
    inference = witness = queue_wait = spool_seconds = 0.0
    spool_bytes = 0

    with (ThreadPoolExecutor(max_workers=workers) if workers else nullcontext()) as executor:
        def submit(name: str, claim: dict) -> None:
            nonlocal queue_wait, spool_seconds, spool_bytes
            started = time.perf_counter()
            publish_job(spool, name, output, claim)
            published.append(name)
            spool_bytes += sum(path.stat().st_size for path in (spool / name).rglob("*") if path.is_file())
            spool_seconds += time.perf_counter() - started
            if executor is not None:
                if max_pending and len(pending) >= max_pending:
                    started = time.perf_counter()
                    reports.append(pending.pop(0).result())
                    queue_wait += time.perf_counter() - started
                pending.append(executor.submit(worker, binary, installation, request_file, spool,
                                               name, output / "receipts"))

        positions = len(request["prompt"]) + request["max_tokens"] - 1
        for position in range(positions):
            started = time.perf_counter()
            token = token_at(request, reply, position)
            opening = boundary.open_embedding(installation / "units" / "boundary" / "private", token)
            activation = boundary.check_embedding(model["embedding"], token, opening)
            inference += time.perf_counter() - started
            started = time.perf_counter()
            (output / "embeddings" / f"p{position:02d}.bin").write_bytes(opening)
            witness += time.perf_counter() - started
            for index, (key, value) in enumerate(caches):
                name = unit(position, index)
                _, installed = installed_layer(installation / "public", manifest, position, index)
                claim = layer_claim(installed, request, layer.digest(activation),
                                    layer.cache_root(index, position, key, value))
                trace = output / "traces" / name
                with TemporaryDirectory() as scratch:
                    source = Path(scratch)
                    layer.save_tensors(source, dict(zip(layer.STATE, (activation, key, value), strict=True)))
                    write_json(source / "request.json", claim)
                    details = layer.trace(binary, installation / "units" / name, source / "request.json",
                                          source, trace)
                inference += details["inference_seconds"]
                witness += details["witness_seconds"]
                counts = layer.sizes(position)
                activation = layer.read_bounded(trace / "output.bin", boundary.ROW_BYTES)
                caches[index] = tuple(layer.read_bounded(trace / f"{item}.bin", 8 * counts[item])
                                      for item in ("next-key", "next-value"))
                submit(name, claim)
            if position >= len(request["prompt"]) - 1:
                name = unit(position, None)
                token, details = boundary.trace(binary, installation / "units" / "boundary", model, request,
                                                position, activation, output / "traces" / name)
                reply.append(token)
                inference += details["inference_seconds"]
                witness += details["witness_seconds"]
                submit(name, {"input": layer.digest(activation)})
                if token == EOS:
                    break
        capture_seconds = time.perf_counter() - start
        with staged_directory(spool / "complete") as complete:
            complete.mkdir()
            write_json(complete / "job.json", {"request": pin(request), "units": sorted(published)})
        reports.extend(task.result() for task in pending)
    write_json(output / "reply.json", {"tokens": reply})
    (output / "traces").rmdir()
    worker_peak = max((stage.get("process_peak_resident_bytes", 0)
                       for report in reports for stage in report.get("stages", {}).values()), default=0)
    return {"phase": "granite_run_capture", "provisional_tokens": reply, "positions": position + 1,
            "inference_seconds": inference, "witness_seconds": witness,
            "capture_seconds": capture_seconds, "queue_wait_seconds": queue_wait,
            "spool_bytes": spool_bytes, "spool_seconds": spool_seconds,
            "proof_wait_after_capture_seconds": time.perf_counter() - start - capture_seconds,
            "worker_proving_seconds_sum": sum(report.get("seconds", 0) for report in reports),
            "worker_peak_resident_bytes": worker_peak or None,
            "seconds": time.perf_counter() - start, **peak_memory(), "worker_reports": reports}


def reply_tokens(request: dict, submitted: dict) -> list[int]:
    if set(submitted) != {"tokens"}:
        raise ValueError("Invalid Granite reply")
    reply = submitted["tokens"]
    validate_tokens(reply)
    if (len(reply) > request["max_tokens"] or EOS in reply[:-1]
            or len(reply) < request["max_tokens"] and reply[-1] != EOS):
        raise ValueError("Granite reply violates the issued length or EOS policy")
    return reply


def verify(binary: Path, public: Path, request_file: Path, bundle: Path) -> dict:
    start = time.perf_counter()
    manifest, request, model = open_model(public, request_file)
    submitted = json_at(bundle / "reply.json")
    reply = reply_tokens(request, submitted)
    roots = [empty_cache(index) for index in range(layer.LAYERS)]
    verified = []
    expected_units = set()
    expected_embeddings = set()
    payload = len(canonical(submitted))
    proof_bytes = 0
    positions = len(request["prompt"]) + len(reply) - 1
    with TemporaryDirectory() as scratch:
        for position in range(positions):
            filename = f"p{position:02d}.bin"
            expected_embeddings.add(filename)
            opening = layer.read_bounded(bundle / "embeddings" / filename, boundary.ROW_BYTES + boundary.DEPTH * 32)
            activation = layer.digest(boundary.check_embedding(model["embedding"],
                                                               token_at(request, verified, position), opening))
            payload += len(opening)
            for index, cache in enumerate(roots):
                name = unit(position, index)
                expected_units.add(name)
                installed, layer_model = installed_layer(public, manifest, position, index)
                layer_request = Path(scratch) / f"{name}.json"
                write_json(layer_request, layer_claim(layer_model, request, activation, cache))
                report = layer.verify(binary, installed, layer_request, bundle / "receipts" / name)
                roots[index] = report["kv_after"]
                activation = report["output"]
                payload += report["bundle_bytes"]
                proof_bytes += report["proof_bytes"]
            if position >= len(request["prompt"]) - 1:
                name = unit(position, None)
                expected_units.add(name)
                token, report = boundary.verify(binary, public / "boundary", model, request,
                                                position, activation, bundle / "receipts" / name)
                if token != reply[len(verified)]:
                    raise ValueError("Granite reply token differs from the proven greedy output")
                verified.append(token)
                payload += report["bundle_bytes"]
                proof_bytes += report["proof_bytes"]
    if ({item.name for item in (bundle / "receipts").iterdir()} != expected_units
            or {item.name for item in (bundle / "embeddings").iterdir()} != expected_embeddings):
        raise ValueError("Granite receipt envelope contains unexpected units")
    return {"phase": "granite_run_verify", "revision": REVISION, "tokens": verified, "positions": positions,
            "units": len(expected_units), "bytes": payload, "proof_bytes": proof_bytes,
            "seconds": time.perf_counter() - start, **peak_memory()}


def add_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="phase", required=True)
    for name, paths in (
        ("setup", ("binary", "checkpoint", "installation")),
        ("issue", ("public", "request")),
        ("capture", ("binary", "installation", "request", "spool", "output")),
        ("worker", ("binary", "installation", "request", "spool", "output")),
        ("worker-loop", ("binary", "installation", "request", "spool", "output")),
        ("verify", ("binary", "public", "request", "output")),
        ("pack", ("public", "request", "output", "archive")),
        ("verify-packed", ("binary", "public", "request", "archive")),
        ("transfer-profile", ("archive",)),
        ("compare-checkpoint", ("binary", "checkpoint")),
    ):
        command = sub.add_parser(name)
        for path in paths:
            command.add_argument(path, type=Path)
        if name == "setup":
            command.add_argument("--positions", type=int, required=True)
        if name in ("issue", "compare-checkpoint"):
            command.add_argument("--prompt-ids", nargs="+", type=int, required=True)
            command.add_argument("--max-tokens", type=int, default=2)
        if name == "compare-checkpoint":
            command.add_argument("--threads", type=int, default=4)
        if name == "capture":
            command.add_argument("--workers", type=int, default=0)
            command.add_argument("--max-pending", type=int, default=0)
        if name == "worker":
            command.add_argument("unit")
        if name == "worker-loop":
            command.add_argument("--shard", type=int, default=0)
            command.add_argument("--shards", type=int, default=1)
            command.add_argument("--idle-seconds", type=float, default=600)


def dispatch(args) -> None:
    match args.phase:
        case "setup":
            result = setup(args.binary.resolve(), args.checkpoint, args.installation, args.positions)
        case "issue":
            result = issue(args.public, args.prompt_ids, args.max_tokens, args.request)
        case "capture":
            result = capture(args.binary.resolve(), args.installation, args.request, args.spool, args.output,
                             workers=args.workers, max_pending=args.max_pending)
        case "worker":
            result = worker(args.binary.resolve(), args.installation, args.request, args.spool, args.unit, args.output)
        case "worker-loop":
            result = worker_loop(args.binary.resolve(), args.installation, args.request, args.spool, args.output,
                                 shard=args.shard, shards=args.shards, idle_seconds=args.idle_seconds)
        case "verify":
            result = verify(args.binary.resolve(), args.public, args.request, args.output)
        case "pack":
            from neurogrid.proofs import granite_transport

            result = granite_transport.package(args.public, args.request, args.output, args.archive)
        case "verify-packed":
            from neurogrid.proofs import granite_transport

            result = granite_transport.verify(args.binary.resolve(), args.public, args.request, args.archive)
        case "transfer-profile":
            from neurogrid.proofs import granite_transport

            result = granite_transport.loopback(args.archive)
        case "compare-checkpoint":
            from neurogrid.benchmarks.granite_q18 import compare

            result = compare(args.binary.resolve(), args.checkpoint, args.prompt_ids, args.max_tokens, args.threads)
    print(json.dumps(result), flush=True)
