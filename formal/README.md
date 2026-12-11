# NeuroGrid formal verification and private inference pilot

The pilot proves the complete two-token execution of a fixed, four-token, two-block causal model with width two. Each block has separate key and value state, hard attention over the current and previous position, and a residual update. The relation includes embedding, both blocks in order, the full four-logit projection, greedy token selection with first-index tie breaking, and the cache handoff into decode. One private prompt token is consumed in prefill. Its first output is fed back to produce the second. The terminal cache is unused. The pilot has its own exact integer semantics and architecture. The Granite Q18 implementation and pinned BF16 reference remain separately reproducible. [Model and operator graph](../compute/native/tensor_gkr/privatepilot/model.go) · [Circuit](../compute/native/tensor_gkr/privatepilot/circuit.go) · [Architecture record](../architecture.md)

## Run the Lean checks

Install Elan and put its `bin` directory on `PATH`. The project pins Lean `v4.19.0` and Mathlib `v4.19.0` at `c44e0c8ee63ca166450922a373c7409c5d26b00b`. The Lake manifest pins transitive dependencies. Windows Elan installed the pinned toolchain, but Windows Application Control blocked execution of its Lean and Lake binaries on the benchmark host. The checks ran under Linux in Docker with the same pins. Use a Linux filesystem for the Lake workspace when running this from Docker or WSL. [Official Elan installation](https://lean-lang.org/install/) · [Mathlib source at the pinned release](https://github.com/leanprover-community/mathlib4/tree/v4.19.0)

```sh
cd formal
elan show
lake exe cache get Mathlib.Data.ZMod.Basic Mathlib.Data.Finset.Card Mathlib.Tactic.NormNum \
  Mathlib.Algebra.BigOperators.Group.Finset.Sigma Mathlib.Algebra.BigOperators.Ring.Finset
lake build
lake env lean NeuroGrid/Audit.lean
```

| Lean module | Checked property |
| --- | --- |
| [Arithmetic](NeuroGrid/Arithmetic.lean) | Canonical bounded field representations, injectivity of signed representatives, unique Q18 rounded quotient with error at most half a unit and ties away from zero, signed radix-2²⁶ limb range and recombination, Granite partial-dot magnitude bounds, shifted-comparison semantics and injectivity of fixed-length base-32 packing. |
| [Model](NeuroGrid/Model.lean) | Ordered composition of both blocks. Greedy dominance and ties. Exhaustive arithmetic bounds over all four honest prompts and both positions. The public reply can uniquely identify one prompt. |
| [Protocol](NeuroGrid/Protocol.lean) | Honest openings for both stages. The two extracted cache openings agree under binding. Accepted split and whole relations produce the issued prompt's exact reply under the specified extraction and binding hypotheses. Ordered local relations compose to a deterministic reference fold. Appending to a list preserves its prefix and increases its length by one. |
| [Cost](NeuroGrid/Cost.lean) | Flat payload lower bound, identical-worker capacity bound, exact merge count for a perfect binary tree, and a finite union bound for two extraction and two binding failures. |
| [Tensor](NeuroGrid/Tensor.lean) | The two-sided contraction of a dense matrix product equals a dot product of contracted input and weight lanes. |

[Audit.lean](NeuroGrid/Audit.lean) reports kernel dependencies on the checked theorems. The expected dependencies are Lean's `propext`, `Quot.sound` and `Classical.choice`. No protocol-specific axiom is introduced. The widened Granite lane lemmas bound the unconstrained integer sum below half the field modulus and the limb partials below the signed 64-bit limit. Granite separately rejects actual accumulators outside its narrower ±2⁵² policy. The lemmas provide no assurance that all checkpoint executions meet that policy or that Q18 agrees with BF16 for all inputs. Proofs of the Go R1CS compiler, concrete Poseidon2/Groth16 algorithms, and end-to-end Granite operations are open.

## Statements, privacy and trust

The verifier uses independently retained keys and a 64-byte issued request containing a nonce and a salted, domain-separated BN254 Poseidon2 prompt commitment. The fixed model coefficients and circuit order enter the setup relation. The whole proof binds both public output tokens directly. The split proof also publishes a salted commitment to the prefill cache, packed in eight five-bit lanes. The verifier checks that the two proofs agree on that root and the first token. Each stage uses a separately retained verification key. Issuers use fresh nonces. The same request and valid proof can be checked repeatedly. Single-use acceptance would require a separate request ledger. [Verifier CLI](../compute/native/tensor_gkr/cmd/private-verifier/main.go) · [Wire and verification code](../compute/native/tensor_gkr/privatepilot/wire/wire.go)

Soundness depends on Groth16 knowledge soundness for the selected BN254 implementation and setup, trusted distribution of the intended verification keys, and commitment binding for the relevant nonce and domain. The Lean statements take extraction and binding as hypotheses for the actual openings. The four bad events give a union upper bound on the failure probability in a finite uniform experiment when each assumption supplies its own bound. The project provides no cryptographic reduction or numerical concrete-security claim for this composition. Groth16 setup here is local and requires that the trapdoor stays unavailable to provers. A deployable setup and independently authenticated key publication remain open. [Groth16](https://eprint.iacr.org/2016/260) · [Poseidon2](https://eprint.iacr.org/2023/323)

Verifier privacy depends on Groth16 zero knowledge and computational hiding of the freshly salted commitments. Public tokens, nonce, lengths and one split boundary digest remain visible. One prompt is identifiable from its public output alone, as Lean proves. The local capture process sees the prompt and state. A split worker sees its assigned witness, including the prompt for worker one or the incoming cache for worker two. Privacy from those processes needs a different witness ownership or computation scheme. Workers and the assembler have no authority to certify correctness. The standalone verifier runs with no checkpoint, model interpreter, proving key or witness. [Prover and witness handling](../compute/native/tensor_gkr/privatepilot/prover.go)

## Reproduce the benchmark

Use Linux, Go 1.26.11, Python 3.12 and GNU `time`. Keep all files in the scratch directory. Throughput and latency are for this fixed pilot.

```sh
scratch=$(mktemp -d)
(cd compute/native/tensor_gkr && go test ./... && go vet ./... &&
  go build -trimpath -o "$scratch/private-prover" ./cmd/private-prover &&
  go build -trimpath -o "$scratch/private-verifier" ./cmd/private-verifier)
PYTHONPATH=compute GOMAXPROCS=4 python formal/benchmark.py \
  "$scratch/private-prover" "$scratch/private-verifier" "$scratch/benchmark" \
  > "$scratch/report.json"
install="$scratch/benchmark/verifier-only"
"$scratch/private-verifier" whole "$install" "$install/run-0/request.bin" "$install/run-0/whole.receipt"
"$scratch/private-verifier" split "$install" "$install/run-0/request.bin" "$install/run-0/split.receipt"
```

For offline verification, copy only the verifier and `verifier-only` directory into a fresh network-disabled container. The benchmark ran seven repetitions on a Ryzen 5 5600X in Linux Docker on Windows, with four Go scheduler threads and CPU proving. Prompt ID `2` generated IDs `[3, 3]`. Median durations are shown. Peak RSS is the maximum per subprocess across the seven repetitions. The split workers ran in distinct simultaneous OS processes. Capture completed before proving in this measurement. Loopback measures local TCP payload transport, including framing and process overhead, without WAN latency or private worker transport confidentiality.

| Phase | Whole | Split |
| --- | ---: | ---: |
| Native two-position inference | 1.9 µs | 1.9 µs |
| Capture, including inference and job writes | 1.69 ms | 1.69 ms |
| Proving-key load, first and second where applicable | 20.18 ms | 39.68 / 23.23 ms |
| Witness assignment, first and second where applicable | 0.16 ms | 0.18 / 0.28 ms |
| Cryptographic prove call, first and second where applicable | 12.43 ms | 20.70 / 16.04 ms |
| Proving process wall time, including parallel completion | 40.64 ms | 75.18 ms |
| Receipt assembly, process wall time | In prover output | 8.20 ms |
| Final receipt TCP loopback | 0.92 ms | 0.77 ms |
| Independent verification in process | 1.79 ms | 3.24 ms |
| Independent verification including process startup | 8.16 ms | 9.56 ms |
| Receipt size | 166 bytes | 362 bytes |
| Maximum proving RSS per process | 14.13 MiB | 15.13 / 14.25 MiB |
| Maximum verification RSS | 7.88 MiB | 8.00 MiB |

Setup took 0.319 s at 20.26 MiB peak RSS. The whole, first and second circuits had 738, 1,234 and 721 constraints. Capture peaked at 10.13 MiB. The worker jobs used 163 and 138 bytes and transferred over loopback in 0.95 and 0.82 ms. The split receipt contains two Groth16 proofs. The whole receipt contains one 164-byte gnark proof covering the complete model run plus two public token bytes. The second curve proof and boundary hash cost account for part of the worker split's extra work. Small receipts and sub-second verification are measured here. Proving takes orders of magnitude longer than native inference on this model. [Benchmark driver](benchmark.py)

The executable regression enumerates all four prompts under both modes. It rejects output and proof mutation, cache commitment and private opening mutation, two individually valid proofs on disconnected caches, reversed proof order and replay against a freshly issued request. A proof for altered weights verifies under its alternate key and is rejected under the intended model key. The decoder rejects unexpected proof layout and variable-length commitment counts before calling the library point decoder. The trusted-key assumption and Go-to-Lean correspondence remain distinct from these tests. [Integration test](../compute/native/tensor_gkr/privatepilot/prover_test.go)

The verification run passed the full native Go suite and `go vet`, six Python compact tests with real checkpoint-derived projection receipts, four Python Granite layer tests with the saved receipt and installation, thirteen Python Granite run tests with NumPy, and ten Kimchi tests with the pinned checkpoint projection sample. [Granite baseline](../architecture.md#profile-on-checkpoint-derived-weights)

## Cost and next implementation gate

For `L` decoder blocks, model width `d`, KV width `k`, MLP width `m`, `T` evaluated positions, `G` scored positions and vocabulary size `V`, dense projections take `T L (2d² + 2dk + 3dm) + G d V` multiply-accumulates. Exact causal attention adds work proportional to `L d` times the sum of attended prefix lengths. Live KV tensors occupy `Θ(L k T)` numeric lanes. Reopening all prefixes multiplies the data movement by the average prefix length. An append-only hiding commitment can compress boundary traffic but attention still needs authenticated access to the relevant prefix values. If the proof checks `S` segments, a flat verifier reads at least `S` proofs. A balanced binary recursion tree would check `S−1` merges with logarithmic depth under sufficient parallelism, plus the leaves. Folding can amortize similar sequential relations and still needs an end proof. [Nova](https://eprint.iacr.org/2021/370)

The realistic proving time floor is the largest of dependency span, total work divided by effective worker throughput, and bytes moved divided by effective bandwidth. Key loading, memory bandwidth, network and accelerator occupancy can dominate different phases. Batch tensor sumcheck shares fixed weight folds across requests. For a dense `K × N` weight matrix and batch `B`, one shared plain fold and boundary contractions cost `O(KN + BK + BN)` field operations before polynomial openings and transcript work. With independently sampled `u, v` following binding commitments to all batch tensors, a nonzero product error `D` has `Pr[uᵀ D v = 0] ≤ 2/|F|` by first conditioning on whether `Dv=0`. This is an algebraic estimate for uniform field challenges. Privacy-preserving opening checks, Fiat–Shamir, adaptive queries and concrete soundness require their own analysis. [GKR](https://www.microsoft.com/en-us/research/publication/delegating-computation-interactive-proofs-muggles/) · [Time-optimal GKR](https://arxiv.org/abs/1304.3812)

The next scale experiment is one checkpoint-derived Q18 block with tensor sumcheck, hiding openings against reusable weight commitments, and batched nonlinear checks for rounding, ranges, RMSNorm, attention and SiLU. A candidate polynomial commitment must be hiding for private tensors and handle transcript-bound evaluations. KZG evaluation proofs illustrate constant-size openings under a structured setup. Transparent and inner-product alternatives need comparison at the same dimensions, including openings, memory, proving keys and verification. Measure the CPU path before enabling GPU sumcheck, FFT and MSM. Lookup-table preparation and GPU transfer belong in the latency budget. Add a short two-position cache handoff with the independently verified hidden state before introducing recursive aggregation. [KZG](https://cypherpunks.ca/~iang/pubs/PolyCommit-AsiaCrypt.pdf) · [LogUp/GKR](https://eprint.iacr.org/2023/1284) · [ICICLE GPU sumcheck](https://dev.ingonyama.com/3.6.0/icicle/primitives/sumcheck)

## Verified arithmetic for one private Granite block

The private backend operates on one block of the pinned checkpoint. It consumes the previously captured Q18 trace and produces 25 stage proofs. The verifier takes separately trusted public verification keys, weight row commitments, an issued request and the receipt. Model parameters used inside nonlinear circuits are opened only in proof witnesses. The receipt exposes salted commitments, public folded views of the projection weights and Groth16 proofs. Both ends of each activation or cache edge must open the same ordered roots. The prover can keep the accepted output and cache openings separately for the next block or position. [Private block architecture](../architecture.md#one-private-granite-decoder-block)

The matched binary and lookup projection circuits use the same commitment and contraction relations. In the lookup variant the generated remainder expression is 131072 + magnitude − 262144 × quotient. The native test extracts the compiled affine row of that helper and compares every coefficient and wire to the equation in Lean. Lean rewrites the field equation to the exact integer quotient law after checking the 52-, 35- and 18-bit bounds. It proves ties away from zero for both signs, strict signed admission from the shifted nonzero digit, absence of wrap for packed words, and equality of ordered chunk openings on the binding event. The native test also compiles both complete projection variants and checks honest witnesses and malicious changes at rounding and signed-range boundaries. [Lean model](NeuroGrid/GraniteBlock.lean) · [Native tests](../compute/native/tensor_gkr/private_granite_test.go)

The correspondence check covers one lowered affine row and its tested integration. A full refinement proof still needs the compiler's lookup, Poseidon2 and witness equations, all nonlinear stage circuits and the file-to-statement mapping. The protocol also assumes binding and hiding of salted tensor commitments, binding of the installed weight row commitments, a sound Groth16 setup and proving implementation, and a random-oracle analysis of projection challenges. If fixed tensors give a nonzero raw-output error vector, its multilinear extension is nonzero and has degree at most the number of output challenge coordinates. A uniform field challenge then has failure probability at most that degree divided by the field size, conditional on fixed correct openings. Fiat–Shamir and adaptive statements require a separate cryptographic reduction. [Tensor contraction theorem](NeuroGrid/Tensor.lean) · [Proof-system assumptions](https://eprint.iacr.org/2016/260)

With a checkpoint-derived v2 or v3 public baseline and a captured layer trace, build the native binary as in the reproducibility guide. Run the following from the repository root under Linux. Use absolute paths and an independent scratch directory.

```sh
PYTHONPATH=compute python -m neurogrid.proofs.granite_private setup \
  "$native" "$legacy_install" "$scratch/private_block"
PYTHONPATH=compute GOMAXPROCS=4 GOGC=65 python formal/benchmark_block.py private \
  "$native" "$scratch/private_block" "$trace" "$scratch/cold-warm"
PYTHONPATH=compute GOMAXPROCS=4 GOGC=65 python formal/benchmark_block.py rounding \
  "$native" "$scratch/private_block" "$trace" "$scratch/rounding"
PYTHONPATH=compute python -m neurogrid.proofs.granite_private verify \
  "$native" "$isolated_public" "$isolated_request" "$isolated_receipt"
```

Copy only the trusted public directory, the issued request, the receipt and the native verifier into the isolated environment, together with the verification package. The benchmark driver accepts an open-baseline mode with the original issued request to compare cold and warm proving without changing the trace, hardware or proof plan. The rounding mode changes only the rounding relation's implementation on the checkpoint's 4,096-by-512 gate projection tail. The CPU samples record wall time, receipt bytes and resident RAM. [Benchmark driver](benchmark_block.py) · [Baseline reproduction](../docs/reproducibility.md)

The complete layer-0, position-1 private receipt used 2,117,274 bytes. The standalone verification run accepted all 25 stages in 2.51 s with 48.42 MiB aggregate RSS. On the same trace, cold proving took 171.76 s and warm proving took 129.62 s. Peak process-tree RSS was 5.93 GiB cold and 6.40 GiB warm. The proving-key load fell from 26.73 s to 0.71 ms. The proof authenticates a single real block transition from independently issued input and cache roots. The provenance of those inputs belongs to upstream proofs. [Full performance breakdown](../architecture.md#complete-block-measurements)

On the matched real 4,096-by-512 projection, the lookup variant reduced the constraint count from 215,146 to 195,703. Proving wall time went from 2.24 to 2.09 s with the same 131,268-byte receipt. The independently checked cache handoff in this fixture covers the block's old-to-new KV state and the internal tensor joins. Linking proofs across two real consecutive positions remains open. [Matched experiment](../architecture.md#complete-block-measurements)

### Reproduce the CUDA comparison

Build the CUDA image from the repository root on a Docker host with NVIDIA GPU passthrough. The default architecture is `75` for the GTX 1650 SUPER. The image builds the BN254 backend from `icicle-gnark` v3.2.2, which gnark v0.16.5 pins. It includes an independent CPU binary. Both paths consume the existing pinned keys, including the lookup commitments. The CUDA path requires a working CUDA device and streams the largest key vectors from host memory on demand.

```sh
docker build -t neurogrid-cuda:13.0.2 -f compute/native/tensor_gkr/Dockerfile.cuda compute/native/tensor_gkr
```

Use the private installation, saved trace, issued request and input openings from the CPU run above. Mount them under `/fixture` with paths matching the example, and provide a writable scratch mount at `/bench`. Mount any weight symlink targets at the paths recorded when the private installation was created. With the repository mounted read-only at `/repo`, run the benchmarks sequentially in the same image. Pass Docker `--gpus all` for the CUDA run. Both use the same worker scheduler settings and verify using `neurogrid-cpu`.

```sh
export PYTHONPATH=/repo/compute GOMAXPROCS=4 GOGC=65
python3 /repo/formal/benchmark_block.py private /usr/local/bin/neurogrid-cpu \
  /fixture/private_block /fixture/trace /bench/cpu \
  --request /fixture/issued.json --openings /fixture/opening
python3 /repo/formal/benchmark_block.py private /usr/local/bin/neurogrid-cuda \
  /fixture/private_block /fixture/trace /bench/cuda \
  --request /fixture/issued.json --openings /fixture/opening \
  --gpu --verify-binary /usr/local/bin/neurogrid-cpu
```

The first request starts fresh worker processes. The second reuses them and their host keys. Disk caches are uncontrolled. NVML samples device-wide used VRAM at 50 ms intervals, including desktop use under WSL 2. The recorded starting value allows comparison with the phase's sampled peak. Per-process VRAM is unavailable through the local driver interface. To verify independently, copy the two receipts to a GPU-free container with the CPU binary, the separately trusted public installation and the original request. [Benchmark driver](benchmark_block.py)

The GTX 1650 SUPER proved the complete block cold in 144.31 s and warm in 76.77 s. The matched CPU samples took 189.83 s and 166.13 s. The CUDA runs peaked at 3,835 and 3,836 MiB of card-wide VRAM use. Both receipts verified offline on CPU. The backend comparison reuses the same circuits and keys as the arithmetic checks above. [CUDA block measurements](../architecture.md#cuda-proving-on-the-private-block)
