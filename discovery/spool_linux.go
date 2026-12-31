package main

import (
	"fmt"
	"os"
	"syscall"
)

func lockSpoolDirectory(path string) (*os.File, error) {
	dir, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(dir.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = dir.Close()
		return nil, fmt.Errorf("lock discovery spool directory: %w", err)
	}
	return dir, nil
}
