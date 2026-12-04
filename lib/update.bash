# shellcheck shell=bash disable=SC2153  # TOOLS and friends come from the nexus CLI
#
# ╭ NEXUS WORKBENCH: nexus update
#
# Sourced by packages/nexus/.local/bin/nexus for the `update` command only.
# It uses that file's helpers (output, inventory, lockfile, classifier,
# mise_scoped, editor state) and adds nothing to the other commands.
#
# Updating is the one deliberate way versions move:
#   tools    re-resolve each declared family in mise.local.lock, then install
#   editor   let Lazy.nvim advance the plugins, then approve the result by
#            replacing lazy-lock.json in the repository in one rename
# Both leave the changed files uncommitted for review. Nothing is committed,
# pushed, pruned or deleted, and neither step is atomic.

# Releases younger than this are not adopted (same policy as the first lock).
# This applies to mise-managed tools only: plugin commits have no such delay.
MIN_RELEASE_AGE="${NEXUS_MIN_RELEASE_AGE:-7d}"
LOCK_PLATFORMS="linux-x64,linux-arm64"

usage_update() {
  cat <<'EOF'
Usage: nexus update --check
       nexus update tools  [--dry-run]
       nexus update editor [--dry-run]
       nexus update --all  [--dry-run]

Advance Nexus-managed versions deliberately. Nothing else is touched: not
personal mise tools, not project dependencies, not system packages.

  --check          Show what an update would change (tools and editor), and
                   change nothing. Same as: nexus update --all --dry-run
  tools            Re-resolve every declared tool inside its declared version
                   family, write mise.local.lock, install the new versions.
                   Older versions stay installed.
  editor           Operator hosts: let Lazy.nvim update the Neovim plugins,
                   then record the new commits in lazy-lock.json. Refused
                   while an earlier editor operation is unfinished, or when
                   upstream could not be inspected for every plugin.
  --all            tools, then editor
  -n, --dry-run    Show what the named update would change; change nothing

A tool never leaves its declared family on its own. To adopt a newer family,
or to pin an exact version, edit the declaration (packages/*/.config/mise/
conf.d/nexus-*.local.toml) and run `nexus update tools`: the edit and the new
lock entry then appear together in `git diff`.

Tool releases younger than 7 days are not adopted (NEXUS_MIN_RELEASE_AGE
overrides). Editor plugins have no release-age delay: an update takes the
newest commit Lazy.nvim's rules allow.

The editor check compares each locked commit with the head of its branch
upstream. For a plugin that follows its branch that is exactly what an update
would install. For a plugin held by a version, tag, commit or pin the
constraint is not evaluated: newer commits are reported as observed, and
Lazy.nvim decides at update time whether anything moves.

Changed files are left uncommitted. Review with git diff, then commit, or
discard with git checkout and run nexus sync.

Exit status: 0 done or nothing to do, 1 a step failed or upstream could not
be inspected (an unverified check is not "up to date"), 2 usage.
EOF
}

cmd_update() {
  local dry=0 tools=0 editor=0 arg
  for arg in "$@"; do
    case "$arg" in
    tools) tools=1 ;;
    editor) editor=1 ;;
    --all) tools=1 editor=1 ;;
    --check) dry=1 tools=1 editor=1 ;;
    -n | --dry-run) dry=1 ;;
    -h | --help)
      usage_update
      return 0
      ;;
    *) die "update: unknown argument '$arg' (see: nexus update --help)" 2 ;;
    esac
  done
  if [[ "$tools" -eq 0 && "$editor" -eq 0 ]]; then
    printf 'nexus: update needs a target: tools, editor, --all or --check\n\n' >&2
    usage_update >&2
    return 2
  fi

  require_context
  inspect_tools

  local title="Nexus Workbench update"
  [[ "$dry" -eq 1 ]] && title+=" · check only, nothing will be changed"
  head_line "$title"
  field host "$(host_summary)"

  UPDATE_CHANGED=() UPDATE_UNVERIFIED=()
  [[ "$tools" -eq 1 ]] && update_tools "$dry"
  if [[ "$editor" -eq 1 ]]; then
    if has_capability operator; then
      update_editor "$dry"
    else
      section "Editor"
      note "the operator capability is not enabled on this host; nothing to update"
    fi
  fi

  gap
  if [[ "${#UPDATE_UNVERIFIED[@]}" -gt 0 ]]; then
    foot_line "${C_FAIL}check incomplete${C_RESET}: not verified: ${UPDATE_UNVERIFIED[*]} · nothing was changed"
    return 1
  elif [[ "$dry" -eq 1 ]]; then
    foot_line "check complete · nothing was changed"
  elif [[ "${#UPDATE_CHANGED[@]}" -eq 0 ]]; then
    foot_line "${C_OK}already up to date${C_RESET} · nothing was changed"
  else
    foot_line "${C_OK}updated${C_RESET} · changed and left uncommitted: ${UPDATE_CHANGED[*]}"
    {
      printf '\nReview:  git -C %s diff\n' "$(tilde "$REPO")"
      printf 'Keep:    commit the changed files, then run nexus sync on the other hosts.\n'
      printf 'Discard: git -C %s checkout -- %s, then run nexus sync.\n' "$(tilde "$REPO")" "${UPDATE_CHANGED[*]}"
    } >&2
  fi
}

UPDATE_CHANGED=()
UPDATE_UNVERIFIED=() # what a check could not inspect; never reported as current
UPDATE_BACKUP=""

update_abort() { # what
  gap
  foot_line "${C_FAIL}update stopped at: $1${C_RESET}"
  {
    printf '\n'
    if [[ "${#UPDATE_CHANGED[@]}" -gt 0 ]]; then
      printf 'Changed and left in place: %s\n' "${UPDATE_CHANGED[*]}"
    else
      printf 'Nothing was changed.\n'
    fi
    [[ -n "$UPDATE_BACKUP" ]] && printf 'Copies from before the update: %s\n' "$(tilde "$UPDATE_BACKUP")"
    printf 'Updates are not atomic. Installed versions are never removed, so the previous state stays available.\n'
  } >&2
  exit 1
}

update_backup() { # file   -> keeps a copy of a file about to be rewritten
  if [[ -z "$UPDATE_BACKUP" ]]; then
    UPDATE_BACKUP="$STATE_HOME/nexus/backup/update-$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$UPDATE_BACKUP"
  fi
  cp -p "$1" "$UPDATE_BACKUP/"
}

# ── Tools ─────────────────────────────────────────────────────────────

declare -A UP_NEW

# Ask mise what re-resolving the managed tools would change. Only the
# managed tools are named; --dry-run writes nothing.
update_plan_tools() {
  UP_NEW=()
  local json re
  re='\{"name":"([^"]+)","backend":"[^"]*","lockfile":"[^"]*","old_versions":\[([^]]*)\],"new_versions":\[([^]]*)\]\}'
  json="$(MISE_LOCKFILE_AUTO_PRUNE=false mise_scoped lock --global --bump --dry-run --json \
    --platform "$LOCK_PLATFORMS" --minimum-release-age "$MIN_RELEASE_AGE" 2>"$UPDATE_ERR")" || return 1
  json="${json//[$' \n\t\r']/}"
  [[ "$json" == "["*"]" ]] || return 1
  while [[ "$json" =~ $re ]]; do
    UP_NEW[${BASH_REMATCH[1]}]="${BASH_REMATCH[3]//\"/}"
    json="${json#*"${BASH_REMATCH[0]}"}"
  done
  [[ "$json" != *'"name"'* ]] # anything left unparsed means the plan is not understood
}

in_family() { # version family
  [[ "$1" == "$2" || "$1" == "$2".* ]]
}

update_tools() { # dry
  section "Tools"
  local tool newest changes=0 inactive=() before entry
  local -A old_version=()
  make_tmp # removed on every exit path, update_abort included
  UPDATE_ERR="$NEXUS_TMP/mise-lock.err"

  if [[ -n "$EFF_PROBLEM" ]]; then
    fail "tools cannot be inspected: $EFF_PROBLEM"
    update_abort "tools"
  fi
  for tool in "${TOOLS[@]}"; do
    classify_tool "$tool"
    case "$TS_CODE" in
    overridden | unlinked)
      fail "$tool: $TS_TEXT"
      detail "an update needs the Nexus declarations in effect; run: nexus sync"
      update_abort "tools"
      ;;
    esac
  done

  if ! update_plan_tools; then
    fail "mise could not work out the available versions"
    while IFS= read -r entry; do [[ "$entry" == *ERROR* ]] && detail "${entry#mise ERROR }"; done <"$UPDATE_ERR"
    detail "nothing was verified: this is not a statement that the tools are current"
    update_abort "tools"
  fi

  printf '%s│%s   %s%-12s %-9s %-10s %s%s\n' "$C_MUTED" "$C_RESET" "$C_MUTED" tool declared locked update "$C_RESET"
  for tool in "${TOOLS[@]}"; do
    entry="current"
    if ! lock_matches "$tool"; then
      # The declaration was edited: a deliberate family change or exact pin.
      changes=$((changes + 1))
      entry="${C_OK}→ ${UP_NEW[$tool]:-${LOCK_VERSION[$tool]:-?}}${C_RESET} (declaration changed)"
    elif [[ -n "${UP_NEW[$tool]:-}" && "${UP_NEW[$tool]}" != "${LOCK_VERSION[$tool]:-}" ]]; then
      changes=$((changes + 1))
      entry="${C_OK}→ ${UP_NEW[$tool]}${C_RESET}"
    elif [[ "${TOOL_REQUEST[$tool]}" == "${LOCK_VERSION[$tool]:-}" ]]; then
      entry="pinned exactly"
    fi
    # Informational: the newest release overall, when the family excludes it.
    newest="$(mise_global latest "$tool" 2>/dev/null | head -n 1)"
    if [[ "$newest" =~ ^[0-9] ]] && ! in_family "$newest" "${TOOL_REQUEST[$tool]}"; then
      entry+="${C_MUTED} · $newest exists outside the declared family${C_RESET}"
    fi
    printf '%s│%s   %-12s %-9s %-10s %s\n' "$C_MUTED" "$C_RESET" "$tool" \
      "${TOOL_REQUEST[$tool]}" "${LOCK_VERSION[$tool]:--}" "$entry"
  done
  for tool in $ALL_DECLARED; do
    [[ -n "${TOOL_REQUEST[$tool]:-}" ]] || inactive+=("$tool")
  done
  if [[ "${#inactive[@]}" -gt 0 ]]; then
    note "not checked, their capability is not enabled on this host: ${inactive[*]}"
    detail "their lockfile entries are kept as they are; update them from a host that enables them"
  fi
  note "a family is never left automatically; edit the declaration to adopt another one"

  if [[ "$1" -eq 1 ]]; then
    note "$(plural "$changes" tool) would change · releases younger than $MIN_RELEASE_AGE are not adopted"
    return
  fi
  if [[ "$changes" -eq 0 ]]; then
    ok "every tool is at the newest eligible version of its family"
    return
  fi

  # Apply: lockfile first, then a locked install of exactly that lockfile.
  update_backup "$LOCK"
  for tool in "${TOOLS[@]}"; do old_version[$tool]="${LOCK_VERSION[$tool]:-}"; done
  before="$(lock_snapshot)"
  if ! MISE_LOCKFILE_AUTO_PRUNE=false mise_scoped lock --global --bump \
    --platform "$LOCK_PLATFORMS" --minimum-release-age "$MIN_RELEASE_AGE" >&2; then
    fail "mise lock failed (output above)"
    lock_changed_note
    update_abort "tools: lock"
  fi
  load_lock || true
  # The lock operation was scoped by name, but that is verified, not assumed:
  # every entry that is not a managed tool of this host must be untouched.
  if [[ "$(lock_snapshot)" != "$before" ]]; then
    cat "$UPDATE_BACKUP/${LOCK##*/}" >"$LOCK"
    load_lock || true
    fail "mise changed lockfile entries outside the managed tools of this host; the lockfile was put back"
    update_abort "tools: lock"
  fi
  UPDATE_CHANGED+=("$LOCK_REL")
  for tool in "${TOOLS[@]}"; do
    if ! lock_matches "$tool"; then
      fail "$tool: $LOCK_PROBLEM"
      update_abort "tools: lock"
    fi
  done
  ok "lockfile re-resolved for $(plural "$changes" tool)"

  if ! mise_scoped install --locked >&2; then
    fail "the lockfile was advanced, but installing the new versions failed (output above)"
    detail "finish:  nexus sync   (installs what the lockfile now says)"
    detail "abandon: cp $(tilde "$UPDATE_BACKUP")/${LOCK##*/} $(tilde "$LOCK")"
    update_abort "tools: install"
  fi
  inspect_tools
  for tool in "${TOOLS[@]}"; do
    classify_tool "$tool"
    if [[ "$TS_LEVEL" == fail ]]; then
      fail "$tool: $TS_TEXT"
      update_abort "tools: verify"
    fi
    [[ "${old_version[$tool]:-}" != "${LOCK_VERSION[$tool]}" ]] &&
      ok "$tool ${old_version[$tool]:-(new)} → ${LOCK_VERSION[$tool]}"
  done
  note "previous versions remain installed; open a new shell to use the new ones"
}

# Lockfile content that an update of this host's tools must not change: the
# full text of every entry that is not one of the managed tools.
lock_snapshot() {
  local line keep=1 name
  while IFS= read -r line; do
    if [[ "$line" =~ ^\[\[tools\.\"?([^]\"]+)\"?\]\]$ ]]; then
      name="${BASH_REMATCH[1]}"
      keep=1
      [[ -n "${TOOL_REQUEST[$name]:-}" ]] && keep=0
    fi # sub-tables ([tools.x."platforms..."]) belong to the entry above
    [[ "$keep" -eq 1 ]] && printf '%s\n' "$line"
  done <"$LOCK" | sha256sum
}

lock_changed_note() {
  if ! cmp -s "$UPDATE_BACKUP/${LOCK##*/}" "$LOCK"; then
    UPDATE_CHANGED+=("$LOCK_REL")
    detail "the lockfile was partly rewritten; put it back with:"
    detail "cp $(tilde "$UPDATE_BACKUP")/${LOCK##*/} $(tilde "$LOCK")"
  fi
}

# ── Editor ────────────────────────────────────────────────────────────

ED_ELIGIBLE=()   # follows its branch, and the branch head upstream is not the locked commit
ED_OBSERVED=()   # newer commits upstream, but a constraint decides: "name (constraint)"
ED_UNKNOWN=()    # upstream could not be inspected
ED_CONSTRAINTS=0 # 1 when Lazy.nvim's specification could be read

# Compare each locked commit with the head of its branch upstream. Reads
# only: one `git ls-remote` per plugin, in parallel, nothing is fetched. The
# constraints come from Lazy.nvim's own parsed specification.
update_plan_editor() {
  ED_ELIGIBLE=() ED_OBSERVED=() ED_UNKNOWN=() ED_CONSTRAINTS=0
  local tmp name remote constraint
  local -A held=()
  make_tmp
  tmp="$NEXUS_TMP/ls-remote"
  mkdir -p "$tmp"
  for name in "${ED_PLUGINS[@]}"; do
    (
      url="$(git -C "$LAZY_DIR/$name" remote get-url origin 2>/dev/null)" || exit 0
      GIT_TERMINAL_PROMPT=0 timeout 60 git ls-remote "$url" "refs/heads/${ED_BRANCH[$name]}" 2>/dev/null | cut -f1 >"$tmp/$name"
    ) &
  done
  wait
  if PATH="$(managed_path)" type -P nvim >/dev/null && editor_spec; then
    ED_CONSTRAINTS=1
    while IFS=$'\t' read -r name constraint; do
      [[ -n "$name" && "$constraint" != "-" ]] && held[$name]="$constraint"
    done <<<"$ED_SPEC"
  fi
  for name in "${ED_PLUGINS[@]}"; do
    remote=""
    [[ -s "$tmp/$name" ]] && remote="$(<"$tmp/$name")"
    if [[ ! "$remote" =~ ^[0-9a-f]{40,}$ ]]; then
      ED_UNKNOWN+=("$name")
    elif [[ "$remote" == "${ED_COMMIT[$name]}" ]]; then
      continue
    elif [[ "$ED_CONSTRAINTS" -eq 0 ]]; then
      ED_OBSERVED+=("$name")
    elif [[ -n "${held[$name]:-}" ]]; then
      ED_OBSERVED+=("$name (${held[$name]})")
    else
      ED_ELIGIBLE+=("$name")
    fi
  done
}

update_editor() { # dry
  section "Editor"
  local name old_lock rc total changed=()
  local -A old_commit=()

  if ! load_editor; then
    fail "$ED_TEXT"
    update_abort "editor"
  fi
  editor_pending
  if [[ "$ED_PENDING" == running ]]; then
    fail "an editor $ED_PENDING_WHAT is still in progress (another nexus, or the Neovim it started); wait for it to finish"
    update_abort "editor"
  elif [[ "$ED_PENDING" == interrupted ]]; then
    fail "$(pending_text)"
    detail "an update starts from the approved state; complete it first: nexus sync"
    update_abort "editor"
  fi
  if [[ "$ED_STATE" != ok ]]; then
    fail "editor: $ED_TEXT"
    detail "an update starts from the approved state; run: nexus sync"
    update_abort "editor"
  fi
  total="$(plural "${#ED_PLUGINS[@]}" plugin)"

  update_plan_editor
  if [[ "${#ED_UNKNOWN[@]}" -eq "${#ED_PLUGINS[@]}" ]]; then
    fail "upstream could not be inspected for any of the $total (offline?); nothing is known about updates"
  elif [[ "${#ED_UNKNOWN[@]}" -gt 0 ]]; then
    fail "upstream could not be inspected for ${#ED_UNKNOWN[@]} of $total: ${ED_UNKNOWN[*]}"
  fi
  if [[ "${#ED_ELIGIBLE[@]}" -gt 0 ]]; then
    note "${#ED_ELIGIBLE[@]} of $total would be advanced to the head of their branch:"
    detail "${ED_ELIGIBLE[*]}"
  fi
  if [[ "${#ED_OBSERVED[@]}" -gt 0 ]]; then
    if [[ "$ED_CONSTRAINTS" -eq 1 ]]; then
      note "$(plural "${#ED_OBSERVED[@]}" plugin) with newer commits upstream but held by a constraint that was not evaluated;"
      detail "Lazy.nvim moves these only if the constraint allows it: ${ED_OBSERVED[*]}"
    else
      note "${#ED_OBSERVED[@]} of $total have newer commits upstream: ${ED_OBSERVED[*]}"
      detail "observed only: Lazy.nvim's version constraints could not be read, so these are not confirmed updates"
    fi
  fi
  if [[ "${#ED_UNKNOWN[@]}" -eq 0 && "${#ED_ELIGIBLE[@]}" -eq 0 && "${#ED_OBSERVED[@]}" -eq 0 ]]; then
    ok "$total: each is at the head of its branch upstream"
  fi
  note "not covered: Mason packages, language servers and Tree-sitter parsers are not version-locked;"
  detail "update those inside Neovim (:Mason, :TSUpdate) when you choose to"

  if [[ "${#ED_UNKNOWN[@]}" -gt 0 ]]; then
    UPDATE_UNVERIFIED+=("editor plugins upstream")
    [[ "$1" -eq 1 ]] && return
    note "not updating on an incomplete inspection; nothing was changed"
    update_abort "editor"
  fi
  if [[ "$1" -eq 1 || $((${#ED_ELIGIBLE[@]} + ${#ED_OBSERVED[@]})) -eq 0 ]]; then
    return
  fi
  if ! PATH="$(managed_path)" type -P nvim >/dev/null; then
    fail "nvim is not available"
    update_abort "editor"
  fi

  for name in "${ED_PLUGINS[@]}"; do old_commit[$name]="${ED_COMMIT[$name]}"; done
  update_backup "$NVIM_LOCK"
  old_lock="$UPDATE_BACKUP/${NVIM_LOCK##*/}"
  editor_begin update
  rc=$?
  if [[ "$rc" -eq 2 ]]; then
    fail "an editor operation is still in progress (another nexus, or the Neovim it started); wait for it to finish"
    update_abort "editor"
  elif [[ "$rc" -ne 0 ]] || ! editor_seed; then
    fail "cannot record the editor operation under $(tilde "${EDITOR_PENDING%/*}"); nothing was changed"
    update_abort "editor"
  fi

  # Lazy.nvim advances the checkouts and its working lockfile. The approved
  # lockfile is untouched until the result has been checked, so an update
  # that is interrupted here is undone by `nexus sync`.
  note "running Lazy.nvim update (this advances plugins; nexus sync only ever restores)"
  run_nvim --headless "+Lazy! update" +qa >"$EDITOR_LOG" 2>&1 || true
  if ! update_approve_editor; then
    fail "the update did not produce a usable lockfile: $UPDATE_EDITOR_PROBLEM"
    detail "Neovim's output: $(tilde "$EDITOR_LOG")"
    detail "the approved lockfile was not changed; return the plugins to it: nexus sync"
    update_abort "editor"
  fi
  editor_end
  cmp -s "$old_lock" "$NVIM_LOCK" || UPDATE_CHANGED+=("$NVIM_LOCK_REL")
  for name in "${ED_PLUGINS[@]}"; do
    [[ "${old_commit[$name]:-}" == "${ED_COMMIT[$name]}" ]] && continue
    changed+=("$name")
    ok "$name ${old_commit[$name]:0:7} → ${ED_COMMIT[$name]:0:7}"
  done
  if [[ "${#changed[@]}" -eq 0 ]]; then
    ok "Lazy.nvim made no changes"
  else
    note "restart Neovim to load the updated plugins"
  fi
}

# Accept Lazy.nvim's working lockfile as the new approved one, but only if
# it still lists every previously approved plugin and the checkouts agree
# with it. The repository file is replaced by a rename: it is the old
# content or the new, never a partial write. The link in ~/.config/nvim
# points at the path, so it is unaffected.
UPDATE_EDITOR_PROBLEM=""

update_approve_editor() {
  UPDATE_EDITOR_PROBLEM=""
  local name new="$NVIM_LOCK.nexus-new" approved
  # Staged inside .git (same filesystem, invisible to Stow and to git status).
  [[ -d "$REPO/.git" ]] && new="$REPO/.git/nexus-lazy-lock.new"
  local -a before=("${ED_PLUGINS[@]}")
  if [[ ! -s "$NVIM_WORK_LOCK" ]]; then
    UPDATE_EDITOR_PROBLEM="Lazy.nvim left no working lockfile"
    return 1
  fi
  approved="$NVIM_LOCK"
  NVIM_LOCK="$NVIM_WORK_LOCK" # judge the candidate with the usual reader
  load_editor || true
  NVIM_LOCK="$approved"
  if [[ "$ED_STATE" != ok ]]; then
    UPDATE_EDITOR_PROBLEM="$ED_TEXT"
  else
    for name in "${before[@]}"; do
      [[ -n "${ED_COMMIT[$name]:-}" ]] && continue
      UPDATE_EDITOR_PROBLEM="$name is no longer listed"
      break
    done
  fi
  if [[ -z "$UPDATE_EDITOR_PROBLEM" ]] && ! cmp -s "$NVIM_WORK_LOCK" "$NVIM_LOCK"; then
    if ! { cp "$NVIM_WORK_LOCK" "$new" && chmod --reference="$NVIM_LOCK" "$new" && mv -f "$new" "$NVIM_LOCK"; }; then
      rm -f "$new"
      UPDATE_EDITOR_PROBLEM="could not write $(tilde "$NVIM_LOCK")"
    fi
  fi
  load_editor || true
  [[ -z "$UPDATE_EDITOR_PROBLEM" ]]
}
