# Nexus Workbench: interactive conveniences shared by Bash and Zsh.
#
# Sourced by init.bash and init.zsh, after mise activation, in interactive
# shells only. Scripts and non-interactive shells never see these aliases.
#
# Rules: every tool is optional (a missing one must not break the shell), and
# familiar commands keep their meaning: cd, cat, grep, find and ls are not
# replaced. Enhanced tools are reached by their own names (z, bat, rg, fd).

# ── Listings (eza, falling back to ls) ────────────
#
# ll: long listing. la: hidden files too, short format (as Debian's `ls -A`).
# lt: two-level tree.

if command -v eza >/dev/null 2>&1; then
  alias ll='eza -l --group-directories-first --git'
  alias la='eza -a --group-directories-first'
  alias lt='eza --tree --level=2 --group-directories-first'
else
  alias ll='ls -l'
  alias la='ls -A'
fi

# ── fzf: list candidates with fd when available ───
#
# Hidden files are included, .git is not, and .gitignore is respected.

if command -v fzf >/dev/null 2>&1 && command -v fd >/dev/null 2>&1; then
  export FZF_DEFAULT_COMMAND='fd --type f --hidden --exclude .git'
  export FZF_CTRL_T_COMMAND="$FZF_DEFAULT_COMMAND"
  export FZF_ALT_C_COMMAND='fd --type d --hidden --exclude .git'
fi
