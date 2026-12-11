package main

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"time"

	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/frontend"
)

type privateLayerCircuit struct {
	Context       frontend.Variable   `gnark:",public"`
	Roots         []frontend.Variable `gnark:",public"`
	Blinds        []frontend.Variable
	Input, Output []frontend.Variable
	ContextSquare frontend.Variable
	stage         layerStage
}

func (s layerStage) privateSpecs() (in, out []privateTensorSpec) {
	input, output, _ := s.dimensions()
	for _, size := range input {
		in = append(in, privateTensorSpec{size, s.bits()})
	}
	for _, size := range output {
		bits := s.bits()
		if s.outputBound() == 1<<wideGateBits {
			bits = wideGateBits
		}
		out = append(out, privateTensorSpec{size, bits})
	}
	return in, out
}

func (s layerStage) privateCircuit(publicOnly bool) *privateLayerCircuit {
	in, out := s.privateSpecs()
	n := privateChunks(in) + privateChunks(out)
	c := &privateLayerCircuit{Roots: make([]frontend.Variable, n), stage: s}
	if !publicOnly {
		input, output, _ := s.dimensions()
		c.Input, c.Output = make([]frontend.Variable, laneCount(input)), make([]frontend.Variable, laneCount(output))
		c.Blinds = make([]frontend.Variable, n)
	}
	return c
}

func (c *privateLayerCircuit) Define(api frontend.API) error {
	api.AssertIsEqual(api.Mul(c.Context, c.Context), c.ContextSquare)
	in, out := c.stage.privateSpecs()
	n := privateChunks(in)
	if err := bindPrivateTensors(api, in, c.Input, c.Roots[:n], c.Blinds[:n]); err != nil {
		return err
	}
	if err := bindPrivateTensors(api, out, c.Output, c.Roots[n:], c.Blinds[n:]); err != nil {
		return err
	}
	return c.stage.defineRelation(api, c.Input, c.Output)
}

func runPrivateStage(operation string) error {
	start := time.Now()
	stage, context, err := readLayerStage()
	if err != nil {
		return err
	}
	if !strings.HasPrefix(stage.Kind, "wide-") {
		return errors.New("private block requires the wide Granite lane policy")
	}
	verifying := operation == "private-stage-verify"
	c := stage.privateCircuit(verifying)
	if operation == "private-stage-key" {
		return setupGroth16(c, "private_stage_key")
	}
	c.Context = context
	roots, err := privateScalars("roots.bin", len(c.Roots))
	if err != nil {
		return err
	}
	setPrivateFields(c.Roots, roots)
	if verifying {
		data, err := file("stage.proof", 196)
		if err != nil {
			return err
		}
		if err := verifyGroth16(data, c, 1); err != nil {
			return fmt.Errorf("private %s proof rejected: %w", stage.Kind, err)
		}
		return reportCompact(operation, map[string]any{"seconds": time.Since(start).Seconds(), "proof_bytes": len(data)})
	}
	blinds, err := privateScalars("blinds.bin", len(c.Blinds))
	if err != nil {
		return err
	}
	setPrivateFields(c.Blinds, blinds)
	c.ContextSquare = new(fr.Element).Square(&context)
	in, out := stage.privateSpecs()
	if err := loadPrivateWitness(in, "stage.in", c.Input); err != nil {
		return err
	}
	if err := loadPrivateWitness(out, "stage.out", c.Output); err != nil {
		return err
	}
	proof, loading, proving, err := proveGroth16(c)
	if err != nil {
		return err
	}
	if err := os.WriteFile(jobFile("stage.proof"), proof, 0600); err != nil {
		return err
	}
	return reportCompact(operation, map[string]any{"seconds": time.Since(start).Seconds(),
		"key_load_seconds": loading, "prove_seconds": proving, "proof_bytes": len(proof)})
}
