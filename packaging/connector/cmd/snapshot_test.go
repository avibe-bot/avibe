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
