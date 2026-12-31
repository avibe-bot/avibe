// Avibe's connector uses exact names from the managed ingress document.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/netip"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const maxDocument = 1 << 20

var invalidList = errors.New("unreadable name list")
var unsupportedService = errors.New("unrecognized service")
var extraFields = errors.New("additional list fields")

func reportExtras(fields map[string]json.RawMessage, warning *error, known ...string) {
	for _, key := range known {
		delete(fields, key)
	}
	if len(fields) > 0 && *warning == nil {
		*warning = extraFields
	}
}

// Keep keys case-sensitive and reject duplicates, including escaped spellings.
func object(raw []byte) (map[string]json.RawMessage, error) {
	d := json.NewDecoder(bytes.NewReader(raw))
	if t, err := d.Token(); err != nil || t != json.Delim('{') {
		return nil, invalidList
	}
	fields := make(map[string]json.RawMessage)
	for d.More() {
		t, err := d.Token()
		key, ok := t.(string)
		if err != nil || !ok || fields[key] != nil {
			return nil, invalidList
		}
		var value json.RawMessage
		if d.Decode(&value) != nil {
			return nil, invalidList
		}
		fields[key] = value
	}
	if t, err := d.Token(); err != nil || t != json.Delim('}') {
		return nil, invalidList
	}
	if _, err := d.Token(); err != io.EOF {
		return nil, invalidList
	}
	return fields, nil
}

func emptyOptions(fields map[string]json.RawMessage) bool {
	if raw, ok := fields["originRequest"]; ok {
		options, err := object(raw)
		if err != nil || len(options) != 0 {
			return false
		}
		delete(fields, "originRequest")
	}
	return true
}

var dnsLabel = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
var localService = regexp.MustCompile(`^http://(127(?:\.[0-9]{1,3}){3}|localhost|\[::1\])(:([1-9][0-9]{0,4}))?$`)

func canonicalName(name string) string {
	if len(name) > 253 || !strings.Contains(name, ".") {
		return ""
	}
	for i := 0; i < len(name); i++ {
		if name[i] >= 128 {
			return ""
		}
	}
	name = strings.ToLower(name)
	if _, err := netip.ParseAddr(name); err == nil || strings.HasSuffix(name, ".localhost") {
		return ""
	}
	for _, label := range strings.Split(name, ".") {
		if !dnsLabel.MatchString(label) {
			return ""
		}
	}
	return name
}

func isOpen(service string) bool {
	match := localService.FindStringSubmatch(service)
	if match == nil {
		return false
	}
	if strings.HasPrefix(match[1], "127.") {
		if ip, err := netip.ParseAddr(match[1]); err != nil || !ip.IsLoopback() {
			return false
		}
	}
	if match[3] == "" {
		return true
	}
	_, err := strconv.ParseUint(match[3], 10, 16)
	return err == nil
}

func ordinaryName(name string) bool {
	return name != "" && !strings.HasSuffix(name, ".invalid") && name != "management.argotunnel.com" && name != "management.fed.argotunnel.com"
}

// Only the names are kept. The provider's final unnamed 404 and any named
// status rules are not forwardable names. A row with options is not a plain
// web service, but the other rows still describe their own names.
func namesFrom(raw []byte) (map[string]bool, error) {
	if len(raw) > maxDocument || !utf8.Valid(raw) {
		return nil, invalidList
	}
	doc, err := object(raw)
	var rows []json.RawMessage
	if err != nil || json.Unmarshal(doc["ingress"], &rows) != nil || len(rows) == 0 {
		return nil, invalidList
	}
	var warning error
	if !emptyOptions(doc) {
		warning = extraFields
	}
	if warp, err := object(doc["warp-routing"]); err == nil && len(warp) == 1 && string(warp["enabled"]) == "false" {
		delete(doc, "warp-routing")
	}
	reportExtras(doc, &warning, "ingress")
	names := make(map[string]bool)
	for i, raw := range rows {
		fields, err := object(raw)
		if err != nil {
			return nil, invalidList
		}
		var service, name string
		plain := emptyOptions(fields) && fields["path"] == nil
		valid := json.Unmarshal(fields["service"], &service) == nil
		if i == len(rows)-1 {
			if !plain || fields["hostname"] != nil || !valid || service != "http_status:404" {
				return nil, invalidList
			}
			reportExtras(fields, &warning, "service")
			continue
		}
		if json.Unmarshal(fields["hostname"], &name) != nil || canonicalName(name) == "" {
			warning = unsupportedService
			continue
		}
		name = canonicalName(name)
		if _, duplicate := names[name]; duplicate {
			return nil, invalidList
		}
		open := plain && valid && isOpen(service)
		if !open && (!plain || service != "http_status:404") {
			warning = unsupportedService
		}
		reportExtras(fields, &warning, "service", "hostname", "path")
		names[name] = open && ordinaryName(name)
	}
	return names, warning
}

type lifetime struct {
	ctx    context.Context
	cancel context.CancelFunc
}

type nameTable struct {
	mu         sync.Mutex
	store      listStore
	last       snapshot
	applied    int32 // version + 1 would overflow; use a separate presence bit
	hasApplied bool
	unwritten  bool
	received   bool
	unreadable bool
	active     map[string]lifetime
	deadline   time.Time // monotonic upper bound for this process
	timer      *time.Timer
}

func (n *nameTable) replace(version int32, raw []byte) (int32, error) {
	return n.deliver(version, raw, time.Now())
}

// A newer list from another process can retire names, not deliver new
// ones or change the revision this process reports to the provider.
// Called under mu at handoff/status and during a delivery, not per request.
func (n *nameTable) narrow(saved snapshot) {
	if n.last.Open == nil || saved.Version <= n.last.Version {
		return
	}
	n.last.Floor = max(n.last.Floor, saved.Version)
	n.retain(saved.Open)
}

func (n *nameTable) retain(names map[string]bool) {
	for name, life := range n.active {
		if !names[name] {
			life.cancel()
			delete(n.active, name)
		}
	}
}

func (n *nameTable) reconcile() {
	if n.last.Open == nil || len(n.active) == 0 {
		return
	}
	if f := n.store.lock(); f != nil {
		defer f.Close()
		if saved, ok := n.store.read(f); ok {
			n.narrow(saved)
		}
	}
}

// Each connection, including a second process during a handoff, can deliver
// the same revision. Only a readable update can end an unreadable interval.
func (n *nameTable) deliver(version int32, raw []byte, now time.Time) (int32, error) {
	n.mu.Lock()
	defer n.mu.Unlock()
	f := n.store.lock()
	if f != nil {
		defer f.Close()
	}
	saved, ok := n.store.read(f)
	if ok {
		n.narrow(saved)
	}
	last := int32(-1)
	if n.hasApplied {
		last = n.applied
	}
	if version >= 0 && version < max(n.last.Floor, saved.Floor) {
		return last, nil
	}
	names, err := namesFrom(raw)
	if version >= 0 && names != nil {
		for name, open := range names {
			// An equal revision may narrow, but never expand, a complete list.
			if !open || (n.last.Open != nil && version == n.last.Version && !n.last.Open[name]) || (version == saved.Version && !saved.Open[name]) {
				delete(names, name)
			}
		}
		n.last = snapshot{Scope: n.store.scope, Version: version, Floor: version, Open: names}
		n.received, n.unreadable = true, false
		n.hasApplied, n.applied = true, version
		n.stopTimer()
		n.unwritten = !(ok && sameList(saved, n.last) || save(f, n.last))
		n.activate(names)
		return version, err
	}
	n.received, n.unreadable = false, true
	// The first delivery may itself be unreadable. Nothing is restored merely
	// by starting the program, or without a complete, durable prior list.
	next := saved
	next.Floor = max(version, n.last.Floor, saved.Floor)
	if !ok || saved.Open == nil || n.unwritten || saved.Version < last || (n.last.Open != nil && saved.Version == n.last.Version && !subset(saved.Open, n.last.Open)) {
		n.unwritten = !ok || n.unwritten
		n.last.Floor = next.Floor
		n.stopTimer()
		n.activate(nil)
		if next.Floor > saved.Floor {
			save(f, snapshot{Scope: n.store.scope, Version: -1, Floor: next.Floor})
		}
		return last, invalidList
	}
	if next.Start == 0 {
		next.Start = now.Unix()
		next.Until = next.Start + int64(listWindow/time.Second)
	}
	remaining := next.remaining(now)
	if !n.deadline.IsZero() {
		remaining = min(remaining, n.deadline.Sub(now))
	}
	if remaining <= 0 {
		next.Spent = true
	}
	durable := sameList(saved, next) || save(f, next)
	n.unwritten = !durable
	initial := n.last.Open == nil
	n.last = next
	n.stopTimer()
	if !durable || next.Spent {
		n.activate(nil)
	} else {
		n.deadline = now.Add(remaining)
		if initial {
			n.activate(next.Open)
		} else {
			// Only a fresh process restores the previous list. An existing
			// process retains at most the names it was already serving.
			n.retain(next.Open)
		}
		n.schedule(remaining)
	}
	return last, invalidList
}

func (n *nameTable) stopTimer() {
	if n.timer != nil {
		n.timer.Stop()
		n.timer = nil
	}
	n.deadline = time.Time{}
}

func (n *nameTable) schedule(remaining time.Duration) {
	var timer *time.Timer
	timer = time.AfterFunc(min(remaining, time.Minute), func() {
		n.mu.Lock()
		defer n.mu.Unlock()
		if timer == n.timer && !n.expire(time.Now()) {
			n.schedule(min(time.Until(n.deadline), n.last.remaining(time.Now())))
		}
	})
	n.timer = timer
}

// A timer closes long-lived connections too. Once expired, moving the wall
// clock backwards cannot revive the same interval after a restart.
func (n *nameTable) expire(now time.Time) bool {
	if n.deadline.IsZero() || (now.Before(n.deadline) && n.last.remaining(now) > 0) {
		return false
	}
	n.stopTimer()
	n.activate(nil)
	n.last.Spent = true
	if f := n.store.lock(); f != nil {
		defer f.Close()
		if saved, ok := n.store.read(f); ok && saved.Start == n.last.Start && saved.Version == n.last.Version && !saved.Spent {
			saved.Spent = true
			save(f, saved)
		}
	}
	return true
}

// Keep the lifetime of each unchanged name across list updates.
func (n *nameTable) activate(names map[string]bool) {
	next := make(map[string]lifetime, len(names))
	for name := range names {
		life, exists := n.active[name]
		if !exists {
			life.ctx, life.cancel = context.WithCancel(context.Background())
		}
		next[name] = life
	}
	n.retain(names)
	n.active = next
}

func (n *nameTable) lookup(host string) (context.Context, bool) {
	name, port, explicit := strings.Cut(host, ":")
	if explicit && port != "443" && port != "80" {
		return nil, false
	}
	n.mu.Lock()
	defer n.mu.Unlock()
	n.expire(time.Now())
	life, ok := n.active[canonicalName(name)]
	return life.ctx, ok
}
