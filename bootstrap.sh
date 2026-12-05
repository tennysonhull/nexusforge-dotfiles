#!/usr/bin/env bash
#
# ╭ NEXUS WORKBENCH: bootstrap (Debian)
#
# Establishes the small system foundation the `nexus` CLI needs, then hands
# over to `nexus sync`. Everything else is the CLI's job.
#
#   ./bootstrap.sh [--identity NAME] [--capabilities "common operator"] [--dry-run] [--yes]
#
# Capabilities: common (required), operator, secrets, containers. Each one
# beyond common is independent of the others.
#
# Runs as your normal user. sudo is used only for the apt commands printed
# before they run. Only missing packages are installed; nothing is upgraded.
# An existing ~/.config/nexus/host is authoritative and is never rewritten:
# --capabilities that disagree with it are refused, not ignored. To change
# what a host enables, edit that file, then rerun this script.
# It does not change the login shell, SSH, firewall or any other policy.
#
# Verified on Debian 13 under WSL, where the foundation was already present,
# and on Skyforge (Debian 13, amd64), a clean machine: there the privileged
# path ran for real and installed the packages, Doppler's repository and
# mise through Debian's extrepo. On Skyforge the four containers packages
# were installed by hand beforehand with --no-install-recommends (README:
# Containers); this script skips what is present, and left to itself it
# installs them with apt's default recommends.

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
# containers: rootless Podman from Debian. uidmap provides newuidmap and
# newgidmap, passt provides pasta (the default rootless network), and
# dbus-user-session lets Podman use the systemd cgroup manager.
CONTAINERS_PACKAGES=(podman uidmap passt dbus-user-session)
# secrets: the Doppler CLI, from Doppler's own apt repository. The repository
# is trusted through this one key only (signed-by), never globally. The key
# is downloaded as the normal user and must match the pinned checksum of the
# armored file before anything is installed with it.
#
# Key rotation: when Doppler reissues the key (fingerprint BD8F 51EC 1320 748C
# ED4E 6E3B DE2A 7741 A397 C129 today), verify the new one against
# https://docs.doppler.com/docs/install-cli and update BOTH checksums: the
# armored file as downloaded, and its dearmored form (gpg --dearmor).
DOPPLER_KEY_URL="https://packages.doppler.com/public/cli/gpg.DE2A7741A397C129.key"
DOPPLER_KEY_SHA256="7b9552d5da3f8c8706b77ecc41ea37b86f5242e2e2913d53de6caf8346140154"
DOPPLER_KEY_GPG_SHA256="d940528226d70bfdaa6a0a6e741a24d994e424836012fad86bd5c15d3fa1f9a4"
DOPPLER_KEYRING="/usr/share/keyrings/doppler-archive-keyring.asc"
DOPPLER_SOURCE="/etc/apt/sources.list.d/doppler-cli.list"
DOPPLER_REPO="https://packages.doppler.com/public/cli/deb/debian any-version main"
# An existing definition is accepted only in one of these two forms: the one
# this script writes (armored key) or Doppler's documented one (dearmored).
DOPPLER_APPROVED=(
  "deb [signed-by=/usr/share/keyrings/doppler-archive-keyring.asc] $DOPPLER_REPO"
  "deb [signed-by=/usr/share/keyrings/doppler-archive-keyring.gpg] $DOPPLER_REPO"
)
# Tests only (--apt-root DIR): APT files are read and written under DIR, are
# expected to belong to you instead of root, nothing is run with sudo, apt-get
# is not run at all, and the script stops after that step. It cannot be used
# to install a package, so it cannot bypass the checks below.
APT_ROOT=""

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
  --apt-root) # tests only, see APT_ROOT above
    [[ "$#" -ge 2 && "$2" == /?* && -d "$2" ]] || die "--apt-root needs an existing directory other than /"
    APT_ROOT="$(cd "$2" && pwd -P)"
    [[ "$APT_ROOT" != / ]] || die "--apt-root needs an existing directory other than /"
    shift 2
    ;;
  -h | --help)
    sed -n '3,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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

# ── Doppler's apt repository: only the approved definition is accepted ─
#
# Looks everywhere apt reads sources from (sources.list, *.list, *.sources).
# Commented-out text and files apt ignores (*.disabled, *.save, ...) do not
# count. Afterwards doppler_source names the one approved, active definition,
# or is empty when there is none. Anything else stops the script here,
# before anything is changed, whether or not doppler is already installed.

doppler_source=""
trusted_uid=0 trusted_name=root # --apt-root fixtures belong to you instead

shown() { printf '%s' "${1#"$APT_ROOT"}"; }

repo_refuse() {
  die "$1
Bootstrap accepts Doppler's apt repository only as exactly one of these lines,
in /etc/apt/sources.list or a .list file in /etc/apt/sources.list.d:
  ${DOPPLER_APPROVED[0]}
  ${DOPPLER_APPROVED[1]}
with the file and keyring owned by root and writable by no one else, and the
keyring matching the checksum pinned in bootstrap.sh. Correct or remove the
definition yourself, as root (Doppler's procedure:
https://docs.doppler.com/docs/install-cli), then rerun. Nothing was changed."
}

# Why apt's trust in this file could not be relied on, or nothing.
untrusted() { # path
  local p uid mode
  if [[ -L "$1" ]]; then
    printf '%s is a symbolic link' "$(shown "$1")"
    return 0
  fi
  if [[ ! -f "$1" ]]; then
    printf '%s is missing' "$(shown "$1")"
    return 0
  fi
  if [[ ! -r "$1" ]]; then
    printf '%s cannot be read' "$(shown "$1")"
    return 0
  fi
  for p in "$1" "$(dirname "$1")"; do
    read -r uid mode < <(stat -c '%u %a' "$p")
    if [[ "$uid" != "$trusted_uid" ]]; then
      printf '%s is not owned by %s' "$(shown "$p")" "$trusted_name"
      return 0
    fi
    if ((8#$mode & 8#022)); then
      printf '%s is writable by users other than its owner' "$(shown "$p")"
      return 0
    fi
  done
  return 0
}

check_doppler_repo() {
  local f line i keyring want reason files=() where=() lines=() words=()
  files=("$APT_ROOT/etc/apt/sources.list")
  for f in "$APT_ROOT"/etc/apt/sources.list.d/*; do
    case "$f" in *.list | *.sources) files+=("$f") ;; esac
  done
  for f in "${files[@]}"; do
    [[ -e "$f" ]] || continue
    [[ -r "$f" ]] || repo_refuse "$(shown "$f") cannot be read, so the Doppler repository cannot be verified."
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%%#*}" # apt ignores everything after '#'
      [[ "$line" == *packages.doppler.com* ]] || continue
      read -ra words <<<"$line"
      where+=("$f")
      lines+=("${words[*]}")
    done <"$f"
  done
  [[ "${#lines[@]}" -gt 0 ]] || return 0
  if [[ "${#lines[@]}" -gt 1 ]]; then
    reason="Doppler's apt repository is defined ${#lines[@]} times:"
    for i in "${!lines[@]}"; do reason+=$'\n'"  $(shown "${where[i]}"): ${lines[i]}"; done
    repo_refuse "$reason"
  fi
  f="${where[0]}" line="${lines[0]}"
  case "$f" in
  *.sources) repo_refuse "$(shown "$f") defines Doppler's repository in Deb822 form, which bootstrap does not verify." ;;
  esac
  [[ "$line" != *trusted=* ]] ||
    repo_refuse "$(shown "$f") overrides apt's signature checking for Doppler's repository: $line"
  keyring=""
  for i in "${DOPPLER_APPROVED[@]}"; do
    if [[ "$line" == "$i" ]]; then
      keyring="${line#*signed-by=}"
      keyring="${keyring%%]*}"
    fi
  done
  [[ -n "$keyring" ]] || repo_refuse "$(shown "$f") has an unexpected definition of Doppler's repository: $line"
  reason="$(untrusted "$f")"
  [[ -z "$reason" ]] || repo_refuse "Doppler's repository definition cannot be trusted: $reason."
  reason="$(untrusted "$APT_ROOT$keyring")"
  [[ -z "$reason" ]] || repo_refuse "Doppler's repository key cannot be trusted: $reason."
  case "$keyring" in
  *.asc) want="$DOPPLER_KEY_SHA256" ;;
  *) want="$DOPPLER_KEY_GPG_SHA256" ;;
  esac
  [[ "$(sha256sum <"$APT_ROOT$keyring" | cut -d' ' -f1)" == "$want" ]] ||
    repo_refuse "$keyring does not match the checksum pinned in bootstrap.sh. If Doppler has reissued
its key, follow the key rotation note at DOPPLER_KEY_SHA256 in bootstrap.sh."
  doppler_source="$(shown "$f")"
}

case " $capabilities " in
*" common "*) ;;
*) die "--capabilities must include 'common'" ;;
esac
for cap in $capabilities; do
  case "$cap" in
  common | operator | secrets | containers) ;;
  *) die "unknown capability '$cap' (known: common operator secrets containers)" ;;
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
case " $capabilities " in *" operator "*) FOUNDATION+=("${OPERATOR_PACKAGES[@]}") ;; esac
case " $capabilities " in *" containers "*) FOUNDATION+=("${CONTAINERS_PACKAGES[@]}") ;; esac
need_doppler=0 need_doppler_repo=0 want_doppler=0 stage=""
[[ -z "$APT_ROOT" ]] || trusted_uid="$(id -u)" trusted_name="you (--apt-root)"
case " $capabilities " in
*" secrets "*)
  want_doppler=1
  # Checked even when doppler is installed: an unexpected definition is
  # reported, never taken on trust.
  check_doppler_repo
  if ! installed doppler; then
    need_doppler=1
    if [[ -z "$doppler_source" ]]; then
      need_doppler_repo=1
      # Never overwrite something that is already there.
      for f in "$DOPPLER_SOURCE" "$DOPPLER_KEYRING"; do
        [[ ! -e "$APT_ROOT$f" && ! -L "$APT_ROOT$f" ]] ||
          repo_refuse "$f already exists but defines no active Doppler repository; bootstrap will not overwrite it."
      done
    fi
  fi
  ;;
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
if [[ "$need_doppler" -eq 1 ]]; then
  if [[ "$need_doppler_repo" -eq 1 ]]; then
    # Staged as the normal user in a private directory created just before
    # it is used (@STAGE@); root only copies the two verified files. @ROOT@
    # is empty except under --apt-root. Both are filled in per argument, so a
    # path with spaces stays one argument.
    commands+=("sudo install -m 0644 @STAGE@/key.asc @ROOT@$DOPPLER_KEYRING")
    commands+=("sudo install -m 0644 @STAGE@/doppler-cli.list @ROOT@$DOPPLER_SOURCE")
  fi
  commands+=("sudo apt-get update")
  commands+=("sudo apt-get install --no-upgrade -y doppler")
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
if [[ "$need_doppler_repo" -eq 1 ]]; then
  say "  doppler:    missing (its apt repository will be added, trusted by its own key only)"
elif [[ "$need_doppler" -eq 1 ]]; then
  say "  doppler:    missing (its apt repository is configured and verified: $doppler_source)"
elif [[ "$want_doppler" -eq 1 && -n "$doppler_source" ]]; then
  say "  doppler:    installed (repository verified: $doppler_source)"
elif [[ "$want_doppler" -eq 1 ]]; then
  say "  doppler:    installed (no Doppler apt repository is configured, so apt will not update it)"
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
  for c in "${commands[@]}"; do
    c="${c//@STAGE@/<private staging directory>}"
    say "    ${c//@ROOT@/$APT_ROOT}"
  done
fi

if [[ "$dry" -eq 1 ]]; then
  say ""
  say "Dry run: nothing was changed. Next would be: nexus sync"
  # A sync preview is only meaningful once the foundation and host file exist.
  if [[ "$need_mise" -eq 0 && "$need_doppler" -eq 0 && "${#missing[@]}" -eq 0 && "$write_host" -eq 0 ]]; then
    say ""
    exec "$NEXUS" sync --dry-run
  fi
  exit 0
fi

if [[ "${#commands[@]}" -gt 0 ]]; then
  # sudo is needed only here, when packages are actually missing.
  [[ -n "$APT_ROOT" ]] || command -v sudo >/dev/null 2>&1 ||
    die "sudo is not installed, and the commands above need root. Run them as root (without 'sudo'), then rerun this script as your normal user. Nothing was changed."
  if [[ "$yes" -ne 1 ]]; then
    [[ -t 0 ]] || die "refusing to run sudo without a terminal; rerun with --yes to confirm"
    reply=""
    read -r -p "Run them now? [y/N] " reply || true
    [[ "$reply" == [yY]* ]] || die "stopped; nothing was changed"
  fi
  if [[ "$need_doppler_repo" -eq 1 ]]; then
    # No root yet: fetch the key, and refuse it unless it is the pinned one.
    command -v curl >/dev/null 2>&1 || die "curl is needed to fetch Doppler's repository key: sudo apt-get install --no-upgrade curl, then rerun. Nothing was changed."
    # A new directory only this user can enter, so nobody else can swap the
    # files between the check below and root copying them.
    stage="$(mktemp -d "${TMPDIR:-/tmp}/nexus-bootstrap-doppler.XXXXXXXXXX")" ||
      die "could not create a private staging directory. Nothing was changed."
    trap 'rm -rf "$stage"' EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    [[ ! -L "$stage" && "$(stat -c '%u %a' "$stage")" == "$(id -u) 700" ]] ||
      die "the staging directory $stage is not private to you. Nothing was changed."
    curl -sLf --retry 3 --tlsv1.2 --proto '=https' "$DOPPLER_KEY_URL" -o "$stage/key.asc" ||
      die "could not download Doppler's repository key from $DOPPLER_KEY_URL. Nothing was changed."
    if [[ "$(sha256sum "$stage/key.asc" | cut -d' ' -f1)" != "$DOPPLER_KEY_SHA256" ]]; then
      die "Doppler's repository key does not match the checksum pinned in bootstrap.sh.
Doppler may have reissued the key (fingerprint BD8F 51EC 1320 748C ED4E 6E3B DE2A 7741 A397 C129):
verify it against https://docs.doppler.com/docs/install-cli and follow the key rotation note at
DOPPLER_KEY_SHA256 in bootstrap.sh, then rerun. Nothing was changed."
    fi
    printf '%s\n' "${DOPPLER_APPROVED[0]}" >"$stage/doppler-cli.list"
    say "→ Doppler repository key verified (sha256 ${DOPPLER_KEY_SHA256:0:16}…)"
  fi
  for c in "${commands[@]}"; do
    read -ra argv <<<"$c" # fixed strings built above: split on spaces only
    argv=("${argv[@]//@STAGE@/$stage}")
    argv=("${argv[@]//@ROOT@/$APT_ROOT}")
    if [[ -n "$APT_ROOT" ]]; then # fixtures: copy the files, never elevate, never run apt
      if [[ "$c" != "sudo install "* ]]; then
        say "→ not run (--apt-root): $c"
        continue
      fi
      argv=("${argv[@]:1}")
    fi
    say "→ ${argv[*]}"
    "${argv[@]}" || die "failed: ${argv[*]}   (fix the cause and rerun; completed steps are skipped next time)"
  done
  [[ "$need_doppler_repo" -eq 0 ]] || rm -rf "$stage" # the EXIT trap does not survive the exec below
fi
if [[ -n "$APT_ROOT" ]]; then
  say "--apt-root: stopping before the host file and sync"
  exit 0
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
