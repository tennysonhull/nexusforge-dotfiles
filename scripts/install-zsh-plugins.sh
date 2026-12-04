#!/usr/bin/env bash

set -euo pipefail

plugin_root="${XDG_DATA_HOME:-$HOME/.local/share}/zsh/plugins"

mkdir -p "$plugin_root"

install_plugin() {
  local name="$1"
  local repository="$2"
  local version="$3"
  local destination="$plugin_root/$name"

  if [[ -d "$destination/.git" ]]; then
    printf 'Already installed: %s\n' "$name"
  elif [[ -e "$destination" ]]; then
    printf 'Unexpected existing path: %s\n' "$destination" >&2
    return 1
  else
    printf 'Installing %s (%s)...\n' "$name" "$version"

    git clone \
      --single-branch \
      --branch "$version" \
      --depth 1 \
      "$repository" \
      "$destination"
  fi
}

install_plugin \
  zsh-transient-prompt \
  https://github.com/olets/zsh-transient-prompt.git \
  v1.0.1
