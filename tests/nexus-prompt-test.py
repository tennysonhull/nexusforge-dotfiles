#!/usr/bin/env python3
"""Nexus prompt test harness (Python standard library only).

Deploys this repository's Stow packages into a throwaway HOME, runs
nexus-apply.sh there, drives interactive zsh and bash sessions through a
pseudo-terminal, reconstructs the resulting scrollback, and checks it.

Usage:
    python3 tests/nexus-prompt-test.py            # standard suite (~1-2 min)
    python3 tests/nexus-prompt-test.py --slow     # + submission-time check (<= 1 min extra)
    python3 tests/nexus-prompt-test.py -v         # print every screen
    python3 tests/nexus-prompt-test.py -k cancel  # only tests whose name matches

Requires: python3, zsh, bash, stow, git and starship on PATH.
Nothing outside a temporary directory is written, except that a failing
fold-guard test removes any files it caused nexus-apply.sh to generate
inside the repository.
"""

import argparse
import fcntl
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PACKAGES = ("shell", "starship", "zsh")
COLS = 100

TS = r"\d\d:\d\d"
SMKX, RMKX = "\x1b[?1h\x1b=", "\x1b[?1l\x1b>"
RGB = {
    "accent_wsl": "125;207;255",      # #7dcfff
    "accent_factory": "224;175;104",  # #e0af68
    "red": "247;118;142",             # #f7768e (palette red: must never color an arrow)
    "muted": "86;95;137",             # #565f89
    "grey": "128;128;128",            # #808080
}


# ── Minimal terminal emulator ─────────────────────────────────────────

class Screen:
    """Enough of a VT100 to reconstruct zle output into plain text lines."""

    CSI = re.compile(r"\x1b\[([?>=]?)([0-9;]*)([ -/]*)([@-~])")
    OSC = re.compile(r"\x1b\][^\x07\x1b]*(\x07|\x1b\\)")

    def __init__(self, cols=COLS):
        self.cols, self.rows, self.r, self.c, self.wrap = cols, [[]], 0, 0, False

    def _row(self):
        while len(self.rows) <= self.r:
            self.rows.append([])
        return self.rows[self.r]

    def _put(self, ch):
        if self.wrap:
            self.r, self.c, self.wrap = self.r + 1, 0, False
        row = self._row()
        row.extend(" " * (self.c + 1 - len(row)))
        row[self.c] = ch
        if self.c == self.cols - 1:
            self.wrap = True
        else:
            self.c += 1

    def feed(self, data):
        t, i = data.decode("utf-8", "replace"), 0
        while i < len(t):
            ch = t[i]
            if ch == "\x1b":
                m = self.CSI.match(t, i) or self.OSC.match(t, i)
                if not m:
                    i += 2
                    continue
                i = m.end()
                if m.re is self.OSC:
                    continue
                priv, params, _, fin = m.groups()
                self.wrap = False
                if priv:
                    continue
                ps = [int(p) if p else 0 for p in params.split(";")] if params else []
                n = ps[0] if ps and ps[0] else 1
                row = self._row()
                if fin == "A":
                    self.r = max(0, self.r - n)
                elif fin == "B":
                    self.r += n
                elif fin == "C":
                    self.c = min(self.cols - 1, self.c + n)
                elif fin == "D":
                    self.c = max(0, self.c - n)
                elif fin == "G":
                    self.c = n - 1
                elif fin == "K":
                    if not ps or ps[0] == 0:
                        del row[self.c:]
                    elif ps[0] == 2:
                        row.clear()
                elif fin == "J" and (not ps or ps[0] == 0):
                    del row[self.c:]
                    del self.rows[self.r + 1:]
                elif fin == "P":
                    del row[self.c:self.c + n]
                elif fin == "@":
                    row[self.c:self.c] = [" "] * n
                continue
            i += 1
            if ch == "\r":
                self.c, self.wrap = 0, False
            elif ch == "\n":
                self.r, self.wrap = self.r + 1, False
            elif ch == "\b":
                self.c, self.wrap = max(0, self.c - 1), False
            elif ch >= " ":
                self._put(ch)

    def lines(self):
        out = ["".join(r).rstrip() for r in self.rows]
        while out and not out[-1]:
            out.pop()
        return out


# ── Pseudo-terminal sessions ──────────────────────────────────────────

def run_session(argv, env, cwd, steps, idle=0.4, ready_timeout=15.0):
    """Run argv in a pty; steps are strings to type or floats to wait.

    After each step, output is read until the terminal has been quiet
    for `idle` seconds. Returns the raw bytes written by the session.
    """
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(cwd)
        os.execvpe(argv[0], argv, env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, COLS, 0, 0))
    out = bytearray()

    def pump(quiet, deadline):
        last = time.time()
        while time.time() < deadline:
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
            elif out and time.time() - last >= quiet:
                return

    pump(idle * 2, time.time() + ready_timeout)
    for step in steps:
        if isinstance(step, (int, float)):
            pump(step, time.time() + step + 0.01)
            continue
        os.write(fd, step.encode())
        pump(idle, time.time() + 30)
    try:
        os.kill(pid, 9)
        os.waitpid(pid, 0)
    except OSError:
        pass
    os.close(fd)
    return bytes(out)


def screen_of(raw):
    s = Screen()
    s.feed(raw)
    return s.lines()


# ── Fixture: throwaway HOME deployed with Stow ────────────────────────

STARSHIP_WRAPPER = """#!/usr/bin/env bash
# Counts Starship invocations; rewrites `starship init` so prompts call this wrapper.
real={real}
if [[ ${{1-}} == init ]]; then
  "$real" "$@" | sed -E "s#/[^'\\" ]*/starship(['\\" ])#$0\\1#g"
  exit "${{PIPESTATUS[0]}}"
fi
[[ -n ${{STARSHIP_COUNT_LOG-}} ]] && printf '%s %s\\n' "${{1-}}" "${{2-}}" >>"$STARSHIP_COUNT_LOG"
exec "$real" "$@"
"""


class Fixture:
    def __init__(self, root):
        self.root = Path(root)
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.work = self.root / "work"
        for d in (self.home, self.bin, self.work):
            d.mkdir(parents=True)

        real = shutil.which("starship")
        if not real:
            raise SystemExit("starship not found on PATH")
        wrapper = self.bin / "starship"
        wrapper.write_text(STARSHIP_WRAPPER.format(real=os.path.realpath(real)))
        wrapper.chmod(0o755)
        self.path = f"{self.bin}:/usr/local/bin:/usr/bin:/bin"

        for name, branch in (("projA", "main"), ("projB", "develop")):
            subprocess.run(["git", "init", "-q", "-b", branch, str(self.work / name)], check=True)
            (self.work / name / "README").write_text("x\n")

    def base_env(self, **extra):
        env = {
            "HOME": str(self.home),
            "PATH": self.path,
            "TERM": "xterm-256color",
            "LANG": os.environ.get("LANG") or "C.UTF-8",
            "USER": os.environ.get("USER", "user"),
            "SHELL": "/bin/zsh",
        }
        env.update({k: v for k, v in extra.items() if v is not None})
        return env

    def stow(self):
        return subprocess.run(["stow", "-v", *PACKAGES], cwd=REPO, env=self.base_env(),
                              capture_output=True, text=True)

    def apply(self, environment, home=None, **extra):
        home = Path(home or self.home)
        script = home / ".config/starship/nexus-apply.sh"
        return subprocess.run(["sh", str(script), environment], cwd=self.root,
                              env=self.base_env(HOME=str(home), **extra),
                              capture_output=True, text=True)

    def zsh(self, steps, cwd=None, count=None, **extra):
        env = self.base_env(STARSHIP_COUNT_LOG=str(count) if count else None, **extra)
        return run_session(["zsh", "-i"], env, str(cwd or self.work / "projA"), steps)


# ── Test framework ────────────────────────────────────────────────────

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

    def show(self, title, lines, force=False):
        if self.verbose or force:
            print(f"    ┌─ {title}")
            for line in lines:
                print(f"    │ {line}")
            print("    └─")


def match_lines(lines, patterns):
    """Every line must match the corresponding regex (full match)."""
    if len(lines) != len(patterns):
        return False, f"expected {len(patterns)} lines, got {len(lines)}"
    for n, (line, pat) in enumerate(zip(lines, patterns), 1):
        if not re.fullmatch(pat, line):
            return False, f"line {n}: {line!r} !~ /{pat}/"
    return True, ""


def history_colors(raw):
    """(indicator, arrow) RGB triples of every compact historical prompt drawn."""
    t = raw.decode("utf-8", "replace")
    pat = (r"\x1b\[38;2;" + RGB["muted"] + r"m\d\d:\d\d\x1b\[39m \x1b\[1m\x1b\[38;2;([\d;]+)m.+?"
           r"\x1b\[39m \x1b\[38;2;([\d;]+)m❯")
    return re.findall(pat, t)


def active_arrow_colors(raw):
    """RGB of every arrow drawn by Starship's character module (bold, truecolor)."""
    return re.findall(r"\x1b\[1;38;2;([\d;]+)m[❯❮]", raw.decode("utf-8", "replace"))


def count_calls(path):
    if not path.exists():
        return 0, 0
    calls = path.read_text().splitlines()
    left = sum(1 for c in calls if c.startswith("prompt --terminal-width"))
    right = sum(1 for c in calls if c.startswith("prompt --right"))
    return left, right


def tz_for_hour(hour):
    """A POSIX TZ string under which the local hour is `hour` right now."""
    utc = time.gmtime().tm_hour
    offset = (hour - utc) % 24
    if offset > 12:
        offset -= 24
    return f"NEX{-offset:+d}"


def panel(dirname, branch):
    return rf"╭ .*/{dirname} +\S* ?{branch}.*"


def hist(glyph, cmd=""):
    return rf"{TS} {re.escape(glyph)} ❯" + (" " + re.escape(cmd) if cmd else "")


def active(glyph):
    return rf"{re.escape(glyph)} ❯"


# ── Tests ─────────────────────────────────────────────────────────────

def test_stow_deploy(fx, R):
    """Clean-home Stow deployment uses the repo .stowrc and does not fold."""
    res = fx.stow()
    R.check("stow deploys shell, starship, zsh into a clean HOME", res.returncode == 0,
            res.stderr)
    cfg = fx.home / ".config"
    R.check("~/.config and package directories are real directories (no folding)",
            cfg.is_dir() and not cfg.is_symlink()
            and all(not (cfg / d).is_symlink() for d in ("shell", "starship", "zsh")))
    R.check("~/.zshrc is a link into the repository",
            (fx.home / ".zshrc").is_symlink()
            and Path(os.path.realpath(fx.home / ".zshrc")) == REPO / "packages/zsh/.zshrc")
    R.check("no prompt.zsh is deployed", not (cfg / "zsh/prompt.zsh").exists())


def test_apply(fx, R):
    """nexus-apply.sh writes real files outside the repository."""
    res = fx.apply("wsl")
    R.check("nexus-apply.sh wsl succeeds", res.returncode == 0, res.stderr)
    star = fx.home / ".config/starship"
    ident = fx.home / ".local/state/nexus/identity.sh"
    for name in ("starship-zsh.toml", "starship-bash.toml", "starship-powershell.toml"):
        f = star / name
        R.check(f"{name} is a regular file in HOME", f.is_file() and not f.is_symlink())
    R.check("identity.sh written to XDG state", ident.is_file())
    R.check("identity.sh is POSIX-sourceable with expected values (no error color)",
            subprocess.run(["sh", "-c", '. "$1" && [ "$NEXUS_GLYPH" = "▣" ] && '
                            '[ "$NEXUS_MUTED" = "#565f89" ] && [ -z "${NEXUS_ERROR+x}" ]',
                            "sh", str(ident)]).returncode == 0)
    leftovers = [p.name for d in (star, ident.parent) for p in d.iterdir() if p.name.startswith(".")]
    R.check("no temporary files left behind", not leftovers, leftovers)

    # Bash profile: unchanged semantics (grey indicator, same glyph substitution).
    src = (REPO / "packages/starship/.config/starship/starship-nexus.toml").read_text()
    expected = re.sub(r"(?m)^accent = .*", 'accent = "#7dcfff"', src)
    expected = re.sub(r"(?m)^indicator = .*", 'indicator = "#808080"', expected)
    R.check("starship-bash.toml matches the documented transformation",
            (star / "starship-bash.toml").read_text() == expected)

    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK) and os.stat(shm).st_dev != os.stat(fx.root).st_dev:
        state = Path(tempfile.mkdtemp(prefix="nexus-test-", dir=shm))
        try:
            res = fx.apply("wsl", XDG_STATE_HOME=str(state))
            files = sorted(p.name for p in (state / "nexus").iterdir())
            R.check("cross-filesystem XDG_STATE_HOME (/dev/shm) works atomically",
                    res.returncode == 0 and files == ["identity.sh"], (res.stderr, files))
        finally:
            shutil.rmtree(state, ignore_errors=True)


def test_core(fx, R):
    """Directory-sensitive history, padding, colors, Starship call count."""
    log = fx.root / "count-core.log"
    steps = ["true\r", "echo hi\r", "false\r", "echo after-fail\r", "\r",
             "cd ../projB\r", "\r", "echo in-b\r", "cd /nonexistent\r", "pwd\r",
             "cd -\r", "true\r"]
    raw = fx.zsh(steps, count=log, TZ=tz_for_hour(5))
    lines = screen_of(raw)
    R.show("core", lines)
    g = "▣"
    ok, why = match_lines(lines, [
        panel("projA", "main"), hist(g, "true"), hist(g, "echo hi"), "hi",
        hist(g, "false"), hist(g, "echo after-fail"), "after-fail", hist(g),
        hist(g, "cd ../projB"), panel("projB", "develop"), hist(g), hist(g, "echo in-b"), "in-b",
        hist(g, "cd /nonexistent"), "cd: no such file or directory: /nonexistent",
        hist(g, "pwd"), r".*/projB", hist(g, "cd -"), r".*/projA",
        panel("projA", "main"), hist(g, "true"), panel("projA", "main"), active(g)])
    R.check("1-5 panels on first command and directory entry only; empty line after cd "
            "carries the panel once", ok, why)
    R.check("7  timestamps are zero-padded 24-hour HH:MM",
            all(re.match(r"0[4-6]:\d\d ", l) for l in lines if re.match(TS + " ", l)),
            [l for l in lines if re.match(TS + " ", l)][:3])

    colors = history_colors(raw)
    a = RGB["accent_wsl"]
    R.check("6  historical arrow is always the accent color, also after false / failed cd",
            [c[1] for c in colors] == [a] * 12, [c[1] for c in colors])
    active_arrows = active_arrow_colors(raw)
    R.check("6  active arrow is always the accent color, also after failures",
            len(active_arrows) >= 13 and set(active_arrows) == {a}, active_arrows)
    R.check("6  palette red never appears in any prompt", RGB["red"] not in
            raw.decode("utf-8", "replace"))
    R.check("10 indicator uses the identity color", {c[0] for c in colors} == {a})

    left, right = count_calls(log)
    R.check("no Starship call for compact lines (13 prompts + 3 new directories = 16)",
            left == 16, f"left calls: {left}")
    R.check("RPROMPT='' removes all `starship prompt --right` calls", right == 0,
            f"right calls: {right}")
    t = raw.decode("utf-8", "replace")
    if SMKX in t:
        R.check("12 Debian keypad mode is reset after every line (hook chaining)",
                t.count(RMKX) >= len(steps), f"rmkx {t.count(RMKX)} for {len(steps)} lines")


def test_cancel(fx, R):
    """Ctrl-C at the prompt; empty and cancelled lines after cd."""
    log = fx.root / "count-cancel.log"
    steps = ["cd ../projB\r", "echo partial", 0.3, "\x03", "echo next\r",
             "echo partial2", 0.3, "\x03", "echo next2\r", "\r", "cd ../projA\r", "\r", "\r",
             "echo last\r"]
    raw = fx.zsh(steps, count=log)
    lines = screen_of(raw)
    R.show("cancel", lines)
    g = "▣"
    ok, why = match_lines(lines, [
        panel("projA", "main"), hist(g, "cd ../projB"),
        panel("projB", "develop"), active(g) + " echo partial",
        hist(g, "echo next"), "next",
        panel("projB", "develop"), active(g) + " echo partial2",
        hist(g, "echo next2"), "next2", hist(g),
        hist(g, "cd ../projA"), panel("projA", "main"), hist(g), hist(g),
        hist(g, "echo last"), "last", panel("projA", "main"), active(g)])
    R.check("4  cancelled line keeps its full prompt; no duplicate panel afterwards", ok, why)
    left, _ = count_calls(log)
    R.check("4  cancel/empty lines cost no extra Starship calls (11 prompts + 2 = 13)",
            left == 13, f"left calls: {left}")


INTERRUPT_STEPS = [
    "sleep 5\r", 0.8, "\x03", 0.3, "echo st=$?\r",
    "sleep 5; echo AFTER\r", 0.8, "\x03", 0.3, "echo st=$?\r",
    "f() { sleep 5; echo F-AFTER }\r", "f; echo F-NEXT\r", 0.8, "\x03", 0.3, "echo st=$?\r",
    "i=0; while true; do (( i++ )); done; echo LOOP-AFTER\r", 0.8, "\x03", 0.3, "echo st=$?\r",
    "( sleep 5; echo SUB-AFTER ); echo SUB-NEXT\r", 0.8, "\x03", 0.3, "echo st=$?\r",
    "read x\r", 0.4, "\x03", 0.3, "echo st=$?\r",
    "false\r", "echo st=$?\r", "(exit 7)\r", "echo st=$?\r",
    "echo partial", 0.3, "\x03", 0.3, "echo st=$?\r",
    "print -r -- trapint=${+functions[TRAPINT]}\r",
]


def test_interrupts(fx, R):
    """Interrupt behavior and exit statuses are identical with and without transient."""
    def outputs(lines):
        return [l for l in lines if re.fullmatch(r"st=\d+|AFTER|F-AFTER|F-NEXT|LOOP-AFTER|"
                                                 r"SUB-AFTER|SUB-NEXT|trapint=\d", l)]
    on = outputs(screen_of(fx.zsh(INTERRUPT_STEPS)))
    off = outputs(screen_of(fx.zsh(INTERRUPT_STEPS, NEXUS_TRANSIENT_PROMPT="0")))
    R.show("interrupt outputs (transient on)", on)
    R.check("interrupting sleep, lists, functions, loops, subshells and read: "
            "same output and statuses as with transient disabled", on == off,
            f"on={on}\noff={off}")
    R.check("foreground sleep interrupt yields 130; failures keep their status",
            on[:1] == ["st=130"] and "st=1" in on and "st=7" in on, on)
    R.check("no global INT handler is installed", "trapint=0" in on, on)


def test_multiline(fx, R):
    """Bracketed paste, PS2 continuation lines and vared."""
    steps = ["\x1b[200~echo one\necho two\x1b[201~", 0.3, "\r",
             "for i in 1 2\r", "do echo it-$i\r", "done\r",
             "vared -p 'name? ' -c myvar\r", 0.3, "abc\r", "echo got-$myvar\r"]
    lines = screen_of(fx.zsh(steps))
    R.show("multiline", lines)
    g = "▣"
    ok, why = match_lines(lines, [
        panel("projA", "main"), hist(g, "echo one"), "echo two", "one", "two",
        hist(g, "for i in 1 2"), r"∙ do echo it-\$i", r"∙ done", "it-1", "it-2",
        hist(g, "vared -p 'name? ' -c myvar"), r"name\? abc",
        hist(g, "echo got-$myvar"), "got-abc", panel("projA", "main"), active(g)])
    R.check("8/9 one historical line per submission; PS2 and vared untouched", ok, why)


def test_nesting(fx, R):
    """Re-sourcing .zshrc, nested shells, function-based cd (zoxide-like)."""
    steps = ["source ~/.zshrc\r", "echo after-resource\r",
             "zstyle -L zle-line-finish\r",
             "u=(${(u)path}); (( $#path == $#u )) && echo path-unique\r",
             "zsh\r", 2.0, "echo nested\r", "exit\r", 0.5, "echo outer\r",
             "z() { builtin cd \"$@\" }\r", "z ../projB\r", "echo zoxide-like\r"]
    lines = screen_of(fx.zsh(steps))
    R.show("nesting", lines)
    g = "▣"
    hooks = [l for l in lines if l.startswith("zstyle zle-line-finish")]
    R.check("re-sourcing registers the hook once and keeps Debian's widget first",
            len(hooks) == 1 and hooks[0].count("_nexus_transient_finish") == 1, hooks)
    R.check("PATH has no duplicates after re-sourcing", "path-unique" in lines)
    ok, why = match_lines([l for l in lines if not l.startswith("zstyle ")], [
        panel("projA", "main"), hist(g, "source ~/.zshrc"), hist(g, "echo after-resource"),
        "after-resource", hist(g, "zstyle -L zle-line-finish"),
        hist(g, "u=(${(u)path}); (( $#path == $#u )) && echo path-unique"), "path-unique",
        hist(g, "zsh"), panel("projA", "main"), hist(g, "echo nested"), "nested",
        hist(g, "exit"), hist(g, "echo outer"), "outer",
        hist(g, 'z() { builtin cd "$@" }'), hist(g, "z ../projB"),
        panel("projB", "develop"), hist(g, "echo zoxide-like"), "zoxide-like",
        panel("projB", "develop"), active(g)])
    R.check("11 no repeated panel after re-source; nested shell shows its own first "
            "panel; function cd triggers panel", ok, why)


def test_vi_mode(fx, R):
    """vi keymap (EDITOR=nvim inherited): accept from command mode."""
    lines = screen_of(fx.zsh(["echo vi-mode", 0.2, "\x1b", 0.5, "\r", "echo again\r"],
                             EDITOR="nvim", VISUAL="nvim"))
    R.show("vi mode", lines)
    g = "▣"
    ok, why = match_lines(lines, [panel("projA", "main"), hist(g, "echo vi-mode"), "vi-mode",
                                  hist(g, "echo again"), "again", panel("projA", "main"),
                                  active(g)])
    R.check("vi command-mode accept produces a normal historical line", ok, why)


def test_factory(fx, R):
    """Factory identity: glyph and accent come from nexus-apply.sh."""
    home2 = fx.root / "home-factory"
    home2.mkdir()
    subprocess.run(["stow", "-d", str(REPO / "packages"), "-t", str(home2), "--no-folding",
                    *PACKAGES], check=True, env=fx.base_env())
    res = fx.apply("factory", home=home2)
    R.check("nexus-apply.sh factory succeeds", res.returncode == 0, res.stderr)
    raw = fx.zsh(["false\r", "true\r"], HOME=str(home2))
    lines = screen_of(raw)
    R.show("factory", lines)
    ok, why = match_lines(lines, [panel("projA", "main"), hist("⌬", "false"), hist("⌬", "true"),
                                  panel("projA", "main"), active("⌬")])
    R.check("factory glyph ⌬ in active and historical prompts", ok, why)
    colors = history_colors(raw)
    a = RGB["accent_factory"]
    R.check("factory indicator and arrow #e0af68, also after a failure",
            colors == [(a, a), (a, a)] and set(active_arrow_colors(raw)) == {a}, colors)


def identity_case(fx, R, name, content, expect_msg, env=None):
    state = fx.home / f".state-{name}"
    (state / "nexus").mkdir(parents=True)
    if content is not None:
        (state / "nexus/identity.sh").write_text(content)
    raw = fx.zsh(["true\r", "true\r"], XDG_STATE_HOME=str(state), **(env or {}))
    lines = screen_of(raw)
    R.show(f"identity: {name}", lines)
    diag = [l for l in lines if l.startswith("nexus:")]
    if expect_msg:
        R.check(f"{name}: concise diagnostic with fix (2 lines, no wrapping)",
                len(diag) == 2 and expect_msg in diag[0] and "nexus-apply.sh" in diag[1]
                and all(len(l) < COLS for l in diag), diag)
    else:
        R.check(f"{name}: no diagnostic", not diag, diag)
    rest = [l for l in lines if not l.startswith("nexus:")]
    full = [panel("projA", "main"), active("▣") + " true"] * 2 + [panel("projA", "main"), active("▣")]
    ok, why = match_lines(rest, full)
    R.check(f"{name}: transient disabled, normal Starship prompts", ok, why)
    return state


def test_identity_failures(fx, R):
    """Missing, incomplete, malformed and invalid identity; explicit disable."""
    good = (fx.home / ".local/state/nexus/identity.sh").read_text()
    identity_case(fx, R, "missing", None, "identity file not found")
    identity_case(fx, R, "incomplete", re.sub(r"(?m)^NEXUS_MUTED=.*\n", "", good),
                  "NEXUS_MUTED missing")
    marker = fx.root / "pwned"
    identity_case(fx, R, "malformed", good + f"touch {marker}\n",
                  f"malformed line {len(good.splitlines()) + 1}")
    R.check("malformed: identity file content is never executed", not marker.exists())
    identity_case(fx, R, "bad-color", good.replace("'#565f89'", "'grey'"),
                  "NEXUS_MUTED is not a #rrggbb color")
    identity_case(fx, R, "bad-glyph", good.replace("'▣'", "'$(id)'"), "NEXUS_GLYPH must be")
    identity_case(fx, R, "disabled", good, None, env={"NEXUS_TRANSIENT_PROMPT": "0"})

    # An identity.sh written by nexus-apply.sh v1.2 still carries NEXUS_ERROR.
    legacy = fx.home / ".state-legacy"
    (legacy / "nexus").mkdir(parents=True)
    (legacy / "nexus/identity.sh").write_text(good + "NEXUS_ERROR='#f7768e'\n")
    lines = screen_of(fx.zsh(["false\r", "true\r"], XDG_STATE_HOME=str(legacy)))
    R.show("identity: legacy", lines)
    R.check("legacy identity with NEXUS_ERROR still loads (key ignored)",
            not any(l.startswith("nexus:") for l in lines)
            and sum(1 for l in lines if re.match(TS + " ", l)) == 2, lines)


def test_no_starship(fx, R):
    """Without Starship: shell starts cleanly with the distribution prompt."""
    raw = fx.zsh(["echo ok\r"], PATH="/usr/local/bin:/usr/bin:/bin")
    lines = screen_of(raw)
    R.show("no starship", lines)
    R.check("no Starship: no errors, no diagnostics, no transient",
            "ok" in lines and not any(re.search(r"nexus:|not found|error|❯", l) for l in lines),
            lines)


def test_bash(fx, R):
    """Bash prompt is unchanged: full Starship prompt for every command, grey indicator."""
    rc = fx.root / "bashrc"
    rc.write_text('source "$HOME/.config/shell/prompt.sh"\neval "$(starship init bash)"\n'
                  'export HISTFILE="$HOME/.bash_history"\n')
    env = fx.base_env(SHELL="/bin/bash")
    raw = run_session(["bash", "--noprofile", "--rcfile", str(rc), "-i"], env,
                      str(fx.work / "projA"), ["true\r", "false\r", "echo $STARSHIP_CONFIG\r"])
    lines = screen_of(raw)
    R.show("bash", lines)
    R.check("bash: every prompt keeps the panel, no timestamps",
            sum(1 for l in lines if l.startswith("╭ ")) == 4
            and not any(re.match(TS + " ", l) for l in lines), lines)
    R.check("bash: uses starship-bash.toml with grey indicator",
            any(l.endswith("/.config/starship/starship-bash.toml") for l in lines)
            and f"38;2;{RGB['grey']}m▣" in raw.decode("utf-8", "replace"))
    R.check("bash: arrow is the accent color, also after `false`",
            set(active_arrow_colors(raw)) == {RGB["accent_wsl"]}, active_arrow_colors(raw))


def test_fold_guard(fx, R):
    """nexus-apply.sh refuses to write into the repository when Stow folded."""
    home3 = fx.root / "home-folded"
    home3.mkdir()
    gen = REPO / "packages/starship/.config/starship"
    before = set(p.name for p in gen.iterdir())
    subprocess.run(["stow", "-d", str(REPO / "packages"), "-t", str(home3), "starship"],
                   check=True, env=fx.base_env(), cwd=fx.root)
    folded = (home3 / ".config").is_symlink()
    res = fx.apply("wsl", home=home3, XDG_STATE_HOME=str(fx.root / "state-folded"))
    created = set(p.name for p in gen.iterdir()) - before
    for name in created:                       # undo damage if the guard failed
        p = gen / name
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    R.check("folded deployment detected and refused, nothing written to the repo",
            folded and res.returncode != 0 and "Refusing" in res.stderr and not created,
            (folded, res.returncode, res.stderr, created))


def test_submission_time(fx, R):
    """Timestamp reflects submission, not when the prompt was drawn (slow)."""
    now = time.time()
    wait = 60 - (now % 60) - 4               # prompt drawn ~4s before the minute turns
    if wait < 0:
        wait += 60
    time.sleep(wait)
    raw = fx.zsh([max(0.0, 60 - (time.time() % 60)) + 2.0, "true\r"])
    lines = screen_of(raw)
    expected = time.strftime("%H:%M", time.localtime(time.time() - 1))
    stamped = [l for l in lines if re.match(TS + " ", l)]
    R.check("timestamp equals the submission minute (prompt drawn in the previous minute)",
            stamped and stamped[0].startswith(expected), (stamped, expected))


TESTS = [test_stow_deploy, test_apply, test_core, test_cancel, test_interrupts,
         test_multiline, test_nesting, test_vi_mode, test_factory, test_identity_failures,
         test_no_starship, test_bash, test_fold_guard]


def git_status():
    return subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"],
                          cwd=REPO, capture_output=True, text=True).stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-k", dest="pattern", default="")
    ap.add_argument("--slow", action="store_true")
    ap.add_argument("--keep", action="store_true", help="keep the temporary directory")
    args = ap.parse_args()

    for tool in ("zsh", "bash", "stow", "git", "starship"):
        if not shutil.which(tool):
            raise SystemExit(f"missing dependency: {tool}")

    R = Results(args.verbose)
    status_before = git_status()
    root = tempfile.mkdtemp(prefix="nexus-prompt-test-")
    try:
        fx = Fixture(root)
        tests = TESTS + ([test_submission_time] if args.slow else [])
        for t in tests:
            # Deployment and generation are prerequisites for every other test.
            if args.pattern and args.pattern not in t.__name__ and t not in TESTS[:2]:
                continue
            print(f"{t.__name__}: {t.__doc__.strip().splitlines()[0]}")
            t(fx, R)
        print("repository:")
        R.check("no files created or modified in the repository by the test run",
                git_status() == status_before)
    finally:
        if args.keep:
            print(f"kept {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)

    print(f"\n{R.passed} passed, {len(R.failed)} failed")
    for name in R.failed:
        print(f"  - {name}")
    return 1 if R.failed else 0


if __name__ == "__main__":
    sys.exit(main())
