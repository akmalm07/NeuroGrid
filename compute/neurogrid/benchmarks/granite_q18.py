"""Compare the Granite proof evaluator and the BF16 reference on exact token IDs."""

from contextlib import ExitStack
from pathlib import Path
import time

from neurogrid.api import load_granite
from neurogrid.metrics import peak_memory
from neurogrid.models.manifest import REVISION, WINDOW
from neurogrid.proofs import granite_boundary as boundary, granite_layer as layer, granite_run as run


def evaluate(binary: Path, checkpoint: Path, prompt: list[int], max_tokens: int, *, threads: int) -> dict:
    from neurogrid.models.granite import GraniteRotaryEmbedding, configure_cpu

    run.validate_tokens(prompt)
    if not 1 <= max_tokens <= WINDOW - len(prompt) + 1:
        raise ValueError("Unsupported Q18 transcript length")
    configure_cpu(threads)
    started = time.perf_counter()
    replies = []
    cache = [(b"", b"")] * layer.LAYERS
    stage_seconds = 0.0
    with ExitStack() as stack:
        config, weight = boundary.checkpoint_sources(checkpoint, stack)
        rotary = GraniteRotaryEmbedding(config)
        embedding = weight("model.embed_tokens.weight")
        finish_norm = layer.quantize(weight("model.norm.weight").float().numpy(), "<i8").tobytes()
        head = weight("lm_head.weight")

        def projection(tile, state, tensor):
            def block(start):
                values = tensor[tile.start:tile.start + tile.width, start:start + layer.WIDTH]
                return layer.quantize(values.float().numpy().T, "<i4", lane_bits=24)

            return layer.dot_q18(tile, state, block)

        for position in range(len(prompt) + max_tokens - 1):
            token = prompt[position] if position < len(prompt) else replies[position - len(prompt)]
            activation = layer.quantize(embedding[token].float().numpy(), "<i8").tobytes()
            rotation = layer.rotary_parameters(rotary, position)
            for index, (key, value) in enumerate(cache):
                prefix = f"model.layers.{index}."
                state = {"activation": activation, "previous-key": key, "previous-value": value} | rotation
                for edge, name in (("input-weight", "input_layernorm"), ("post-weight", "post_attention_layernorm")):
                    state[edge] = layer.quantize(weight(prefix + name + ".weight").float().numpy(), "<i8").tobytes()
                report = layer.trace_plan(binary, {"layer": index, "position": position}, {}, state,
                                          layer.sizes(position, layer.WIDE_PLAN), layer.WIDE_PLAN,
                                          lambda tile, inputs: projection(tile, inputs, weight(prefix + tile.weight + ".weight")))
                stage_seconds += report["inference_seconds"]
                cache[index] = (state["next-key"], state["next-value"])
                activation = state["output"]
            if position >= len(prompt) - 1:
                state = {"activation": activation, "norm-weight": finish_norm}
                report = layer.trace_plan(binary, {"layer": layer.LAYERS, "position": position}, {}, state, boundary.COUNTS,
                                          boundary.PLAN, lambda tile, inputs: projection(tile, inputs, head))
                stage_seconds += report["inference_seconds"]
                replies.append(boundary.selected(state))
                if replies[-1] == run.EOS:
                    break
    return {"revision": REVISION, "tokens": replies, "phase": "granite_q18_evaluate", "positions": position + 1,
            "stage_seconds": stage_seconds, "seconds": time.perf_counter() - started, **peak_memory()}


def compare(binary: Path, checkpoint: Path, prompt: list[int], max_tokens: int, threads: int) -> dict:
    q18 = evaluate(binary, checkpoint, prompt, max_tokens, threads=threads)
    started = time.perf_counter()
    reference = load_granite(checkpoint, threads=threads)
    load_seconds = time.perf_counter() - started
    started = time.perf_counter()
    reply = reference.generate_tokens(prompt, max_tokens=max_tokens)
    return {"phase": "granite_arithmetic_comparison", "prompt": prompt, "q18": q18, "bf16_tokens": reply,
            "bf16_model_load_seconds": load_seconds, "bf16_inference_seconds": time.perf_counter() - started,
            "token_match": q18["tokens"] == reply, **peak_memory()}
