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
	"unicode/utf8"
)

const maxDocument = 1 << 20

var invalidList = errors.New("unreadable name list")
var unsupportedService = errors.New("unrecognized service")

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

// Only the names are kept. The provider's final
// unnamed 404 and any named status rules are not forwardable names.
func namesFrom(raw []byte) (map[string]bool, error) {
	if len(raw) > maxDocument || !utf8.Valid(raw) {
		return nil, invalidList
	}
	doc, err := object(raw)
	if err != nil || !emptyOptions(doc) {
		return nil, invalidList
	}
	if data, ok := doc["warp-routing"]; ok {
		warp, err := object(data)
		if err != nil || len(warp) != 1 || string(warp["enabled"]) != "false" {
			return nil, invalidList
		}
		delete(doc, "warp-routing")
	}
	var rows []json.RawMessage
	if len(doc) != 1 || json.Unmarshal(doc["ingress"], &rows) != nil || len(rows) == 0 {
		return nil, invalidList
	}
	names := make(map[string]bool)
	var warning error
	for i, raw := range rows {
		fields, err := object(raw)
		if err != nil || !emptyOptions(fields) {
			return nil, invalidList
		}
		var service, name string
		if json.Unmarshal(fields["service"], &service) != nil || service == "" {
			return nil, invalidList
		}
		if i == len(rows)-1 {
			if len(fields) != 1 || service != "http_status:404" {
				return nil, invalidList
			}
			continue
		}
		if len(fields) != 2 || json.Unmarshal(fields["hostname"], &name) != nil {
			return nil, invalidList
		}
		name = canonicalName(name)
		if _, duplicate := names[name]; duplicate || name == "" {
			return nil, invalidList
		}
		open := isOpen(service)
		if !open && service != "http_status:404" {
			warning = unsupportedService
		}
		names[name] = open && !strings.HasSuffix(name, ".invalid") && name != "management.argotunnel.com" && name != "management.fed.argotunnel.com"
	}
	return names, warning
}

type lifetime struct {
	ctx    context.Context
	cancel context.CancelFunc
}

type nameTable struct {
	mu       sync.RWMutex
	version  int32 // Last complete revision, if accepted is non-nil.
	floor    int32 // Highest revision seen, including incomplete updates.
	accepted map[string]bool
	received bool
	active   map[string]lifetime
}

// A new document replaces the entire snapshot. Retain unchanged names' live
// streams, not just their names. An old update cannot undo a later one.
func (n *nameTable) replace(version int32, raw []byte) (int32, error) {
	n.mu.Lock()
	defer n.mu.Unlock()
	last := int32(-1)
	if n.accepted != nil {
		last = n.version
	}
	if version >= 0 && version < n.floor {
		return last, nil
	}
	if version >= 0 {
		n.floor = version
	}
	names, err := namesFrom(raw)
	if version < 0 {
		names, err = nil, invalidList
	}
	next := make(map[string]lifetime)
	for name, open := range names {
		// A repeat may restore a truncated snapshot, but never expand
		// the last complete set for this revision.
		if !open || (version == last && !n.accepted[name]) {
			delete(names, name)
			continue
		}
		life, exists := n.active[name]
		if !exists {
			life.ctx, life.cancel = context.WithCancel(context.Background())
		}
		next[name] = life
	}
	for name, life := range n.active {
		if _, ok := next[name]; !ok {
			life.cancel()
		}
	}
	n.active = next
	n.received = names != nil
	if !n.received {
		return last, err
	}
	n.version, n.accepted = version, names
	return version, err
}

func (n *nameTable) lookup(host string) (context.Context, bool) {
	name, port, explicit := strings.Cut(host, ":")
	if explicit && port != "443" && port != "80" {
		return nil, false
	}
	n.mu.RLock()
	defer n.mu.RUnlock()
	life, ok := n.active[canonicalName(name)]
	return life.ctx, ok
}
