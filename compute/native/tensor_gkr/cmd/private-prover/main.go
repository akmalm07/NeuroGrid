package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"

	"github.com/consensys/gnark/logger"

	"neurogrid.local/tensor/privatepilot"
	"neurogrid.local/tensor/privatepilot/wire"
)

func run(args []string) (any, error) {
	if len(args) == 0 {
		return nil, errors.New("expected setup, issue, capture, prove, or assemble")
	}
	switch args[0] {
	case "setup":
		if len(args) == 2 {
			return privatepilot.Setup(args[1])
		}
	case "issue":
		if len(args) == 3 {
			token, err := strconv.Atoi(args[2])
			if err != nil {
				return nil, err
			}
			return nil, privatepilot.Issue(args[1], token)
		}
	case "capture":
		if len(args) == 2 {
			return privatepilot.Capture(args[1])
		}
	case "prove":
		if len(args) == 5 {
			return privatepilot.Prove(args[1], args[2], args[3], args[4])
		}
	case "assemble":
		if len(args) == 4 {
			a, err := wire.ReadExact(args[1], wire.ReceiptSize("first"))
			if err != nil {
				return nil, err
			}
			b, err := wire.ReadExact(args[2], wire.ReceiptSize("second"))
			if err != nil {
				return nil, err
			}
			receipt, err := wire.Assemble(a, b)
			if err != nil {
				return nil, err
			}
			return map[string]int{"bytes": len(receipt)}, wire.WriteNew(args[3], receipt)
		}
	}
	return nil, errors.New("usage: setup ROOT | issue WORK TOKEN | capture WORK | prove MODE PRIVATE JOB OUT | assemble FIRST SECOND OUT")
}

func main() {
	logger.Disable()
	report, err := run(os.Args[1:])
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if report != nil {
		if err := json.NewEncoder(os.Stdout).Encode(report); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
	}
}
