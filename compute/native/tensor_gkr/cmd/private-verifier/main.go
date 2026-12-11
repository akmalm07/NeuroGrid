package main

import (
	"encoding/json"
	"fmt"
	"os"
	"time"

	"github.com/consensys/gnark/logger"

	"neurogrid.local/tensor/privatepilot/wire"
)

func run() error {
	if len(os.Args) != 5 || (os.Args[1] != "whole" && os.Args[1] != "split") {
		return fmt.Errorf("usage: private-verifier (whole|split) PUBLIC REQUEST RECEIPT")
	}
	start := time.Now()
	request, err := wire.ReadRequest(os.Args[3])
	if err != nil {
		return err
	}
	receipt, err := wire.ReadExact(os.Args[4], wire.ReceiptSize(os.Args[1]))
	if err != nil {
		return err
	}
	reply, err := wire.Verify(os.Args[2], os.Args[1], request, receipt)
	if err != nil {
		return err
	}
	return json.NewEncoder(os.Stdout).Encode(map[string]any{
		"tokens": reply, "verification_seconds": time.Since(start).Seconds(), "receipt_bytes": len(receipt),
	})
}

func main() {
	logger.Disable()
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
