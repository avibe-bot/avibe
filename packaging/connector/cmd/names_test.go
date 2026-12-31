package main

import (
	"strings"
	"testing"
)

const firstList = `{"ingress":[{"hostname":"one.example.org","service":"http://127.0.0.1:6000"},{"hostname":"two.example.org","service":"http://localhost:5123","originRequest":{}},{"hostname":"avibe-send-123.invalid","service":"http_status:404"},{"service":"http_status:404"}],"warp-routing":{"enabled":false},"originRequest":{}}`

func TestNameLifetime(t *testing.T) {
	var table nameTable
	if _, ok := table.lookup("one.example.org"); ok {
		t.Fatal("initial state")
	}
	if v, err := table.replace(0, []byte(firstList)); v != 0 || err != nil {
		t.Fatal(v, err)
	}
	one, ok := table.lookup("ONE.example.org:443")
	if !ok {
		t.Fatal("missing first name")
	}
	two, ok := table.lookup("two.example.org")
	if !ok {
		t.Fatal("missing second name")
	}
	for _, host := range []string{"one.example.org:5000", "unknown.example.org", "avibe-send-123.invalid", "one.example.org.", "localhost", "one.example.org:443:80"} {
		if _, ok := table.lookup(host); ok {
			t.Errorf("unexpected name: %q", host)
		}
	}
	closed := strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1)
	if v, err := table.replace(3, []byte(closed)); v != 3 || err != nil {
		t.Fatal(v, err)
	}
	if one.Err() == nil || two.Err() != nil {
		t.Fatal("did not close only the removed name")
	}
	for _, version := range []int32{2, 3} {
		table.replace(version, []byte(firstList))
		if _, ok := table.lookup("one.example.org"); ok {
			t.Fatal("replayed document reopened name")
		}
	}
	table.replace(4, []byte(firstList))
	if next, ok := table.lookup("one.example.org"); !ok || next.Err() != nil || next == one {
		t.Fatal("expected new lifetime")
	}
}

func TestReplaceInvalidDocument(t *testing.T) {
	for _, raw := range []string{
		"", "{}", "null", firstList + "{}", firstList[:len(firstList)-1], strings.Repeat(" ", maxDocument) + firstList,
		strings.Replace(firstList, `"enabled":false`, `"enabled":true`, 1),
		strings.Replace(firstList, `"hostname"`, `"hostname":"closed.example.org","host\u006eame"`, 1),
		strings.Replace(firstList, `"service"`, `"path":"/","service"`, 1),
		strings.Replace(firstList, `"originRequest":{}`, `"originRequest":{"timeout":3}`, 1),
		strings.Replace(firstList, `"hostname"`, `"Hostname"`, 1),
		strings.Replace(firstList, `"ingress"`, `"ingress":[],"ingress"`, 1),
		strings.Replace(firstList, `"ingress"`, `"opaque":true,"ingress"`, 1),
		strings.Replace(firstList, "one.example.org", "*.example.org", 1),
		strings.Replace(firstList, "two.example.org", "ONE.example.org", 1),
		strings.ReplaceAll(firstList, "http_status:404", "http_status:200"),
	} {
		var table nameTable
		table.replace(1, []byte(firstList))
		old, ok := table.lookup("two.example.org")
		if !ok {
			t.Fatal("missing control")
		}
		if _, err := table.replace(2, []byte(raw)); err == nil || old.Err() == nil {
			t.Errorf("did not retire document: %.120q", raw)
		}
		if _, ok := table.lookup("one.example.org"); ok {
			t.Fatal("retained name")
		}
	}
}

func TestRetryUnreadableRevision(t *testing.T) {
	var table nameTable
	if v, err := table.replace(1, nil); err == nil || v != -1 || table.received {
		t.Fatal("unreadable first list was acknowledged", v, err)
	}
	table.replace(0, []byte(firstList))
	if _, ok := table.lookup("one.example.org"); ok {
		t.Fatal("older snapshot opened a name")
	}
	table.replace(1, []byte(firstList))
	one, ok := table.lookup("one.example.org")
	if !ok || !table.received {
		t.Fatal("valid retry failed")
	}
	if v, err := table.replace(3, nil); err == nil || v != 1 || table.received || one.Err() == nil {
		t.Fatal("unreadable next list was acknowledged", v, err)
	}
	table.replace(2, []byte(firstList))
	if _, ok := table.lookup("one.example.org"); ok {
		t.Fatal("intermediate snapshot opened a name")
	}
	closed := strings.Replace(firstList, "http://127.0.0.1:6000", "http_status:404", 1)
	table.replace(3, []byte(closed))
	if _, ok := table.lookup("two.example.org"); !ok {
		t.Fatal("next valid revision did not recover")
	}
	for _, version := range []int32{-1, 3} {
		table.replace(version, nil)
		if _, ok := table.lookup("two.example.org"); ok || table.received {
			t.Fatal("incomplete update did not close all names")
		}
		table.replace(3, []byte(firstList))
		if _, ok := table.lookup("two.example.org"); !ok {
			t.Fatal("lost complete revision on retry")
		}
		if _, ok := table.lookup("one.example.org"); ok {
			t.Fatal("same revision reopened a closed name")
		}
	}
}

func TestReservedNames(t *testing.T) {
	for _, name := range []string{"Management.argotunnel.com", "management.fed.argotunnel.com", "avibe-send-123.invalid"} {
		var table nameTable
		raw := strings.Replace(firstList, "one.example.org", name, 1)
		table.replace(1, []byte(raw))
		if _, ok := table.lookup(name + ":443"); ok {
			t.Error("unexpected name", name)
		}
	}
}

func TestNameServiceGrammar(t *testing.T) {
	for _, value := range []string{"http_status:200", "http_status:404", "http://127.0.0.1:0", "http://127.0.0.1:65536", "http://[::1]/", "https://localhost", "unix:/home/example", "http://127.0.0.1:80/path", "http://example.org:80", "http://localhost:80@elsewhere"} {
		var table nameTable
		raw := strings.Replace(firstList, "http://127.0.0.1:6000", value, 1)
		_, err := table.replace(1, []byte(raw))
		if value == "http_status:404" && err != nil || value != "http_status:404" && err != unsupportedService {
			t.Fatalf("unexpected result for %q: %v", value, err)
		}
		if _, ok := table.lookup("one.example.org"); ok {
			t.Errorf("open: %q", value)
		}
		if _, ok := table.lookup("two.example.org"); !ok {
			t.Errorf("closed unrelated name: %q", value)
		}
	}
}
