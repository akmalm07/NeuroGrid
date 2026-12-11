package main

import (
	"testing"

	"github.com/consensys/gnark-crypto/ecc/bn254/fr"
	"github.com/consensys/gnark/constraint"
	"github.com/consensys/gnark/frontend"
	"github.com/consensys/gnark/frontend/cs/r1cs"
)

type projectionEquationCircuit struct{ Magnitude, Quotient, Remainder frontend.Variable }

func (c *projectionEquationCircuit) Define(api frontend.API) error {
	api.AssertIsEqual(projectionRemainder(api, c.Magnitude, c.Quotient), c.Remainder)
	return nil
}

func TestGeneratedProjectionEquation(t *testing.T) {
	compiled, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, &projectionEquationCircuit{})
	if err != nil {
		t.Fatal(err)
	}
	cs := compiled.(constraint.R1CS[constraint.U64])
	equations := cs.GetR1Cs()
	if len(equations) != 1 || cs.GetNbInternalVariables() != 0 {
		t.Fatal("rounding equation was not emitted as one affine row")
	}
	coefficients := func(expr constraint.LinearExpression) [4]fr.Element {
		var result [4]fr.Element
		for _, term := range expr {
			value := cs.ToBigInt(cs.GetCoefficient(term.CoeffID()))
			var lane fr.Element
			lane.SetBigInt(value)
			index := term.WireID()
			if index < 0 || index >= len(result) {
				t.Fatal("unexpected wire in emitted row")
			}
			result[index].Add(&result[index], &lane)
		}
		return result
	}
	row := equations[0]
	wantLeft := [4]fr.Element{fr.NewElement(131072), fr.NewElement(1)}
	wantLeft[2].SetInt64(-262144)
	wantRight := [4]fr.Element{fr.NewElement(1)}
	wantOutput := [4]fr.Element{3: fr.NewElement(1)}
	if coefficients(row.L) != wantLeft || coefficients(row.R) != wantRight || coefficients(row.O) != wantOutput {
		t.Fatalf("emitted equation differs from NeuroGrid.GraniteBlock.emittedRoundingEquation: %s; wires: %v %v %v",
			row.String(cs), coefficients(row.L), coefficients(row.R), coefficients(row.O))
	}
}

func TestPrivateGraniteProjectionCircuit(t *testing.T) {
	for _, lookup := range []bool{false, true} {
		name := "binary"
		if lookup {
			name = "lookup"
		}
		t.Run(name, func(t *testing.T) {
			spec := privateProjection{K: 4, N: 4, InputLanes: 4, InputBits: wideLaneBits, Lookup: lookup}
			cs, err := frontend.Compile(fr.Modulus(), r1cs.NewBuilder, spec.circuit(false))
			if err != nil {
				t.Fatal(err)
			}
			raw := []int64{-(1 << 17), -(1 << 17) + 1, 1 << 17, (1 << 52) - 1}
			rounded := []int64{-1, 0, 1, 1 << 34}
			input := []int64{1, 0, 0, 0}
			// The first four entries are the committed first row of the matrix.
			weights := make([]int32, 16)
			for i := 0; i < 3; i++ {
				weights[i] = int32(raw[i])
			}
			// The fourth accumulator is at the wide range limit. The external
			// scalar weight fold is supplied directly here so the test can probe it.
			point := []fr.Element{fr.NewElement(3), fr.NewElement(5)}
			assignment := spec.circuit(false)
			setPrivateFields(assignment.Point, point)
			fold := foldProjectionWeights(spec.K, spec.N, weights, point)
			fold[0] = evaluateRaw(raw, point)
			setPrivateFields(assignment.WeightFold, fold)
			makeWitness := func() frontend.Circuit {
				offset := 0
				for i, values := range [][]int64{input, rounded, raw} {
					salt := fr.NewElement(uint64(16 + i))
					assignment.Blinds[i] = salt
					assignment.Roots[i] = privateNativeDigest(values, spec.specs()[i].Bits, salt)
					for _, v := range values {
						assignment.Lanes[offset] = v
						offset++
					}
				}
				return assignment
			}
			solve := func(circuit frontend.Circuit) error {
				w, err := frontend.NewWitness(circuit, fr.Modulus())
				if err != nil {
					return err
				}
				return cs.IsSolved(w)
			}
			if err := solve(makeWitness()); err != nil {
				t.Fatal(err)
			}
			rounded[0]++
			if err := solve(makeWitness()); err == nil {
				t.Fatal("accepted a different Q18 result under a recomputed commitment")
			}
			rounded[0]--
			makeWitness()
			assignment.Lanes[0] = 2
			if err := solve(assignment); err == nil {
				t.Fatal("accepted a substituted private input under the existing root")
			}
			rounding := roundQ18(-(1 << 52))
			raw[3], rounded[3] = -(1 << 52), rounding
			fold[0] = evaluateRaw(raw, point)
			setPrivateFields(assignment.WeightFold, fold)
			if err := solve(makeWitness()); err == nil {
				t.Fatal("accepted the forbidden negative endpoint")
			}
		})
	}
}
