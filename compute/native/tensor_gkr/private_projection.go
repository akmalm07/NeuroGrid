package main

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"fmt"
	"math/bits"
	"os"
	"time"

	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr/polynomial"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/std/rangecheck"
)

const privateProofBytes = 196 // one gnark commitment from the shared lookup batch

type privateProjection struct {
	K, N, InputLanes, InputBits int
	Lookup                      bool
}

func (s privateProjection) specs() []privateTensorSpec {
	return []privateTensorSpec{{s.InputLanes, s.InputBits}, {s.N, wideLaneBits}, {s.N, wideGateBits}}
}

func (s privateProjection) valid() bool {
	return s.K >= 4 && s.K <= 16384 && bits.OnesCount(uint(s.K)) == 1 &&
		s.N >= 2 && s.N <= 4096 && bits.OnesCount(uint(s.N)) == 1 &&
		(s.InputLanes == s.K || s.InputLanes == 12800 && s.K == 16384) &&
		(s.InputBits == wideLaneBits || s.InputBits == wideGateBits)
}

type privateProjectionCircuit struct {
	Roots, Point, WeightFold []frontend.Variable `gnark:",public"`
	Blinds, Lanes            []frontend.Variable
	projection               privateProjection
}

func (s privateProjection) circuit(publicOnly bool) *privateProjectionCircuit {
	c := &privateProjectionCircuit{
		Roots:      make([]frontend.Variable, privateChunks(s.specs())),
		Point:      make([]frontend.Variable, bits.Len(uint(s.N))-1),
		WeightFold: make([]frontend.Variable, s.K),
		projection: s,
	}
	if !publicOnly {
		c.Blinds = make([]frontend.Variable, len(c.Roots))
		c.Lanes = make([]frontend.Variable, s.InputLanes+2*s.N)
	}
	return c
}

func (c *privateProjectionCircuit) Define(api frontend.API) error {
	s := c.projection
	if err := bindPrivateTensors(api, s.specs(), c.Lanes, c.Roots, c.Blinds); err != nil {
		return err
	}
	input := c.Lanes[:s.InputLanes]
	rounded := c.Lanes[s.InputLanes : s.InputLanes+s.N]
	raw := append([]frontend.Variable(nil), c.Lanes[s.InputLanes+s.N:]...)
	if s.Lookup {
		proveProjectionRounding(api, raw, rounded)
	} else {
		for i := range raw {
			api.AssertIsEqual(rounded[i], roundedShift(api, raw[i], 52, 18))
		}
	}
	var dot frontend.Variable = 0
	for i, value := range input {
		dot = api.Add(dot, api.Mul(value, c.WeightFold[i]))
	}
	for _, r := range c.Point {
		half := len(raw) / 2
		for i := range half {
			raw[i] = api.Add(raw[i], api.Mul(r, api.Sub(raw[i+half], raw[i])))
		}
		raw = raw[:half]
	}
	api.AssertIsEqual(dot, raw[0])
	return nil
}

func proveProjectionRounding(api frontend.API, raw, rounded []frontend.Variable) {
	check := rangecheck.New(api)
	for i, accumulator := range raw {
		magnitude, negative := signedMagnitude(api, accumulator)
		q := api.Select(negative, api.Neg(rounded[i]), rounded[i])
		remainder := projectionRemainder(api, magnitude, q)
		check.Check(magnitude, 52)
		check.Check(q, 35)
		check.Check(remainder, 18)
	}
}

func projectionRemainder(api frontend.API, magnitude, quotient frontend.Variable) frontend.Variable {
	return api.Sub(api.Add(magnitude, q18Scale/2), api.Mul(quotient, q18Scale))
}

func privateProjectionPoint(scopeHash, weightID [32]byte, roots polynomial.MultiLin, n int, lookup bool) []fr.Element {
	var statement bytes.Buffer
	statement.WriteString("neurogrid/private-projection-q18-v1\x00")
	statement.Write(scopeHash[:])
	statement.Write(weightID[:])
	if lookup {
		statement.WriteByte(1)
	} else {
		statement.WriteByte(0)
	}
	writeFields(&statement, roots)
	return reductionPoint(sha256.Sum256(statement.Bytes()), n)
}

func runPrivateProjection(operation string) error {
	start := time.Now()
	var spec privateProjection
	if err := readPrivateSpecs("private-projection.json", &spec); err != nil {
		return err
	}
	if !spec.valid() {
		return errors.New("invalid private projection shape")
	}
	verifying := operation == "private-projection-verify"
	c := spec.circuit(verifying)
	if operation == "private-projection-key" {
		return setupGroth16(c, "private_projection_key")
	}
	s, statement, err := compactScope()
	if err != nil {
		return err
	}
	if s.K != spec.K || s.N != spec.N {
		return errors.New("private projection scope mismatch")
	}
	weights, weightID, err := knownModel(s)
	if err != nil {
		return err
	}
	roots, err := privateScalars("roots.bin", len(c.Roots))
	if err != nil {
		return err
	}
	coords := privateProjectionPoint(statement, weightID, roots, spec.N, spec.Lookup)
	setPrivateFields(c.Point, coords)
	setPrivateFields(c.Roots, roots)
	if verifying {
		data, err := file("projection.proof", spec.K*fr.Bytes+privateProofBytes)
		if err != nil {
			return err
		}
		folded, err := readFields(bytes.NewReader(data[:spec.K*fr.Bytes]), spec.K)
		if err != nil {
			return err
		}
		if err := authenticateFold(weights, coords, folded); err != nil {
			return err
		}
		setPrivateFields(c.WeightFold, folded)
		if err := verifyGroth16(data[spec.K*fr.Bytes:], c, 1); err != nil {
			return fmt.Errorf("private projection proof rejected: %w", err)
		}
		return reportCompact(operation, map[string]any{"seconds": time.Since(start).Seconds(), "proof_bytes": len(data)})
	}
	right, err := verifiedWeights(s)
	if err != nil {
		return err
	}
	blinds, err := privateScalars("blinds.bin", len(c.Blinds))
	if err != nil {
		return err
	}
	setPrivateFields(c.Blinds, blinds)
	if err := loadPrivateWitness(spec.specs(), "projection.in", c.Lanes); err != nil {
		return err
	}
	beforeFold := time.Now()
	folded := foldProjectionWeights(spec.K, spec.N, right, coords)
	foldSeconds := time.Since(beforeFold).Seconds()
	setPrivateFields(c.WeightFold, folded)
	bridge, loading, proving, err := proveGroth16(c)
	if err != nil {
		return err
	}
	var data bytes.Buffer
	writeFields(&data, folded)
	data.Write(bridge)
	if err := os.WriteFile(jobFile("projection.proof"), data.Bytes(), 0600); err != nil {
		return err
	}
	return reportCompact(operation, map[string]any{"seconds": time.Since(start).Seconds(),
		"fold_seconds": foldSeconds, "key_load_seconds": loading, "prove_seconds": proving, "proof_bytes": data.Len()})
}
