//go:build darwin || linux

package main

import (
	"os"
	"syscall"
)

func lockList(f *os.File) bool {
	return syscall.Flock(int(f.Fd()), syscall.LOCK_EX) == nil
}
