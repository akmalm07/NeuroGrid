"""Check the full private block receipt using a verifier-only fixture."""

import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

from neurogrid.proofs import granite_private as private
from neurogrid.serialization import write_json


class PrivateBlockWiringTest(unittest.TestCase):
    def test_silu_chunks_and_down_join_cover_the_complete_mlp(self):
        shapes = private.counts(1)
        down = next(step for step in private.PLAN if step.name == "down")
        self.assertEqual(sum(shapes[name] for name in private.GATE_NAMES), 12800)
        self.assertEqual(tuple(name for name, _ in private.stage_slices(down)[:-2]), private.GATE_NAMES)
        slices = [probe for step in private.PLAN if isinstance(step, private.layer.Stage) and step.kind.startswith("wide-silu")
                  for name, probe in private.stage_slices(step) if name == "gate-0"]
        self.assertEqual([(s.start, s.stop) for s in slices], [(0, 128), (128, 256)])


@unittest.skipUnless(os.environ.get("NEUROGRID_PRIVATE_BLOCK_CASE"), "Requires a private block receipt")
class PrivateBlockReceiptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(os.environ["NEUROGRID_PRIVATE_BLOCK_CASE"])
        cls.native = Path(os.environ["NEUROGRID_PRIVATE_BLOCK_BIN"])
        cls.public, cls.receipt, cls.request = root / "public", root / "receipt", root / "issued.json"

    def check(self, receipt=None, request=None):
        return private.verify(self.native, self.public, request or self.request, receipt or self.receipt)

    def test_complete_independent_receipt(self):
        report = self.check()
        self.assertEqual(report["segments"], 25)
        self.assertEqual(report["revision"], private.layer.REVISION)
        self.assertEqual(set(report["accepted"]), set(private.layer.STATE))

    def test_changed_roots_replay_and_proof_order(self):
        with TemporaryDirectory() as path:
            root = Path(path)
            other = root / "other.json"
            issued = json.loads(self.request.read_bytes())
            issued["nonce"] = ("0" if issued["nonce"][0] != "0" else "1") + issued["nonce"][1:]
            write_json(other, issued)
            with self.assertRaisesRegex(ValueError, "private .* proof rejected|authenticated polynomial opening"):
                self.check(request=other)
            for mutation in ("cache", "activation", "output", "order", "model-fold"):
                with self.subTest(mutation=mutation):
                    receipt = root / mutation
                    shutil.copytree(self.receipt, receipt)
                    if mutation == "order":
                        q, o = receipt / "q.proof", receipt / "o.proof"
                        q.write_bytes(o.read_bytes())
                    elif mutation == "model-fold":
                        q = receipt / "q.proof"
                        data = bytearray(q.read_bytes())
                        data[31] ^= 1
                        q.write_bytes(data)
                    else:
                        roots = receipt / "roots.json"
                        values = json.loads(roots.read_bytes())
                        target = {"cache": "next-value", "activation": "normalized", "output": "output"}[mutation]
                        old = values[target]
                        values[target] = old[:-1] + ("0" if old[-1] != "0" else "1")
                        roots.unlink()
                        write_json(roots, values)
                    with self.assertRaisesRegex(ValueError, "private .* proof rejected|authenticated polynomial opening"):
                        self.check(receipt=receipt)
