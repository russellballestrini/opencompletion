# Makefile for OpenCompletion
#
# Every target runs through venv/bin/python so a bare `make test` on a fresh
# checkout, a developer shell & GitHub Actions all run our same tools. CI
# (.github/workflows/test.yml) calls these targets and nothing else; it runs
# as parallel jobs what `make ci` & `make coverage-check` run in sequence.

.PHONY: help
help:
	@echo "OpenCompletion"
	@echo "=============="
	@echo ""
	@echo "Setup:"
	@echo "  venv                 - Create venv/ & install app + test dependencies"
	@echo "  init-db              - Create database tables (needs vars.sh)"
	@echo "  upgrade-db           - Apply database migrations (flask db upgrade; needs vars.sh)"
	@echo ""
	@echo "Tests (no network, no API keys):"
	@echo "  test                 - Unit, integration, functional & YAML validation"
	@echo "  test-unit            - tests/unit/"
	@echo "  test-integration     - tests/integration/"
	@echo "  test-functional      - tests/functional/ (pages, auth, streaming, games)"
	@echo "  test-functional-a-m  - Half of tests/functional/ (CI runs both halves side by side)"
	@echo "  test-functional-n-z  - Its other half"
	@echo "  test-ui              - Page contract: shared shell, mobile, honest copy"
	@echo "  test-validator       - YAML validator tests"
	@echo "  test-yaml-loading    - YAML loading/parsing tests"
	@echo "  test-activity-flows  - Activity flow tests"
	@echo "  test-battleship      - Battleship modes, Jev Reasoner & game flow"
	@echo "  test-guarded-ai      - research/guarded_ai.py tests"
	@echo "  test-multiple-files  - Integration tests across every activity file"
	@echo "  validate-yaml        - Validate every YAML file in research/"
	@echo "  activity-walk        - Play every activity with dice, no model: crashes, raw names, dead ends"
	@echo ""
	@echo "Lint & CI:"
	@echo "  lint                 - black --check & flake8 (syntax, undefined & unused names)"
	@echo "  format               - black the tree"
	@echo "  ci                   - lint + test: what GitHub Actions checks, one stage after another"
	@echo ""
	@echo "Quality reports (in reports/):"
	@echo "  quality              - Coverage, cyclomatic complexity & CRAP"
	@echo "  coverage             - Terminal, HTML, JSON & XML coverage"
	@echo "  coverage-check       - Fail below our 82% coverage floor (CI: coverage-unit, -integration,"
	@echo "                         -functional-a-m, -functional-n-z side by side, then coverage-combine)"
	@echo "  cc                   - Function complexity, ranked text & JSON"
	@echo "  crap                 - Fresh coverage plus ranked CRAP risk"
	@echo "  Override PYTHON, REPORT_DIR, TEST_PATHS or COVERAGE_MIN as needed"
	@echo "  CRAP uses statement coverage: CC squared * (1 - coverage)^3 + CC"
	@echo ""
	@echo "Machine learning & games (network where noted):"
	@echo "  classifier-check     - Smoke test our classifier model (network)"
	@echo "  backfill-titles      - Title untitled rooms for our sidebars (network)"
	@echo "  backfill-blobs       - Move base64 images inside messages into our blob store"
	@echo "  chain-check          - Verify every room's hash chain, deleted rooms' too (fails on any break)"
	@echo "  harvest              - Our tool calls' repair evidence as lane files + a report (instance/harvest/)"
	@echo "  jev-bench            - Self-play Jev Reasoner's probability grid (no network)"
	@echo "  arena                - Every battleship mode plays every other (network)"
	@echo "  test-artifact        - Compile C on a code executor & run the binary (network)"
	@echo ""
	@echo "Cleanup:"
	@echo "  clean                - Remove caches & compiled files"
	@echo "  clean-all            - clean, then remove venv/"

# ============================================================================
# SETUP
# ============================================================================

# venv/.installed is rebuilt whenever a requirements file changes, so a
# pulled dependency lands on the next make without a manual reinstall.
.PHONY: venv dev-setup
venv: venv/.installed
dev-setup: venv/.installed

# Supply chain (ticket #121): installs run from hash-locked files
# (--require-hashes). requirements*.txt hold loose specs; `make lock`
# regenerates the *.lock files. requirements-test.lock covers app + test deps.
venv/.installed: requirements-pip.lock requirements-test.lock
	@echo "🚀 Preparing venv/..."
	test -d venv || python3 -m venv venv
	venv/bin/pip install --require-hashes -r requirements-pip.lock
	venv/bin/pip install --require-hashes -r requirements-test.lock
	venv/bin/python venv_prune.py requirements-pip.lock requirements-test.lock
	touch venv/.installed

PY_MIN ?= 3.11
UV_COMPILE = UV_SYSTEM_CERTS=true uv pip compile --universal --generate-hashes --upgrade --python-version $(PY_MIN)

.PHONY: lock
lock:
	$(UV_COMPILE) -o requirements-pip.lock requirements-pip.txt
	$(UV_COMPILE) -o requirements-test.lock requirements.txt requirements-test.txt
	$(UV_COMPILE) -o requirements.lock -c requirements-test.lock requirements.txt
	$(UV_COMPILE) -o requirements-lint.lock requirements-lint.txt

.PHONY: init-db
init-db: venv
	@echo "🗄️ Initializing database tables..."
	@if [ -f vars.sh ]; then \
		. ./vars.sh && OPENCOMPLETION_SKIP_MODEL_MAP=1 venv/bin/python init_db.py && \
		echo "✅ Database tables created successfully"; \
	else \
		echo "❌ Error: vars.sh not found. Please create it from vars.sh.sample"; \
		exit 1; \
	fi

.PHONY: upgrade-db
upgrade-db: venv
	@echo "🗄️ Applying database migrations..."
	@if [ -f vars.sh ]; then \
		. ./vars.sh && OPENCOMPLETION_SKIP_MODEL_MAP=1 FLASK_APP=app.py venv/bin/flask db upgrade && \
		echo "✅ Database is at our newest migration"; \
	else \
		echo "❌ Error: vars.sh not found. Please create it from vars.sh.sample"; \
		exit 1; \
	fi

# ============================================================================
# TESTS
# ============================================================================

.PHONY: test
test: test-unit test-integration test-functional validate-yaml
	@echo "🎉 All tests passed"

.PHONY: test-unit
test-unit: venv
	@echo "🔬 Running unit tests..."
	venv/bin/python -m pytest tests/unit/ --durations=25

.PHONY: test-integration
test-integration: venv
	@echo "🔗 Running integration tests..."
	venv/bin/python -m pytest tests/integration/ --durations=25

.PHONY: test-functional
test-functional: venv
	@echo "⚡ Running functional tests..."
	venv/bin/python -m pytest tests/functional/ --durations=25

# CI splits our slowest stage in two so its halves run side by side
# (.github/workflows/test.yml). Shell globs, so every tests/functional/test_*.py
# lands in exactly one half & a new file needs no list kept: a-m here,
# everything else below.
.PHONY: test-functional-a-m
test-functional-a-m: venv
	@echo "⚡ Running functional tests, files a-m..."
	venv/bin/python -m pytest tests/functional/test_[a-m]*.py --durations=25

.PHONY: test-functional-n-z
test-functional-n-z: venv
	@echo "⚡ Running functional tests, files n-z..."
	venv/bin/python -m pytest tests/functional/test_[!a-m]*.py --durations=25

.PHONY: test-ui
test-ui: venv
	@echo "📱 Running page contract tests..."
	venv/bin/python -m pytest tests/functional/test_ui_contract.py tests/functional/test_home.py tests/functional/test_auth_ui_regressions.py tests/functional/test_tools_ui.py tests/functional/test_notices_ui.py tests/functional/test_edit_ui.py tests/functional/test_versions_ui.py tests/functional/test_verify_ui.py tests/functional/test_composer_ui.py tests/functional/test_activities_ui.py tests/functional/test_undo_delete_ui.py tests/functional/test_room_remove_ui.py tests/functional/test_stop_ui.py tests/functional/test_walk_ui.py tests/functional/test_live_reply_ui.py tests/functional/test_activity_choices_ui.py tests/functional/test_name_step_ui.py tests/functional/test_steer_aside_ui.py --durations=25

.PHONY: test-validator
test-validator: venv
	@echo "📋 Running YAML validator tests..."
	venv/bin/python -m pytest tests/unit/test_activity_yaml_validator.py

.PHONY: test-yaml-loading
test-yaml-loading: venv
	@echo "📄 Running YAML loading/parsing tests..."
	venv/bin/python -m pytest tests/unit/test_yaml_loading.py

.PHONY: test-activity-flows
test-activity-flows: venv
	@echo "🔄 Running activity flow tests..."
	venv/bin/python -m pytest tests/functional/test_activity_flows.py

.PHONY: test-battleship
test-battleship: venv
	@echo "🚢 Running battleship tests..."
	venv/bin/python -m pytest tests/unit/test_battleship_modes.py tests/unit/test_jev_hunter.py tests/functional/test_battleship_pre_script.py tests/functional/test_battleship_game_flow.py

.PHONY: test-guarded-ai
test-guarded-ai: venv
	@echo "🛡️ Running guarded_ai.py tests..."
	venv/bin/python -m pytest tests/unit/test_guarded_ai_functions.py tests/functional/test_guarded_ai.py

.PHONY: test-multiple-files
test-multiple-files: venv
	@echo "📁 Running integration tests across all activity files..."
	venv/bin/python -m pytest tests/integration/test_multiple_activities.py

.PHONY: validate-yaml
validate-yaml: venv
	@echo "📋 Validating all YAML files..."
	venv/bin/python activity_yaml_validator.py research/*.yaml

.PHONY: activity-walk
activity-walk: venv
	@echo "Walking every activity with dice (no model): scripts run, every bucket taken..."
	MPLBACKEND=Agg venv/bin/python activity_walk.py research/activity*.yaml

# ============================================================================
# LINT & CI
# ============================================================================

# black's excludes live in pyproject.toml, flake8's in .flake8.
.PHONY: lint
lint: venv
	@echo "🔍 Linting code..."
	venv/bin/black --check .
	venv/bin/flake8 . --count --select=E9,F63,F7,F82,F401,F811,F841 --show-source --statistics

.PHONY: format
format: venv
	@echo "🎨 Formatting code..."
	venv/bin/black .

.PHONY: ci
ci: lint test
	@echo "🚀 CI passed: lint, unit, integration, functional & YAML validation"

# ============================================================================
# QUALITY REPORTS
# ============================================================================

# Production-only metrics.
PYTHON ?= venv/bin/python
REPORT_DIR ?= reports
QUALITY_SOURCES := activity.py activity_engine.py activity_gallery.py activity_grading.py activity_walk.py activity_utils.py activity_yaml_validator.py app.py auth.py battleship_arena.py battleship_modes.py blob_store.py chain.py classifier.py db_migrate.py fade.py gevent_asyncio.py init_db.py jev_hunter.py models.py repetition_guard.py research/guarded_ai.py routes/__init__.py routes/accounts.py routes/code.py routes/files.py routes/pages.py routes/rooms.py routes/sandbox_proxy.py routes/speech.py routes/status.py throttle.py tools/__init__.py tools/browser.py tools/loop.py tools/oversight.py tools/policy.py tools/sandbox.py tools/web_fetch.py
TEST_PATHS ?= tests/
COVERAGE_MIN ?= 0

.PHONY: quality-setup test-cov coverage coverage-check coverage-unit coverage-integration coverage-functional-a-m coverage-functional-n-z coverage-combine cc crap quality
quality-setup: venv

test-cov: coverage
coverage: venv
	@mkdir -p $(REPORT_DIR)
	COVERAGE_FILE=$(REPORT_DIR)/.coverage $(PYTHON) -m pytest $(TEST_PATHS) --cov --cov-config=.coveragerc --cov-report=term-missing --cov-report=html:$(REPORT_DIR)/htmlcov --cov-report=json:$(REPORT_DIR)/coverage.json --cov-report=xml:$(REPORT_DIR)/coverage.xml --cov-fail-under=$(COVERAGE_MIN)

# CI's floor: fails when coverage of our own code (vendored un.py excluded,
# see .coveragerc) drops below 82%. It was 59.7% on 2026-09-24 & 58% the
# floor; on 2026-11-01 .coveragerc began counting tools/, blob_store &
# the other modules it had left out (73.25% with them), & the floor rose
# to 73%. On 2026-11-02, with the activity engine's tests & the engine
# itself (activity_engine.py) counted, 83.19%: the floor is 82%, a point
# below, so a little untested code doesn't fail CI. Raise the number as
# tests land, never lower it.
coverage-check: venv
	venv/bin/python -m pytest tests/ -q --durations=25 --cov --cov-config=.coveragerc --cov-report=term --cov-fail-under=82

# CI measures that same floor in four parts run side by side, each leaving
# its data in reports/coverage-parts/, then coverage-combine adds them up &
# applies our floor: same tests, same .coveragerc, same 82%. --precision=2
# because `coverage report` rounds before it compares (81.5 would pass as 82).
coverage-unit: venv
	@mkdir -p reports/coverage-parts
	COVERAGE_FILE=reports/coverage-parts/.coverage.unit venv/bin/python -m pytest tests/unit/ -q --durations=25 --cov --cov-config=.coveragerc --cov-report=

coverage-integration: venv
	@mkdir -p reports/coverage-parts
	COVERAGE_FILE=reports/coverage-parts/.coverage.integration venv/bin/python -m pytest tests/integration/ -q --durations=25 --cov --cov-config=.coveragerc --cov-report=

coverage-functional-a-m: venv
	@mkdir -p reports/coverage-parts
	COVERAGE_FILE=reports/coverage-parts/.coverage.functional-a-m venv/bin/python -m pytest tests/functional/test_[a-m]*.py -q --durations=25 --cov --cov-config=.coveragerc --cov-report=

coverage-functional-n-z: venv
	@mkdir -p reports/coverage-parts
	COVERAGE_FILE=reports/coverage-parts/.coverage.functional-n-z venv/bin/python -m pytest tests/functional/test_[!a-m]*.py -q --durations=25 --cov --cov-config=.coveragerc --cov-report=

coverage-combine: venv
	test -f reports/coverage-parts/.coverage.unit
	test -f reports/coverage-parts/.coverage.integration
	test -f reports/coverage-parts/.coverage.functional-a-m
	test -f reports/coverage-parts/.coverage.functional-n-z
	COVERAGE_FILE=reports/.coverage venv/bin/python -m coverage combine --keep --rcfile=.coveragerc reports/coverage-parts
	COVERAGE_FILE=reports/.coverage venv/bin/python -m coverage report --rcfile=.coveragerc --precision=2 --fail-under=82

cc: venv
	$(PYTHON) quality_report.py $(QUALITY_SOURCES) --output $(REPORT_DIR)/cc

# Always regenerate coverage; shared prerequisite runs once even with make -j.
crap: coverage
	$(PYTHON) quality_report.py $(QUALITY_SOURCES) --coverage $(REPORT_DIR)/coverage.json --output $(REPORT_DIR)/crap

quality: cc crap

# ============================================================================
# CLEANUP
# ============================================================================

.PHONY: clean
clean:
	@echo "🧹 Cleaning generated files..."
	find . -path ./venv -prune -o -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -path ./venv -prune -o -name "*.py[co]" -delete 2>/dev/null || true
	find . -path ./venv -prune -o -name "*~" -delete 2>/dev/null || true
	rm -rf .pytest_cache/ htmlcov/ .coverage reports/

.PHONY: clean-cache
clean-cache: clean

.PHONY: clean-all
clean-all: clean
	@echo "💣 Removing virtual environment..."
	rm -rf venv

# ============================================================================
# CODE EXECUTOR API TESTING
# ============================================================================

# Test artifact retrieval - compile C code, get base64 binary, decode and test execution
# URL can be overridden: make test-artifact URL=https://code.ai.unturf.com
.PHONY: test-artifact
test-artifact:
	$(eval URL ?= http://127.0.0.1:8080)
	@set -e; \
	TMP_DIR=$$(mktemp -d); \
	trap 'rm -rf "$$TMP_DIR"' EXIT; \
	echo "=========================================="; \
	echo "Testing Binary Artifact Retrieval"; \
	echo "=========================================="; \
	echo "API: $(URL)"; \
	echo ""; \
	echo "Step 1: Compiling C code and retrieving base64 binary..."; \
	curl -fsS -X POST "$(URL)/execute" \
		-H "Content-Type: application/json" \
		-d '{"language": "c", "code": "#include <stdio.h>\nint main() { printf(\"Hello from artifact!\\n\"); return 0; }", "return_artifact": true}' \
		-o "$$TMP_DIR/response.json"; \
	jq -er '.stdout.artifact.data' "$$TMP_DIR/response.json" > "$$TMP_DIR/artifact.b64"; \
	echo "✓ Base64 artifact saved to $$TMP_DIR/artifact.b64"; \
	echo "  Size: $$(wc -c < "$$TMP_DIR/artifact.b64") bytes (base64)"; \
	echo ""; \
	echo "Step 2: Decoding base64 to binary..."; \
	base64 -d "$$TMP_DIR/artifact.b64" > "$$TMP_DIR/artifact_binary"; \
	chmod +x "$$TMP_DIR/artifact_binary"; \
	echo "✓ Binary decoded to $$TMP_DIR/artifact_binary"; \
	echo "  Size: $$(wc -c < "$$TMP_DIR/artifact_binary") bytes (ELF binary)"; \
	echo ""; \
	echo "Step 3: Verifying ELF binary..."; \
	file "$$TMP_DIR/artifact_binary"; \
	echo ""; \
	echo "Step 4: Executing binary..."; \
	"$$TMP_DIR/artifact_binary"; \
	echo ""; \
	echo "✓ Artifact test complete!"

# Smoke test a classifier model (a decision endpoint, see classifier.py):
# lists each instance's models & asks one sample categorization. The key
# never leaves the request builder.
.PHONY: classifier-check
classifier-check: venv
	@echo "🧭 Checking our classifier model..."
	venv/bin/python classifier.py

# Title every untitled room that holds a conversation (network: a chat model)
.PHONY: chain-check
chain-check: venv
	@echo "🔗 Verifying every room's hash chain (deleted rooms' too)..."
	@if [ -f vars.sh ]; then \
		. ./vars.sh && OPENCOMPLETION_SKIP_MODEL_MAP=1 venv/bin/python app.py --chain-check; \
	else \
		echo "❌ Error: vars.sh not found. Please create it from vars.sh.sample"; \
		exit 1; \
	fi

# Our tool calls' repair evidence, from every reply's tool trail (no network)
.PHONY: harvest
harvest: venv
	@echo "⛏️  Harvesting our tool-call repair evidence..."
	@if [ -f vars.sh ]; then \
		. ./vars.sh && OPENCOMPLETION_SKIP_MODEL_MAP=1 venv/bin/python app.py --harvest; \
	else \
		echo "❌ Error: vars.sh not found. Please create it from vars.sh.sample"; \
		exit 1; \
	fi

.PHONY: backfill-blobs
backfill-blobs: venv
	@echo "🗄️  Moving base64 images in messages into our blob store..."
	@if [ -f vars.sh ]; then \
		. ./vars.sh && OPENCOMPLETION_SKIP_MODEL_MAP=1 venv/bin/python app.py --backfill-blobs; \
	else \
		echo "❌ Error: vars.sh not found. Please create it from vars.sh.sample"; \
		exit 1; \
	fi

.PHONY: backfill-titles
backfill-titles: venv
	@echo "🏷️  Titling untitled rooms..."
	venv/bin/python app.py --backfill-titles

# Self-play benchmark of Jev Reasoner's exact placement-density grid
# (jev_hunter.py), grid only, no network: mean shots to sink a random fleet.
.PHONY: jev-bench
jev-bench: venv
	@echo "🎯 Self-playing Jev Reasoner's grid..."
	OPENCOMPLETION_CLASSIFIER=off venv/bin/python jev_hunter.py 200 0

# Round robin of every battleship admiral (battleship_arena.py): 10 games
# per pair plus solo clears, one JSON of results & a text table. The two
# model-backed modes use MODEL_1 & the classifier from the environment;
# source vars.sh first for the real thing.
.PHONY: arena
arena: venv
	@echo "⚓ Running our battleship arena..."
	PYTHONUNBUFFERED=1 venv/bin/python battleship_arena.py --games 10 --seed 0 --out arena_results.json
