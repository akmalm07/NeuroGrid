package privatepilot

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"

	"github.com/consensys/gnark-crypto/ecc/bn254"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/logger"

	"neurogrid.local/tensor/privatepilot/wire"
)

func TestCompletePrivatePilot(t *testing.T) {
	logger.Disable()
	root := t.TempDir()
	keys := filepath.Join(root, "keys")
	if _, err := Setup(keys); err != nil {
		t.Fatal(err)
	}
	private, public := filepath.Join(keys, "private"), filepath.Join(keys, "public")
	for token, expected := range [][2]uint8{{0, 0}, {3, 3}, {3, 3}, {3, 3}} {
		t.Run(string(rune('0'+token)), func(t *testing.T) {
			work := filepath.Join(t.TempDir(), "work")
			if err := Issue(work, token); err != nil {
				t.Fatal(err)
			}
			report, err := Capture(work)
			if err != nil || report.Reply != expected {
				t.Fatalf("unexpected execution: %+v, %v", report, err)
			}
			request, err := wire.ReadRequest(filepath.Join(work, "request.bin"))
			if err != nil {
				t.Fatal(err)
			}
			pieces := map[string][]byte{}
			for _, mode := range modes {
				out := filepath.Join(work, mode+".bin")
				if _, err := Prove(mode, private, filepath.Join(work, mode, "job.bin"), out); err != nil {
					t.Fatal(err)
				}
				pieces[mode], err = wire.ReadExact(out, wire.ReceiptSize(mode))
				if err != nil {
					t.Fatal(err)
				}
			}
			pieces["split"], err = wire.Assemble(pieces["first"], pieces["second"])
			if err != nil {
				t.Fatal(err)
			}
			for _, mode := range []string{"whole", "split"} {
				got, err := wire.Verify(public, mode, request, pieces[mode])
				if err != nil || got != expected {
					t.Fatalf("%s returned %v, %v", mode, got, err)
				}
			}
			if token == 2 {
				adversarial(t, work, private, public, request, pieces)
			}
		})
	}
}

func adversarial(t *testing.T, work, private, public string, request wire.Request, pieces map[string][]byte) {
	t.Helper()
	fresh := filepath.Join(t.TempDir(), "fresh")
	if err := Issue(fresh, 2); err != nil {
		t.Fatal(err)
	}
	freshRequest, err := wire.ReadRequest(filepath.Join(fresh, "request.bin"))
	if err != nil {
		t.Fatal(err)
	}
	for _, mode := range []string{"whole", "split"} {
		receipt := pieces[mode]
		if _, err := wire.Verify(public, mode, freshRequest, receipt); err == nil {
			t.Fatal("fresh-nonce replay accepted")
		}
		changed := bytes.Clone(receipt)
		changed[1] ^= 1
		if _, err := wire.Verify(public, mode, request, changed); err == nil {
			t.Fatal("altered output accepted")
		}
		changed = bytes.Clone(receipt)
		changed[len(changed)-1] ^= 1
		if _, err := wire.Verify(public, mode, request, changed); err == nil {
			t.Fatal("altered proof accepted")
		}
	}
	malformed := bytes.Clone(pieces["whole"])
	const count = 2 + 2*bn254.SizeOfG1AffineCompressed + bn254.SizeOfG2AffineCompressed
	copy(malformed[count:count+4], []byte{0xff, 0xff, 0xff, 0xff})
	if _, err := wire.Verify(public, "whole", request, malformed); err == nil || err.Error() != "unexpected proof layout" {
		t.Fatalf("oversized optional commitment count did not fail before decoding: %v", err)
	}

	start := 2 + wire.ScalarBytes
	changed := bytes.Clone(pieces["split"])
	copy(changed[start:start+wire.ProofBytes], pieces["split"][start+wire.ProofBytes:])
	copy(changed[start+wire.ProofBytes:], pieces["split"][start:start+wire.ProofBytes])
	if _, err := wire.Verify(public, "split", request, changed); err == nil {
		t.Fatal("reordered worker proofs accepted")
	}
	changed = bytes.Clone(pieces["split"])
	changed[2] ^= 1
	if _, err := wire.Verify(public, "split", request, changed); err == nil {
		t.Fatal("changed cache commitment accepted")
	}

	for _, attack := range []struct {
		mode   string
		offset int
	}{
		{"whole", 2*wire.ScalarBytes + 2},  // Opening to another prompt.
		{"second", 4*wire.ScalarBytes + 2}, // A different initial KV lane.
	} {
		job, err := os.ReadFile(filepath.Join(work, attack.mode, "job.bin"))
		if err != nil {
			t.Fatal(err)
		}
		job[attack.offset] ^= 1
		input := filepath.Join(t.TempDir(), "changed.bin")
		if err := wire.WriteNew(input, job); err != nil {
			t.Fatal(err)
		}
		if _, err := Prove(attack.mode, private, input, input+".proof"); err == nil {
			t.Fatalf("altered private opening accepted for %s", attack.mode)
		}
	}
	validProofForDifferentCache(t, work, private, public, request, pieces)
	validProofForDifferentWeights(t, work, public, request)
}

func validProofForDifferentCache(t *testing.T, work, private, public string, request wire.Request, pieces map[string][]byte) {
	t.Helper()
	job, err := os.ReadFile(filepath.Join(work, "second", "job.bin"))
	if err != nil {
		t.Fatal(err)
	}
	const header = 2*wire.ScalarBytes + 2
	const cacheOffset = header + 2*wire.ScalarBytes
	job[cacheOffset] ^= 1
	var past state[int]
	for i := range past {
		for j := range past[i] {
			past[i][j] = int(job[cacheOffset+4*i+j])
		}
	}
	var blind fr.Element
	if err := blind.SetBytesCanonical(job[header+wire.ScalarBytes : cacheOffset]); err != nil {
		t.Fatal(err)
	}
	boundary := nativeCommit(cacheDomain, request.Nonce, blind, packCache(past))
	digest := boundary.Bytes()
	copy(job[header:header+wire.ScalarBytes], digest[:])
	a := pieces["split"][0]
	b, _ := position(cpu{}, int(a), &past)
	job[header-1] = byte(b)
	input := filepath.Join(t.TempDir(), "other-cache.job")
	if err := wire.WriteNew(input, job); err != nil {
		t.Fatal(err)
	}
	if _, err := Prove("second", private, input, input+".proof"); err != nil {
		t.Fatalf("could not prove the alternate local cache transition: %v", err)
	}
	other, err := wire.ReadExact(input+".proof", wire.ReceiptSize("second"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := wire.Assemble(pieces["first"], other); err == nil {
		t.Fatal("assembled fragments from disconnected caches")
	}
	// Bypass the assembler and present both valid fragments under the new root.
	const statement = 2 + wire.ScalarBytes
	spliced := bytes.Clone(pieces["split"])
	copy(spliced[:statement], other[:statement])
	copy(spliced[statement+wire.ProofBytes:], other[statement:])
	if _, err := wire.Verify(public, "split", request, spliced); err == nil {
		t.Fatal("verified fragments from disconnected caches")
	}
}

func validProofForDifferentWeights(t *testing.T, work, public string, request wire.Request) {
	t.Helper()
	root := t.TempDir()
	for _, file := range []string{"request.bin", "opening.bin"} {
		data, err := os.ReadFile(filepath.Join(work, file))
		if err != nil {
			t.Fatal(err)
		}
		if err := wire.WriteNew(filepath.Join(root, file), data); err != nil {
			t.Fatal(err)
		}
	}
	old := embeddings[2]
	embeddings[2] = embeddings[0]
	defer func() { embeddings[2] = old }()
	keys := filepath.Join(root, "keys")
	if _, err := Setup(keys); err != nil {
		t.Fatal(err)
	}
	report, err := Capture(root)
	if err != nil || report.Reply != [2]uint8{0, 0} {
		t.Fatalf("alternate weights did not change the reply: %+v, %v", report, err)
	}
	proof := filepath.Join(root, "other-model.proof")
	if _, err := Prove("whole", filepath.Join(keys, "private"), filepath.Join(root, "whole", "job.bin"), proof); err != nil {
		t.Fatal(err)
	}
	receipt, err := wire.ReadExact(proof, wire.ReceiptSize("whole"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := wire.Verify(filepath.Join(keys, "public"), "whole", request, receipt); err != nil {
		t.Fatalf("alternate circuit proof was not valid under its own key: %v", err)
	}
	if _, err := wire.Verify(public, "whole", request, receipt); err == nil {
		t.Fatal("original verifier accepted a proof for changed model weights")
	}
}
