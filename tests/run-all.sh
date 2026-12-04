#!/usr/bin/env bash
#
# Run every Nexus check: static validation, then both test suites.
# Exits non-zero if any part fails; each part's exit status is reported.
#
#   tests/run-all.sh
#
# Static validation needs ShellCheck and shfmt, which are operator tools;
# where they are not installed that step fails instead of being skipped.

set -uo pipefail
cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." || exit 1

failed=()
run() { # label command...
  local label="$1"
  shift
  printf '\n── %s ──\n' "$label"
  if "$@"; then
    printf '   %s: ok\n' "$label"
  else
    printf '   %s: FAILED (exit %s)\n' "$label" "$?"
    failed+=("$label")
  fi
}

static() {
  local rc=0
  shellcheck -x bootstrap.sh tests/run-all.sh tests/smoke/*.sh packages/nexus/.local/bin/nexus lib/update.bash || rc=1
  shellcheck -e SC1091 -s bash packages/shell/.config/nexus/init.bash || rc=1
  shellcheck -s sh packages/shell/.config/nexus/interactive.sh packages/shell/.config/shell/prompt.sh \
    packages/starship/.config/starship/nexus-apply.sh || rc=1
  shfmt -d -i 2 bootstrap.sh tests/run-all.sh tests/smoke/*.sh packages/nexus/.local/bin/nexus lib/update.bash || rc=1
  zsh -n packages/shell/.config/nexus/init.zsh packages/zsh/.zshrc packages/zsh/.config/zsh/transient-prompt.zsh || rc=1
  python3 -m py_compile tests/nexus-cli-test.py tests/nexus-prompt-test.py || rc=1
  git config -f packages/git/.config/git/nexus.gitconfig --list >/dev/null || rc=1
  return "$rc"
}

run "static validation" static
run "prompt suite" python3 tests/nexus-prompt-test.py
run "cli suite" python3 tests/nexus-cli-test.py "$@"

printf '\n'
if [[ "${#failed[@]}" -gt 0 ]]; then
  printf 'FAILED: %s\n' "${failed[*]}"
  exit 1
fi
printf 'all checks passed\n'
