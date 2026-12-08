"""riso-ink — the Risograph shell, in one process.

Everything that used to be four daemons and a polling loop lives here:

    bar            one dock per monitor: workspaces, focused title, network,
                   target, do-not-disturb, clock
    notices        org.freedesktop.Notifications, drawn as speech balloons
    autotile       dwindle-style split directions for i3
    display        bars and wallpaper follow RandR changes
    clipboard      in-memory history of copied text
    compositor     runs picom and recovers when it crashes

It is built on GDK and Cairo without GTK: the shell needs two kinds of window
and a dozen events, not a widget toolkit, and skipping GTK's theme machinery
saves memory and startup time on a small VM.

Nothing polls. i3 pushes workspace and window events over its socket, the
kernel pushes address changes over netlink, inotify reports theme, settings and
target changes, RandR reports display changes, and D-Bus delivers notices and
commands. The only timer at rest is the clock, which wakes once a minute, on
the minute.
"""

import collections
import fcntl
import math
import os
import re
import signal
import socket
import struct
import sys
import time

os.environ.setdefault("GIO_USE_VFS", "local")      # no gvfsd round trips
os.environ["NO_AT_BRIDGE"] = "1"                   # no accessibility bus
os.environ.setdefault("GDK_BACKEND", "x11")

import gi  # noqa: E402

gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, Gio, GLib, Pango  # noqa: E402

import cairo  # noqa: E402

import riso_i3  # noqa: E402
import riso_ink as ink  # noqa: E402

VERSION = "2.0"

# ---- paths -----------------------------------------------------------------

HOME = os.path.expanduser("~")
CONF_HOME = os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config")
STATE_HOME = os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state")
CONF = os.path.join(CONF_HOME, "risograph")
STATE = os.path.join(STATE_HOME, "risograph")
I3CONF = os.path.join(CONF_HOME, "i3")
RUN = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp",
                   "risograph" if os.environ.get("XDG_RUNTIME_DIR")
                   else "risograph-%d" % os.getuid())
BIN = os.path.join(HOME, ".local", "bin")

SETTINGS_DEFAULTS = {
    "MOTION": "on",        # animations; off draws every state instantly
    "AUTOTILE": "on",      # dwindle split directions
    "COMPOSITOR": "on",    # run picom (hard ink shadows)
    "DND": "off",          # hold non-critical notices
    "CLIPBOARD": "on",     # in-memory clipboard history
    "MASTHEAD": "IFTX",    # the wordmark beside the skull tile
    "CLOCK": "24h",        # 24h | 12h
    "SCALE": "auto",       # auto (from Xft.dpi) or a factor such as 1.25
}

DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
          "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

TUNNEL_PREFIXES = ("tun", "tap", "wg", "ppp")

TERMINAL_CLASSES = {
    "kitty", "foot", "footclient", "alacritty", "xterm", "urxvt", "st",
    "wezterm", "gnome-terminal", "gnome-terminal-server", "konsole",
    "xfce4-terminal", "mate-terminal", "terminator", "tilix",
    "qterminal", "x-terminal-emulator",
}
TITLE_SETTLE_MS = 700


def log(*parts):
    sys.stderr.write("riso-ink: %s\n" % " ".join(str(p) for p in parts))


def read_kv(path):
    """Parse a KEY=value file the shell tools also source."""
    out = {}
    try:
        with open(path, "r") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                v = v.split(" #", 1)[0].strip().strip('"').strip("'")
                if re.match(r"^[A-Z][A-Z0-9_]*$", k):
                    out[k] = v
    except OSError:
        pass
    return out


def write_atomic(path, text):
    """Replace a file in one rename, so readers never see half of it."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        with open(tmp, "w") as fh:
            fh.write(text)
        os.rename(tmp, path)
    except OSError as exc:
        log("cannot write", path, exc)
        try:
            os.unlink(tmp)
        except OSError:
            pass


def which(name):
    for d in os.environ.get("PATH", "").split(os.pathsep) + [BIN]:
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return None


def spawn(argv, stdin_text=None, on_done=None, silent=True):
    """Start a process without blocking the loop. on_done(ok, stdout)."""
    if not argv or not which(argv[0]) and not os.path.isabs(argv[0]):
        if on_done:
            on_done(False, "")
        return None
    flags = Gio.SubprocessFlags.NONE
    if stdin_text is not None:
        flags |= Gio.SubprocessFlags.STDIN_PIPE
    if on_done:
        flags |= Gio.SubprocessFlags.STDOUT_PIPE
    elif silent:
        flags |= Gio.SubprocessFlags.STDOUT_SILENCE
    if silent:
        flags |= Gio.SubprocessFlags.STDERR_SILENCE
    try:
        proc = Gio.Subprocess.new(argv, flags)
    except GLib.Error as exc:
        log("spawn failed:", argv[0], exc.message)
        if on_done:
            on_done(False, "")
        return None
    if on_done or stdin_text is not None:
        def done(p, res, _data=None):
            out = ""
            try:
                _ok, out, _err = p.communicate_utf8_finish(res)
            except GLib.Error:
                pass
            if on_done:
                on_done(p.get_successful(), out or "")
        proc.communicate_utf8_async(stdin_text, None, done, None)
    return proc


# ---- animation -------------------------------------------------------------

class Animator(object):
    """One 60 Hz ticker for the whole shell, running only while needed."""

    def __init__(self):
        self.items = set()
        self.source = None

    def add(self, item):
        self.items.add(item)
        if self.source is None:
            self.source = GLib.timeout_add(16, self._tick)

    def _tick(self):
        now = time.monotonic()
        for item in list(self.items):
            try:
                alive = item.tick(now)
            except Exception as exc:   # never let a frame kill the shell
                log("animation:", exc)
                alive = False
            if not alive:
                self.items.discard(item)
        if not self.items:
            self.source = None
            return False
        return True


class Tween(object):
    """A value easing toward a target over a duration."""

    __slots__ = ("value", "start", "target", "t0", "ms", "curve")

    def __init__(self, value=0.0, ms=ink.HOVER_MS, curve=ink.EASE_OUT):
        self.value = self.start = self.target = value
        self.t0 = 0.0
        self.ms = ms
        self.curve = curve

    def to(self, target, now, motion=True):
        if target == self.target:
            return False
        self.start, self.target, self.t0 = self.value, target, now
        if not motion:
            self.value = target
            return False
        return True

    def step(self, now):
        if self.value == self.target:
            return False
        k = (now - self.t0) * 1000.0 / self.ms
        if k >= 1.0:
            self.value = self.target
            return False
        self.value = self.start + (self.target - self.start) * ink.ease(k, self.curve)
        return True


# ---- windows ---------------------------------------------------------------

EVENTS = (Gdk.EventMask.EXPOSURE_MASK | Gdk.EventMask.POINTER_MOTION_MASK
          | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
          | Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK
          | Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.STRUCTURE_MASK)


class Win(object):
    """A bare GDK window whose owner paints it with Cairo.

    Windows are pooled, never destroyed. gdk_window_destroy() releases a
    reference of its own while PyGObject still owns the one Gdk.Window.new()
    returned, so a destroyed window is freed under its Python wrapper and the
    next X event for it crashes the process (reproduced: SIGSEGV within a
    second of destroying a few). A hidden window costs an X id, no pixels.
    """

    @classmethod
    def obtain(cls, app, owner, kind, x, y, w, h, title, rgba=False):
        rgba = bool(rgba and app.screen.get_rgba_visual() is not None)
        pool = app.win_pool.get((kind, rgba))
        if not pool:
            return cls(app, owner, kind, x, y, w, h, title, rgba)
        self = pool.pop()
        self.owner = owner
        self.gdk.set_title(title)
        self.w, self.h = w, h
        self.gdk.move_resize(x, y, w, h)
        app.windows[self.gdk] = self
        return self

    def __init__(self, app, owner, kind, x, y, w, h, title, rgba=False):
        self.app = app
        self.owner = owner
        self.kind = kind
        self.w, self.h = w, h
        attrs = Gdk.WindowAttr()
        attrs.window_type = (Gdk.WindowType.TOPLEVEL if kind == "dock"
                             else Gdk.WindowType.TEMP)
        attrs.wclass = Gdk.WindowWindowClass.INPUT_OUTPUT
        attrs.x, attrs.y, attrs.width, attrs.height = x, y, w, h
        attrs.event_mask = EVENTS
        attrs.title = title
        attrs.wmclass_name = "riso-ink"
        attrs.wmclass_class = "riso-ink"
        mask = (Gdk.WindowAttributesType.X | Gdk.WindowAttributesType.Y
                | Gdk.WindowAttributesType.TITLE
                | Gdk.WindowAttributesType.WMCLASS)
        self.rgba = False
        visual = app.screen.get_rgba_visual() if rgba else None
        if visual is not None:
            attrs.visual = visual
            mask |= Gdk.WindowAttributesType.VISUAL
            self.rgba = True
        self.gdk = Gdk.Window.new(None, attrs, mask)
        if kind == "dock":
            self.gdk.set_type_hint(Gdk.WindowTypeHint.DOCK)
            self.gdk.set_decorations(Gdk.WMDecoration(0))
            self.gdk.set_skip_taskbar_hint(True)
            self.gdk.set_skip_pager_hint(True)
            self.gdk.set_accept_focus(False)
            self.gdk.stick()
        else:
            self.gdk.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        app.windows[self.gdk] = self
        self.cursor = None

    def xid(self):
        return self.gdk.get_xid()

    def show(self):
        self.gdk.show()

    def hide(self):
        self.gdk.hide()

    def release(self):
        """Hide the window and keep it for the next owner (see the class)."""
        self.app.windows.pop(self.gdk, None)
        self.gdk.hide()
        # Shapes stay: pools are split by visual, and a balloon sets both
        # shapes again whenever it takes a window.
        if self.cursor is not None:
            self.gdk.set_cursor(None)
            self.cursor = None
        self.owner = None
        self.app.win_pool.setdefault((self.kind, self.rgba), []).append(self)

    def move(self, x, y):
        self.gdk.move(x, y)

    def resize(self, w, h):
        if (w, h) != (self.w, self.h):
            self.w, self.h = w, h
            self.gdk.resize(w, h)

    def invalidate(self, x=0, y=0, w=None, h=None):
        r = Gdk.Rectangle()
        r.x, r.y = int(x), int(y)
        r.width = int(self.w if w is None else w)
        r.height = int(self.h if h is None else h)
        self.gdk.invalidate_rect(r, False)

    def set_cursor(self, name):
        if name != self.cursor:
            self.cursor = name
            self.gdk.set_cursor(Gdk.Cursor.new_from_name(self.app.display, name))

    def expose(self, ev):
        try:
            region = ev.expose.region
        except AttributeError:
            region = None
        if region is None:
            region = cairo.Region(cairo.RectangleInt(0, 0, self.w, self.h))
        frame = self.gdk.begin_draw_frame(region)
        try:
            self.owner.draw(frame.get_cairo_context())
        except Exception as exc:
            log("draw:", exc)
        finally:
            self.gdk.end_draw_frame(frame)


# ---- the bar ---------------------------------------------------------------

BAR_H = 40          # including the 3px rule along the bottom
STAMP_H = 22


class Seg(object):
    """A hit-testable bar element with its own hover/press physics."""

    __slots__ = ("key", "x", "y", "w", "h", "action", "hover", "press",
                 "elev", "fill", "line", "fg", "text", "icon", "kind")

    def __init__(self, key):
        self.key = key
        self.x = self.y = self.w = self.h = 0
        self.action = None
        self.hover = Tween()
        self.press = Tween(ms=90)
        self.elev = 0
        self.fill = self.line = self.fg = None
        self.text = ""
        self.icon = None
        self.kind = "stamp"

    def contains(self, x, y):
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h

    def damage(self):
        m = ink.px(6)
        return (self.x - m, 0, self.w + 2 * m + ink.px(ink.ELEV), None)


class Bar(object):
    def __init__(self, app, geom):
        self.app = app
        self.geom = geom
        self.h = ink.px(BAR_H)
        self.win = Win.obtain(app, self, "dock", geom.x, geom.y, geom.width, self.h,
                       "riso-ink-bar")
        self.segs = collections.OrderedDict()
        self.hot = None
        self.title_box = (0, 0, 0)
        self.layout()
        self.win.show()
        self.reserve()

    def destroy(self):
        self.win.release()

    def reserve(self):
        """_NET_WM_STRUT(_PARTIAL) via xprop: one fork per bar, at creation.

        PyGObject cannot pack 32-bit CARDINAL arrays for gdk_property_change
        reliably, and i3 needs no strut anyway (it places docks itself); this
        keeps the strip reserved under other window managers.
        """
        g = self.geom
        top = g.y + self.h
        strut = [0, 0, top, 0, 0, 0, 0, 0, g.x, g.x + g.width - 1, 0, 0]
        xid = str(self.win.xid())
        spawn(["xprop", "-id", xid, "-f", "_NET_WM_STRUT_PARTIAL", "32c",
               "-set", "_NET_WM_STRUT_PARTIAL", ",".join(map(str, strut))])
        spawn(["xprop", "-id", xid, "-f", "_NET_WM_STRUT", "32c",
               "-set", "_NET_WM_STRUT", ",".join(map(str, strut[:4]))])

    # -- layout --

    def seg(self, key):
        s = self.segs.get(key)
        if s is None:
            s = self.segs[key] = Seg(key)
        return s

    def stamp_size(self, text, icon=None, size=11):
        lay = ink.layout(text, ink.MONO_FACE, size, 700, tracking=0.6)
        tw, _ = ink.size_of(lay)
        w = tw + 2 * ink.px(8) + 2 * ink.px(ink.BORDER)
        if icon:
            w += ink.px(13) + ink.px(5)
        return w, lay

    def layout(self):
        """Place every element. Runs on state changes, never per frame."""
        app = self.app
        t = app.theme
        W, H = self.geom.width, self.h
        content = H - ink.px(ink.BORDER_LG)
        sh = ink.px(STAMP_H)
        y = (content - sh - ink.px(ink.ELEV_SM)) // 2
        live = set()

        def place(key, x, w, kind, action=None, elev=ink.ELEV_SM, **kw):
            s = self.seg(key)
            s.x, s.y, s.w, s.h = x, y, w, sh
            s.kind, s.action, s.elev = kind, action, ink.px(elev) if elev else 0
            s.fill = kw.get("fill")
            s.line = kw.get("line", "LINE")
            s.fg = kw.get("fg", "FG")
            s.text = kw.get("text", "")
            s.icon = kw.get("icon")
            live.add(key)
            return s

        # left: skull tile and wordmark (opens the menu)
        x = ink.px(ink.GUTTER)
        tile = ink.px(26)
        mast = (app.settings.get("MASTHEAD") or "").strip()[:16]
        mw = 0
        if mast:
            mw = ink.size_of(ink.layout(mast, ink.DISPLAY_FACE, 17, 700,
                                        tracking=-0.3))[0] + ink.px(10)
        s = place("logo", x, tile + mw, "logo", app.menu_main, elev=ink.ELEV_SM,
                  fill="ALERT", fg="ON_ALERT", text=mast, icon="skull")
        s.y = (content - tile - ink.px(ink.ELEV_SM)) // 2
        s.h = tile
        x += tile + mw + ink.px(18)

        # left: workspaces, configured ones always, extra live ones too
        gap = ink.px(4)
        for num, label, state in app.workspace_slots():
            text = ("%02d %s" % (num, label)).strip() if label else "%02d" % num
            w, _lay = self.stamp_size(text)
            kind = "ws-" + state
            fill, line, fg, elev = None, "LINE", "FG", 0
            if state == "focused":
                fill, fg, elev = "HILITE", "ON_HILITE", ink.ELEV_SM
            elif state == "urgent":
                fill, fg, elev = "ALERT", "ON_ALERT", ink.ELEV_SM
            elif state == "empty":
                fg = "FG_DIM"
            place("ws:%d" % num, x, w, kind, app.workspace_switcher(num),
                  elev=elev, fill=fill, line=line, fg=fg, text=text)
            x += w + gap + (ink.px(ink.ELEV_SM) if elev else 0)
        left_end = x

        # right: clock, network, target, quiet mode
        rx = W - ink.px(ink.GUTTER)
        gap = ink.px(8)

        def right(key, text, icon, kind, action, **kw):
            nonlocal rx
            w, _lay = self.stamp_size(text, icon)
            rx -= w + ink.px(ink.ELEV_SM)
            place(key, rx, w, kind, action, text=text, icon=icon, **kw)
            rx -= gap

        right("clock", app.clock_text, None, "stamp", None,
              fill="FG", fg="SURFACE")
        net = app.net
        if net.vpn_ip:
            right("net", "VPN %s" % net.vpn_ip, "lock", "button",
                  lambda: app.copy(net.vpn_ip, "LHOST"),
                  fill="ACCENT", fg="ON_ACCENT")
        elif net.lan_ip:
            right("net", "LAN %s" % net.lan_ip, "network", "button",
                  lambda: app.copy(net.lan_ip, "LAN"),
                  fill="SURFACE", fg="FG")
        else:
            right("net", "OFFLINE", "network", "stamp", None,
                  fill="SURFACE", fg="FG_DIM")
        if app.target_ip:
            label = "TGT %s" % app.target_ip
            if app.target_name:
                label = "TGT %s %s" % (app.target_name.upper()[:14], app.target_ip)
            ip = app.target_ip
            right("target", label, "crosshair", "button",
                  lambda: app.copy(ip, "RHOST"), fill="ALERT", fg="ON_ALERT")
        quiet = app.notices.quiet_label()
        if quiet:
            right("quiet", quiet, "pause" if app.notices.paused else "bell-off",
                  "button", app.toggle_dnd, fill=None, fg="FG", elev=0)

        for key in [k for k in self.segs if k not in live]:
            del self.segs[key]
        if self.hot not in self.segs:
            self.hot = None

        # centre: the focused window, in whatever room is left
        lo, hi = left_end + ink.px(12), rx - ink.px(12)
        self.title_box = (lo, max(0, hi - lo), content)

    # -- painting --

    def draw(self, c):
        app = self.app
        t = app.theme
        W, H = self.geom.width, self.h
        rule = ink.px(ink.BORDER_LG)

        ink.source(c, t, "SURFACE")
        c.paint()
        ink.source(c, t, "LINE")
        c.rectangle(0, H - rule, W, rule)
        c.fill()

        for s in self.segs.values():
            if s.kind == "logo":
                self.draw_logo(c, s)
            else:
                self.draw_stamp(c, s)

        lo, room, content = self.title_box
        if room > ink.px(60):
            text = app.title or "— empty panel —"
            lay = ink.layout(text, ink.MONO_FACE, 11, 400, width=room)
            tw, th = ink.size_of(lay)
            role = "FG" if app.title else "FG_DIM"
            ink.show(c, lay, lo + (room - tw) // 2, (content - th) // 2, t.rgb(role))

    def draw_logo(self, c, s):
        t = self.app.theme
        tile = s.h
        hov = s.hover.value
        off, shadow = ink.physics(s.elev, hov, s.press.value)
        cx, cy = s.x + tile / 2.0, s.y + tile / 2.0 + off
        c.save()
        c.translate(cx, cy)
        c.rotate(math.radians(-3.0 + 6.0 * hov))
        c.translate(-tile / 2.0, -tile / 2.0)
        ink.raised(c, t, 0, 0, tile, tile, "ALERT", elev=shadow,
                   radius=ink.R_TILE)
        isz = ink.px(16)
        ink.icon(c, "skull", (tile - isz) / 2.0, (tile - isz) / 2.0, isz,
                 t.rgb("ON_ALERT"))
        c.restore()
        if s.text:
            lay = ink.layout(s.text, ink.DISPLAY_FACE, 17, 700, tracking=-0.3)
            top, height = ink.ink_box(lay)
            ty = s.y + (tile - height) / 2.0 - top
            ink.show(c, lay, s.x + tile + ink.px(9), round(ty), t.rgb("FG"))

    def draw_stamp(self, c, s):
        t = self.app.theme
        hov, prs = s.hover.value, s.press.value
        interactive = s.action is not None
        off = 0.0
        shadow = s.elev
        fill = s.fill
        line_on = True
        if s.kind in ("ws-live", "ws-empty"):
            # idle tabs are flat; hover only tints them (site navbar)
            line_on = False
            if hov > 0.01 or prs > 0.01:
                fill = "SURFACE_ALT"
        elif s.kind == "ws-visible":
            fill = None
        if interactive and s.elev:
            off, shadow = ink.physics(s.elev, hov, prs)
        x, y = s.x + off, s.y + off
        if line_on:
            ink.raised(c, t, x, y, s.w, s.h, fill, elev=shadow, radius=ink.R_STAMP)
        elif fill:
            ink.rrect(c, x, y, s.w, s.h, ink.px(ink.R_STAMP))
            ink.source(c, t, fill)
            c.fill()
        lay = ink.layout(s.text, ink.MONO_FACE, 11, 700, tracking=0.6)
        top, height = ink.ink_box(ink.layout("0A", ink.MONO_FACE, 11, 700))
        tx = x + ink.px(ink.BORDER) + ink.px(8)
        if s.icon:
            isz = ink.px(13)
            ink.icon(c, s.icon, tx, y + (s.h - isz) / 2.0, isz, t.rgb(s.fg))
            tx += isz + ink.px(5)
        ty = y + (s.h - height) / 2.0 - top
        ink.show(c, lay, round(tx), round(ty), t.rgb(s.fg))

    # -- pointer --

    def hit(self, x, y):
        for s in self.segs.values():
            if s.action is not None and s.contains(x, y):
                return s
        return None

    def animate_seg(self, s):
        self.app.animator.add(_SegAnim(self, s))

    def motion(self, x, y):
        s = self.hit(x, y)
        key = s.key if s else None
        if key == self.hot:
            return
        now = time.monotonic()
        motion = self.app.motion
        old = self.segs.get(self.hot) if self.hot else None
        self.hot = key
        for seg, target in ((old, 0.0), (s, 1.0)):
            if seg is None:
                continue
            seg.press.to(0.0, now, motion)
            if seg.hover.to(target, now, motion):
                self.animate_seg(seg)
            else:
                self.win.invalidate(*seg.damage())
        self.win.set_cursor("pointer" if s else "default")

    def leave(self):
        self.motion(-1, -1)

    def press(self, x, y, button):
        s = self.hit(x, y)
        if s is not None and button == 1:
            if s.press.to(1.0, time.monotonic(), self.app.motion):
                self.animate_seg(s)
            else:
                self.win.invalidate(*s.damage())

    def release(self, x, y, button):
        s = self.hit(x, y)
        now = time.monotonic()
        for seg in self.segs.values():
            if seg.press.target:
                if seg.press.to(0.0, now, self.app.motion):
                    self.animate_seg(seg)
                else:
                    self.win.invalidate(*seg.damage())
        if s is not None and button == 1 and s.action:
            try:
                s.action()
            except Exception as exc:
                log("action:", exc)

    def scroll(self, direction):
        if direction == Gdk.ScrollDirection.UP:
            self.app.i3.command("workspace prev_on_output")
        elif direction == Gdk.ScrollDirection.DOWN:
            self.app.i3.command("workspace next_on_output")

    def refresh(self, title_only=False):
        if title_only:
            lo, room, _ = self.title_box
            self.win.invalidate(lo - 2, 0, room + 4, None)
            return
        self.layout()
        self.win.invalidate()


class _SegAnim(object):
    __slots__ = ("bar", "seg")

    def __init__(self, bar, seg):
        self.bar, self.seg = bar, seg

    def __hash__(self):
        return hash((id(self.bar), self.seg.key))

    def __eq__(self, other):
        return self.bar is other.bar and self.seg.key == other.seg.key

    def tick(self, now):
        a = self.seg.hover.step(now)
        b = self.seg.press.step(now)
        self.bar.win.invalidate(*self.seg.damage())
        return a or b


# ---- notices ---------------------------------------------------------------

NOTIFY_IFACE = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"
NOTIFY_XML = """
<node>
  <interface name='org.freedesktop.Notifications'>
    <method name='Notify'>
      <arg type='s' name='app_name' direction='in'/>
      <arg type='u' name='replaces_id' direction='in'/>
      <arg type='s' name='app_icon' direction='in'/>
      <arg type='s' name='summary' direction='in'/>
      <arg type='s' name='body' direction='in'/>
      <arg type='as' name='actions' direction='in'/>
      <arg type='a{sv}' name='hints' direction='in'/>
      <arg type='i' name='expire_timeout' direction='in'/>
      <arg type='u' name='id' direction='out'/>
    </method>
    <method name='CloseNotification'>
      <arg type='u' name='id' direction='in'/>
    </method>
    <method name='GetCapabilities'>
      <arg type='as' name='capabilities' direction='out'/>
    </method>
    <method name='GetServerInformation'>
      <arg type='s' name='name' direction='out'/>
      <arg type='s' name='vendor' direction='out'/>
      <arg type='s' name='version' direction='out'/>
      <arg type='s' name='spec_version' direction='out'/>
    </method>
    <signal name='NotificationClosed'>
      <arg type='u' name='id'/>
      <arg type='u' name='reason'/>
    </signal>
    <signal name='ActionInvoked'>
      <arg type='u' name='id'/>
      <arg type='s' name='action_key'/>
    </signal>
  </interface>
</node>
"""

CAPABILITIES = ["body", "body-markup", "actions", "persistence",
                "x-canonical-private-synchronous", "x-dunst-stack-tag"]

EXPIRED, DISMISSED, CLOSED = 1, 2, 3
LOW, NORMAL, CRITICAL = 0, 1, 2
DEFAULT_MS = {LOW: 4000, NORMAL: 6000, CRITICAL: 0}
MAX_SHOWN = 5
BALLOON_W = 360
TAIL_W, TAIL_H = 16, 12        # the speech tail: base width, rise

_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)([^<>]*)>")
_AMP_RE = re.compile(r"&(?!(?:[a-zA-Z][a-zA-Z0-9]*|#[0-9]+|#x[0-9a-fA-F]+);)")


def body_markup(body):
    """The spec's markup subset, made safe for Pango.

    b/i/u pass through, links become underlined text, <br> a newline, and any
    other tag is dropped. Anything Pango still rejects is shown as plain text,
    never as raw tags.
    """
    body = (body or "")[:2000]

    def tag(m):
        close, name = m.group(1), m.group(2).lower()
        if name in ("b", "i", "u"):
            return "<%s%s>" % (close, name)
        if name == "a":
            return "</u>" if close else "<u>"
        if name == "br":
            return "\n"
        return ""

    text = _TAG_RE.sub(tag, _AMP_RE.sub("&amp;", body))
    try:
        Pango.parse_markup(text, -1, "\0")
        return text
    except GLib.Error:
        return ink.escape(_TAG_RE.sub("", body))


def plain(markup):
    return re.sub(r"<[^>]*>", "", markup).replace("&lt;", "<").replace(
        "&gt;", ">").replace("&amp;", "&")


class Notice(object):
    __slots__ = ("nid", "app", "summary", "body", "urgency", "actions", "tag",
                 "value", "transient", "expire_ms", "stamp", "balloon",
                 "timer", "deadline", "remaining")

    def __init__(self, nid, app, summary, body, urgency, actions, hints, expire):
        self.nid = nid
        self.app = (app or "notice").strip()[:32]
        self.summary = (summary or "").strip()[:300]
        self.body = body_markup(body)
        self.urgency = urgency
        self.actions = actions
        self.tag = None
        for key in ("x-dunst-stack-tag", "x-canonical-private-synchronous"):
            v = hints.get(key)
            if isinstance(v, str) and v:
                self.tag = v
        self.value = None
        v = hints.get("value")
        if isinstance(v, int) and not isinstance(v, bool):
            self.value = max(0, min(100, v))
        self.transient = bool(hints.get("transient"))
        if expire is None or expire < 0:
            expire = DEFAULT_MS[urgency]
        self.expire_ms = expire
        self.stamp = time.localtime()
        self.balloon = None
        self.timer = None
        self.deadline = None
        self.remaining = expire


class Balloon(object):
    """One notice, rendered once to an image and blitted on expose."""

    def __init__(self, app, notice):
        self.app = app
        self.n = notice
        self.image = None
        self.hits = []            # (x, y, w, h, action_key)
        self.pop = Tween(0.0, ms=ink.POP_MS, curve=ink.SPRING)
        self.win = None
        self.render()

    # -- content --

    def render(self):
        app, t, n = self.app, self.app.theme, self.n
        S = ink.px
        pw = S(BALLOON_W)
        pad_x, pad_y = S(14), S(12)
        strip = S(6)
        inner = pw - strip - 2 * pad_x - S(ink.BORDER)
        meta = "%s · %02d:%02d" % (n.app.upper(), n.stamp.tm_hour, n.stamp.tm_min)
        lay_meta = ink.layout(meta, ink.MONO_FACE, 10, 700, tracking=1.4,
                              width=inner - S(24))
        lay_sum = ink.layout(n.summary or n.app, ink.DISPLAY_FACE, 15, 700,
                             width=inner, lines=2)
        lay_body = (ink.layout(n.body, ink.BODY_FACE, 12.5, 400, width=inner,
                               lines=5, markup=True) if n.body else None)
        h = pad_y + ink.size_of(lay_meta)[1] + S(4) + ink.size_of(lay_sum)[1]
        if lay_body:
            h += S(5) + ink.size_of(lay_body)[1]
        if n.value is not None:
            h += S(10) + S(10)
        buttons = [(k, l) for k, l in n.actions if k != "default"][:3]
        if buttons:
            h += S(10) + S(STAMP_H)
        h += pad_y
        ph = max(h, S(56))

        tail_h = S(TAIL_H)
        elev = S(ink.ELEV)
        m = S(14)                       # room for the burst and the pop tilt
        W = pw + elev + 2 * m
        H = ph + elev + tail_h + 2 * m
        img = cairo.ImageSurface(cairo.FORMAT_ARGB32, W, H)
        c = cairo.Context(img)
        x0, y0 = m, m + tail_h
        tail_x = x0 + pw * 0.86

        # hard shadow, then the panel, then a 2px rule inside the outline.
        # The shadow has no tail: offset, a second spike beside the tail reads
        # as a glitch at this size, not as depth.
        ink.balloon_path(c, x0 + elev, y0 + elev, pw, ph, S(ink.R_PANEL),
                         tail_x + elev, S(TAIL_W), 0)
        ink.source(c, t, "LINE")
        c.fill()
        ink.balloon_path(c, x0, y0, pw, ph, S(ink.R_PANEL), tail_x, S(TAIL_W), tail_h)
        ink.source(c, t, "SURFACE")
        c.fill_preserve()
        c.save()
        c.clip()                  # consumes the path: the strip is its own
        accent = {LOW: "LINE", NORMAL: "ACCENT", CRITICAL: "ALERT"}[n.urgency]
        ink.source(c, t, accent)
        c.rectangle(x0, y0 - tail_h, strip, ph + tail_h)
        c.fill()
        ink.balloon_path(c, x0, y0, pw, ph, S(ink.R_PANEL), tail_x, S(TAIL_W), tail_h)
        ink.source(c, t, "LINE")
        c.set_line_width(2 * S(ink.BORDER))
        c.set_line_join(cairo.LINE_JOIN_MITER)
        c.stroke()
        c.restore()

        if n.urgency == CRITICAL:
            bx, by, br = x0 + pw - S(4), y0 + S(2), S(15)
            ink.burst(c, bx, by, br)
            ink.source(c, t, "HILITE")
            c.fill_preserve()
            ink.source(c, t, "LINE")
            c.set_line_width(S(ink.BORDER))
            c.set_line_join(cairo.LINE_JOIN_MITER)
            c.stroke()
            mark = ink.layout("!", ink.DISPLAY_FACE, 15, 700)
            mw, mh = ink.size_of(mark)
            ink.show(c, mark, bx - mw / 2.0, by - mh / 2.0, t.rgb("ON_HILITE"))

        x = x0 + strip + pad_x
        y = y0 + pad_y
        ink.show(c, lay_meta, x, y, t.rgb("FG_DIM"))
        y += ink.size_of(lay_meta)[1] + S(4)
        ink.show(c, lay_sum, x, y, t.rgb("FG"))
        y += ink.size_of(lay_sum)[1]
        if lay_body:
            y += S(5)
            ink.show(c, lay_body, x, y, t.rgb("FG"))
            y += ink.size_of(lay_body)[1]
        if n.value is not None:
            y += S(10)
            bh = S(10)
            ink.raised(c, t, x, y, inner, bh, "SURFACE_ALT", radius=2)
            b = S(ink.BORDER)
            fill_w = (inner - 2 * b) * n.value / 100.0
            if fill_w > 0:
                c.rectangle(x + b, y + b, fill_w, bh - 2 * b)
                ink.source(c, t, "ACCENT")
                c.fill()
            y += bh
        self.hits = []
        if buttons:
            y += S(10)
            bx = x
            for key, label in buttons:
                text = label.upper()[:18]
                lay = ink.layout(text, ink.MONO_FACE, 10, 700, tracking=0.6)
                tw, _ = ink.size_of(lay)
                bw = tw + 2 * S(8) + 2 * S(ink.BORDER)
                if bx + bw > x + inner:
                    break
                ink.raised(c, t, bx, y, bw, S(STAMP_H), "SURFACE",
                           elev=S(ink.ELEV_SM))
                top, height = ink.ink_box(ink.layout("0A", ink.MONO_FACE, 10, 700))
                ink.show(c, lay, bx + S(ink.BORDER) + S(8),
                         round(y + (S(STAMP_H) - height) / 2.0 - top), t.rgb("FG"))
                self.hits.append((bx, y, bw, S(STAMP_H), key))
                bx += bw + S(8) + S(ink.ELEV_SM)
        img.flush()
        self.image = img
        self.size = (W, H)
        self.panel = (x0, y0 - tail_h, pw + elev, ph + elev + tail_h)
        self.shape = None
        if self.win is not None:
            self.win.resize(W, H)
            self.apply_shape()
            self.win.invalidate()

    # -- window --

    def ensure_window(self, x, y):
        composited = self.app.composited
        if self.win is not None and self.win.rgba != composited:
            self.win.release()
            self.win = None
        if self.win is None:
            W, H = self.size
            self.win = Win.obtain(self.app, self, "popup", x, y, W, H,
                           "riso-ink-notice", rgba=composited)
            self.apply_shape()
            self.win.show()
            if composited and self.app.motion:
                self.pop.value = 0.0
                self.pop.to(1.0, time.monotonic())
                self.app.animator.add(self)
            else:
                self.pop.value = self.pop.target = 1.0
        else:
            self.win.move(x, y)
        self.win.gdk.raise_()

    def apply_shape(self):
        if self.win is None:
            return
        if self.win.rgba:
            # input only where the panel is, so the transparent margin
            # never swallows clicks meant for the windows beneath
            px_, py_, pw_, ph_ = self.panel
            reg = cairo.Region(cairo.RectangleInt(int(px_), int(py_),
                                                  int(pw_), int(ph_)))
            self.win.gdk.input_shape_combine_region(reg, 0, 0)
        else:
            reg = Gdk.cairo_region_create_from_surface(self.image)
            self.win.gdk.shape_combine_region(reg, 0, 0)
            self.win.gdk.input_shape_combine_region(reg, 0, 0)

    def tick(self, now):
        alive = self.pop.step(now)
        if self.win is not None:
            self.win.invalidate()
        return alive

    def draw(self, c):
        W, H = self.size
        if not self.win.rgba:
            # Shaped, uncomposited: blend the antialiased edge against the
            # sheet colour instead of black.
            ink.source(c, self.app.theme, "BG")
            c.paint()
            c.set_source_surface(self.image, 0, 0)
            c.paint()
            return
        c.set_operator(cairo.OPERATOR_SOURCE)
        c.set_source_rgba(0, 0, 0, 0)
        c.paint()
        c.set_operator(cairo.OPERATOR_OVER)
        k = self.pop.value
        if k >= 1.0:
            c.set_source_surface(self.image, 0, 0)
            c.paint()
            return
        # pop-in: translateY(10px) rotate(-1deg) -> rest, fading in early
        c.translate(W / 2.0, H / 2.0 + ink.px(10) * (1.0 - k))
        c.rotate(math.radians(-1.0 * (1.0 - k)))
        c.translate(-W / 2.0, -H / 2.0)
        c.set_source_surface(self.image, 0, 0)
        c.paint_with_alpha(max(0.0, min(1.0, k * 2.5)))

    def destroy(self):
        if self.win is not None:
            self.win.release()
            self.win = None
        self.app.animator.items.discard(self)

    def __hash__(self):
        return id(self)

    def __eq__(self, other):
        return self is other

    def click(self, x, y, button):
        n = self.n
        notices = self.app.notices
        if button == 3:
            notices.dismiss_all()
            return
        if button == 1:
            for bx, by, bw, bh, key in self.hits:
                if bx <= x < bx + bw and by <= y < by + bh:
                    notices.invoke(n, key)
                    return
            if any(k == "default" for k, _l in n.actions):
                notices.invoke(n, "default")
                return
        notices.close(n.nid, DISMISSED)

    def enter(self):
        self.app.notices.hold(self.n)

    def leave(self):
        self.app.notices.release(self.n)


class Notices(object):
    """The freedesktop notification server and the balloon stack."""

    def __init__(self, app):
        self.app = app
        self.shown = []                       # newest first
        self.waiting = collections.deque()    # held: overflow, pause
        self.history = collections.deque(maxlen=40)
        # Ids survive a restart of the daemon in clients' memories (notify-send
        # -A waits on one): start from the clock, not from 1, so a restarted
        # daemon does not hand an old id to a new notice.
        self.next_id = int(time.time()) % 1000000 * 1000 + 1
        self.conn = None
        self.owned = False
        self.paused = False
        self.held_dnd = 0

    # -- bus --

    def register(self, conn):
        self.conn = conn
        info = Gio.DBusNodeInfo.new_for_xml(NOTIFY_XML)
        conn.register_object(NOTIFY_PATH, info.interfaces[0], self.on_call,
                             None, None)
        Gio.bus_own_name_on_connection(
            conn, NOTIFY_IFACE, Gio.BusNameOwnerFlags.REPLACE,
            self.on_owned, self.on_lost)

    def on_owned(self, _conn, _name):
        self.owned = True

    def on_lost(self, _conn, _name):
        log("another notification daemon owns %s; balloons start when it "
            "exits" % NOTIFY_IFACE)
        self.owned = False

    def on_call(self, _conn, _sender, _path, _iface, method, params, inv):
        try:
            if method == "Notify":
                (app, replaces, _icon, summary, body, actions, hints,
                 expire) = params.unpack()
                inv.return_value(GLib.Variant(
                    "(u)", (self.notify(app, replaces, summary, body, actions,
                                        hints, expire),)))
            elif method == "CloseNotification":
                self.close(params.unpack()[0], CLOSED)
                inv.return_value(None)
            elif method == "GetCapabilities":
                inv.return_value(GLib.Variant("(as)", (CAPABILITIES,)))
            elif method == "GetServerInformation":
                inv.return_value(GLib.Variant(
                    "(ssss)", ("riso-ink", "risograph", VERSION, "1.2")))
            else:
                inv.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod",
                                      method)
        except Exception as exc:
            log("notify call:", exc)
            inv.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(exc))

    def emit(self, signal_name, fmt, args):
        if self.conn is None:
            return
        try:
            self.conn.emit_signal(None, NOTIFY_PATH, NOTIFY_IFACE, signal_name,
                                  GLib.Variant(fmt, args))
        except GLib.Error:
            pass

    # -- model --

    def notify(self, app, replaces, summary, body, actions, hints, expire):
        urgency = hints.get("urgency", NORMAL)
        try:
            urgency = max(LOW, min(CRITICAL, int(urgency)))
        except (TypeError, ValueError):
            urgency = NORMAL
        pairs = list(zip(actions[0::2], actions[1::2]))
        old = self.find(replaces) if replaces else None
        if old is None:
            tag = None
            for key in ("x-dunst-stack-tag", "x-canonical-private-synchronous"):
                if isinstance(hints.get(key), str) and hints.get(key):
                    tag = hints[key]
            if tag:
                old = next((n for n in self.shown + list(self.waiting)
                            if n.tag == tag), None)
        nid = old.nid if old is not None else self.take_id()
        n = Notice(nid, app, summary, body, urgency, pairs, hints, expire)

        if old is not None and old.balloon is not None:
            # in place: same slot, no flicker, timer restarted
            idx = self.shown.index(old)
            self.cancel_timer(old)
            n.balloon = old.balloon
            n.balloon.n = n
            n.balloon.render()
            self.shown[idx] = n
            self.arm(n)
            self.relayout()
            return nid
        if old is not None:
            self.discard(old)

        quiet = self.app.dnd and urgency != CRITICAL
        if quiet:
            if not n.transient:
                self.history.appendleft(n)
            self.held_dnd += 1
            self.app.refresh_bars()
            return nid
        if self.paused or len(self.shown) >= MAX_SHOWN:
            self.waiting.append(n)
            return nid
        self.present(n)
        return nid

    def take_id(self):
        nid = self.next_id
        self.next_id = self.next_id + 1 if self.next_id < 0xFFFFFFF0 else 1
        return nid

    def find(self, nid):
        for n in self.shown:
            if n.nid == nid:
                return n
        for n in self.waiting:
            if n.nid == nid:
                return n
        return None

    def present(self, n):
        n.balloon = Balloon(self.app, n)
        self.shown.insert(0, n)
        self.relayout()
        self.arm(n)

    def arm(self, n, ms=None):
        self.cancel_timer(n)
        ms = n.expire_ms if ms is None else ms
        if ms and ms > 0:
            n.deadline = time.monotonic() + ms / 1000.0
            n.timer = GLib.timeout_add(int(ms), self._expire, n.nid)

    def cancel_timer(self, n):
        if n.timer is not None:
            GLib.source_remove(n.timer)
            n.timer = None

    def _expire(self, nid):
        n = self.find(nid)
        if n is not None:
            n.timer = None
            self.close(nid, EXPIRED)
        return False

    def hold(self, n):
        """Pointer over a balloon: stop its clock."""
        if n.timer is not None and n.deadline:
            n.remaining = max(0, int((n.deadline - time.monotonic()) * 1000))
            self.cancel_timer(n)

    def release(self, n):
        if n.timer is None and n.expire_ms > 0 and n in self.shown:
            self.arm(n, max(1500, n.remaining or 0))

    def discard(self, n):
        self.cancel_timer(n)
        if n in self.shown:
            self.shown.remove(n)
        try:
            self.waiting.remove(n)
        except ValueError:
            pass
        if n.balloon is not None:
            n.balloon.destroy()
            n.balloon = None

    def close(self, nid, reason, quiet=False):
        n = self.find(nid)
        if n is None:
            return False
        self.discard(n)
        if not n.transient:
            self.history.appendleft(n)
        if not quiet:
            self.emit("NotificationClosed", "(uu)", (nid, reason))
        self.promote()
        self.relayout()
        return True

    def invoke(self, n, key):
        self.emit("ActionInvoked", "(us)", (n.nid, key))
        self.close(n.nid, DISMISSED)

    def promote(self):
        while self.waiting and not self.paused and len(self.shown) < MAX_SHOWN:
            self.present(self.waiting.popleft())

    def relayout(self):
        mon = self.app.primary_geometry()
        if mon is None:
            return
        S = ink.px
        y = mon.y + self.app.bar_height() + S(2)
        for n in self.shown:
            b = n.balloon
            if b is None:
                continue
            W, H = b.size
            x = mon.x + mon.width - W + S(14) - S(ink.GUTTER)
            b.ensure_window(x, y)
            y += H - S(14) - S(4)

    def redraw_all(self):
        for n in self.shown:
            if n.balloon is not None:
                n.balloon.render()
        self.relayout()

    def rebuild_windows(self):
        """The compositor came or went: RGBA vs shaped windows."""
        for n in self.shown:
            if n.balloon is not None:
                n.balloon.destroy()
                n.balloon = Balloon(self.app, n)
        self.relayout()

    # -- commands --

    def dismiss(self):
        if self.shown:
            self.close(self.shown[0].nid, DISMISSED)

    def dismiss_all(self):
        for n in list(self.shown) + list(self.waiting):
            self.close(n.nid, DISMISSED)

    def act(self):
        if not self.shown:
            return
        n = self.shown[0]
        if any(k == "default" for k, _l in n.actions):
            self.invoke(n, "default")
        else:
            self.close(n.nid, DISMISSED)

    def restore(self):
        if not self.history:
            return False
        old = self.history.popleft()
        n = Notice(self.take_id(), old.app, old.summary, "", old.urgency, [],
                   {"transient": True}, max(old.expire_ms, 8000) or 0)
        n.body = old.body
        n.stamp = old.stamp
        self.present(n)
        return True

    def pause(self, on):
        self.paused = on
        if on:
            for n in list(self.shown):
                self.cancel_timer(n)
                if n.balloon is not None:
                    n.balloon.destroy()
                    n.balloon = None
                self.shown.remove(n)
                self.waiting.appendleft(n)
        else:
            self.promote()
        self.app.refresh_bars()

    def dnd_changed(self):
        if not self.app.dnd:
            self.held_dnd = 0

    def quiet_label(self):
        if self.paused:
            return "HOLD %d" % len(self.waiting) if self.waiting else "HOLD"
        if self.app.dnd:
            return "DND %d" % self.held_dnd if self.held_dnd else "DND"
        return None

    def history_menu(self):
        items = list(self.history)
        if not items:
            self.app.notice_self("HISTORY", "No past notices yet.")
            return
        lines = []
        for n in items:
            body = plain(n.body).replace("\n", " ")
            lines.append("%02d:%02d  %-12s %s%s" % (
                n.stamp.tm_hour, n.stamp.tm_min, n.app.upper()[:12],
                n.summary.replace("\n", " "), ("  — " + body) if body else ""))

        def picked(index):
            if 0 <= index < len(items):
                old = items[index]
                n = Notice(self.take_id(), old.app, old.summary, "",
                           old.urgency, [], {"transient": True}, 10000)
                n.body, n.stamp = old.body, old.stamp
                self.present(n)
        self.app.rofi_pick("NOTICES", lines, picked)


# ---- network ---------------------------------------------------------------

SIOCGIFFLAGS = 0x8913
SIOCGIFADDR = 0x8915
IFF_UP = 0x1


class Net(object):
    """Addresses from ioctl and /proc, refreshed when netlink says so."""

    def __init__(self, app):
        self.app = app
        self.vpn_if = self.vpn_ip = self.lan_if = self.lan_ip = None
        self.sock = None
        self.pending = None
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock = socket.socket(socket.AF_NETLINK,
                                      socket.SOCK_RAW | socket.SOCK_NONBLOCK,
                                      socket.NETLINK_ROUTE)
            # RTMGRP_LINK | RTMGRP_IPV4_IFADDR | RTMGRP_IPV4_ROUTE
            self.sock.bind((0, 0x1 | 0x10 | 0x40))
            GLib.io_add_watch(self.sock.fileno(), GLib.PRIORITY_LOW,
                              GLib.IO_IN | GLib.IO_ERR | GLib.IO_HUP,
                              self._on_netlink)
        except OSError as exc:
            log("netlink unavailable (%s); network stamp updates at login only"
                % exc)
            self.sock = None
        self.refresh()

    def _on_netlink(self, _fd, cond):
        if cond & (GLib.IO_ERR | GLib.IO_HUP):
            return False
        while True:
            try:
                if not self.sock.recv(65536):
                    break
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
        if self.pending is None:
            self.pending = GLib.timeout_add(250, self._settle)
        return True

    def _settle(self):
        self.pending = None
        self.refresh()
        return False

    def _ioctl(self, name, req):
        try:
            return fcntl.ioctl(self.udp.fileno(), req,
                               struct.pack("256s", name[:15].encode()))
        except OSError:
            return None

    def addr(self, name):
        r = self._ioctl(name, SIOCGIFADDR)
        return socket.inet_ntoa(r[20:24]) if r else None

    def up(self, name):
        r = self._ioctl(name, SIOCGIFFLAGS)
        return bool(r and struct.unpack_from("H", r, 16)[0] & IFF_UP)

    def default_iface(self):
        best, metric = None, None
        try:
            with open("/proc/net/route") as fh:
                next(fh)
                for line in fh:
                    f = line.split()
                    if len(f) < 8 or f[1] != "00000000":
                        continue
                    if not int(f[3], 16) & 0x1:
                        continue
                    m = int(f[6])
                    if metric is None or m < metric:
                        best, metric = f[0], m
        except (OSError, ValueError, StopIteration):
            pass
        return best

    def refresh(self):
        names = sorted(n for _i, n in socket.if_nameindex())
        vpn_if = vpn_ip = None
        for name in names:
            if name.startswith(TUNNEL_PREFIXES) and self.up(name):
                ip = self.addr(name)
                if ip:
                    vpn_if, vpn_ip = name, ip
                    break
        lan_if = self.default_iface()
        if lan_if and lan_if.startswith(TUNNEL_PREFIXES):
            lan_if = None                     # full-tunnel VPN as default
        lan_ip = self.addr(lan_if) if lan_if else None
        if not lan_ip:
            for name in names:
                if name == "lo" or name.startswith(TUNNEL_PREFIXES):
                    continue
                ip = self.addr(name)
                if ip:
                    lan_if, lan_ip = name, ip
                    break
        state = (vpn_if, vpn_ip, lan_if, lan_ip)
        if state == (self.vpn_if, self.vpn_ip, self.lan_if, self.lan_ip):
            return
        self.vpn_if, self.vpn_ip, self.lan_if, self.lan_ip = state
        write_atomic(os.path.join(RUN, "net"),
                     "RISO_VPN_IF='%s'\nRISO_VPN_IP='%s'\n"
                     "RISO_LAN_IF='%s'\nRISO_LAN_IP='%s'\n"
                     % tuple(v or "" for v in state))
        self.app.refresh_bars()


# ---- i3 --------------------------------------------------------------------

class I3Link(object):
    """Request and event connections that survive i3 restarts."""

    def __init__(self, app):
        self.app = app
        self.req = None
        self.ev = None
        self.watch = None
        self.retry = None
        self.delay = 200

    @property
    def up(self):
        return self.req is not None

    def connect(self):
        self.retry = None
        try:
            path = riso_i3.socket_path()
            self.req = riso_i3.I3(path)
            self.ev = riso_i3.EventStream(["workspace", "window", "shutdown"],
                                          path)
        except (OSError, ConnectionError) as exc:
            self.drop(quiet=True)
            if self.delay >= 3200:
                log("waiting for i3:", exc)
            self.schedule()
            return False
        self.watch = GLib.io_add_watch(self.ev.fileno(), GLib.PRIORITY_DEFAULT,
                                       GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
                                       self._on_io)
        self.delay = 200
        self.app.on_i3_connected()
        return False

    def schedule(self):
        if self.retry is None:
            self.retry = GLib.timeout_add(self.delay, self.connect)
            self.delay = min(self.delay * 2, 5000)

    def drop(self, quiet=False):
        if self.watch is not None:
            GLib.source_remove(self.watch)
            self.watch = None
        for conn in (self.req, self.ev):
            if conn is not None:
                conn.close()
        self.req = self.ev = None

    def lost(self):
        self.drop()
        self.delay = 300
        self.schedule()

    def _on_io(self, _fd, cond):
        try:
            events = self.ev.feed()
        except ConnectionError:
            self.watch = None
            self.lost()
            return False
        for etype, payload in events:
            if etype == riso_i3.EV_SHUTDOWN:
                self.watch = None
                self.lost()
                return False
            try:
                self.app.on_i3_event(etype, payload)
            except Exception as exc:
                log("i3 event:", exc)
        if cond & (GLib.IO_HUP | GLib.IO_ERR):
            self.watch = None
            self.lost()
            return False
        return True

    def call(self, fn, *args):
        if self.req is None:
            return None
        try:
            return fn(*args)
        except (OSError, ConnectionError):
            self.lost()
            return None

    def command(self, cmd):
        return self.call(lambda: self.req.command(cmd))

    def workspaces(self):
        return self.call(lambda: self.req.workspaces()) or []

    def tree(self):
        return self.call(lambda: self.req.tree())


# ---- compositor ------------------------------------------------------------

class Compositor(object):
    """Runs picom, and keeps the session usable when it crashes.

    picom 13 segfaults rendering a zero-radius shadow, which is exactly the
    hard ink plate this look wants. A crash soon after start switches to a
    1px radius (visually the same plate) and remembers that for this picom
    build; a second crash leaves the session uncomposited, which the shell
    handles with shaped windows.
    """

    def __init__(self, app):
        self.app = app
        self.proc = None
        self.started = 0.0
        self.crashes = []
        self.stopping = False
        self.binary = which("picom")
        self.flag = os.path.join(STATE, "picom-safe")
        self._setpriv = None
        self.restarting = False         # a restart is scheduled
        self.gave_up = False

    def fingerprint(self):
        try:
            st = os.stat(self.binary)
            return "%d:%d" % (st.st_size, int(st.st_mtime))
        except (OSError, TypeError):
            return ""

    def safe(self):
        try:
            with open(self.flag) as fh:
                return fh.read().strip() == self.fingerprint()
        except OSError:
            return False

    def want(self):
        return self.app.settings.get("COMPOSITOR", "on") == "on"

    def sync(self):
        """The setting changed (or startup): switching it on retries."""
        if self.want():
            self.gave_up = False
            self.start()
        else:
            self.stop()

    def vacated(self):
        """The screen lost its compositor. Our own picom restarts from
        _exited, with its crash accounting; this covers an external or
        orphaned one going away."""
        if (self.proc is None and not self.restarting and not self.gave_up
                and not self.app.quitting and self.want()):
            self.start()

    def orphan(self, conf):
        """A picom on our config whose shell is gone (it crashed before
        picom learned to die with it): the pid, or None."""
        me = os.getpid()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % pid, "rb") as fh:
                    argv = fh.read().split(b"\0")
                with open("/proc/%s/stat" % pid) as fh:
                    ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            if (argv and os.path.basename(argv[0]) == b"picom"
                    and conf.encode() in argv and ppid != me
                    and os.stat("/proc/" + pid).st_uid == os.getuid()):
                return int(pid)
        return None

    def deathsig(self):
        """setpriv can make picom die with the shell (PR_SET_PDEATHSIG), so a
        crash never leaves it running unsupervised. Checked once."""
        if self._setpriv is None:
            self._setpriv = ""
            exe = which("setpriv")
            if exe:
                try:
                    ok, _o, _e, status = GLib.spawn_sync(
                        None, [exe, "--pdeathsig", "TERM", "--", "true"], None,
                        GLib.SpawnFlags.DEFAULT, None, None)
                    if ok and status == 0:
                        self._setpriv = exe
                except GLib.Error:
                    pass
        return [self._setpriv, "--pdeathsig", "TERM", "--"] if self._setpriv else []

    def start(self):
        if self.proc is not None or not self.binary:
            return
        conf = os.path.join(CONF, "picom.conf")
        if not os.path.isfile(conf):
            return
        if self.app.screen.is_composited():
            pid = self.orphan(conf)
            if pid:
                # ours, from a shell that crashed: replace it with a child we
                # supervise (composited-changed brings us back here)
                log("adopting the compositor: restarting picom %d" % pid)
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            return                     # someone else composites, or soon none
        argv = self.deathsig() + [self.binary, "--config", conf]
        if self.safe():
            argv += ["--shadow-radius", "1"]
        try:
            self.proc = Gio.Subprocess.new(
                argv, Gio.SubprocessFlags.STDOUT_SILENCE
                | Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error as exc:
            log("picom:", exc.message)
            self.proc = None
            return
        self.started = time.monotonic()
        self.stopping = False
        self.proc.wait_async(None, self._exited, None)

    def stop(self):
        if self.proc is not None:
            self.stopping = True
            self.proc.send_signal(signal.SIGTERM)

    def reload(self):
        if self.proc is not None:
            self.proc.send_signal(signal.SIGUSR1)

    def _exited(self, proc, res, _data):
        try:
            proc.wait_finish(res)
        except GLib.Error:
            pass
        self.proc = None
        if self.stopping or self.app.quitting:
            return
        ran = time.monotonic() - self.started
        crashed = proc.get_if_signaled() or (proc.get_if_exited()
                                             and proc.get_exit_status() != 0)
        if not crashed:
            return
        now = time.monotonic()
        self.crashes = [t for t in self.crashes if now - t < 600] + [now]
        if ran < 20 and not self.safe():
            log("picom crashed after %.1fs; retrying with a 1px shadow radius"
                % ran)
            write_atomic(self.flag, self.fingerprint() + "\n")
            self.restarting = True
            GLib.timeout_add(300, self._restart)
        elif len(self.crashes) <= 3:
            self.restarting = True
            GLib.timeout_add(1000, self._restart)
        else:
            self.gave_up = True
            log("picom keeps crashing; running without a compositor")
            self.app.notice_self("COMPOSITOR", "picom keeps crashing, so the "
                                 "session runs without shadows. Toggle it from "
                                 "SUPER+CTRL+O once fixed.", LOW)

    def _restart(self):
        self.restarting = False
        if self.want() and not self.app.quitting:
            self.start()
        return False


# ---- clipboard -------------------------------------------------------------

class Clipboard(object):
    """Text history in memory only: never written to disk.

    Owners that mark their content as a secret (KeePassXC and other password
    managers set x-kde-passwordManagerHint) are skipped entirely.
    """

    MAX = 25

    def __init__(self, app):
        self.app = app
        self.items = collections.deque(maxlen=self.MAX)
        self.pending = None
        self.xclip = which("xclip")
        self.watching = False

    def enabled(self):
        return self.xclip and self.app.settings.get("CLIPBOARD", "on") == "on"

    def sync(self):
        if self.enabled() and not self.watching:
            atom = Gdk.Atom.intern("CLIPBOARD", False)
            if self.app.display.request_selection_notification(atom):
                self.watching = True
        if not self.enabled():
            self.items.clear()

    def owner_changed(self):
        if not self.enabled() or self.pending is not None:
            return
        self.pending = GLib.timeout_add(120, self._read)

    def _read(self):
        self.pending = None

        def got_targets(ok, out):
            if not ok or "x-kde-passwordManagerHint" in out:
                return
            if not re.search(r"^(UTF8_STRING|STRING|TEXT|text/plain)", out, re.M):
                return
            spawn([self.xclip, "-selection", "clipboard", "-o"],
                  on_done=got_text)

        def got_text(ok, out):
            if not ok or not out.strip() or len(out) > 262144:
                return
            try:
                self.items.remove(out)
            except ValueError:
                pass
            self.items.appendleft(out)

        spawn([self.xclip, "-selection", "clipboard", "-o", "-t", "TARGETS"],
              on_done=got_targets)
        return False

    def set(self, text):
        if not self.xclip:
            return False
        for sel in ("clipboard", "primary"):
            spawn([self.xclip, "-selection", sel, "-i"], stdin_text=text)
        return True

    def menu(self):
        if not self.items:
            self.app.notice_self("CLIPBOARD", "Nothing copied yet." if
                                 self.enabled() else
                                 "History is off (SUPER+CTRL+O).", LOW)
            return
        items = list(self.items)
        lines = []
        for text in items:
            one = re.sub(r"\s+", " ", text).strip()
            lines.append(one[:90] + ("…" if len(one) > 90 else ""))
        lines.append("— CLEAR HISTORY —")

        def picked(index):
            if index == len(items):
                self.items.clear()
                self.app.notice_self("CLIPBOARD", "History cleared.", LOW)
            elif 0 <= index < len(items):
                self.set(items[index])
        self.app.rofi_pick("CLIP", lines, picked)


# ---- control interface -----------------------------------------------------

SHELL_NAME = "org.risograph.Shell"
SHELL_PATH = "/org/risograph/Shell"
SHELL_XML = """
<node>
  <interface name='org.risograph.Shell'>
    <method name='Dismiss'/>
    <method name='DismissAll'/>
    <method name='Act'/>
    <method name='Restore'/>
    <method name='History'/>
    <method name='Clipboard'/>
    <method name='ClipClear'/>
    <method name='Pause'/>
    <method name='Resume'/>
    <method name='ToggleBar'/>
    <method name='Reload'/>
    <method name='Notice'>
      <arg type='s' name='summary' direction='in'/>
      <arg type='s' name='body' direction='in'/>
      <arg type='s' name='urgency' direction='in'/>
      <arg type='s' name='tag' direction='in'/>
    </method>
    <method name='Status'>
      <arg type='s' name='report' direction='out'/>
    </method>
    <method name='Quit'/>
  </interface>
</node>
"""


# ---- the application -------------------------------------------------------

class App(object):
    def __init__(self, welcome=False):
        self.display = Gdk.Display.get_default()
        self.screen = self.display.get_default_screen()
        self.windows = {}
        self.win_pool = {}              # (kind, rgba) -> [Win]: see Win
        self.quitting = False
        self.welcome = welcome
        self.animator = Animator()
        self.loop = GLib.MainLoop()
        for d in (CONF, STATE, RUN):
            try:
                os.makedirs(d, mode=0o700, exist_ok=True)
            except OSError:
                pass

        self.settings = dict(SETTINGS_DEFAULTS)
        self.settings.update(read_kv(os.path.join(CONF, "settings")))
        self.apply_scale()
        self.theme = ink.Theme()

        self.bars = []
        self.bar_on = True
        self.ws = []                     # GET_WORKSPACES reply
        self.slots = self.read_slots()
        self.title = ""
        self.focus_id = None
        self.focus_cls = ""
        self.title_timer = None
        self.clock_text = ""
        self.clock_timer = None
        self.tile_pending = None
        self.ws_pending = None
        self.display_pending = None
        self.target_ip = self.target_name = None
        self.read_target()

        self.notices = Notices(self)
        self.net = Net(self)
        self.clip = Clipboard(self)
        self.comp = Compositor(self)
        self.watches = []
        self.debounce = {}

    # -- settings --

    @property
    def motion(self):
        return self.settings.get("MOTION", "on") == "on"

    @property
    def dnd(self):
        return self.settings.get("DND", "off") == "on"

    def apply_scale(self):
        raw = self.settings.get("SCALE", "auto")
        try:
            scale = float(raw)
        except ValueError:
            res = self.screen.get_resolution()
            scale = res / 96.0 if res and res > 0 else 1.0
            scale = round(scale * 4) / 4.0
        ink.set_scale(scale)

    def reload_settings(self):
        old = self.settings
        new = dict(SETTINGS_DEFAULTS)
        new.update(read_kv(os.path.join(CONF, "settings")))
        if new == old:
            return
        self.settings = new
        if new.get("SCALE") != old.get("SCALE"):
            self.apply_scale()
            self.rebuild_bars()
            self.notices.redraw_all()
        if new.get("DND") != old.get("DND"):
            self.notices.dnd_changed()
        if new.get("COMPOSITOR") != old.get("COMPOSITOR"):
            self.comp.sync()
        if new.get("CLIPBOARD") != old.get("CLIPBOARD"):
            self.clip.sync()
        if new.get("AUTOTILE") != old.get("AUTOTILE") and self.autotile_on:
            self.schedule_autotile()
        if new.get("CLOCK") != old.get("CLOCK"):
            if self.clock_timer:
                GLib.source_remove(self.clock_timer)
                self.clock_timer = None
            self.tick_clock()           # redraws the bars when the text moves
        self.refresh_bars()

    @property
    def autotile_on(self):
        return self.settings.get("AUTOTILE", "on") == "on"

    def toggle_dnd(self):
        if self.notices.paused:
            return
        spawn([os.path.join(BIN, "riso-ctl"), "set", "DND", "toggle"])

    # -- startup --

    def start(self):
        try:
            conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as exc:
            log("no session bus (%s); notices and riso-ctl are off" % exc.message)
            conn = None
        self.conn = conn
        if conn is None:
            self.begin()
            return
        info = Gio.DBusNodeInfo.new_for_xml(SHELL_XML)
        conn.register_object(SHELL_PATH, info.interfaces[0], self.on_ctrl,
                             None, None)
        Gio.bus_own_name_on_connection(conn, SHELL_NAME,
                                       Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
                                       self.on_shell_name, self.on_shell_lost)

    def on_shell_name(self, conn, _name):
        self.notices.register(conn)
        self.begin()

    def on_shell_lost(self, _conn, _name):
        if not self.bars:
            log("already running")
            self.loop.quit()

    def begin(self):
        self.write_screen()
        self.composited = self.screen.is_composited()
        self.tick_clock()
        self.i3 = I3Link(self)
        self.build_bars()
        self.i3.connect()
        self.watch_dir(CONF, ("active", "settings"))
        self.watch_dir(STATE, ("target",))
        self.watch_dir(I3CONF, ("workspaces",))
        self.screen.connect("monitors-changed", self.on_display)
        self.screen.connect("size-changed", self.on_display)
        self.screen.connect("composited-changed", self.on_composited)
        self.clip.sync()
        self.comp.sync()
        if self.welcome:
            GLib.timeout_add(700, self.show_welcome)

    # -- watches --

    def watch_dir(self, path, names):
        try:
            os.makedirs(path, exist_ok=True)
            mon = Gio.File.new_for_path(path).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
        except (OSError, GLib.Error) as exc:
            log("cannot watch", path, exc)
            return
        mon.connect("changed", self.on_file, set(names))
        self.watches.append(mon)

    def on_file(self, _mon, f, other, event, names):
        hit = None
        for cand in (other, f):
            if cand is not None and cand.get_basename() in names:
                hit = cand.get_basename()
        if hit is None:
            return
        if event not in (Gio.FileMonitorEvent.CHANGES_DONE_HINT,
                         Gio.FileMonitorEvent.CREATED,
                         Gio.FileMonitorEvent.DELETED,
                         Gio.FileMonitorEvent.MOVED_IN,
                         Gio.FileMonitorEvent.RENAMED,
                         Gio.FileMonitorEvent.CHANGED):
            return
        if hit in self.debounce:
            GLib.source_remove(self.debounce[hit])
        self.debounce[hit] = GLib.timeout_add(60, self.file_settled, hit)

    def file_settled(self, name):
        self.debounce.pop(name, None)
        if name == "active":
            if self.theme.load():
                self.refresh_bars()
                self.notices.redraw_all()
        elif name == "settings":
            self.reload_settings()
        elif name == "target":
            self.read_target()
            self.refresh_bars()
        elif name == "workspaces":
            self.slots = self.read_slots()
            self.refresh_bars()
        return False

    def read_target(self):
        self.target_ip = self.target_name = None
        try:
            with open(os.path.join(STATE, "target")) as fh:
                parts = fh.readline().split()
        except OSError:
            return
        if parts:
            self.target_ip = parts[0][:64]
            self.target_name = " ".join(parts[1:])[:32] or None

    # -- display --

    def primary_geometry(self):
        mon = self.display.get_primary_monitor() or self.display.get_monitor(0)
        return mon.get_geometry() if mon else None

    def bar_height(self):
        return ink.px(BAR_H) if self.bar_on else 0

    def build_bars(self):
        for bar in self.bars:
            bar.destroy()
        self.bars = []
        if not self.bar_on:
            return
        for i in range(self.display.get_n_monitors()):
            geom = self.display.get_monitor(i).get_geometry()
            self.bars.append(Bar(self, geom))

    def rebuild_bars(self):
        self.build_bars()
        self.notices.relayout()

    def refresh_bars(self, title_only=False):
        for bar in self.bars:
            bar.refresh(title_only)

    def write_screen(self):
        g = self.primary_geometry()
        if g is None:
            return
        w = self.screen.get_width()
        h = self.screen.get_height()
        write_atomic(os.path.join(RUN, "screen"),
                     "RISO_SCREEN_W=%d\nRISO_SCREEN_H=%d\nRISO_PRIMARY=%dx%d+%d+%d\n"
                     % (w, h, g.width, g.height, g.x, g.y))

    def on_display(self, *_):
        if self.display_pending is not None:
            GLib.source_remove(self.display_pending)
        self.display_pending = GLib.timeout_add(400, self.display_settled)

    def display_settled(self):
        self.display_pending = None
        self.write_screen()
        self.rebuild_bars()
        wp = os.path.join(BIN, "riso-wallpaper")
        if os.access(wp, os.X_OK):
            spawn(["nice", "-n", "10", wp])
        return False

    def on_composited(self, *_):
        now = self.screen.is_composited()
        if now != self.composited:
            self.composited = now
            self.notices.rebuild_windows()
        if not now:
            self.comp.vacated()

    # -- events from GDK --

    def on_gdk_event(self, ev, *_):
        try:
            win = self.windows.get(ev.get_window())
            etype = ev.get_event_type()
            if etype == Gdk.EventType.OWNER_CHANGE:
                self.clip.owner_changed()
                return
            if win is None:
                return
            owner = win.owner
            if etype == Gdk.EventType.EXPOSE:
                win.expose(ev)
            elif isinstance(owner, Bar):
                if etype == Gdk.EventType.MOTION_NOTIFY:
                    owner.motion(ev.motion.x, ev.motion.y)
                elif etype == Gdk.EventType.LEAVE_NOTIFY:
                    owner.leave()
                elif etype == Gdk.EventType.BUTTON_PRESS:
                    owner.press(ev.button.x, ev.button.y, ev.button.button)
                elif etype == Gdk.EventType.BUTTON_RELEASE:
                    owner.release(ev.button.x, ev.button.y, ev.button.button)
                elif etype == Gdk.EventType.SCROLL:
                    owner.scroll(ev.scroll.direction)
            elif isinstance(owner, Balloon):
                if etype == Gdk.EventType.BUTTON_RELEASE:
                    owner.click(ev.button.x, ev.button.y, ev.button.button)
                elif etype == Gdk.EventType.ENTER_NOTIFY:
                    owner.enter()
                elif etype == Gdk.EventType.LEAVE_NOTIFY:
                    owner.leave()
        except Exception as exc:
            log("event:", exc)

    # -- i3 --

    def read_slots(self):
        out = []
        try:
            with open(os.path.join(I3CONF, "workspaces")) as fh:
                for line in fh:
                    m = re.match(r"\s*set\s+\$ws(\d+)\s+(\S.*?)\s*$", line)
                    if m:
                        out.append((int(m.group(1)), m.group(2).strip('"')))
        except OSError:
            pass
        if not out:
            out = [(n, str(n)) for n in range(1, 6)]
        return sorted(out)

    def workspace_slots(self):
        live = {}
        for w in self.ws:
            try:
                live[int(w.get("num", -1))] = w
            except (TypeError, ValueError):
                continue
        rows = []
        seen = set()
        for num, label in self.slots:
            seen.add(num)
            name = label.split(":", 1)[1] if ":" in label else ""
            rows.append((num, name.upper(), self.ws_state(live.get(num))))
        for num, w in sorted(live.items()):
            if num in seen or num < 0:
                continue
            name = str(w.get("name", ""))
            name = name.split(":", 1)[1] if ":" in name else ""
            rows.append((num, name.upper(), self.ws_state(w)))
        return rows

    @staticmethod
    def ws_state(w):
        if w is None:
            return "empty"
        if w.get("urgent"):
            return "urgent"
        if w.get("focused"):
            return "focused"
        if w.get("visible"):
            return "visible"
        return "live"

    def workspace_switcher(self, num):
        return lambda: self.i3.command("workspace number %d" % num)

    def on_i3_connected(self):
        self.ws = self.i3.workspaces()
        tree = self.i3.tree()
        con, _parent = riso_i3.find_focused(tree or {})
        if con and con.get("window"):
            self.set_title(con.get("name") or "", con.get("id"),
                           (con.get("window_properties") or {}).get("class", ""),
                           force=True)
        else:
            self.set_title("", None, "", force=True)
        self.refresh_bars()

    def on_i3_event(self, etype, p):
        change = p.get("change")
        if etype == riso_i3.EV_WORKSPACE:
            if change == "focus":
                cur = p.get("current") or {}
                if not riso_i3.has_windows(cur):
                    self.set_title("", None, "", force=True)
            if change == "reload":
                self.slots = self.read_slots()
            self.schedule_workspaces()
        elif etype == riso_i3.EV_WINDOW:
            con = p.get("container") or {}
            cid = con.get("id")
            if change in ("focus", "title") and con.get("focused"):
                cls = (con.get("window_properties") or {}).get("class", "")
                self.set_title(con.get("name") or "", cid, cls)
            elif change == "close" and cid == self.focus_id:
                self.set_title("", None, "", force=True)
            if change in ("urgent", "move", "close", "new"):
                self.schedule_workspaces()
            if change in ("focus", "move", "floating") and self.autotile_on:
                self.schedule_autotile()

    def schedule_workspaces(self):
        if self.ws_pending is None:
            self.ws_pending = GLib.timeout_add(15, self._refresh_workspaces)

    def _refresh_workspaces(self):
        self.ws_pending = None
        ws = self.i3.workspaces()
        if ws != self.ws:
            self.ws = ws
            self.refresh_bars()
        return False

    def set_title(self, title, cid, cls, force=False):
        """Terminals rewrite their title for every command; a brief `ls`
        should not flash across the bar. Locations (`~/src`) and switches to
        another window show at once; other terminal titles must last 700ms."""
        title = (title or "").replace("\n", " ")
        switched = cid != self.focus_id
        self.focus_id, self.focus_cls = cid, (cls or "")
        if self.title_timer is not None:
            GLib.source_remove(self.title_timer)
            self.title_timer = None
        t = title.strip()
        location = t in ("~", "/") or (t.startswith(("~/", "/")) and " " not in t)
        terminal = self.focus_cls.lower() in TERMINAL_CLASSES
        if force or switched or not terminal or location:
            self.apply_title(title)
        else:
            self.title_timer = GLib.timeout_add(TITLE_SETTLE_MS,
                                                self.apply_title, title)

    def apply_title(self, title):
        self.title_timer = None
        if title != self.title:
            self.title = title
            self.refresh_bars(title_only=True)
        return False

    # -- autotile --

    def schedule_autotile(self):
        if self.tile_pending is None:
            self.tile_pending = GLib.timeout_add(30, self._autotile)

    def _autotile(self):
        """Split along the longer edge of the focused window (dwindle).

        Same rule as the autotiling project: only when the parent's layout
        differs, never inside tabbed/stacked containers, never for floating
        or fullscreen windows.
        """
        self.tile_pending = None
        if not self.autotile_on:
            return False
        con, parent = riso_i3.find_focused(self.i3.tree() or {})
        if not con or con.get("type") != "con" or not con.get("window"):
            return False
        if "_on" in str(con.get("floating", "")) or con.get("fullscreen_mode"):
            return False
        if not parent or parent.get("layout") in ("tabbed", "stacked"):
            return False
        rect = con.get("rect") or {}
        want = "splitv" if rect.get("height", 0) > rect.get("width", 0) else "splith"
        if parent.get("layout") != want:
            self.i3.command(want)
        return False

    # -- clock --

    def tick_clock(self):
        lt = time.localtime()
        if self.settings.get("CLOCK") == "12h":
            hour = lt.tm_hour % 12 or 12
            hm = "%d:%02d %s" % (hour, lt.tm_min, "AM" if lt.tm_hour < 12 else "PM")
        else:
            hm = "%02d:%02d" % (lt.tm_hour, lt.tm_min)
        text = "%s %02d %s  %s" % (DAYS[lt.tm_wday], lt.tm_mday,
                                   MONTHS[lt.tm_mon - 1], hm)
        if text != self.clock_text:
            self.clock_text = text
            self.refresh_bars()
        # wake on the next minute boundary, not every second
        ms = int((60 - (time.time() % 60)) * 1000) + 25
        self.clock_timer = GLib.timeout_add(ms, self.tick_clock)
        return False

    # -- helpers --

    def copy(self, text, label):
        if self.clip.set(text):
            self.notice_self(label, "%s copied" % text, LOW, tag="riso-copy",
                             expire=1800)

    def notice_self(self, summary, body, urgency=NORMAL, tag=None, expire=-1):
        hints = {"urgency": urgency}
        if tag:
            hints["x-dunst-stack-tag"] = tag
        hints["transient"] = True
        self.notices.notify("riso", 0, summary, ink.escape(body), [], hints,
                            expire)

    def menu_main(self):
        spawn([os.path.join(BIN, "riso-menu")])

    def rofi_pick(self, prompt, lines, picked):
        rofi = which("rofi")
        if not rofi:
            self.notice_self(prompt, "rofi is not installed.", LOW)
            return
        argv = [rofi, "-no-config", "-dmenu", "-i", "-no-custom", "-format", "i",
                "-p", prompt, "-theme", os.path.join(CONF, "rofi.rasi")]

        def done(ok, out):
            out = out.strip()
            if ok and out.isdigit():
                picked(int(out))
        spawn(argv, stdin_text="\n".join(lines) + "\n", on_done=done)

    def show_welcome(self):
        try:
            host = socket.gethostname()
        except OSError:
            host = "workstation"
        net = self.net
        if net.vpn_ip:
            line = "VPN %s  %s" % (net.vpn_if, net.vpn_ip)
        elif net.lan_ip:
            line = "LAN %s  %s" % (net.lan_if, net.lan_ip)
        else:
            line = "offline"
        self.notices.notify(
            "risograph", 0, "%s / %s" % (host.upper(), self.theme.get("NAME", "")),
            "%s\n<b>SUPER+K</b> keys · <b>SUPER+SPACE</b> launcher · "
            "<b>SUPER+ALT+SPACE</b> menu" % ink.escape(line),
            [], {"urgency": LOW, "transient": True}, 8000)
        return False

    def status(self):
        n = self.notices
        rows = [
            ("version", VERSION),
            ("theme", self.theme.get("THEME", "?")),
            ("bar", "on" if self.bar_on else "off"),
            ("i3", "connected" if self.i3.up else "waiting"),
            ("picom", "supervised" if self.comp.proc else
             ("external" if self.screen.is_composited() else "off")),
            ("picom_safe_mode", "yes" if self.comp.safe() else "no"),
            ("notify_owner", "yes" if n.owned else "no"),
            ("notices_shown", len(n.shown)),
            ("notices_waiting", len(n.waiting)),
            ("notices_history", len(n.history)),
            ("paused", "yes" if n.paused else "no"),
        ]
        rows += [("set." + k.lower(), v) for k, v in sorted(self.settings.items())]
        rows += [("clipboard_items", len(self.clip.items)),
                 ("vpn", "%s %s" % (self.net.vpn_if, self.net.vpn_ip)
                  if self.net.vpn_ip else "-"),
                 ("lan", "%s %s" % (self.net.lan_if, self.net.lan_ip)
                  if self.net.lan_ip else "-"),
                 ("target", self.target_ip or "-")]
        return "\n".join("%-22s %s" % (k, v) for k, v in rows)

    # -- control --

    def on_ctrl(self, _conn, _sender, _path, _iface, method, params, inv):
        n = self.notices
        reply = None
        try:
            if method == "Dismiss":
                n.dismiss()
            elif method == "DismissAll":
                n.dismiss_all()
            elif method == "Act":
                n.act()
            elif method == "Restore":
                if not n.restore():
                    self.notice_self("NOTICES", "Nothing to restore.", LOW)
            elif method == "History":
                n.history_menu()
            elif method == "Clipboard":
                self.clip.menu()
            elif method == "ClipClear":
                self.clip.items.clear()
            elif method == "Pause":
                n.pause(True)
            elif method == "Resume":
                n.pause(False)
            elif method == "ToggleBar":
                self.bar_on = not self.bar_on
                self.rebuild_bars()
            elif method == "Reload":
                self.theme.load()
                self.reload_settings()
                self.slots = self.read_slots()
                self.read_target()
                self.rebuild_bars()
                self.notices.redraw_all()
                self.comp.reload()
            elif method == "Notice":
                summary, body, urgency, tag = params.unpack()
                level = {"low": LOW, "critical": CRITICAL}.get(urgency, NORMAL)
                hints = {"urgency": level}
                if tag:
                    hints["x-dunst-stack-tag"] = tag
                n.notify("riso", 0, summary, ink.escape(body), [], hints, -1)
            elif method == "Status":
                reply = GLib.Variant("(s)", (self.status(),))
            elif method == "Quit":
                GLib.idle_add(self.quit)
            inv.return_value(reply)
        except Exception as exc:
            log("control:", exc)
            inv.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(exc))

    def quit(self, *_):
        self.quitting = True
        self.comp.stop()
        for bar in self.bars:
            bar.destroy()
        self.bars = []
        self.loop.quit()
        return False

    def reload_signal(self, *_):
        self.theme.load()
        self.reload_settings()
        self.refresh_bars()
        return True


# ---- offline render (validation, screenshots) ------------------------------

def render_once(path, width=1600):
    """Draw one bar frame to a PNG with no X connection at all."""

    class Geom(object):
        x = y = 0

    class FakeApp(object):
        pass

    app = FakeApp()
    app.settings = dict(SETTINGS_DEFAULTS)
    app.settings.update(read_kv(os.path.join(CONF, "settings")))
    app.theme = ink.Theme()
    app.title = "~/htb/machines"
    app.clock_text = "MON 01 JAN  12:00"
    app.slots = App.read_slots(app)
    app.ws = [{"num": 1, "focused": True}, {"num": 2}, {"num": 4, "urgent": True}]
    app.workspace_slots = lambda: App.workspace_slots(app)
    app.ws_state = App.ws_state
    app.workspace_switcher = lambda n: (lambda: None)
    app.menu_main = lambda: None
    app.copy = lambda *a: None
    app.toggle_dnd = lambda: None

    class N(object):
        paused = False

        @staticmethod
        def quiet_label():
            return None
    app.notices = N()

    class NetStub(object):
        vpn_if, vpn_ip, lan_if, lan_ip = "tun0", "10.10.14.2", "eth0", "192.168.1.10"
    app.net = NetStub()
    app.target_ip, app.target_name = "10.10.11.42", "box"

    bar = Bar.__new__(Bar)
    bar.app = app
    bar.geom = Geom()
    bar.geom.width = width
    bar.h = ink.px(BAR_H)
    bar.segs = collections.OrderedDict()
    bar.hot = None
    bar.title_box = (0, 0, 0)
    bar.layout()
    img = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, bar.h)
    bar.draw(cairo.Context(img))
    img.write_to_png(path)
    return path


# ---- entry -----------------------------------------------------------------

def set_process_name(name):
    try:
        import ctypes
        libc = ctypes.CDLL(None)
        libc.prctl(15, name.encode(), 0, 0, 0)        # PR_SET_NAME
    except Exception:
        pass


USAGE = """usage: riso-ink [--welcome] | --once PNG | --help

Runs the Risograph shell: bar, notices, autotile, clipboard history,
display watch and compositor supervision. Control it with riso-ctl.
"""


def main(argv):
    if "--help" in argv or "-h" in argv:
        sys.stdout.write(USAGE)
        return 0
    if "--version" in argv:
        print(VERSION)
        return 0
    if "--once" in argv:
        i = argv.index("--once")
        out = argv[i + 1] if len(argv) > i + 1 else os.path.join(RUN, "bar.png")
        print(render_once(out))
        return 0

    set_process_name("riso-ink")
    GLib.set_prgname("riso-ink")
    Gdk.set_program_class("riso-ink")
    Gdk.init([])
    if Gdk.Display.get_default() is None:
        log("no X display")
        return 1

    app = App(welcome="--welcome" in argv)
    Gdk.Event.handler_set(app.on_gdk_event)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, app.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, app.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGHUP, app.reload_signal)
    app.start()
    app.loop.run()
    return 0
