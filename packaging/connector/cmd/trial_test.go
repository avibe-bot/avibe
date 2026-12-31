package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// Registration alone must not keep a second process running after its parent
// exits. The compatibility PID or a previous launch on the same PID is not a
// promotion; only the atomically published active slot names the winner.
func TestTrialLifetime(t *testing.T) {
	path := filepath.Join(t.TempDir(), "record.json")
	id := strings.Repeat("a", 32)
	if plain, err := newTrial("", ""); err != nil || plain != nil || !plain.confirm() || plain.expire() {
		t.Fatal("primary launch has a trial")
	}
	for _, pair := range [][2]string{{path, ""}, {"", id}, {"relative", id}, {path, "not-a-generation"}} {
		if _, err := newTrial(pair[0], pair[1]); err == nil {
			t.Fatal("incomplete trial accepted")
		}
	}
	if trialLimit != 120*time.Second {
		t.Fatal("unexpected candidate lifetime")
	}
	pid := os.Getpid()
	record := func(top, slot int, generation string) string {
		return fmt.Sprintf(`{"schema_version":2,"pid":%d,"active":{"pid":%d,"trial_id":%q}}`, top, slot, generation)
	}
	active := record(pid, pid, id)
	write := func(data string) {
		t.Helper()
		if err := os.WriteFile(path, []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, data := range []string{"", active[:len(active)-1], active + "{}", record(pid+1, pid, id), record(pid, pid+1, id),
		record(pid, pid, strings.Repeat("b", 32)), strings.Replace(active, `"active"`, `"candidate"`, 1),
		strings.Replace(active, `"schema_version":2`, `"schema_version":1`, 1), strings.Replace(active, `"active"`, `"active":null,"active"`, 1)} {
		trial, err := newTrial(path, id)
		if err != nil {
			t.Fatal(err)
		}
		if data != "" {
			write(data)
		}
		if trial.confirm() || !trial.expire() {
			t.Fatal("kept an unconfirmed trial", data)
		}
		write(active)
		if trial.confirm() {
			t.Fatal("late publication revived expired process")
		}
	}
	for _, early := range []bool{true, false} {
		trial, err := newTrial(path, id)
		if err != nil {
			t.Fatal(err)
		}
		write(active)
		if early {
			if !trial.confirm() {
				t.Fatal("did not confirm on reading")
			}
			write("{}")
		}
		if trial.expire() || !trial.confirm() {
			t.Fatal("promotion was lost")
		}
	}
}
