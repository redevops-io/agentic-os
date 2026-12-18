# Convenience targets for the community suite: thin wrappers around ./suite.sh (see README.md).
PROFILES ?= workflows

up:
	./suite.sh up $(PROFILES)

status verify down:
	./suite.sh $@

reset:
	./suite.sh reset --yes

.PHONY: up status verify down reset
