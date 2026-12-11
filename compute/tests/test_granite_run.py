"""Regression tests for Granite request binding and complete transcript coverage."""

from contextlib import ExitStack
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import importlib.util
import shutil
import struct
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest import skipUnless
from unittest.mock import patch
import zipfile

from neurogrid.proofs import granite_boundary as boundary, granite_layer as layer, granite_run as run
from neurogrid.proofs import granite_transport as transport
from neurogrid.serialization import write_json


def embeddings(rows):
    nodes = {boundary.LEAVES + token: boundary.leaf(token, row) for token, row in rows.items()}
    for _ in range(boundary.DEPTH):
        for parent in {index // 2 for index in nodes if index > 1 and index // 2 not in nodes}:
            nodes[parent] = boundary.node(nodes.get(2 * parent, bytes(32)), nodes.get(2 * parent + 1, bytes(32)))
    openings = {}
    for token, row in rows.items():
        index = boundary.LEAVES + token
        siblings = []
        for _ in range(boundary.DEPTH):
            siblings.append(nodes.get(index ^ 1, bytes(32)))
            index //= 2
        openings[token] = row + b"".join(siblings)
    return nodes[1].hex(), openings


class GraniteRunTest(TestCase):
    def setUp(self):
        resources = self.enterContext(ExitStack())
        self.root = Path(resources.enter_context(TemporaryDirectory()))
        self.public = self.root / "public"
        self.bundle = self.root / "bundle"
        self.request = self.root / "request.json"
        (self.bundle / "embeddings").mkdir(parents=True)
        (self.bundle / "receipts").mkdir()
        self.public.mkdir()
        resources.enter_context(patch.object(layer, "LAYERS", 2))
        # The native stage verifiers have their own cryptographic tests. These
        # doubles reject every byte of an unexpected statement, testing the
        # composition logic independently of slow checkpoint and key setup.
        resources.enter_context(patch.object(layer, "load_installation", self.model_at))
        resources.enter_context(patch.object(layer, "verify", self.layer_check))
        resources.enter_context(patch.object(boundary, "load", lambda _: self.boundary))
        resources.enter_context(patch.object(boundary, "verify", self.head_check))
        root, self.openings = embeddings({token: struct.pack("<q", token) * layer.WIDTH for token in (1, 5, 9)})
        self.boundary = {"embedding": root}
        self.layers = {run.unit(pos, index): {"position": pos, "layer": index, "protocol": layer.BATCHED_PROTOCOL,
                                             "weights": {"q": "a" * 64}}
                       for pos in range(3) for index in range(2)}
        write_json(self.public / "run.json", {"protocol": run.PROTOCOL, "revision": layer.REVISION, "positions": 3,
                   "boundary": run.pin(self.boundary), "units": {name: run.pin(m) for name, m in self.layers.items()}})
        statement = run.issue(self.public, [1, 5], 2, self.request)
        roots = [run.empty_cache(0), run.empty_cache(1)]
        for pos, token in enumerate((1, 5, 9)):
            opening = self.openings[token]
            (self.bundle / "embeddings" / f"p{pos:02d}.bin").write_bytes(opening)
            activation = layer.digest(opening[:boundary.ROW_BYTES])
            for index in range(2):
                name = run.unit(pos, index)
                # Construct the child statement separately from run.layer_claim.
                manifest = self.layers[name]
                nonce = run.pin([run.PROTOCOL, statement, pos, index])
                child = layer.bound_request(manifest, nonce, activation, roots[index])
                activation = run.pin(["out", pos, index])
                roots[index] = run.pin(["kv", pos, index])
                self.record(name, {"request": child, "output": activation, "cache": roots[index]})
            if pos >= 1:
                self.record(run.unit(pos, None), {"request": statement, "position": pos, "input": activation,
                                                 "token": 9 if pos == 1 else 11})
        write_json(self.bundle / "reply.json", {"tokens": [9, 11]})

    def model_at(self, public):
        return self.layers[public.name]

    def record(self, unit, data):
        target = self.bundle / "receipts" / unit
        target.mkdir(exist_ok=True)
        write_json(target / "witness.json", data)

    def layer_check(self, _, public, request, path):
        proof = run.json_at(path / "witness.json")
        if proof["request"] != run.json_at(request):
            raise ValueError("Substituted layer statement")
        return {"output": proof["output"], "kv_after": proof["cache"], "bundle_bytes": 100, "proof_bytes": 80}

    def head_check(self, _, public, model, request, position, expected, path):
        proof = run.json_at(path / "witness.json")
        if (proof["request"], proof["position"], proof["input"]) != (request, position, expected):
            raise ValueError("Substituted output head statement")
        return proof["token"], {"bundle_bytes": 100, "proof_bytes": 80}

    def verify(self, request=None):
        return run.verify(Path("unused"), self.public, request or self.request, self.bundle)

    def test_prefill_and_two_generated_tokens(self):
        verified = self.verify()
        self.assertEqual((verified["tokens"], verified["positions"], verified["units"]), ([9, 11], 3, 8))

    def test_wrong_activation_or_cache_handoff_is_rejected(self):
        for name, field in (("p00-l00", "output"), ("p00-l01", "cache")):
            with self.subTest(name=name, field=field):
                path = self.bundle / "receipts" / name / "witness.json"
                original = path.read_bytes()
                proof = run.json_at(path)
                proof[field] = "f" * 64
                path.write_bytes(layer.canonical(proof))
                with self.assertRaisesRegex(ValueError, "Substituted layer statement"):
                    self.verify()
                path.write_bytes(original)

    def test_modified_weights_or_reordered_layers_are_rejected(self):
        public = self.layers["p00-l00"]
        public["weights"] = {"q": "c" * 64}
        with self.assertRaisesRegex(ValueError, "issued Granite model"):
            self.verify()
        public["weights"] = {"q": "a" * 64}
        origin = self.bundle / "receipts" / "p00-l00" / "witness.json"
        shutil.copyfile(self.bundle / "receipts" / "p00-l01" / "witness.json", origin)
        with self.assertRaisesRegex(ValueError, "Substituted layer statement"):
            self.verify()

    def test_modified_output_or_truncation_are_rejected(self):
        reply = self.bundle / "reply.json"
        reply.write_bytes(layer.canonical({"tokens": [9, 10]}))
        with self.assertRaisesRegex(ValueError, "proven greedy output"):
            self.verify()
        reply.write_bytes(layer.canonical({"tokens": [9]}))
        with self.assertRaisesRegex(ValueError, "length or EOS"):
            self.verify()

    def test_fresh_request_rejects_replay(self):
        next_request = self.root / "other-request.json"
        run.issue(self.public, [1, 5], 2, next_request)
        with self.assertRaisesRegex(ValueError, "Substituted layer statement"):
            self.verify(next_request)

    def test_different_and_modified_embedding_openings_are_rejected(self):
        file = self.bundle / "embeddings" / "p01.bin"
        file.write_bytes(self.openings[1])
        with self.assertRaisesRegex(ValueError, "trusted checkpoint commitment"):
            self.verify()
        original = self.openings[5]
        file.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        with self.assertRaisesRegex(ValueError, "trusted checkpoint commitment"):
            self.verify()

    def test_physical_batch_partitions_every_gated_lane(self):
        lanes = b"".join(struct.pack("<q", value) for value in range(layer.MLP))
        state = {}
        for tile in layer.PROJECTIONS:
            if tile.weight in ("mlp.gate_proj", "mlp.up_proj"):
                state[tile.name] = lanes[8 * tile.start:8 * (tile.start + tile.width)]
        for step in layer.WIDE_SILU:
            inputs = layer.inputs_for(step, state)
            self.assertEqual(inputs[:step.lanes * 8], inputs[step.lanes * 8:])
            state[step.outputs[0]] = inputs[:step.lanes * 8]
        self.assertEqual(layer.joined_gates(state, layer.BATCHED_PLAN), lanes)

    @skipUnless(importlib.util.find_spec("numpy"), "NumPy is required for the Q18 witness evaluator")
    def test_wide_reduction_widens_before_multiplication_and_rounds_after_sum(self):
        import numpy as np

        size = 2 * layer.WIDTH
        step = layer.Projection("wide", "fixture", "source", 0, 2, size)
        signed = np.zeros(size, dtype="<i8")
        signed[0] = (1 << 27) - 1
        signed[-1] = -(1 << 27) + 2
        values = np.zeros((size, 2), dtype="<i4")
        values[0, :] = [(1 << 24) - 1, -89]
        values[-1, :] = [1, 89]
        actual = layer.dot_q18(step, {"source": signed.tobytes()},
                               lambda start: values[start:start + layer.WIDTH])
        expected = [int(signed[0]) * int(a) + int(signed[-1]) * int(b)
                    for a, b in zip(values[0], values[-1], strict=True)]
        self.assertEqual(actual.tolist(), expected)

    @skipUnless(importlib.util.find_spec("numpy"), "NumPy is required for the Q18 witness evaluator")
    def test_wide_activation_policy_binds_the_projection_and_keeps_partial_sums_exact(self):
        import numpy as np

        size = 4 * layer.WIDTH
        step = layer.Projection("wide", "fixture", "source", 0, 2, size, lane_bits=layer.WIDE_LANE_BITS)
        activation = np.full(size, 1 << 29, dtype="<i8")
        matrix = np.zeros((size, 2), dtype="<i4")
        matrix[:layer.WIDTH, 0] = 1 << 22
        matrix[layer.WIDTH:3 * layer.WIDTH, 0] = -(1 << 21)
        matrix[-1, 1] = -3
        actual = layer.dot_q18(step, {"source": activation.tobytes()},
                               lambda start: matrix[start:start + layer.WIDTH])
        self.assertEqual(actual.tolist(), [0, -3 * (1 << 29)])
        claim = layer.projection_scope(step, 0, 1, "1" * 64)
        self.assertEqual(claim["Operation"], "wide.layer0.fixture.0")

    @skipUnless(importlib.util.find_spec("numpy"), "NumPy is required for the Q18 witness evaluator")
    def test_gated_projection_recombines_products_larger_than_int64_before_rounding(self):
        import numpy as np

        values = np.array([1 << 51, -(1 << 51), -1, 1], dtype="<i8")
        weights = np.array([[1 << 23, 1], [1 << 23, 1], [1, 0], [1, -1]], dtype="<i4")
        step = layer.Projection("down", "mlp.down_proj", "gated", 0, 2, 4, layer.WIDE_GATE_BITS)
        state = {"gated": values.tobytes()}
        self.assertEqual(layer.projection_left(state, step), values.tobytes())
        self.assertEqual(layer.dot_q18(step, state, lambda _: weights).tolist(), [0, -1])

    def test_archive_rejects_outside_paths_and_transfer_preserves_bytes(self):
        archive_path = self.root / "bad.zip"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("../outside.bin", "rejected")
        self.assertEqual(transport.loopback(archive_path)["bytes"], archive_path.stat().st_size)
        with self.assertRaisesRegex(ValueError, "Unexpected"):
            transport.verify(Path("unused"), self.public, self.request, archive_path)

    def test_trace_publication_allows_worker_overlap_and_separate_spool(self):
        ready = Event()
        captured = self.root / "captured"
        spool = self.root / "spool"

        def capture_layer(_, installed, request, source, target):
            name = installed.name
            model = self.layers[name]
            if name == "p00-l01":
                self.assertTrue(ready.wait(3), "The first worker must run before the last layer finishes")
            target.mkdir()
            sizes = layer.sizes(model["position"])
            layer.save_tensors(target, {output: bytes(8 * sizes[output])
                                       for output in ("output", "next-key", "next-value")})
            return {"inference_seconds": 0.01, "witness_seconds": 0.01}

        def capture_head(_, installation, model, request, position, activation, target):
            target.mkdir()
            return (9 if position == 1 else 11), {"inference_seconds": 0.01, "witness_seconds": 0.01}

        def prove(_, installation, request, spool, name, receipt):
            self.assertTrue((spool / name / "job.json").is_file())
            self.assertTrue((spool / name / "trace").is_dir())
            (receipt / name).mkdir()
            if name == "p00-l00":
                ready.set()
            return {"unit": name}

        with (patch.object(boundary, "open_embedding", lambda _, token: self.openings[token]),
              patch.object(layer, "trace", capture_layer), patch.object(boundary, "trace", capture_head),
              patch.object(run, "worker", prove)):
            report = run.capture(Path("unused"), self.root, self.request, spool, captured, workers=1, max_pending=2)
        self.assertEqual(report["provisional_tokens"], [9, 11])
        self.assertEqual(len(report["worker_reports"]), 8)
        self.assertFalse((captured / "traces").exists())

    def test_worker_supervisors_partition_the_published_jobs(self):
        spool = self.root / "spool"
        output = self.root / "worker-output"
        output.mkdir()
        names = sorted(run.unit(pos, index) for pos in range(2) for index in range(2))
        for name in names:
            (spool / name).mkdir(parents=True)
        (spool / "complete").mkdir()
        write_json(spool / "complete" / "job.json", {"request": run.pin(run.json_at(self.request)), "units": names})

        def prove(_, installation, request, spool, name, receipt):
            (receipt / name).mkdir()
            return {"unit": name}

        units = []
        with patch.object(run, "worker", prove), redirect_stdout(StringIO()):
            for shard in range(2):
                report = run.worker_loop(Path("unused"), self.root, self.request, spool, output,
                                         shard=shard, shards=2, idle_seconds=1)
                units.extend(report["units"])
        self.assertEqual(sorted(units), names)
