VERSION ?= 0.2.0
LDFLAGS := -s -w -X github.com/kainotomo/ph-agent-hub/remote/internal/version.Version=$(VERSION)

.PHONY: build test race vet fmt e2e dist clean

build:
	CGO_ENABLED=0 go build -trimpath -ldflags "$(LDFLAGS)" -o bin/phub-remote ./cmd/phub-remote

test:
	go test ./...

race:
	go test -race ./...

vet:
	go vet ./...

fmt:
	@gofmt -l ./cmd ./internal ./e2e

e2e:
	go test -tags=e2e ./e2e/...

dist:
	mkdir -p dist
	CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/phub-remote-linux-amd64 ./cmd/phub-remote
	CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/phub-remote-linux-arm64 ./cmd/phub-remote
	cd dist && sha256sum phub-remote-linux-amd64 phub-remote-linux-arm64 > SHA256SUMS
	# The hub reads VERSION to decide whether the remote helper is current
	# (Issue #697); keep it next to the artifacts.
	printf '%s\n' "$(VERSION)" > dist/VERSION
	ls -l dist/VERSION dist/SHA256SUMS dist/phub-remote-linux-*

clean:
	rm -rf bin dist coverage.out
