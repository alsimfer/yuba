.PHONY: setup build-frontend demo demo-large serve hub diagram diff links scenario verify prove remote corpus bar-tofu bar-layout bars check dist binary clean

RESOURCES ?= 120
REGIONS ?= 2
SERVICES ?= 4
SEED ?= 42
DIR ?= build/demo/demo-$(RESOURCES)
OUT ?= build/yuba-diagram.html
PORT ?= 8765
FETCH ?= 0
N ?= 1
BINARY ?= yuba-$(shell uname -s | tr A-Z a-z)-$(subst aarch64,arm64,$(subst x86_64,amd64,$(shell uname -m)))
CORPUS_DIR ?=

FETCH_FLAG := $(if $(filter 1 true yes,$(FETCH)),--fetch,)

setup:
	uv sync --extra dev
	npm --prefix frontend install
	npm --prefix frontend run build

build-frontend:
	npm --prefix frontend run build

demo: build-frontend
	uv run python -m yuba_verify.bars demo --out-dir build/demo --resources $(RESOURCES) --regions $(REGIONS) --services $(SERVICES) --seed $(SEED)

demo-large: build-frontend
	uv run python -m yuba_verify.bars demo --out-dir build/demo --resources 2000 --regions 3 --services 8 --seed $(SEED)

serve: build-frontend
	@if [ ! -d "$(DIR)" ]; then uv run python -m yuba_verify.bars demo --out-dir build/demo --resources $(RESOURCES) --regions $(REGIONS) --services $(SERVICES) --seed $(SEED); fi
	uv run yuba serve "$(DIR)" --port $(PORT) $(FETCH_FLAG)

hub: build-frontend
	uv run yuba serve --port $(PORT)

diagram: build-frontend
	uv run yuba diagram "$(DIR)" -o "$(OUT)" $(FETCH_FLAG) --validate

diff: build-frontend
	uv run yuba diff "$(BEFORE)" "$(AFTER)" -o "$(OUT)" $(FETCH_FLAG)

links:
	uv run yuba links "$(DIR)" $(FETCH_FLAG)

scenario: build-frontend
	uv run python -m yuba_verify.bars scenario $(N) --out-dir build/scenarios

bar-tofu:
	uv run python -m yuba_verify.bars bar-tofu --seed $(SEED)

bar-layout:
	npm --prefix frontend run bench

bars: bar-tofu bar-layout

prove:
	uv run python -m yuba_verify.bars prove

remote:
	uv run python -m yuba_verify.bars remote

corpus: build-frontend
	@test -n "$(CORPUS_DIR)" || { echo "usage: make corpus CORPUS_DIR=path/to/tf" >&2; exit 2; }
	uv run python -m yuba_verify.bars corpus --corpus-dir "$(CORPUS_DIR)" --out-dir build/corpus

verify: check bar-tofu bar-layout prove remote

check: build-frontend
	uv run ruff check src tests
	uv run mypy src
	uv run pytest -q
	npm --prefix frontend test

dist: build-frontend
	rm -rf dist
	uv build

binary: build-frontend
	uv run --group binary pyinstaller --onefile --noconfirm --clean --name "$(BINARY)" \
		--distpath dist --workpath build/pyinstaller --specpath build/pyinstaller --paths src --copy-metadata yuba \
		--add-data "$(CURDIR)/src/yuba/assets:yuba/assets" \
		--add-data "$(CURDIR)/src/yuba/templates:yuba/templates" \
		--add-data "$(CURDIR)/src/yuba/rules:yuba/rules" \
		src/yuba/__main__.py

clean:
	rm -rf build dist .pytest_cache .mypy_cache .ruff_cache
