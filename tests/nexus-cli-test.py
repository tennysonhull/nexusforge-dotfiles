#!/usr/bin/env python3
"""Nexus CLI test harness (Python standard library only).

Copies this repository into a throwaway directory, gives it a throwaway HOME,
and drives the real `nexus` program there: host validation, dry runs, Stow
conflicts, locked installs, project isolation, precedence conflicts, failed
inspection, damaged installs, lockfile ownership, --pull, bootstrap and shell
initialization.

The fixture trims the common declaration to three small tools (jq, zoxide,
fzf), the operator declaration to two (neovim, shfmt), and declares every
other locked tool in a fixture fragment that no capability enables, so the
committed lockfile holds entries this host must not install and must not
remove. The fixture's Neovim configuration is a minimal Lazy.nvim setup with
one small plugin pinned to an old commit, plus two test hooks (count Neovim
starts; hold a start so it can be interrupted). The interruption of a first
install is also run once against the real LazyVim configuration, in a second
throwaway HOME. The temporary directory has a space in its name on purpose: HOME and
the repository path both contain whitespace throughout.

Usage:
    python3 tests/nexus-cli-test.py            # full suite (~6 min, downloads ~60 MB plus the LazyVim plugins)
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
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
BASE_PATH = "/usr/local/bin:/usr/bin:/bin"
COMMON = "packages/mise/.config/mise/conf.d/nexus-common.local.toml"
OPERATOR = "packages/mise-operator/.config/mise/conf.d/nexus-operator.local.toml"
LOCK = "packages/mise/.config/mise/mise.local.lock"
ACTIVE = ("jq", "zoxide", "fzf")
N = len(ACTIVE)
OPERATOR_TOOLS = ("neovim", "shfmt")
FIXTURE_FRAGMENT = "packages/mise-fixture/.config/mise/conf.d/nexus-fixture.local.toml"
NVIM = "packages/nvim/.config/nvim"
NVIM_LOCK = NVIM + "/lazy-lock.json"
# The fixture plugin, at a commit older than its branch head, and lazy.nvim itself.
PLUGIN, PLUGIN_OLD = "ts-comments.nvim", "123a9fb12e7229342f807ec9e6de478b1102b041"
LAZY_OLD = "85c7ff3711b730b4030d03144f6db6375044ae82"
OLD_RELEASES = "2025-01-01"  # lock cut-off that yields versions an update can advance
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
        # Operator tests must not depend on which apt packages this machine has.
        passthrough = '*) exec /usr/bin/dpkg-query "$@";; esac'
        self.op_path = self.fake_bin("dpkg-query", 'case "$*" in *build-essential|*tmux|*ncdu) printf "ii ";; '
                                     + passthrough) + ":" + BASE_PATH
        d = self.root / "fake-no-tmux"
        d.mkdir()
        (d / "dpkg-query").write_text('#!/bin/sh\ncase "$*" in *build-essential|*ncdu) printf "ii ";; *tmux) exit 1;; '
                                      + passthrough + "\n")
        (d / "dpkg-query").chmod(0o755)
        self.no_tmux_path = f"{d}:{BASE_PATH}"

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
        op_lines = [l for l in operator.read_text().splitlines() if tool.match(l) and '"aqua:' not in l]
        op_kept = [l for l in op_lines if tool.match(l).group(1) in OPERATOR_TOOLS]
        assert len(op_kept) == len(OPERATOR_TOOLS), op_lines
        operator.write_text('[tool_alias]\nneovim = "aqua:neovim/neovim"\n\n[tools]\n' + "\n".join(op_kept) + "\n")
        fixture = self.repo / FIXTURE_FRAGMENT
        fixture.parent.mkdir(parents=True)
        fixture.write_text("# Fixture: declared, but enabled by no capability.\n[tools]\n"
                           + "\n".join(moved + [l for l in op_lines if l not in op_kept]) + "\n")
        nvim = self.repo / NVIM
        shutil.rmtree(nvim)
        (nvim / "lua/config").mkdir(parents=True)
        (nvim / "init.lua").write_text('require("config.lazy")\n')
        (nvim / "lua/config/lazy.lua").write_text(
            '-- Test hooks: count every start; hold a start the way a first install\n'
            '-- holds Neovim, after cutting the working lockfile down as Lazy.nvim does.\n'
            'if vim.env.NEXUS_TEST_STARTS then\n'
            '  local f = io.open(vim.env.NEXUS_TEST_STARTS, "a"); f:write(table.concat(vim.v.argv, " ") .. "\\n"); f:close()\n'
            'end\n'
            'if vim.env.NEXUS_TEST_HOLD then\n'
            '  local w = io.open(vim.fn.stdpath("state") .. "/lazy-lock.json", "w"); w:write("{\\n}\\n"); w:close()\n'
            '  local f = io.open(vim.env.NEXUS_TEST_HOLD, "w"); f:write(tostring(vim.uv.os_getpid())); f:close()\n'
            '  vim.wait(120000, function() return false end)\n'
            'end\n'
            'local lazypath = vim.fn.stdpath("data") .. "/lazy/lazy.nvim"\n'
            'if not vim.uv.fs_stat(lazypath) then\n'
            '  vim.fn.system({ "git", "clone", "--filter=blob:none", "--branch=stable",\n'
            '    "https://github.com/folke/lazy.nvim.git", lazypath })\n'
            'end\n'
            'vim.opt.rtp:prepend(lazypath)\n'
            'require("lazy").setup({\n'
            '  spec = { { "folke/' + PLUGIN + '", lazy = false } },\n'
            '  lockfile = vim.fn.stdpath("state") .. "/lazy-lock.json",\n'
            '  checker = { enabled = false },\n'
            '})\n')
        (nvim / "lazy-lock.json").write_text(
            '{\n  "lazy.nvim": { "branch": "main", "commit": "' + LAZY_OLD + '" },\n'
            '  "' + PLUGIN + '": { "branch": "main", "commit": "' + PLUGIN_OLD + '" }\n}\n')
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

    def popen(self, *args, **extra):
        """Start nexus in its own process group, so signals can be aimed at it."""
        return subprocess.Popen([str(self.nexus), *args], cwd=str(self.root), env=self.env(**extra),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)

    def editor_state(self):
        d = self.home / ".local/state/nexus"
        return {"pending": (d / "editor.pending").exists(),
                "working": (self.home / ".local/state/nvim/lazy-lock.json")}

    def plugin_head(self, name):
        d = self.home / ".local/share/nvim/lazy" / name
        return git(d, "rev-parse", "HEAD", check=False).stdout.strip() if d.is_dir() else ""

    def lock_version(self, tool):
        m = re.search(r'^\[\[tools\.' + re.escape(tool) + r'\]\]\nversion = "([^"]+)"', self.lock.read_text(), re.M)
        return m.group(1) if m else None

    def lock_block(self, tool):
        m = re.search(r'^\[\[tools\.' + re.escape(tool) + r'\]\]\n.*?(?=^\[\[tools\.|\Z)', self.lock.read_text(), re.M | re.S)
        return m.group(0) if m else None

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
        "unknown capability": ("identity = wsl\ncapabilities = common nonesuch\n", "not available"),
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
            not re.search(r"would install (starship|eza|bat|fd|ripgrep|neovim|shfmt|delta)", r.stdout), r.stdout)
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
    fx.lock.write_text(original + '\n[[tools.yq]]\nversion = "4.44.1"\n'
                       'backend = "aqua:mikefarah/yq"\nspecifiers = ["4.44"]\n')
    d = fx.run("doctor")
    R.show("doctor with foreign lock entry", d.stdout)
    R.check("doctor warns about a foreign lockfile entry",
            "entries no Nexus declaration asks for: yq" in d.stdout, d.stdout)
    R.check("doctor warns that the lockfile differs from the committed version",
            "lockfile differs from the committed version" in d.stdout, d.stdout)
    R.check("the foreign entry is left in place (no automatic removal)",
            "[[tools.yq]]" in fx.lock.read_text())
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
        results = [fx.run(*cmd, PATH=f"{fx.bin}:{BASE_PATH}")
                   for cmd in (("sync",), ("status",), ("doctor",), ("update", "tools"), ("update", "--check"))]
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


def test_operator(fx, R):
    """The operator capability: configuration, tools, prerequisites and editor plugins."""
    op = {"PATH": fx.op_path}
    nvim_dir = fx.home / ".config/nvim"
    fx.write_host("identity = wsl\ncapabilities = common operator\n")

    nvim_dir.mkdir(parents=True)
    (nvim_dir / "init.lua").write_text("-- my own editor config\n")
    y = fx.run("sync", **op)
    R.check("an existing ~/.config/nvim/init.lua blocks the sync at preflight and is preserved",
            y.returncode == 1 and "init.lua" in y.stdout and "never overwritten" in y.stdout
            and "Nothing was changed" in y.stderr and "Not run: links identity tools editor" in y.stderr
            and (nvim_dir / "init.lua").read_text() == "-- my own editor config\n", y.stdout + y.stderr)
    (nvim_dir / "init.lua").unlink()
    nvim_dir.rmdir()

    before = fx.snapshot()
    dry = fx.run("sync", "--dry-run", **op)
    R.show("operator sync --dry-run", dry.stdout)
    R.check("dry run previews operator links, tools and editor plugins, and changes nothing",
            dry.returncode == 0
            and all(f"would link ~/{p}" in dry.stdout for p in
                    (".config/nvim/init.lua", ".config/git/nexus.gitconfig", ".config/tmux/tmux.conf",
                     ".config/mise/conf.d/nexus-operator.local.toml"))
            and all(f"would install {t}" in dry.stdout for t in OPERATOR_TOOLS)
            and "would bring 2 plugins to the locked commit" in dry.stdout
            and fx.snapshot() == before, dry.stdout + str(diff_state(before, fx.snapshot())))

    lock_before, lazy_before = sha(fx.lock), sha(fx.repo / NVIM_LOCK)
    fx.mise_log.write_text("")
    y = fx.run("sync", cwd=fx.project, PATH=f"{fx.bin}:{fx.op_path}")
    R.show("operator sync", y.stdout + y.stderr)
    R.check("operator sync exits 0", y.returncode == 0, y.stdout + y.stderr)
    R.check("operator configuration is linked file by file",
            all((fx.home / p).is_symlink() for p in (".config/nvim/init.lua", ".config/nvim/lazy-lock.json",
                                                     ".config/git/nexus.gitconfig", ".config/tmux/tmux.conf"))
            and not nvim_dir.is_symlink())
    tools = {i.split("/")[0] for i in fx.installs()}
    R.check("exactly the common and operator tools of this host are installed; both mise lockfile and tree are untouched",
            tools == set(ACTIVE) | set(OPERATOR_TOOLS) and sha(fx.lock) == lock_before
            and git(fx.repo, "status", "--porcelain").stdout == "", (tools, git(fx.repo, "status", "--porcelain").stdout))
    calls = fx.mise_log.read_text().splitlines()
    installs = [c for c in calls if " install " in c]
    R.check("the one install is locked, global, and names only this host's tools",
            all(c.startswith("-C / ") for c in calls) and len(installs) == 1
            and installs[0].startswith("-C / install --locked ")
            and sorted(installs[0].split()[4:]) == sorted(ACTIVE + OPERATOR_TOOLS), calls)
    R.check("editor plugins are installed at the locked commits, not at the newest ones",
            fx.plugin_head(PLUGIN) == PLUGIN_OLD and fx.plugin_head("lazy.nvim") == LAZY_OLD
            and sha(fx.repo / NVIM_LOCK) == lazy_before and (nvim_dir / "lazy-lock.json").is_symlink(),
            (fx.plugin_head(PLUGIN), fx.plugin_head("lazy.nvim")))

    s, d = fx.run("status", **op), fx.run("doctor", **op)
    R.show("operator status", s.stdout)
    R.show("operator doctor", d.stdout)
    total = N + len(OPERATOR_TOOLS)
    R.check("status lists operator tools and the editor state (exit 0)",
            s.returncode == 0 and f"{total} managed tools, {total} in sync" in s.stdout
            and re.search(r"editor\s+2 plugins at locked commits", s.stdout)
            and re.search(r"neovim\s+0\.12\s+0\.12\.\d+\s+0\.12\.\d+\s+✓", s.stdout), s.stdout + s.stderr)
    R.check("doctor is healthy, names the operator packages and what is not version-locked",
            d.returncode == 0 and "operator system packages: build-essential tmux ncdu" in d.stdout
            and "editor: 2 plugins at locked commits" in d.stdout and "not version-locked: Mason" in d.stdout, d.stdout)
    R.check("doctor says how to include the shared Git settings while they are not included",
            "git config --global --add include.path ~/.config/git/nexus.gitconfig" in d.stdout, d.stdout)

    before = fx.snapshot()
    y = fx.run("sync", **op)
    R.check("a repeated operator sync changes nothing and does not start Neovim",
            y.returncode == 0 and "2 plugins at locked commits" in y.stdout and "restoring" not in y.stdout
            and fx.snapshot() == before, y.stdout + str(diff_state(before, fx.snapshot())))

    plugin = fx.home / ".local/share/nvim/lazy" / PLUGIN
    git(plugin, "checkout", "-q", "origin/main")
    moved = fx.plugin_head(PLUGIN)
    s, d = fx.run("status", **op), fx.run("doctor", **op)
    y = fx.run("sync", **op)
    R.check("a plugin moved off its locked commit is a problem for status and doctor (exit 1)",
            moved != PLUGIN_OLD and s.returncode == 1 and "1 of 2 plugins not at the locked commit" in s.stdout
            and d.returncode == 1 and "1 of 2 plugins not at the locked commit" in d.stdout and PLUGIN in d.stdout,
            s.stdout + d.stdout)
    R.check("sync restores the approved commit and leaves the plugin lockfile byte-identical",
            y.returncode == 0 and "restored: 2 plugins at locked commits" in y.stdout
            and fx.plugin_head(PLUGIN) == PLUGIN_OLD and sha(fx.repo / NVIM_LOCK) == lazy_before, y.stdout + y.stderr)

    d, y = fx.run("doctor", PATH=fx.no_tmux_path), fx.run("sync", PATH=fx.no_tmux_path)
    phrase = "system packages are not installed: tmux"
    R.check("a missing operator package is a doctor problem with the apt command; sync warns and still completes",
            d.returncode == 1 and phrase in d.stdout and "sudo apt-get install --no-upgrade tmux" in d.stdout
            and y.returncode == 0 and phrase in y.stdout and "in sync, 1 warning" in y.stdout, d.stdout + y.stdout)
    s, healthy = fx.run("status", PATH=fx.no_tmux_path), fx.run("status", **op)
    R.check("status shows the missing package and is not ready (exit 1), although every tool is in sync",
            s.returncode == 1 and re.search(r"system\s+not installed: tmux", s.stdout)
            and "sudo apt-get install --no-upgrade tmux" in s.stdout and f"{total} in sync" in s.stdout
            and "not ready: system packages" in s.stdout
            and healthy.returncode == 0 and re.search(r"system\s+3 packages installed: build-essential tmux ncdu", healthy.stdout),
            s.stdout + healthy.stdout)
    nodpkg = fx.path_without("dpkg-query")
    s, d, y = fx.run("status", PATH=nodpkg), fx.run("doctor", PATH=nodpkg), fx.run("sync", PATH=nodpkg)
    R.check("without dpkg-query the packages are 'not verified', never 'installed': status and doctor exit 1, sync warns",
            s.returncode == 1 and "not verified: dpkg-query is not available" in s.stdout
            and d.returncode == 1 and "system packages not verified" in d.stdout and "operator system packages:" not in d.stdout
            and y.returncode == 0 and "system packages not verified" in y.stdout and "1 warning" in y.stdout,
            s.stdout + d.stdout + y.stdout)

    managed = ":".join(p for p in fx.mise("bin-paths").stdout.splitlines() if p) + ":" + BASE_PATH
    r = subprocess.run(["nvim", "--headless", "+lua io.stdout:write('LAZY:' .. vim.fn.exists(':Lazy') .. ':' .. "
                        "tostring(pcall(require, 'ts-comments')) .. '\\n')", "+qa"],
                       env=fx.env(PATH=managed), capture_output=True, text=True, cwd=str(fx.root), timeout=120)
    R.check("managed Neovim starts headless with the linked configuration and loads the plugin without errors",
            r.returncode == 0 and "LAZY:2:true" in r.stdout and not re.search(r"E\d+:|Error", r.stdout + r.stderr),
            r.stdout + r.stderr)

    (fx.home / ".gitconfig").write_text("[include]\n\tpath = ~/.config/git/nexus.gitconfig\n[user]\n\tname = Tester\n"
                                         "[credential]\n\thelper = cache\n")
    d = fx.run("doctor", **op)
    genv = fx.env(PATH=fx.path_without("delta"), PAGER="cat")
    conf = lambda key: subprocess.run(["git", "config", "--get", key], env=genv, capture_output=True, text=True, cwd=str(fx.repo)).stdout.strip()
    pager = subprocess.run(["sh", "-c", conf("core.pager")], input="a diff\n", env=genv, capture_output=True, text=True)
    log = subprocess.run(["git", "log", "-1", "--format=%s"], env=genv, capture_output=True, text=True, cwd=str(fx.repo))
    R.check("once included, doctor accepts the Git settings; identity and credential helper stay the user's",
            "~/.gitconfig includes the shared Git settings" in d.stdout and conf("user.name") == "Tester"
            and conf("credential.helper") == "cache" and conf("merge.conflictStyle") == "zdiff3", d.stdout)
    R.check("the shared pager falls back to the ordinary pager where delta is missing; piped git output is plain",
            "delta" in conf("core.pager") and pager.returncode == 0 and pager.stdout == "a diff\n"
            and log.returncode == 0 and ESC not in log.stdout, (pager, log))
    (fx.home / ".gitconfig").unlink()

    tmux = shutil.which("tmux", path=managed)
    if tmux:
        sock = f"nexus-test-{os.getpid()}"
        r = subprocess.run([tmux, "-L", sock, "-f", str(fx.home / ".config/tmux/tmux.conf"), "start-server", ";",
                            "show-options", "-g", "mouse", ";", "show-options", "-s", "set-clipboard", ";", "kill-server"],
                           env=fx.env(PATH=managed, TERM="xterm-256color"), capture_output=True, text=True, timeout=30)
        R.check("tmux loads the shared configuration without errors",
                r.returncode == 0 and "mouse on" in r.stdout and "set-clipboard on" in r.stdout and not r.stderr.strip(),
                r.stdout + r.stderr)
        conf = str(fx.home / ".config/tmux/tmux.conf")
        r = subprocess.run([tmux, "-L", sock, "-f", conf, "start-server", ";", "source-file", conf, ";", "source-file", conf,
                            ";", "show-options", "-s", "terminal-features", ";", "kill-server"],
                           env=fx.env(PATH=managed, TERM="xterm-256color"), capture_output=True, text=True, timeout=30)
        R.check("reloading tmux.conf twice leaves exactly one truecolor entry",
                r.returncode == 0 and r.stdout.count("*:RGB") == 1, r.stdout + r.stderr)
    else:
        print("        (skipped) tmux is not installed on this machine: tmux.conf was not loaded")

    env = fx.env(TERM="xterm-256color")
    z = shell_session(["zsh", "-i"], env, ['print -r -- "ED:${EDITOR:-unset}:VI:${VISUAL:-unset}:NV:$(command -v nvim):END"'],
                      str(fx.root))
    b = shell_session(["bash", "-i"], env, ['echo "ED:${EDITOR:-unset}:NV:$(command -v nvim):END"'], str(fx.root))
    mz = re.search(r"^ED:(\w+):VI:(\w+):NV:(/.*?):END", z.replace("\r", ""), re.M)
    mb = re.search(r"^.*?ED:(\w+):NV:(/.*?):END", b.replace("\r", ""), re.M)
    R.check("zsh on an operator host: EDITOR and VISUAL default to the managed nvim",
            mz and mz.group(1) == "nvim" and mz.group(2) == "nvim" and "/mise/installs/neovim/" in mz.group(3), z[-500:])
    R.check("bash on an operator host: the EDITOR set in ~/.bashrc is kept, and nvim is the managed one",
            mb and mb.group(1) == "vi" and "/mise/installs/neovim/" in mb.group(2), b[-500:])
    bare = shell_session(["zsh", "-i"], fx.env(TERM="xterm-256color", PATH=fx.path_without("nvim"),
                                               MISE_DATA_DIR=str(fx.root / "no-mise-data")),
                         ['print -r -- "ED:${EDITOR:-unset}:END"'], str(fx.root))
    R.check("where no nvim exists no editor default is set", re.search(r"^ED:unset:END", bare.replace("\r", ""), re.M), bare[-300:])

    # Deselecting a capability removes nothing.
    fx.write_host("identity = wsl\ncapabilities = common\n")
    installs = fx.installs()
    y, s, d = fx.run("sync"), fx.run("status"), fx.run("doctor")
    R.check("back to common only: sync, status and doctor succeed and manage only the common tools",
            y.returncode == 0 and s.returncode == 0 and d.returncode == 0
            and f"{N} managed tools, {N} in sync" in s.stdout and "editor" not in s.stdout, y.stdout + s.stdout + d.stdout)
    R.check("nothing was removed: operator links, tools, plugins and lockfile entries are all still there",
            (nvim_dir / "init.lua").is_symlink() and fx.installs() == installs and fx.plugin_head(PLUGIN) == PLUGIN_OLD
            and sha(fx.lock) == lock_before, (fx.installs(), installs))
    R.check("doctor notes the leftover operator links and prints the command that removes them",
            "the 'operator' capability is not enabled, but its links are still deployed" in d.stdout
            and "-D mise-operator nvim git tmux" in d.stdout, d.stdout)
    r = fx.run("update", "editor")
    R.check("update editor on a common-only host does nothing and says why (exit 0)",
            r.returncode == 0 and "operator capability is not enabled" in r.stdout, r.stdout + r.stderr)
    fx.write_host("identity = wsl\ncapabilities = common operator\n")
    R.check("re-enabling operator needs no reinstall", fx.run("status", **op).returncode == 0)


def wait_for(cond, limit=60.0):
    end = time.time() + limit
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def own_temp(directory):
    """Temporary files nexus left behind (Neovim keeps a directory of its own there)."""
    return [p for p in directory.iterdir() if not p.name.startswith("nvim.")]


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_editor_safety(fx, R):
    """Editor lockfile ownership: the approved lockfile survives failure, hang-up and SIGKILL."""
    op = {"PATH": fx.op_path}
    approved = fx.repo / NVIM_LOCK
    link = fx.home / ".config/nvim/lazy-lock.json"
    working = fx.editor_state()["working"]
    pending = fx.home / ".local/state/nexus/editor.pending"
    lazy = fx.home / ".local/share/nvim/lazy"
    plugin = lazy / PLUGIN
    starts, hold = fx.root / "nvim-starts", fx.root / "nvim-hold"
    original = approved.read_bytes()
    porcelain = lambda: git(fx.repo, "status", "--porcelain").stdout
    newer = git(plugin, "rev-parse", "origin/main").stdout.strip()

    def count():
        """How often Neovim was started to restore plugins since the last call."""
        n = len([l for l in starts.read_text().splitlines() if "Lazy! restore" in l]) if starts.exists() else 0
        starts.unlink(missing_ok=True)
        return n

    def move_off():
        git(plugin, "checkout", "-q", "origin/main")

    def held_sync():
        """Start a sync whose Neovim stops in the middle, as a first install does."""
        hold.unlink(missing_ok=True)
        p = fx.popen("sync", NEXUS_TEST_HOLD=str(hold), **op)
        ready = wait_for(lambda: hold.exists() and hold.read_text().strip().isdigit(), 120)
        return p, ready, int(hold.read_text()) if ready else 0

    d = fx.run("doctor", **op)
    R.check("(setup) in sync: Lazy.nvim's working lockfile equals the approved one, which is committed",
            d.returncode == 0 and working.read_bytes() == original and not pending.exists()
            and "plugin lockfile matches the committed version" in d.stdout and newer != PLUGIN_OLD, d.stdout)

    # Success.
    move_off()
    y = fx.run("sync", NEXUS_TEST_STARTS=str(starts), **op)
    R.check("a successful restore leaves the approved lockfile byte-identical and still linked; one Neovim start",
            y.returncode == 0 and fx.plugin_head(PLUGIN) == PLUGIN_OLD and approved.read_bytes() == original
            and link.is_symlink() and not approved.is_symlink() and count() == 1, y.stdout + y.stderr)
    R.check("afterwards the working lockfile equals the approved one and no recovery marker is left",
            working.read_bytes() == original and not pending.exists(), working.read_text())

    # What Lazy.nvim does to its lockfile stays on this machine.
    managed = ":".join(p for p in fx.mise("bin-paths").stdout.splitlines() if p) + ":" + BASE_PATH
    subprocess.run(["nvim", "--headless", "+Lazy! update", "+qa"], env=fx.env(PATH=managed), capture_output=True,
                   text=True, cwd=str(fx.root), timeout=300)
    s, d = fx.run("status", **op), fx.run("doctor", **op)
    R.check("':Lazy update' run in Neovim moves the plugins and the working lockfile only: the approved lockfile is untouched",
            fx.plugin_head(PLUGIN) == newer and newer in working.read_text() and approved.read_bytes() == original
            and porcelain() == "", (fx.plugin_head(PLUGIN), working.read_text(), porcelain()))
    R.check("that drift is a problem for status and doctor (exit 1), and sync restores the approved commits",
            s.returncode == 1 and d.returncode == 1 and "not at the locked commit" in s.stdout
            and fx.run("sync", **op).returncode == 0 and fx.plugin_head(PLUGIN) == PLUGIN_OLD
            and working.read_bytes() == original, s.stdout + d.stdout)

    # A damaged working lockfile while the plugins are fine.
    working.write_text("{\n}\n")
    before = fx.snapshot()
    s, d, dry = fx.run("status", **op), fx.run("doctor", **op), fx.run("sync", "--dry-run", **op)
    R.check("a damaged working lockfile alone: doctor warns, the dry run would refresh it, and neither changes anything",
            s.returncode == 0 and d.returncode == 0 and "Lazy.nvim's working lockfile differs" in d.stdout
            and dry.returncode == 0 and "would refresh Lazy.nvim's working lockfile" in dry.stdout
            and fx.snapshot() == before, d.stdout + dry.stdout + str(diff_state(before, fx.snapshot())))
    y = fx.run("sync", NEXUS_TEST_STARTS=str(starts), **op)
    R.check("sync refreshes the working lockfile from the approved one without starting Neovim",
            y.returncode == 0 and "refreshed Lazy.nvim's working lockfile" in y.stdout
            and working.read_bytes() == original and count() == 0, y.stdout)

    # An ordinary failure: an approved commit that does not exist, and an entry no spec declares.
    text = original.decode().replace(PLUGIN_OLD, "0" * 40).replace(
        "{\n", '{\n  "ghost.nvim": { "branch": "main", "commit": "' + "1" * 40 + '" },\n', 1)
    approved.write_text(text)
    tmp = fx.root / "tmp-restore"
    tmp.mkdir()
    y = fx.run("sync", NEXUS_TEST_STARTS=str(starts), TMPDIR=str(tmp), **op)
    R.show("sync with an unreachable approved commit", y.stdout + y.stderr)
    R.check("a restore that cannot succeed stops after exactly three attempts (exit 1) and leaves no temporary files",
            y.returncode == 1 and count() == 3 and "sync stopped at: editor" in y.stdout
            and not own_temp(tmp), (y.stdout + y.stderr, list(tmp.iterdir())))
    R.check("the failed restore did not touch the (edited, uncommitted) approved lockfile",
            approved.read_text() == text and link.is_symlink(), approved.read_text())
    R.check("an unreachable approved commit is named, with what to do instead of repeating the sync",
            f"{PLUGIN}: the approved commit 0000000 could not be fetched from https://github.com/folke/{PLUGIN}" in y.stdout
            and "running sync again cannot help" in y.stdout and "approve a commit that exists" in y.stdout, y.stdout)
    R.check("a lockfile entry that no plugin spec declares is named, with how to remove it",
            "declared by no plugin spec, so Lazy.nvim never installs it: ghost.nvim" in y.stdout
            and f"remove the entry from {NVIM_LOCK}" in y.stdout, y.stdout)
    s, d, u = fx.run("status", **op), fx.run("doctor", **op), fx.run("update", "editor", **op)
    R.check("the unfinished restore is reported by status and doctor (exit 1); doctor also shows the uncommitted lockfile",
            s.returncode == 1 and "an editor restore" in s.stdout and "did not finish" in s.stdout
            and d.returncode == 1 and "did not finish" in d.stdout
            and "plugin lockfile differs from the committed version" in d.stdout, s.stdout + d.stdout)
    R.check("update editor refuses to start from an unfinished restore (exit 1) and changes nothing",
            u.returncode == 1 and "did not finish" in u.stdout and "nexus sync" in u.stdout
            and approved.read_text() == text, u.stdout + u.stderr)
    git(fx.repo, "checkout", "--", NVIM_LOCK)
    y = fx.run("sync", **op)
    R.check("with the approved lockfile corrected, sync completes and clears the marker",
            y.returncode == 0 and not pending.exists() and fx.plugin_head(PLUGIN) == PLUGIN_OLD
            and approved.read_bytes() == original and working.read_bytes() == original, y.stdout + y.stderr)

    # Hang-up while Neovim is in the middle of a restore.
    move_off()
    p, ready, nvim_pid = held_sync()
    truncated = working.read_text()
    os.kill(p.pid, signal.SIGHUP)
    out, err = p.communicate(timeout=60)
    R.check("a hang-up during the restore: nexus exits 129, says the approved lockfile is untouched, and stops its Neovim",
            ready and p.returncode == 129 and "was not touched" in err and "nexus sync" in err
            and wait_for(lambda: not pid_alive(nvim_pid), 20), (ready, p.returncode, out, err))
    R.check("the approved lockfile is byte-identical although the working lockfile was cut down; the marker is kept",
            approved.read_bytes() == original and truncated == "{\n}\n" and working.read_text() == "{\n}\n"
            and pending.exists() and porcelain() == "", (truncated, porcelain()))
    before = fx.snapshot()
    s, d, dry = fx.run("status", **op), fx.run("doctor", **op), fx.run("sync", "--dry-run", **op)
    R.show("status after an interrupted restore", s.stdout)
    R.check("status, doctor and the dry run all report the interrupted restore; none calls it healthy",
            s.returncode == 1 and "did not finish" in s.stdout and "1 of 2 plugins not at the locked commit" in s.stdout
            and d.returncode == 1 and "did not finish" in d.stdout
            and "did not finish" in dry.stdout and "would bring 1 plugin to the locked commit" in dry.stdout,
            s.stdout + d.stdout + dry.stdout)
    R.check("those three diagnostics changed nothing", fx.snapshot() == before, diff_state(before, fx.snapshot()))
    y = fx.run("sync", **op)
    R.check("the next sync completes the interrupted restore and verifies the plugin commits",
            y.returncode == 0 and "completing it from the approved lockfile" in y.stdout
            and "restored: 2 plugins at locked commits" in y.stdout and fx.plugin_head(PLUGIN) == PLUGIN_OLD
            and fx.plugin_head("lazy.nvim") == LAZY_OLD, y.stdout + y.stderr)
    R.check("after recovery: approved lockfile byte-identical, working lockfile equal to it, marker removed, doctor healthy",
            approved.read_bytes() == original and working.read_bytes() == original and not pending.exists()
            and fx.run("doctor", **op).returncode == 0)

    # SIGKILL: no trap runs, and the Neovim it started is orphaned.
    move_off()
    p, ready, nvim_pid = held_sync()
    os.kill(p.pid, signal.SIGKILL)
    p.communicate(timeout=60)
    R.check("SIGKILL during the restore: the approved lockfile is byte-identical and the marker survives",
            ready and p.returncode == -signal.SIGKILL and approved.read_bytes() == original and pending.exists(),
            (ready, p.returncode))
    s, y, u = fx.run("status", **op), fx.run("sync", **op), fx.run("update", "editor", **op)
    R.check("while the orphaned Neovim still runs, status says so (exit 1) and sync and update refuse to overlap it",
            pid_alive(nvim_pid) and s.returncode == 1 and "still in progress" in s.stdout
            and y.returncode == 1 and "still in progress" in y.stdout
            and u.returncode == 1 and "still in progress" in u.stdout and approved.read_bytes() == original,
            s.stdout + y.stdout + u.stdout)
    os.kill(nvim_pid, signal.SIGTERM)
    ended = wait_for(lambda: not pid_alive(nvim_pid), 20)
    s, d = fx.run("status", **op), fx.run("doctor", **op)
    R.check("once it has ended the restore is reported as unfinished (status and doctor exit 1)",
            ended and s.returncode == 1 and "did not finish" in s.stdout and d.returncode == 1, s.stdout + d.stdout)
    # A deliberate change of the desired state, made after the interruption.
    text = original.decode().replace(PLUGIN_OLD, newer)
    approved.write_text(text)
    y = fx.run("sync", **op)
    R.check("recovery follows the approved lockfile as it now is: an uncommitted edit is kept byte for byte and applied",
            y.returncode == 0 and approved.read_text() == text and fx.plugin_head(PLUGIN) == newer
            and working.read_text() == text and not pending.exists(), y.stdout + y.stderr)
    R.check("sync and doctor both point out that the plugin lockfile differs from the committed version",
            "plugin lockfile differs from the committed version" in y.stdout
            and "plugin lockfile differs from the committed version" in fx.run("doctor", **op).stdout, y.stdout)
    git(fx.repo, "checkout", "--", NVIM_LOCK)
    y = fx.run("sync", **op)
    R.check("discarding that edit and syncing returns to the committed plugin versions",
            y.returncode == 0 and fx.plugin_head(PLUGIN) == PLUGIN_OLD and approved.read_bytes() == original
            and porcelain() == "", y.stdout + porcelain())

    # Things beside the managed state that doctor should mention.
    stray = lazy / "stray.nvim"
    stray.mkdir()
    git(stray, "init", "-q")
    (fx.home / ".tmux.conf").write_text("set -g mouse off\n")
    d = fx.run("doctor", **op)
    R.check("doctor warns about a plugin that is installed but not in the lockfile, and about a legacy ~/.tmux.conf",
            d.returncode == 0 and "not in the plugin lockfile, so not pinned: stray.nvim" in d.stdout
            and "~/.tmux.conf exists, and tmux reads it instead" in d.stdout, d.stdout)
    (fx.home / ".tmux.conf").write_text("source-file ~/.config/tmux/tmux.conf\nset -g mouse off\n")
    d = fx.run("doctor", **op)
    R.check("a ~/.tmux.conf that sources the shared configuration is accepted", "~/.tmux.conf exists" not in d.stdout, d.stdout)
    (fx.home / ".tmux.conf").unlink()
    shutil.rmtree(stray)


def test_editor_lazyvim(fx, R):
    """The real LazyVim configuration: a first install cut off by a hang-up, then recovered."""
    repo, home = fx.root / "dotfiles-lazyvim", fx.root / "home-lazyvim"
    shutil.copytree(fx.repo, repo, symlinks=True)
    shutil.rmtree(repo / NVIM)
    shutil.copytree(REPO / NVIM, repo / NVIM)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "the real LazyVim configuration")
    (home / ".config/nexus").mkdir(parents=True)
    (home / ".config/nexus/host").write_text("identity = wsl\ncapabilities = common operator\n")
    # The tools the fixture already installed are reused; everything else is a fresh HOME.
    env = fx.env(HOME=str(home), PATH=fx.op_path, MISE_DATA_DIR=str(fx.home / ".local/share/mise"))
    nexus = str(repo / "packages/nexus/.local/bin/nexus")
    run = lambda *a: subprocess.run([nexus, *a], cwd=str(fx.root), env=env, capture_output=True, text=True, timeout=900)
    approved, working = repo / NVIM_LOCK, home / ".local/state/nvim/lazy-lock.json"
    pending = home / ".local/state/nexus/editor.pending"
    original = approved.read_bytes()
    want = dict(re.findall(r'"([^"]+)": \{ "branch": "[^"]+", "commit": "([0-9a-f]+)"', original.decode()))
    lazy = home / ".local/share/nvim/lazy"
    head = lambda n: git(lazy / n, "rev-parse", "HEAD", check=False).stdout.strip() if (lazy / n / ".git").is_dir() else ""

    p = subprocess.Popen([nexus, "sync"], cwd=str(fx.root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    wait_for(lambda: p.poll() is not None or (lazy.is_dir() and len(list(lazy.iterdir())) >= 6), 300)
    running = p.poll() is None
    boot = (head("lazy.nvim"), head("LazyVim"))
    os.killpg(p.pid, signal.SIGHUP)  # a closed terminal: nexus, Neovim and its git children all get it
    out, err = p.communicate(timeout=120)
    time.sleep(2)
    R.show("interrupted first install", out + err)
    R.check("(setup) the real configuration has its 32 plugins, and the first install was cut off part-way (exit 129)",
            len(want) == 32 and running and p.returncode == 129, (len(want), running, p.returncode, out[-600:] + err))
    R.check("lazy.nvim and LazyVim were in place at their approved commits before Neovim installed anything else",
            boot == (want["lazy.nvim"], want["LazyVim"]), boot)
    R.check("the approved lockfile is byte-identical, with all 32 entries, and the repository is clean",
            approved.read_bytes() == original and git(repo, "status", "--porcelain").stdout == "",
            git(repo, "status", "--porcelain").stdout)
    s, d, dry = run("status"), run("doctor"), run("sync", "--dry-run")
    R.check("status, doctor and the dry run report the unfinished install; none reports a healthy editor",
            s.returncode == 1 and "did not finish" in s.stdout and re.search(r"\d+ of 32 plugins not at the locked commit", s.stdout)
            and d.returncode == 1 and "did not finish" in d.stdout and "did not finish" in dry.stdout
            and "32 plugins at locked commits" not in s.stdout + d.stdout + dry.stdout, s.stdout + d.stdout + dry.stdout)
    y = run("sync")
    R.show("recovering sync", y.stdout + y.stderr)
    off = {n: head(n) for n, c in want.items() if head(n) != c}
    R.check("the next sync completes the install: all 32 plugins at their approved commits (exit 0)",
            y.returncode == 0 and not off and "restored: 32 plugins at locked commits" in y.stdout, (y.stdout + y.stderr, off))
    R.check("the approved lockfile is still byte-identical, the working lockfile equals it, the marker is gone",
            approved.read_bytes() == original and working.read_bytes() == original and not pending.exists())
    s, d = run("status"), run("doctor")
    R.check("status and doctor are healthy afterwards", s.returncode == 0 and d.returncode == 0
            and "32 plugins at locked commits" in s.stdout, s.stdout + d.stdout)


def test_update(fx, R):
    """nexus update: read-only checks, in-family advancement, pins, family changes, partial failure."""
    try:
        _test_update(fx, R)
    finally:
        git(fx.repo, "checkout", "--", ".", check=False)
        fx.write_host("identity = wsl\ncapabilities = common\n")
        R.check("(teardown) repository clean, host back to the common capability",
                git(fx.repo, "status", "--porcelain").stdout == "" and fx.run("sync").returncode == 0)


def _test_update(fx, R):
    op = {"PATH": fx.op_path}
    lazy_lock = fx.repo / NVIM_LOCK
    porcelain = lambda: git(fx.repo, "status", "--porcelain").stdout
    head = lambda: git(fx.repo, "rev-parse", "HEAD").stdout.strip()

    R.check("update without a target is a usage error (exit 2); --help exits 0",
            fx.run("update").returncode == 2 and fx.run("update", "sideways").returncode == 2
            and fx.run("update", "--help").returncode == 0)

    # Start from an older approved state: lock jq and shfmt as of an old cut-off.
    # (mise never moves a locked version backwards, so the two entries are
    # dropped and resolved afresh.)
    text = fx.lock.read_text()
    for tool in ("jq", "shfmt"):
        text = text.replace(fx.lock_block(tool), "")
    fx.lock.write_text(text)
    r = fx.mise("lock", "--global", "--platform", "linux-x64,linux-arm64",
                "--minimum-release-age", OLD_RELEASES, "jq", "shfmt", MISE_LOCKFILE_AUTO_PRUNE="false")
    y = fx.run("sync", **op)
    git(fx.repo, "commit", "-q", "-am", "older approved lockfile")
    old_jq, old_shfmt = fx.lock_version("jq"), fx.lock_version("shfmt")
    R.check("(setup) the fixture is synced to older locked versions of jq and shfmt",
            r.returncode == 0 and y.returncode == 0 and old_jq.startswith("1.7") and old_shfmt.startswith("3.1")
            and porcelain() == "", (r.stderr[-300:], y.stdout, old_jq, old_shfmt))
    committed = fx.lock.read_bytes()
    inactive = {t: fx.lock_block(t) for t in ("starship", "eza", "btop", "delta")}

    personal = fx.home / ".config/mise/config.toml"
    personal.write_text('[tools]\nyq = "4.44"\n')
    before = fx.snapshot()
    fx.mise_log.write_text("")
    c = fx.run("update", "--check", cwd=fx.project, PATH=f"{fx.bin}:{fx.op_path}")
    R.show("update --check", c.stdout + c.stderr)
    R.check("--check lists the in-family updates with declared, locked and new versions (exit 0)",
            c.returncode == 0 and re.search(r"jq\s+1\s+" + re.escape(old_jq) + r"\s+→ 1\.\d+\.\d+", c.stdout)
            and re.search(r"shfmt\s+3\s+" + re.escape(old_shfmt) + r"\s+→ 3\.\d+\.\d+", c.stdout)
            and re.search(r"fzf\s+0\.75\s+0\.75\.\d+\s+current", c.stdout)
            and "2 tools would change" in c.stdout, c.stdout + c.stderr)
    R.check("--check reports the editor plugins that are behind, and what no lockfile covers",
            "2 of 2 plugins would be advanced to the head of their branch" in c.stdout and PLUGIN in c.stdout
            and "are not version-locked" in c.stdout, c.stdout)
    R.check("--check names the tools it cannot update from this host instead of touching them",
            re.search(r"not checked, their capability is not enabled on this host:.*starship", c.stdout), c.stdout)
    R.check("--check changed nothing: manifests, lockfiles, installs, plugins, personal and project files",
            fx.snapshot() == before and "nothing was changed" in c.stdout, diff_state(before, fx.snapshot()))
    calls = fx.mise_log.read_text().splitlines()
    locks = [c_ for c_ in calls if c_.startswith("-C / lock ")]
    R.check("--check runs mise only at global scope, never installs, and its one lock call is a named dry run",
            all(c_.startswith("-C / ") for c_ in calls) and len(locks) == 1 and "--dry-run" in locks[0]
            and set(locks[0].split()[-(N + len(OPERATOR_TOOLS)):]) == set(ACTIVE + OPERATOR_TOOLS)
            and not [c_ for c_ in calls if re.search(r"\b(install|upgrade|use|prune)\b", c_)], calls)

    fx.mise_log.write_text("")
    u = fx.run("update", "tools", cwd=fx.project, PATH=f"{fx.bin}:{fx.op_path}")
    R.show("update tools", u.stdout + u.stderr)
    new_jq = fx.lock_version("jq")
    R.check("update tools advances jq and shfmt inside their declared families (exit 0)",
            u.returncode == 0 and new_jq != old_jq and new_jq.startswith("1.") and fx.lock_version("shfmt").startswith("3.")
            and fx.lock_version("shfmt") != old_shfmt and f"jq {old_jq} → {new_jq}" in u.stdout, u.stdout + u.stderr)
    R.check("no other tool left its family or moved: zoxide 0.10.x, fzf 0.75.x, neovim 0.12.x",
            fx.lock_version("zoxide").startswith("0.10.") and fx.lock_version("fzf").startswith("0.75.")
            and fx.lock_version("neovim").startswith("0.12."))
    R.check("lockfile entries of tools this host does not manage are byte-identical",
            all(fx.lock_block(t) == block and block for t, block in inactive.items()))
    R.check("only the lockfile changed; it is left uncommitted, and no declaration was edited",
            porcelain() == f" M {LOCK}\n" and "changed and left uncommitted" in u.stdout and "git" in u.stderr, porcelain())
    R.check("the new version is installed and the previous one is kept",
            f"jq/{new_jq}" in fx.installs() and f"jq/{old_jq}" in fx.installs(), fx.installs())
    backups = list((fx.home / ".local/state/nexus/backup").glob("update-*/mise.local.lock"))
    R.check("a copy of the previous lockfile was kept outside the repository",
            len(backups) == 1 and backups[0].read_bytes() == committed, backups)
    R.check("personal and project tools were not touched",
            personal.read_text() == '[tools]\nyq = "4.44"\n' and not (fx.home / ".config/mise/mise.lock").exists()
            and not any(i.startswith(("yq/", "jq/1.6")) for i in fx.installs())
            and (fx.project / "mise.toml").read_text() == fx.project_toml
            and [p.name for p in fx.project.iterdir()] == ["mise.toml"], fx.installs())
    calls = fx.mise_log.read_text().splitlines()
    R.check("every mise call of the update was global and named the managed tools",
            all(c_.startswith("-C / ") for c_ in calls)
            and all(set(c_.split()[-(N + len(OPERATOR_TOOLS)):]) == set(ACTIVE + OPERATOR_TOOLS)
                    for c_ in calls if re.search(r"^-C / (lock|install) ", c_)), calls)
    personal.unlink()
    s, d = fx.run("status", **op), fx.run("doctor", **op)
    R.check("afterwards status is healthy and doctor points out the uncommitted lockfile",
            s.returncode == 0 and d.returncode == 0 and "lockfile differs from the committed version" in d.stdout,
            s.stdout + d.stdout)
    again = fx.run("update", "tools", **op)
    R.check("a second update finds nothing to do and changes nothing",
            again.returncode == 0 and "already up to date" in again.stdout and fx.lock_version("jq") == new_jq, again.stdout)

    git(fx.repo, "checkout", "--", LOCK)
    y, s = fx.run("sync", **op), fx.run("status", **op)
    R.check("discarding the lockfile change and syncing returns to the approved versions, offline-capable",
            y.returncode == 0 and "already at locked versions" in y.stdout and s.returncode == 0
            and re.search(r"jq\s+1\s+" + re.escape(old_jq), s.stdout), y.stdout + s.stdout)

    # Exact pin and a deliberate family change, both made by editing declarations.
    common = fx.repo / COMMON
    declared = common.read_text()
    common.write_text(declared.replace('jq = "1"', f'jq = "{old_jq}"').replace('zoxide = "0.10"', 'zoxide = "0.9"'))
    c = fx.run("update", "tools", "--dry-run", **op)
    R.show("update tools --dry-run after editing declarations", c.stdout)
    R.check("the check shows the edited declarations as deliberate changes and never crosses a family by itself",
            c.returncode == 0 and re.search(r"zoxide\s+0\.9\s+0\.10\.\d+\s+→ 0\.9\.\d+ \(declaration changed\)", c.stdout)
            and re.search(r"zoxide.*exists outside the declared family", c.stdout)
            and re.search(r"jq\s+" + re.escape(old_jq) + r".*\(declaration changed\).*exists outside the declared family", c.stdout)
            and fx.lock.read_bytes() == committed, c.stdout)
    u = fx.run("update", "tools", **op)
    R.check("applying it pins jq exactly and moves zoxide to the declared family",
            u.returncode == 0 and fx.lock_version("jq") == old_jq and f'specifiers = ["{old_jq}"]' in fx.lock_block("jq")
            and fx.lock_version("zoxide").startswith("0.9."), u.stdout + u.stderr)
    R.check("the family change and the pin are visible as edits to both the declaration and the lockfile",
            porcelain() == f" M {COMMON}\n M {LOCK}\n", porcelain())
    c = fx.run("update", "tools", "--dry-run", **op)
    R.check("an exactly pinned tool is reported as pinned and is not advanced",
            re.search(r"jq\s+" + re.escape(old_jq) + r"\s+" + re.escape(old_jq) + r"\s+pinned exactly", c.stdout), c.stdout)
    git(fx.repo, "checkout", "--", ".")
    fx.run("sync", **op)

    # A failure after the lockfile was advanced.
    failing = fx.fake_bin("mise", 'case "$*" in *"install --locked"*) echo "mise ERROR simulated download failure" >&2; '
                                  'exit 1;; *) exec ' + MISE_BIN + ' "$@";; esac')
    u = fx.run("update", "tools", PATH=f"{failing}:{fx.op_path}")
    R.show("update tools with a failing install", u.stdout + u.stderr)
    R.check("a failed install after the lock step: exit 1, says what changed, where the copy is, how to finish or abandon",
            u.returncode == 1 and "the lockfile was advanced, but installing the new versions failed" in u.stdout
            and "finish:  nexus sync" in u.stdout and "abandon: cp " in u.stdout
            and "update stopped at: tools: install" in u.stdout and f"Changed and left in place: {LOCK}" in u.stderr
            and "Copies from before the update" in u.stderr and fx.lock_version("jq") != old_jq, u.stdout + u.stderr)
    y, s = fx.run("sync", **op), fx.run("status", **op)
    R.check("nexus sync completes the interrupted update",
            y.returncode == 0 and s.returncode == 0 and f"jq/{fx.lock_version('jq')}" in fx.installs(), y.stdout + s.stdout)
    git(fx.repo, "checkout", "--", ".")
    fx.run("sync", **op)

    personal.write_text('[tools]\njq = "1.7"\n')
    u = fx.run("update", "tools", **op)
    personal.unlink()
    m = fx.run("update", "tools", PATH=fx.path_without("mise"))
    R.check("update refuses while a tool is overridden or mise cannot be inspected, and changes nothing",
            u.returncode == 1 and "overrides it" in u.stdout and "Nothing was changed" in u.stderr
            and m.returncode == 1 and "mise is not on PATH" in m.stdout and fx.lock.read_bytes() == committed,
            u.stdout + m.stdout)

    # Editor: check, advance, restore.
    lazy_before = lazy_lock.read_bytes()
    offline = {"https_proxy": "http://127.0.0.1:9", "HTTPS_PROXY": "http://127.0.0.1:9"}
    tmp = fx.root / "tmp-update"
    tmp.mkdir()
    before = fx.snapshot()
    c = fx.run("update", "editor", "--dry-run", TMPDIR=str(tmp), **op, **offline)
    u = fx.run("update", "editor", TMPDIR=str(tmp), **op, **offline)
    R.show("update editor --dry-run, offline", c.stdout + c.stderr)
    R.check("offline, the editor check is reported as unverified and exits 1; it never says current or up to date",
            c.returncode == 1 and "could not be inspected for any of the 2 plugins" in c.stdout
            and "check incomplete" in c.stdout and "up to date" not in c.stdout and "head of its branch" not in c.stdout
            and "check complete" not in c.stdout, c.stdout + c.stderr)
    R.check("offline, update editor refuses to run (exit 1); nothing changed and no temporary files are left",
            u.returncode == 1 and "not updating on an incomplete inspection" in u.stdout and "Nothing was changed" in u.stderr
            and fx.snapshot() == before and not own_temp(tmp),
            u.stdout + u.stderr + str(diff_state(before, fx.snapshot())) + str(list(tmp.iterdir())))
    lazy_lua = fx.repo / NVIM / "lua/config/lazy.lua"
    lua = lazy_lua.read_text()
    lazy_lua.write_text(lua.replace("lazy = false }", 'lazy = false, version = "*" }'))
    c = fx.run("update", "editor", "--dry-run", **op)
    lazy_lua.write_text(lua)
    R.show("update editor --dry-run with a version constraint", c.stdout)
    R.check("newer branch commits of a version-constrained plugin are reported as observed, not as an eligible update",
            lua != lazy_lua.read_text().replace("lazy = false }", "x") and c.returncode == 0
            and "1 of 2 plugins would be advanced to the head of their branch" in c.stdout
            and "held by a constraint that was not evaluated" in c.stdout and f"{PLUGIN} (version *)" in c.stdout
            and porcelain() == "", c.stdout + porcelain())
    c = fx.run("update", "editor", "--dry-run", **op)
    R.check("update editor --dry-run reports the newer commits and changes neither lockfile nor checkouts",
            c.returncode == 0 and "2 of 2 plugins would be advanced to the head of their branch" in c.stdout
            and lazy_lock.read_bytes() == lazy_before and fx.plugin_head(PLUGIN) == PLUGIN_OLD, c.stdout + c.stderr)
    u = fx.run("update", "editor", **op)
    R.show("update editor", u.stdout + u.stderr)
    new_plugin = fx.plugin_head(PLUGIN)
    R.check("update editor advances the plugins and approves the new commits in the repository lockfile; the link is kept",
            u.returncode == 0 and new_plugin != PLUGIN_OLD and new_plugin in lazy_lock.read_text()
            and (fx.home / ".config/nvim/lazy-lock.json").is_symlink() and not lazy_lock.is_symlink()
            and f"{PLUGIN} {PLUGIN_OLD[:7]} → {new_plugin[:7]}" in u.stdout
            and porcelain() == f" M {NVIM_LOCK}\n" and NVIM_LOCK in u.stdout
            and fx.editor_state()["working"].read_bytes() == lazy_lock.read_bytes() and not fx.editor_state()["pending"],
            u.stdout + u.stderr + porcelain())
    R.check("status is healthy at the new plugin versions, which are uncommitted",
            fx.run("status", **op).returncode == 0 and head() == git(fx.repo, "rev-parse", "HEAD").stdout.strip())
    git(fx.repo, "checkout", "--", NVIM_LOCK)
    s, y = fx.run("status", **op), fx.run("sync", **op)
    R.check("discarding the plugin lockfile change and syncing restores the approved commits",
            s.returncode == 1 and y.returncode == 0 and fx.plugin_head(PLUGIN) == PLUGIN_OLD
            and lazy_lock.read_bytes() == lazy_before, s.stdout + y.stdout)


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
    assert re.search(r'NEXUS_VERSION="\d+\.\d+\.\d+"', text)
    (other / entry).write_text(re.sub(r'NEXUS_VERSION="[\d.]+"', 'NEXUS_VERSION="9.9.9"', text)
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


def test_capabilities(fx, R):
    """The secrets and containers capabilities: selection, local readiness, and nothing run by diagnostics."""
    NEW = ("doppler", "podman", "uidmap", "passt", "dbus-user-session")
    passthrough = '*) exec /usr/bin/dpkg-query "$@";; esac'
    glob = lambda names: "|".join(f'"-W "*{n}' for n in names)
    have = fx.fake_bin("dpkg-query", f'case "$*" in {glob(("build-essential", "tmux", "ncdu") + NEW)}) printf "ii ";; ' + passthrough)
    d = fx.root / "fake-dpkg-none"
    d.mkdir()
    (d / "dpkg-query").write_text(f'#!/bin/sh\ncase "$*" in {glob(("build-essential", "tmux", "ncdu"))}) printf "ii ";; '
                                  f'{glob(NEW)}) exit 1;; {passthrough}\n')
    (d / "dpkg-query").chmod(0o755)
    calls = fx.root / "b2-calls.log"
    tools = fx.root / "fake-b2"
    tools.mkdir()
    for name, version in (("podman", "podman version 5.4.2"), ("doppler", "v3.77.1")):
        (tools / name).write_text(f'#!/bin/sh\nprintf \'{name} %s\\n\' "$*" >>"{calls}"\n'
                                  f'case "$1" in --version) echo "{version}";; *) exit 99;; esac\n')
    for name in ("newuidmap", "newgidmap", "pasta"):
        (tools / name).write_text("#!/bin/sh\nexit 0\n")
    for f in tools.iterdir():
        f.chmod(0o755)
    me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    subid = fx.root / "subid"
    subid.mkdir()
    for kind in ("subuid", "subgid"):
        (subid / kind).write_text(f"someone-else:100000:65536\n{me}:165536:65536\n")
    bare = fx.path_without("podman", "doppler", "newuidmap", "newgidmap", "pasta", "dpkg-query", "docker")
    ready = {"PATH": f"{have}:{tools}:{bare}", "NEXUS_SUBID_DIR": str(subid), "DOPPLER_TOKEN": None, "DOCKER_HOST": None}
    absent = {"PATH": f"{d}:{bare}", "NEXUS_SUBID_DIR": str(subid)}
    host = lambda caps: fx.write_host(f"identity = wsl\ncapabilities = {caps}\n")

    # Selection.
    host("secrets")
    a = fx.run("status", **ready)
    host("common secrets secrets")
    b = fx.run("status", **ready)
    host("common vault")
    c = fx.run("status", **ready)
    R.check("capabilities still need 'common', reject duplicates and unknown names, and list what is known",
            a.returncode == 1 and "must include 'common'" in a.stderr and b.returncode == 1 and "more than once" in b.stderr
            and c.returncode == 1 and "known: common operator secrets containers" in c.stderr, a.stderr + b.stderr + c.stderr)

    host("common secrets")
    s, dr = fx.run("status", **ready), fx.run("doctor", **ready)
    R.show("status, common + secrets", s.stdout)
    R.check("secrets alone (no operator, no containers): status exit 0 with a secrets line and no containers or editor line",
            s.returncode == 0 and re.search(r"secrets\s+doppler 3\.77\.1 · authentication and access are not checked here", s.stdout)
            and re.search(r"system\s+1 package installed: doppler", s.stdout)
            and "containers " not in s.stdout and "editor " not in s.stdout and f"{N} in sync" in s.stdout, s.stdout + s.stderr)
    R.check("doctor separates what it established (installed, runs) from what it did not (authentication, access, injection)",
            dr.returncode == 0 and "secrets system packages: doppler" in dr.stdout and "doppler 3.77.1 runs" in dr.stdout
            and "not checked here: authentication, project access and secret injection" in dr.stdout
            and "tests/smoke/doppler.sh" in dr.stdout and "Containers" not in dr.stdout, dr.stdout)

    host("common containers")
    s, dr = fx.run("status", **ready), fx.run("doctor", **ready)
    R.show("doctor, common + containers", dr.stdout)
    R.check("containers alone: status exit 0 with a containers line and no secrets line",
            s.returncode == 0
            and re.search(r"containers podman 5\.4\.2 · rootless prerequisites in place · runtime not exercised here", s.stdout)
            and "secrets " not in s.stdout and "doppler" not in s.stdout, s.stdout + s.stderr)
    R.check("doctor reports package, CLI and rootless prerequisites separately, and says the runtime was not exercised",
            dr.returncode == 0 and "containers system packages: podman uidmap passt dbus-user-session" in dr.stdout
            and "podman 5.4.2 runs" in dr.stdout and "rootless prerequisites: newuidmap, newgidmap" in dr.stdout
            and "not checked here: that containers actually run" in dr.stdout and "Secrets" not in dr.stdout, dr.stdout)

    # All four together: nothing of the existing capabilities is disturbed.
    host("common operator secrets containers")
    lock_before, lazy_before = sha(fx.lock), sha(fx.repo / NVIM_LOCK)
    calls.write_text("")
    before = fx.snapshot()
    s, dr, dry = fx.run("status", **ready), fx.run("doctor", **ready), fx.run("sync", "--dry-run", **ready)
    R.show("status, all four capabilities", s.stdout)
    total = N + len(OPERATOR_TOOLS)
    R.check("all four capabilities: status exit 0 with tools, editor, secrets, containers and all 8 system packages",
            s.returncode == 0 and f"{total} managed tools, {total} in sync" in s.stdout and "plugins at locked commits" in s.stdout
            and "secrets " in s.stdout and "containers " in s.stdout and re.search(r"system\s+8 packages installed", s.stdout)
            and dr.returncode == 0, s.stdout + dr.stdout)
    R.check("the dry run reports both as locally ready and, like status and doctor, changes nothing",
            dry.returncode == 0 and "secrets: doppler 3.77.1, local prerequisites in place" in dry.stdout
            and "containers: podman 5.4.2, local prerequisites in place" in dry.stdout and fx.snapshot() == before,
            dry.stdout + str(diff_state(before, fx.snapshot())))
    y = fx.run("sync", **ready)
    ran = sorted(set(calls.read_text().splitlines()))
    R.check("status, doctor, the dry run and a real sync ran nothing but the two version queries: no secret fetch, no container",
            y.returncode == 0 and ran == ["doppler --version --no-check-version", "podman --version"], (y.stdout + y.stderr, ran))
    R.check("that sync deployed nothing for the new capabilities and left both lockfiles and the tree untouched",
            sha(fx.lock) == lock_before and sha(fx.repo / NVIM_LOCK) == lazy_before
            and git(fx.repo, "status", "--porcelain").stdout == "" and "9 packages already linked" in y.stdout
            and not (fx.home / ".config/containers").exists() and not (fx.home / ".doppler").exists(), y.stdout)

    # Not installed.
    s, dr, y = fx.run("status", **absent), fx.run("doctor", **absent), fx.run("sync", **absent)
    R.show("doctor, new packages missing", dr.stdout)
    R.check("missing packages: status is not ready (exit 1) and names them with the apt command; the tools are still in sync",
            s.returncode == 1 and re.search(r"system\s+not installed: doppler podman uidmap passt dbus-user-session", s.stdout)
            and re.search(r"secrets\s+doppler is not on PATH", s.stdout) and re.search(r"containers podman is not on PATH", s.stdout)
            and f"{total} in sync" in s.stdout and "not ready: system packages" in s.stdout, s.stdout)
    R.check("missing packages: doctor exit 1, pointing at bootstrap for Doppler's repository; sync warns, never elevates, exit 0",
            dr.returncode == 1 and "system packages are not installed: doppler podman" in dr.stdout
            and "bootstrap.sh sets it up" in dr.stdout and y.returncode == 0 and "secrets: not ready" in y.stdout
            and "containers: not ready" in y.stdout and "sudo apt-get install --no-upgrade doppler" in y.stdout
            and re.search(r"in sync, \d+ warnings", y.stdout), dr.stdout + y.stdout)

    # Inspection mechanisms that are not available are never "healthy".
    nodpkg = dict(ready, PATH=f"{tools}:{bare}")
    s, dr = fx.run("status", **nodpkg), fx.run("doctor", **nodpkg)
    R.check("without dpkg-query the new packages are 'not verified' (status and doctor exit 1), though both CLIs run",
            s.returncode == 1 and "not verified: dpkg-query is not available" in s.stdout and "doppler 3.77.1" in s.stdout
            and dr.returncode == 1 and "system packages not verified" in dr.stdout and "podman 5.4.2 runs" in dr.stdout, s.stdout + dr.stdout)
    empty = fx.root / "subid-none"
    empty.mkdir()
    dr = fx.run("doctor", **dict(ready, NEXUS_SUBID_DIR=str(empty)))
    (empty / "subuid").write_text("someone-else:100000:65536\n")
    (empty / "subgid").write_text(f"{me}:100000:1000\n")
    s, d2 = fx.run("status", **dict(ready, NEXUS_SUBID_DIR=str(empty))), fx.run("doctor", **dict(ready, NEXUS_SUBID_DIR=str(empty)))
    R.check("unreadable subuid/subgid files are 'not verified', and missing or short ranges are a problem (exit 1)",
            dr.returncode == 1 and dr.stdout.count("not verified: ") == 2 and "subuid cannot be read" in dr.stdout
            and s.returncode == 1 and d2.returncode == 1 and f"subuid gives {me} 0 subordinate IDs" in d2.stdout
            and f"subgid gives {me} 1000 subordinate IDs" in d2.stdout and "rootless prerequisites:" not in d2.stdout,
            dr.stdout + d2.stdout)
    nomap = fx.root / "fake-b2-nomap"
    nomap.mkdir()
    for name in ("podman", "doppler", "pasta"):
        os.symlink(tools / name, nomap / name)
    broken = fx.root / "fake-b2-broken"
    broken.mkdir()
    for name in ("podman", "newuidmap", "newgidmap", "pasta"):
        os.symlink(tools / name, broken / name)
    (broken / "doppler").write_text("#!/bin/sh\nexit 1\n")
    (broken / "doppler").chmod(0o755)
    d1 = fx.run("doctor", **dict(ready, PATH=f"{have}:{nomap}:{bare}"))
    d2 = fx.run("doctor", **dict(ready, PATH=f"{have}:{broken}:{bare}"))
    R.check("installed is not the same as working: missing newuidmap/newgidmap and a doppler that does not start are problems",
            d1.returncode == 1 and "newuidmap newgidmap not on PATH (package uidmap)" in d1.stdout
            and d2.returncode == 1 and "doppler is installed but does not run" in d2.stdout
            and "podman 5.4.2 runs" in d2.stdout, d1.stdout + d2.stdout)
    token = "dp.st.synthetic-not-a-real-token"
    s, dr = fx.run("status", **dict(ready, DOPPLER_TOKEN=token)), fx.run("doctor", **dict(ready, DOPPLER_TOKEN=token))
    R.check("an inherited DOPPLER_TOKEN is a doctor warning, and its value is never printed",
            s.returncode == 0 and dr.returncode == 0 and "DOPPLER_TOKEN is set in this shell's environment" in dr.stdout
            and token not in s.stdout + s.stderr + dr.stdout + dr.stderr, dr.stdout)

    # Deselection removes nothing and reports nothing.
    host("common")
    s, dr = fx.run("status", **absent), fx.run("doctor", **absent)
    R.check("back to common only: no secrets, containers or system lines, and status and doctor succeed",
            s.returncode == 0 and dr.returncode == 0 and not re.search(r"^│ (secrets|containers|system)", s.stdout, re.M)
            and "Containers (" not in dr.stdout and "Secrets (" not in dr.stdout and "system packages" not in dr.stdout,
            s.stdout + dr.stdout)

    # Bootstrap plans.
    script, fresh = fx.repo / "bootstrap.sh", fx.root / "home-b2-bootstrap"
    fresh.mkdir()
    empty = fx.root / "apt-empty"  # no Doppler repository yet, independent of this host's /etc/apt
    for d in ("etc/apt/sources.list.d", "usr/share/keyrings"):
        (empty / d).mkdir(parents=True)
    plan = lambda caps: subprocess.run([str(script), "--dry-run", "--identity", "wsl", "--capabilities", caps,
                                        "--apt-root", str(empty)],
                                       env=fx.env(HOME=str(fresh), PATH=absent["PATH"]), capture_output=True, text=True)
    both, only_c, only_s, common, bad = (plan("common secrets containers"), plan("common containers"), plan("common secrets"),
                                         plan("common"), plan("common vault"))
    R.show("bootstrap --dry-run, common secrets containers", both.stdout + both.stderr)
    R.check("bootstrap plans the containers packages and Doppler from its own repository, and writes nothing in a dry run",
            both.returncode == 0 and "podman uidmap passt dbus-user-session" in both.stdout
            and "sudo apt-get install --no-upgrade -y doppler" in both.stdout
            and "capabilities 'common secrets containers'" in both.stdout and "build-essential" not in both.stdout
            and "apt-key" not in both.stdout and not list(fresh.iterdir()), both.stdout + both.stderr)
    R.check("the capabilities are independent in bootstrap: containers without Doppler, secrets without Podman, common with neither",
            only_c.returncode == 0 and "-y podman uidmap" in only_c.stdout and "-y doppler" not in only_c.stdout
            and only_s.returncode == 0 and "-y doppler" in only_s.stdout and "podman uidmap" not in only_s.stdout
            and common.returncode == 0 and "podman uidmap" not in common.stdout and "-y doppler" not in common.stdout
            and "sudo" not in common.stdout
            and bad.returncode == 1 and "known: common operator secrets containers" in bad.stderr,
            only_c.stdout + only_s.stdout + common.stdout + bad.stderr)


def test_doppler_trust(fx, R):
    """Doppler: bootstrap trusts only the approved repository and stages the key privately; the write smoke test reaches only its own target."""
    import base64
    script = fx.repo / "bootstrap.sh"
    asc = (fx.repo / "tests/fixtures/doppler-archive-keyring.asc").read_bytes()
    lines = asc.decode().splitlines()
    gpg = base64.b64decode("".join(l for l in lines[lines.index("") + 1:]
                                   if l and not l.startswith(("-----", "="))))
    R.check("the key fixture is the pinned key, in both armored and dearmored form",
            hashlib.sha256(asc).hexdigest().startswith("7b9552d5") and hashlib.sha256(gpg).hexdigest().startswith("d9405282"))
    repo_line = "https://packages.doppler.com/public/cli/deb/debian any-version main"
    approved = {k: f"deb [signed-by=/usr/share/keyrings/doppler-archive-keyring.{k}] {repo_line}\n" for k in ("asc", "gpg")}
    LIST = "etc/apt/sources.list.d/doppler-cli.list"

    fakes = fx.root / "fake-doppler-trust"
    fakes.mkdir()
    sudo_log, curl_log, tmp = fx.root / "trust-sudo.log", fx.root / "trust-curl.log", fx.root / "trust-tmp"
    tmp.mkdir()
    for name, body in (
        ("sudo", f'echo "$*" >>"{sudo_log}"\n'),
        ("curl", f'out=""\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
                 f'stat -c "%u %a %n" "$(dirname "$out")" >>"{curl_log}"\n'
                 '[ -n "$FAKE_TERM" ] && kill -TERM $PPID\ncp "$FAKE_KEY" "$out"\n'),
        ("dpkg-query", 'case "$*" in *doppler*) [ -n "$FAKE_DOPPLER_INSTALLED" ] && printf "ii " || exit 1;; *) printf "ii ";; esac\n'),
    ):
        (fakes / name).write_text("#!/bin/sh\n" + body)
        (fakes / name).chmod(0o755)
    good_key, bad_key = fx.root / "good.asc", fx.root / "bad.asc"
    good_key.write_bytes(asc)
    bad_key.write_bytes(asc.replace(b"Version: GnuPG v2", b"Version: GnuPG v3"))
    home = fx.root / "home-doppler-trust"
    home.mkdir()
    n = [0]

    def root(files=(), keys=()):
        n[0] += 1
        r = fx.root / f"apt-{n[0]}"
        for d in ("etc/apt/sources.list.d", "usr/share/keyrings"):
            (r / d).mkdir(parents=True)
        for rel, text in files:
            (r / rel).write_text(text)
        for k in keys:
            (r / f"usr/share/keyrings/doppler-archive-keyring.{k}").write_bytes(asc if k == "asc" else gpg)
        return r

    def boot(r, dry=True, installed=False, key=good_key, **extra):
        for f in (sudo_log, curl_log):
            f.unlink(missing_ok=True)
        env = fx.env(HOME=str(home), PATH=f"{fakes}:{BASE_PATH}", TMPDIR=str(tmp), FAKE_KEY=str(key),
                     FAKE_DOPPLER_INSTALLED="1" if installed else None, **extra)
        args = [str(script), "--identity", "wsl", "--capabilities", "common secrets", "--apt-root", str(r)]
        return subprocess.run(args + (["--dry-run"] if dry else ["--yes"]), env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def tree(r):
        return sorted((str(p.relative_to(r)), p.read_bytes() if p.is_file() else b"") for p in r.rglob("*"))

    # Existing definitions that are accepted.
    a, g = boot(root([(LIST, approved["asc"])], ["asc"])), boot(root([(LIST, approved["gpg"])], ["gpg"]))
    R.show("bootstrap, approved dearmored definition", g.stdout)
    R.check("the approved definition with the armored or the dearmored key is verified, and only doppler is installed",
            all(x.returncode == 0 and "configured and verified: /etc/apt/sources.list.d/doppler-cli.list" in x.stdout
                and "sudo apt-get install --no-upgrade -y doppler" in x.stdout and "install -m 0644" not in x.stdout
                for x in (a, g)), a.stdout + a.stderr + g.stdout + g.stderr)
    i = boot(root([("etc/apt/sources.list", approved["gpg"])], ["gpg"]), installed=True)
    R.check("doppler installed with the approved definition (here in sources.list): verified, nothing to do",
            i.returncode == 0 and "installed (repository verified: /etc/apt/sources.list)" in i.stdout
            and "sudo" not in i.stdout, i.stdout + i.stderr)

    # Nothing active: the repository is added. Comments and disabled files are not definitions.
    none = boot(root())
    R.check("no definition: the plan adds the repository from a private staging directory, then installs",
            none.returncode == 0 and "will be added, trusted by its own key only" in none.stdout
            and "sudo install -m 0644 <private staging directory>/key.asc" in none.stdout
            and "/usr/share/keyrings/doppler-archive-keyring.asc" in none.stdout, none.stdout + none.stderr)
    c = boot(root([("etc/apt/sources.list", "# " + approved["asc"])]))
    d = boot(root([(LIST + ".disabled", approved["asc"]), ("etc/apt/sources.list.d/doppler.list.save", approved["asc"])]))
    R.check("a commented-out line and disabled or saved files are not taken for an active definition",
            all(x.returncode == 0 and "will be added" in x.stdout and "configured and verified" not in x.stdout for x in (c, d)),
            c.stdout + c.stderr + d.stdout + d.stderr)
    keep = boot(root([(LIST, "# " + approved["asc"])]))
    R.check("an existing doppler-cli.list with no active definition is refused, not overwritten",
            keep.returncode == 1 and "already exists but defines no active Doppler repository" in keep.stderr
            and "Nothing was changed" in keep.stderr, keep.stdout + keep.stderr)

    # Definitions that are refused, each before anything runs.
    refused = {
        "trusted=yes": (root([(LIST, f"deb [trusted=yes] http://packages.doppler.com/public/cli/deb/debian any-version main\n")]),
                        "overrides apt's signature checking"),
        "no signed-by": (root([(LIST, f"deb {repo_line}\n")], ["asc"]), "unexpected definition"),
        "plain http": (root([(LIST, approved["asc"].replace("https:", "http:"))], ["asc"]), "unexpected definition"),
        "missing key": (root([(LIST, approved["gpg"])]), "doppler-archive-keyring.gpg is missing"),
        "wrong key": (root([(LIST, approved["asc"])], ["gpg"]), "doppler-archive-keyring.asc is missing"),
        "mismatched key": (root([(LIST, approved["gpg"])]), "does not match the checksum pinned"),
        "duplicate": (root([(LIST, approved["asc"]), ("etc/apt/sources.list", approved["asc"])], ["asc"]), "defined 2 times"),
        "deb822 conflict": (root([(LIST, approved["asc"]), ("etc/apt/sources.list.d/doppler.sources",
                                  "Types: deb\nURIs: https://packages.doppler.com/public/cli/deb/debian\n")], ["asc"]),
                            "defined 2 times"),
        "deb822 only": (root([("etc/apt/sources.list.d/doppler.sources",
                              "Types: deb\nURIs: https://packages.doppler.com/public/cli/deb/debian\n")]), "Deb822"),
    }
    (refused["mismatched key"][0] / "usr/share/keyrings/doppler-archive-keyring.gpg").write_bytes(gpg[:-1] + b"\0")
    writable = root([(LIST, approved["asc"])], ["asc"])
    (writable / LIST).chmod(0o666)
    refused["writable source"] = (writable, "is writable by users other than its owner")
    loose = root([(LIST, approved["asc"])], ["asc"])
    (loose / "usr/share/keyrings").chmod(0o777)
    refused["writable key directory"] = (loose, "/usr/share/keyrings is writable by users other than its owner")
    link = root([(LIST, approved["asc"])])
    (fx.root / "elsewhere.asc").write_bytes(asc)
    os.symlink(fx.root / "elsewhere.asc", link / "usr/share/keyrings/doppler-archive-keyring.asc")
    refused["symlinked key"] = (link, "is a symbolic link")
    unreadable = root([(LIST, approved["asc"])], ["asc"])
    (unreadable / LIST).chmod(0o000)
    refused["unreadable source"] = (unreadable, "cannot be read")
    bad = {}
    for label, (r, why) in refused.items():
        x = boot(r)
        if not (x.returncode == 1 and why in x.stderr and "Nothing was changed" in x.stderr
                and "These commands need elevated privileges" not in x.stdout):
            bad[label] = x.stdout + x.stderr
    (unreadable / LIST).chmod(0o644)
    R.check(f"refused with the reason and what to do, before any plan: {', '.join(refused)}", not bad, bad)
    inst = boot(root([(LIST, f"deb [arch=amd64 signed-by=/usr/share/keyrings/doppler-archive-keyring.gpg] {repo_line}\n")], ["gpg"]),
                installed=True)
    R.check("an unexpected definition is refused even when doppler is already installed",
            inst.returncode == 1 and "unexpected definition" in inst.stderr, inst.stdout + inst.stderr)
    r = refused["trusted=yes"][0]
    before = tree(r)
    x = boot(r, dry=False)
    R.check("a refused definition stops a real run before any download, sudo or file change",
            x.returncode == 1 and not sudo_log.exists() and not curl_log.exists() and tree(r) == before
            and "→" not in x.stdout, x.stdout + x.stderr)

    # Staging and installing the key (fixture root: files are copied without sudo, apt is not run).
    r = root()
    x = boot(r, dry=False)
    R.show("bootstrap --apt-root, adding the repository", x.stdout + x.stderr)
    staged = curl_log.read_text().rstrip("\n").split(" ", 2) if curl_log.exists() else []
    first = staged[2] if len(staged) == 3 else ""
    key_file, list_file = r / "usr/share/keyrings/doppler-archive-keyring.asc", r / LIST
    R.check("the key is staged in a new private directory (mode 700, yours, random name) and removed afterwards",
            x.returncode == 0 and staged[:2] == [str(os.getuid()), "700"]
            and re.fullmatch(re.escape(str(tmp)) + r"/nexus-bootstrap-doppler\.[A-Za-z0-9]{10}", first)
            and not os.path.exists(first) and not list(tmp.iterdir()), (x.stdout + x.stderr, staged, list(tmp.iterdir())))
    R.check("the verified key and exactly the approved line are installed, then apt is left to the real run",
            key_file.read_bytes() == asc and list_file.read_text() == approved["asc"]
            and oct(key_file.stat().st_mode & 0o777) == "0o644" and oct(list_file.stat().st_mode & 0o777) == "0o644"
            and "→ not run (--apt-root): sudo apt-get install --no-upgrade -y doppler" in x.stdout
            and "Doppler repository key verified" in x.stdout and not sudo_log.exists(), x.stdout + x.stderr)
    again = boot(r)
    x2 = boot(root(), dry=False)
    second = (curl_log.read_text().rstrip("\n").split(" ", 2) + ["", "", ""])[2]
    R.check("what it installed is then accepted as the approved definition, and each run stages in a new directory",
            again.returncode == 0 and "configured and verified" in again.stdout and second and second != first,
            again.stdout + again.stderr + x2.stdout)
    r = root()
    x = boot(r, dry=False, key=bad_key)
    R.check("a key that does not match the pinned checksum: refused, nothing installed, staging removed",
            x.returncode == 1 and "does not match the checksum pinned in bootstrap.sh" in x.stderr
            and "key rotation note" in x.stderr and "Nothing was changed" in x.stderr
            and not (r / LIST).exists() and not (r / "usr/share/keyrings/doppler-archive-keyring.asc").exists()
            and not list(tmp.iterdir())
            and "→ install" not in x.stdout, x.stdout + x.stderr)
    r = root()
    x = boot(r, dry=False, FAKE_TERM="1")
    R.check("terminated while staging: the staging directory is removed and nothing is installed",
            x.returncode == 143 and not list(tmp.iterdir()) and not (r / LIST).exists(), (x.returncode, x.stdout + x.stderr))
    x = subprocess.run([str(script), "--dry-run", "--apt-root", "/"], env=fx.env(HOME=str(home)), capture_output=True, text=True)
    R.check("--apt-root refuses / (it is a fixture switch, not a way to point at the real system)",
            x.returncode == 1 and "other than /" in x.stderr, x.stderr)

    # The write smoke test: fixed target, checked before anything is written.
    smoke = fx.repo / "tests/smoke/doppler.sh"
    dlog, mut = fx.root / "smoke-doppler.log", fx.root / "smoke-mutations.log"
    fd = fx.root / "fake-smoke-doppler"
    fd.mkdir()
    (fd / "doppler").write_text(f'''#!/bin/sh
printf '%s\\n' "$*" >>"{dlog}"
case "$*" in
*--version*) echo v3.77.1 ;;
*" me --json"*) [ "$FAKE_FAIL" = me ] && exit 1; printf '{{"type":"%s"}}\\n' "${{FAKE_TYPE:-cli}}" ;;
*" projects get "*) printf '{{"id":"%s","name":"%s"}}\\n' "${{FAKE_PROJECT:-nexus-b2-smoke}}" "${{FAKE_PROJECT:-nexus-b2-smoke}}" ;;
*" configs get "*) printf '{{"name":"dev","project":"%s"}}\\n' "${{FAKE_PROJECT:-nexus-b2-smoke}}" ;;
*" secrets "*--only-names*) [ "$FAKE_FAIL" = names ] && exit 1; printf '%s\\n' "$FAKE_NAMES" ;;
*" secrets set "*) cat >/dev/null; echo set >>"{mut}" ;;
*) exit 99 ;;
esac
''')
    (fd / "doppler").chmod(0o755)
    jq = shutil.which("jq")
    reserved = '{"DOPPLER_CONFIG":{},"DOPPLER_ENVIRONMENT":{},"DOPPLER_PROJECT":{}'

    def run_smoke(*args, **extra):
        for f in (dlog, mut):
            f.unlink(missing_ok=True)
        env = fx.env(**{"PATH": f"{fd}:{os.path.dirname(jq or '/nonexistent')}:{BASE_PATH}",
                        "FAKE_NAMES": reserved + ',"NEXUS_B2_CANARY":{}}', **extra})
        x = subprocess.run([str(smoke), *args], env=env, cwd=str(fx.root), capture_output=True, text=True, timeout=60)
        calls = dlog.read_text().splitlines() if dlog.exists() else []
        return x, calls, mut.exists()

    x, calls, wrote = run_smoke()
    R.show("smoke test against stand-in doppler, approved target", x.stdout)
    R.check("approved target: the identity, project, config and names are checked, then only the canary is written",
            jq is not None and wrote and "PASS  authenticated with a personal CLI login from the root scope" in x.stdout
            and "PASS  the project and config reached are exactly nexus-b2-smoke / dev" in x.stdout
            and "PASS  the config holds no secret names besides NEXUS_B2_CANARY" in x.stdout
            and any(c.endswith("secrets set NEXUS_B2_CANARY --project nexus-b2-smoke --config dev --silent") for c in calls),
            (x.stdout + x.stderr, calls))
    R.check("every doppler call uses only the root-scope login and ignores DOPPLER_* variables (--scope / --no-read-env)",
            calls and all(c.startswith("--no-check-version --no-read-env --scope / ") for c in calls)
            and all("--project nexus-b2-smoke" in c for c in calls if "--project" in c), calls)
    x2, _, wrote2 = run_smoke(FAKE_NAMES=reserved + "}")
    R.check("a config holding only Doppler's reserved names (first run) is accepted", wrote2, x2.stdout)
    blocked = {
        "--project prod": run_smoke("--project", "prod"),
        "--config prd": run_smoke("--config", "prd"),
        "DOPPLER_TOKEN in the environment": run_smoke(DOPPLER_TOKEN="dp.st.synthetic"),
        "the canary already in the environment": run_smoke(NEXUS_B2_CANARY="x"),
    }
    R.check("overrides of the target and an inherited token or canary stop the test before doppler is called (exit 2)",
            all(x.returncode == 2 and not calls and not wrote for x, calls, wrote in blocked.values()),
            {k: (v[0].returncode, v[0].stderr, v[1]) for k, v in blocked.items()})
    stopped = {
        "unexpected names": (run_smoke(FAKE_NAMES=reserved + ',"NEXUS_B2_CANARY":{},"DATABASE_URL":{}}'), "unexpected names: DATABASE_URL"),
        "names not readable": (run_smoke(FAKE_FAIL="names"), "could not list the secret names"),
        "another project": (run_smoke(FAKE_PROJECT="production"), "could not establish that the target"),
        "a service token": (run_smoke(FAKE_TYPE="service_token"), "not a personal CLI login"),
        "not logged in": (run_smoke(FAKE_FAIL="me"), "not authenticated at the root scope"),
    }
    R.check("an unexpected name, an unreadable or different target, or the wrong credential: stopped, nothing written",
            all(x.returncode == 1 and why in x.stdout and "stopped before writing anything" in x.stdout and not wrote
                and not any(" set " in c for c in calls) for (x, calls, wrote), why in stopped.values()),
            {k: (v[0][0].returncode, v[0][0].stdout) for k, v in stopped.items()})

    # The read-only smoke mode (for a host without the personal login).
    rlog = fx.root / "smoke-ro.log"
    rd = fx.root / "fake-smoke-ro"
    rd.mkdir()
    tok, canary = "dp.st.dev.SYNTHETICfixtureTOKEN", "nexus-b2-" + "ab12" * 12
    (rd / "doppler").write_text(f"""#!/bin/sh
printf '%s | token=%s project=%s\\n' "$*" "${{DOPPLER_TOKEN:+env}}" "${{DOPPLER_PROJECT:-none}}" >>"{rlog}"
[ "$DOPPLER_TOKEN" = "{tok}" ] || exit 3
dir=; prev=; for a in "$@"; do [ "$prev" = --config-dir ] && dir="$a"; prev="$a"; done
# Like the real CLI: a small settings file appears in the config directory.
if [ -n "$dir" ]; then
  mkdir -p "$dir"; printf 'scoped: {{}}\\nversion-check: {{}}\\n' >"$dir/.doppler.yaml"
  case "$FAKE_STORE" in
  token) printf 'scoped:\\n    /:\\n        token: %s\\n' "$DOPPLER_TOKEN" >"$dir/.doppler.yaml" ;;
  reference) printf 'scoped:\\n    /:\\n        token: secret-0000\\n' >"$dir/.doppler.yaml" ;;
  fallback) mkdir -p "$dir/fallback"; echo x >"$dir/fallback/.secrets-abc.json" ;;
  esac
fi
case "$*" in
*--version*) echo v3.77.1 ;;
*" me --json"*) printf '{{"type":"%s"}}\\n' "${{FAKE_TYPE:-service_token}}" ;;
*" secrets get DOPPLER_PROJECT DOPPLER_CONFIG --json"*)
  printf '{{"DOPPLER_PROJECT":{{"computed":"%s"}},"DOPPLER_CONFIG":{{"computed":"dev"}}}}\\n' "${{FAKE_PROJECT:-nexus-b2-smoke}}" ;;
*" secrets --only-names --json"*) printf '%s\\n' "$FAKE_NAMES" ;;
*" run --no-fallback --only-secrets NEXUS_B2_CANARY -- "*)
  [ -n "$HTTPS_PROXY" ] && exit 1
  [ -n "$FAKE_HANG" ] && sleep 30
  while [ "$1" != -- ]; do shift; done; shift
  # Like the real CLI: the child inherits doppler's environment (the token
  # included) and gets the three reserved names besides what was asked for.
  [ -n "$FAKE_EXTRA" ] && export "$FAKE_EXTRA=x"
  export DOPPLER_PROJECT=nexus-b2-smoke DOPPLER_CONFIG=dev DOPPLER_ENVIRONMENT=dev
  NEXUS_B2_CANARY="${{FAKE_VALUE:-{canary}}}" exec "$@" ;;
*) echo "$*" >>"{mut}"; exit 99 ;;
esac
""")
    (rd / "podman").write_text(f"""#!/bin/sh
printf 'podman %s | token=%s names=%s\\n' "$*" "${{DOPPLER_TOKEN:+env}}" "$(env | grep -c '^DOPPLER_\\|^FAKE_')" >>"{rlog}"
case "$1" in
image) exit 0 ;;
run) while [ "$1" != sh ]; do shift; done; exec env -i PATH="$PATH" NEXUS_B2_CANARY="$NEXUS_B2_CANARY" "$@" ;;
*) exit 0 ;;
esac
""")
    for f in ("doppler", "podman"):
        (rd / f).chmod(0o755)
    want = hashlib.sha256(canary.encode()).hexdigest()

    def run_ro(*args, stdin=tok + "\n", **extra):
        for f in (rlog, mut):
            f.unlink(missing_ok=True)
        tmp_ro = fx.root / "smoke-ro-tmp"
        shutil.rmtree(tmp_ro, ignore_errors=True)
        tmp_ro.mkdir()
        env = fx.env(**{"PATH": f"{rd}:{os.path.dirname(jq or '/nonexistent')}:{BASE_PATH}", "TMPDIR": str(tmp_ro),
                        "FAKE_NAMES": reserved + ',"NEXUS_B2_CANARY":{}}', **extra})
        x = subprocess.run([str(smoke), "--read-only", *args], env=env, cwd=str(fx.root), input=stdin,
                           capture_output=True, text=True, timeout=60)
        calls = rlog.read_text().splitlines() if rlog.exists() else []
        return x, calls, mut.exists() or bool(list(tmp_ro.iterdir())) or (Path(env["HOME"]) / ".doppler").exists()

    x, calls, dirty = run_ro("--container", "--expect", want, DOPPLER_PROJECT="production")
    R.show("read-only smoke mode against stand-in doppler and podman", x.stdout)
    dcalls = [c for c in calls if not c.startswith("podman ")]
    pcalls = [c for c in calls if c.startswith("podman ")]
    R.check("read-only mode: token from standard input, target asked of Doppler, value checked by shape and fingerprint, container included",
            jq is not None and x.returncode == 0 and "0 failed · read-only" in x.stdout
            and "PASS  the token reaches exactly nexus-b2-smoke / dev" in x.stdout
            and "PASS  the token can read NEXUS_B2_CANARY and nothing else" in x.stdout
            and "PASS  its fingerprint is the one the write test printed" in x.stdout
            and "PASS  the container process received the same value" in x.stdout
            and "PASS  no DOPPLER_* variable, so no token, reached the container" in x.stdout, x.stdout + x.stderr)
    R.check("read-only mode never writes or names a target: no set, no --project or --config, every fetch is --no-fallback for the canary alone",
            dcalls and not any(w in c.split(" | ")[0] for c in dcalls for w in (" set", "--project", "--config ", "--fallback ", "download"))
            and all(" run --no-fallback --only-secrets NEXUS_B2_CANARY -- " in c for c in dcalls if " run " in c)
            and all("project=none" in c for c in dcalls), dcalls)
    R.check("injection side and workload are told apart: the direct child has the token and the three reserved names, the sanitized workload has none of them",
            "doppler run's direct child sees: DOPPLER_CONFIG DOPPLER_ENVIRONMENT DOPPLER_PROJECT DOPPLER_TOKEN" in x.stdout
            and "credential DOPPLER_TOKEN: yes" in x.stdout
            and "PASS  on the injection side there is nothing beyond the token and Doppler's three reserved names" in x.stdout
            and "PASS  the workload's environment holds NEXUS_B2_CANARY and ordinary variables only" in x.stdout
            and "PASS  the workload saw no DOPPLER_* variable" in x.stdout
            and any(c.startswith("podman run ") for c in pcalls)
            and all(c.endswith("token= names=0") for c in pcalls if c.startswith("podman run ")), (x.stdout, pcalls))
    R.check("read-only mode: the token is in no argument or output, the CLI's settings file is accepted as holding no credential, and nothing is left behind",
            tok not in "\n".join(calls) and tok not in x.stdout + x.stderr and canary not in x.stdout + x.stderr
            and all("token=env" in c and "--config-dir " in c for c in dcalls)
            and "PASS  the CLI's temporary state is a private directory" in x.stdout
            and "PASS  it holds no fallback copy and nothing else besides the CLI's settings file" in x.stdout
            and "PASS  the settings file holds no credential" in x.stdout
            and "PASS  the temporary state is removed" in x.stdout and not dirty, (calls, dirty))
    refused = {
        "nothing on standard input": run_ro(stdin=""),
        "a personal token": run_ro(stdin="dp.pt.SYNTHETICpersonal\n"),
        "DOPPLER_TOKEN in the environment": run_ro(DOPPLER_TOKEN=tok),
        "--project": run_ro("--project", "prod"),
        "a malformed --expect": run_ro("--expect", "abc"),
    }
    R.check("read-only mode refuses a missing or non-service token, an inherited token and a redirected target before doppler is called (exit 2)",
            all(x.returncode == 2 and not calls and not dirty for x, calls, dirty in refused.values())
            and subprocess.run([str(smoke), "--expect", want], env=fx.env(), capture_output=True, text=True).returncode == 2,
            {k: (v[0].returncode, v[0].stderr, v[1]) for k, v in refused.items()})
    halted = {
        "another project": (run_ro(FAKE_PROJECT="production"), "it reaches: production/dev"),
        "other secrets readable": (run_ro(FAKE_NAMES=reserved + ',"NEXUS_B2_CANARY":{},"DATABASE_URL":{}}'), "unexpected names: DATABASE_URL"),
        "no canary yet": (run_ro(FAKE_NAMES=reserved + "}"), "does not exist yet"),
        "a personal credential": (run_ro(FAKE_TYPE="cli"), "is a personal one"),
    }
    R.check("read-only mode stops before retrieving the value when the token reaches another target, other secrets, or is personal",
            all(x.returncode == 1 and why in x.stdout and "stopped before retrieving the value" in x.stdout
                and not any(" run " in c for c in calls) and not dirty for (x, calls, dirty), why in halted.values()),
            {k: (v[0][0].returncode, v[0][0].stdout) for k, v in halted.items()})
    wrong = {
        "fingerprint": (run_ro("--expect", "0" * 64), "FAIL  its fingerprint differs from --expect"),
        "shape": (run_ro(FAKE_VALUE="hunter2"), "FAIL  the value does not look like the write test's synthetic value"),
        "another DOPPLER_ name handed on": (run_ro(FAKE_EXTRA="DOPPLER_API_HOST"),
                                            "FAIL  doppler run handed on DOPPLER_* names that are neither the token nor reserved metadata\n        DOPPLER_API_HOST"),
        "token stored in the settings file": (run_ro(FAKE_STORE="token"), "FAIL  the CLI stored a credential in its temporary state"),
        "a keyring reference stored": (run_ro(FAKE_STORE="reference"), "FAIL  the CLI stored a credential in its temporary state"),
        "a fallback copy": (run_ro(FAKE_STORE="fallback"),
                            "FAIL  the CLI left unexpected files in its temporary state (a fallback copy?)\n        fallback fallback/.secrets-abc.json"),
    }
    R.check("read-only mode fails on a wrong fingerprint or shape, an unexpected DOPPLER_* name, a stored credential or a fallback copy; it reports them and still cleans up",
            all(x.returncode == 1 and why in x.stdout and not dirty and "hunter2" not in x.stdout and tok not in x.stdout
                and "PASS  the temporary state is removed" in x.stdout for (x, calls, dirty), why in wrong.values())
            and "PASS  the workload saw no DOPPLER_* variable" in wrong["another DOPPLER_ name handed on"][0][0].stdout,
            {k: (v[0][0].returncode, v[0][2], v[0][0].stdout) for k, v in wrong.items()})
    # Terminated in the middle of a fetch: the temporary state still goes.
    tmp_ro = fx.root / "smoke-ro-tmp"
    shutil.rmtree(tmp_ro, ignore_errors=True)
    tmp_ro.mkdir()
    rlog.unlink(missing_ok=True)
    env = fx.env(**{"PATH": f"{rd}:{os.path.dirname(jq or '/nonexistent')}:{BASE_PATH}", "TMPDIR": str(tmp_ro),
                    "FAKE_NAMES": reserved + ',"NEXUS_B2_CANARY":{}}', "FAKE_HANG": "1"})
    pr = subprocess.Popen([str(smoke), "--read-only"], env=env, cwd=str(fx.root), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    pr.stdin.write(tok + "\n")
    pr.stdin.close()
    deadline = time.time() + 30
    while time.time() < deadline and not (rlog.exists() and " run " in rlog.read_text()):
        time.sleep(0.1)
    existed = bool(list(tmp_ro.iterdir()))
    os.killpg(pr.pid, signal.SIGTERM)
    out = pr.stdout.read()
    rc = pr.wait(timeout=30)
    R.check("read-only mode terminated during a fetch: exit 130 and its temporary state is removed",
            existed and rc == 130 and not list(tmp_ro.iterdir()) and tok not in out, (existed, rc, list(tmp_ro.iterdir()), out))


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
    host = fx.home / ".config/nexus/host"
    host_before = host.read_text()
    r = subprocess.run([str(script), "--dry-run", "--capabilities", "common operator"], env=fx.env(), capture_output=True, text=True)
    R.check("--capabilities that conflict with the existing host file are refused (exit 1), with how to change them",
            r.returncode == 1 and "conflicts with" in r.stderr and '"common operator"' in r.stderr
            and "edit its 'capabilities =' line" in r.stderr and "Nothing was changed" in r.stderr
            and "Nexus Workbench bootstrap" not in r.stdout and host.read_text() == host_before, r.stdout + r.stderr)
    r = subprocess.run([str(script), "--dry-run", "--capabilities", "common"], env=fx.env(), capture_output=True, text=True)
    R.check("--capabilities that agree with the existing host file are accepted and said to agree",
            r.returncode == 0 and "--capabilities agrees with it: common" in r.stdout and "dry run complete" in r.stdout
            and host.read_text() == host_before, r.stdout + r.stderr)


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
         test_operator, test_editor_safety, test_editor_lazyvim, test_update, test_pull, test_capabilities, test_doppler_trust,
         test_bootstrap]
# Tests before test_sync need no synced fixture; the rest build on it.
NEEDS_SYNC = TESTS[TESTS.index(test_sync) + 1:]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-k", dest="pattern", default="")
    ap.add_argument("--keep", action="store_true", help="keep the temporary directory")
    args = ap.parse_args()

    # The fixtures stand in for root-owned system files (apt sources, keys),
    # which bootstrap refuses when group-writable. Create them the way root
    # does, whatever this user's umask is (002 on a host with per-user groups).
    os.umask(0o022)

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
            try:
                test(fx, R)
            except Exception:  # a crashed test is a failed test, and the run goes on
                R.check(f"{test.__name__} ran to completion", False, traceback.format_exc())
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
