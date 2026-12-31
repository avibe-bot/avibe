// The previous list is scoped to one pairing and one tunnel. The same two
// limits are used by both processes during a change of connector.
package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"time"
)

const listWindow = 72 * time.Hour
const clockTolerance = 2 * time.Minute

type snapshot struct {
	Scope   string          `json:"scope"`
	Version int32           `json:"version"` // last complete list; -1 when none
	Floor   int32           `json:"floor"`   // also includes unreadable revisions
	Open    map[string]bool `json:"open"`
	Start   int64           `json:"start"`
	Until   int64           `json:"until"`
	Spent   bool            `json:"spent"`
}

func (s snapshot) valid(scope string) bool {
	if s.Scope != scope || s.Version < -1 || s.Floor < 0 || s.Version > s.Floor || (s.Open == nil) != (s.Version == -1) {
		return false
	}
	for name, open := range s.Open {
		if !open || !ordinaryName(name) || canonicalName(name) != name {
			return false
		}
	}
	if s.Start == 0 {
		return s.Until == 0 && !s.Spent && (s.Version == -1 || s.Version == s.Floor)
	}
	return s.Version >= 0 && s.Start > 0 && s.Until > s.Start && s.Until-s.Start == int64(listWindow/time.Second)
}

func (s snapshot) remaining(now time.Time) time.Duration {
	if s.Spent || s.Start == 0 || now.Add(clockTolerance).Unix() < s.Start {
		return 0
	}
	return min(listWindow, time.Unix(s.Until, 0).Sub(now))
}

func subset(a, b map[string]bool) bool {
	for k := range a {
		if !b[k] {
			return false
		}
	}
	return true
}

func sameList(a, b snapshot) bool {
	return a.Version == b.Version && a.Floor == b.Floor && a.Start == b.Start && a.Until == b.Until && a.Spent == b.Spent && len(a.Open) == len(b.Open) && subset(a.Open, b.Open)
}

type listStore struct{ dir, scope string }

func storeFor(dir, epoch, tunnel string) listStore {
	if _, err := hex.DecodeString(epoch); len(epoch) != 64 || err != nil || tunnel == "" || !filepath.IsAbs(dir) {
		return listStore{}
	}
	key := sha256.Sum256([]byte(epoch + ":" + tunnel))
	return listStore{dir, hex.EncodeToString(key[:])}
}

// Lock the data file itself. Both readers and writers take the same lock.
// Truncating before writing means an interrupted update cannot replay the
// list it replaced. An incomplete file is not a usable snapshot.
func (s listStore) lock() *os.File {
	if s.scope == "" {
		return nil
	}
	root, err := os.OpenRoot(s.dir)
	if err != nil {
		return nil
	}
	defer root.Close()
	name := "connector-" + s.scope + ".json"
	if entry, err := root.Lstat(name); err == nil && !entry.Mode().IsRegular() {
		return nil
	}
	f, err := root.OpenFile(name, os.O_RDWR|os.O_CREATE, 0600)
	if err != nil {
		return nil
	}
	entry, err := f.Stat()
	if err != nil || !entry.Mode().IsRegular() || !lockList(f) {
		f.Close()
		return nil
	}
	return f
}

func encodeSnapshot(s snapshot) []byte {
	body, _ := json.Marshal(s)
	digest := sha256.Sum256(body)
	raw, _ := json.Marshal(struct {
		List   json.RawMessage `json:"list"`
		Digest string          `json:"sha256"`
	}{body, hex.EncodeToString(digest[:])})
	return raw
}

func (s listStore) read(f *os.File) (snapshot, bool) {
	var doc struct {
		List snapshot `json:"list"`
	}
	if f != nil {
		raw, err := io.ReadAll(io.LimitReader(f, maxDocument+1))
		if err == nil && len(raw) <= maxDocument && json.Unmarshal(raw, &doc) == nil && doc.List.valid(s.scope) && bytes.Equal(raw, encodeSnapshot(doc.List)) {
			return doc.List, true
		}
	}
	return snapshot{Scope: s.scope, Version: -1}, false
}

func save(f *os.File, next snapshot) bool {
	if f == nil || f.Truncate(0) != nil {
		return false
	}
	raw := encodeSnapshot(next)
	if len(raw) > maxDocument {
		return false
	}
	if _, err := f.WriteAt(raw, 0); err != nil || f.Sync() != nil {
		_ = f.Truncate(0)
		return false
	}
	return true
}
