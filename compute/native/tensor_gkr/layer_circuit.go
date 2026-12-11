package main

import (
	"errors"
	"math/big"
	"math/bits"
	"strings"

	"github.com/consensys/gnark/constraint/solver"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/std/lookup/logderivlookup"
	"github.com/consensys/gnark/std/math/cmp"
	"github.com/consensys/gnark/std/rangecheck"
)

const (
	graniteWidth = 4096
	headWidth    = 128
	kvHeads      = 8
	kvWidth      = kvHeads * headWidth
	siluTile     = 512
	laneBits     = 27
	laneBound    = 1 << laneBits
	wideLaneBits = 35
	wideGateBits = 52
	expScale     = 1 << 26
	expStepBits  = 10 // Q18 coordinates on a 1/256 grid.
	expEnd       = 16 * 256
	rmsEpsilon   = 687195 // nearest Q36 encoding of 1e-5.
)

type layerStage struct {
	Kind, Context string
	Position      int
}

func (s layerStage) kind() string { return strings.TrimPrefix(s.Kind, "wide-") }

func (s layerStage) bits() int {
	if strings.HasPrefix(s.Kind, "wide-") {
		return wideLaneBits
	}
	return laneBits
}

func (s layerStage) outputBound() int64 {
	if s.bits() == wideLaneBits && strings.HasPrefix(s.kind(), "silu") {
		return 1 << wideGateBits
	}
	return 1 << s.bits()
}

func (s layerStage) dimensions() (input, output []int, commitments int) {
	switch s.kind() {
	case "norm":
		return []int{graniteWidth, graniteWidth}, []int{graniteWidth}, 0
	case "norm-lookup":
		return []int{graniteWidth, graniteWidth}, []int{graniteWidth}, 1
	case "attention":
		return []int{graniteWidth, kvWidth, kvWidth, kvWidth * s.Position, kvWidth * s.Position, headWidth, headWidth},
			[]int{graniteWidth, kvWidth * (s.Position + 1), kvWidth * (s.Position + 1)}, 1
	case "silu":
		return []int{siluTile, siluTile}, []int{siluTile}, 1
	case "silu-2048":
		return []int{4 * siluTile, 4 * siluTile}, []int{4 * siluTile}, 1
	case "residual":
		return []int{graniteWidth, graniteWidth}, []int{graniteWidth}, 0
	default:
		return nil, nil, 0
	}
}

func splitLanes[T any](data []T, sizes []int) [][]T {
	parts := make([][]T, len(sizes))
	for i, n := range sizes {
		parts[i], data = data[:n], data[n:]
	}
	return parts
}

type layerCircuit struct {
	Context       frontend.Variable   `gnark:",public"`
	Input, Output []frontend.Variable `gnark:",public"`
	ContextSquare frontend.Variable
	stage         layerStage
}

func (s layerStage) circuit() *layerCircuit {
	input, output, _ := s.dimensions()
	return &layerCircuit{Input: make([]frontend.Variable, laneCount(input)),
		Output: make([]frontend.Variable, laneCount(output)), stage: s}
}

func laneCount(sizes []int) int {
	n := 0
	for _, size := range sizes {
		n += size
	}
	return n
}

func (c *layerCircuit) Define(api frontend.API) error {
	api.AssertIsEqual(api.Mul(c.Context, c.Context), c.ContextSquare)
	// Public values are decoded as bounded signed integers by layer-verify.
	return c.stage.defineRelation(api, c.Input, c.Output)
}

func (s layerStage) defineRelation(api frontend.API, inputLanes, outputLanes []frontend.Variable) error {
	input, output, _ := s.dimensions()
	in, out := splitLanes(inputLanes, input), splitLanes(outputLanes, output)
	laneWidth := s.bits()
	switch s.kind() {
	case "norm":
		proveNorm(api, in[0], in[1], out[0], laneWidth)
	case "norm-lookup":
		proveNormLookup(api, in[0], in[1], out[0], laneWidth)
	case "attention":
		proveAttention(api, s.Position, in, out, laneWidth)
	case "silu", "silu-2048":
		table := expLookup(api)
		for i, g := range in[0] {
			magnitude, negative := signedMagnitude(api, g)
			api.ToBinary(magnitude, laneWidth)
			exp := circuitExp(api, table, magnitude, laneWidth)
			sigmoidNumerator := api.Select(negative, exp, expScale)
			divisor := newDivisor(api, api.Add(expScale, exp), 28)
			value := roundedDivide(api, api.Mul(g, sigmoidNumerator), divisor, laneWidth+27, laneWidth)
			api.AssertIsEqual(out[0][i], roundedShift(api, api.Mul(value, in[1][i]), 2*laneWidth, 18))
		}
	case "residual":
		for i, x := range in[0] {
			api.AssertIsEqual(out[0][i], api.Add(x, in[1][i]))
		}
	}
	return nil
}

func init() {
	solver.RegisterHint(signedMagnitudeHint, divideHint, sqrtHint)
}

func signedMagnitudeHint(field *big.Int, in, out []*big.Int) error {
	out[0].Set(in[0])
	if new(big.Int).Lsh(in[0], 1).Cmp(field) > 0 {
		out[0].Sub(field, in[0])
		out[1].SetUint64(1)
	} else {
		out[1].SetUint64(0)
	}
	return nil
}

func divideHint(_ *big.Int, in, out []*big.Int) error {
	if in[1].Sign() == 0 {
		return errors.New("zero denominator in layer circuit")
	}
	out[0].QuoRem(in[0], in[1], out[1])
	return nil
}

func sqrtHint(_ *big.Int, in, out []*big.Int) error {
	out[0].Sqrt(in[0])
	return nil
}

func hint(api frontend.API, calculate solver.Hint, count int, values ...frontend.Variable) []frontend.Variable {
	result, err := api.Compiler().NewHint(calculate, count, values...)
	if err != nil {
		panic(err)
	}
	return result
}

func signedMagnitude(api frontend.API, value frontend.Variable) (frontend.Variable, frontend.Variable) {
	parts := hint(api, signedMagnitudeHint, 2, value)
	api.AssertIsBoolean(parts[1])
	api.AssertIsEqual(value, api.Select(parts[1], api.Neg(parts[0]), parts[0]))
	return parts[0], parts[1]
}

func roundedShift(api frontend.API, value frontend.Variable, width, shift int) frontend.Variable {
	magnitude, negative := signedMagnitude(api, value)
	digits := api.ToBinary(magnitude, width)
	rounded := api.Add(api.FromBinary(digits[shift:]...), digits[shift-1])
	return api.Select(negative, api.Neg(rounded), rounded)
}

func unsignedDivide(api frontend.API, value, denominator frontend.Variable, qBits, dBits int) frontend.Variable {
	result := hint(api, divideHint, 2, value, denominator)
	q, rem := result[0], result[1]
	api.ToBinary(q, qBits)
	api.ToBinary(rem, dBits)
	api.ToBinary(api.Sub(denominator, 1, rem), dBits)
	api.AssertIsEqual(value, api.Add(api.Mul(q, denominator), rem))
	return q
}

type roundingDivisor struct {
	value, half frontend.Variable
	bits        int
}

func newDivisor(api frontend.API, value frontend.Variable, width int) roundingDivisor {
	digits := api.ToBinary(value, width)
	return roundingDivisor{value, api.FromBinary(digits[1:]...), width}
}

func roundedDivide(api frontend.API, value frontend.Variable, divisor roundingDivisor, width, quotientWidth int) frontend.Variable {
	magnitude, negative := signedMagnitude(api, value)
	api.ToBinary(magnitude, width)
	q := unsignedDivide(api, api.Add(magnitude, divisor.half), divisor.value, quotientWidth, divisor.bits)
	return api.Select(negative, api.Neg(q), q)
}

func normDivisor(api frontend.API, x []frontend.Variable, laneWidth int) roundingDivisor {
	var squares frontend.Variable = 0
	for _, value := range x {
		squares = api.Add(squares, api.Mul(value, value))
	}
	mean := unsignedDivide(api, squares, graniteWidth, 2*laneWidth, 12)
	radicand := api.Add(mean, rmsEpsilon)
	root := hint(api, sqrtHint, 1, radicand)[0]
	squared := api.Mul(root, root)
	api.ToBinary(api.Sub(radicand, squared), laneWidth+2)
	api.ToBinary(api.Sub(api.Add(squared, api.Mul(2, root)), radicand), laneWidth+2)
	return newDivisor(api, root, laneWidth+1)
}

func proveNorm(api frontend.API, x, weights, out []frontend.Variable, laneWidth int) {
	divisor := normDivisor(api, x, laneWidth)
	for i, value := range x {
		api.AssertIsEqual(out[i], roundedDivide(api, api.Mul(value, weights[i]), divisor, 2*laneWidth, laneWidth))
	}
}

func proveNormLookup(api frontend.API, x, weights, out []frontend.Variable, laneWidth int) {
	divisor := normDivisor(api, x, laneWidth)
	check := rangecheck.New(api)
	for i, value := range x {
		magnitude, negative := signedMagnitude(api, api.Mul(value, weights[i]))
		q := api.Select(negative, api.Neg(out[i]), out[i])
		remainder := api.Sub(api.Add(magnitude, divisor.half), api.Mul(q, divisor.value))
		// With bounded magnitude, quotient and remainder, this equality cannot
		// wrap in BN254. The two remainder checks say 0 <= r < divisor.
		check.Check(magnitude, 2*laneWidth)
		check.Check(q, laneWidth)
		check.Check(remainder, divisor.bits)
		check.Check(api.Sub(divisor.value, 1, remainder), divisor.bits)
	}
}

// Generate a fixed Q26 table with a Q48 recurrence. The final point also
// serves as the clipped tail, so a lookup never needs an out-of-range index.
func makeExpTable() []int64 {
	const ratio = 280377609773054 // nearest Q48 encoding of exp(-1/256).
	values := make([]int64, expEnd+2)
	point := uint64(1 << 48)
	for i := 0; i < expEnd; i++ {
		values[i] = int64((point + 1<<21) >> 22)
		hi, lo := bits.Mul64(point, ratio)
		lo, carry := bits.Add64(lo, 1<<47, 0)
		point = (hi+carry)<<16 | lo>>48
	}
	return values
}

var expTable = makeExpTable()

func expLookup(api frontend.API) logderivlookup.Table {
	table := logderivlookup.New(api)
	for _, value := range expTable {
		table.Insert(value)
	}
	return table
}

func exponential(value int64) int64 {
	if value >= expEnd<<expStepBits {
		return 0
	}
	index, fraction := value>>expStepBits, value&((1<<expStepBits)-1)
	return (expTable[index]*((1<<expStepBits)-fraction) + expTable[index+1]*fraction + 1<<(expStepBits-1)) >> expStepBits
}

func circuitExp(api frontend.API, table logderivlookup.Table, x frontend.Variable, width int) frontend.Variable {
	comparator := cmp.NewBoundedComparator(api, big.NewInt(1<<width), false)
	limit := expEnd << expStepBits
	clipped := api.Select(comparator.IsLess(x, limit), x, limit)
	digits := api.ToBinary(clipped, 23)
	index := api.FromBinary(digits[expStepBits:]...)
	fraction := api.FromBinary(digits[:expStepBits]...)
	values := table.Lookup(index, api.Add(index, 1))
	weighted := api.Add(api.Mul(values[0], 1<<expStepBits),
		api.Mul(api.Sub(values[1], values[0]), fraction), 1<<(expStepBits-1))
	return unsignedDivide(api, weighted, 1<<expStepBits, 27, expStepBits)
}

func rotaryCircuit(api frontend.API, x, cos, sin []frontend.Variable, laneWidth int) []frontend.Variable {
	result := make([]frontend.Variable, len(x))
	for i, value := range x {
		j := i % headWidth
		paired := x[i-j+(j+headWidth/2)%headWidth]
		if j < headWidth/2 {
			paired = api.Neg(paired)
		}
		product := api.Add(api.Mul(value, cos[j]), api.Mul(paired, sin[j]))
		result[i] = roundedShift(api, product, 2*laneWidth+1, 18)
		// Used as an input to bounded dot products below.
		api.ToBinary(api.Add(result[i], 1<<laneWidth), laneWidth+1)
	}
	return result
}

func proveAttention(api frontend.API, position int, in, out [][]frontend.Variable, laneWidth int) {
	tokens := position + 1
	q := rotaryCircuit(api, in[0], in[5], in[6], laneWidth)
	k := rotaryCircuit(api, in[1], in[5], in[6], laneWidth)
	for h := range kvHeads {
		for t := range position {
			for i := range headWidth {
				old, next := (h*position+t)*headWidth+i, (h*tokens+t)*headWidth+i
				api.AssertIsEqual(out[1][next], in[3][old])
				api.AssertIsEqual(out[2][next], in[4][old])
			}
		}
		for i := range headWidth {
			kv, next := h*headWidth+i, (h*tokens+position)*headWidth+i
			api.AssertIsEqual(out[1][next], k[kv])
			api.AssertIsEqual(out[2][next], in[2][kv])
		}
	}

	table := expLookup(api)
	logitDifferenceBits := 2*laneWidth + 7 - 25 + 2
	comparator := cmp.NewBoundedComparator(api, big.NewInt(1<<logitDifferenceBits), false)
	for h := range graniteWidth / headWidth {
		head := h / (graniteWidth / kvWidth)
		logits := make([]frontend.Variable, tokens)
		for t := range tokens {
			var dot frontend.Variable = 0
			for i := range headWidth {
				dot = api.Add(dot, api.Mul(q[h*headWidth+i], out[1][(head*tokens+t)*headWidth+i]))
			}
			logits[t] = roundedShift(api, dot, 2*laneWidth+8, 25) // Q36, divided by 128 and rebased to Q18.
		}
		maximum := logits[0]
		for _, logit := range logits[1:] {
			maximum = api.Select(comparator.IsLess(maximum, logit), logit, maximum)
		}
		exps := make([]frontend.Variable, tokens)
		var sum frontend.Variable = 0
		for t, logit := range logits {
			exps[t] = circuitExp(api, table, api.Sub(maximum, logit), logitDifferenceBits)
			sum = api.Add(sum, exps[t])
		}
		divisor := newDivisor(api, sum, 32)
		for i := range headWidth {
			var weighted frontend.Variable = 0
			for t, weight := range exps {
				weighted = api.Add(weighted, api.Mul(weight, out[2][(head*tokens+t)*headWidth+i]))
			}
			api.AssertIsEqual(out[0][h*headWidth+i], roundedDivide(api, weighted, divisor, laneWidth+31, laneWidth))
		}
	}
}
