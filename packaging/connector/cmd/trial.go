package main

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"time"
)

const trialLimit = 120 * time.Second

// Only a second launch has a deadline. The active slot in Avibe's existing
// process record is the commit point, not registration or the first request.
type launchTrial struct {
	mu                 sync.Mutex
	path, generation   string
	confirmed, expired bool
}

func newTrial(path, generation string) (*launchTrial, error) {
	if path == "" && generation == "" {
		return nil, nil
	}
	if _, err := hex.DecodeString(generation); err != nil || len(generation) != 32 || !filepath.IsAbs(path) {
		return nil, errors.New("invalid trial settings")
	}
	return &launchTrial{path: path, generation: generation}, nil
}

func (t *launchTrial) published() bool {
	info, err := os.Lstat(t.path)
	if err != nil || !info.Mode().IsRegular() || info.Size() > maxDocument {
		return false
	}
	f, err := os.Open(t.path)
	if err != nil {
		return false
	}
	defer f.Close()
	raw, err := io.ReadAll(io.LimitReader(f, maxDocument+1))
	if err != nil || len(raw) > maxDocument {
		return false
	}
	state, err := object(raw)
	pid := strconv.Itoa(os.Getpid())
	if err != nil || string(state["schema_version"]) != "2" || string(state["pid"]) != pid {
		return false
	}
	active, err := object(state["active"])
	var generation string
	return err == nil && string(active["pid"]) == pid && json.Unmarshal(active["trial_id"], &generation) == nil && generation == t.generation
}

func (t *launchTrial) confirm() bool {
	if t == nil {
		return true
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if !t.confirmed && !t.expired {
		t.confirmed = t.published()
	}
	return t.confirmed
}

func (t *launchTrial) expire() bool {
	if t == nil {
		return false
	}
	t.mu.Lock()
	defer t.mu.Unlock()
	if !t.confirmed && !t.expired {
		t.confirmed = t.published()
		t.expired = !t.confirmed
	}
	return t.expired
}
