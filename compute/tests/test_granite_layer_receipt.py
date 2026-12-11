"""Validate a real Granite layer receipt and adversarial state transitions."""

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from neurogrid.proofs import compact, granite_layer as layer


@unittest.skipUnless(os.environ.get("NEUROGRID_GRANITE_LAYER_CASE"),
                     "Set NEUROGRID_GRANITE_LAYER_CASE to the saved real Granite layer artifacts")
class GraniteLayerReceiptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(os.environ["NEUROGRID_GRANITE_LAYER_CASE"])
        cls.binary = Path(os.environ["NEUROGRID_GRANITE_LAYER_BIN"])
        cls.public = cls.root / "independent" / "public"
        cls.request = cls.root / "independent" / "request.json"
        cls.bundle = cls.root / "independent" / "bundle"

    def verify(self, request=None, bundle=None, *, verified_state=None):
        with redirect_stdout(StringIO()):
            return layer.verify(self.binary, self.public, request or self.request, bundle or self.bundle,
                                verified_state=verified_state)

    def test_independent_layer_and_cache(self):
        with TemporaryDirectory() as folder:
            verified = Path(folder) / "accepted"
            result = self.verify(verified_state=verified)
            self.assertEqual(result["segments"], len(layer.PLAN))
            self.assertEqual(result["revision"], layer.REVISION)
            self.assertEqual(result["output"], layer.digest((verified / "activation.bin").read_bytes()))
            self.assertEqual(result["kv_after"], layer.cache_root(
                result["layer"], result["position"] + 1,
                (verified / "previous-key.bin").read_bytes(), (verified / "previous-value.bin").read_bytes()))

    def test_receipt_cannot_be_replayed_under_a_new_request(self):
        with TemporaryDirectory() as folder:
            request = Path(folder) / "request.json"
            layer.issue(self.public, self.bundle, request)
            with self.assertRaisesRegex(ValueError, "norm proof rejected"):
                self.verify(request=request)

    def test_substituted_tensors_and_missing_or_reordered_proofs_are_rejected(self):
        cases = (
            ("previous-key.bin", None, "incoming cache"),
            ("normalized.bin", None, "norm proof rejected"),
            ("next-key.bin", None, "attention proof rejected"),
            ("output.bin", None, "residual proof rejected"),
            ("q.proof", "k.proof", "rescale proof rejected"),
            ("down.proof", "", "Missing artifact down.proof"),
        )
        for name, substitute, expected in cases:
            with self.subTest(artifact=name), TemporaryDirectory() as folder:
                target = Path(folder)
                files = tuple(entry.name for entry in self.bundle.iterdir() if entry.name != name)
                compact.link_files(self.bundle, target, files)
                if substitute is None:
                    changed = bytearray((self.bundle / name).read_bytes())
                    changed[0] ^= 1
                    (target / name).write_bytes(changed)
                elif substitute:
                    compact.link_file(self.bundle / substitute, target / name)
                with self.assertRaisesRegex(ValueError, expected):
                    self.verify(bundle=target)

    def test_prover_cannot_change_an_existing_cache_lane(self):
        installation = self.root / "install"
        manifest, request, state = layer.open_request(self.public, self.request, self.bundle)
        step = layer.ATTENTION
        counts = layer.sizes(manifest["position"])
        state.update(layer.read_step(self.bundle, step, counts))
        for name in ("q", "k", "v"):
            state[name] = layer.read_bounded(self.bundle / f"{name}.bin", counts[name] * 8)
        changed = bytearray(state["next-value"])
        changed[0] ^= 1
        state["next-value"] = bytes(changed)
        with TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            job = Path(folder) / "attention"
            kind = layer.prepare_job(job, step, self.public, manifest, request, state)
            pin = layer.key_state(installation, kind, job)
            with self.assertRaisesRegex(ValueError, "constraint #[0-9]+ is not satisfied"):
                compact.command(self.binary, "layer-prove", job, key_pin=pin)


if __name__ == "__main__":
    unittest.main()
