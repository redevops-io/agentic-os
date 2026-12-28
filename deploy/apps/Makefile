# Convenience targets for the community suite: thin wrappers around ./suite.sh (see README.md).
PROFILES ?= workflows

up:
	./suite.sh up $(PROFILES)

status verify down:
	./suite.sh $@

# reset deletes ALL data of this installation: it runs only as `make reset CONFIRM=yes`
reset:
	@[ "$(CONFIRM)" = yes ] || { echo "make reset deletes every container, volume and key of this installation; run: make reset CONFIRM=yes"; exit 1; }
	./suite.sh reset --yes

.PHONY: up status verify down reset
