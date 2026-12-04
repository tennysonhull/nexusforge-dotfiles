#!/usr/bin/env bash
#
# ╭ NEXUS WORKBENCH: bootstrap (Debian)
#
# Establishes the small system foundation the `nexus` CLI needs, then hands
# over to `nexus sync`. Everything else is the CLI's job.
#
#   ./bootstrap.sh [--identity NAME] [--capabilities "common operator"] [--dry-run] [--yes]
#
# Runs as your normal user. sudo is used only for the apt commands printed
# before they run. Only missing packages are installed; nothing is upgraded.
# An existing ~/.config/nexus/host is authoritative and is never rewritten:
# --capabilities that disagree with it are refused, not ignored. To change
# what a host enables, edit that file, then rerun this script.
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
# Added when the host enables the operator capability: a compiler for
# Tree-sitter parsers and editor plugins, tmux, ncdu. Keep in step with
# capability_apt in the nexus CLI.
OPERATOR_PACKAGES=(build-essential tmux ncdu)

identity=""
capabilities="common"
capabilities_given=0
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
  --capabilities)
    [[ "$#" -ge 2 ]] || die "--capabilities needs a value, for example \"common operator\""
    capabilities="$2"
    capabilities_given=1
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
    sed -n '3,21p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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

case " $capabilities " in
*" common "*) ;;
*) die "--capabilities must include 'common'" ;;
esac
for cap in $capabilities; do
  case "$cap" in
  common | operator) ;;
  *) die "unknown capability '$cap' (known: common operator)" ;;
  esac
done
# An existing host file is authoritative for what this host enables. A
# request that disagrees with it stops here, before anything is planned.
capabilities_agree=0
if [[ -r "$HOST_FILE" ]]; then
  existing="$(sed -n 's/^[[:space:]]*capabilities[[:space:]]*=[[:space:]]*//p' "$HOST_FILE" | head -n 1)"
  if [[ "$capabilities_given" -eq 1 ]]; then
    # shellcheck disable=SC2086  # word splitting is the point: compare as sets
    if [[ "$(printf '%s\n' $capabilities | sort -u)" != "$(printf '%s\n' $existing | sort -u)" ]]; then
      die "--capabilities \"$capabilities\" conflicts with $HOST_FILE, which says \"$existing\".
The host file is authoritative and bootstrap never rewrites it. To change this
host, edit its 'capabilities =' line, then rerun bootstrap.sh without
--capabilities (it installs any packages the new selection needs and syncs).
Nothing was changed."
    fi
    capabilities_agree=1
  fi
  capabilities="$existing"
fi
case " $capabilities " in
*" operator "*) FOUNDATION+=("${OPERATOR_PACKAGES[@]}") ;;
esac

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
  [[ "$capabilities_agree" -eq 0 ]] || say "              --capabilities agrees with it: $capabilities"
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
  say "  host file:  will be created with identity '$identity', capabilities '$capabilities'"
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
    printf 'capabilities = %s\n' "$capabilities"
  } >"$HOST_FILE"
  say "→ wrote $HOST_FILE"
fi

say ""
exec "$NEXUS" sync
