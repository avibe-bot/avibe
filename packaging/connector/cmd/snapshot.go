// The previous list is scoped to one pairing and one tunnel. The same two
// limits are used by both processes during a change of connector.
package main

import (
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

// Serialize publications on a stable sibling, not the file being replaced.
// Its contents identify the committed snapshot, never a second name list.
func (s listStore) lock() *os.File {
	if s.scope == "" {
		return nil
	}
	root, err := os.OpenRoot(s.dir)
	if err != nil {
		return nil
	}
	defer root.Close()
	name := "connector-" + s.scope + ".lock"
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

func (s listStore) read(f *os.File) (snapshot, bool) {
	missing := snapshot{Scope: s.scope, Version: -1}
	var expected [sha256.Size]byte
	if f == nil {
		return missing, false
	}
	if info, err := f.Stat(); err != nil || info.Size() != sha256.Size {
		return missing, false
	}
	if _, err := f.ReadAt(expected[:], 0); err != nil {
		return missing, false
	}
	root, err := os.OpenRoot(s.dir)
	if err != nil {
		return missing, false
	}
	defer root.Close()
	name := "connector-" + s.scope + ".json"
	if info, err := root.Lstat(name); err != nil || !info.Mode().IsRegular() || info.Size() > maxDocument {
		return missing, false
	}
	file, err := root.Open(name)
	if err != nil {
		return missing, false
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, maxDocument+1))
	var list snapshot
	if err != nil || len(raw) > maxDocument || sha256.Sum256(raw) != expected || json.Unmarshal(raw, &list) != nil || !list.valid(s.scope) {
		return missing, false
	}
	return list, true
}

func save(f *os.File, next snapshot) bool {
	if f == nil || f.Truncate(0) != nil || f.Sync() != nil {
		return false
	}
	// Invalidate the old digest first: an interrupted write must not restore
	// the previous list or restart its window on the next launch.
	raw, err := json.Marshal(next)
	if err != nil || len(raw) > maxDocument || !next.valid(next.Scope) {
		return false
	}
	root, err := os.OpenRoot(filepath.Dir(f.Name()))
	if err != nil {
		return false
	}
	defer root.Close()
	name := "connector-" + next.Scope + ".json"
	temp := name + ".new"
	if info, err := root.Lstat(temp); err == nil && info.Mode().IsRegular() {
		_ = root.Remove(temp)
	}
	out, err := root.OpenFile(temp, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return false
	}
	defer root.Remove(temp)
	_, err = out.Write(raw)
	written := err == nil && out.Sync() == nil
	if out.Close() != nil || !written {
		return false
	}
	sum := sha256.Sum256(raw)
	if _, err := f.WriteAt(sum[:], 0); err != nil || f.Sync() != nil {
		return false
	}
	return root.Rename(temp, name) == nil
}
