package main

import (
	"os"

	"golang.org/x/sys/windows"
)

func lockList(f *os.File) bool {
	return windows.LockFileEx(windows.Handle(f.Fd()), windows.LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, &windows.Overlapped{}) == nil
}
