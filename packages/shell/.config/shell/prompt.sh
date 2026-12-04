# Nexus Micro Frame — shared shell configuration.
# This file is sourced by Bash and Zsh.

_nexus_prompt_dir="${XDG_CONFIG_HOME:-$HOME/.config}/starship"

if [ -n "${ZSH_VERSION:-}" ]; then
  export STARSHIP_CONFIG="$_nexus_prompt_dir/starship-zsh.toml"

elif [ -n "${BASH_VERSION:-}" ]; then
  export STARSHIP_CONFIG="$_nexus_prompt_dir/starship-bash.toml"
fi

unset _nexus_prompt_dir
