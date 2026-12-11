//go:build !icicle

package main

import (
	"github.com/consensys/gnark-crypto/ecc"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/backend/witness"
)

func newBlockProvingKey() groth16.ProvingKey {
	return groth16.NewProvingKey(ecc.BN254)
}

func proveBlockGroth16(state rescaleKeys, witness witness.Witness) (groth16.Proof, error) {
	return groth16.Prove(state.cs, state.pk, witness)
}
