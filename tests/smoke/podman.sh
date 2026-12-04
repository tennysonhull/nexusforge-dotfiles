#!/usr/bin/env bash
#
# ╭ NEXUS WORKBENCH: rootless Podman smoke test (explicit, not part of run-all.sh)
#
# Proves that this user can actually run containers without root: pull, run,
# user namespace, build, bind mount, file ownership, DNS and outbound network,
# a service published on loopback only, clean removal, and that Docker (where
# present) is exactly as it was.
#
#   tests/smoke/podman.sh [--keep-image]
#
# Needs the network (one small image is pulled). Uses no sudo, no --privileged,
# no host networking, and mounts only a temporary directory it creates. It
# removes everything it made: its containers, the image it built, its
# temporary directory and, unless --keep-image is given or the image was
# already present, the image it pulled. It never prunes.

# shellcheck disable=SC2015  # ok() always succeeds, so "test && ok || bad" is a real if-else here
set -uo pipefail

IMAGE="docker.io/library/busybox:1.37"
PREFIX="nexus-b2-smoke"
keep_image=0
[[ "${1:-}" == --keep-image ]] && keep_image=1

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
check() { # description, command...
  local what="$1" out
  shift
  if out="$("$@" 2>&1)"; then ok "$what"; else bad "$what" "$out"; fi
}
info() { printf '        %s\n' "$1"; }
# stdout of a command; its stderr (Podman's warnings) goes to a file that is
# shown only when a check fails.
quiet() { "$@" 2>"$work/stderr"; }
why() { printf '%s\n%s' "${1:-}" "$(cat "$work/stderr" 2>/dev/null)"; }

[[ "$(id -u)" -ne 0 ]] || {
  echo "run as your normal user: this is a rootless test" >&2
  exit 2
}
command -v podman >/dev/null || {
  echo "podman is not installed" >&2
  exit 2
}

work="$(mktemp -d "${TMPDIR:-/tmp}/$PREFIX.XXXXXX")"
had_image=0
podman image exists "$IMAGE" 2>/dev/null && had_image=1
docker_before=""
if command -v docker >/dev/null; then
  docker_before="$(docker context show 2>/dev/null)|$(docker ps -q 2>/dev/null | sort | tr '\n' ' ')"
fi

cleanup() {
  podman rm -f "$PREFIX-web" "$PREFIX-run" >/dev/null 2>&1
  podman rmi "localhost/$PREFIX:test" >/dev/null 2>&1
  if [[ "$keep_image" -eq 0 && "$had_image" -eq 0 ]]; then podman rmi "$IMAGE" >/dev/null 2>&1; fi
  # Files written by a mapped container user belong to a subordinate UID.
  podman unshare rm -rf "$work" >/dev/null 2>&1 || rm -rf "$work"
}
trap cleanup EXIT

echo "1. Installation"
check "podman runs: $(podman --version 2>/dev/null)" podman --version
if command -v dpkg-query >/dev/null; then
  owner="$(dpkg-query -S "$(readlink -f "$(command -v podman)")" 2>/dev/null | cut -d: -f1)"
  if [[ "$owner" == podman ]]; then
    ok "owned by the apt package: podman $(dpkg-query -W -f='${Version}' podman)"
  else
    bad "podman is not owned by the apt package podman" "$owner"
  fi
fi

echo "2. Rootless engine"
fmt='{{.Host.Security.Rootless}}|{{.Store.GraphDriverName}}|{{.Host.CgroupManager}}|{{.Host.CgroupsVersion}}|{{.Host.NetworkBackend}}|{{.Host.OCIRuntime.Name}}|{{.Store.GraphRoot}}'
if facts="$(podman info --format "$fmt" 2>"$work/info.err")"; then
  IFS='|' read -r rootless driver cgmanager cgversion netbackend runtime graphroot <<<"$facts"
  [[ "$rootless" == true ]] && ok "podman info reports a rootless engine" || bad "podman info does not report rootless" "$facts"
  info "storage $driver at $graphroot · cgroups $cgversion via $cgmanager · network $netbackend · runtime $runtime"
  fstype="$(stat -f -c %T "$graphroot" 2>/dev/null)"
  case "$fstype" in
  v9fs | 9p | drvfs | fuseblk | ntfs | vfat) bad "container storage is on a $fstype filesystem" "$graphroot" ;;
  *) ok "container storage is on a native Linux filesystem ($fstype)" ;;
  esac
  if [[ "$cgmanager" == systemd ]]; then
    ok "the systemd cgroup manager is in use (a user D-Bus session is available)"
  else
    bad "Podman fell back to the $cgmanager cgroup manager: no user D-Bus session (\$XDG_RUNTIME_DIR/bus); image builds will fail" "$(head -n 2 "$work/info.err")"
  fi
else
  bad "podman info failed" "$(cat "$work/info.err")"
fi

echo "3. Image retrieval"
check "pulled $IMAGE" podman pull --quiet "$IMAGE"
digest="$(podman image inspect --format '{{.Digest}}' "$IMAGE" 2>/dev/null)"
info "resolved digest: ${digest:-unknown}"

echo "4. Run without sudo"
# shellcheck disable=SC2016  # expands inside the container
out="$(quiet podman run --rm --name "$PREFIX-run" "$IMAGE" sh -c 'echo ran-as-$(id -u)')"
[[ "$out" == ran-as-0 ]] && ok "a container ran, started by uid $(id -u) with no sudo" || bad "the container did not run" "$(why "$out")"

echo "5. User namespace"
map="$(quiet podman run --rm "$IMAGE" cat /proc/self/uid_map)"
first="$(sed -n 1p <<<"$map" | tr -s ' ')"
second="$(sed -n 2p <<<"$map" | tr -s ' ')"
if [[ "$first" == " 0 $(id -u) 1" && "$second" =~ ^\ 1\ [0-9]+\ [0-9]+$ ]]; then
  ok "container root is host uid $(id -u); container uids 1+ map to a subordinate range"
  info "uid_map:$first /$second"
else
  bad "unexpected uid_map inside the container" "$(why "$map")"
fi
sub_start="$(awk '{print $2}' <<<"$second")"
[[ "$sub_start" =~ ^[0-9]+$ ]] || sub_start=0
expected_owner=$((sub_start + 999))

echo "6. Build"
printf 'FROM %s\nRUN echo built-in-a-layer > /built && id -u > /built-as\nCMD ["cat", "/built"]\n' "$IMAGE" >"$work/Containerfile"
check "built an image from a temporary Containerfile" podman build --quiet -t "localhost/$PREFIX:test" -f "$work/Containerfile" "$work"
out="$(quiet podman run --rm --pull=never "localhost/$PREFIX:test")"
[[ "$out" == built-in-a-layer ]] && ok "the built image runs and carries the layer written by RUN" || bad "the built image did not behave" "$(why "$out")"

echo "7. Bind mount"
mkdir "$work/share"
echo from-host >"$work/share/host.txt"
out="$(quiet podman run --rm -v "$work/share:/share" "$IMAGE" sh -c 'cat /share/host.txt && echo from-container > /share/root.txt')"
if [[ "$out" == from-host && "$(cat "$work/share/root.txt" 2>/dev/null)" == from-container ]]; then
  ok "a temporary directory is readable and writable through a bind mount"
else
  bad "bind mount did not work both ways" "$(why "$out")"
fi

echo "8. File ownership"
owner_root="$(stat -c %u "$work/share/root.txt" 2>/dev/null)"
[[ "$owner_root" == "$(id -u)" ]] && ok "a file written by container root is owned by you (uid $owner_root) on the host" ||
  bad "file written by container root has unexpected owner" "$owner_root"
chmod 0777 "$work/share"
podman run --rm --user 1000:1000 -v "$work/share:/share" "$IMAGE" sh -c 'echo x > /share/user.txt' >/dev/null 2>&1
owner_user="$(stat -c %u "$work/share/user.txt" 2>/dev/null)"
if [[ "$sub_start" -gt 0 && "$owner_user" == "$expected_owner" ]]; then
  ok "a file written by container uid 1000 is owned by subordinate uid $owner_user on the host, not by a real account"
else
  bad "file written by container uid 1000 has unexpected owner" "${owner_user:-missing} (expected $expected_owner)"
fi

echo "9. DNS and outbound network"
check "a container resolves example.com" podman run --rm "$IMAGE" nslookup example.com
check "a container fetches http://example.com/" podman run --rm "$IMAGE" wget -q -T 15 -O /dev/null http://example.com/

echo "10. Service on a loopback-only port"
mkdir "$work/www"
echo "$PREFIX-$$" >"$work/www/index.html"
port=""
for candidate in 38611 38612 38613 38614 38615; do
  if ! (exec 3<>"/dev/tcp/127.0.0.1/$candidate") 2>/dev/null; then
    port="$candidate"
    break
  fi
done
if podman run -d --name "$PREFIX-web" -p "127.0.0.1:$port:8080" -v "$work/www:/www:ro" "$IMAGE" httpd -f -p 8080 -h /www >/dev/null 2>"$work/web.err"; then
  got=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    got="$(curl -s --max-time 3 "http://127.0.0.1:$port/index.html" 2>/dev/null)" && [[ -n "$got" ]] && break
    sleep 0.5
  done
  [[ "$got" == "$PREFIX-$$" ]] && ok "the service answers on 127.0.0.1:$port" || bad "no answer on 127.0.0.1:$port" "$got"
  bound="$(podman port "$PREFIX-web" 2>/dev/null)"
  listen="$(ss -Hltn "sport = :$port" 2>/dev/null | awk '{print $4}' | tr '\n' ' ')"
  if [[ "$bound" == *"127.0.0.1:$port"* && "$listen" != *"0.0.0.0"* && "$listen" != *"*:"* && "$listen" != *"[::]"* ]]; then
    ok "it is bound to loopback only (${listen:-$bound})"
  else
    bad "the port is not loopback-only" "$bound / $listen"
  fi
else
  bad "could not start the test service" "$(cat "$work/web.err")"
fi

echo "11. Stop and remove"
podman stop -t 2 "$PREFIX-web" >/dev/null 2>&1
podman rm "$PREFIX-web" >/dev/null 2>&1
left="$(podman ps -a --filter "name=$PREFIX" --format '{{.Names}}' 2>/dev/null)"
if [[ -z "$left" ]] && ! (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
  ok "the test containers are gone and port $port is closed"
else
  bad "test containers or their port remain" "$left"
fi

echo "12. Docker coexistence"
if command -v docker >/dev/null; then
  docker_path="$(readlink -f "$(command -v docker)")"
  [[ "$docker_path" != *podman* ]] && ok "docker is still Docker: $docker_path" || bad "docker now resolves to Podman" "$docker_path"
  check "the Docker engine still answers (server $(docker version --format '{{.Server.Version}}' 2>/dev/null))" docker version --format '{{.Server.Version}}'
  docker_after="$(docker context show 2>/dev/null)|$(docker ps -q 2>/dev/null | sort | tr '\n' ' ')"
  [[ "$docker_after" == "$docker_before" ]] && ok "Docker context and running containers are unchanged (context: ${docker_after%%|*})" ||
    bad "Docker context or running containers changed during the test" "$docker_before -> $docker_after"
  [[ -z "${DOCKER_HOST:-}" ]] && ok "DOCKER_HOST is not set" || info "DOCKER_HOST is set in this shell (not by this test)"
  [[ ! -S "${XDG_RUNTIME_DIR:-/nonexistent}/podman/podman.sock" ]] && ok "no Podman API socket is active" ||
    bad "a Podman API socket exists" "$XDG_RUNTIME_DIR/podman/podman.sock"
else
  info "skipped: docker is not installed on this host"
fi

printf '\n%s passed, %s failed · image %s@%s\n' "$pass" "${#failed[@]}" "$IMAGE" "${digest:-unknown}"
[[ "${#failed[@]}" -eq 0 ]]
