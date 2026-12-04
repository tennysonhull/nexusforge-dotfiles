# Nexus Workbench: Zsh entry point (managed by the Nexus repository).
#
# Everything shared lives in ~/.config/nexus/init.zsh.
# Machine-specific settings go in ~/.config/nexus/local.zsh, which is not
# managed by Nexus and is sourced last.

if [[ -r "${XDG_CONFIG_HOME:-$HOME/.config}/nexus/init.zsh" ]]; then
    source "${XDG_CONFIG_HOME:-$HOME/.config}/nexus/init.zsh"
fi
