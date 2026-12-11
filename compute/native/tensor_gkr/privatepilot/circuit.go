package privatepilot

import (
	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	nativePoseidon "github.com/consensys/gnark-crypto/ecc/bn254/fr/poseidon2"
	"github.com/consensys/gnark/frontend"
	circuitPoseidon "github.com/consensys/gnark/std/permutation/poseidon2"
)

const (
	promptDomain = 0x4e475001
	cacheDomain  = 0x4e475002
	laneBits     = 5
)

type wholeCircuit struct {
	Nonce, Prompt, First, Second frontend.Variable `gnark:",public"`
	Token, Blind                 frontend.Variable
}

type firstCircuit struct {
	Nonce, Prompt, First, Boundary frontend.Variable `gnark:",public"`
	Token, Blind, CacheBlind       frontend.Variable
}

type secondCircuit struct {
	Nonce, First, Second, Boundary frontend.Variable `gnark:",public"`
	CacheBlind                     frontend.Variable
	Cache                          state[frontend.Variable]
}

func (c *wholeCircuit) Define(api frontend.API) error {
	hash, err := circuitPoseidon.NewPoseidon2(api)
	if err != nil {
		return err
	}
	api.ToBinary(c.Token, 2)
	api.AssertIsEqual(c.Prompt, circuitCommit(hash, promptDomain, c.Nonce, c.Blind, c.Token))
	first, past := position(circuitOps{api}, c.Token, nil)
	second, _ := position(circuitOps{api}, first, &past)
	api.AssertIsEqual(c.First, first)
	api.AssertIsEqual(c.Second, second)
	return nil
}

func (c *firstCircuit) Define(api frontend.API) error {
	hash, err := circuitPoseidon.NewPoseidon2(api)
	if err != nil {
		return err
	}
	api.ToBinary(c.Token, 2)
	api.AssertIsEqual(c.Prompt, circuitCommit(hash, promptDomain, c.Nonce, c.Blind, c.Token))
	first, past := position(circuitOps{api}, c.Token, nil)
	api.AssertIsEqual(c.First, first)
	api.AssertIsEqual(c.Boundary, circuitCommit(hash, cacheDomain, c.Nonce, c.CacheBlind, packCircuit(api, past)))
	return nil
}

func (c *secondCircuit) Define(api frontend.API) error {
	hash, err := circuitPoseidon.NewPoseidon2(api)
	if err != nil {
		return err
	}
	api.ToBinary(c.First, 2)
	api.AssertIsEqual(c.Boundary, circuitCommit(hash, cacheDomain, c.Nonce, c.CacheBlind, packCircuit(api, c.Cache)))
	second, _ := position(circuitOps{api}, c.First, &c.Cache)
	api.AssertIsEqual(c.Second, second)
	return nil
}

func circuitCommit(hash *circuitPoseidon.Permutation, domain int, nonce, blind, message frontend.Variable) frontend.Variable {
	return hash.Compress(hash.Compress(hash.Compress(domain, nonce), blind), message)
}

func packCircuit(api frontend.API, data state[frontend.Variable]) frontend.Variable {
	var packed frontend.Variable = 0
	shift := 0
	for _, layer := range data {
		for _, lane := range layer {
			api.ToBinary(lane, laneBits)
			packed = api.Add(packed, api.Mul(lane, uint64(1)<<shift))
			shift += laneBits
		}
	}
	return packed
}

func nativeCommit(domain uint64, nonce, blind fr.Element, message uint64) fr.Element {
	hash := nativePoseidon.NewCompressor(nativePoseidon.NewDefaultPermutation())
	result, encoded := fr.NewElement(domain), fr.NewElement(message)
	hash.CompressField(&result, &result, &nonce)
	hash.CompressField(&result, &result, &blind)
	hash.CompressField(&result, &result, &encoded)
	return result
}

func packCache(data state[int]) uint64 {
	var packed uint64
	shift := 0
	for _, layer := range data {
		for _, lane := range layer {
			packed |= uint64(lane) << shift
			shift += laneBits
		}
	}
	return packed
}
