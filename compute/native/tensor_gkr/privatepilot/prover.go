package privatepilot

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"time"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/frontend/cs/r1cs"

	"neurogrid.local/tensor/privatepilot/wire"
)

type SetupStats struct {
	Mode        string  `json:"mode"`
	Constraints int     `json:"constraints"`
	Seconds     float64 `json:"seconds"`
}

var modes = [...]string{"whole", "first", "second"}

func circuit(mode string) frontend.Circuit {
	switch mode {
	case "whole":
		return &wholeCircuit{}
	case "first":
		return &firstCircuit{}
	case "second":
		return &secondCircuit{}
	default:
		return nil
	}
}

func Setup(root string) ([]SetupStats, error) {
	if err := os.Mkdir(root, 0700); err != nil {
		return nil, err
	}
	private, public := filepath.Join(root, "private"), filepath.Join(root, "public")
	for _, dir := range []string{private, public} {
		if err := os.Mkdir(dir, 0700); err != nil {
			return nil, err
		}
	}
	var stats []SetupStats
	for _, mode := range modes {
		start := time.Now()
		cs, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, circuit(mode))
		if err != nil {
			return nil, err
		}
		pk, vk, err := groth16.Setup(cs)
		if err != nil {
			return nil, err
		}
		for _, file := range []struct {
			path     string
			artifact io.WriterTo
		}{
			{filepath.Join(private, mode+".r1cs"), cs},
			{filepath.Join(private, mode+".pk"), pk},
			{filepath.Join(public, mode+".vk"), vk},
		} {
			var data bytes.Buffer
			if _, err := file.artifact.WriteTo(&data); err != nil {
				return nil, err
			}
			if err := wire.WriteNew(file.path, data.Bytes()); err != nil {
				return nil, err
			}
		}
		stats = append(stats, SetupStats{mode, cs.GetNbConstraints(), time.Since(start).Seconds()})
	}
	return stats, nil
}

func Issue(root string, token int) error {
	if token < 0 || token >= len(embeddings) {
		return errors.New("prompt token must be in [0, 4)")
	}
	if err := os.Mkdir(root, 0700); err != nil {
		return err
	}
	var nonce, blind fr.Element
	if _, err := nonce.SetRandom(); err != nil {
		return err
	}
	if _, err := blind.SetRandom(); err != nil {
		return err
	}
	request := wire.Request{Nonce: nonce, Prompt: nativeCommit(promptDomain, nonce, blind, uint64(token))}
	if err := wire.WriteNew(filepath.Join(root, "request.bin"), request.Bytes()); err != nil {
		return err
	}
	encoded := blind.Bytes()
	return wire.WriteNew(filepath.Join(root, "opening.bin"), append([]byte{byte(token)}, encoded[:]...))
}

type CaptureStats struct {
	Reply            [2]uint8 `json:"reply"`
	InferenceSeconds float64  `json:"inference_seconds"`
	CaptureSeconds   float64  `json:"capture_seconds"`
}

func Capture(root string) (CaptureStats, error) {
	start := time.Now()
	var stats CaptureStats
	request, err := wire.ReadRequest(filepath.Join(root, "request.bin"))
	if err != nil {
		return stats, err
	}
	opening, err := wire.ReadExact(filepath.Join(root, "opening.bin"), 1+wire.ScalarBytes)
	if err != nil {
		return stats, err
	}
	var blind, cacheBlind fr.Element
	if err = blind.SetBytesCanonical(opening[1:]); err != nil || opening[0] >= 4 ||
		nativeCommit(promptDomain, request.Nonce, blind, uint64(opening[0])) != request.Prompt {
		return stats, errors.New("invalid issued prompt opening")
	}
	inference := time.Now()
	first, past := position(cpu{}, int(opening[0]), nil)
	second, _ := position(cpu{}, first, &past)
	stats.InferenceSeconds = time.Since(inference).Seconds()
	stats.Reply = [2]uint8{uint8(first), uint8(second)}
	if _, err = cacheBlind.SetRandom(); err != nil {
		return stats, err
	}
	boundary := nativeCommit(cacheDomain, request.Nonce, cacheBlind, packCache(past))
	boundaryBytes, cacheBlindBytes := boundary.Bytes(), cacheBlind.Bytes()
	for _, mode := range modes {
		dir := filepath.Join(root, mode)
		if err := os.Mkdir(dir, 0700); err != nil {
			return stats, err
		}
		data := request.Bytes()
		data = append(data, byte(first), byte(second))
		switch mode {
		case "whole":
			data = append(data, opening...)
		case "first":
			data = append(data, boundaryBytes[:]...)
			data = append(data, opening...)
			data = append(data, cacheBlindBytes[:]...)
		case "second":
			data = append(data, boundaryBytes[:]...)
			data = append(data, cacheBlindBytes[:]...)
			for _, layer := range past {
				for _, lane := range layer {
					data = append(data, byte(lane))
				}
			}
		}
		if err := wire.WriteNew(filepath.Join(dir, "job.bin"), data); err != nil {
			return stats, err
		}
	}
	stats.CaptureSeconds = time.Since(start).Seconds()
	return stats, nil
}

func assignment(mode, path string) (frontend.Circuit, []byte, error) {
	const header = 2*wire.ScalarBytes + 2
	const field = wire.ScalarBytes
	length := map[string]int{"whole": 1 + field, "first": 1 + 3*field, "second": 2*field + 8}[mode]
	if length == 0 {
		return nil, nil, errors.New("invalid proof mode")
	}
	data, err := wire.ReadExact(path, header+length)
	if err != nil {
		return nil, nil, err
	}
	var nonce, prompt fr.Element
	if err = nonce.SetBytesCanonical(data[:field]); err != nil {
		return nil, nil, err
	}
	if err = prompt.SetBytesCanonical(data[field : 2*field]); err != nil {
		return nil, nil, err
	}
	a, b := data[2*field], data[2*field+1]
	if a >= 4 || b >= 4 {
		return nil, nil, errors.New("invalid job reply")
	}
	payload := data[header:]
	var blind, boundary, cacheBlind fr.Element
	if mode == "whole" {
		err = blind.SetBytesCanonical(payload[1:])
		return &wholeCircuit{nonce, prompt, a, b, payload[0], blind}, []byte{a, b}, err
	}
	if err = boundary.SetBytesCanonical(payload[:field]); err != nil {
		return nil, nil, err
	}
	digest := boundary.Bytes()
	if mode == "first" {
		if err = blind.SetBytesCanonical(payload[field+1 : 2*field+1]); err != nil {
			return nil, nil, err
		}
		err = cacheBlind.SetBytesCanonical(payload[2*field+1:])
		return &firstCircuit{nonce, prompt, a, boundary, payload[field], blind, cacheBlind}, append([]byte{a}, digest[:]...), err
	}
	if err = cacheBlind.SetBytesCanonical(payload[field : 2*field]); err != nil {
		return nil, nil, err
	}
	var past state[frontend.Variable]
	for i := range past {
		for j := range past[i] {
			past[i][j] = payload[2*field+4*i+j]
		}
	}
	return &secondCircuit{nonce, a, b, boundary, cacheBlind, past}, append([]byte{a, b}, digest[:]...), nil
}

func load(path string, artifact io.ReaderFrom) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	if n, err := artifact.ReadFrom(f); err != nil || n != info.Size() {
		return fmt.Errorf("invalid proving artifact %s", filepath.Base(path))
	}
	return nil
}

type ProveStats struct {
	KeySeconds     float64 `json:"key_seconds"`
	WitnessSeconds float64 `json:"witness_seconds"`
	ProveSeconds   float64 `json:"prove_seconds"`
	Bytes          int     `json:"bytes"`
}

func Prove(mode, private, job, output string) (ProveStats, error) {
	var stats ProveStats
	w, prefix, err := assignment(mode, job)
	if err != nil {
		return stats, err
	}
	start := time.Now()
	cs, pk := groth16.NewCS(ecc.BN254), groth16.NewProvingKey(ecc.BN254)
	if err = load(filepath.Join(private, mode+".r1cs"), cs); err != nil {
		return stats, err
	}
	if err = load(filepath.Join(private, mode+".pk"), pk); err != nil {
		return stats, err
	}
	stats.KeySeconds = time.Since(start).Seconds()
	start = time.Now()
	witness, err := frontend.NewWitness(w, fr.Modulus())
	if err != nil {
		return stats, err
	}
	stats.WitnessSeconds = time.Since(start).Seconds()
	start = time.Now()
	proof, err := groth16.Prove(cs, pk, witness)
	if err != nil {
		return stats, err
	}
	stats.ProveSeconds = time.Since(start).Seconds()
	var proofData bytes.Buffer
	if _, err := proof.WriteTo(&proofData); err != nil || proofData.Len() != wire.ProofBytes {
		return stats, errors.New("unexpected Groth16 proof length")
	}
	receipt := append(prefix, proofData.Bytes()...)
	stats.Bytes = len(receipt)
	return stats, wire.WriteNew(output, receipt)
}
