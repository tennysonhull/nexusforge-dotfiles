#!/usr/bin/env sh

# ╭ NEXUS / MICRO FRAME
#
# Version: 1.1
# Generates machine-specific and shell-specific
# Starship configuration files.
#
# Usage:
#   sh nexus-apply.sh wsl
#   sh nexus-apply.sh factory
#   sh nexus-apply.sh omarchy-laptop
#   sh nexus-apply.sh omarchy-desktop
#   sh nexus-apply.sh windows

set -eu

config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/starship"
source_file="$config_dir/starship-nexus.toml"

environment="${1:-}"
grey="#808080"

# ── Machine identity ─────────────────────

case "$environment" in
windows)
  glyph="⊞"
  accent="#7aa2f7"
  ;;
wsl)
  glyph="▣"
  accent="#7dcfff"
  ;;
factory)
  glyph="⌬"
  accent="#e0af68"
  ;;
omarchy-laptop)
  glyph="△"
  accent="#bb9af7"
  ;;
omarchy-desktop)
  glyph="▲"
  accent="#bb9af7"
  ;;
*)
  printf '%s\n' \
    "Usage: $0 <environment>" \
    "" \
    "Available environments:" \
    "  windows" \
    "  wsl" \
    "  factory" \
    "  omarchy-laptop" \
    "  omarchy-desktop" >&2
  exit 1
  ;;
esac

# ── Validate source ───────────────────────

if [ ! -f "$source_file" ]; then
  printf 'Missing source theme: %s\n' \
    "$source_file" >&2
  exit 1
fi

# ── Temporary generation directory ───────

tmp_dir="$(mktemp -d "$config_dir/.nexus.XXXXXX")"

trap 'rm -rf "$tmp_dir"' 0

# ── Generate configuration ───────────────

generate_config() {
  shell_name="$1"
  indicator_color="$2"

  filename="starship-$shell_name.toml"
  target_file="$config_dir/$filename"

  sed \
    -e "s/^accent = .*/accent = \"$accent\"/" \
    -e "s/^indicator = .*/indicator = \"$indicator_color\"/" \
    -e "s/▣/$glyph/g" \
    "$source_file" >"$tmp_dir/$filename"

  mv -f "$tmp_dir/$filename" "$target_file"

  printf '  Generated: %s\n' "$filename"
}

# ── Generate shell variants ──────────────

printf '\nNexus Micro Frame v1.1\n'
printf 'Environment: %s %s\n\n' "$glyph" "$environment"

# Zsh: colored environment indicator.
generate_config "zsh" "$accent"

# Bash: grey environment indicator.
generate_config "bash" "$grey"

# PowerShell: colored environment indicator.
generate_config "powershell" "$accent"

printf '\nConfiguration complete.\n'
