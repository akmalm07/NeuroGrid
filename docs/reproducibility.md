# Reproduce and verify proofs

Use the Python extras in the [README](../README.md). Use Go 1.26.8 or newer for the native module and Node 24 for the separate Kimchi baselines. The historical measurements used Windows 11 and a Ryzen 5 5600X.

## Complete small transformer

```sh
neurogrid small-prepare small
neurogrid small-issue small 0 1 small/request.json
neurogrid prove small small/request.json small/bundle.json
neurogrid small-issue small 2 3 small/request-b.json
neurogrid prove small small/request-b.json small/bundle-b.json
```

Install `./compute[verify]` in a clean environment. Copy only `small/public` from the trusted installation and the issued request and bundle to a separate directory. From there, run `neurogrid verify public request.json bundle.json`. Expected replies are `[1, 1]` and `[2, 3]`. Each receipt has 54 proof segments.

## Granite Q, K and V

Build `tensor` from `compute/native/tensor_gkr` with `go build -trimpath -o /absolute/path/to/tensor .` and use `tensor.exe` on Windows. Keep generated artifacts outside the checkout.

1. Export layer zero at token position six using `neurogrid benchmark granite-decode --checkpoint /path/to/checkpoint --output export --position 6 --center-attention-logits`.
2. Use `neurogrid benchmark granite-segments export tile --trial-rows 8 --tile-srs /path/to/kzg16.srs` to generate the exact Halo2 tile and pinned graph plan.
3. For each of `q`, `k` and `v`, run `neurogrid benchmark hybrid-projection case fixture tile --full-export export --projection q`, substituting the projection and output directory.
4. Generate model commitments and local rescale keys with `neurogrid benchmark compact setup /absolute/path/to/tensor fixture model`. Keep `model/public` with the independent verifier.
5. Run `neurogrid benchmark compact issue /absolute/path/to/tensor model/public fixture request`, then `neurogrid benchmark compact stage model fixture request job`.
6. Run `neurogrid benchmark compact prove /absolute/path/to/tensor job --key-pin-file model/rescale.pk.sha256`. For a warm benchmark pass multiple jobs with independently issued scopes after the binary.
7. Run `neurogrid benchmark compact verify /absolute/path/to/tensor model/public request job/projection.proof` using a separate public-artifact copy. Add `--output fixture/rounded.bin` to authenticate delivered Q18 values.

The [architecture record](../architecture.md) describes the setup assumptions and historical WASI and monolithic benchmarks. The Go WASI module and Node runner are optional for reproducing the headless baseline. The compact verifier uses the native executable.

## Granite decode layer receipts

Build the native Go binary as above. Install `./compute[granite,proofs]` for the checkpoint-backed export and use new scratch directories throughout. Installation verifies the pinned checkpoint files used to build the layer. An independently trusted coordinator retains the public installation and issued request.

```sh
neurogrid benchmark granite-decode --checkpoint checkpoint --output export --position 6 --center-attention-logits
neurogrid granite-layer setup ./tensor checkpoint model0 --layer 0 --position 6
neurogrid granite-layer fixture model0/public export state0
neurogrid granite-layer issue model0/public state0 request0.json
neurogrid granite-layer trace ./tensor model0 request0.json state0 trace0
neurogrid granite-layer prove ./tensor model0 request0.json trace0 receipt0
neurogrid granite-layer verify ./tensor model0/public request0.json receipt0 --verified-state accepted0
```

The trace command evaluates the fixed-point layer once. Proving uses the saved tensors and raw accumulators, so a worker can generate the proof after releasing the runtime that captured the trace. Keep the private installation and trace with the prover. The receipt deliberately opens intermediate tensors, residuals, and the incoming and outgoing cache. Use the verifier with independently retained public files and the original request. A verifier-only installation can use `pip install --no-deps ./compute`.

For a handoff at the same decode position, use the accepted `activation.bin` as the next layer's activation. Supply that layer's separately authenticated incoming cache as `previous-key.bin` and `previous-value.bin` before issuing another trusted request. Each tensor is little-endian signed 64-bit Q18. The KV tensor layout is head, token, then lane. The accepted cache belongs to the current layer and is available as the incoming cache for its next token position. Assign fresh nonces and record acceptance in the coordinator.

Use `--reuse-keys model0` during the next installation to reuse trusted proving and verification keys across layers. A new cache length uses its own attention key. A chain verifies each layer and checks that its input activation opens the previous layer's accepted output.

Use `--variant batched` to reproduce the 25-proof v2 profile with the original lane range. Use `--variant wide` for the v3 statements with 35-bit activation and cache magnitudes and 52-bit gated MLP magnitudes. The `granite-run` setup uses v3. The standalone legacy command continues to accept its earlier artifacts.

```sh
neurogrid granite-layer verify-chain ./tensor --first-layer 0 --last-layer 1 \
  --segment model0/public request0.json receipt0 \
  --segment model1/public request1.json receipt1
```

Issuance trusts the starting activation and cache. Proving their origin in tokenization, embeddings or earlier decode steps and proving final token selection are separate milestones.

The [two-layer measurements](../architecture.md#verified-two-layer-handoff) include the independent verification environment and receipt sizes. The validation matrix passed 24 Python tests on Windows and 10 native-backed Python tests on Linux, including four layer receipt tests. Go tests and vet passed, and all ten optional Kimchi tests passed with the checkpoint-derived projection sample.

## Granite prompt-to-reply experiment

The command below uses two raw prompt IDs and requests up to two generated tokens. It covers three positions if the first generated token differs from EOS. Token IDs can be prepared separately using the pinned chat tokenizer. The three-position setup commits the checkpoint matrices once for each layer and reuses them across positions. Setup can publish individual units before the full installation is ready. Rerun with the same trusted installation path to resume an interrupted setup.

```sh
neurogrid granite-run compare-checkpoint ./tensor checkpoint --prompt-ids 32 71 --max-tokens 2
neurogrid granite-run setup ./tensor checkpoint installed --positions 3
neurogrid granite-run issue installed/public issued.json --prompt-ids 32 71 --max-tokens 2
neurogrid granite-run capture ./tensor installed issued.json spool envelope --workers 1 --max-pending 3
neurogrid granite-run pack installed/public issued.json envelope envelope.zip
neurogrid granite-run transfer-profile envelope.zip
neurogrid granite-run verify-packed ./tensor independent-public issued.json envelope.zip
```

Copy `installed/public` and retain the independently issued `issued.json` before giving the jobs to workers. The verifier can run offline in a separate process with Python, the native binary, and those public files. The archive carries the stage proofs and their openings. Packing time and loopback TCP transfer are measurements of this envelope format.

Run capture with `--workers 0` for independent hosts connected to a shared spool and receipt directory. A job directory appears atomically after its trace is ready. Each worker runs the same command with a distinct shard index from zero through `--shards - 1`. The supervisor exits after capture publishes its completion marker and the worker has handled all its units. A worker can also process a single named unit with `worker`.

```sh
neurogrid granite-run worker-loop ./tensor installed issued.json spool envelope/receipts --shard 0 --shards 2
```

The captured reply is provisional. Final acceptance requires the full verifier, including one output head receipt per generated token. Keep the spool and other trace data in scratch storage with access restricted to the workers assigned to those units. This backend reveals the prompt IDs and intermediate tensors to its verifier. Its local Groth16 setup is intended for research.

## Test matrix

```sh
python -m unittest discover -s compute/tests -p 'test_*.py' -v
(cd compute/native/tensor_gkr && go test ./... && go vet ./...)
npm ci
npm run type-check
npm test
```

Set these variables for real-fixture tests.

| Variable | Expected data |
| --- | --- |
| `NEUROGRID_MODEL` | Pinned Granite checkpoint for BF16 parity |
| `NEUROGRID_SEGMENTED_CASE` | Small setup directory with both issued requests and both proof bundles |
| `NEUROGRID_HYBRID_FIXTURES` | Real `ref-tile`, `ref-tile-alt` and `bridge8` directories, plus the WASI module if using the headless baseline |
| `NEUROGRID_HYBRID_RESPONSES` | Complete small hybrid `small-one`, `small-two` and `small-isolated` directories |
| `NEUROGRID_GKR_BIN` | Optional native Go executable for the hybrid regression fixtures |
| `NEUROGRID_COMPACT_CASE` | Full projection fixture root with `setup-full`, `full-pinned`, `job-a`, `job-b`, `request-a` and `request-b` |
| `NEUROGRID_COMPACT_BIN` | Native Go executable for compact regressions |
| `NEUROGRID_GRANITE_LAYER_CASE` | Layer fixture root with `install` for the impossible-cache proving test and an `independent` directory containing `public`, `request.json` and `bundle` |
| `NEUROGRID_GRANITE_LAYER_BIN` | Native Go executable supporting layer receipts |
| `NEUROGRID_PROJECTION_SAMPLE` | Checkpoint sample from `neurogrid benchmark granite-projection` for the Kimchi projection tests |

Use new output directories or file names when issuing requests. Trust the installed public model, keys and issued request independently of the proof. A local setup is suitable for reproducing experiments.

## Research refactor validation

Windows runs used the pinned Granite revision `a7042144125ce5ae64f89610e8289647fc000b9a` and generated fresh receipts from independently issued requests. The installed verifier wheel checked both complete small-model responses in a separate environment with EZKL and public files. It had neither Torch nor ONNX installed. The native compact verifier independently checked the real Q, K and V projections and all returned Q18 lanes.

| Run | Proving | Verification |
| --- | ---: | ---: |
| Segmented small, `[0, 1] → [1, 1]` | 88.98 s | Accepted all 54 segments |
| Segmented small, `[2, 3] → [2, 3]` during other validation jobs | 135.34 s | Accepted all 54 segments |
| Hybrid small, `[2, 3] → [2, 3]` with native GKR | 64.35 s | 1.58 s |
| Compact Granite Q, isolated run | 3.51 s | 0.24 s |
| Compact Granite Q, K and V during other validation jobs | 5.60 s, 1.58 s, 1.07 s | 0.37 s, 0.27 s, 0.19 s |

The isolated Q run committed 1.38 GiB of peak memory and transferred 143,114 verification bytes. Both segmented bundles retained 385,536 raw proof bytes, and the hybrid bundle retained 371,968. These samples use the existing trusted proving key setups. The observed slower contended samples are included alongside the previous measurements in the architecture record. No numerical rules or native proof algorithms changed.

All 27 Python proof regressions, three pinned Granite inference regressions, and ten Node proof regressions passed. The Go module built natively and passed vet. Both Go adversarial test groups passed in a headless Go WebAssembly build after Windows Application Control blocked the freshly generated native test harness. The separate archived website build, lint and 25 unit tests passed. Its browser suite reported ten passes, two credential-dependent skips and one failure against the external authentication proxy during the isolated audit.
