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
#
#   --container   also pass the value to a disposable rootless Podman
#                 container (needs the containers capability to be working)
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
# shellcheck disable=SC2015  # ok() always succeeds, so "test && ok || bad" is a real if-else here
set +x # never trace: the canary value passes through variables below
set -uo pipefail

readonly PROJECT="nexus-b2-smoke" CONFIG="dev" NAME="NEXUS_B2_CANARY"
IMAGE="docker.io/library/busybox:1.37"
container=0
while [[ "$#" -gt 0 ]]; do
  case "$1" in
  --container) container=1 ;;
  --project | --config)
    echo "$1: the target is fixed to $PROJECT / $CONFIG; this test writes, so it cannot be pointed elsewhere" >&2
    exit 2
    ;;
  -h | --help)
    sed -n '3,35p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
  *)
    echo "unknown option: $1" >&2
    exit 2
    ;;
  esac
  shift
done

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
  echo "DOPPLER_TOKEN is set in this shell. This test is for your personal login; unset it first." >&2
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

printf '\n%s passed, %s failed · project %s, config %s, secret %s\n' "$pass" "${#failed[@]}" "$PROJECT" "$CONFIG" "$NAME"
[[ "${#failed[@]}" -eq 0 ]]
