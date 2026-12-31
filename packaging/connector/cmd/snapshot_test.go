package main

import (
	"bytes"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func testTable(t *testing.T, store listStore) *nameTable {
	t.Helper()
	n := &nameTable{store: store}
	t.Cleanup(func() { n.mu.Lock(); defer n.mu.Unlock(); n.stopTimer() })
	return n
}

func TestWindowStartsAtFirstUnreadableDelivery(t *testing.T) {
	store := storeFor(t.TempDir(), strings.Repeat("a", 64), "fixture")
	first := testTable(t, store)
	now := time.Now()
	if _, err := first.deliver(5, []byte(firstList), now.Add(-100*24*time.Hour)); err != nil {
		t.Fatal(err)
	}
	stream, ok := first.lookup("one.example.org")
	if !ok {
		t.Fatal("missing original")
	}
	if v, err := first.deliver(6, nil, now); v != 5 || err != invalidList || !first.unreadable || first.received || stream.Err() != nil {
		t.Fatal("unreadable update changed the applied version or interrupted the previous list")
	}
	end := now.Add(72 * time.Hour).Unix()
	if first.last.Start != now.Unix() || first.last.Until != end {
		t.Fatal("wrong start or end")
	}
	restart := testTable(t, store)
	if _, ok := restart.lookup("one.example.org"); ok {
		t.Fatal("opened before the first delivery")
	}
	restart.deliver(5, []byte(firstList), now.Add(time.Hour))
	if _, ok := restart.lookup("one.example.org"); ok {
		t.Fatal("accepted a stale revision after restart")
	}
	restart.deliver(7, nil, now.Add(24*time.Hour))
	if _, ok := restart.lookup("one.example.org"); !ok || restart.last.Until != end {
		t.Fatal("lost the saved interval")
	}
	deadline := restart.deadline
	restart.deliver(-1, nil, now.Add(6*time.Hour))
	if restart.last.Until != end || restart.deadline.After(deadline) {
		t.Fatal("repeat delivery extended the interval")
	}
	// Monotonic expiry still wins when the wall clock is behind.
	restart.deadline = now.Add(-time.Second)
	if _, ok := restart.lookup("one.example.org"); ok {
		t.Fatal("still open at monotonic expiry")
	}
	third := testTable(t, store)
	third.deliver(8, nil, now.Add(time.Hour))
	if _, ok := third.lookup("two.example.org"); ok {
		t.Fatal("expired window revived on restart")
	}
	if v, err := third.deliver(8, []byte(firstList), now.Add(2*time.Hour)); err != nil || v != 8 || third.unreadable || third.last.Start != 0 {
		t.Fatal("valid retry did not recover")
	}
}

func TestReadableListEndsWindow(t *testing.T) {
	store := storeFor(t.TempDir(), strings.Repeat("b", 64), "fixture")
	n := testTable(t, store)
	n.replace(1, []byte(firstList))
	one, _ := n.lookup("one.example.org")
	two, _ := n.lookup("two.example.org")
	n.replace(2, []byte("{"))
	if one.Err() != nil || two.Err() != nil {
		t.Fatal("lost an open stream")
	}
	closed := strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1)
	n.replace(2, []byte(closed))
	if one.Err() == nil || two.Err() != nil || !n.received || n.unreadable || !n.deadline.IsZero() {
		t.Fatal("wrong stream retired")
	}
	peer := testTable(t, store)
	peer.replace(2, []byte(firstList))
	peer.replace(3, nil)
	if _, ok := peer.lookup("one.example.org"); ok {
		t.Fatal("equal revision reopened a closed name")
	}
	if _, ok := peer.lookup("two.example.org"); !ok {
		t.Fatal("unrelated name closed")
	}
}

// A second process can be the only recipient of a new list during a handoff.
// A replay in the surviving process must retire any superseded stream without
// counting the peer's revision as received by this process.
func TestStaleDeliveryAfterHandoff(t *testing.T) {
	store := storeFor(t.TempDir(), strings.Repeat("b", 64), "fixture")
	left, right := testTable(t, store), testTable(t, store)
	left.replace(7, []byte(firstList))
	one, _ := left.lookup("one.example.org")
	two, _ := left.lookup("two.example.org")
	closed := strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1)
	right.replace(8, []byte(closed))
	if v, _ := left.replace(7, []byte(firstList)); v != 7 {
		t.Fatal("acknowledged another process's revision")
	}
	if one.Err() == nil || two.Err() != nil {
		t.Fatal("wrong stream retained during handoff")
	}
}

// A status read is also the handoff barrier when there is no next delivery.
// Simulate a replacement or unreadable file without relying on filesystem
// permissions (some builders run as the owner of the test volume).
func TestHandoffReadsOnlyNewerCompleteLists(t *testing.T) {
	for _, what := range []string{"newer", "missing", "torn", "older", "equal", "different-tunnel", "different-pairing", "unavailable", "floor-only"} {
		t.Run(what, func(t *testing.T) {
			dir, epoch, tunnel := t.TempDir(), strings.Repeat("a", 64), "fixture"
			store := storeFor(dir, epoch, tunnel)
			left := testTable(t, store)
			left.replace(7, []byte(firstList))
			one, _ := left.lookup("one.example.org")
			two, _ := left.lookup("two.example.org")
			version := int32(8)
			switch what {
			case "older":
				version = 6
			case "equal", "floor-only":
				version = 7
			case "different-tunnel":
				tunnel = "other"
			case "different-pairing":
				epoch = strings.Repeat("c", 64)
			}
			other := storeFor(t.TempDir(), epoch, tunnel)
			right := testTable(t, other)
			right.replace(version, []byte(strings.Replace(firstList, "one.example.org", "new.example.org", 1)))
			if what == "floor-only" {
				right.replace(9, nil)
			}
			for _, ext := range []string{".json", ".lock"} {
				raw, err := os.ReadFile(filepath.Join(other.dir, "connector-"+other.scope+ext))
				if err != nil {
					t.Fatal(err)
				}
				file := filepath.Join(dir, "connector-"+store.scope+ext)
				if what == "missing" && ext == ".json" {
					if err := os.Remove(file); err != nil {
						t.Fatal(err)
					}
					continue
				}
				if what == "torn" && ext == ".json" {
					raw = raw[:len(raw)/2]
				}
				if err := os.WriteFile(file, raw, 0600); err != nil {
					t.Fatal(err)
				}
			}
			if what == "unavailable" {
				left.store.dir = filepath.Join(dir, "absent")
			}
			if one.Err() != nil || two.Err() != nil {
				t.Fatal("early close")
			}
			left.reconcile()
			if (one.Err() != nil) != (what == "newer") || two.Err() != nil || left.applied != 7 || left.last.Version != 7 {
				t.Fatal("wrong handoff")
			}
			if _, ok := left.lookup("new.example.org"); ok {
				t.Fatal("opened another process's name")
			}
			if what == "newer" {
				left.replace(9, nil)
				if _, ok := left.lookup("new.example.org"); ok || two.Err() != nil {
					t.Fatal("unreadable delivery widened handoff")
				}
			}
		})
	}
}

func TestFailedPublicationInvalidatesOldWindow(t *testing.T) {
	store := storeFor(t.TempDir(), strings.Repeat("d", 64), "fixture")
	n := testTable(t, store)
	n.replace(1, []byte(firstList))
	file := filepath.Join(store.dir, "connector-"+store.scope+".json")
	old, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(file+".new", 0700); err != nil {
		t.Fatal(err)
	}
	n.replace(2, []byte(strings.Replace(firstList, "one.example.org", "other.example.org", 1)))
	if _, ok := n.lookup("other.example.org"); !ok || !n.unwritten {
		t.Fatal("lost the live list")
	}
	if raw, err := os.ReadFile(file); err != nil || !bytes.Equal(old, raw) {
		t.Fatal("partial snapshot published")
	}
	restart := testTable(t, store)
	restart.replace(3, nil)
	if len(restart.active) != 0 {
		t.Fatal("used a superseded list")
	}
}

func TestWindowDoesNotSurviveInvalidClockOrSnapshot(t *testing.T) {
	for _, what := range []string{"expired", "rewound", "damaged", "other-pairing", "other-tunnel", "unbound", "missing-directory"} {
		t.Run(what, func(t *testing.T) {
			dir := t.TempDir()
			epoch := strings.Repeat("c", 64)
			store := storeFor(dir, epoch, "fixture")
			n := testTable(t, store)
			now := time.Now()
			n.deliver(4, []byte(firstList), now)
			n.deliver(5, nil, now)
			file := filepath.Join(dir, "connector-"+store.scope+".json")
			raw, err := os.ReadFile(file)
			if err != nil || bytes.Contains(raw, []byte("127.0.0.1")) || bytes.Contains(raw, []byte("avibe-send")) {
				t.Fatal("unexpected snapshot", err)
			}
			switch what {
			case "expired":
				now = now.Add(72 * time.Hour)
			case "rewound":
				now = now.Add(-time.Hour)
			case "damaged":
				if err := os.WriteFile(file, bytes.ReplaceAll(raw, []byte("one."), []byte("six.")), 0600); err != nil {
					t.Fatal(err)
				}
			case "other-pairing":
				store = storeFor(dir, strings.Repeat("a", 64), "fixture")
			case "other-tunnel":
				store = storeFor(dir, epoch, "other")
			case "unbound":
				store = storeFor(dir, "", "fixture")
			case "missing-directory":
				store = storeFor(filepath.Join(dir, "missing"), epoch, "fixture")
			}
			restart := testTable(t, store)
			restart.deliver(5, nil, now)
			if len(restart.active) != 0 || !restart.deadline.IsZero() || !restart.unreadable {
				t.Fatal("unexpected grace")
			}
			restart.deliver(6, []byte(firstList), now)
			if len(restart.active) != 2 {
				t.Fatal("readable names lost")
			}
		})
	}
}

func TestFirstDeliveryCannotGrantWindow(t *testing.T) {
	store := storeFor(t.TempDir(), strings.Repeat("e", 64), "fixture")
	n := testTable(t, store)
	n.replace(12, nil)
	if !n.unreadable || len(n.active) != 0 || !n.deadline.IsZero() {
		t.Fatal("no history")
	}
	peer := testTable(t, store)
	peer.replace(11, []byte(firstList))
	if len(peer.active) != 0 {
		t.Fatal("ignored version floor")
	}
	peer.replace(12, []byte(firstList))
	if len(peer.active) != 2 {
		t.Fatal("missing valid retry")
	}
}
