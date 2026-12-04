#!/usr/bin/env python3
"""Nexus CLI test harness (Python standard library only).

Copies this repository into a throwaway directory, gives it a throwaway HOME,
and drives the real `nexus` program there: host validation, dry runs, Stow
conflicts, locked installs, project isolation, precedence conflicts, failed
inspection, damaged installs, lockfile ownership, --pull, bootstrap and shell
initialization.

The fixture trims the common declaration to three small tools (jq, zoxide,
fzf) and declares the other five in an *inactive* fixture capability, so the
committed lockfile holds entries this host must not install and must not
remove. The temporary directory has a space in its name on purpose: HOME and
the repository path both contain whitespace throughout.

Usage:
    python3 tests/nexus-cli-test.py            # full suite (~2 min, downloads ~25 MB)
    python3 tests/nexus-cli-test.py -v         # print command output
    python3 tests/nexus-cli-test.py -k pull    # only tests whose name matches
    python3 tests/nexus-cli-test.py --keep     # keep the temporary directory

Requires: python3, bash, zsh, git, stow and mise on /usr/bin or /usr/local/bin,
and network access to download the locked tools from GitHub releases. Nothing
else is assumed to be installed: fzf, jq and zoxide come from the fixture.
Nothing outside a temporary directory is written.
"""

import argparse
import hashlib
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASE_PATH = "/usr/local/bin:/usr/bin:/bin"
COMMON = "packages/mise/.config/mise/conf.d/nexus-common.local.toml"
OPERATOR = "packages/mise-operator/.config/mise/conf.d/nexus-operator.local.toml"
LOCK = "packages/mise/.config/mise/mise.local.lock"
ACTIVE = ("jq", "zoxide", "fzf")
N = len(ACTIVE)
MISE_BIN = shutil.which("mise", path=BASE_PATH) or "mise"
ESC = "\x1b"


class Results:
    def __init__(self, verbose):
        self.verbose, self.passed, self.failed = verbose, 0, []

    def check(self, name, ok, detail=""):
        if ok:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failed.append(name)
            print(f"  FAIL  {name}")
            if detail:
                print("        " + str(detail).replace("\n", "\n        "))
        return ok

    def show(self, title, text):
        if self.verbose:
            print(f"    ┌─ {title}")
            for line in str(text).splitlines():
                print(f"    │ {line}")
            print("    └─")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git(cwd, *args, check=True):
    return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", *args],
                          cwd=cwd, check=check, capture_output=True, text=True)


class Fixture:
    def __init__(self, root):
        self.root = Path(root)
        self.repo = self.root / "dotfiles"
        self.home = self.root / "home"
        self.project = self.root / "project"
        self.bin = self.root / "bin"
        for d in (self.home, self.project, self.bin):
            d.mkdir(parents=True)
        self._copy_repo()
        self.nexus = self.repo / "packages/nexus/.local/bin/nexus"
        self.lock = self.repo / LOCK
        self.write_host("identity = wsl\ncapabilities = common\n")
        # A project that pins a different jq and an extra tool: nexus must ignore both.
        self.project_toml = '[tools]\njq = "1.6"\nshfmt = "3"\n'
        (self.project / "mise.toml").write_text(self.project_toml)
        # A mise wrapper that records every invocation.
        self.mise_log = self.root / "mise.log"
        wrapper = self.bin / "mise"
        wrapper.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >>"$MISE_CALL_LOG"\nexec ' + MISE_BIN + ' "$@"\n')
        wrapper.chmod(0o755)

    def _copy_repo(self):
        files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=REPO,
                               check=True, capture_output=True, text=True).stdout.split("\n")
        for rel in filter(None, files):
            src, dst = REPO / rel, self.repo / rel
            if not src.is_file():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        common = self.repo / COMMON
        lines = common.read_text().splitlines()
        tool = re.compile(r'^([a-z0-9_-]+) = "')
        kept = [l for l in lines if not tool.match(l) or tool.match(l).group(1) in ACTIVE]
        moved = [l for l in lines if tool.match(l) and tool.match(l).group(1) not in ACTIVE]
        assert len(moved) == 8 - N, moved
        common.write_text("\n".join(kept) + "\n")
        operator = self.repo / OPERATOR
        operator.parent.mkdir(parents=True)
        operator.write_text("# Fixture: an inactive capability.\n[tools]\n" + "\n".join(moved) + "\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "fixture")

    def write_host(self, text):
        path = self.home / ".config/nexus/host"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def env(self, **extra):
        env = {"HOME": str(self.home), "PATH": BASE_PATH, "TERM": "dumb", "USER": "tester",
               "LANG": "C.UTF-8", "MISE_CALL_LOG": str(self.mise_log)}
        env.update({k: v for k, v in extra.items() if v is not None})
        return env

    def run(self, *args, cwd=None, **extra):
        return subprocess.run([str(self.nexus), *args], cwd=str(cwd or self.root),
                              env=self.env(**extra), capture_output=True, text=True, timeout=300)

    def mise(self, *args, **extra):
        """Real mise at global scope in the fixture HOME, as a user would run it."""
        return subprocess.run([MISE_BIN, "-C", "/", *args], env=self.env(MISE_YES="1", **extra),
                              capture_output=True, text=True, timeout=300)

    def path_without(self, *names):
        """A PATH holding every system command except the named ones."""
        d = self.root / ("without-" + "-".join(names))
        if not d.exists():
            d.mkdir()
            for src in ("/usr/bin", "/bin"):
                for f in os.listdir(src):
                    if f not in names and not os.path.lexists(d / f):
                        os.symlink(os.path.join(src, f), d / f)
        return str(d)

    def fake_bin(self, name, script):
        d = self.root / f"fake-{name}"
        d.mkdir(exist_ok=True)
        (d / name).write_text("#!/bin/sh\n" + script + "\n")
        (d / name).chmod(0o755)
        return str(d)

    def install_dir(self, tool):
        base = self.home / ".local/share/mise/installs" / tool
        return next(v for v in base.iterdir() if v.is_dir() and not v.is_symlink())

    def installs(self):
        base = self.home / ".local/share/mise/installs"
        found = set()
        if base.is_dir():
            for tool in base.iterdir():
                if not tool.is_dir():
                    continue
                for version in tool.iterdir():
                    if version.is_dir() and not version.is_symlink():
                        found.add(f"{tool.name}/{version.name}")
        return found

    def snapshot(self):
        """Every file and link Nexus manages or could disturb: HOME, the
        repository and the project directory. mise's own cache and bookkeeping
        (~/.cache, ~/.local/state/mise) are excluded: any mise command, even
        `mise ls`, records the config files it has seen there."""
        skip = (".cache", ".local/state/mise", ".local/share/mise")
        state = {}
        for base, label in ((self.home, "home"), (self.repo, "repo"), (self.project, "project")):
            for path in sorted(base.rglob("*")):
                rel = path.relative_to(base).as_posix()
                if label == "home" and rel.startswith(skip):
                    continue
                if label == "repo" and rel.startswith(".git/"):
                    continue
                if path.is_symlink():
                    state[f"{label}/{rel}"] = "link:" + os.readlink(path)
                elif path.is_file():
                    state[f"{label}/{rel}"] = f"file:{sha(path)}:{path.stat().st_mtime_ns}"
        state["installs"] = ",".join(sorted(self.installs()))
        state["git-head"] = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        return state


def diff_state(a, b):
    keys = sorted(set(a) | set(b))
    return [f"{k}: {a.get(k)} -> {b.get(k)}" for k in keys if a.get(k) != b.get(k)]


def shell_session(argv, env, commands, cwd, settle=0.5, ready=4.0):
    """Run an interactive shell on a pty, type commands, return all output."""
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        os.execvpe(argv[0], argv, env)
    out = bytearray()

    def pump(quiet, limit):
        last, end = time.time(), time.time() + limit
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    return
                if not data:
                    return
                out.extend(data)
                last = time.time()
            elif time.time() - last >= quiet:
                return

    pump(1.0, ready + 10)
    for command in commands:
        os.write(fd, (command + "\r").encode())
        pump(settle, 20)
    try:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    except OSError:
        pass
    os.close(fd)
    return out.decode("utf-8", "replace")


# ── Tests (run in order; later ones build on the synced fixture) ──────

def test_basics(fx, R):
    """Help, version and usage errors."""
    v = fx.run("--version")
    R.check("--version prints the version, exit 0", v.returncode == 0 and re.fullmatch(r"nexus \d+\.\d+\.\d+\n", v.stdout), v)
    h = fx.run("--help")
    R.check("--help lists the three commands, exit 0",
            h.returncode == 0 and all(c in h.stdout for c in ("status", "doctor", "sync")), h.stdout)
    for sub in ("status", "doctor", "sync"):
        r = fx.run(sub, "--help")
        R.check(f"{sub} --help exits 0 without touching anything", r.returncode == 0 and "Usage: nexus " + sub in r.stdout, r)
    R.check("no command: usage on stderr, exit 2", fx.run().returncode == 2)
    R.check("unknown command: exit 2", fx.run("frobnicate").returncode == 2)
    R.check("unknown option: exit 2", fx.run("sync", "--force").returncode == 2)


def test_host_config(fx, R):
    """The host file is validated and never executed."""
    good = "identity = wsl\ncapabilities = common\n"
    marker = fx.root / "pwned"
    cases = {
        "missing file": (None, "host configuration not found"),
        "malformed line": ("identity wsl\ncapabilities = common\n", "is not 'key = value'"),
        "invalid identity": ("identity = Not_Valid\ncapabilities = common\n", "is not 'key = value'"),
        "unknown identity": ("identity = nowhere\ncapabilities = common\n", "not known"),
        "renamed identity": ("identity = factory\ncapabilities = common\n", "skyforge"),
        "unknown key": (good + "colour = red\n", "unknown key"),
        "missing capabilities": ("identity = wsl\n", "capabilities is missing"),
        "unknown capability": ("identity = wsl\ncapabilities = common operator\n", "not available"),
        "common not enabled": ("identity = wsl\ncapabilities = \n", "'key = value'"),
        "duplicate identity": ("identity = wsl\nidentity = skyforge\ncapabilities = common\n", "more than once"),
        "duplicate capabilities key": (good + "capabilities = common\n", "more than once"),
        "capability listed twice": ("identity = wsl\ncapabilities = common common\n", "more than once"),
        "shell syntax": (f"identity = $(touch {marker})\ncapabilities = common\n", "is not 'key = value'"),
    }
    host = fx.home / ".config/nexus/host"
    for name, (text, expect) in cases.items():
        if text is None:
            host.unlink()
        else:
            fx.write_host(text)
        results = [fx.run(cmd) for cmd in ("status", "doctor", "sync")]
        R.check(f"{name}: status, doctor and sync all refuse (exit 1) with a reason",
                all(r.returncode == 1 and expect in r.stderr for r in results),
                [(r.returncode, r.stderr[:200]) for r in results])
    R.check("host file content is never executed", not marker.exists())
    R.check("nothing was linked or installed by the refused runs",
            not (fx.home / ".zshrc").exists() and not fx.installs())
    fx.write_host(good)


def test_dry_run(fx, R):
    """sync --dry-run on a fresh HOME changes nothing."""
    before = fx.snapshot()
    r = fx.run("sync", "--dry-run", cwd=fx.project)
    R.show("sync --dry-run", r.stdout + r.stderr)
    R.check("dry run exits 0 and previews links and installs",
            r.returncode == 0 and "would link ~/.zshrc" in r.stdout
            and all(f"would install {t}" in r.stdout for t in ACTIVE)
            and "would generate prompt identity" in r.stdout, r.stdout + r.stderr)
    R.check("dry run does not preview tools of the inactive capability",
            not re.search(r"would install (starship|eza|bat|fd|ripgrep)", r.stdout), r.stdout)
    R.check("dry run changed nothing (HOME, repository, project, installs)",
            fx.snapshot() == before, diff_state(before, fx.snapshot()))
    for cmd in ("status", "doctor"):
        fx.run(cmd)
    R.check("status and doctor before the first sync change nothing",
            fx.snapshot() == before, diff_state(before, fx.snapshot()))


def test_conflict(fx, R):
    """A pre-existing file is reported and preserved; nothing is linked."""
    target = fx.home / ".config/nexus/init.zsh"
    target.write_text("# my own file\n")
    before = fx.snapshot()
    r = fx.run("sync")
    R.show("sync with conflict", r.stdout + r.stderr)
    R.check("sync stops at preflight with exit 1 and names the file",
            r.returncode == 1 and "init.zsh" in r.stdout and "never overwritten" in r.stdout
            and "Nothing was changed" in r.stderr, r.stdout + r.stderr)
    R.check("the existing file is untouched and nothing else changed",
            target.read_text() == "# my own file\n" and fx.snapshot() == before,
            diff_state(before, fx.snapshot()))
    d = fx.run("doctor")
    R.check("doctor reports the conflict as a problem (exit 1)",
            d.returncode == 1 and "block Nexus configuration" in d.stdout and "init.zsh" in d.stdout, d.stdout)
    s = fx.run("status")
    R.check("status reports the conflicting file and exits 1",
            s.returncode == 1 and "1 conflicting file" in s.stdout, s.stdout)
    target.unlink()


def test_sync(fx, R):
    """Real sync, run from inside another project."""
    lock_before = sha(fx.lock)
    fx.mise_log.write_text("")
    r = fx.run("sync", cwd=fx.project, PATH=f"{fx.bin}:{BASE_PATH}")
    R.show("sync", r.stdout + r.stderr)
    R.check("sync exits 0", r.returncode == 0, r.stdout + r.stderr)
    links = [".zshrc", ".config/nexus/init.bash", ".config/nexus/init.zsh",
             ".config/mise/conf.d/nexus-common.local.toml", ".config/mise/mise.local.lock",
             ".local/bin/nexus", ".config/starship/starship-nexus.toml"]
    R.check("configuration is linked file by file (no folded directories)",
            all((fx.home / l).is_symlink() for l in links)
            and not (fx.home / ".config/mise").is_symlink()
            and not (fx.home / ".config/mise/conf.d").is_symlink(),
            [l for l in links if not (fx.home / l).is_symlink()])
    R.check("the inactive capability's declaration is not linked",
            not (fx.home / ".config/mise/conf.d/nexus-operator.local.toml").exists())
    installs = fx.installs()
    R.check("exactly the active tools are installed, at their locked versions",
            {i.split("/")[0] for i in installs} == set(ACTIVE) and len(installs) == N, installs)
    R.check("project isolation: project file unchanged, no lockfile, no project tools",
            (fx.project / "mise.toml").read_text() == fx.project_toml
            and [p.name for p in fx.project.iterdir()] == ["mise.toml"]
            and not any(i.startswith(("jq/1.6", "shfmt/")) for i in installs),
            (list(fx.project.iterdir()), installs))
    lock_text = fx.lock.read_text()
    R.check("lockfile is byte-identical and still holds the inactive entries",
            sha(fx.lock) == lock_before and "[[tools.starship]]" in lock_text and "[[tools.eza]]" in lock_text)
    R.check("repository working tree is clean after sync",
            git(fx.repo, "status", "--porcelain").stdout == "", git(fx.repo, "status", "--porcelain").stdout)
    calls = fx.mise_log.read_text().splitlines()
    mutating = [c for c in calls if re.search(r"\b(install|upgrade|use|lock|prune)\b", c)]
    R.check("every mise call is global (-C /) and the only install names the managed tools",
            all(c.startswith("-C / ") for c in calls)
            and len(mutating) == 1 and mutating[0].startswith("-C / install --locked ")
            and sorted(mutating[0].split()[4:]) == sorted(ACTIVE), calls)
    ident = (fx.home / ".local/state/nexus/identity.sh").read_text()
    R.check("prompt identity is generated from the host file",
            "NEXUS_ENV='wsl'" in ident and (fx.home / ".config/starship/starship-zsh.toml").is_file(), ident)


def test_idempotent(fx, R):
    """A second sync and the read-only commands change nothing."""
    before = fx.snapshot()
    fx.mise_log.write_text("")
    r = fx.run("sync", PATH=f"{fx.bin}:{BASE_PATH}")
    R.show("second sync", r.stdout)
    R.check("second sync exits 0 and reports everything current",
            r.returncode == 0 and "already linked" in r.stdout and "is current" in r.stdout
            and "already at locked versions" in r.stdout, r.stdout + r.stderr)
    R.check("second sync changed nothing, including file timestamps",
            fx.snapshot() == before, diff_state(before, fx.snapshot()))
    R.check("second sync ran no mutating mise command",
            not [c for c in fx.mise_log.read_text().splitlines()
                 if re.search(r"\b(install|upgrade|use|prune)\b", c)], fx.mise_log.read_text())
    s, sa, d = fx.run("status"), fx.run("status", "--all"), fx.run("doctor")
    R.show("status", s.stdout)
    R.show("doctor", d.stdout)
    R.check("status exits 0 and shows every tool installed",
            s.returncode == 0 and len(re.findall(r"✓ (active|installed)", s.stdout)) == N
            and f"{N} managed tools, {N} in sync" in s.stdout, s.stdout + s.stderr)
    binary = f"jq → {fx.install_dir('jq')}/jq".replace(str(fx.home), "~")
    R.check("status --all prints each binary path whole, although it contains a space",
            " " in str(fx.home) and any(l.strip("│ ") == binary for l in sa.stdout.splitlines()),
            (binary, sa.stdout))
    R.check("status --all adds backend, verification and the apt foundation",
            sa.returncode == 0 and "aqua:jqlang/jq" in sa.stdout and "checksum" in sa.stdout
            and "System foundation" in sa.stdout, sa.stdout + sa.stderr)
    R.check("doctor exits 0 with no problems", d.returncode == 0 and "no problems" in d.stdout, d.stdout + d.stderr)
    R.check("status, status --all and doctor changed nothing",
            fx.snapshot() == before, diff_state(before, fx.snapshot()))
    R.check("output is plain text when not a terminal", ESC not in s.stdout + d.stdout + r.stdout)
    fx.mise_log.write_text("")
    fx.run("doctor", PATH=f"{fx.bin}:{BASE_PATH}")
    calls = fx.mise_log.read_text().splitlines()
    R.check("doctor's mise calls are all global, and its lock check names the managed tools",
            calls and all(c.startswith("-C / ") for c in calls)
            and any(c == "-C / lock --global --check " + " ".join(sorted(ACTIVE, key=calls[-1].find)) or
                    (c.startswith("-C / lock --global --check ") and sorted(c.split()[5:]) == sorted(ACTIVE))
                    for c in calls)
            and not [c for c in calls if re.search(r"\b(install|upgrade|use|prune)\b", c)], calls)


def test_color(fx, R):
    """Color only on a terminal, and never with NO_COLOR."""
    def on_tty(**extra):
        return shell_session([str(fx.nexus), "status"], fx.env(TERM="xterm-256color", **extra),
                             [], str(fx.root), ready=2.0)
    colored, plain = on_tty(), on_tty(NO_COLOR="1")
    R.check("terminal output uses the Tokyo Night truecolor palette",
            f"{ESC}[38;2;86;95;137m" in colored and f"{ESC}[38;2;158;206;106m" in colored, repr(colored[:200]))
    R.check("NO_COLOR disables color on a terminal", ESC not in plain, repr(plain[:200]))


def test_identity_change(fx, R):
    """Identity artifacts are derived from the host file."""
    fx.write_host("identity = skyforge\ncapabilities = common\n")
    d = fx.run("doctor")
    R.check("doctor flags an identity that differs from the host file (exit 1)",
            d.returncode == 1 and "host file says 'skyforge'" in d.stdout, d.stdout)
    r = fx.run("sync")
    ident = (fx.home / ".local/state/nexus/identity.sh").read_text()
    R.check("sync regenerates the identity: skyforge keeps the amber ⌬",
            r.returncode == 0 and "NEXUS_ENV='skyforge'" in ident and "NEXUS_GLYPH='⌬'" in ident
            and "NEXUS_ACCENT='#e0af68'" in ident, ident)
    fx.write_host("identity = wsl\ncapabilities = common\n")
    r = fx.run("sync")
    ident = (fx.home / ".local/state/nexus/identity.sh").read_text()
    R.check("switching back restores the WSL identity", r.returncode == 0 and "NEXUS_GLYPH='▣'" in ident, ident)


def test_precedence(fx, R):
    """A personal declaration that overrides a managed tool is detected."""
    personal = fx.home / ".config/mise/config.toml"
    personal.write_text('[tools]\njq = "1.7"\n')
    before = fx.installs()
    s, d, y = fx.run("status"), fx.run("doctor"), fx.run("sync")
    R.show("status with override", s.stdout)
    R.show("doctor with override", d.stdout)
    R.check("status still lists jq as managed and names the overriding file",
            s.returncode == 1
            and re.search(r"jq\s+1\s+1\.8\.\d+.*✗.*~/\.config/mise/config\.toml overrides it with 1\.7", s.stdout)
            and f"{N} managed tools, {N - 1} in sync, 1 problem" in s.stdout, s.stdout)
    R.check("doctor reports the override as a problem (exit 1)",
            d.returncode == 1 and "jq: Nexus declares 1 but ~/.config/mise/config.toml overrides it" in d.stdout, d.stdout)
    R.check("sync stops at preflight (exit 1) and installs nothing",
            y.returncode == 1 and "overrides it with 1.7" in y.stdout and "stopped at: preflight" in y.stdout
            and fx.installs() == before,
            (y.stdout + y.stderr, fx.installs()))
    personal.write_text('[tools]\nshfmt = "3.10"\n')
    s, d = fx.run("status", "--all"), fx.run("doctor")
    R.check("an unrelated personal tool is listed as unmanaged, not as a problem",
            d.returncode == 0 and re.search(r"shfmt .*config\.toml", s.stdout)
            and not any(i.startswith("shfmt/") for i in fx.installs()), (s.stdout + d.stdout, fx.installs()))
    personal.unlink()


BASHRC = ('export EDITOR=vi\n'
          '[ -r "$HOME/.config/nexus/init.bash" ] && . "$HOME/.config/nexus/init.bash"\n')


def three(fx, **extra):
    """status, doctor and sync under the same conditions."""
    return fx.run("status", **extra), fx.run("doctor", **extra), fx.run("sync", **extra)


def test_override_before_sync(fx, R):
    """A personal override is caught at preflight, before anything is linked."""
    personal = fx.home / ".config/mise/config.toml"
    personal.parent.mkdir(parents=True, exist_ok=True)
    personal.write_text('[tools]\njq = "1.7"\n')
    before = fx.snapshot()
    y, dry = fx.run("sync"), fx.run("sync", "--dry-run")
    R.show("first sync with an override", y.stdout + y.stderr)
    R.check("first sync stops at preflight and names the overriding file",
            y.returncode == 1 and "stopped at: preflight" in y.stdout
            and "jq: Nexus declares 1 but ~/.config/mise/config.toml overrides it with 1.7" in y.stdout
            and "Nothing was changed" in y.stderr and "Not run: links identity tools" in y.stderr, y.stdout + y.stderr)
    R.check("nothing was linked, generated or installed",
            fx.snapshot() == before and not (fx.home / ".zshrc").exists()
            and not (fx.home / ".local/state/nexus").exists() and not fx.installs(), diff_state(before, fx.snapshot()))
    R.check("the dry run reports the same conflict (exit 1)",
            dry.returncode == 1 and "overrides it with 1.7" in dry.stdout, dry.stdout)
    personal.unlink()


def test_active_path(fx, R):
    """With mise active on PATH, resolution is checked and shadowing is one state everywhere."""
    paths = [p for p in fx.mise("bin-paths").stdout.splitlines() if p]
    active = ":".join(paths) + ":" + BASE_PATH
    s = fx.run("status", PATH=active)
    R.check("with mise's directories on PATH every tool is reported active",
            len(paths) == N and s.returncode == 0 and len(re.findall(r"✓ active", s.stdout)) == N
            and "PATH not checked" not in s.stdout, s.stdout + s.stderr)
    shadow = fx.fake_bin("zoxide", "echo fake")
    s, d, y = three(fx, PATH=f"{shadow}:{active}")
    R.show("status with a shadowing copy", s.stdout)
    phrase = "zoxide: PATH resolves to"
    R.check("a copy earlier on PATH is a warning in status, doctor and sync alike (all exit 0)",
            s.returncode == 0 and re.search(r"zoxide .*! PATH resolves to .*fake-zoxide/zoxide instead", s.stdout)
            and f"{N - 1} in sync, 1 warning" in s.stdout
            and d.returncode == 0 and "! " + phrase in d.stdout and "no problems" in d.stdout
            and y.returncode == 0 and phrase in y.stdout and "1 warning" in y.stdout, s.stdout + d.stdout + y.stdout)


def test_unverified(fx, R):
    """When mise cannot be inspected nothing is reported healthy."""
    personal = fx.home / ".config/mise/config.toml"
    old = fx.fake_bin("mise", 'case "$*" in *version*) echo "2025.1.0 linux-x64 (2025-01-01)";; '
                              '*) exec ' + MISE_BIN + ' "$@";; esac')
    cases = {
        "mise missing": ({"PATH": fx.path_without("mise")}, None, "mise is not on PATH"),
        "mise fails to read its configuration": ({}, "[tools\nbroken", "mise could not read its configuration"),
        "mise older than the validated minimum": ({"PATH": f"{old}:{BASE_PATH}"}, None, "mise 2025.1.0 is older than"),
    }
    before = fx.snapshot()
    for name, (env, broken, reason) in cases.items():
        if broken:
            personal.write_text(broken)
        s, d, y = three(fx, **env)
        if broken:
            personal.unlink()
        R.show(f"status: {name}", s.stdout)
        R.check(f"{name}: status reports no tool healthy and exits 1",
                s.returncode == 1 and "✓ active" not in s.stdout and "✓ installed" not in s.stdout
                and f"{N} managed tools, 0 in sync, {N} problems" in s.stdout
                and len(re.findall(r"✗ not verified", s.stdout)) == N, s.stdout + s.stderr)
        R.check(f"{name}: status, doctor and sync give the same reason and all exit 1",
                all(r.returncode == 1 and reason in r.stdout for r in (s, d, y))
                and "installed at locked versions" not in d.stdout
                and "already at locked versions" not in y.stdout and "stopped at: preflight" in y.stdout
                and "Nothing was changed" in y.stderr, [(r.returncode, r.stdout[-500:]) for r in (s, d, y)])
    R.check("none of these runs changed anything", fx.snapshot() == before, diff_state(before, fx.snapshot()))
    R.check("with mise usable again doctor is healthy", fx.run("doctor").returncode == 0)


def test_corrupt(fx, R):
    """An install directory without its executable is a problem, and is not repaired silently."""
    jq = fx.install_dir("jq")
    for entry in jq.iterdir():
        shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    lock_before = sha(fx.lock)
    s, d, y = three(fx)
    R.show("status with an emptied install", s.stdout)
    phrase = "is installed but has no executable"
    R.check("status marks the emptied installation as a problem (exit 1)",
            s.returncode == 1 and re.search(r"jq .*✗ .*" + phrase, s.stdout)
            and f"{N - 1} in sync, 1 problem" in s.stdout, s.stdout)
    R.check("doctor and sync report the same state (exit 1); sync does not claim it is synchronized",
            d.returncode == 1 and phrase in d.stdout and y.returncode == 1 and phrase in y.stdout
            and "already at locked versions" not in y.stdout and "in sync" not in y.stdout, d.stdout + y.stdout)
    repair = "mise -C / install --locked --force jq"
    R.check("both print the repair command, and nothing was reinstalled automatically",
            f"repair: {repair}" in d.stdout and f"repair: {repair}" in y.stdout and not list(jq.iterdir()),
            (d.stdout, list(jq.iterdir())))
    r = fx.mise(*repair.split()[3:])
    d, y = fx.run("doctor"), fx.run("sync")
    R.check("the printed repair command restores the tool without touching the lockfile",
            r.returncode == 0 and (jq / "jq").is_file() and sha(fx.lock) == lock_before
            and d.returncode == 0 and y.returncode == 0, r.stderr[-300:] + d.stdout)


def test_stow_diagnostics(fx, R):
    """Missing Stow and a failing Stow are not described as file conflicts."""
    before = fx.snapshot()
    s, d, y = three(fx, PATH=fx.path_without("stow"))
    R.show("doctor without stow", d.stdout)
    R.check("stow missing: all three exit 1 and say it is not installed",
            all(r.returncode == 1 and "stow is not installed" in r.stdout for r in (s, d, y))
            and "Nothing was changed" in y.stderr, [(r.returncode, r.stdout[-300:]) for r in (s, d, y)])
    R.check("stow missing: nothing is described as a file conflict",
            not re.search(r"conflict|block Nexus configuration|never overwritten", s.stdout + d.stdout + y.stdout),
            s.stdout + d.stdout + y.stdout)
    broken = fx.fake_bin("stow", 'echo "stow: ERROR: simulated failure" >&2; exit 2')
    s, d, y = three(fx, PATH=f"{broken}:{BASE_PATH}")
    R.show("doctor with a failing stow", d.stdout)
    R.check("stow failing: status says links are not verified; doctor and sync show stow's own message (exit 1)",
            s.returncode == 1 and "not verified: stow failed" in s.stdout
            and all(r.returncode == 1 and "operational error, not a file conflict" in r.stdout
                    and "simulated failure" in r.stdout for r in (d, y)), s.stdout + d.stdout + y.stdout)
    R.check("stow failing: not described as existing files blocking configuration",
            not re.search(r"block Nexus configuration|never overwritten|conflicting file", s.stdout + d.stdout + y.stdout))
    R.check("none of these runs changed anything", fx.snapshot() == before, diff_state(before, fx.snapshot()))


def test_hook_check(fx, R):
    """doctor's hook check requires an active line, not a commented one."""
    bashrc = fx.home / ".bashrc"
    hook = '[ -r "$HOME/.config/nexus/init.bash" ] && . "$HOME/.config/nexus/init.bash"\n'
    for label, text in (("commented-out", "# " + hook), ("indented and commented-out", "    #" + hook),
                        ("mentioned only in a comment", "# see ~/.config/nexus/init.bash\n")):
        bashrc.write_text(text)
        d = fx.run("doctor")
        R.check(f"a {label} hook line does not count as hooked",
                "~/.bashrc does not source ~/.config/nexus/init.bash" in d.stdout
                and "~/.bashrc sources the Nexus hook" not in d.stdout, d.stdout[-500:])
    bashrc.write_text(BASHRC)
    d = fx.run("doctor")
    R.check("an active hook line is recognized", "~/.bashrc sources the Nexus hook" in d.stdout, d.stdout[-500:])


def test_lock_ownership(fx, R):
    """Ordinary mise use does not rewrite the Nexus lockfile under the shell defaults."""
    original = fx.lock.read_bytes()
    inactive = ("[[tools.starship]]", "[[tools.eza]]", "[[tools.ripgrep]]")
    R.check("the fixture lockfile holds entries of an inactive capability",
            all(e in original.decode() for e in inactive))
    jq_root = fx.home / ".local/share/mise/installs/jq"

    def reinstall(*args, **env):
        shutil.rmtree(jq_root)
        r = fx.mise("install", *args, **env)
        return r.returncode == 0 and jq_root.is_dir()

    shell_default = {"MISE_LOCKFILE_AUTO_PRUNE": "false", "MISE_NOT_FOUND_AUTO_INSTALL": "false"}
    done = reinstall(**shell_default)
    R.check("bare `mise install` that installs a tool leaves the lockfile byte-identical",
            done and fx.lock.read_bytes() == original)
    fx.lock.write_bytes(original)
    done = reinstall("jq", **shell_default)
    R.check("named, unlocked `mise install jq` leaves the lockfile byte-identical",
            done and fx.lock.read_bytes() == original)
    fx.lock.write_bytes(original)

    # Outside a Nexus shell the same command rewrites the lockfile. If mise
    # ever stops doing that this prints differently; it is not a failure.
    reinstall("jq")
    dropped = [e for e in inactive if e not in fx.lock.read_text()]
    print(f"        (control) without the shell default, mise dropped: {dropped or 'nothing'}")
    if dropped:
        d = fx.run("doctor")
        R.check("a lockfile rewritten outside a Nexus shell is detected by doctor, and not repaired",
                "lockfile differs from the committed version" in d.stdout
                and fx.lock.read_bytes() != original, d.stdout)
    fx.lock.write_bytes(original)

    r = fx.mise("use", "-g", "shfmt@3.10", **shell_default)
    R.check("personal `mise use -g` goes to config.toml and never into the Nexus lockfile",
            r.returncode == 0 and fx.lock.read_bytes() == original
            and "shfmt" in (fx.home / ".config/mise/config.toml").read_text(), r.stderr[-300:])
    fx.mise("uninstall", "--all", "shfmt")
    (fx.home / ".config/mise/config.toml").unlink()
    for stray in (".config/mise/config.local.toml", ".config/mise/conf.d/mine.local.toml"):
        path = fx.home / stray
        path.write_text('[tools]\nshfmt = "3.10"\n')
        d = fx.run("doctor")
        path.unlink()
        R.check(f"doctor warns that ~/{stray} shares the Nexus lockfile",
                f"~/{stray} declares tools: *.local.toml files share the Nexus lockfile" in d.stdout, d.stdout)
    R.check("afterwards: lockfile intact, doctor healthy",
            fx.lock.read_bytes() == original and fx.run("doctor").returncode == 0)


def test_lockfile_checks(fx, R):
    """Foreign entries, unexpected mutations and drift are detected, never fixed."""
    original = fx.lock.read_text()
    fx.lock.write_text(original + '\n[[tools.shellcheck]]\nversion = "0.10.0"\n'
                       'backend = "aqua:koalaman/shellcheck"\nspecifiers = ["0.10"]\n')
    d = fx.run("doctor")
    R.show("doctor with foreign lock entry", d.stdout)
    R.check("doctor warns about a foreign lockfile entry",
            "entries no Nexus declaration asks for: shellcheck" in d.stdout, d.stdout)
    R.check("doctor warns that the lockfile differs from the committed version",
            "lockfile differs from the committed version" in d.stdout, d.stdout)
    R.check("the foreign entry is left in place (no automatic removal)",
            "[[tools.shellcheck]]" in fx.lock.read_text())
    R.check("inactive capability entries are not reported as foreign",
            not re.search(r"asks for:.*(starship|eza|bat)", d.stdout), d.stdout)
    fx.lock.write_text(original)

    common = fx.repo / COMMON
    declared = common.read_text()
    common.write_text(declared.replace('jq = "1"', 'jq = "2"'))
    before = fx.installs()
    d, y = fx.run("doctor"), fx.run("sync")
    R.check("declaration and lockfile disagreeing is a problem for doctor (exit 1)",
            d.returncode == 1 and "jq: lockfile was resolved for" in d.stdout, d.stdout)
    R.check("sync refuses at preflight: it never resolves versions itself",
            y.returncode == 1 and "never resolves versions itself" in y.stdout
            and fx.installs() == before and fx.lock.read_text() == original, y.stdout + y.stderr)
    common.write_text(declared)


def test_inventory_guard(fx, R):
    """A failed or empty tool selection never becomes an unscoped mise run."""
    common = fx.repo / COMMON
    declared = common.read_text()
    cases = {
        "empty selection": ("[tools]\n", "declare no tools"),
        "unparseable declaration": ('[tools]\njq = { version = "1" }\n', 'not a plain  name = "version"  entry'),
        "latest is rejected": ('[tools]\njq = "latest"\n', 'not a plain  name = "version"  entry'),
        "settings are rejected": ('[settings]\nlocked = true\n[tools]\njq = "1"\n', "not a plain"),
        "duplicate declaration": ('[tools]\njq = "1"\nfd = "10"\n', "declared more than once"),
    }
    for name, (text, expect) in cases.items():
        common.write_text(text)
        fx.mise_log.write_text("")
        results = [fx.run(cmd, PATH=f"{fx.bin}:{BASE_PATH}") for cmd in ("sync", "status", "doctor")]
        R.check(f"{name}: every command aborts (exit 1) before calling mise",
                all(r.returncode == 1 and expect in r.stderr for r in results)
                and fx.mise_log.read_text() == "",
                [(r.returncode, r.stderr[:160]) for r in results] + [fx.mise_log.read_text()])
    common.write_text(declared)
    R.check("declarations restored: doctor is healthy again", fx.run("doctor").returncode == 0)


def test_recovery(fx, R):
    """Shells never install; a later sync restores missing tools."""
    installs_dir = fx.home / ".local/share/mise/installs"
    shutil.rmtree(installs_dir)
    (fx.home / ".bashrc").write_text(BASHRC)
    env = fx.env(TERM="xterm-256color")
    z = shell_session(["zsh", "-i"], env, ["jq --version", 'print -r -- "RC:$?:END"'], str(fx.root))
    b = shell_session(["bash", "-i"], env, ["jq --version", 'echo "RC:$?:END"'], str(fx.root))
    R.show("zsh with tools missing", z)
    R.check("zsh opens with every managed tool missing; a missing command is just not found",
            "RC:127:END" in z and "command not found: jq" in z and "nexus:" not in z, z[-400:])
    R.check("bash opens with every managed tool missing; a missing command is just not found",
            "RC:127:END" in b and "jq: command not found" in b, b[-400:])
    R.check("shell startup and a not-found command installed nothing", not fx.installs(), fx.installs())
    d = fx.run("doctor")
    R.check("doctor reports the missing tools (exit 1) and points at sync",
            d.returncode == 1 and len(re.findall(r"✗ \w+: [\d.]+ is not installed", d.stdout)) == N
            and "run: nexus sync" in d.stdout, d.stdout)
    r = fx.run("sync")
    R.check("sync reinstalls the missing tools", r.returncode == 0 and len(fx.installs()) == N, r.stdout + r.stderr)


def test_shells(fx, R):
    """Bash and Zsh initialize independently from a minimal environment."""
    env = fx.env(TERM="xterm-256color")
    z = shell_session(["zsh", "-i"], env, [
        'print -r -- "Z:${+functions[z]}:F:${+widgets[fzf-history-widget]}:L:${+aliases[ll]}:END"',
        'print -r -- "CD:$(whence -w cd):CAT:${+aliases[cat]}${+aliases[grep]}${+aliases[find]}${+aliases[ls]}:END"',
        'print -r -- "JQ:$(jq --version):NF:$MISE_NOT_FOUND_AUTO_INSTALL:END"',
        'print -r -- "FZF:$(command -v fzf):PR:$MISE_LOCKFILE_AUTO_PRUNE:LA:${aliases[la]}:END"',
        "z /tmp && pwd"], str(fx.root))
    R.show("zsh", z)
    R.check("zsh: zoxide (z), fzf key bindings and the ll alias are set up",
            "Z:1:F:1:L:1:END" in z, z[-600:])
    R.check("zsh: cd stays the builtin; cat, grep, find and ls are not aliased",
            "CD:cd: builtin:CAT:0000:END" in z, z[-600:])
    R.check("zsh: managed jq resolves and not-found auto-install is off",
            re.search(r"JQ:jq-1\.8\.\d+:NF:false:END", z), z[-600:])
    m = re.search(r"^FZF:(/.*?):PR:(.*?):LA:(.*?):END", z.replace("\r", ""), re.M)
    R.check("zsh: fzf is the managed copy, lockfile pruning is off, la lists hidden files in short format",
            m and "/mise/installs/fzf/" in m.group(1) and m.group(2) == "false"
            and re.search(r" -[aA]\b", m.group(3)) and not re.search(r" -\w*l", m.group(3)), z[-800:])
    R.check("zsh: no startup errors (plain prompt: the fixture does not install Starship)",
            not re.search(r"nexus:|not found|error", z, re.I), z[-600:])
    b = shell_session(["bash", "-i"], env, [
        'echo "Z:$(type -t z):F:$(type -t __fzf_history__):L:$(type -t ll):END"',
        'echo "CAT:$(type -t cat):$(type -t grep):$(type -t find):END"',
        'echo "CD:$(type -t cd):$(declare -f cd | grep -c __zsh_like_cd):$(declare -f cd | grep -c zoxide):END"',
        'echo "JQ:$(jq --version):END"',
        'echo "ED:$EDITOR:PR:$MISE_LOCKFILE_AUTO_PRUNE:FZF:$(command -v fzf):LA:$(alias la):END"'], str(fx.root))
    R.show("bash", b)
    R.check("bash: zoxide (z), fzf key bindings and the ll alias are set up",
            "Z:function:F:function:L:alias:END" in b, b[-600:])
    # mise's own Bash activation wraps cd to run its directory hook (as it did
    # before Nexus); the wrapper calls the builtin and zoxide is not involved.
    R.check("bash: cd is the builtin behind mise's hook wrapper, not zoxide",
            re.search(r"CD:(builtin:0|function:[1-9]\d*):0:END", b), b[-600:])
    R.check("bash: cat, grep and find are plain commands", "CAT:file:file:file:END" in b, b[-600:])
    R.check("bash: managed jq resolves; no startup errors",
            re.search(r"JQ:jq-1\.8\.\d+:END", b) and not re.search(r"nexus:|not found|error", b, re.I), b[-600:])
    m = re.search(r"ED:(\w*):PR:(\w*):FZF:(/.*?):LA:(.*?):END", b.replace("\r", ""))
    R.check("bash: an editor set in ~/.bashrc survives the hook; pruning off; managed fzf; short la",
            m and m.group(1) == "vi" and m.group(2) == "false" and "/mise/installs/fzf/" in m.group(3)
            and re.search(r" -[aA]\b", m.group(4)) and not re.search(r" -\w*l", m.group(4)), b[-800:])
    n = subprocess.run(["bash", "-c", '. "$HOME/.config/nexus/init.bash"; type -t z ll; echo "end:$?"'],
                       env=fx.env(), capture_output=True, text=True)
    R.check("non-interactive bash gets no aliases or functions from the hook",
            n.stdout.strip() == "end:1", n.stdout + n.stderr)
    empty = fx.root / "empty-home"
    empty.mkdir()
    shutil.copy2(fx.repo / "packages/zsh/.zshrc", empty / ".zshrc")
    bare = shell_session(["zsh", "-i"], fx.env(TERM="xterm-256color", PATH="/usr/bin:/bin", HOME=str(empty)),
                         ['print -r -- "ALIVE:$((6 * 7)):END"'], str(fx.project))
    R.check("zsh with the Nexus .zshrc but no other Nexus file still opens and runs commands",
            "ALIVE:42:END" in bare, bare[-200:])


def test_pull(fx, R):
    """--pull: fast-forward only, refuse dirty and diverged, restart afterwards."""
    origin, other = fx.root / "origin.git", fx.root / "other"
    git(fx.root, "clone", "-q", "--bare", str(fx.repo), str(origin))
    git(fx.repo, "remote", "add", "origin", str(origin))
    git(fx.repo, "fetch", "-q", "origin")
    git(fx.repo, "branch", "-q", "--set-upstream-to=origin/main", "main")
    git(fx.root, "clone", "-q", str(origin), str(other))

    def upstream_commit(name):
        (other / name).write_text("x\n")
        git(other, "add", name)
        git(other, "commit", "-q", "-m", name)
        git(other, "push", "-q", "origin", "main")

    head = lambda: git(fx.repo, "rev-parse", "HEAD").stdout.strip()

    r = fx.run("sync", "--pull")
    R.check("--pull with nothing new: exit 0, already up to date",
            r.returncode == 0 and "already up to date with origin/main" in r.stdout
            and "ahead" not in r.stdout, r.stdout + r.stderr)

    upstream_commit("upstream-1")
    start = head()
    r = fx.run("sync", "--pull", "--dry-run")
    R.check("--pull --dry-run reports the newer upstream and fetches nothing",
            r.returncode == 0 and "would fetch origin/main" in r.stdout and head() == start
            and git(fx.repo, "rev-parse", "origin/main").stdout.strip() == start, r.stdout + r.stderr)

    (fx.repo / "scratch").write_text("dirty\n")
    r = fx.run("sync", "--pull")
    R.check("--pull refuses a dirty repository (exit 1) and leaves HEAD alone",
            r.returncode == 1 and "uncommitted change" in r.stdout and head() == start, r.stdout + r.stderr)
    (fx.repo / "scratch").unlink()

    r = fx.run("sync", "--pull")
    R.show("sync --pull", r.stdout)
    R.check("--pull fast-forwards, restarts with the updated nexus and completes",
            r.returncode == 0 and head() != start and "restarting with the retrieved nexus" in r.stdout
            and "now running the retrieved nexus" in r.stdout and r.stdout.count("Nexus Workbench sync") == 2
            and (fx.repo / "upstream-1").exists(), r.stdout + r.stderr)

    # A locally broken revision is repaired by pulling the upstream fix.
    common = fx.repo / COMMON
    good = common.read_text()
    common.write_text(good.replace('jq = "1"', 'jq = "2"'))
    git(fx.repo, "commit", "-q", "-am", "broken declaration")
    git(fx.repo, "push", "-q", "origin", "main")
    git(other, "pull", "-q", "--ff-only")
    (other / COMMON).write_text(good)
    git(other, "commit", "-q", "-am", "fix declaration")
    git(other, "push", "-q", "origin", "main")
    start = head()
    plain = fx.run("sync")
    unmoved = head() == start
    r = fx.run("sync", "--pull")
    R.show("sync --pull repairing a broken revision", r.stdout + r.stderr)
    R.check("a broken local declaration stops a plain sync (exit 1)",
            plain.returncode == 1 and "lockfile was resolved for" in plain.stdout and unmoved, plain.stdout)
    R.check("sync --pull retrieves the upstream fix despite the broken local revision, then completes",
            r.returncode == 0 and head() != start and "fast-forwarded" in r.stdout
            and common.read_text() == good and "in sync" in r.stdout, r.stdout + r.stderr)

    # The incoming revision changes the running program: the new one takes over.
    entry = "packages/nexus/.local/bin/nexus"
    text = (other / entry).read_text()
    git(other, "pull", "-q", "--ff-only")
    (other / entry).write_text(text.replace('NEXUS_VERSION="0.1.0"', 'NEXUS_VERSION="9.9.9"')
                               .replace("now running the retrieved nexus", "now running REVISION-TWO"))
    git(other, "commit", "-q", "-am", "new cli")
    git(other, "push", "-q", "origin", "main")
    r = fx.run("sync", "--pull")
    R.check("after a pull that changes nexus itself, the retrieved program finishes the sync",
            r.returncode == 0 and "now running REVISION-TWO" in r.stdout
            and "now running the retrieved nexus" not in r.stdout
            and fx.run("--version").stdout == "nexus 9.9.9\n", r.stdout + r.stderr)

    # The incoming revision has no nexus at the expected path.
    git(other, "mv", entry, entry + "-moved")
    git(other, "commit", "-q", "-m", "move cli")
    git(other, "push", "-q", "origin", "main")
    start = head()
    r = fx.run("sync", "--pull")
    R.show("sync --pull, entry point gone", r.stdout + r.stderr)
    R.check("a retrieved revision without the nexus entry point: actionable error, sync does not continue",
            r.returncode == 1 and "has no executable nexus" in r.stdout and f"reset --keep {start[:7]}" in r.stdout
            and "Completed and left in place: pull" in r.stderr and "Preflight" not in r.stdout
            and "Traceback" not in r.stderr and "No such file" not in r.stderr, r.stdout + r.stderr)
    git(fx.repo, "reset", "-q", "--keep", start)
    git(other, "mv", entry + "-moved", entry)
    git(other, "commit", "-q", "-m", "restore cli")
    git(other, "push", "-q", "origin", "main")
    r = fx.run("sync", "--pull")
    R.check("the printed reset returns to a working nexus, and a later pull succeeds",
            r.returncode == 0 and "in sync" in r.stdout, r.stdout + r.stderr)

    (fx.repo / "local-only").write_text("x\n")
    git(fx.repo, "add", "local-only")
    git(fx.repo, "commit", "-q", "-m", "local")
    r, dr = fx.run("sync", "--pull"), fx.run("sync", "--pull", "--dry-run")
    R.check("a branch that is only ahead: nothing to pull, with a truthful count",
            r.returncode == 0 and "nothing to pull: 1 local commit ahead of origin/main" in r.stdout
            and "0 ahead" not in r.stdout and dr.returncode == 0
            and "nothing to pull" in dr.stdout and "would fetch" not in dr.stdout, r.stdout + dr.stdout)

    upstream_commit("upstream-2")
    start = head()
    r = fx.run("sync", "--pull")
    R.check("--pull refuses a diverged branch (exit 1) and leaves HEAD alone",
            r.returncode == 1 and "diverged" in r.stdout and head() == start
            and not (fx.repo / "upstream-2").exists(), r.stdout + r.stderr)

    git(fx.repo, "checkout", "-q", "--detach")
    r = fx.run("sync", "--pull")
    R.check("--pull refuses a detached HEAD (exit 1)", r.returncode == 1 and "detached" in r.stdout, r.stdout)
    git(fx.repo, "checkout", "-q", "main")

    git(fx.repo, "remote", "set-url", "origin", str(fx.root / "gone.git"))
    r = fx.run("sync", "--pull")
    R.check("--pull with an unreachable remote: exit 1, nothing changed",
            r.returncode == 1 and "git fetch origin failed" in r.stdout and "Nothing was changed" in r.stderr
            and head() == start, r.stdout + r.stderr)
    git(fx.repo, "remote", "set-url", "origin", str(origin))

    git(fx.repo, "branch", "-q", "side")
    git(fx.repo, "branch", "-q", "--set-upstream-to=side", "main")
    r = fx.run("sync", "--pull")
    R.check("--pull with a local branch as upstream is rejected as unsupported (exit 1)",
            r.returncode == 1 and "not supported" in r.stdout and "Nothing was changed" in r.stderr, r.stdout + r.stderr)
    git(fx.repo, "config", "--unset", "branch.main.merge")
    git(fx.repo, "config", "--unset", "branch.main.remote")
    r = fx.run("sync", "--pull")
    R.check("--pull without an upstream is refused (exit 1)",
            r.returncode == 1 and "no upstream" in r.stdout, r.stdout + r.stderr)


def test_bootstrap(fx, R):
    """bootstrap.sh plans without changing anything and delegates to nexus."""
    script = fx.repo / "bootstrap.sh"
    fresh = fx.root / "home-bootstrap"
    fresh.mkdir()
    env = fx.env(HOME=str(fresh))
    r = subprocess.run([str(script), "--dry-run"], env=env, capture_output=True, text=True)
    R.check("without a host file or --identity it stops and says what to do",
            r.returncode == 1 and "--identity" in r.stderr, r.stdout + r.stderr)
    r = subprocess.run([str(script), "--dry-run", "--identity", "nowhere"], env=env, capture_output=True, text=True)
    R.check("an unknown identity is rejected", r.returncode == 1 and "unknown identity" in r.stderr, r.stderr)
    r = subprocess.run([str(script), "--dry-run", "--identity", "skyforge"], env=env, capture_output=True, text=True)
    R.show("bootstrap --dry-run", r.stdout)
    R.check("--dry-run reports the plan and writes nothing",
            r.returncode == 0 and "will be created with identity 'skyforge'" in r.stdout
            and not list(fresh.iterdir()), (r.stdout + r.stderr, list(fresh.iterdir())))
    r = subprocess.run([str(script), "--dry-run"], env=fx.env(), capture_output=True, text=True)
    R.check("with the foundation and host file present it hands over to nexus sync --dry-run",
            r.returncode == 0 and "kept as is" in r.stdout and "dry run complete" in r.stdout, r.stdout + r.stderr)


    r = subprocess.run([str(script), "--dry-run", "--identity", "factory"], env=env, capture_output=True, text=True)
    R.check("--identity factory is normalized to skyforge in the plan",
            r.returncode == 0 and "will be created with identity 'skyforge'" in r.stdout, r.stdout + r.stderr)

    nosudo = fx.root / "home-nosudo"
    nosudo.mkdir()
    r = subprocess.run([str(script), "--identity", "wsl", "--yes"], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=fx.env(HOME=str(nosudo), PATH=fx.path_without("mise", "sudo")))
    R.check("packages missing and no sudo: clear message, exit 1, nothing written",
            r.returncode == 1 and "sudo is not installed" in r.stderr and "command not found" not in r.stderr
            and not list(nosudo.iterdir()), (r.stdout + r.stderr, list(nosudo.iterdir())))

    real = fx.root / "home-factory"
    real.mkdir()
    r = subprocess.run([str(script), "--identity", "factory", "--yes"], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=fx.env(HOME=str(real)), timeout=300)
    R.show("bootstrap --identity factory", r.stdout + r.stderr)
    host = real / ".config/nexus/host"
    R.check("a real bootstrap with --identity factory writes 'skyforge' and its sync completes",
            r.returncode == 0 and host.is_file() and "identity = skyforge" in host.read_text()
            and "factory" not in host.read_text() and "in sync" in r.stdout, r.stdout + r.stderr)
    s = fx.run("status", HOME=str(real))
    R.check("the host file bootstrap wrote is accepted by the CLI (status exit 0, no sudo needed)",
            s.returncode == 0 and "skyforge" in s.stdout and f"{N} in sync" in s.stdout, s.stdout + s.stderr)


TESTS = [test_basics, test_host_config, test_dry_run, test_conflict, test_override_before_sync,
         test_sync, test_idempotent, test_active_path, test_color, test_identity_change,
         test_precedence, test_lockfile_checks, test_inventory_guard, test_unverified, test_corrupt,
         test_stow_diagnostics, test_hook_check, test_recovery, test_lock_ownership, test_shells,
         test_pull, test_bootstrap]
# Tests before test_sync need no synced fixture; the rest build on it.
NEEDS_SYNC = TESTS[TESTS.index(test_sync) + 1:]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-k", dest="pattern", default="")
    ap.add_argument("--keep", action="store_true", help="keep the temporary directory")
    args = ap.parse_args()

    for tool in ("bash", "zsh", "git", "stow", "mise"):
        if not shutil.which(tool, path=BASE_PATH):
            raise SystemExit(f"{tool} not found on {BASE_PATH}")

    repo_before = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=REPO,
                                 capture_output=True, text=True).stdout
    root = tempfile.mkdtemp(prefix="nexus cli test ")
    R = Results(args.verbose)
    try:
        fx = Fixture(root)
        selected = [t for t in TESTS if args.pattern in t.__name__]
        if any(t in NEEDS_SYNC for t in selected) and test_sync not in selected:
            print("(fixture) syncing once so the selected tests have a deployed HOME")
            fx.run("sync")
        for test in selected:
            print(f"{test.__name__}: {test.__doc__.splitlines()[0]}")
            test(fx, R)
        print("repository:")
        after = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=REPO,
                               capture_output=True, text=True).stdout
        R.check("the real repository was not touched by the test run", after == repo_before, after)
    finally:
        if args.keep:
            print(f"kept: {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)

    print(f"\n{R.passed} passed, {len(R.failed)} failed")
    for name in R.failed:
        print(f"  - {name}")
    return 1 if R.failed else 0


if __name__ == "__main__":
    sys.exit(main())
