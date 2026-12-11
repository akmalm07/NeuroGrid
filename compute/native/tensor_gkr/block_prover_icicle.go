//go:build icicle

package main

import (
	"errors"
	"fmt"
	"sync"

	"github.com/consensys/gnark/backend/accelerated/icicle"
	gpu "github.com/consensys/gnark/backend/accelerated/icicle/groth16/bn254"
	"github.com/consensys/gnark/backend/groth16"
	"github.com/consensys/gnark/backend/witness"
	constraints "github.com/consensys/gnark/constraint/bn254"
	device "github.com/ingonyama-zk/icicle-gnark/v3/wrappers/golang/runtime"
)

var cudaConfig = sync.OnceValues(func() (*icicle.Config, error) {
	if err := device.LoadBackendFromEnvOrDefault(); err != device.Success {
		return nil, fmt.Errorf("load ICICLE backend: %s", err.AsString())
	}
	cuda := device.CreateDevice("CUDA", 0)
	if !device.IsDeviceAvailable(&cuda) {
		return nil, errors.New("ICICLE CUDA device 0 is unavailable")
	}
	// Stream proving-key vectors on demand. The worker already retains the
	// decoded host key, and the complete block uses nine distinct keys.
	return icicle.NewConfig(icicle.WithBackend(icicle.CUDA), icicle.WithPinKeysToGPU(false))
})

func newBlockProvingKey() groth16.ProvingKey {
	return &gpu.ProvingKey{}
}

func proveBlockGroth16(state rescaleKeys, witness witness.Witness) (groth16.Proof, error) {
	config, err := cudaConfig()
	if err != nil {
		return nil, err
	}
	return gpu.Prove(state.cs.(*constraints.R1CS), state.pk.(*gpu.ProvingKey), witness, config)
}
