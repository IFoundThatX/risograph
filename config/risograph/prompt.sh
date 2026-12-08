# Risograph Cyber prompt, for bash and zsh (sourced from ~/.bashrc, ~/.zshrc).
#
#   alex@box ~/w/box :main 10.10.14.2 > 10.10.11.42 (box) ok »
#
# It prints in the terminal's own ANSI inks, which riso-theme sets for every
# theme, so a theme switch needs nothing from it. A prompt costs no process:
# the git branch comes from walking up to .git/HEAD, the VPN address from the
# file riso-ink keeps current, the target from riso-target's file. While they
# are known, $LHOST (your VPN address), $RHOST and $TARGET are exported.
#
# Untrusted text (branch names, file contents) is never part of the prompt
# string itself, only of variables it expands, so a branch named $(...)
# cannot run anything.
# shellcheck shell=bash disable=SC2034,SC3043,SC3044

[ -n "${BASH_VERSION:-}${ZSH_VERSION:-}" ] || return 0

if [ -n "${XDG_RUNTIME_DIR:-}" ]; then _riso_net="$XDG_RUNTIME_DIR/risograph/net"
else _riso_net="/tmp/risograph-$UID/net"; fi
_riso_tgt="${XDG_STATE_HOME:-$HOME/.local/state}/risograph/target"

_riso_scan() {
    local d=$PWD head='' k v name
    # git: the nearest .git, a directory or (worktrees, submodules) a file
    while :; do
        if [ -f "$d/.git/HEAD" ]; then
            IFS= read -r head < "$d/.git/HEAD" || :
            break
        elif [ -f "$d/.git" ]; then
            IFS= read -r head < "$d/.git" || :
            head=${head#gitdir: }
            case $head in /*) ;; *) head=$d/$head ;; esac
            { IFS= read -r head < "$head/HEAD"; } 2>/dev/null || :
            break
        fi
        [ -n "$d" ] || break
        d=${d%/*}
    done
    case $head in
        'ref: refs/heads/'*) _riso_git=" :${head#ref: refs/heads/}" ;;
        ref:*)               _riso_git=" :${head##*/}" ;;
        ????????*)           _riso_git=" :${head:0:7}" ;;
        *)                   _riso_git='' ;;
    esac

    # the VPN address riso-ink sees (tun/tap/wg/ppp)
    _riso_lh=''
    if [ -r "$_riso_net" ]; then
        while IFS='=' read -r k v; do
            [ "$k" = RISO_VPN_IP ] && { v=${v#\'}; _riso_lh=${v%\'}; }
        done < "$_riso_net"
    fi
    if [ -n "$_riso_lh" ]; then
        export LHOST=$_riso_lh; _riso_lhost=$_riso_lh
    elif [ -n "${_riso_lhost:-}" ] && [ "${LHOST:-}" = "$_riso_lhost" ]; then
        unset LHOST; _riso_lhost=''
    fi

    # the target (riso-target): "ADDRESS [NAME]"
    _riso_rh=''
    if [ -r "$_riso_tgt" ]; then
        IFS=' ' read -r k name < "$_riso_tgt" || :
        if [ -n "$k" ]; then
            _riso_rh=" > $k${name:+ ($name)}"
            export RHOST=$k TARGET=$k; _riso_rhost=$k
        fi
    fi
    if [ -z "$_riso_rh" ] && [ -n "${_riso_rhost:-}" ] && [ "${RHOST:-}" = "$_riso_rhost" ]; then
        unset RHOST TARGET; _riso_rhost=''
    fi
    [ -n "$_riso_lh" ] && _riso_lh=" $_riso_lh"
}

if [ -n "${BASH_VERSION:-}" ]; then
    _riso_prompt() {
        local last=$?
        _riso_scan
        if [ "$last" -eq 0 ]; then _riso_ok=ok; _riso_err=''; else _riso_ok=''; _riso_err=$last; fi
        return $last            # later PROMPT_COMMAND entries see the real status
    }
    PROMPT_DIRTRIM=3
    # Built once. Colours are literal escapes; data only comes in through
    # ${...}, which bash expands after decoding \u, \w and friends.
    PS1='\[\e[0;36m\]\u\[\e[0;90m\]@\h \[\e[0;1m\]\w\[\e[0;35m\]${_riso_git}\[\e[0;36m\]${_riso_lh}\[\e[0;31m\]${_riso_rh}\[\e[0;32m\] ${_riso_ok}\[\e[0;31m\]${_riso_err} \[\e[1;31m\]»\[\e[0m\] '
    # First in line, so $? is still the command's status when it is read.
    case ";${PROMPT_COMMAND:-};" in
        *";_riso_prompt;"*|*";_riso_prompt"*) ;;
        *) PROMPT_COMMAND="_riso_prompt${PROMPT_COMMAND:+;$PROMPT_COMMAND}" ;;
    esac
else
    _riso_prompt() {
        local last=$?
        _riso_scan
        local mark
        if [ "$last" -eq 0 ]; then mark='%F{green}ok'; else mark="%F{red}$last"; fi
        # % starts a prompt escape in zsh: double it in anything read from disk
        PROMPT="%F{cyan}%n%F{8}@%m %f%B%3~%b%F{magenta}${_riso_git//\%/%%}%F{cyan}${_riso_lh}%F{red}${_riso_rh//\%/%%} ${mark} %B%F{red}»%f%b "
    }
    typeset -ga precmd_functions
    precmd_functions=(_riso_prompt ${precmd_functions:#_riso_prompt})
fi
