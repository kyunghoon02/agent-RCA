//go:build !linux

package main

import (
	"errors"
	"os"
)

func lockSpoolDirectory(_ string) (*os.File, error) {
	return nil, errors.New("discovery disk spool requires Linux")
}
