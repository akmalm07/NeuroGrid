"""Public-opening proof receipts for a single Granite Q18 decode layer."""

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
import re
import secrets
import shutil
import struct
from tempfile import TemporaryDirectory
import time

from neurogrid.metrics import peak_memory
from neurogrid.models.manifest import MANIFEST, REVISION, WINDOW
from neurogrid.proofs import TENSOR_PROJECTION_PROTOCOL as PROJECTION_PROTOCOL, compact
from neurogrid.proofs.granite_worker import WorkerPool
from neurogrid.serialization import canonical, digest_file, read_json, write_json

PROTOCOL = "neurogrid-granite-layer-q18-v1"
BATCHED_PROTOCOL = "neurogrid-granite-layer-q18-v2"
WIDE_PROTOCOL = "neurogrid-granite-layer-q18-v3"
WIDTH = MANIFEST["width"]
LAYERS = MANIFEST["shards"] * MANIFEST["layersPerShard"]
HEAD = 128
KV = 1024
MLP = 12800
TILE = 512
LANE_BITS = 27
WIDE_LANE_BITS = 35
WIDE_GATE_BITS = 52
HEX = re.compile(r"[a-f0-9]{64}")
STATE = ("activation", "previous-key", "previous-value")


@dataclass(frozen=True)
class Projection:
    name: str
    weight: str
    source: str
    start: int
    width: int
    fan_in: int = WIDTH
    lane_bits: int = LANE_BITS


PROJECTIONS = (
    Projection("q", "self_attn.q_proj", "normalized", 0, WIDTH),
    Projection("k", "self_attn.k_proj", "normalized", 0, KV),
    Projection("v", "self_attn.v_proj", "normalized", 0, KV),
    Projection("o", "self_attn.o_proj", "attention", 0, WIDTH),
    *(Projection(f"{part}-{i}", f"mlp.{part}_proj", "post-norm", start, min(WIDTH, MLP - start))
      for part in ("gate", "up") for i, start in enumerate(range(0, MLP, WIDTH))),
    Projection("down", "mlp.down_proj", "gated", 0, WIDTH, 16384),
)


@dataclass(frozen=True)
class Stage:
    name: str
    kind: str
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    offset: int = 0
    lanes: int = TILE


NORM = Stage("input-norm", "norm", ("activation", "input-weight"), ("normalized",))
ATTENTION = Stage("attention", "attention", ("q", "k", "v", "previous-key", "previous-value", "cos", "sin"),
                  ("attention", "next-key", "next-value"))
ATTENTION_RESIDUAL = Stage("attention-residual", "residual", ("activation", "o"), ("post-attention",))
POST_NORM = Stage("post-norm", "norm", ("post-attention", "post-weight"), ("post-norm",))
SILU = tuple(Stage(f"silu-{i}", "silu", (f"gate-{part}", f"up-{part}"), (f"gated-{i}",), offset)
             for i in range(MLP // TILE) for part, offset in (divmod(i * TILE, WIDTH),))
OUTPUT = Stage("output", "residual", ("post-attention", "down"), ("output",))
PLAN = (NORM, *PROJECTIONS[:3], ATTENTION, PROJECTIONS[3], ATTENTION_RESIDUAL,
        POST_NORM, *PROJECTIONS[4:-1], *SILU, PROJECTIONS[-1], OUTPUT)
WIDE_SILU = tuple(Stage(f"gated-batch-{start}", "silu-2048" if width == 4 * TILE else "silu",
                        (f"gate-{part}", f"up-{part}"), (f"gated-batch-{start}",), offset, width)
                  for start in range(0, MLP, 4 * TILE)
                  for part, offset in (divmod(start, WIDTH),)
                  for width in (min(4 * TILE, MLP - start),))
BATCHED_PLAN = (*PLAN[:PLAN.index(SILU[0])], *WIDE_SILU, PROJECTIONS[-1], OUTPUT)
WIDE_PLAN = tuple(
    replace(step, lane_bits=WIDE_GATE_BITS if step.source == "gated" else WIDE_LANE_BITS)
    if isinstance(step, Projection) else
    replace(step, kind="wide-norm-lookup" if step.kind == "norm" else "wide-" + step.kind)
    for step in BATCHED_PLAN
)
WIDTHS = tuple(sorted({p.width for p in PROJECTIONS}))
PARAMETERS = {"input-weight": WIDTH, "post-weight": WIDTH, "cos": HEAD, "sin": HEAD}


def plan_for(manifest: dict) -> tuple:
    if manifest["protocol"] == WIDE_PROTOCOL:
        return WIDE_PLAN
    return BATCHED_PLAN if manifest["protocol"] == BATCHED_PROTOCOL else PLAN


def sizes(position: int, plan: tuple = PLAN) -> dict[str, int]:
    return PARAMETERS | {
        "activation": WIDTH, "normalized": WIDTH, "attention": WIDTH, "post-attention": WIDTH,
        "post-norm": WIDTH, "output": WIDTH, "previous-key": position * KV, "previous-value": position * KV,
        "next-key": (position + 1) * KV, "next-value": (position + 1) * KV,
    } | {p.name: p.width for p in PROJECTIONS} | {
        s.outputs[0]: s.lanes for s in plan if isinstance(s, Stage) and s.kind.removeprefix("wide-").startswith("silu")
    }


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def read_bounded(path: Path, maximum: int, exact: bool = True) -> bytes:
    if not path.is_file():
        raise ValueError(f"Missing artifact {path.name}")
    with path.open("rb") as stream:
        data = stream.read(maximum + 1)
    if len(data) > maximum or (exact and len(data) != maximum):
        raise ValueError(f"Invalid artifact size for {path.name}")
    return data


def cache_root(layer: int, length: int, key: bytes, value: bytes) -> str:
    return digest(canonical([PROTOCOL, "kv", layer, length, digest(key), digest(value)]))


def metadata(stage: Stage, manifest: dict, request: dict) -> dict:
    return {
        "Kind": stage.kind,
        "Position": manifest["position"] if stage.kind.removeprefix("wide-") == "attention" else 0,
        "Context": digest(canonical([PROTOCOL, "stage", request, stage.name])),
    }


def projection_scope(p: Projection, layer: int, position: int, weight: str,
                     request: dict | None = None, left: bytes = b"") -> dict:
    empty = "0" * 64
    policy = {WIDE_LANE_BITS: "wide.", WIDE_GATE_BITS: "wide-gated."}.get(p.lane_bits, "")
    return {
        "Protocol": PROJECTION_PROTOCOL, "Model": REVISION, "Layer": layer, "Position": position,
        "Operation": policy + f"layer{layer}.{p.weight}.{p.start}",
        "Q": 18, "M": 1, "K": p.fan_in, "N": p.width,
        "Request": digest(canonical([PROTOCOL, "projection", request])) if request else empty,
        "Prompt": request["manifest"] if request else empty,
        # This operation leaves the incoming cache anchor unchanged. The attention
        # circuit proves the transition to the outgoing cache tensors.
        "KVBefore": request["kv_before"] if request else empty,
        "KVAfter": request["kv_before"] if request else empty,
        "Left": digest(left), "Right": weight,
    }


def projection_left(state: dict[str, bytes], p: Projection) -> bytes:
    values = state[p.source]
    lanes = tuple(value for (value,) in struct.iter_unpack("<q", values))
    if len(lanes) > p.fan_in:
        raise ValueError("Projection input exceeds the installed fan-in")
    if any(not -(1 << p.lane_bits) < value < 1 << p.lane_bits for value in lanes):
        raise ValueError("Projection input exceeds signed Q18 bounds")
    representation = "i" if p.lane_bits == LANE_BITS else "q"
    return struct.pack(f"<{len(lanes)}{representation}", *lanes) + bytes(
        (p.fan_in - len(lanes)) * struct.calcsize(representation))


def public_files(protocol: str = PROTOCOL) -> set[str]:
    kinds = {step.kind for step in plan_for({"protocol": protocol}) if isinstance(step, Stage)}
    return ({f"parameters/{name}.bin" for name in PARAMETERS} |
            {f"weights/{p.name}/{name}" for p in PROJECTIONS for name in compact.MODEL} |
            {f"{key}/rescale.vk" for key in (*kinds, *(f"width-{n}" for n in WIDTHS))})


def load_installation(public: Path) -> dict:
    manifest = read_json(public / "manifest.json")
    if (set(manifest) != {"protocol", "revision", "layer", "position", "lane_bits", "weights", "artifacts"}
            or manifest["protocol"] not in (PROTOCOL, BATCHED_PROTOCOL, WIDE_PROTOCOL)
            or manifest["revision"] != REVISION
            or manifest["lane_bits"] != (WIDE_LANE_BITS if manifest["protocol"] == WIDE_PROTOCOL else LANE_BITS)
            or type(manifest["layer"]) is not int or not 0 <= manifest["layer"] < LAYERS
            or type(manifest["position"]) is not int or not 0 <= manifest["position"] < WINDOW
            or set(manifest["weights"]) != {p.name for p in PROJECTIONS}
            or set(manifest["artifacts"]) != public_files(manifest["protocol"])):
        raise ValueError("Unexpected Granite layer installation")
    for filename, expected in manifest["artifacts"].items():
        if digest_file(public / filename) != expected:
            raise ValueError(f"Installed verification artifact differs from manifest: {filename}")
    return manifest


def key_state(installation: Path, key: str, job: Path) -> str | None:
    source = installation / "private" / key
    compact.link_files(source, job, compact.PROVING_KEY)
    return proving_key_pin(source)


def proving_key_pin(source: Path) -> str | None:
    pin = (source / compact.KEY_PIN).read_text(encoding="ascii").strip()
    proving_key = source / "rescale.pk"
    if proving_key.stat().st_size > 1 << 30:
        if digest_file(proving_key) != pin:
            raise ValueError("Proving key differs from its trusted installation pin")
        # Use the native checked decoder when the key exceeds the in-memory fast path.
        return None
    return pin


def install_key(binary: Path, installation: Path, name: str, operation: str, claim: dict) -> None:
    private = installation / "private" / name
    public = installation / "public" / name
    private.mkdir()
    public.mkdir()
    write_json(private / ("stage.json" if operation == "layer-key" else "scope.json"), claim)
    compact.command(binary, operation, private)
    (private / "rescale.vk").replace(public / "rescale.vk")


def quantize(values, dtype: str, *, lane_bits: int = LANE_BITS):
    import numpy as np

    scaled = np.asarray(values, dtype=np.float64) * (1 << 18)
    rounded = np.copysign(np.floor(np.abs(scaled) + 0.5), scaled)
    if not np.all(np.isfinite(rounded) & (np.abs(rounded) < 1 << lane_bits)):
        raise ValueError("Input tensor exceeds the signed Granite Q18 policy")
    return rounded.astype(dtype)


def reuse_keys(source: Path, target: Path, key: str) -> None:
    for access, files in (("public", ("rescale.vk",)), ("private", (*compact.PROVING_KEY, compact.KEY_PIN))):
        directory = target / access / key
        directory.mkdir()
        compact.link_files(source / access / key, directory, files)


def install_matrix(binary: Path, installation: Path, layer: int, position: int,
                   p: Projection, values) -> str:
    import numpy as np

    target = installation / "public" / "weights" / p.name
    target.mkdir()
    with TemporaryDirectory(dir=installation) as folder:
        scratch = Path(folder)
        right = np.memmap(scratch / "right.bin", mode="w+", dtype="<i4", shape=(p.fan_in, p.width))
        for start in range(0, values.shape[1], 128):
            right[start:start + 128] = quantize(values[:, start:start + 128].float().numpy().T,
                                               "<i4", lane_bits=24)
        right.flush()
        del right
        weight = digest_file(scratch / "right.bin")
        write_json(scratch / "scope.json", projection_scope(p, layer, position, weight))
        compact.command(binary, "compact-model", scratch)
        for name in compact.MODEL:
            (scratch / name).replace(target / name)
        (scratch / "right.bin").replace(installation / "private" / "weights" / f"{p.name}.bin")
    return weight


def rotary_parameters(rotary, position: int) -> dict[str, bytes]:
    import torch

    cos, sin = rotary(torch.zeros((1, 1, WIDTH)), torch.tensor([[position]]))
    return {name: quantize(value.numpy(), "<i8").tobytes() for name, value in (("cos", cos), ("sin", sin))}


def setup(binary: Path, checkpoint: Path, installation: Path, layer: int, position: int,
          *, reuse: Path | None = None, same_layer: Path | None = None,
          batched: bool = False, wide: bool = False) -> None:
    from contextlib import ExitStack
    from neurogrid.models.granite import GraniteConfig, GraniteRotaryEmbedding, verified_file, weight_reader

    if not 0 <= layer < LAYERS or not 0 <= position < WINDOW:
        raise ValueError("Unsupported Granite layer or position")
    existing = load_installation(reuse / "public") if reuse is not None else None
    base = load_installation(same_layer / "public") if same_layer is not None else None
    protocol = WIDE_PROTOCOL if wide else BATCHED_PROTOCOL if batched else PROTOCOL
    plan = plan_for({"protocol": protocol})
    projections = tuple(step for step in plan if isinstance(step, Projection))
    if base is not None and (base["layer"] != layer or (base["protocol"] == WIDE_PROTOCOL) != wide):
        raise ValueError("Reusable weight commitments have a different layer or lane policy")
    installation.mkdir()
    public = installation / "public"
    private = installation / "private"
    (public / "parameters").mkdir(parents=True)
    (public / "weights").mkdir()
    (private / "weights").mkdir(parents=True)
    weight_map = read_json(verified_file(checkpoint, "model.safetensors.index.json"))["weight_map"]
    config = GraniteConfig.from_json_file(str(verified_file(checkpoint, "config.json")))
    save_tensors(public / "parameters", rotary_parameters(GraniteRotaryEmbedding(config), position))

    weights = {}
    with ExitStack() as stack:
        readers = {}

        def checkpoint_weight(name: str):
            tensor = f"model.layers.{layer}.{name}.weight"
            file = weight_map[tensor]
            if file not in readers:
                readers[file] = weight_reader(verified_file(checkpoint, file), stack)
            return readers[file].get_tensor(tensor)

        for name, source in (("input-weight", "input_layernorm"), ("post-weight", "post_attention_layernorm")):
            if same_layer is not None:
                filename = f"parameters/{name}.bin"
                compact.link_file(same_layer / "public" / filename, public / filename)
                continue
            values = checkpoint_weight(source)
            if tuple(values.shape) != (WIDTH,):
                raise ValueError("Wrong RMSNorm parameter shape in checkpoint")
            quantize(values.float().numpy(), "<i8").tofile(public / "parameters" / f"{name}.bin")

        for p in projections:
            if same_layer is not None:
                relative = Path("weights") / p.name
                (public / relative).mkdir()
                compact.link_files(same_layer / "public" / relative, public / relative, compact.MODEL)
                filename = Path("weights") / f"{p.name}.bin"
                compact.link_file(same_layer / "private" / filename, private / filename)
                weights[p.name] = base["weights"][p.name]
                continue
            matrix = checkpoint_weight(p.weight)
            expected = ((MLP, WIDTH) if p.weight in ("mlp.gate_proj", "mlp.up_proj") else
                        (WIDTH, MLP) if p.name == "down" else (p.width, WIDTH))
            if tuple(matrix.shape) != expected:
                raise ValueError(f"Wrong checkpoint parameter shape for {p.name}")
            weights[p.name] = install_matrix(binary, installation, layer, position, p, matrix[p.start:p.start + p.width])

    representative = {p.width: p for p in projections}
    for width in WIDTHS:
        if reuse is not None:
            reuse_keys(reuse, installation, f"width-{width}")
            continue
        p = representative[width]
        install_key(binary, installation, f"width-{width}", "compact-key",
                    projection_scope(p, layer, position, weights[p.name]))
    for kind in dict.fromkeys(step.kind for step in plan if isinstance(step, Stage)):
        attention = kind.removeprefix("wide-") == "attention"
        if (reuse is not None and f"{kind}/rescale.vk" in existing["artifacts"]
                and (not attention or existing["position"] == position)):
            reuse_keys(reuse, installation, kind)
            continue
        install_key(binary, installation, kind, "layer-key", {
            "Kind": kind, "Position": position if attention else 0, "Context": "0" * 64,
        })
    write_json(public / "manifest.json", {
        "protocol": protocol, "revision": REVISION,
        "layer": layer, "position": position, "lane_bits": WIDE_LANE_BITS if wide else LANE_BITS,
        "weights": weights, "artifacts": {name: digest_file(public / name) for name in public_files(protocol)},
    })


def fixture(public: Path, exported: Path, target: Path) -> None:
    """Convert a saved decode sample to the Q18 layer input and cache tensors."""
    manifest = load_installation(public)
    counts = sizes(manifest["position"])
    data = read_json(exported / "input.json")["input_data"]
    if len(data) != len(STATE) or any(len(items) != counts[name] for name, items in zip(STATE, data, strict=True)):
        raise ValueError("Decode sample does not have the installed layer input and cache shapes")
    target.mkdir()
    for name, values in zip(STATE, data, strict=True):
        quantize(values, "<i8", lane_bits=manifest["lane_bits"]).tofile(target / f"{name}.bin")


def initial_state(manifest: dict, root: Path) -> dict[str, bytes]:
    counts = sizes(manifest["position"])
    return {name: read_bounded(root / f"{name}.bin", counts[name] * 8) for name in STATE}


def issue(public: Path, state: Path, target: Path) -> dict:
    manifest = load_installation(public)
    tensors = initial_state(manifest, state)
    request = bound_request(manifest, secrets.token_hex(32), digest(tensors["activation"]), cache_root(
        manifest["layer"], manifest["position"], tensors["previous-key"], tensors["previous-value"]))
    write_json(target, request)
    return request


def bound_request(manifest: dict, nonce: str, activation: str, cache: str) -> dict:
    return {"protocol": manifest["protocol"], "manifest": digest(canonical(manifest)), "nonce": nonce,
            "input": activation, "kv_before": cache}


def open_request(public: Path, request_path: Path, tensors: Path) -> tuple[dict, dict, dict[str, bytes]]:
    manifest = load_installation(public)
    request = read_json(request_path)
    if (set(request) != {"protocol", "manifest", "nonce", "input", "kv_before"}
            or request["protocol"] != manifest["protocol"]
            or request["manifest"] != digest(canonical(manifest))
            or not isinstance(request["nonce"], str) or not HEX.fullmatch(request["nonce"])):
        raise ValueError("Layer request does not match the trusted installation")
    state = initial_state(manifest, tensors)
    if (digest(state["activation"]) != request["input"] or cache_root(
            manifest["layer"], manifest["position"], state["previous-key"], state["previous-value"])
            != request["kv_before"]):
        raise ValueError("Layer input or incoming cache does not open the issued request")
    state.update({name: read_bounded(public / "parameters" / f"{name}.bin", count * 8)
                  for name, count in PARAMETERS.items()})
    return manifest, request, state


def inputs_for(step: Stage, state: dict[str, bytes]) -> bytes:
    if step.kind.removeprefix("wide-").startswith("silu"):
        return b"".join(state[name][step.offset * 8:(step.offset + step.lanes) * 8] for name in step.inputs)
    return b"".join(state[name] for name in step.inputs)


def joined_gates(state: dict[str, bytes], plan: tuple) -> bytes:
    return b"".join(state[step.outputs[0]] for step in plan
                    if isinstance(step, Stage) and step.kind.removeprefix("wide-").startswith("silu"))


def stage_outputs(step: Stage | Projection) -> tuple[str, ...]:
    return (step.name,) if isinstance(step, Projection) else step.outputs


def save_tensors(root: Path, tensors: dict[str, bytes]) -> None:
    for name, data in tensors.items():
        with (root / f"{name}.bin").open("xb") as stream:
            stream.write(data)


def evaluate_projection(installation: Path, step: Projection, state: dict[str, bytes]):
    import numpy as np

    right = np.memmap(installation / "private" / "weights" / f"{step.name}.bin", mode="r",
                      dtype="<i4", shape=(step.fan_in, step.width))
    return dot_q18(step, state, lambda start: right[start:start + WIDTH])


def dot_q18(step: Projection, state: dict[str, bytes], weights):
    import numpy as np

    dtype = "<i4" if step.lane_bits == LANE_BITS else "<i8"
    left = np.frombuffer(projection_left(state, step), dtype=dtype).astype("<i8", copy=False)
    # Bound each partial sum using both lane widths. Accumulate the partials
    # with Python integers before applying the same Q36 statement bound.
    split_input = step.lane_bits != LANE_BITS
    radix = 1 << 26
    partial_width = WIDTH if split_input else 1 << (63 - step.lane_bits - 24)
    chunks = []
    high_chunks = []
    for start in range(0, step.fan_in, WIDTH):
        block = weights(start)
        # Traverse the row-major weights with a contiguous inner loop and
        # widen the product and accumulation without copying the full block.
        for offset in range(0, len(block), partial_width):
            partial = block[offset:offset + partial_width]
            first = start + offset
            activation = left[first:first + len(partial)]
            if split_input:
                # Even the product of one admissible gated lane and weight can
                # overflow int64. Split the lane, then recombine before rounding.
                low, high = activation % radix, activation // radix
                chunks.append(np.einsum("i,ij->j", low, partial, dtype=np.int64))
                high_chunks.append(np.einsum("i,ij->j", high, partial, dtype=np.int64))
            else:
                chunks.append(np.einsum("i,ij->j", activation, partial, dtype=np.int64))
    raw = [sum(map(int, partials)) for partials in zip(*chunks, strict=True)]
    if high_chunks:
        raw = [value + radix * sum(map(int, partials))
               for value, partials in zip(raw, zip(*high_chunks, strict=True), strict=True)]
    if any(not -(1 << 52) < lane < 1 << 52 for lane in raw):
        raise ValueError(f"{step.name} exceeds the signed Q36 accumulator bound")
    return np.asarray(raw, dtype="<i8")


def trace_plan(binary: Path, manifest: dict, request: dict, state: dict[str, bytes], counts: dict[str, int],
               plan: tuple, evaluate, target: Path | None = None) -> dict[str, float]:
    import numpy as np

    inference = witness = 0.0
    with TemporaryDirectory() as folder:
        work = Path(folder)
        for step in plan:
            started = time.perf_counter()
            if isinstance(step, Projection):
                if step.source == "gated":
                    state["gated"] = joined_gates(state, plan)
                try:
                    raw = evaluate(step, state)
                except ValueError as error:
                    raise ValueError(f"Layer {manifest.get('layer', '?')}, position {manifest['position']}, "
                                     f"{step.name}: {error}") from error
                rounded = np.sign(raw) * ((np.abs(raw) + (1 << 17)) >> 18)
                state[step.name] = rounded.astype("<i8").tobytes()
            else:
                (work / "stage.json").write_bytes(canonical(metadata(step, manifest, request)))
                (work / "stage.in").write_bytes(inputs_for(step, state))
                try:
                    compact.command(binary, "layer-evaluate", work, emit=False)
                except ValueError as error:
                    raise ValueError(f"Layer {manifest.get('layer', '?')}, position {manifest['position']}, "
                                     f"{step.name}: {error}") from error
                raw = read_bounded(work / "stage.out", sum(counts[name] for name in step.outputs) * 8)
                for name in step.outputs:
                    size = counts[name] * 8
                    state[name], raw = raw[:size], raw[size:]
            inference += time.perf_counter() - started
            if target is not None:
                started = time.perf_counter()
                if isinstance(step, Projection):
                    raw.astype("<i8").tofile(target / "raw" / f"{step.name}.bin")
                save_tensors(target, {name: state[name] for name in stage_outputs(step)})
                witness += time.perf_counter() - started
    return {"inference_seconds": inference, "witness_seconds": witness}


def trace(binary: Path, installation: Path, request_path: Path, source: Path, target: Path) -> dict:
    start = time.perf_counter()
    manifest, request, state = open_request(installation / "public", request_path, source)
    target.mkdir()
    (target / "raw").mkdir()
    save_tensors(target, {name: state[name] for name in STATE})
    plan = plan_for(manifest)
    phases = trace_plan(binary, manifest, request, state, sizes(manifest["position"], plan), plan,
                        lambda step, inputs: evaluate_projection(installation, step, inputs), target)
    report = {"phase": "layer_trace", "seconds": time.perf_counter() - start, **phases, **peak_memory()}
    print(canonical(report).decode(), flush=True)
    return report

def prepare_job(job: Path, step: Stage | Projection, public: Path, manifest: dict, request: dict,
                state: dict[str, bytes]) -> str:
    job.mkdir()
    if isinstance(step, Projection):
        left = projection_left(state, step)
        scope = projection_scope(step, manifest["layer"], manifest["position"],
                                 manifest["weights"][step.name], request, left)
        write_json(job / "scope.json", scope)
        (job / "left.bin").write_bytes(left)
        compact.copy_files(public / "weights" / step.name, job, compact.MODEL)
        return f"width-{step.width}"
    write_json(job / "stage.json", metadata(step, manifest, request))
    (job / "stage.in").write_bytes(inputs_for(step, state))
    (job / "stage.out").write_bytes(b"".join(state[name] for name in step.outputs))
    return step.kind


def read_step(source: Path, step: Stage | Projection, counts: dict[str, int]) -> dict[str, bytes]:
    return {name: read_bounded(source / f"{name}.bin", counts[name] * 8) for name in stage_outputs(step)}


def prove(binary: Path, installation: Path, request_path: Path, trace_root: Path, bundle: Path,
          *, workers: WorkerPool | None = None) -> dict:
    manifest, request, state = open_request(installation / "public", request_path, trace_root)
    plan = plan_for(manifest)
    return prove_plan(binary, installation, manifest, request, state, sizes(manifest["position"], plan),
                      plan, trace_root, bundle, STATE, workers=workers)


def prove_plan(binary: Path, installation: Path, manifest: dict, request: dict, state: dict[str, bytes],
               counts: dict[str, int], plan: tuple, trace_root: Path, bundle: Path, initial: tuple,
               *, workers: WorkerPool | None = None) -> dict:
    start = time.perf_counter()
    public = installation / "public"
    # Take a single snapshot of the complete captured trace before proving.
    for step in plan:
        state.update(read_step(trace_root, step, counts))
    if any(isinstance(step, Projection) and step.source == "gated" for step in plan):
        state["gated"] = joined_gates(state, plan)

    proof_bytes = 0
    stages = {}
    with TemporaryDirectory() as folder:
        work = Path(folder)
        groups = {}
        for step in plan:
            job = work / step.name
            key = prepare_job(job, step, public, manifest, request, state)
            if isinstance(step, Projection):
                right = installation / "private" / "weights" / f"{step.name}.bin"
                compact.reference_weight(right, job / "right.bin")
                raw = read_bounded(trace_root / "raw" / f"{step.name}.bin", step.width * 8)
                (job / "raw.bin").write_bytes(raw)
                (job / "rounded.bin").write_bytes(state[step.name])
                operation = "compact-prove-open"
            else:
                operation = "layer-prove"
            groups.setdefault((operation, key), []).append(job)
        for (operation, key), jobs in groups.items():
            source = installation / "private" / key
            pin = proving_key_pin(source)
            report = (workers.prove(operation, jobs, source, pin) if workers and pin is not None else
                      compact.command(binary, operation, *jobs, key_pin=pin, key_root=source))
            proof_bytes += sum(item["proof_bytes"] for item in report)
            stages.update({job.name: item for job, item in zip(jobs, report, strict=True)})

        bundle.mkdir()
        emitted = (*initial, *(name for step in plan for name in stage_outputs(step)))
        save_tensors(bundle, {name: state[name] for name in emitted})
        for step in plan:
            filename = "projection.proof" if isinstance(step, Projection) else "stage.proof"
            shutil.copyfile(work / step.name / filename, bundle / f"{step.name}.proof")
    return {"phase": "layer_prove", "segments": len(plan), "proof_bytes": proof_bytes,
            "bundle_bytes": proof_bytes + sum(len(state[name]) for name in emitted),
            "seconds": time.perf_counter() - start,
            "native_proof_seconds": sum(item["seconds"] for item in stages.values()), "stages": stages}


def verify(binary: Path, public: Path, request_path: Path, bundle: Path, *,
           verified_state: Path | None = None) -> dict:
    """Check the layer receipt against separately trusted public artifacts and request."""
    start = time.perf_counter()
    manifest, request, state = open_request(public, request_path, bundle)
    plan = plan_for(manifest)
    proof_stats = verify_plan(binary, public, manifest, request, state, sizes(manifest["position"], plan),
                              plan, bundle, STATE)
    report = {"phase": "layer_verify", "revision": REVISION, "layer": manifest["layer"],
              "position": manifest["position"], **proof_stats, "seconds": time.perf_counter() - start,
              "nonce": request["nonce"], "input": request["input"], "kv_before": request["kv_before"],
              "output": digest(state["output"]), "kv_after": cache_root(
                   manifest["layer"], manifest["position"] + 1, state["next-key"], state["next-value"])}
    if verified_state is not None:
        verified_state.mkdir()
        save_tensors(verified_state, {"activation": state["output"], "previous-key": state["next-key"],
                                      "previous-value": state["next-value"]})
        write_json(verified_state / "verified.json", report)
    return report


def verify_plan(binary: Path, public: Path, manifest: dict, request: dict, state: dict[str, bytes],
                counts: dict[str, int], plan: tuple, bundle: Path, initial: tuple) -> dict:
    proof_bytes = 0
    payload_bytes = sum(len(state[name]) for name in initial)
    candidate = state.copy()
    stages = {}
    with TemporaryDirectory() as folder:
        groups = {"layer-verify": [], "compact-verify-open": []}
        for step in plan:
            if isinstance(step, Projection) and step.source == "gated":
                candidate["gated"] = joined_gates(candidate, plan)
            emitted = read_step(bundle, step, counts)
            proof = read_bounded(bundle / f"{step.name}.proof", (1 << 20) - 1, exact=False)
            job = Path(folder) / step.name
            key = prepare_job(job, step, public, manifest, request, candidate | emitted)
            compact.copy_files(public / key, job, ("rescale.vk",))
            if isinstance(step, Projection):
                (job / "projection.proof").write_bytes(proof)
                (job / "returned-q18.bin").write_bytes(emitted[step.name])
                groups["compact-verify-open"].append(job)
            else:
                (job / "stage.proof").write_bytes(proof)
                groups["layer-verify"].append(job)
            candidate.update(emitted)
            proof_bytes += len(proof)
            payload_bytes += len(proof) + sum(map(len, emitted.values()))
        for operation, jobs in groups.items():
            if jobs:
                reports = compact.command(binary, operation, *jobs)
                stages.update({job.name: item for job, item in zip(jobs, reports, strict=True)})
    # The whole proof batch must pass before any candidate opening becomes accepted.
    state.update(candidate)
    return {"segments": len(plan), "proof_bytes": proof_bytes, "bundle_bytes": payload_bytes, "stages": stages}


def verify_chain(binary: Path, segments: Sequence[tuple[Path, Path, Path]],
                 first_layer: int, last_layer: int) -> dict:
    """Verify distributed layer receipts and the activation passed between them."""
    if not 0 <= first_layer <= last_layer < LAYERS or len(segments) != last_layer - first_layer + 1:
        raise ValueError("Expected one receipt for every layer in the declared range")
    reports = []
    for expected, (public, request, bundle) in enumerate(segments, first_layer):
        report = verify(binary, public, request, bundle)
        if report["layer"] != expected:
            raise ValueError("Layer receipts are out of order")
        if reports and (report["position"] != reports[-1]["position"] or report["input"] != reports[-1]["output"]):
            raise ValueError("Layer activation or decode position differs from the verified handoff")
        reports.append(report)
    return {"phase": "layer_chain_verify", "revision": REVISION, "position": reports[0]["position"],
            "input": reports[0]["input"], "output": reports[-1]["output"], "layers": reports}


def add_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="phase", required=True)
    phases = (
        ("setup", setup, ("binary", "checkpoint", "installation")),
        ("fixture", fixture, ("public", "exported", "target")),
        ("issue", issue, ("public", "state", "target")),
        ("trace", trace, ("binary", "installation", "request_path", "source", "target")),
        ("prove", prove, ("binary", "installation", "request_path", "trace_root", "bundle")),
        ("verify", verify, ("binary", "public", "request_path", "bundle")),
    )
    for phase, handler, args in phases:
        command = sub.add_parser(phase)
        for name in args:
            command.add_argument(name, type=Path)
        if phase == "setup":
            command.add_argument("--layer", type=int, default=0)
            command.add_argument("--position", type=int, default=6)
            command.add_argument("--reuse-keys", type=Path, help="Existing trusted private installation")
            command.add_argument("--variant", choices=("legacy", "batched", "wide"), default="legacy")
        if phase == "verify":
            command.add_argument("--verified-state", type=Path, help="Write accepted tensor bytes to a new directory")
        command.set_defaults(layer_handler=handler, layer_paths=args)
    chain = sub.add_parser("verify-chain", help="Verify consecutive layer receipts and their activation handoffs")
    chain.add_argument("binary", type=Path)
    chain.add_argument("--first-layer", type=int, required=True)
    chain.add_argument("--last-layer", type=int, required=True)
    chain.add_argument("--segment", type=Path, action="append", nargs=3, required=True,
                       metavar=("PUBLIC", "REQUEST", "RECEIPT"))


def dispatch(args: argparse.Namespace) -> None:
    if args.phase == "verify-chain":
        report = verify_chain(args.binary.resolve(), args.segment, args.first_layer, args.last_layer)
        print(canonical(report).decode(), flush=True)
        return
    paths = [getattr(args, name).resolve() for name in args.layer_paths]
    if args.phase == "setup":
        report = args.layer_handler(*paths, args.layer, args.position, reuse=args.reuse_keys,
                                    batched=args.variant == "batched", wide=args.variant == "wide")
    elif args.phase == "verify":
        report = args.layer_handler(*paths, verified_state=args.verified_state)
    else:
        report = args.layer_handler(*paths)
    if report is not None:
        print(canonical(report).decode(), flush=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="neurogrid granite-layer", description=__doc__)
    add_commands(parser)
    dispatch(parser.parse_args(argv))


if __name__ == "__main__":
    main()
