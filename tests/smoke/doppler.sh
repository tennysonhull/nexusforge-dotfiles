#!/usr/bin/env bash
#
# ╭ NEXUS WORKBENCH: Doppler smoke test (explicit, not part of run-all.sh)
#
# Proves, with one synthetic secret in one dedicated project, that this
# machine can authenticate to Doppler, reach an explicitly selected project
# and config, and inject a secret into a child process, and that the fetch
# really came from Doppler rather than from a local fallback file.
#
#   tests/smoke/doppler.sh [--container]
#   tests/smoke/doppler.sh --read-only [--container] [--expect SHA256]
#
#   --container   also pass the value to a disposable rootless Podman
#                 container (needs the containers capability to be working)
#   --read-only   for a host without your personal login (Skyforge): writes
#                 nothing, and uses a temporary read-only service token that
#                 you type or pipe in (see "Read-only mode" below)
#   --expect      read-only mode: the fingerprint the write test printed on
#                 WSL; the value retrieved here must have the same one
#
# The target is fixed: project nexus-b2-smoke, config dev, secret
# NEXUS_B2_CANARY. It cannot be changed. Before writing, the test checks
# that this is exactly the project and config it reaches, and refuses to go
# on if the config holds any name besides the canary and Doppler's own
# DOPPLER_PROJECT, DOPPLER_CONFIG and DOPPLER_ENVIRONMENT.
#
# Credential: your personal login at the root scope (/), and nothing else.
# Every doppler call passes --scope / (a token that `doppler setup` scoped
# to the current directory is never picked up) and --no-read-env (no
# DOPPLER_* variable is consulted). Logged in only somewhere else, or with
# a service token, the test stops before writing. The project must exist:
#
#   doppler login                              (on WSL, your admin host)
#   doppler projects create nexus-b2-smoke
#
# Each run REPLACES the canary with a fresh random value, then checks that
# the value it gets back is that one: a value that did not exist a moment
# ago cannot have come from a cache. The value is generated here, sent on
# stdin, compared by checksum inside the child process, and never printed,
# passed as an argument or written to a file by this script. Use it only
# with a project that holds nothing but this canary.
#
# Read-only mode. Same fixed target, no write. On WSL, create a short-lived
# read-only service token for it, and revoke it when the test is done:
#
#   doppler configs tokens create skyforge-smoke --project nexus-b2-smoke \
#     --config dev --access read --max-age 1h --plain
#   doppler configs tokens revoke --project nexus-b2-smoke --config dev TOKEN
#
# The token is read from standard input (typed without echo at a terminal)
# and is given to doppler only in that process's environment: it is in no
# argument, no file and no keyring. A service token decides the project and
# config by itself, whatever --project and --config say, so none are passed:
# the test asks Doppler which project and config the token reaches and stops
# unless they are the fixed target and hold only the canary.
#
# Two processes, two environments. `doppler run` is the trusted injection
# process: it holds the token, and whatever it starts directly inherits that
# token plus Doppler's reserved DOPPLER_PROJECT, DOPPLER_CONFIG and
# DOPPLER_ENVIRONMENT, which it always adds. The workload is never started
# directly. It is started through a small sanitizing step that keeps only
# the canary and a short list of ordinary variables (PATH, HOME, locale,
# terminal, the user session) and drops everything else, so neither the
# token nor any DOPPLER_* name reaches it. The test shows both sides.
#
# The CLI's state lives in a private temporary directory. The CLI writes its
# usual small settings file there (.doppler.yaml); the test requires that
# file to hold no credential, that nothing else exists (fetches use
# --no-fallback, so no fallback copy), that ~/.doppler is as it was, and
# that the directory is gone at the end, also after a failure or a signal.
# The canary's value never enters this script: child processes check its
# shape and print only its checksum.
# shellcheck disable=SC2015  # ok() always succeeds, so "test && ok || bad" is a real if-else here
set +x # never trace: the canary value passes through variables below
set -uo pipefail

readonly PROJECT="nexus-b2-smoke" CONFIG="dev" NAME="NEXUS_B2_CANARY"
IMAGE="docker.io/library/busybox:1.37"
container=0 read_only=0 expect=""
while [[ "$#" -gt 0 ]]; do
  case "$1" in
  --container) container=1 ;;
  --read-only) read_only=1 ;;
  --expect)
    expect="${2:-}"
    [[ "$expect" =~ ^[0-9a-f]{64}$ ]] || {
      echo "--expect needs the 64-character fingerprint printed by the write test" >&2
      exit 2
    }
    shift
    ;;
  --project | --config)
    echo "$1: the target is fixed to $PROJECT / $CONFIG; it cannot be pointed elsewhere" >&2
    exit 2
    ;;
  -h | --help)
    sed -n '3,72p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *)
    echo "unknown option: $1" >&2
    exit 2
    ;;
  esac
  shift
done
if [[ -n "$expect" && "$read_only" -eq 0 ]]; then
  echo "--expect belongs to --read-only" >&2
  exit 2
fi

pass=0
failed=()
ok() {
  pass=$((pass + 1))
  printf '  PASS  %s\n' "$1"
}
bad() {
  failed+=("$1")
  printf '  FAIL  %s\n' "$1"
  [[ -n "${2:-}" ]] && printf '        %s\n' "${2//$'\n'/$'\n'        }"
}
info() { printf '        %s\n' "$1"; }

command -v doppler >/dev/null || {
  echo "doppler is not installed" >&2
  exit 2
}
command -v jq >/dev/null || {
  echo "jq is needed to check the target (it is a Nexus common tool)" >&2
  exit 2
}
if [[ -n "${DOPPLER_TOKEN:-}" ]]; then
  echo "DOPPLER_TOKEN is set in this shell; unset it first. The write test uses your personal login, and --read-only takes its token on standard input." >&2
  exit 2
fi
if [[ -n "${NEXUS_B2_CANARY+x}" ]]; then
  echo "$NAME is already in this shell's environment; refusing to run." >&2
  exit 2
fi

# Every doppler call uses the root-scope login only (see the top of this file)
# and names the project and config itself. The version check is not this
# test's business.
DP=(doppler --no-check-version --no-read-env --scope /)
dp() { "${DP[@]}" "$@"; }
scope=(--project "$PROJECT" --config "$CONFIG")
transcript="" # everything doppler printed, searched for the value at the end
capture() {   # runs a command, records its output, returns its status
  local out rc
  out="$("$@" 2>&1)"
  rc=$?
  transcript+="$out"$'\n'
  LAST="$out"
  return "$rc"
}
# shellcheck disable=SC2016  # $NEXUS_B2_CANARY must expand in the child, not here
CHILD='printf %s "$NEXUS_B2_CANARY" | sha256sum | cut -d" " -f1'

# ── Read-only mode ──────────────────────────────────────────────────────────
# What the workload and the container run: the value stays inside them.
# Output: its checksum, whether it has the shape the write test gives it, and
# how many DOPPLER_* variables (the token among them) the process can see.
# shellcheck disable=SC2016
RO_CHILD='v="$NEXUS_B2_CANARY"; h="${v#nexus-b2-}"; f=ok; [ "$h" != "$v" ] && [ "${#h}" -eq 48 ] || f=bad; case "$h" in *[!0-9a-f]*) f=bad ;; esac; printf "%s %s %s\n" "$(printf %s "$v" | sha256sum | cut -d" " -f1)" "$f" "$(env | grep -c "^DOPPLER_")"'
# Names only, never values.
RO_DOPPLER_NAMES='env | sed -n "s/^\(DOPPLER_[A-Za-z0-9_]*\)=.*/\1/p" | sort | tr "\n" " "'
RO_ALL_NAMES='env | sed -n "s/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p" | sort | tr "\n" " "'
# The boundary between the injection process and the workload: everything
# not on this list is removed from the environment, then the workload is
# exec'd. The canary's value is copied by the kernel, never written out.
RO_KEEP="PATH HOME USER LOGNAME LANG LC_ALL TERM TMPDIR XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS $NAME"
# shellcheck disable=SC2016
RO_SANITIZE='keep=" $1 "; shift; for n in $(compgen -e); do [[ "$keep" == *" $n "* ]] || unset "$n"; done; exec "$@"'

# shellcheck disable=SC2329,SC2012  # helpers are called through capture; ls -lAR is only fingerprinted
read_only_mode() {
  local token home_before kind got names n unexpected=() line sum="" shape last had_image=0 # state and cname stay global: the exit trap needs them
  if [[ -t 0 ]]; then
    printf 'Temporary read-only service token for %s / %s (not shown): ' "$PROJECT" "$CONFIG" >&2
    IFS= read -rs token
    printf '\n' >&2
  else
    IFS= read -r token || true
  fi
  if [[ "$token" != dp.st.* || "$token" == *[[:space:]]* ]]; then
    unset token
    echo "no service token on standard input (it starts with dp.st.). A personal or other token is refused." >&2
    exit 2
  fi
  # No DOPPLER_* variable of this shell reaches the CLI; the token is added
  # for each doppler process alone, below.
  for n in $(compgen -v DOPPLER_); do unset "$n"; done
  state="$(mktemp -d "${TMPDIR:-/tmp}/nexus-b2-smoke-ro.XXXXXX")" || exit 2
  cname="nexus-b2-smoke-secret-ro"
  # shellcheck disable=SC2317  # also runs from the trap
  ro_cleanup() {
    [[ "$container" -eq 1 ]] && command -v podman >/dev/null && podman rm -f "$cname" >/dev/null 2>&1
    rm -rf "$state"
  }
  trap ro_cleanup EXIT
  trap 'exit 130' INT TERM HUP
  home_before="$(ls -lAR --time-style=full-iso "$HOME/.doppler" 2>/dev/null | sha256sum)"
  ro() { DOPPLER_TOKEN="$token" doppler --no-check-version --config-dir "$state" "$@"; }
  # inject: what doppler run starts directly (the injection side).
  # workload: the same, through the sanitizing step (the workload side).
  inject() { ro run --no-fallback --only-secrets "$NAME" -- "$@"; }
  workload() { inject bash -c "$RO_SANITIZE" nexus-workload "$RO_KEEP" "$@"; }
  ro_stop() {
    printf '\n%s passed, %s failed · read-only · stopped before retrieving the value\n' "$pass" "${#failed[@]}"
    exit 1
  }

  echo "1. Installation"
  capture ro --version && ok "doppler runs: $LAST" || bad "doppler does not run" "$LAST"

  echo "2. The supplied credential"
  if ! capture ro me --json; then
    bad "Doppler does not accept the supplied token" "expired, revoked or mistyped (doppler me failed; its output is not shown)"
    ro_stop
  fi
  kind="$(jq -r '.type // empty' <<<"$LAST" 2>/dev/null)"
  if [[ "$kind" == cli || "$kind" == personal ]]; then
    bad "the supplied credential is a personal one (type: $kind)" "use a service token of $PROJECT / $CONFIG"
    ro_stop
  fi
  ok "Doppler accepts the supplied service token (type: ${kind:-not reported}); it was read from standard input"
  info "its access level is not tested (that would mean trying to write): create it with --access read"

  echo "3. Target $PROJECT / $CONFIG"
  # No --project or --config: a service token reaches its own config only.
  # These two are Doppler's own descriptive names, not secrets of the project.
  got=""
  capture ro secrets get DOPPLER_PROJECT DOPPLER_CONFIG --json &&
    got="$(jq -r '"\(.DOPPLER_PROJECT.computed // "")/\(.DOPPLER_CONFIG.computed // "")"' <<<"$LAST" 2>/dev/null)"
  if [[ "$got" == "$PROJECT/$CONFIG" ]]; then
    ok "the token reaches exactly $PROJECT / $CONFIG (asked of Doppler, not assumed from flags)"
  else
    bad "the token does not reach $PROJECT / $CONFIG" "it reaches: ${got:-unknown}"
    ro_stop
  fi
  if ! capture ro secrets --only-names --json || ! names="$(jq -r 'keys[]' <<<"$LAST" 2>/dev/null)"; then
    bad "could not list the secret names the token can read"
    ro_stop
  fi
  while IFS= read -r n; do
    case "$n" in
    "" | "$NAME" | DOPPLER_PROJECT | DOPPLER_CONFIG | DOPPLER_ENVIRONMENT) ;;
    *) unexpected+=("$n") ;;
    esac
  done <<<"$names"
  if [[ "${#unexpected[@]}" -ne 0 ]]; then
    bad "the token can read other secrets, so this is not the dedicated test config" "unexpected names: ${unexpected[*]}"
    ro_stop
  fi
  if ! grep -qx "$NAME" <<<"$names"; then
    bad "$NAME does not exist yet" "run the write test once on WSL: tests/smoke/doppler.sh"
    ro_stop
  fi
  ok "the token can read $NAME and nothing else besides Doppler's reserved DOPPLER_* names (names only requested)"

  echo "4. The injection process and the workload"
  # What doppler run hands to whatever it starts directly: names only.
  local seen extra=() has_token=no
  if capture inject sh -c "$RO_DOPPLER_NAMES"; then
    seen="$(tail -n 1 <<<"$LAST")"
    for n in $seen; do
      case "$n" in
      DOPPLER_TOKEN) has_token=yes ;;
      DOPPLER_PROJECT | DOPPLER_CONFIG | DOPPLER_ENVIRONMENT) ;;
      *) extra+=("$n") ;;
      esac
    done
    info "doppler run's direct child sees: ${seen:-no DOPPLER_* names}"
    info "  credential DOPPLER_TOKEN: $has_token (inherited from doppler's own environment) · the rest is Doppler's reserved metadata"
    [[ "${#extra[@]}" -eq 0 ]] && ok "on the injection side there is nothing beyond the token and Doppler's three reserved names" ||
      bad "doppler run handed on DOPPLER_* names that are neither the token nor reserved metadata" "${extra[*]}"
  else
    bad "doppler run could not start a child process" "(output withheld)"
  fi
  # The sanitized workload: its whole environment, names only.
  if capture workload sh -c "$RO_ALL_NAMES"; then
    seen="$(tail -n 1 <<<"$LAST")"
    extra=()
    for n in $seen; do
      case " $RO_KEEP PWD OLDPWD SHLVL _ " in *" $n "*) ;; *) extra+=("$n") ;; esac
    done
    [[ " $seen " == *" $NAME "* && "${#extra[@]}" -eq 0 ]] &&
      ok "the workload's environment holds $NAME and ordinary variables only: no DOPPLER_TOKEN, no DOPPLER_* metadata, nothing else" ||
      bad "the workload's environment is not what the sanitizing step allows" "unexpected: ${extra[*]:-none} · $NAME present: $([[ " $seen " == *" $NAME "* ]] && echo yes || echo no)"
  else
    bad "the sanitized workload could not be started" "(output withheld)"
  fi

  echo "5. Retrieval into the workload, fetched remotely"
  if capture workload sh -c "$RO_CHILD" && line="$(tail -n 1 <<<"$LAST")" && [[ "$line" =~ ^[0-9a-f]{64}\ (ok|bad)\ [0-9]+$ ]]; then
    read -r sum shape n <<<"$line"
    ok "doppler run --no-fallback gave the workload $NAME, and only that was requested"
    [[ "$shape" == ok ]] && ok "the value has the shape the write test gives it (checked inside the workload, never printed)" ||
      bad "the value does not look like the write test's synthetic value"
    [[ "$n" == 0 ]] && ok "the workload saw no DOPPLER_* variable" || bad "the workload could see $n DOPPLER_* variable(s)"
    if [[ -n "$expect" ]]; then
      [[ "$sum" == "$expect" ]] && ok "its fingerprint is the one the write test printed on WSL (--expect)" ||
        bad "its fingerprint differs from --expect" "retrieved: $sum"$'\n'"the canary changes on every run of the write test"
    else
      info "fingerprint (sha256 of the value): $sum · compare with the write test's, or pass it as --expect"
    fi
  else
    bad "the workload did not receive $NAME" "(doppler run failed; output withheld)"
  fi
  [[ -z "${NEXUS_B2_CANARY+x}" ]] && ok "the value is not in this shell's environment" || bad "the value leaked into this shell's environment"
  if HTTPS_PROXY=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9 capture workload sh -c "$RO_CHILD"; then
    bad "with Doppler unreachable the fetch still succeeded: this does not prove a remote fetch"
  else
    ok "with Doppler unreachable the same fetch fails: it was a real remote fetch, and no fallback exists"
  fi

  if [[ "$container" -eq 1 ]]; then
    echo "6. Into a rootless container"
    if ! command -v podman >/dev/null; then
      bad "podman is not installed"
    else
      podman image exists "$IMAGE" 2>/dev/null && had_image=1
      # podman is the workload here, so it starts sanitized. `--env NAME` (no
      # value) copies that one variable from podman's own environment: the
      # value is in no argument, and nothing else is copied.
      if capture workload podman run --rm --name "$cname" --env "$NAME" "$IMAGE" sh -c "$RO_CHILD" &&
        last="$(tail -n 1 <<<"$LAST")" && [[ "$last" =~ ^[0-9a-f]{64}\ (ok|bad)\ [0-9]+$ ]]; then
        [[ "${last%% *}" == "$sum" && "$last" == *" ok "* ]] &&
          ok "the container process received the same value as the workload (checksums compared)" ||
          bad "the container did not receive the same value"
        [[ "${last##* }" == 0 ]] && ok "no DOPPLER_* variable, so no token, reached the container" ||
          bad "DOPPLER_* variables are visible inside the container" "${last##* }"
      else
        bad "doppler run + podman run failed" "(output withheld)"
      fi
      podman rm -f "$cname" >/dev/null 2>&1
      [[ -z "$(podman ps -a --filter "name=^$cname\$" --format '{{.Names}}' 2>/dev/null)" ]] && ok "the disposable container was removed" ||
        bad "the disposable container is still there"
      if [[ "$had_image" -eq 0 ]]; then podman rmi "$IMAGE" >/dev/null 2>&1; fi
    fi
  fi

  echo "Last. Nothing kept, nothing printed"
  # The CLI's temporary state: private, and holding at most its settings
  # file, which must carry no credential. Checked before it is removed.
  local f other=() leaked=() settings="$state/.doppler.yaml"
  [[ "$(stat -c '%u %a' "$state" 2>/dev/null)" == "$(id -u) 700" ]] && ok "the CLI's temporary state is a private directory (yours, mode 700)" ||
    bad "the CLI's temporary state is not private" "$(stat -c '%U %a' "$state" 2>&1)"
  while IFS= read -r f; do
    [[ -n "$f" ]] || continue
    [[ "$f" == "$settings" ]] || other+=("${f#"$state"/}")
    # Compared inside the shell: the token is in no command's arguments.
    [[ "$(cat "$f" 2>/dev/null)" != *"$token"* ]] || leaked+=("${f#"$state"/}")
  done < <(find "$state" -mindepth 1 2>/dev/null)
  if [[ "${#other[@]}" -eq 0 ]]; then
    ok "it holds no fallback copy and nothing else besides the CLI's settings file$([[ -e "$settings" ]] || echo ' (not even that)')"
  else
    bad "the CLI left unexpected files in its temporary state (a fallback copy?)" "${other[*]}"
  fi
  if [[ "${#leaked[@]}" -eq 0 ]] && ! grep -Eqs '(^|[[:space:]])token:|dp\.[a-z]+\.' "$settings"; then
    ok "the settings file holds no credential: not the supplied token, no token entry of any kind"
  else
    bad "the CLI stored a credential in its temporary state" "in: ${leaked[*]:-.doppler.yaml (a token entry)} · contents not shown"
  fi
  [[ "$(ls -lAR --time-style=full-iso "$HOME/.doppler" 2>/dev/null | sha256sum)" == "$home_before" ]] &&
    ok "your own Doppler directory is as it was$([[ -e "$HOME/.doppler" ]] || echo ' (there is none)')" || bad "your own Doppler directory changed during the test"
  ro_cleanup
  [[ ! -e "$state" ]] && ok "the temporary state is removed (the same cleanup runs after a failure or a signal)" ||
    bad "the temporary state could not be removed" "$state"
  if [[ "$transcript" != *"$token"* ]] && ! grep -Eq 'nexus-b2-[0-9a-f]{48}' <<<"$transcript"; then
    ok "neither the token nor the value appears in the output of any command this test ran"
  else
    bad "the token or the value appeared in command output (not shown here)"
  fi
  unset token

  printf '\n%s passed, %s failed · read-only · project %s, config %s, secret %s\n' "$pass" "${#failed[@]}" "$PROJECT" "$CONFIG" "$NAME"
  [[ "${#failed[@]}" -eq 0 ]]
}
if [[ "$read_only" -eq 1 ]]; then
  read_only_mode
  exit
fi

echo "1. Installation"
capture dp --version && ok "doppler runs: $LAST" || bad "doppler does not run" "$LAST"

stop() { # nothing has been written when this is called
  printf '\n%s passed, %s failed · stopped before writing anything\n' "$pass" "${#failed[@]}"
  exit 1
}

echo "2. Authentication"
if ! capture dp me --json; then
  bad "not authenticated at the root scope" "run: doppler login   (it logs in at / by default)"
  stop
fi
kind="$(jq -r '.type // empty' <<<"$LAST" 2>/dev/null)"
if [[ "$kind" == cli ]]; then
  ok "authenticated with a personal CLI login from the root scope / (doppler me; its output is not shown)"
else
  bad "the root-scope credential is not a personal CLI login (type: ${kind:-unknown})" "this write test runs only with your own login"
  stop
fi

echo "3. Target $PROJECT / $CONFIG"
got_project="" got_config=""
capture dp projects get "$PROJECT" --json && got_project="$(jq -r '.id // empty' <<<"$LAST" 2>/dev/null)"
capture dp configs get "$CONFIG" --project "$PROJECT" --json &&
  got_config="$(jq -r '"\(.project // "")/\(.name // "")"' <<<"$LAST" 2>/dev/null)"
if [[ "$got_project" == "$PROJECT" && "$got_config" == "$PROJECT/$CONFIG" ]]; then
  ok "the project and config reached are exactly $PROJECT / $CONFIG"
else
  bad "could not establish that the target is $PROJECT / $CONFIG" "project: ${got_project:-unknown}, config: ${got_config:-unknown}"$'\n'"create it once: doppler projects create $PROJECT"
  stop
fi
# Names only: the values are never requested.
if ! capture dp secrets "${scope[@]}" --only-names --json || ! names="$(jq -r 'keys[]' <<<"$LAST" 2>/dev/null)"; then
  bad "could not list the secret names of $PROJECT / $CONFIG"
  stop
fi
unexpected=()
while IFS= read -r n; do
  case "$n" in
  "" | "$NAME" | DOPPLER_PROJECT | DOPPLER_CONFIG | DOPPLER_ENVIRONMENT) ;;
  *) unexpected+=("$n") ;;
  esac
done <<<"$names"
if [[ "${#unexpected[@]}" -eq 0 ]]; then
  ok "the config holds no secret names besides $NAME and Doppler's reserved DOPPLER_* names"
else
  bad "the config holds other secrets, so this is not a dedicated test config" "unexpected names: ${unexpected[*]}"
  stop
fi

echo "4. A fresh synthetic value"
value="nexus-b2-$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
expected="$(printf %s "$value" | sha256sum | cut -d' ' -f1)"
if printf %s "$value" | capture dp secrets set "$NAME" "${scope[@]}" --silent; then
  ok "set $NAME to a new random value (sent on stdin, not as an argument)"
else
  bad "could not set $NAME" "$LAST"
fi

echo "5. Injection into a child process, fetched remotely"
if capture dp run "${scope[@]}" --no-fallback --only-secrets "$NAME" -- sh -c "$CHILD" && [[ "$LAST" == "$expected" ]]; then
  ok "doppler run --no-fallback gave the child exactly the value set a moment ago (compared by checksum)"
else
  bad "the child did not receive the expected value" "(checksums differ, or doppler run failed)"
fi
[[ -z "${NEXUS_B2_CANARY+x}" ]] && ok "the value is not in this shell's environment afterwards" ||
  bad "the value leaked into this shell's environment"
if capture sh -c "$CHILD" && [[ "$LAST" != "$expected" ]]; then
  ok "a process started without doppler run does not have it"
else
  bad "a process outside doppler run has the value"
fi

echo "6. Remote fetch versus fallback"
# An unreachable proxy stands in for "Doppler cannot be reached".
offline=(env HTTPS_PROXY=http://127.0.0.1:9 https_proxy=http://127.0.0.1:9)
if capture "${offline[@]}" "${DP[@]}" run "${scope[@]}" --no-fallback --only-secrets "$NAME" -- sh -c "$CHILD"; then
  bad "with Doppler unreachable, --no-fallback still succeeded: step 5 does not prove a remote fetch"
else
  ok "with Doppler unreachable, --no-fallback fails: so step 5 was a real remote fetch"
fi
# The default behaviour, shown with a throwaway fallback file: one online
# run writes it (encrypted), and the same run then works with Doppler
# unreachable. That is the case --no-fallback rules out above.
fb="$(mktemp -d "${TMPDIR:-/tmp}/nexus-b2-smoke.XXXXXX")"
trap 'rm -rf "$fb"' EXIT
capture dp run "${scope[@]}" --fallback "$fb/fallback" --only-secrets "$NAME" -- true
if [[ -s "$fb/fallback" ]] && ! grep -q "$value" "$fb/fallback"; then
  ok "an online run wrote a fallback file, and the value is not readable in it (encrypted)"
else
  bad "no fallback file was written, or it holds the value in the clear"
fi
if capture "${offline[@]}" "${DP[@]}" run "${scope[@]}" --fallback "$fb/fallback" --only-secrets "$NAME" -- sh -c "$CHILD" &&
  [[ "$LAST" == *"$expected"* ]]; then
  ok "with Doppler unreachable, a run that allows fallback succeeds from that file: fallback and remote access are distinguishable"
else
  bad "the offline run with a fallback file did not return the value"
fi
rm -rf "$fb"

if [[ "$container" -eq 1 ]]; then
  echo "7. Into a rootless container"
  command -v podman >/dev/null || bad "podman is not installed"
  had_image=0
  podman image exists "$IMAGE" 2>/dev/null && had_image=1
  cname="nexus-b2-smoke-secret"
  # `--env NAME` (no value) copies that one variable from podman's own
  # environment, which doppler run populated: the value is in no argument.
  # shellcheck disable=SC2016
  inside='printf "%s %s\n" "$(printf %s "$NEXUS_B2_CANARY" | sha256sum | cut -d" " -f1)" "$(env | grep -c "^DOPPLER_")"'
  if capture dp run "${scope[@]}" --no-fallback --only-secrets "$NAME" -- \
    podman run --rm --name "$cname" --env "$NAME" "$IMAGE" sh -c "$inside"; then
    last_line="$(tail -n 1 <<<"$LAST")"
    [[ "${last_line%% *}" == "$expected" ]] && ok "the container process received the expected value (compared by checksum inside it)" ||
      bad "the container did not receive the expected value"
    [[ "${last_line##* }" == 0 ]] && ok "no DOPPLER_* variable (token, project, config) reached the container" ||
      bad "DOPPLER_* variables are visible inside the container" "${last_line##* }"
  else
    bad "doppler run + podman run failed" "(output withheld)"
  fi
  # The known limitation, demonstrated rather than assumed.
  if capture dp run "${scope[@]}" --no-fallback --only-secrets "$NAME" -- \
    podman run -d --name "$cname" --env "$NAME" "$IMAGE" sleep 60; then
    if [[ "$(podman inspect --format '{{json .Config.Env}}' "$cname" 2>/dev/null)" == *"$value"* ]]; then
      info "limitation confirmed: while it runs, 'podman inspect' shows the value to anyone who can use your Podman"
    else
      info "the value was not found in 'podman inspect' output"
    fi
    args="$(podman inspect --format '{{json .Config.Cmd}} {{json .Config.CreateCommand}}' "$cname" 2>/dev/null)"
    [[ "$args" != *"$value"* ]] && ok "the value is in no command argument of the container" || bad "the value appears in the container's command line"
  fi
  podman rm -f "$cname" >/dev/null 2>&1
  [[ -z "$(podman ps -a --filter "name=$cname" --format '{{.Names}}' 2>/dev/null)" ]] && ok "the disposable container was removed" ||
    bad "the disposable container is still there"
  if [[ "$had_image" -eq 0 ]]; then podman rmi "$IMAGE" >/dev/null 2>&1; fi
fi

echo "Last. Nothing printed the value"
if [[ "$transcript" != *"$value"* ]]; then
  ok "the value appears nowhere in the output of any command this test ran"
else
  bad "the value appeared in command output (not shown here)"
fi
unset value
info "fingerprint (sha256 of the value, safe to show): $expected"
info "on a host without your login: tests/smoke/doppler.sh --read-only --expect $expected"

printf '\n%s passed, %s failed · project %s, config %s, secret %s\n' "$pass" "${#failed[@]}" "$PROJECT" "$CONFIG" "$NAME"
[[ "${#failed[@]}" -eq 0 ]]
