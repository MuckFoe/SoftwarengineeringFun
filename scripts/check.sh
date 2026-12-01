#!/usr/bin/env bash
# Full suite: lint, format, type check, secret scan, tests. Stops at the first failure.
# Usage: scripts/check.sh   (from any directory)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GITLEAKS="${GITLEAKS:-$(command -v gitleaks || echo "$HOME/.local/bin/gitleaks")}"

step() { printf '\n==> %s\n' "$*"; }

# Python lives in backend/ plus, once they exist, runner/, sandbox/ and playground/.
# All of it is held to backend/pyproject.toml's ruff settings.
py_paths=(.)
for d in runner sandbox playground; do
  [[ -d "$ROOT/$d" ]] && py_paths+=("../$d")
done

step "ruff check"
(cd "$ROOT/backend" && uv run ruff check --config pyproject.toml "${py_paths[@]}")

step "ruff format --check"
(cd "$ROOT/backend" && uv run ruff format --check --config pyproject.toml "${py_paths[@]}")

step "biome ci"
(cd "$ROOT/frontend" && npx --no-install biome ci .)

step "tsc --noEmit"
(cd "$ROOT/frontend" && npx --no-install tsc --noEmit)

step "frontend build"
(cd "$ROOT/frontend" && npx --no-install vite build)

step "no Apple assets (self-test, then frontend/dist and keycloak-theme)"
"$ROOT/scripts/check-no-apple-assets.sh" --self-test
"$ROOT/scripts/check-no-apple-assets.sh"

step "Keycloak theme tokens match the app's (self-test, then the tree)"
"$ROOT/scripts/check-theme-tokens.sh" --self-test
"$ROOT/scripts/check-theme-tokens.sh"

step "gitleaks (git history)"
"$GITLEAKS" git --no-banner --redact "$ROOT"

step "gitleaks (working tree: tracked and untracked, minus .gitignore'd)"
# `gitleaks git` only sees commits, and `gitleaks dir` ignores .gitignore and would scan
# node_modules/.venv/dist. So copy exactly the files git would consider into a scratch dir.
scan_dir="$(mktemp -d)"
trap 'rm -rf "$scan_dir"' EXIT
(
  cd "$ROOT"
  git ls-files -z --cached --others --exclude-standard |
    while IFS= read -r -d '' f; do if [[ -f "$f" ]]; then printf '%s\0' "$f"; fi; done |
    tar --null -T - -cf - | tar -xf - -C "$scan_dir"
)
(cd "$scan_dir" && "$GITLEAKS" dir --no-banner --redact .)

step "test services (docker-compose.test.yml)"
# A throwaway password unless the caller supplies one. Never a literal (constitution rule 7).
# If it differs from a running stack's, compose recreates the container (its data is tmpfs).
if [[ -z "${TEST_DB_PASSWORD:-}" ]]; then
  TEST_DB_PASSWORD="$(openssl rand -hex 16)"
fi
export TEST_DB_PASSWORD
if [[ -z "${TEST_KEYCLOAK_ADMIN_PASSWORD:-}" ]]; then
  TEST_KEYCLOAK_ADMIN_PASSWORD="$(openssl rand -hex 16)"
fi
export TEST_KEYCLOAK_ADMIN_PASSWORD
"$ROOT/scripts/playground-test-keys.sh"
# --build so a changed runner/ is rebuilt rather than a stale image reused.
docker compose -f "$ROOT/docker-compose.test.yml" up -d --build --wait

# The playground's tests share nothing with the others but Postgres (a database per module) and
# are run beside them, to keep the gate short. Those that use Keycloak stay with the others: its
# fixtures rotate one client's secret.
playground_tests=()
while IFS= read -r f; do playground_tests+=("$f"); done < <(
  cd "$ROOT/backend" && grep -LE "login_as|keycloak" tests/*/test_playground*.py
)
playground_log="$(mktemp)"
trap 'rm -rf "$scan_dir" "$playground_log"' EXIT
(cd "$ROOT/backend" && uv run pytest "${playground_tests[@]}") >"$playground_log" 2>&1 &
playground_pid=$!

step "pytest (all but the playground's)"
pytest_ok=1
(cd "$ROOT/backend" && uv run pytest "${playground_tests[@]/#/--ignore=}") || pytest_ok=0

step "pytest (the playground's, run meanwhile)"
wait "$playground_pid" || pytest_ok=0
cat "$playground_log"
if [[ "$pytest_ok" != 1 ]]; then exit 1; fi  # bash 3.2 does not stop at a bare [[ ]]

step "vitest"
(cd "$ROOT/frontend" && npx --no-install vitest run)

if [[ -d "$ROOT/e2e" ]]; then
  step "playwright"
  (cd "$ROOT/e2e" && npx --no-install playwright test)
fi

step "all checks passed"
