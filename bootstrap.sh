#!/usr/bin/env bash
#
# ╭ NEXUS WORKBENCH: bootstrap (Debian)
#
# Establishes the small system foundation the `nexus` CLI needs, then hands
# over to `nexus sync`. Everything else is the CLI's job.
#
#   ./bootstrap.sh [--identity NAME] [--dry-run] [--yes]
#
# Runs as your normal user. sudo is used only for the apt commands printed
# before they run. Only missing packages are installed; nothing is upgraded.
# It does not change the login shell, SSH, firewall or any other policy.
#
# Verified on Debian 13 under WSL, where the foundation is already present.
# The path that installs packages, and mise through Debian's extrepo, on a
# clean machine is implemented but NOT yet verified. Skyforge will be its
# first real run.

set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd -P)"
NEXUS="$REPO/packages/nexus/.local/bin/nexus"
HOST_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/nexus/host"

# apt owns the foundation. mise comes from its own signed repository, which
# Debian's `extrepo` package knows how to enable. mise downloads and unpacks
# tools itself (HTTPS, tar.gz), so curl and unzip are not needed.
FOUNDATION=(git stow zsh ca-certificates)

identity=""
dry=0
yes=0

say() { printf '%s\n' "$*"; }
die() {
  printf 'bootstrap: %s\n' "$*" >&2
  exit 1
}

while [[ "$#" -gt 0 ]]; do
  case "$1" in
  --identity)
    [[ "$#" -ge 2 ]] || die "--identity needs a name"
    identity="$2"
    shift 2
    ;;
  -n | --dry-run)
    dry=1
    shift
    ;;
  -y | --yes)
    yes=1
    shift
    ;;
  -h | --help)
    sed -n '3,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *) die "unknown option '$1' (see --help)" ;;
  esac
done

# ── Guards ────────────────────────────────────────────────────────────

[[ "$(id -u)" -ne 0 ]] || die "run as your normal user, not root; sudo is requested only for apt"

os_id=""
if [[ -r /etc/os-release ]]; then
  os_id="$(sed -n 's/^ID=//p' /etc/os-release | tr -d '"')"
fi
[[ "$os_id" == debian ]] || die "only Debian is supported so far (found: ${os_id:-unknown})"

# ── Plan ──────────────────────────────────────────────────────────────

installed() { dpkg-query -W -f='${db:Status-Abbrev}' "$1" 2>/dev/null | grep -q '^ii'; }

missing=()
for pkg in "${FOUNDATION[@]}"; do
  installed "$pkg" || missing+=("$pkg")
done

need_mise=0
command -v mise >/dev/null 2>&1 || need_mise=1

commands=()
if [[ "${#missing[@]}" -gt 0 ]]; then
  commands+=("sudo apt-get update")
  commands+=("sudo apt-get install --no-upgrade -y ${missing[*]}")
fi
if [[ "$need_mise" -eq 1 ]]; then
  commands+=("sudo apt-get install --no-upgrade -y extrepo")
  commands+=("sudo extrepo enable mise")
  commands+=("sudo apt-get update")
  commands+=("sudo apt-get install --no-upgrade -y mise")
fi

say "Nexus Workbench bootstrap"
say "  repository: $REPO"
if [[ "${#missing[@]}" -eq 0 ]]; then
  say "  foundation: present (${FOUNDATION[*]})"
else
  say "  foundation: missing ${missing[*]}"
fi
if [[ "$need_mise" -eq 1 ]]; then
  say "  mise:       missing (will be installed from its apt repository via extrepo)"
else
  say "  mise:       $(command -v mise)"
fi

# ── Host configuration ────────────────────────────────────────────────

write_host=0
if [[ -e "$HOST_FILE" ]]; then
  say "  host file:  $HOST_FILE (kept as is)"
  [[ -z "$identity" ]] || say "              --identity ignored: the existing file is authoritative"
elif [[ -n "$identity" ]]; then
  # The host file is authoritative, so it only ever gets a current name.
  if [[ "$identity" == factory ]]; then
    say "  note:       identity 'factory' was renamed; using 'skyforge'"
    identity="skyforge"
  fi
  sh "$REPO/packages/starship/.config/starship/nexus-apply.sh" --check "$identity" >/dev/null 2>&1 ||
    die "unknown identity '$identity' (list them: sh $REPO/packages/starship/.config/starship/nexus-apply.sh)"
  write_host=1
  say "  host file:  will be created with identity '$identity', capabilities 'common'"
else
  die "no host configuration yet: rerun with --identity NAME (for example wsl or skyforge)"
fi

# ── Apply ─────────────────────────────────────────────────────────────

if [[ "${#commands[@]}" -gt 0 ]]; then
  say ""
  say "These commands need elevated privileges:"
  for c in "${commands[@]}"; do say "    $c"; done
fi

if [[ "$dry" -eq 1 ]]; then
  say ""
  say "Dry run: nothing was changed. Next would be: nexus sync"
  # A sync preview is only meaningful once the foundation and host file exist.
  if [[ "$need_mise" -eq 0 && "${#missing[@]}" -eq 0 && "$write_host" -eq 0 ]]; then
    say ""
    exec "$NEXUS" sync --dry-run
  fi
  exit 0
fi

if [[ "${#commands[@]}" -gt 0 ]]; then
  # sudo is needed only here, when packages are actually missing.
  command -v sudo >/dev/null 2>&1 ||
    die "sudo is not installed, and the commands above need root. Run them as root (without 'sudo'), then rerun this script as your normal user. Nothing was changed."
  if [[ "$yes" -ne 1 ]]; then
    [[ -t 0 ]] || die "refusing to run sudo without a terminal; rerun with --yes to confirm"
    reply=""
    read -r -p "Run them now? [y/N] " reply || true
    [[ "$reply" == [yY]* ]] || die "stopped; nothing was changed"
  fi
  for c in "${commands[@]}"; do
    say "→ $c"
    # shellcheck disable=SC2086  # the commands are fixed strings built above
    $c || die "failed: $c   (fix the cause and rerun; completed steps are skipped next time)"
  done
fi

if [[ "$write_host" -eq 1 ]]; then
  mkdir -p "$(dirname "$HOST_FILE")"
  {
    printf '# Nexus Workbench host configuration.\n'
    printf '# Machine-local and authoritative for this host; not part of the repository.\n'
    printf '# Read by the nexus CLI (parsed, never executed).\n\n'
    printf 'identity = %s\n' "$identity"
    printf 'capabilities = common\n'
  } >"$HOST_FILE"
  say "→ wrote $HOST_FILE"
fi

say ""
exec "$NEXUS" sync
