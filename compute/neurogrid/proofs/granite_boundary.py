"""Checkpoint-bound embedding openings and greedy output proofs for Granite Q18."""

from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import struct

from neurogrid.models.manifest import MANIFEST, REVISION
from neurogrid.proofs import granite_layer as layer
from neurogrid.serialization import digest_file, read_json, write_json

VOCAB = MANIFEST["vocab"]
ROW_BYTES = layer.WIDTH * 8
LEAVES = 1 << (VOCAB - 1).bit_length()
DEPTH = LEAVES.bit_length() - 1
NORM = layer.Stage("final-norm", "wide-norm-lookup", ("activation", "norm-weight"), ("final-normalized",))
HEAD = tuple(layer.Projection(f"logits-{start:06d}", "lm_head", "final-normalized",
                              start, min(layer.WIDTH, VOCAB - start), lane_bits=layer.WIDE_LANE_BITS)
             for start in range(0, VOCAB, layer.WIDTH))
PLAN = (NORM, *HEAD)
COUNTS = {"final-normalized": layer.WIDTH} | {tile.name: tile.width for tile in HEAD}
KEYS = (NORM.kind, *(f"width-{width}" for width in sorted({tile.width for tile in HEAD})))
PROTOCOL = "neurogrid-granite-boundary-q18-v1"


def artifacts() -> set[str]:
    return ({"norm-weight.bin"} | {f"{key}/rescale.vk" for key in KEYS} |
            {f"weights/{tile.name}/{name}" for tile in HEAD for name in layer.compact.MODEL})


def leaf(token: int, row: bytes) -> bytes:
    return sha256(b"neurogrid/granite-q18/embedding/leaf\0" + token.to_bytes(4, "little") + row).digest()


def node(left: bytes, right: bytes) -> bytes:
    return sha256(b"neurogrid/granite-q18/embedding/node\0" + left + right).digest()


def build_embeddings(matrix, private: Path) -> str:
    if tuple(matrix.shape) != (VOCAB, layer.WIDTH):
        raise ValueError("Unexpected Granite embedding matrix")
    tree = bytearray(2 * LEAVES * 32)
    with (private / "embeddings.bin").open("xb") as rows:
        for start in range(0, VOCAB, 256):
            block = layer.quantize(matrix[start:start + 256].float().numpy(), "<i8")
            rows.write(block.tobytes())
            for index, row in enumerate(block, start):
                offset = (LEAVES + index) * 32
                tree[offset:offset + 32] = leaf(index, row.tobytes())
    for index in range(LEAVES - 1, 0, -1):
        tree[index * 32:(index + 1) * 32] = node(tree[index * 64:index * 64 + 32],
                                                tree[index * 64 + 32:index * 64 + 64])
    (private / "embedding-tree.bin").write_bytes(tree)
    return tree[32:64].hex()


def checkpoint_sources(checkpoint: Path, stack: ExitStack):
    from neurogrid.models.granite import GraniteConfig, verified_file, weight_reader

    weight_map = read_json(verified_file(checkpoint, "model.safetensors.index.json"))["weight_map"]
    config = GraniteConfig.from_json_file(str(verified_file(checkpoint, "config.json")))
    if ((config.num_hidden_layers, config.hidden_size, config.vocab_size,
         config.intermediate_size, config.num_attention_heads, config.num_key_value_heads) !=
            (layer.LAYERS, layer.WIDTH, VOCAB, layer.MLP, layer.WIDTH // layer.HEAD, layer.KV // layer.HEAD)
            or (config.embedding_multiplier, config.residual_multiplier, config.logits_scaling,
                config.attention_multiplier, config.rms_norm_eps, config.hidden_act) !=
            (1.0, 1.0, 1.0, 1 / 128, 1e-5, "silu")):
        raise ValueError("Pinned checkpoint is outside the Granite Q18 arithmetic policy")
    readers = {}

    def weight(name: str):
        file = weight_map[name]
        if file not in readers:
            readers[file] = weight_reader(verified_file(checkpoint, file), stack)
        return readers[file].get_tensor(name)

    return config, weight


def setup(binary: Path, checkpoint: Path, installation: Path, reuse: Path) -> None:
    public = installation / "public"
    private = installation / "private"
    (public / "weights").mkdir(parents=True)
    (private / "weights").mkdir(parents=True)
    with ExitStack() as stack:
        _, weight = checkpoint_sources(checkpoint, stack)
        root = build_embeddings(weight("model.embed_tokens.weight"), private)
        norm = weight("model.norm.weight")
        head = weight("lm_head.weight")
        if tuple(norm.shape) != (layer.WIDTH,) or tuple(head.shape) != (VOCAB, layer.WIDTH):
            raise ValueError("Unexpected Granite output head matrix")
        layer.quantize(norm.float().numpy(), "<i8").tofile(public / "norm-weight.bin")
        weights = {tile.name: layer.install_matrix(binary, installation, layer.LAYERS, 0, tile,
                                                   head[tile.start:tile.start + tile.width]) for tile in HEAD}
    for key in KEYS:
        if (reuse / "public" / key / "rescale.vk").is_file():
            layer.reuse_keys(reuse, installation, key)
        elif key == NORM.kind:
            layer.install_key(binary, installation, key, "layer-key",
                              {"Kind": key, "Position": 0, "Context": "0" * 64})
        else:
            tile = next(tile for tile in HEAD if f"width-{tile.width}" == key)
            layer.install_key(binary, installation, key, "compact-key",
                              layer.projection_scope(tile, layer.LAYERS, 0, weights[tile.name]))
    write_json(public / "manifest.json", {"protocol": PROTOCOL, "revision": REVISION, "embedding": root,
               "weights": weights, "artifacts": {name: digest_file(public / name) for name in artifacts()}})


def load(public: Path) -> dict:
    manifest = read_json(public / "manifest.json")
    if (set(manifest) != {"protocol", "revision", "embedding", "weights", "artifacts"}
            or manifest["protocol"] != PROTOCOL or manifest["revision"] != REVISION
            or not layer.HEX.fullmatch(manifest["embedding"])
            or set(manifest["artifacts"]) != artifacts() or set(manifest["weights"]) != {tile.name for tile in HEAD}):
        raise ValueError("Invalid Granite boundary installation")
    for name, expected in manifest["artifacts"].items():
        if digest_file(public / name) != expected:
            raise ValueError(f"Granite boundary artifact differs from trusted manifest: {name}")
    return manifest


def open_embedding(private: Path, token: int) -> bytes:
    if not 0 <= token < VOCAB:
        raise ValueError("Invalid Granite token ID")
    with (private / "embeddings.bin").open("rb") as stream:
        stream.seek(token * ROW_BYTES)
        row = stream.read(ROW_BYTES)
    with (private / "embedding-tree.bin").open("rb") as tree:
        index = LEAVES + token
        siblings = []
        while index > 1:
            tree.seek((index ^ 1) * 32)
            siblings.append(tree.read(32))
            index //= 2
    return row + b"".join(siblings)


def check_embedding(root: str, token: int, opening: bytes) -> bytes:
    if not 0 <= token < VOCAB or len(opening) != ROW_BYTES + DEPTH * 32:
        raise ValueError("Invalid Granite embedding opening")
    row = opening[:ROW_BYTES]
    value = leaf(token, row)
    for level in range(DEPTH):
        start = ROW_BYTES + level * 32
        sibling = opening[start:start + 32]
        value = node(sibling, value) if token >> level & 1 else node(value, sibling)
    if value.hex() != root:
        raise ValueError("Granite embedding does not open the trusted checkpoint commitment")
    return row


def claim(model: dict, position: int, request: dict, activation: str) -> tuple[dict, dict]:
    manifest = model | {"layer": layer.LAYERS, "position": position}
    nonce = layer.digest(layer.canonical([PROTOCOL, request, position, activation]))
    return manifest, layer.bound_request(manifest, nonce, activation, "0" * 64)


def state_for(public: Path, source: Path, expected: str) -> dict[str, bytes]:
    activation = layer.read_bounded(source / "activation.bin", ROW_BYTES)
    if layer.digest(activation) != expected:
        raise ValueError("Output head input differs from the final layer")
    return {"activation": activation, "norm-weight": layer.read_bounded(public / "norm-weight.bin", ROW_BYTES)}


def selected(state: dict[str, bytes]) -> int:
    # Tile order is vocabulary order. max on equal keys returns the first index.
    lanes = (value for tile in HEAD for (value,) in struct.iter_unpack("<q", state[tile.name]))
    return max(enumerate(lanes), key=lambda item: item[1])[0]


def trace(binary: Path, installation: Path, model: dict, request: dict, position: int,
          activation: bytes, target: Path) -> tuple[int, dict]:
    manifest, statement = claim(model, position, request, layer.digest(activation))
    target.mkdir()
    (target / "raw").mkdir()
    layer.save_tensors(target, {"activation": activation})
    state = state_for(installation / "public", target, statement["input"])
    phases = layer.trace_plan(binary, manifest, statement, state, COUNTS, PLAN,
                             lambda tile, inputs: layer.evaluate_projection(installation, tile, inputs), target)
    return selected(state), phases


def prove(binary: Path, installation: Path, model: dict, request: dict, position: int,
          expected: str, trace_path: Path, bundle: Path) -> dict:
    manifest, statement = claim(model, position, request, expected)
    state = state_for(installation / "public", trace_path, expected)
    return layer.prove_plan(binary, installation, manifest, statement, state, COUNTS,
                            PLAN, trace_path, bundle, ("activation",))


def verify(binary: Path, public: Path, model: dict, request: dict, position: int, expected: str,
           bundle: Path) -> tuple[int, dict]:
    manifest, statement = claim(model, position, request, expected)
    state = state_for(public, bundle, expected)
    details = layer.verify_plan(binary, public, manifest, statement, state, COUNTS, PLAN, bundle, ("activation",))
    return selected(state), details
