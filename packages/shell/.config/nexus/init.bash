# Nexus Workbench: Bash initialization.
#
# Hook it from ~/.bashrc with one line:
#
#   [ -r "${XDG_CONFIG_HOME:-$HOME/.config}/nexus/init.bash" ] && . "${XDG_CONFIG_HOME:-$HOME/.config}/nexus/init.bash"
#
# Interactive shells only: scripts and non-interactive Bash are untouched, so
# Bash stays a predictable scripting and recovery shell. Every tool is
# optional; a missing one is skipped.
#
# Machine-specific settings stay in ~/.bashrc itself (it is not managed by
# Nexus) or in ~/.config/nexus/local.bash (unmanaged, sourced last if it exists).

case $- in
*i*) ;;
*) return 0 ;;
esac

_nexus_config="${XDG_CONFIG_HOME:-$HOME/.config}"

# ── User executables ──────────────────────────────

case ":$PATH:" in
*":$HOME/.local/bin:"*) ;;
*) export PATH="$HOME/.local/bin:$PATH" ;;
esac

# ── Mise toolchain management ─────────────────────

# Two safety defaults, exported so they reach every mise command started from
# this shell, project work included (see README: mise safety defaults).
#
# A mistyped or not-yet-installed command must never start a download from
# the prompt. Tools are installed by `nexus sync` or an explicit mise command.
export MISE_NOT_FOUND_AUTO_INSTALL=false
# An install must never drop lockfile entries it does not currently need: the
# Nexus lockfile also pins tools of capabilities this host does not enable.
export MISE_LOCKFILE_AUTO_PRUNE=false

if command -v mise >/dev/null 2>&1; then
  eval "$(mise activate bash)"
fi

# ── Default editor ────────────────────────────────

# Only a default: a value you already set (in ~/.bashrc above the hook, or in
# the environment) is kept, and nothing is set where Neovim is not installed.
if command -v nvim >/dev/null 2>&1; then
  [ -n "${EDITOR:-}" ] || export EDITOR=nvim
  [ -n "${VISUAL:-}" ] || export VISUAL=nvim
fi

# ── Nexus Micro Frame ─────────────────────────────

if [ -r "$_nexus_config/shell/prompt.sh" ]; then
  . "$_nexus_config/shell/prompt.sh"
fi

if command -v starship >/dev/null 2>&1; then
  eval "$(starship init bash)"
fi

# ── Workbench utilities ───────────────────────────

# zoxide: adds `z` and `zi`; `cd` is left alone.
if command -v zoxide >/dev/null 2>&1; then
  eval "$(zoxide init bash)"
fi

# fzf: Ctrl-R history, Ctrl-T files, Alt-C directories (fzf >= 0.48).
if [ -t 0 ] && command -v fzf >/dev/null 2>&1; then
  _nexus_fzf="$(fzf --bash 2>/dev/null)" && eval "$_nexus_fzf"
  unset _nexus_fzf
fi

if [ -r "$_nexus_config/nexus/interactive.sh" ]; then
  . "$_nexus_config/nexus/interactive.sh"
fi

# ── Machine-local settings ────────────────────────

if [ -r "$_nexus_config/nexus/local.bash" ]; then
  . "$_nexus_config/nexus/local.bash"
fi

unset _nexus_config
