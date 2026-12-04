# Nexus — Context-sensitive transient prompt

# Allow machine-specific or temporary disabling
[[ "${NEXUS_TRANSIENT_PROMPT:-1}" == "1" ]] || return 0

# Locate the installed plugin
_nexus_plugin="${XDG_DATA_HOME:-$HOME/.local/share}/zsh/plugins/zsh-transient-prompt/transient-prompt.zsh-theme"

[[ -r "$_nexus_plugin" ]] || return 0

# Load generated environment settings
_nexus_settings="${XDG_STATE_HOME:-$HOME/.local/state}/nexus/prompt.zsh"

[[ -r "$_nexus_settings" ]] || return 0

source "$_nexus_settings"

# Track the previous command's working directory
typeset -g _nexus_last_pwd=''
typeset -g _nexus_context_panel=''

# Remember where each actual command is submitted
function _nexus_record_pwd() {
    _nexus_last_pwd="$PWD"
}

autoload -Uz add-zsh-hook
add-zsh-hook preexec _nexus_record_pwd

# Build the historical prompt
function TRANSIENT_PROMPT_PRETRANSIENT() {
    local arrow_color="$NEXUS_ACCENT"
    local compact_prompt
    local full_prompt

    # Preserve previous command status
    if (( ${STARSHIP_CMD_STATUS:-0} != 0 )); then
        arrow_color="$NEXUS_ERROR"
    fi

    # Compact timestamped command line
    compact_prompt="%F{${NEXUS_MUTED}}%T%f %B%F{${NEXUS_INDICATOR}}${NEXUS_GLYPH}%f %F{${arrow_color}}❯%f%b "

    TRANSIENT_PROMPT_TRANSIENT_PROMPT="$compact_prompt"

    # Preserve information panel on directory transitions
    if [[ "$PWD" != "$_nexus_last_pwd" ]]; then

        # Render the original Starship prompt
        full_prompt="${(e)TRANSIENT_PROMPT_PROMPT}"

        # Keep the information panel, removing the input line
        if [[ "$full_prompt" == *$'\n'* ]]; then
            _nexus_context_panel="${full_prompt%$'\n'*}"

            TRANSIENT_PROMPT_TRANSIENT_PROMPT='${_nexus_context_panel}'$'\n'"$compact_prompt"
        fi

    fi

    return 0
}

# Remove historical right prompt
TRANSIENT_PROMPT_TRANSIENT_RPROMPT=''

# Load the plugin
source "$_nexus_plugin"

unset _nexus_plugin _nexus_settings

