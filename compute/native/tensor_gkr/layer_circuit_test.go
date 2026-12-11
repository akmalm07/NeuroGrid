package main

import (
	"slices"
	"testing"

	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/frontend/cs/r1cs"
)

func TestGraniteWideSiLUMatchesTiledArithmetic(t *testing.T) {
	stage := layerStage{Kind: "silu-2048"}
	width := 4 * siluTile
	input := make([]int64, 2*width)
	for i := range width {
		input[i] = int64(i-width/2) * 7807
		input[width+i] = int64(i%111-55) * 48203
	}
	output := stage.evaluate(input)
	var tiled []int64
	for start := 0; start < width; start += siluTile {
		tile := append(slices.Clone(input[start:start+siluTile]), input[width+start:width+start+siluTile]...)
		tiled = append(tiled, (layerStage{Kind: "silu"}).evaluate(tile)...)
	}
	if !slices.Equal(tiled, output) {
		t.Fatal("batched SiLU changed the Q18 lane values")
	}
	cs, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, stage.circuit())
	if err != nil {
		t.Fatal(err)
	}
	check := func() error {
		w, err := frontend.NewWitness(layerTestWitness(stage, input, output), ecc.BN254.ScalarField())
		if err != nil {
			return err
		}
		return cs.IsSolved(w)
	}
	if err := check(); err != nil {
		t.Fatal(err)
	}
	output[width-1]++
	if err := check(); err == nil {
		t.Fatal("batched SiLU accepted a modified lane")
	}
}

func layerTestWitness(stage layerStage, input, output []int64) frontend.Circuit {
	witness := stage.circuit()
	witness.Context, witness.ContextSquare = 3, 9
	for i, value := range input {
		witness.Input[i] = value
	}
	for i, value := range output {
		witness.Output[i] = value
	}
	return witness
}

func TestGraniteNormAcceptsWideQ18Activation(t *testing.T) {
	for _, kind := range []string{"norm", "norm-lookup", "wide-norm-lookup"} {
		t.Run(kind, func(t *testing.T) { checkWideNorm(t, kind) })
	}
}

func checkWideNorm(t *testing.T, kind string) {
	stage := layerStage{Kind: kind}
	input := make([]int64, 2*graniteWidth)
	input[0] = q18Scale
	weight, lower := int64(2*q18Scale), int64(64*q18Scale)
	if stage.bits() == wideLaneBits {
		weight, lower = 16*q18Scale, 512*q18Scale
	}
	for i := range graniteWidth {
		input[graniteWidth+i] = weight
	}
	output := stage.evaluate(input)
	if output[0] <= lower || output[0] >= 2*lower {
		t.Fatalf("expected an activation beyond the original bound, got %v", output[0])
	}
	cs, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, stage.circuit())
	if err != nil {
		t.Fatal(err)
	}
	check := func() error {
		w, err := frontend.NewWitness(layerTestWitness(stage, input, output), ecc.BN254.ScalarField())
		if err != nil {
			return err
		}
		return cs.IsSolved(w)
	}
	if err := check(); err != nil {
		t.Fatal(err)
	}
	output[0]++
	if err := check(); err == nil {
		t.Fatal("RMSNorm accepted a different Q18 rounding result")
	}
}

func TestAttentionScoreRoundsAfterSignedWideAccumulation(t *testing.T) {
	q, k := make([]int64, headWidth), make([]int64, headWidth)
	for _, sign := range []int64{-1, 1} {
		for i := range q {
			q[i], k[i] = 1<<33, sign*(1<<33)
		}
		if actual := scaledAttentionDot(q, k); actual != sign*(1<<48) {
			t.Fatalf("wide attention score = %d", actual)
		}
	}
}

func TestGraniteSiLUAdmitsWideGatedOutput(t *testing.T) {
	stage := layerStage{Kind: "wide-silu"}
	input := make([]int64, 2*siluTile)
	input[0], input[siluTile] = 1<<33, 1<<33
	output := stage.evaluate(input)
	if output[0] != 1<<48 || output[0] >= stage.outputBound() {
		t.Fatalf("unexpected gated result %d", output[0])
	}
	cs, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, stage.circuit())
	if err != nil {
		t.Fatal(err)
	}
	witness, err := frontend.NewWitness(layerTestWitness(stage, input, output), fr.Modulus())
	if err != nil {
		t.Fatal(err)
	}
	if err := cs.IsSolved(witness); err != nil {
		t.Fatal(err)
	}
}

func TestGraniteWideResidualAcceptsPreviousOutlier(t *testing.T) {
	stage := layerStage{Kind: "wide-residual"}
	input := make([]int64, 2*graniteWidth)
	input[0], input[graniteWidth] = 1<<33, -(1 << 29)
	out := stage.evaluate(input)
	if out[0] != (1<<33)-(1<<29) {
		t.Fatalf("unexpected residual %d", out[0])
	}
	cs, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, stage.circuit())
	if err != nil {
		t.Fatal(err)
	}
	witness, err := frontend.NewWitness(layerTestWitness(stage, input, out), fr.Modulus())
	if err != nil {
		t.Fatal(err)
	}
	if err := cs.IsSolved(witness); err != nil {
		t.Fatal(err)
	}
}
