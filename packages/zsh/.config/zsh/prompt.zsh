# Nexus — Starship initialization

if (( $+commands[starship] )); then
    export STARSHIP_CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/starship/starship-zsh.toml"

    eval "$(starship init zsh)"

    # Load optional transient prompt support
    if [[ -r "${XDG_CONFIG_HOME:-$HOME/.config}/zsh/transient-prompt.zsh" ]]; then
        source "${XDG_CONFIG_HOME:-$HOME/.config}/zsh/transient-prompt.zsh"
    fi
fi
