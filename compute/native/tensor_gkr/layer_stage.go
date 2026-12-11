package main

import (
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"math/big"
	"math/bits"
	"os"
	"time"

	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
)

func readLayerStage() (layerStage, fr.Element, error) {
	var stage layerStage
	var context fr.Element
	info, err := os.Stat(jobFile("stage.json"))
	if err != nil || info.Size() < 2 || info.Size() > 512 {
		return stage, context, errors.New("invalid layer stage metadata")
	}
	data, err := file("stage.json", int(info.Size()))
	if err != nil {
		return stage, context, err
	}
	if err = json.Unmarshal(data, &stage); err != nil {
		return stage, context, err
	}
	in, _, _ := stage.dimensions()
	if in == nil || stage.Position < 0 || stage.Position >= 32 ||
		(stage.kind() != "attention" && stage.Position != 0) {
		return stage, context, errors.New("invalid layer stage kind or position")
	}
	encoded, err := hex.DecodeString(stage.Context)
	if err != nil || len(encoded) != 32 {
		return stage, context, errors.New("invalid layer stage context")
	}
	context.SetBytes(encoded)
	return stage, context, nil
}

func loadLayerLanes(name string, count int, bound int64) ([]int64, error) {
	data, err := file(name, count*8)
	if err != nil {
		return nil, err
	}
	values := make([]int64, count)
	for i := range values {
		lane := int64(binary.LittleEndian.Uint64(data[i*8:]))
		if lane <= -bound || lane >= bound {
			return nil, fmt.Errorf("%s has a lane outside the signed Q18 policy", name)
		}
		values[i] = lane
	}
	return values, nil
}

func saveLayerOutput(values []int64, bound int64) error {
	data := make([]byte, len(values)*8)
	for i, lane := range values {
		if lane <= -bound || lane >= bound {
			return fmt.Errorf("evaluated lane %d has signed Q18 value %d outside magnitude bound %d", i, lane, bound)
		}
		binary.LittleEndian.PutUint64(data[i*8:], uint64(lane))
	}
	return os.WriteFile(jobFile("stage.out"), data, 0600)
}

func runLayerStage(operation string) error {
	start := time.Now()
	stage, context, err := readLayerStage()
	if err != nil {
		return err
	}
	c := stage.circuit()
	if operation == "layer-key" {
		return setupGroth16(c, "layer_key")
	}
	bound := int64(1 << stage.bits())
	in, err := loadLayerLanes("stage.in", len(c.Input), bound)
	if err != nil {
		return err
	}
	if operation == "layer-evaluate" {
		if stage.kind() == "attention" {
			inputSizes, _, _ := stage.dimensions()
			parts := splitLanes(in, inputSizes)
			for tensor, name := range []string{"query", "key"} {
				for i, lane := range rotate(parts[tensor], parts[5], parts[6]) {
					if lane < -bound || lane >= bound {
						return fmt.Errorf("rotated %s lane %d has Q18 value %d outside magnitude bound %d",
							name, i, lane, bound)
					}
				}
			}
		}
		if err = saveLayerOutput(stage.evaluate(in), stage.outputBound()); err != nil {
			return err
		}
		return reportCompact("layer_evaluate", map[string]any{"seconds": time.Since(start).Seconds(), "kind": stage.Kind})
	}
	out, err := loadLayerLanes("stage.out", len(c.Output), stage.outputBound())
	if err != nil {
		return err
	}
	c.Context = context
	c.ContextSquare = new(fr.Element).Square(&context)
	for i, lane := range in {
		c.Input[i] = lane
	}
	for i, lane := range out {
		c.Output[i] = lane
	}
	if operation == "layer-verify" {
		_, _, commitments := stage.dimensions()
		data, err := file("stage.proof", 164+32*commitments)
		if err != nil {
			return err
		}
		if err = verifyGroth16(data, c, commitments); err != nil {
			return fmt.Errorf("layer %s proof rejected: %w", stage.Kind, err)
		}
		return reportCompact("layer_verify", map[string]any{"seconds": time.Since(start).Seconds(),
			"kind": stage.Kind, "proof_bytes": len(data)})
	}
	proof, keyLoad, proving, err := proveGroth16(c)
	if err != nil {
		return err
	}
	if err := os.WriteFile(jobFile("stage.proof"), proof, 0600); err != nil {
		return err
	}
	return reportCompact("layer_prove", map[string]any{"seconds": time.Since(start).Seconds(),
		"kind": stage.Kind, "key_load_seconds": keyLoad, "prove_seconds": proving, "proof_bytes": len(proof)})
}

func nearestDivide(n, d int64) int64 {
	if n < 0 {
		return -nearestDivide(-n, d)
	}
	return (n + d/2) / d
}

func integerRoot(x int64, laneWidth int) int64 {
	lo, hi := int64(0), int64(1<<(laneWidth+1))
	for hi-lo > 1 {
		middle := (hi + lo) / 2
		if middle*middle <= x {
			lo = middle
		} else {
			hi = middle
		}
	}
	return lo
}

func rmsRoot(values []int64, laneWidth int) int64 {
	if laneWidth > laneBits {
		var squares, term big.Int
		for _, x := range values {
			term.SetInt64(x).Mul(&term, &term)
			squares.Add(&squares, &term)
		}
		squares.Rsh(&squares, 12).Add(&squares, term.SetInt64(rmsEpsilon))
		return squares.Sqrt(&squares).Int64()
	}
	var lo, hi uint64
	for _, x := range values {
		sum, carry := bits.Add64(lo, uint64(x*x), 0)
		lo, hi = sum, hi+carry
	}
	return integerRoot(int64(hi<<(64-12)|lo>>12)+rmsEpsilon, laneWidth)
}

// signedAccumulator stores an exact signed 128-bit sum of products. The
// largest admitted attention sum is below 2^78, and scaled quotients fit int64.
type signedAccumulator struct{ hi, lo uint64 }

func (s *signedAccumulator) addProduct(a, b int64) {
	negative := (a < 0) != (b < 0)
	if a < 0 {
		a = -a
	}
	if b < 0 {
		b = -b
	}
	hi, lo := bits.Mul64(uint64(a), uint64(b))
	if negative {
		hi, lo = negate128(hi, lo)
	}
	var carry uint64
	s.lo, carry = bits.Add64(s.lo, lo, 0)
	s.hi += hi + carry
}

func negate128(hi, lo uint64) (uint64, uint64) {
	lo, carry := bits.Add64(^lo, 1, 0)
	return ^hi + carry, lo
}

func (s signedAccumulator) roundedDivide(divisor int64) int64 {
	negative := s.hi>>63 != 0
	if negative {
		s.hi, s.lo = negate128(s.hi, s.lo)
	}
	lo, carry := bits.Add64(s.lo, uint64(divisor/2), 0)
	value, _ := bits.Div64(s.hi+carry, lo, uint64(divisor))
	if negative {
		return -int64(value)
	}
	return int64(value)
}

func roundedProduct(a, b, divisor int64) int64 {
	var product signedAccumulator
	product.addProduct(a, b)
	return product.roundedDivide(divisor)
}

func (s layerStage) evaluate(values []int64) []int64 {
	input, output, _ := s.dimensions()
	result := make([]int64, laneCount(output))
	in, out := splitLanes(values, input), splitLanes(result, output)
	switch s.kind() {
	case "norm", "norm-lookup":
		root := rmsRoot(in[0], s.bits())
		for i, x := range in[0] {
			out[0][i] = roundedProduct(x, in[1][i], root)
		}
	case "attention":
		evaluateAttention(s.Position, in, out)
	case "silu", "silu-2048":
		for i, gate := range in[0] {
			if gate < 0 {
				exp := exponential(-gate)
				out[0][i] = roundedProduct(nearestDivide(gate*exp, expScale+exp), in[1][i], q18Scale)
			} else {
				exp := exponential(gate)
				out[0][i] = roundedProduct(nearestDivide(gate*expScale, expScale+exp), in[1][i], q18Scale)
			}
		}
	case "residual":
		for i, x := range in[0] {
			out[0][i] = x + in[1][i]
		}
	}
	return result
}

func rotate(x, cos, sin []int64) []int64 {
	result := make([]int64, len(x))
	for i, value := range x {
		j := i % headWidth
		paired := x[i-j+(j+headWidth/2)%headWidth]
		if j < headWidth/2 {
			paired = -paired
		}
		var sum signedAccumulator
		sum.addProduct(value, cos[j])
		sum.addProduct(paired, sin[j])
		result[i] = sum.roundedDivide(q18Scale)
	}
	return result
}

func scaledAttentionDot(q, k []int64) int64 {
	var dot signedAccumulator
	for i, value := range q {
		dot.addProduct(value, k[i])
	}
	return dot.roundedDivide(128 * q18Scale)
}

func evaluateAttention(position int, in, out [][]int64) {
	tokens := position + 1
	q, k := rotate(in[0], in[5], in[6]), rotate(in[1], in[5], in[6])
	for h := range kvHeads {
		old, next := h*position*headWidth, h*tokens*headWidth
		end := next + position*headWidth
		copy(out[1][next:end], in[3][old:old+position*headWidth])
		copy(out[2][next:end], in[4][old:old+position*headWidth])
		copy(out[1][end:end+headWidth], k[h*headWidth:(h+1)*headWidth])
		copy(out[2][end:end+headWidth], in[2][h*headWidth:(h+1)*headWidth])
	}
	for h := range graniteWidth / headWidth {
		head := h / (graniteWidth / kvWidth)
		logits := make([]int64, tokens)
		for t := range tokens {
			key := (head*tokens + t) * headWidth
			logits[t] = scaledAttentionDot(q[h*headWidth:(h+1)*headWidth], out[1][key:key+headWidth])
		}
		maximum := logits[0]
		for _, logit := range logits[1:] {
			maximum = max(maximum, logit)
		}
		var sum int64
		for t, logit := range logits {
			logits[t] = exponential(maximum - logit)
			sum += logits[t]
		}
		for i := range headWidth {
			var weighted signedAccumulator
			for t, weight := range logits {
				weighted.addProduct(weight, out[2][(head*tokens+t)*headWidth+i])
			}
			out[0][h*headWidth+i] = weighted.roundedDivide(sum)
		}
	}
}
