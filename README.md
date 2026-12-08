# Risograph Cyber

A small, opinionated i3 desktop for cybersecurity work, Omarchy-style: curated
tooling, keyboard first, one command to install. The look is the printed
field-comic of the writeups site: ink on newsprint, 2px rules, hard zero-blur
shadows, stamps, halftone dots and speech balloons. Seven themes and a
wallpaper picker.

Built for a VM: one process draws the whole shell, nothing polls, and an idle
desktop wakes the CPU once a minute.

## What 2.0 changed

| | 1.x | 2.0 |
| --- | --- | --- |
| shell processes | bar, notifier, autotile watcher, display watcher, welcome | `riso-ink` (one) under `riso-session` |
| memory (PSS) | ~77 MB (36 + 31 + 9 + watcher) | ~24 MB, plus 0.6 MB supervisor |
| idle wakeups | ~190 a minute, plus `xrandr`/`sleep` forks | 1 a minute (the clock) |
| toolkit | GTK3 windows | bare GDK windows (no GTK widgets loaded) |

Measured in an isolated Xvfb + i3 session, idle, after a run of notices. picom
runs in both, at about 4 MB.

Fixed along the way: balloons were managed windows that i3 focused and framed;
the display watcher kept looping after X had gone; buffered i3 events waited
for the next unrelated event; the focused title was drawn twice; notices
ignored markup, actions and `expire 0`; the welcome notice was lost at login;
picom 13 crashed on the zero-radius shadow, and its exclusion rules never
matched; secondary text on dark themes read at 2.6:1; the prompt read `$?`
after other prompt hooks had changed it.

## Stack

| | |
| --- | --- |
| `riso-ink` | the shell: bar, notices, dynamic tiling, clipboard history, display watch, compositor supervision |
| `riso-session` | login setup (cursor, blanking, wallpaper, VM guest agents), then runs and restarts `riso-ink` |
| `riso-ctl` | talks to the shell over D-Bus; edits settings |
| rofi | menus and pickers |
| picom | hard offset shadows; started and supervised by the shell |
| kitty · tmux · neovim | terminal stack, themed with the rest |
| i3lock (or i3lock-color) | lock screen |

The drawing vocabulary (rules, stamps, raised cards, halftone, balloons, lucide
icons, eased motion) is `lib/riso_ink.py`. The i3 IPC client is
`lib/riso_i3.py`: the protocol is spoken directly, no `i3ipc` dependency.

## Install / Rollback

```sh
./install.sh                 # install, validate, write a rollback script
./install.sh --yes           # also install missing apt packages without asking
./install.sh --no-packages   # never touch apt
```

```sh
~/.local/share/risograph/backups/<timestamp>/rollback.sh
```

A reinstall keeps your theme, wallpaper and settings. Run inside a 1.x
session, it stops the old helpers and starts the new shell in their place.

## Themes

A theme is a directory under `~/.config/risograph/themes/<name>/` with eight
tokens, a variant and a wallpaper:

```sh
NAME="Blueprint"
VARIANT=light
WALLPAPER=grid
PAPER="#E7EEF3"; CARD="#F5F9FB"; INK="#0E2230"; MUTED="#4A6272"
RED="#D4483A"; CYAN="#1E7FA8"; YELLOW="#E0B23C"; VIOLET="#5566D0"
```

`riso-theme` derives every role from them in one `awk` pass, the way the site
does: dark sheets get a raised card, a muted line for rules and shadows, and
secondary text that still reads; light sheets use ink for rules and shadows;
red, yellow and cyan plates carry ink text; terminal colours print darker on
paper so they stay legible. Templates use `@ROLE@` placeholders and render
atomically: if one has an unknown placeholder, nothing is replaced.

| Theme | Variant | Wallpaper |
| --- | --- | --- |
| `riso-dark` (default) | dark | halftone |
| `riso-light` | light | halftone |
| `blueprint` | light | grid |
| `phosphor` | dark | scanlines |
| `amber` | dark | bars |
| `mono` | light | registration |
| `carbon` | dark | dots |

```sh
riso-theme blueprint        # palette + that theme's wallpaper, live
riso-theme                  # re-apply the current theme
riso-themes                 # list themes
riso-mode                   # riso-dark <-> riso-light
```

Applying a theme re-renders i3, kitty, rofi, picom, GTK 3/4, tmux and Neovim,
reloads what is running (i3, kitty, picom, tmux), and renders the lock sheet in
the background. The shell is not restarted: it watches the role snapshot and
repaints.

`SUPER+SHIFT+CTRL+SPACE` opens a contact sheet of swatches: each theme drawn
as a miniature desktop in its own inks.

## Wallpapers

Compositions are SVGs in `~/.config/risograph/themes/_wallpapers/`, recoloured
to the theme and rendered once per theme and screen size (cached in
`~/.cache/risograph/wallpaper/`), so a login costs one `feh` call. Your own
PNG/JPG/WEBP images go in `~/.local/share/risograph/wallpapers/`, which
install and rollback never touch.

```sh
riso-wallpaper-set dots                 # composition, recoloured to the theme
riso-wallpaper-set my-photo.jpg         # personal image
riso-wallpaper-set /full/path/pic.png   # copied to the personal folder first
```

Switching themes brings that theme's sheet; re-applying the same theme keeps
your pick (`RISO_FORCE_WALLPAPER=1 riso-theme` resets it).
`SUPER+CTRL+SPACE` opens the picker.

## Keybindings (`SUPER + K` shows them)

The layout follows Omarchy, so the muscle memory carries across.

| | |
| --- | --- |
| `SUPER Return` / `SUPER Alt Return` | terminal / terminal in tmux |
| ``SUPER ` `` / ``SUPER Shift ` `` | scratch terminal (show, hide) / send window to scratchpad |
| `SUPER Space` | application launcher |
| `SUPER Alt Space` | main menu |
| `SUPER Escape` | system menu |
| `SUPER K` | key sheet |
| `SUPER Tab` | window switcher |
| `SUPER B` / `F` / `N` / `T` | browser · files · editor · activity (whatever is installed) |
| `SUPER V` / `SUPER Ctrl V` | clipboard history / current clipboard and primary |
| `SUPER Alt T` | set or clear the target |
| `SUPER Ctrl O` | toggles: quiet mode, tiling, idle lock, compositor, motion, history |
| `SUPER Ctrl Space` / `SUPER Shift Ctrl Space` | wallpaper / theme picker |
| `SUPER Ctrl C` | capture menu |
| `SUPER Ctrl L` | lock |
| `SUPER Shift Space` | show / hide the bar |
| `SUPER Ctrl I` | idle locking on / off |
| `SUPER ,` / `SUPER Shift ,` | close newest notice / every notice |
| `SUPER Ctrl ,` | do not disturb |
| `SUPER Alt ,` / `SUPER Shift Alt ,` | open newest notice / bring back the last one |
| `SUPER Ctrl Alt ,` | notice history |
| `SUPER Shift A` | dynamic tiling on / off |
| `SUPER U` | jump to the urgent window |
| `Print` / `Shift` / `Ctrl` | capture region · window · display |
| `SUPER W` | close window |
| `SUPER arrows`, `H` `L` / `+Shift` | focus · move |
| `SUPER 1..5` / `+Shift` | workspace · move window there |
| `SUPER Ctrl Left/Right`, `SUPER scroll` | previous / next workspace |
| `SUPER Ctrl Tab` | last workspace |
| `Alt Tab` | cycle windows |
| `SUPER J` · `E` · `S` · `A` | split direction · tabbed/split · stacking · focus parent |
| `SUPER drag` | move a floating window (right button: resize) |
| `SUPER Shift V` · `Shift F11` | floating · full screen |
| `SUPER -` / `SUPER =` | resize width (`+Shift`: height) |
| `SUPER R` | resize mode |

`riso-launch` picks the program for a role (`firefox-esr` or `firefox`,
`thunar` or `caja`, ...), so the same bindings work across Kali, Parrot and
Debian.

## Settings and `riso-ctl`

```sh
riso-ctl status                 # what the shell is doing
riso-ctl settings               # every setting
riso-ctl set DND toggle         # MOTION AUTOTILE COMPOSITOR DND CLIPBOARD IDLE_LOCK: on|off|toggle
riso-ctl set MASTHEAD "HTB LAB" # the wordmark beside the logo
riso-ctl set CLOCK 12h          # 24h | 12h
riso-ctl set SCALE 1.25         # auto | factor, for HiDPI guests
riso-ctl notice "Title" "body" low
riso-ctl restart                # restart the shell (supervised)
```

Settings live in `~/.config/risograph/settings` and apply live.

## Target, VPN and prompt

```sh
riso-target 10.10.11.42 box     # shown on the bar; click the stamp to copy it
riso-target hosts               # 10.10.11.42  box.htb  (for /etc/hosts)
riso-target clear
```

The bar shows the VPN address (any `tun`, `tap`, `wg` or `ppp` interface,
followed through netlink, no polling) or the LAN one; clicking copies it.

The prompt (bash and zsh) shows user, host, path, git branch, VPN address and
target, and exports `$LHOST` (your VPN address), `$RHOST` and `$TARGET` while
they are known:

```
alex@box ~/w/box :main 10.10.14.2 > 10.10.11.42 (box) ok »
```

It forks nothing per prompt: the branch comes from walking up to `.git/HEAD`,
the addresses from small files the shell and `riso-target` keep current. It
prints in the terminal's ANSI inks, so it follows theme switches by itself,
and a branch named `$(...)` stays text.

## Notifications

The shell owns `org.freedesktop.Notifications` and draws each notice as a
speech balloon under the bar: a card with a 6px urgency strip, a hard shadow
and one outline shared by body and tail. Critical notices get a starburst.

- body markup (`<b>`, `<i>`, `<u>`, links), action buttons, `value` progress
  bars, replacement by id and by stack tag (`x-dunst-stack-tag`), `expire 0`
- 4 s low, 6 s normal, critical stays; hovering a balloon stops its clock
- do not disturb files normal notices straight into history; critical ones
  still show
- held while the screen is locked (balloons would draw above the lock) and
  released on unlock
- history of 40, with restore; up to five balloons, the rest queue
- balloons are override-redirect: never focused, framed or tiled by i3
- if a notice arrives before i3 has started the shell, D-Bus starts it

## Dynamic tiling

Plain i3 keeps one split direction per container, so new windows end up as
slivers. The shell sets the split to follow the longer edge of the focused
window, as Hyprland's dwindle does, driven by i3 events inside the same
process: no watcher, no fork per focus change. Floating, full-screen, tabbed
and stacked containers are left alone. `SUPER+SHIFT+A` toggles it.

## Bar

A 40px dock strip per monitor, reserving its space with
`_NET_WM_STRUT_PARTIAL`:

    [skull] IFTX  01 TERM  02 WEB ...      <focused window>      TGT  VPN  CLOCK

The logo tile and stamps follow the site's physics: hover lifts a stamp by
half its shadow and deepens the shadow, pressing sinks it flat, 150ms on the
site's ease-out. `riso-ctl set MOTION off` stills all of it. Click a workspace
to switch, scroll anywhere on the bar to move between workspaces.

Workspace and window changes arrive as i3 events; every buffered event is
handled per wakeup. Terminal titles that are only passing through (a quick
`ls`) must last 700ms before they are drawn; a `cd` or a switch to another
window shows at once.

## Compositor

picom draws the hard offset shadow behind every window. picom 13 crashes
drawing a zero-radius shadow, which is exactly this look: the shell notices a
crash soon after start, remembers it for that picom build, and restarts it with
a 1px radius, which looks the same. If it keeps crashing, the session runs
uncomposited and the balloons switch to shaped windows. picom dies with the
shell, so a restarted shell never finds an unsupervised one.

## Display

The shell follows RandR by itself: bars are rebuilt for the new monitor layout
and the wallpaper is re-rendered at the new size.

```sh
riso-display              # show the current mode
riso-display 1920x1080    # set a mode, creating it with cvt if the driver lacks it
riso-display auto
```

## Fonts

Space Grotesk (display), Inter (body) and JetBrains Mono (stamps, terminal),
as on the site. Space Grotesk is not packaged, so its latin subsets ship in
`fonts/` (OFL, see `fonts/OFL.txt`) with a fontconfig alias; a full Space
Grotesk installed on the system takes precedence.

## Validation

`install.sh` ends with a per-component report:

```
> Validating
  + scripts          ok
  + prompt           ok
  + i3               ok
  + rofi themes      ok
  + picom            ok
  + shell modules    ok
  + bar frame        ok
  + fonts            ok
  + tmux             ok
  + neovim           ok
  + i3 ipc           ok
  + previews         ok
  + themes           ok
```

Syntax for every tool, `i3 -C`, the rofi themes, picom, tmux (`source-file`)
and Neovim (any startup message fails it); that the shell's modules import and
its D-Bus interface XML parses (a malformed one would only fail when a notice
arrived); that the bar renders a frame (`riso-ink --once`, no display needed);
that Space Grotesk resolves; that workspaces can be read over the i3 socket;
that previews render; and that every theme defines its tokens, a variant and an
existing wallpaper. Checks that need a display are skipped, not failed,
without one.

## Layout

```
install.sh
lib/riso_ink.py                    # drawing vocabulary
lib/riso_i3.py                     # i3 IPC client
lib/riso_shell.py                  # the shell
fonts/                             # Space Grotesk subsets, licence, fontconfig alias
templates/                         # @ROLE@ app configs
themes/<name>/theme.conf           # 8 tokens + variant + wallpaper
themes/_wallpapers/*.svg           # sheet compositions
themes/_preview.svg                # theme swatch for the picker
config/i3/{keybindings,workspaces,autostart}
config/risograph/prompt.sh
scripts/riso-lib                   # shared shell helpers, sourced by every tool
scripts/riso-*                     # installed to ~/.local/bin
```

## Notes

- No desktop environment, no indexers, no polling daemons.
- No credentials, keys or secrets; nothing is downloaded at runtime.
- `~/.config/{bin,bspwm,picom,polybar,rofi,Wallpaper}` were root-owned before
  this project and are not used (rofi and picom configs live under
  `~/.config/risograph/`). Reclaim them with:
  ```sh
  sudo chown -R htb:htb ~/.config/bin ~/.config/bspwm ~/.config/picom ~/.config/polybar ~/.config/rofi ~/.config/Wallpaper
  ```
