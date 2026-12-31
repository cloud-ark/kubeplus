VERSION := $(shell tail -n 1 versions.txt)
ARCH ?= amd64

.PHONY: latest versioned build

latest: build
	docker build --no-cache --build-arg TARGETARCH=$(ARCH) -t gcr.io/cloudark-kubeplus/helm-pod:latest .

versioned: build
	docker build --build-arg TARGETARCH=$(ARCH) -t gcr.io/cloudark-kubeplus/helm-pod:$(VERSION) .
	docker push gcr.io/cloudark-kubeplus/helm-pod:$(VERSION)

build:
	GO111MODULE=on CGO_ENABLED=0 GOOS=linux GOARCH=$(ARCH) go build -o helm-pod-$(ARCH)