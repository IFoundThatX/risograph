#!/bin/sh
# Risograph Cyber installer.
# Backs up existing config, installs templates, tools and fonts, renders the
# theme, validates, and writes a rollback script. Nothing is downloaded except
# the apt packages you agree to.
set -eu

RICE=risograph
SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
CONF=${XDG_CONFIG_HOME:-"$HOME/.config"}
DATA=${XDG_DATA_HOME:-"$HOME/.local/share"}
BIN="$HOME/.local/bin"
LIBDIR="$HOME/.local/lib/risograph"
FONTDIR="$DATA/fonts/risograph"
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP="$DATA/$RICE/backups/$STAMP"
MANIFEST="$BACKUP/manifest.tsv"
INSTALLED="$BACKUP/installed.tsv"
NO_PACKAGES=0
ASSUME_YES=0

for arg in "$@"; do
    case "$arg" in
        --no-packages) NO_PACKAGES=1 ;;
        --yes|-y) ASSUME_YES=1 ;;
        --help|-h) printf '%s\n' "Usage: ./install.sh [--yes] [--no-packages]"; exit 0 ;;
        *) printf '%s\n' "Unknown option: $arg" >&2; exit 2 ;;
    esac
done

# The installer stays self-contained: it runs before anything is installed, and
# sourcing riso-lib here would overwrite the paths computed above.
if [ -t 1 ]; then
    C_RESET=$(printf '\033[0m'); C_DIM=$(printf '\033[2m')
    C_RED=$(printf '\033[31m');  C_GREEN=$(printf '\033[32m')
    C_YELLOW=$(printf '\033[33m'); C_CYAN=$(printf '\033[36m')
else
    C_RESET=''; C_DIM=''; C_RED=''; C_GREEN=''; C_YELLOW=''; C_CYAN=''
fi

step()  { printf '\n%s>%s %s\n' "$C_CYAN" "$C_RESET" "$*"; }
item()  { printf '  %s%s%s\n' "$C_DIM" "$*" "$C_RESET"; }
ok()    { printf '%s+%s %s\n' "$C_GREEN" "$C_RESET" "$*"; }
warn()  { printf '%s!%s %s\n' "$C_YELLOW" "$C_RESET" "$*" >&2; }
have()  { command -v "$1" >/dev/null 2>&1; }
first_line() { _l=''; [ -r "$1" ] && IFS= read -r _l < "$1" || true; printf '%s' "$_l"; }

mkdir -p "$CONF" "$DATA/$RICE" "$BIN" "$BACKUP"
: > "$MANIFEST"
: > "$INSTALLED"

# ---------------------------------------------------------------- dependencies
# The whole shell (bar, notices, tiling, clipboard) is one Python process
# drawing with GDK and Cairo, so polybar, dunst and autotiling are not needed.
# The validation step proves the bindings import rather than just exist.
REQUIRED="i3 rofi picom kitty feh maim xclip xdotool i3lock rsvg-convert python3
xprop xrandr xset dbus-send"
OPTIONAL="tmux nvim xss-lock notify-send pactl playerctl brightnessctl htop"
APT_PACKAGES="i3 rofi picom kitty feh maim slop xclip xdotool i3lock librsvg2-bin
x11-utils x11-xserver-utils dbus python3-gi python3-gi-cairo python3-cairo
gir1.2-gtk-3.0 tmux neovim xss-lock libnotify-bin pulseaudio-utils playerctl
brightnessctl htop fonts-inter fonts-jetbrains-mono"

missing=""
for c in $REQUIRED; do have "$c" || missing="$missing $c"; done
python3 -c 'import gi, cairo; gi.require_version("Gdk", "3.0"); gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, PangoCairo' >/dev/null 2>&1 || missing="$missing python3-gi(Gdk,PangoCairo,cairo)"
fc-list 'Inter' family 2>/dev/null | grep -q . || missing="$missing fonts-inter"
fc-list 'JetBrains Mono' family 2>/dev/null | grep -q . || missing="$missing fonts-jetbrains-mono"

check_packages() {
    step "Dependencies"
    absent=''
    for c in $OPTIONAL; do have "$c" || absent="$absent $c"; done
    if [ -z "$missing" ]; then
        ok "all required present"
        [ -z "$absent" ] || item "optional, not installed:$absent"
        return
    fi
    warn "missing:$missing"
    [ "$NO_PACKAGES" -eq 1 ] && { warn "skipping package installation (--no-packages)"; return; }
    have apt-get || { warn "not an apt system; install the commands manually"; return; }
    if [ "$ASSUME_YES" -eq 0 ]; then
        printf '  install the packages from apt? [y/N] '
        read -r ans || ans=n
        case "$ans" in y|Y|yes|YES) ;; *) warn "package installation skipped"; return ;; esac
    fi
    # sudo must stay in the foreground so its password prompt works.
    sudo apt-get update
    # shellcheck disable=SC2086
    if ! sudo apt-get install -y --no-install-recommends $APT_PACKAGES; then
        # One name this release lacks fails the whole transaction: retry one
        # by one, so everything that exists still gets installed.
        warn "retrying package by package"
        for p in $APT_PACKAGES; do
            sudo apt-get install -y --no-install-recommends "$p" >/dev/null 2>&1 || warn "not available: $p"
        done
    fi
    ok "packages installed"
}

# ----------------------------------------------------------------------- backup
backup_path() { # <path> <logical-name>
    src=$1
    rel=$2
    if [ -e "$src" ] || [ -L "$src" ]; then
        mkdir -p "$BACKUP/$(dirname -- "$rel")"
        mv "$src" "$BACKUP/$rel" || return 1
        printf '%s\t%s\n' "$src" "$BACKUP/$rel" >> "$MANIFEST"
        item "saved ${src#"$HOME"/}"
    fi
    return 0
}

# A fresh home lacks parents such as ~/.local/share/fonts: create them first,
# or an absent directory reads as an unwritable one.
writable() { mkdir -p "$(dirname -- "$1")" 2>/dev/null; [ -w "$(dirname -- "$1")" ] || [ -w "$1" ]; }

copy_dir() {
    if ! writable "$2"; then warn "skipping $2 (not writable)"; return 0; fi
    backup_path "$2" "$3" || { warn "skipping $2 (backup failed)"; return 0; }
    mkdir -p "$(dirname -- "$2")"
    cp -R "$1" "$2"
    printf '%s\tdir\n' "$2" >> "$INSTALLED"
}

copy_file() {
    if ! writable "$2"; then warn "skipping $2 (not writable)"; return 0; fi
    backup_path "$2" "$3" || { warn "skipping $2 (backup failed)"; return 0; }
    mkdir -p "$(dirname -- "$2")"
    cp "$1" "$2"
    printf '%s\tfile\n' "$2" >> "$INSTALLED"
}

record() { [ -e "$1" ] && printf '%s\tdir\n' "$1" >> "$INSTALLED" || true; }

# ------------------------------------------------------------------- install
install_rice() {
    # Remember what the user chose; the backup below moves the state away.
    prev_theme=$(first_line "$CONF/risograph/theme")
    prev_wall=$(first_line "$CONF/risograph/wallpaper")
    prev_settings=''
    [ -f "$CONF/risograph/settings" ] && prev_settings=$(cat "$CONF/risograph/settings")
    # 1.x kept the tiling switch in a file of its own
    old_autotile=$(first_line "$CONF/risograph/autotile")

    step "Backing up existing configuration"
    for d in i3 kitty gtk-3.0 gtk-4.0 tmux nvim risograph; do
        backup_path "$CONF/$d" ".config/$d"
    done
    backup_path "$DATA/$RICE/assets" "assets"        # 1.x render cache, unused now
    backup_path "$CONF/fontconfig/conf.d/60-risograph.conf" ".config/fontconfig/conf.d/60-risograph.conf"

    step "Installing configuration, themes, tools and fonts"
    copy_dir "$SRC/config/i3" "$CONF/i3" ".config/i3"
    copy_dir "$SRC/config/risograph" "$CONF/risograph" ".config/risograph"
    copy_dir "$SRC/templates" "$CONF/risograph/templates" ".config/risograph/templates"
    copy_dir "$SRC/themes" "$CONF/risograph/themes" ".config/risograph/themes"
    mkdir -p "$(dirname -- "$LIBDIR")"
    copy_dir "$SRC/lib" "$LIBDIR" ".local/lib/risograph"
    # Byte-code belongs to the installed copy, compiled once here, not to
    # whoever last ran the source tree.
    rm -rf "$LIBDIR/__pycache__"
    python3 -m compileall -q "$LIBDIR" >/dev/null 2>&1 || true

    for s in "$SRC"/scripts/riso-*; do
        [ -f "$s" ] || continue
        base=$(basename -- "$s")
        copy_file "$s" "$BIN/$base" "bin/$base"
        chmod 755 "$BIN/$base"
    done
    # Tools dropped from the project would otherwise linger on PATH forever
    # (riso-ink-bar, riso-ink-notify, riso-display-watch, riso-welcome in 2.0).
    # Back them up before removing: the namespace is ours, the files the user's.
    stale=''
    for f in "$BIN"/riso-*; do
        [ -f "$f" ] || continue
        base=$(basename -- "$f")
        [ -f "$SRC/scripts/$base" ] && continue
        backup_path "$f" "bin/$base" && rm -f "$f"
        stale="$stale $base"
    done
    [ -z "$stale" ] || item "removed stale:$stale"

    # Space Grotesk (the display face) ships as the site's latin subsets, with
    # an alias so "Space Grotesk" finds them; see fonts/60-risograph.conf.
    copy_dir "$SRC/fonts" "$FONTDIR" ".local/share/fonts/risograph"
    rm -f "$FONTDIR/60-risograph.conf"
    copy_file "$SRC/fonts/60-risograph.conf" "$CONF/fontconfig/conf.d/60-risograph.conf" \
        ".config/fontconfig/conf.d/60-risograph.conf"
    have fc-cache && fc-cache "$FONTDIR" >/dev/null 2>&1 || true

    # D-Bus starts the shell, supervised, if a notice arrives before i3 has
    # run it (a user-level service file outranks a system daemon's).
    copy_service

    # Restore the choices so a reinstall is not a silent reset.
    if [ -n "$prev_theme" ] && [ -f "$CONF/risograph/themes/$prev_theme/theme.conf" ]; then
        printf '%s\n' "$prev_theme" > "$CONF/risograph/theme"
        item "keeping theme $prev_theme"
    fi
    if [ -n "$prev_wall" ]; then
        printf '%s\n' "$prev_wall" > "$CONF/risograph/wallpaper"
        item "keeping wallpaper $prev_wall"
    fi
    if [ -n "$prev_settings" ]; then
        printf '%s\n' "$prev_settings" > "$CONF/risograph/settings"
        item "keeping settings"
    else
        {
            printf '# Risograph shell settings (riso-ctl set KEY VALUE; riso-ctl --help).\n'
            case $old_autotile in off) printf 'AUTOTILE=off\n' ;; esac
        } > "$CONF/risograph/settings"
    fi
    item "$(ls "$BIN"/riso-* 2>/dev/null | wc -l | tr -d ' ') tools -> ${BIN#"$HOME"/}"
    item "$("$BIN/riso-themes" 2>/dev/null | wc -l | tr -d ' ') themes, $(ls "$CONF"/risograph/themes/_wallpapers/*.svg 2>/dev/null | wc -l | tr -d ' ') wallpaper compositions"
}

copy_service() {
    svc="$DATA/dbus-1/services/org.freedesktop.Notifications.service"
    backup_path "$svc" ".local/share/dbus-1/services/org.freedesktop.Notifications.service"
    mkdir -p "$(dirname -- "$svc")"
    printf '[D-BUS Service]\nName=org.freedesktop.Notifications\nExec=%s --shell\n' \
        "$BIN/riso-session" > "$svc"
    printf '%s\tfile\n' "$svc" >> "$INSTALLED"
}

warm_previews() {
    [ -x "$BIN/riso-preview" ] || return 0
    n=0
    for t in $("$BIN/riso-themes" 2>/dev/null); do
        "$BIN/riso-preview" theme "$t" >/dev/null 2>&1 && n=$((n + 1))
    done
    for f in "$CONF/risograph/themes/_wallpapers"/*.svg; do
        [ -f "$f" ] || continue
        b=$(basename -- "$f" .svg)
        "$BIN/riso-preview" wallpaper "$b" >/dev/null 2>&1 && n=$((n + 1))
    done
    item "$n previews cached"
}

render() {
    step "Rendering theme"
    # Inside a running i3 session this also reloads i3, kitty, picom and tmux.
    "$BIN/riso-theme"
    record "$CONF/kitty"
    record "$CONF/gtk-3.0"
    record "$CONF/gtk-4.0"
    record "$CONF/tmux"
    record "$CONF/nvim"
}

install_prompt() {
    begin="# >>> risograph prompt >>>"
    end="# <<< risograph prompt <<<"
    for rc in .bashrc .zshrc; do
        target="$HOME/$rc"
        # zsh: only when it is in use
        if [ "$rc" = .zshrc ] && [ ! -f "$target" ]; then
            case ${SHELL:-} in */zsh) ;; *) continue ;; esac
        fi
        if [ -f "$target" ] && grep -F "$begin" "$target" >/dev/null 2>&1; then
            item "prompt already sourced from $rc"
            continue
        fi
        backup_path "$target" "$rc" || continue
        {
            [ -f "$BACKUP/$rc" ] && cat "$BACKUP/$rc" || true
            printf '\n%s\n' "$begin"
            printf '%s\n' '_riso_p="${XDG_CONFIG_HOME:-$HOME/.config}/risograph/prompt.sh"'
            printf '%s\n' '[ -r "$_riso_p" ] && . "$_riso_p"; unset _riso_p'
            printf '%s\n' "$end"
        } > "$target"
        printf '%s\tfile\n' "$target" >> "$INSTALLED"
        item "prompt sourced from $rc"
    done
}

write_rollback() {
    rb="$BACKUP/rollback.sh"
    cat > "$rb" <<'ROLLBACK'
#!/bin/sh
set -eu
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
TAB=$(printf '\t')
if [ -f "$DIR/installed.tsv" ]; then
    while IFS="$TAB" read -r path kind; do
        [ -n "${path:-}" ] || continue
        [ -e "$path" ] || [ -L "$path" ] || continue
        rm -rf "$path"
        printf 'removed %s\n' "$path"
    done < "$DIR/installed.tsv"
fi
if [ -f "$DIR/manifest.tsv" ]; then
    while IFS="$TAB" read -r original saved; do
        [ -n "${original:-}" ] || continue
        [ -e "$saved" ] || [ -L "$saved" ] || continue
        mkdir -p "$(dirname -- "$original")"
        rm -rf "$original"
        mv "$saved" "$original"
        printf 'restored %s\n' "$original"
    done < "$DIR/manifest.tsv"
fi
command -v fc-cache >/dev/null 2>&1 && fc-cache >/dev/null 2>&1 || true
printf '%s\n' "Rollback complete."
ROLLBACK
    chmod 755 "$rb"
}

# ------------------------------------------------------------ live session
# 1.x ran four helpers. In a running session they keep the old bar and own
# the notification name until logout; one of them (display-watch) even
# outlived the X server. Stop them and start the 2.0 shell in their place.
upgrade_session() {
    found=''
    for h in riso-ink-bar riso-ink-notify riso-display-watch riso-autotile riso-welcome; do
        if pgrep -u "$(id -u)" -f "$BIN/$h" >/dev/null 2>&1; then
            pkill -u "$(id -u)" -f "$BIN/$h" 2>/dev/null || true
            found="$found $h"
        fi
    done
    [ -n "$found" ] || return 0
    step "Live session"
    item "stopped 1.x helpers:$found"
    if [ -n "${DISPLAY:-}" ] && have i3-msg && i3-msg -t get_version >/dev/null 2>&1; then
        setsid "$BIN/riso-session" --shell >/dev/null 2>&1 </dev/null &
        item "started riso-ink"
    fi
}

# ------------------------------------------------------------------- validation
session() { [ -n "${DISPLAY:-}" ]; }

# Validate by config-error text rather than exit status, so a headless or
# already-running environment does not produce false failures.
has_config_error() { grep -Eiq 'no such option|doesn.t exist|failed to parse|unknown (key|option|setting)|invalid (option|value|colour|color)'; }

status=0
pass() { printf '  %s+%s %-16s %sok%s\n'      "$C_GREEN" "$C_RESET" "$1" "$C_DIM" "$C_RESET"; }
fail() { printf '  %sx%s %-16s %s\n'          "$C_RED"   "$C_RESET" "$1" "$2"; status=1; }
skip() { printf '  %s-  %-16s %s%s\n'         "$C_DIM"   "$1" "$2" "$C_RESET"; }

validate() {
    step "Validating"

    bad=''
    for s in "$BIN"/riso-*; do
        [ -f "$s" ] || continue
        case $(head -1 "$s") in
            *python*) python3 -c 'import sys
compile(open(sys.argv[1]).read(), sys.argv[1], "exec")' "$s" 2>/dev/null \
                          || bad="$bad $(basename -- "$s")" ;;
            *)        sh -n "$s" 2>/dev/null \
                          || bad="$bad $(basename -- "$s")" ;;
        esac
    done
    [ -z "$bad" ] && pass "scripts" || fail "scripts" "syntax:$bad"

    if [ -f "$CONF/risograph/prompt.sh" ]; then
        bad=''
        bash -n "$CONF/risograph/prompt.sh" 2>/dev/null || bad="$bad bash"
        if have zsh; then zsh -n "$CONF/risograph/prompt.sh" 2>/dev/null || bad="$bad zsh"; fi
        [ -z "$bad" ] && pass "prompt" || fail "prompt" "syntax error:$bad"
    fi

    if have i3; then
        i3 -C -c "$CONF/i3/config" >/dev/null 2>&1 \
            && pass "i3" || fail "i3" "config rejected by i3 -C"
    fi

    if ! have rofi; then :
    elif session; then
        bad=''
        for t in rofi rofi-grid; do
            rofi -no-config -theme "$CONF/risograph/$t.rasi" -dump-theme >/dev/null 2>&1 ||
                bad="$bad $t"
        done
        [ -z "$bad" ] && pass "rofi themes" || fail "rofi themes" "rejected:$bad"
    else skip "rofi themes" "no DISPLAY"
    fi

    if have picom && session; then
        out=$(timeout 2 picom --config "$CONF/risograph/picom.conf" 2>&1 || true)
        printf '%s' "$out" | has_config_error \
            && fail "picom" "config error" || pass "picom"
    fi

    # The shell: every module must import (headless is fine), its D-Bus
    # interfaces must parse (a malformed one only fails when a notice
    # arrives), and the bar must produce a frame (--once maps no window).
    if timeout 20 python3 - "$LIBDIR" <<'EOF' >/dev/null 2>&1; then
import sys
sys.path.insert(0, sys.argv[1])
import riso_ink, riso_i3, riso_shell
from gi.repository import Gio
for doc in (riso_shell.NOTIFY_XML, riso_shell.SHELL_XML):
    assert Gio.DBusNodeInfo.new_for_xml(doc).interfaces
EOF
        pass "shell modules"
    else
        fail "shell modules" "riso_ink/riso_i3/riso_shell do not import"
    fi

    shot="$BACKUP/bar-check.png"
    if timeout 30 "$BIN/riso-ink" --once "$shot" >/dev/null 2>&1 && [ -s "$shot" ]; then
        pass "bar frame"
    else
        fail "bar frame" "riso-ink --once could not render"
    fi
    rm -f "$shot"

    if have fc-match; then
        case $(fc-match -f '%{family}' 'Space Grotesk:bold' 2>/dev/null) in
            *"Space Grotesk"*) pass "fonts" ;;
            *) fail "fonts" "Space Grotesk does not resolve (fc-cache?)" ;;
        esac
    fi

    if have tmux; then
        if tmux -L risovalidate -f /dev/null new-session -d -s v \; \
                source-file "$CONF/tmux/tmux.conf" >/dev/null 2>&1; then
            pass "tmux"
        else
            fail "tmux" "config had errors"
        fi
        tmux -L risovalidate kill-server >/dev/null 2>&1 || true
    fi

    if have nvim; then
        out=$(timeout 10 nvim --headless -u "$CONF/nvim/init.lua" +qa 2>&1 || true)
        [ -z "$out" ] && pass "neovim" || fail "neovim" "config had errors"
    fi

    # The shell reads i3 over its own socket, so prove that path works rather
    # than that a helper script printed something.
    if session && have i3; then
        if timeout 10 python3 - "$LIBDIR" <<'EOF' >/dev/null 2>&1; then
import sys
sys.path.insert(0, sys.argv[1])
import riso_i3
i3 = riso_i3.I3()
assert i3.workspaces(), "no workspaces returned"
i3.close()
EOF
            pass "i3 ipc"
        else
            skip "i3 ipc" "i3 not running here"
        fi
    else skip "i3 ipc" "no DISPLAY"
    fi

    # Previews must actually render, or the pickers fall back to plain text.
    if [ -x "$BIN/riso-preview" ]; then
        bad=''
        first=$("$BIN/riso-themes" 2>/dev/null | head -1)
        [ -n "$first" ] && { p=$("$BIN/riso-preview" theme "$first" 2>/dev/null || true); [ -s "${p:-/nonexistent}" ] || bad="$bad theme"; }
        p=$("$BIN/riso-preview" wallpaper halftone 2>/dev/null || true)
        [ -s "${p:-/nonexistent}" ] || bad="$bad wallpaper"
        [ -z "$bad" ] && pass "previews" || fail "previews" "failed:$bad"
    fi

    # Every theme must define the eight tokens and a valid variant.
    bad=''
    for tconf in "$CONF/risograph/themes"/*/theme.conf; do
        [ -f "$tconf" ] || continue
        (
            NAME=; VARIANT=; WALLPAPER=
            PAPER=; CARD=; INK=; MUTED=; RED=; CYAN=; YELLOW=; VIOLET=
            # shellcheck disable=SC1090
            . "$tconf"
            for v in PAPER CARD INK MUTED RED CYAN YELLOW VIOLET WALLPAPER; do
                eval "[ -n \"\$$v\" ]" || exit 1
            done
            case "$VARIANT" in dark|light) ;; *) exit 1 ;; esac
            [ -f "$CONF/risograph/themes/_wallpapers/$WALLPAPER.svg" ] || exit 1
        ) >/dev/null 2>&1 || bad="$bad $(basename -- "$(dirname -- "$tconf")")"
    done
    count=$("$BIN/riso-themes" 2>/dev/null | wc -l | tr -d ' ')
    [ -z "$bad" ] && pass "themes" || fail "themes" "invalid:$bad"
    [ "${count:-0}" -gt 0 ] || fail "themes" "none found"
}

main() {
    printf '%s\n' "RISOGRAPH CYBER 2.0 — installer"
    check_packages
    install_rice
    render
    warm_previews
    install_prompt
    write_rollback
    upgrade_session
    validate

    theme=$(first_line "$CONF/risograph/theme"); theme=${theme:-riso-dark}
    wall=$(first_line "$CONF/risograph/wallpaper"); wall=${wall:-halftone}
    step "Done"
    if [ "$status" -eq 0 ]; then ok "everything validated"
    else warn "finished with warnings (see above)"; fi
    printf '  %-9s %s (wallpaper: %s)\n' "theme" "$theme" "$wall"
    printf '  %-9s %s\n' "themes" "$("$BIN/riso-themes" 2>/dev/null | tr '\n' ' ')"
    printf '  %-9s %s\n' "rollback" "${BACKUP#"$HOME"/}/rollback.sh"
    printf '\n  Log out and pick the i3 session (or, inside i3: riso-ctl restart).\n'
    printf '  %sSUPER+K%s keys   %sSUPER+ALT+SPACE%s menu   %sSUPER+SHIFT+CTRL+SPACE%s theme\n\n' \
        "$C_CYAN" "$C_RESET" "$C_CYAN" "$C_RESET" "$C_CYAN" "$C_RESET"
}

main "$@"
