# Nexus Workbench: Zsh initialization.
#
# Sourced from ~/.zshrc. Self-sufficient: it does not rely on anything
# inherited from a parent Bash session. Every tool is optional; a missing one
# is skipped, so a partly installed machine still gets a working shell.
#
# Machine-specific settings do not belong here. Put them in
#   ~/.config/nexus/local.zsh   (unmanaged, sourced last if it exists)

[[ -o interactive ]] || return 0

_nexus_config="${XDG_CONFIG_HOME:-$HOME/.config}"

# ── User executables ──────────────────────────────

# Keep PATH free of duplicates (nested shells, re-sourcing, mise).
typeset -U path PATH

export PATH="$HOME/.local/bin:$PATH"

# ── Command history ───────────────────────────────

HISTFILE="$HOME/.zsh_history"
HISTSIZE=50000
SAVEHIST=50000

setopt HIST_IGNORE_DUPS
setopt HIST_IGNORE_SPACE
setopt SHARE_HISTORY

# ── Command completion ────────────────────────────

autoload -Uz compinit
compinit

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
    eval "$(mise activate zsh)"
fi

# ── Default editor ────────────────────────────────

# Only a default: a value already in the environment is kept (set your own in
# ~/.config/nexus/local.zsh), and nothing is set where Neovim is not installed.
if command -v nvim >/dev/null 2>&1; then
    [[ -n "${EDITOR:-}" ]] || export EDITOR=nvim
    [[ -n "${VISUAL:-}" ]] || export VISUAL=nvim
fi

# ── Nexus Micro Frame ─────────────────────────────

# Shared shell prompt configuration
if [[ -r "$_nexus_config/shell/prompt.sh" ]]; then
    source "$_nexus_config/shell/prompt.sh"
fi

# Initialize Starship
if command -v starship >/dev/null 2>&1; then
    eval "$(starship init zsh)"

    # The Nexus theme has no right_format; skip the extra
    # `starship prompt --right` process on every prompt.
    RPROMPT=''

    # Context-sensitive transient prompt
    if [[ -r "$_nexus_config/zsh/transient-prompt.zsh" ]]; then
        source "$_nexus_config/zsh/transient-prompt.zsh"
    fi
fi

# ── Workbench utilities ───────────────────────────

# zoxide: adds `z` and `zi`; `cd` is left alone.
if command -v zoxide >/dev/null 2>&1; then
    eval "$(zoxide init zsh)"
fi

# fzf: Ctrl-R history, Ctrl-T files, Alt-C directories (fzf >= 0.48).
# Key bindings need a terminal; `zsh -ic ...` without one skips them.
if [[ -t 0 ]] && command -v fzf >/dev/null 2>&1; then
    _nexus_fzf="$(fzf --zsh 2>/dev/null)" && eval "$_nexus_fzf"
    unset _nexus_fzf
fi

if [[ -r "$_nexus_config/nexus/interactive.sh" ]]; then
    source "$_nexus_config/nexus/interactive.sh"
fi

# ── Machine-local settings ────────────────────────

if [[ -r "$_nexus_config/nexus/local.zsh" ]]; then
    source "$_nexus_config/nexus/local.zsh"
fi

unset _nexus_config
