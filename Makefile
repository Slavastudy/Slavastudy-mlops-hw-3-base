CONFIG ?= baseline
CONCURRENCY ?= 4
EXPERIMENT ?= hw3
.PHONY: up health seed smoke test eval load down clean dev freeze
up health seed smoke test eval load down clean dev freeze:
	CONFIG="$(CONFIG)" CONCURRENCY="$(CONCURRENCY)" EXPERIMENT="$(EXPERIMENT)" bash scripts/hw.sh $@
