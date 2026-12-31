VERSION := $(shell tail -n 1 versions.txt)
ARCH ?= amd64

.PHONY: latest versioned build

latest: build
	docker build --build-arg TARGETARCH=$(ARCH) -t gcr.io/cloudark-kubeplus/platform-operator:latest artifacts/deployment

versioned: build
	docker build --build-arg TARGETARCH=$(ARCH) -t gcr.io/cloudark-kubeplus/platform-operator:$(VERSION) artifacts/deployment
	docker push gcr.io/cloudark-kubeplus/platform-operator:$(VERSION)

build:
	CGO_ENABLED=0 GOOS=linux GOARCH=$(ARCH) go build -o artifacts/deployment/platform-operator-$(ARCH)