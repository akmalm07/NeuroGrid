// Package wire reads public statements and verifies the private pilot's receipts.
// It does not import the model or the prover.
package wire

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark-crypto/ecc/bn254"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/backend/witness"
)

const (
	ScalarBytes = fr.Bytes
	firstG1     = 0
	proofG2     = bn254.SizeOfG1AffineCompressed
	secondG1    = proofG2 + bn254.SizeOfG2AffineCompressed
	countOffset = secondG1 + bn254.SizeOfG1AffineCompressed
	commitment  = countOffset + 4
	ProofBytes  = commitment + bn254.SizeOfG1AffineCompressed
)

type Request struct{ Nonce, Prompt fr.Element }

func ReadExact(path string, size int) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, int64(size)+1))
	if err != nil || len(data) != size {
		return nil, fmt.Errorf("expected %d bytes in %s", size, filepath.Base(path))
	}
	return data, nil
}

func WriteNew(path string, data []byte) error {
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return err
	}
	_, err = f.Write(data)
	return errors.Join(err, f.Close())
}

func ReadRequest(path string) (Request, error) {
	var result Request
	data, err := ReadExact(path, 2*ScalarBytes)
	if err != nil {
		return result, err
	}
	if err = result.Nonce.SetBytesCanonical(data[:ScalarBytes]); err != nil {
		return result, err
	}
	return result, result.Prompt.SetBytesCanonical(data[ScalarBytes:])
}

func (r Request) Bytes() []byte {
	nonce, prompt := r.Nonce.Bytes(), r.Prompt.Bytes()
	return append(nonce[:], prompt[:]...)
}

// Valid modes name circuits fixed by the verifier rather than chosen by the receipt.
func ReceiptSize(mode string) int {
	switch mode {
	case "whole":
		return 2 + ProofBytes
	case "first":
		return 1 + ScalarBytes + ProofBytes
	case "second":
		return 2 + ScalarBytes + ProofBytes
	case "split":
		return 2 + ScalarBytes + 2*ProofBytes
	default:
		return 0
	}
}

func Assemble(first, second []byte) ([]byte, error) {
	if len(first) != ReceiptSize("first") || len(second) != ReceiptSize("second") ||
		first[0] != second[0] || !bytes.Equal(first[1:1+ScalarBytes], second[2:2+ScalarBytes]) {
		return nil, errors.New("worker fragments disagree on their public boundary")
	}
	result := make([]byte, 0, ReceiptSize("split"))
	result = append(result, second[:2+ScalarBytes]...)
	result = append(result, first[1+ScalarBytes:]...)
	return append(result, second[2+ScalarBytes:]...), nil
}

func verify(keyDir, mode string, proofBytes []byte, scalars ...any) error {
	// This circuit has no gnark witness commitments. Reject dynamic lengths and
	// uncompressed tags before the generic decoder can allocate for a slice.
	if len(proofBytes) != ProofBytes || binary.BigEndian.Uint32(proofBytes[countOffset:commitment]) != 0 ||
		proofBytes[firstG1]&0xc0 == 0 || proofBytes[proofG2]&0xc0 == 0 ||
		proofBytes[secondG1]&0xc0 == 0 || proofBytes[commitment]&0xc0 == 0 {
		return errors.New("unexpected proof layout")
	}
	f, err := os.Open(filepath.Join(keyDir, mode+".vk"))
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Size() > 16384 {
		return errors.New("invalid verification key file")
	}
	vk := groth16.NewVerifyingKey(ecc.BN254)
	if n, err := vk.ReadFrom(f); err != nil || n != info.Size() {
		return errors.New("invalid trusted verification key encoding")
	}
	proof := groth16.NewProof(ecc.BN254)
	reader := bytes.NewReader(proofBytes)
	if _, err := proof.ReadFrom(reader); err != nil || reader.Len() != 0 {
		return errors.New("invalid proof encoding")
	}
	var canonical bytes.Buffer
	if _, err := proof.WriteTo(&canonical); err != nil || !bytes.Equal(canonical.Bytes(), proofBytes) {
		return errors.New("noncanonical proof encoding")
	}
	public, err := witness.New(fr.Modulus())
	if err != nil {
		return err
	}
	values := make(chan any, len(scalars))
	for _, scalar := range scalars {
		values <- scalar
	}
	close(values)
	if err = public.Fill(len(scalars), 0, values); err != nil {
		return err
	}
	if err := groth16.Verify(proof, vk, public); err != nil {
		return fmt.Errorf("%s proof rejected: %w", mode, err)
	}
	return nil
}

func Verify(keyDir, mode string, request Request, receipt []byte) ([2]uint8, error) {
	var reply [2]uint8
	if (mode != "whole" && mode != "split") || len(receipt) != ReceiptSize(mode) {
		return reply, errors.New("invalid receipt mode or length")
	}
	a, b := receipt[0], receipt[1]
	if a >= 4 || b >= 4 {
		return reply, errors.New("invalid public reply token")
	}
	if mode == "whole" {
		if err := verify(keyDir, "whole", receipt[2:], request.Nonce, request.Prompt, a, b); err != nil {
			return reply, err
		}
	} else {
		var boundary fr.Element
		const start = 2 + ScalarBytes
		if err := boundary.SetBytesCanonical(receipt[2:start]); err != nil {
			return reply, err
		}
		if err := verify(keyDir, "first", receipt[start:start+ProofBytes], request.Nonce, request.Prompt, a, boundary); err != nil {
			return reply, err
		}
		if err := verify(keyDir, "second", receipt[start+ProofBytes:], request.Nonce, a, b, boundary); err != nil {
			return reply, err
		}
	}
	return [2]uint8{a, b}, nil
}
