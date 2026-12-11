package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"os"

	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr/polynomial"
	nativePoseidon "github.com/consensys/gnark-crypto/ecc/bn254/fr/poseidon2"
	"github.com/consensys/gnark/frontend"
	circuitPoseidon "github.com/consensys/gnark/std/permutation/poseidon2"
	"github.com/consensys/gnark/std/rangecheck"
)

const privateChunk = 512
const privateTensorDomain = uint64(0x4e475450)

type privateTensorSpec struct{ Lanes, Bits int }

func (s privateTensorSpec) chunks() int { return (s.Lanes + privateChunk - 1) / privateChunk }

func (s privateTensorSpec) valid() bool {
	return s.Lanes >= 0 && s.Lanes <= 32768 &&
		(s.Bits == wideLaneBits || s.Bits == wideGateBits)
}

func privateChunks(specs []privateTensorSpec) int {
	total := 0
	for _, spec := range specs {
		total += spec.chunks()
	}
	return total
}

func privateTag(count, bits int) uint64 {
	return privateTensorDomain<<32 | uint64(bits)<<16 | uint64(count)
}

func privateNativeDigest(lanes []int64, bits int, blind fr.Element) fr.Element {
	hash := nativePoseidon.NewCompressor(nativePoseidon.NewDefaultPermutation())
	h := fr.NewElement(privateTag(len(lanes), bits))
	offset := int64(1) << bits
	packedWidth := 252 / (bits + 1)
	base := fr.NewElement(uint64(offset * 2))
	var lane, packed fr.Element
	hash.CompressField(&h, &h, &blind)
	for first := 0; first < len(lanes); first += packedWidth {
		packed.SetZero()
		for j := min(first+packedWidth, len(lanes)) - 1; j >= first; j-- {
			lane.SetInt64(lanes[j] + offset)
			packed.Mul(&packed, &base).Add(&packed, &lane)
		}
		hash.CompressField(&h, &h, &packed)
	}
	return h
}

func bindPrivateTensors(api frontend.API, specs []privateTensorSpec, lanes, roots, blinds []frontend.Variable) error {
	hash, err := circuitPoseidon.NewPoseidon2(api)
	if err != nil {
		return err
	}
	check := rangecheck.New(api)
	index := 0
	for _, spec := range specs {
		data := lanes[:spec.Lanes]
		lanes = lanes[spec.Lanes:]
		offset := int64(1) << spec.Bits
		width := 252 / (spec.Bits + 1)
		coefficients := make([]*big.Int, width)
		for j := range coefficients {
			coefficients[j] = new(big.Int).Lsh(big.NewInt(1), uint(j*(spec.Bits+1)))
		}
		for begin := 0; begin < len(data); begin += privateChunk {
			chunk := data[begin:min(begin+privateChunk, len(data))]
			h := hash.Compress(privateTag(len(chunk), spec.Bits), blinds[index])
			for first := 0; first < len(chunk); first += width {
				var packed frontend.Variable = 0
				for j, value := range chunk[first:min(first+width, len(chunk))] {
					digit := api.Add(value, offset)
					check.Check(digit, spec.Bits+1)
					api.AssertIsDifferent(digit, 0)
					packed = api.Add(packed, api.Mul(digit, coefficients[j]))
				}
				h = hash.Compress(h, packed)
			}
			api.AssertIsEqual(h, roots[index])
			index++
		}
	}
	return nil
}

func readPrivateSpecs(name string, target any) error {
	info, err := os.Stat(jobFile(name))
	if err != nil || info.Size() < 2 || info.Size() > 512 {
		return fmt.Errorf("invalid private job metadata %s", name)
	}
	data, err := file(name, int(info.Size()))
	if err != nil {
		return err
	}
	return json.Unmarshal(data, target)
}

func bindPrivateFile() error {
	var spec privateTensorSpec
	if err := readPrivateSpecs("binding.json", &spec); err != nil {
		return err
	}
	if !spec.valid() {
		return errors.New("invalid private tensor shape")
	}
	lanes, err := loadLayerLanes("tensor.bin", spec.Lanes, 1<<spec.Bits)
	if err != nil {
		return err
	}
	roots, blinds := make(polynomial.MultiLin, spec.chunks()), make(polynomial.MultiLin, spec.chunks())
	for i := range roots {
		if _, err := blinds[i].SetRandom(); err != nil {
			return err
		}
		start := i * privateChunk
		roots[i] = privateNativeDigest(lanes[start:min(start+privateChunk, len(lanes))], spec.Bits, blinds[i])
	}
	var data bytes.Buffer
	writeFields(&data, roots)
	writeFields(&data, blinds)
	if err := os.WriteFile(jobFile("binding.bin"), data.Bytes(), 0600); err != nil {
		return err
	}
	return reportCompact("private_bind", map[string]any{"lanes": len(lanes), "roots": len(roots)})
}

func privateScalars(name string, count int) (polynomial.MultiLin, error) {
	data, err := file(name, count*fr.Bytes)
	if err != nil {
		return nil, err
	}
	return readFields(bytes.NewReader(data), count)
}

func setPrivateFields(dst []frontend.Variable, src polynomial.MultiLin) {
	for i, lane := range src {
		dst[i] = lane
	}
}

func loadPrivateWitness(specs []privateTensorSpec, name string, out []frontend.Variable) error {
	data, err := file(name, len(out)*8)
	if err != nil {
		return err
	}
	for _, spec := range specs {
		bound := int64(1) << spec.Bits
		for i := range spec.Lanes {
			lane := int64(binary.LittleEndian.Uint64(data[i*8:]))
			if lane <= -bound || lane >= bound {
				return fmt.Errorf("%s contains a lane outside its signed policy", name)
			}
			out[i] = lane
		}
		data, out = data[spec.Lanes*8:], out[spec.Lanes:]
	}
	return nil
}
