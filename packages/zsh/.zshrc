# ── User executables ──────────────────────────────

# Keep PATH free of duplicates (nested shells, re-sourcing, mise).
typeset -U path PATH

export PATH="$HOME/.local/bin:$PATH"

# ── Default editor ────────────────────────────────

export EDITOR=nvim
export VISUAL=nvim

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

if command -v mise >/dev/null 2>&1; then
    eval "$(mise activate zsh)"
fi

# ── Environment-specific integrations ─────────────

# Cursor — Windows/WSL installation
if [[ -d "/mnt/f/Tools/Development/Cursor/resources/app/bin" ]]; then
    export PATH="$PATH:/mnt/f/Tools/Development/Cursor/resources/app/bin"
fi

# ── Nexus Micro Frame ─────────────────────────────

# Shared shell prompt configuration
if [[ -r "${XDG_CONFIG_HOME:-$HOME/.config}/shell/prompt.sh" ]]; then
    source "${XDG_CONFIG_HOME:-$HOME/.config}/shell/prompt.sh"
fi

# Initialize Starship
if command -v starship >/dev/null 2>&1; then
    eval "$(starship init zsh)"

    # The Nexus theme has no right_format; skip the extra
    # `starship prompt --right` process on every prompt.
    RPROMPT=''

    # Context-sensitive transient prompt
    if [[ -r "${XDG_CONFIG_HOME:-$HOME/.config}/zsh/transient-prompt.zsh" ]]; then
        source "${XDG_CONFIG_HOME:-$HOME/.config}/zsh/transient-prompt.zsh"
    fi
fi
