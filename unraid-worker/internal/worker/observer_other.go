//go:build !linux

package worker

import "errors"

func systemObserver(observerConfig) (Observer, error) {
	return nil, errors.New("read-only system observation requires Linux")
}
