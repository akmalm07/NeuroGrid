package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"os"
	"runtime/debug"

	"github.com/consensys/gnark/logger"
)

// A process is dedicated to one operation and one independently pinned key.
// Only job directories change between messages. No network listener is used.
func serveProver(operation string) error {
	var run func(string) error
	switch operation {
	case "compact-prove-open":
		run = runCompact
	case "layer-prove":
		run = runLayerStage
	case "private-stage-prove":
		run = runPrivateStage
	case "private-projection-prove":
		run = runPrivateProjection
	default:
		return errors.New("unsupported persistent proving operation")
	}
	if os.Getenv("NEUROGRID_COMPACT_KEY_ROOT") == "" || len(os.Getenv("NEUROGRID_COMPACT_KEY_PIN")) != 64 {
		return errors.New("persistent worker requires an installation key root and pin")
	}
	logger.Disable()
	input := bufio.NewScanner(os.Stdin)
	input.Buffer(make([]byte, 4096), 1<<20)
	output := json.NewEncoder(os.Stdout)
	for input.Scan() {
		var jobs []string
		var message string
		if err := json.Unmarshal(input.Bytes(), &jobs); err != nil || len(jobs) == 0 || len(jobs) > 64 {
			message = "invalid proving job list"
		} else {
			for _, root := range jobs {
				if root == "" {
					message = "invalid proving job directory"
					break
				}
				jobRoot = root
				if err := run(operation); err != nil {
					message = err.Error()
					break
				}
			}
		}
		// Keep the loaded key reachable, but release the large proving scratch
		// allocations before the supervisor moves on to another resident key.
		debug.FreeOSMemory()
		if err := output.Encode(map[string]string{"phase": "worker_done", "error": message}); err != nil {
			return err
		}
	}
	return input.Err()
}
