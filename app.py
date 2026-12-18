import os
import sys
import threading
from pathlib import Path
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Gst", "1.0")
from gi.repository import Gdk, Gio, GLib, Gst, Gtk  # noqa: E402

import numpy as np  # noqa: E402

import audio  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
APP_ID = "mp3cut"
EXTS = (".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".oga")
DROP_TARGETS = ("text/uri-list", "x-special/gnome-copied-files", "text/x-moz-url",
                "text/plain", "UTF8_STRING")
NO_FILE_MSG = "Telegram не отдал файл: сначала скачай его в Telegram (нажми на трек), потом перетащи"


def fmt(t):
    t = max(0.0, t)
    m = int(t // 60)
    return f"{m:02d}:{t - m * 60:06.3f}"


def parse(s):
    try:
        if ":" in s:
            m, sec = s.split(":", 1)
            return int(m) * 60 + float(sec)
        return float(s)
    except ValueError:
        return None


def uris_to_paths(data):
    """Список URI / текст -> существующие файлы (подход из accfmt/dnd.py)."""
    if data is None:
        return []
    if isinstance(data, (bytes, bytearray)):
        data = bytes(data).decode("utf-8", "replace")
    lines = list(data) if isinstance(data, (list, tuple)) else str(data).splitlines()
    if lines and str(lines[0]).strip() in ("copy", "cut"):
        lines = lines[1:]
    out = []
    for ln in lines:
        ln = str(ln).strip().strip("\x00")
        if not ln or ln.startswith("#"):
            continue
        if "\t" in ln and ln.split("\t")[0].startswith(("file:", "/")):
            ln = ln.split("\t")[0]  # text/x-moz-url: "url\ttitle"
        if ln.startswith("file:"):
            u = urlparse(ln)
            if u.netloc not in ("", "localhost"):
                continue
            path = unquote(u.path)
        elif ln.startswith("/"):
            path = ln
        else:
            continue
        p = Path(path)
        if p.is_file() and p not in out:
            out.append(p)
    return out


CSS = b"""
.mono { font-family: monospace; }
.opts { font-size: 85%; }
.opts checkbutton { padding: 0; min-height: 0; }
.opts checkbutton label { padding-left: 0; }
.compact button { min-width: 18px; padding-left: 0; padding-right: 0; }
.compact entry, entry.compact { padding-left: 6px; padding-right: 4px; min-width: 0; }
"""
RULER_H = 22
BITRATE = 192
STEPS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 1800, 3600)


def tick_label(t, step):
    m = int(t // 60)
    s = t - m * 60
    if step < 1:
        return f"{m:02d}:{s:05.2f}" if step >= 0.01 else f"{m:02d}:{s:06.3f}"
    return f"{m:02d}:{int(round(s)):02d}"


class Waveform(Gtk.DrawingArea):
    def __init__(self, on_changed, on_seek):
        super().__init__()
        self.set_size_request(-1, 200)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.SCROLL_MASK)
        self.on_changed, self.on_seek = on_changed, on_seek
        self.peaks = None
        self.duration = 0.0
        self.vs = 0.0       # начало видимого окна, с
        self.vl = 0.0       # длина видимого окна, с
        self.start = self.end = self.cursor = 0.0
        self.fade_in = self.fade_out = 0.0   # длины затухания, с (учитываются при включённых fin_on/fout_on)
        self.fin_on = self.fout_on = False
        self._drag = None
        self._cursor_name = None
        self.get_style_context().add_class("view")
        self.connect("draw", self.on_draw)
        self.connect("button-press-event", self.on_press)
        self.connect("motion-notify-event", self.on_motion)
        self.connect("button-release-event", lambda *_: setattr(self, "_drag", None))
        self.connect("leave-notify-event", lambda *_: self._set_cursor(None))
        self.connect("scroll-event", self.on_scroll)

    def set_data(self, samples, duration):
        if len(samples):
            chunk = max(1, len(samples) // 20000)
            m = len(samples) // chunk
            self.peaks = np.abs(samples[:m * chunk]).reshape(m, chunk).max(axis=1)
        else:
            self.peaks = np.zeros(1)
        self.duration = duration
        self.vs, self.vl = 0.0, duration
        self.start, self.end, self.cursor = 0.0, duration, 0.0
        self.queue_draw()

    def eff_in(self):
        return self.fade_in if self.fin_on else 0.0

    def eff_out(self):
        return self.fade_out if self.fout_on else 0.0

    def clamp_fades(self):
        total = max(0.0, self.end - self.start)
        self.fade_in = min(max(self.fade_in, 0.0), total)
        self.fade_out = min(max(self.fade_out, 0.0), total)
        fi, fo = self.eff_in(), self.eff_out()
        if fi + fo > total:
            k = total / (fi + fo)
            if self.fin_on:
                self.fade_in *= k
            if self.fout_on:
                self.fade_out *= k

    def _set_cursor(self, name):
        if name == self._cursor_name:
            return
        self._cursor_name = name
        win = self.get_window()
        if win:
            win.set_cursor(Gdk.Cursor.new_from_name(self.get_display(), name) if name else None)

    def _hit(self, x, y):
        """'fi'/'fo' - ручки fade (приоритет), 's'/'e' - маркеры, None."""
        if not self.duration:
            return None
        xs, xe = self._x(self.start), self._x(self.end)
        near_marker_top = y < RULER_H + 14
        cands = []
        if self.fin_on:
            cands.append(("fi", self._x(self.start + self.fade_in)))
        if self.fout_on:
            cands.append(("fo", self._x(self.end - self.fade_out)))
        best = min(((abs(x - hx), k) for k, hx in cands if abs(x - hx) < 7), default=None)
        if best:
            near = any(abs(x - mx) < 7 for mx in (xs, xe))
            if not (near and near_marker_top):
                return best[1]
        if abs(x - xs) < 7:
            return "s"
        if abs(x - xe) < 7:
            return "e"
        return None

    def _x(self, t):
        return (t - self.vs) / self.vl * self.get_allocated_width() if self.vl else 0

    def _t(self, x):
        t = self.vs + x / max(1, self.get_allocated_width()) * self.vl
        return min(max(t, 0.0), self.duration)

    def _accent(self):
        sc = self.get_style_context()
        ok, c = sc.lookup_color("theme_selected_bg_color")
        if ok:
            return c.red, c.green, c.blue
        return 0x35 / 255, 0x84 / 255, 0xe4 / 255

    def on_scroll(self, _w, e):
        if not self.duration:
            return False
        w = max(1, self.get_allocated_width())
        up = e.direction == Gdk.ScrollDirection.UP
        down = e.direction == Gdk.ScrollDirection.DOWN
        if e.direction == Gdk.ScrollDirection.SMOOTH:
            up, down = e.delta_y < 0, e.delta_y > 0
        if e.state & Gdk.ModifierType.CONTROL_MASK:
            if not (up or down):
                return True
            anchor = self.vs + e.x / w * self.vl
            f = 0.8 if up else 1.25
            self.vl = min(max(self.vl * f, min(0.05, self.duration)), self.duration)
            self.vs = anchor - e.x / w * self.vl
        else:
            d = -1 if up else 1 if down else 0
            if e.direction == Gdk.ScrollDirection.LEFT:
                d = -1
            elif e.direction == Gdk.ScrollDirection.RIGHT:
                d = 1
            self.vs += d * self.vl * 0.1
        self.vs = min(max(self.vs, 0.0), max(0.0, self.duration - self.vl))
        self.queue_draw()
        return True

    def _text(self, cr, x, y, s, size=10, mono=True):
        cr.select_font_face("Monospace" if mono else "Sans", 0, 0)
        cr.set_font_size(size)
        cr.move_to(x, y)
        cr.show_text(s)

    def on_draw(self, _w, cr):
        w, h = self.get_allocated_width(), self.get_allocated_height()
        sc = self.get_style_context()
        Gtk.render_background(sc, cr, 0, 0, w, h)
        fg = sc.get_color(Gtk.StateFlags.NORMAL)
        top, bot = RULER_H, h
        mid = (top + bot) / 2
        amp = (bot - top) / 2 - 6
        if self.peaks is None:
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.4)
            cr.set_line_width(1)
            cr.move_to(0, int(mid) + 0.5)
            cr.line_to(w, int(mid) + 0.5)
            cr.stroke()
            t = "Открой файл или перетащи его в окно"
            cr.select_font_face("Sans", 0, 0)
            cr.set_font_size(13)
            ext = cr.text_extents(t)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.55)
            cr.move_to(w / 2 - ext.width / 2 - ext.x_bearing, mid - 14)
            cr.show_text(t)
            return False
        ar, ag, ab = self._accent()
        xs, xe = self._x(self.start), self._x(self.end)

        # выделение
        cr.set_source_rgba(ar, ag, ab, 0.12)
        cr.rectangle(max(xs, 0), top, min(xe, w) - max(xs, 0), bot - top)
        cr.fill()

        # линейка
        step = STEPS[-1]
        for s in STEPS:
            if s / self.vl * w >= 90:
                step = s
                break
        cr.set_line_width(1)
        t = int(self.vs / step) * step
        while t <= self.vs + self.vl + step:
            x = int(round(self._x(t))) + 0.5
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.5)
            cr.move_to(x, RULER_H - 6)
            cr.line_to(x, RULER_H)
            cr.stroke()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.7)
            self._text(cr, x + 3, 11, tick_label(t, step), 9)
            t += step
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.3)
        cr.move_to(0, RULER_H - 0.5)
        cr.line_to(w, RULER_H - 0.5)
        cr.stroke()

        # центральная линия
        cr.set_source_rgba(0.5, 0.5, 0.5, 0.8)
        cr.move_to(0, int(mid) + 0.5)
        cr.line_to(w, int(mid) + 0.5)
        cr.stroke()

        # пики
        n = len(self.peaks)
        pk = np.append(self.peaks, 0.0)
        xsn = np.arange(w)
        i0 = ((self.vs + xsn / w * self.vl) / self.duration * n).astype(int)
        i1 = ((self.vs + (xsn + 1) / w * self.vl) / self.duration * n).astype(int)
        i0 = np.clip(i0, 0, n - 1)
        i1 = np.clip(np.maximum(i1, i0 + 1), 1, n)
        idx = np.empty(2 * w, dtype=int)
        idx[0::2], idx[1::2] = i0, i1
        vals = np.maximum.reduceat(pk, idx)[0::2]
        for inside in (False, True):
            cr.set_source_rgba(ar, ag, ab, 1.0 if inside else 0.35)
            for x in range(w):
                if (xs <= x + 0.5 <= xe) != inside:
                    continue
                hh = max(1.0, float(vals[x]) * amp)
                cr.rectangle(x, mid - hh, 1, 2 * hh)
            cr.fill()

        # огибающие fade
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.7)
        cr.set_line_width(1)
        fi, fo = self.eff_in(), self.eff_out()
        if fi > 0:
            x2 = self._x(self.start + fi)
            for y2 in (top + 3, bot - 3):
                cr.move_to(xs, mid)
                cr.line_to(x2, y2)
            cr.stroke()
        if fo > 0:
            x1 = self._x(self.end - fo)
            for y1 in (top + 3, bot - 3):
                cr.move_to(x1, y1)
                cr.line_to(xe, mid)
            cr.stroke()

        # маркеры
        for xm, right in ((xs, False), (xe, True)):
            cr.set_source_rgb(ar, ag, ab)
            cr.set_line_width(2)
            cr.move_to(xm, top)
            cr.line_to(xm, bot)
            cr.stroke()
            d = -1 if right else 1
            cr.move_to(xm, top)
            cr.line_to(xm + d * 10, top)
            cr.line_to(xm, top + 10)
            cr.close_path()
            cr.fill()
            lab = fmt(self.end if right else self.start)
            cr.select_font_face("Monospace", 0, 0)
            cr.set_font_size(10)
            ext = cr.text_extents(lab)
            tx = xm - 14 - ext.width if right else xm + 14
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.85)
            cr.move_to(tx, top + 10)
            cr.show_text(lab)

        # ручки конца затухания
        for on, ln, xh, right in ((self.fin_on, self.fade_in, self._x(self.start + self.fade_in), False),
                                  (self.fout_on, self.fade_out, self._x(self.end - self.fade_out), True)):
            if not on:
                continue
            cr.set_source_rgb(ar, ag, ab)
            cr.set_line_width(1)
            cr.set_dash([4, 3])
            cr.move_to(int(xh) + 0.5, top)
            cr.line_to(int(xh) + 0.5, bot)
            cr.stroke()
            cr.set_dash([])
            d = 1 if right else -1  # плоский треугольник у нижнего края, острием к маркеру
            cr.move_to(xh, bot)
            cr.line_to(xh, bot - 9)
            cr.line_to(xh + d * 9, bot)
            cr.close_path()
            cr.fill()
            lab = f"{ln:.1f}".replace(".", ",") + " с"
            cr.select_font_face("Monospace", 0, 0)
            cr.set_font_size(9)
            ext = cr.text_extents(lab)
            tx = xh - 4 - ext.width if right else xh + 4
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.85)
            cr.move_to(tx, bot - 12)
            cr.show_text(lab)

        # курсор
        xc = int(round(self._x(self.cursor))) + 0.5
        cr.set_source_rgb(fg.red, fg.green, fg.blue)
        cr.set_line_width(1)
        cr.move_to(xc, top)
        cr.line_to(xc, bot)
        cr.stroke()
        return False

    def on_press(self, _w, e):
        if not self.duration or e.button != 1:
            return
        h = self._hit(e.x, e.y)
        if h:
            self._drag = h
        else:
            self._drag = None
            self.cursor = self._t(e.x)
            self.on_seek(self.cursor)
            self.queue_draw()

    def on_motion(self, _w, e):
        if not self._drag:
            h = self._hit(e.x, e.y)
            self._set_cursor({"fi": "col-resize", "fo": "col-resize", "s": "ew-resize",
                              "e": "ew-resize"}.get(h))
            return
        t = self._t(e.x)
        if self._drag == "s":
            self.start = min(t, self.end - 0.01)
            self.clamp_fades()
        elif self._drag == "e":
            self.end = max(t, self.start + 0.01)
            self.clamp_fades()
        elif self._drag == "fi":
            room = self.end - self.start - self.eff_out()
            self.fade_in = min(max(t - self.start, 0.0), max(room, 0.0))
        else:
            room = self.end - self.start - self.eff_in()
            self.fade_out = min(max(self.end - t, 0.0), max(room, 0.0))
        self.queue_draw()
        self.on_changed()


class Window(Gtk.Window):
    def __init__(self):
        super().__init__(title="mp3cut")
        self.set_default_size(1000, 560)
        self.set_size_request(720, 480)
        self.set_wmclass(APP_ID, APP_ID)
        try:
            self.set_icon_from_file(os.path.join(HERE, "icon.svg"))
        except Exception:
            pass
        self.path = None
        self.exporting = False
        self.playing = False
        self._sync = False

        prov = Gtk.CssProvider()
        prov.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        Gst.init(None)
        self.player = Gst.ElementFactory.make("playbin", "player")
        self.player.set_property("video-sink", Gst.ElementFactory.make("fakesink", None))
        GLib.timeout_add(40, self.tick)

        self.wave = Waveform(self.markers_changed, self.on_seek)

        # заголовок
        self.hb = Gtk.HeaderBar(show_close_button=True, title="mp3cut")
        self.open_btn = Gtk.Button()
        ob = Gtk.Box(spacing=6)
        ob.pack_start(Gtk.Image.new_from_icon_name("document-open-symbolic", Gtk.IconSize.BUTTON), False, False, 0)
        ob.pack_start(Gtk.Label(label="Открыть"), False, False, 0)
        self.open_btn.add(ob)
        self.open_btn.set_tooltip_text("Открыть файл (Ctrl+O)")
        self.open_btn.connect("clicked", lambda *_: self.open_dialog())
        self.save_btn = Gtk.Button(label="Сохранить как…")
        self.save_btn.get_style_context().add_class("suggested-action")
        self.save_btn.set_tooltip_text("Сохранить как MP3 (Ctrl+S)")
        self.save_btn.connect("clicked", lambda *_: self.save())
        self.hb.pack_start(self.open_btn)
        self.hb.pack_end(self.save_btn)
        self.set_titlebar(self.hb)

        # транспорт
        self.to_start_btn = Gtk.Button.new_from_icon_name("media-skip-backward-symbolic", Gtk.IconSize.BUTTON)
        self.to_start_btn.set_tooltip_text("К началу выделения (Home)")
        self.to_start_btn.connect("clicked", lambda *_: self.to_start())
        self.play_btn = Gtk.Button.new_from_icon_name("media-playback-start-symbolic", Gtk.IconSize.BUTTON)
        self.play_btn.set_tooltip_text("Воспроизведение / пауза (Пробел)")
        self.play_btn.connect("clicked", lambda *_: self.toggle_play())
        self.time_lbl = Gtk.Label(label="00:00.000 / 00:00.000", xalign=0)
        self.time_lbl.get_style_context().add_class("mono")
        transport = Gtk.Box(spacing=8)
        transport.set_border_width(8)
        transport.pack_start(self.to_start_btn, False, False, 0)
        transport.pack_start(self.play_btn, False, False, 0)
        transport.pack_start(self.time_lbl, False, False, 8)

        self.c_fin = Gtk.CheckButton(label="Плавное начало")
        self.c_fout = Gtk.CheckButton(label="Плавный конец")
        self.c_fin.set_tooltip_text("Длину задаёт ручка на дорожке")
        self.c_fout.set_tooltip_text("Длину задаёт ручка на дорожке")
        self.c_fin.connect("toggled", lambda *_: self.fades_toggled())
        self.c_fout.connect("toggled", lambda *_: self.fades_toggled())
        grid = Gtk.Box(spacing=12)
        grid.get_style_context().add_class('opts')
        grid.set_border_width(12)
        grid.pack_start(self.c_fin, False, False, 0)
        grid.pack_start(self.c_fout, False, False, 0)

        # статус
        self.status = Gtk.Label(label="Готово", xalign=0, ellipsize=3)
        self.progress = Gtk.ProgressBar()
        self.progress.set_valign(Gtk.Align.CENTER)
        self.status_box = Gtk.Box()
        self.status_box.set_border_width(6)
        self.status_box.set_size_request(-1, 22)
        self.status_box.pack_start(self.status, True, True, 0)
        self.status_box.pack_start(self.progress, True, True, 0)
        self._pulse_id = None

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.pack_start(transport, False, False, 0)
        box.pack_start(Gtk.Separator(), False, False, 0)
        box.pack_start(self.wave, True, True, 0)
        box.pack_start(Gtk.Separator(), False, False, 0)
        box.pack_start(grid, False, False, 0)
        self.status_sep = Gtk.Separator()
        box.pack_start(self.status_sep, False, False, 0)
        box.pack_start(self.status_box, False, False, 0)
        self.add(box)
        self.set_status("Готово")

        targets = [Gtk.TargetEntry.new(n, 0, 100 + i) for i, n in enumerate(DROP_TARGETS)]
        self.drag_dest_set(Gtk.DestDefaults.ALL, targets, Gdk.DragAction.COPY | Gdk.DragAction.MOVE
                           | Gdk.DragAction.LINK)
        self.connect("drag-data-received", self.on_drop)
        self.connect("drag-motion", self._dbg_motion)
        self.connect("drag-drop", self._dbg_drop)
        self.connect("key-press-event", self.on_key)
        self.connect("destroy", lambda *_: self.player.set_state(Gst.State.NULL))
        self.show_all()
        self.progress.hide()
        self.status_box.hide()
        self.status_sep.hide()

    def on_key(self, _w, e):
        ctrl = bool(e.state & Gdk.ModifierType.CONTROL_MASK)
        k = Gdk.keyval_name(e.keyval) or ""
        if ctrl and k.lower() in ("o", "cyrillic_shcha"):
            self.open_dialog()
            return True
        if ctrl and k.lower() in ("s", "cyrillic_yeru"):
            self.save()
            return True
        if ctrl:
            return False
        if isinstance(self.get_focus(), Gtk.Editable):
            return False
        if k == "space":
            self.toggle_play()
        elif k == "bracketleft":
            if self.path and self.wave.cursor < self.wave.end - 0.01:
                self.wave.start = self.wave.cursor
                self.markers_changed()
                self.wave.queue_draw()
        elif k == "bracketright":
            if self.path and self.wave.cursor > self.wave.start + 0.01:
                self.wave.end = self.wave.cursor
                self.markers_changed()
                self.wave.queue_draw()
        elif k == "Home":
            self.to_start()
        else:
            return False
        return True

    def to_start(self):
        if not self.path:
            return
        self.wave.cursor = self.wave.start
        self.seek(self.wave.start)
        self.update_time()
        self.wave.queue_draw()

    def update_time(self):
        self.time_lbl.set_text(f"{fmt(self.wave.cursor)} / {fmt(self.wave.duration)}")

    def set_playing(self, v):
        self.playing = v
        self.play_btn.set_image(Gtk.Image.new_from_icon_name(
            "media-playback-pause-symbolic" if v else "media-playback-start-symbolic", Gtk.IconSize.BUTTON))

    # drag & drop
    def _dbg_motion(self, _w, ctx, x, y, time):
        if not getattr(self, "_dbg_seen", False):
            self._dbg_seen = True
            print("[drag-motion] targets:", [a.name() for a in ctx.list_targets()], file=sys.stderr, flush=True)
        return False

    def _dbg_drop(self, _w, ctx, x, y, time):
        print("[drag-drop] targets:", [a.name() for a in ctx.list_targets()], file=sys.stderr, flush=True)
        self._dbg_seen = False
        return False

    def on_drop(self, _w, ctx, x, y, data, info, time):
        try:
            offered = [a.name() for a in ctx.list_targets()]
        except Exception:
            offered = []
        uris = data.get_uris() if data is not None else None
        try:
            raw = bytes(data.get_data() or b"").decode("utf-8", "replace")
        except Exception:
            raw = ""
        text = data.get_text() if data is not None else None
        print("[drop] offered targets: %s" % offered[:30], file=sys.stderr)
        print("[drop] uris: %r" % (str(uris)[:500],), file=sys.stderr)
        print("[drop] raw: %r" % (raw[:500],), file=sys.stderr)
        print("[drop] text: %r" % ((text or "")[:500],), file=sys.stderr)
        paths = uris_to_paths(uris) or uris_to_paths(raw) or uris_to_paths(text)
        Gtk.drag_finish(ctx, bool(paths), False, time)
        if paths:
            self.load(str(paths[0]))
        else:
            self.set_status(NO_FILE_MSG, True)

    def open_dialog(self):
        dlg = Gtk.FileChooserNative.new("Открыть", self, Gtk.FileChooserAction.OPEN, None, None)
        flt = Gtk.FileFilter()
        flt.set_name("Audio")
        for e in EXTS:
            flt.add_pattern("*" + e)
            flt.add_pattern("*" + e.upper())
        dlg.add_filter(flt)
        if dlg.run() == Gtk.ResponseType.ACCEPT:
            self.load(dlg.get_filename())
        dlg.destroy()

    def set_status(self, text, err=False):
        ctx = self.status.get_style_context()
        ctx.remove_class("error")
        ctx.remove_class("dim-label")
        ctx.add_class("error" if err else "dim-label")
        self.status.set_markup('<span size="small">%s</span>' % GLib.markup_escape_text(text))
        self.status.show()
        self.progress.hide()
        # полоса статуса видна только при ошибке
        self.status_box.set_visible(bool(err))
        self.status_sep.set_visible(bool(err))

    # load
    def load(self, path):
        self.set_status("Загрузка…")

        def work():
            try:
                res = audio.load_peaks(path)
                GLib.idle_add(self.loaded, path, res, None)
            except Exception as ex:
                GLib.idle_add(self.loaded, path, None, str(ex))
        threading.Thread(target=work, daemon=True).start()

    def loaded(self, path, res, err):
        if err:
            print("[load] %s: %s" % (path, str(err)[:500]), file=sys.stderr)
            self.set_status(f"Не удалось прочитать как аудио: {os.path.basename(path)}", True)
            return False
        samples, dur = res
        self.path = path
        self.wave.set_data(samples, dur)
        self.player.set_state(Gst.State.NULL)
        self.player.set_property("uri", Gio.File.new_for_path(path).get_uri())
        self.player.set_state(Gst.State.PAUSED)
        self.set_playing(False)
        self.hb.set_title(os.path.basename(path))
        self.hb.set_subtitle(fmt(dur))
        self.fades_toggled()
        self.update_time()
        self.set_status(f"Загружено: {path}")
        return False

    # sync
    def markers_changed(self):
        self.wave.clamp_fades()

    def fades_toggled(self):
        w = self.wave
        w.fin_on, w.fout_on = self.c_fin.get_active(), self.c_fout.get_active()
        total = max(0.0, w.end - w.start)
        for on, attr in ((w.fin_on, "fade_in"), (w.fout_on, "fade_out")):
            if on and getattr(w, attr) <= 0:
                setattr(w, attr, min(2.0, total / 2))
        w.clamp_fades()
        w.queue_draw()

    # playback
    def seek(self, t):
        self.player.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                int(t * Gst.SECOND))

    def position(self):
        ok, pos = self.player.query_position(Gst.Format.TIME)
        return pos / Gst.SECOND if ok else None

    def toggle_play(self):
        if not self.path:
            return
        if self.playing:
            self.player.set_state(Gst.State.PAUSED)
            self.set_playing(False)
            return
        pos = self.position() or 0.0
        if not (self.wave.start <= pos < self.wave.end - 0.02):
            self.seek(self.wave.start)
        self.player.set_state(Gst.State.PLAYING)
        self.set_playing(True)

    def on_seek(self, t):
        if self.path:
            self.seek(t)
            self.update_time()

    def apply_volume(self, t=None):
        if t is None or not self.playing:
            g = audio.fade_gain(0, 0, 1, 0, 0, 0.0)
        else:
            w = self.wave
            g = audio.fade_gain(t, w.start, w.end, w.eff_in(), w.eff_out(), 0.0)
        self.player.set_property("volume", g)

    def tick(self):
        if self.path and not self.playing:
            self.apply_volume()
        if self.path and self.playing:
            t = self.position()
            if t is not None:
                self.wave.cursor = t
                self.wave.queue_draw()
                self.update_time()
                self.apply_volume(t)
                if t >= self.wave.end:
                    self.player.set_state(Gst.State.PAUSED)
                    self.set_playing(False)
                    self.seek(self.wave.end)
        return True

    # export
    def save(self):
        if not self.path or self.exporting:
            return
        dlg = Gtk.FileChooserNative.new("Сохранить как", self, Gtk.FileChooserAction.SAVE, None, None)
        dlg.set_do_overwrite_confirmation(True)
        dlg.set_current_name(Path(self.path).stem + "_cut.mp3")
        flt = Gtk.FileFilter()
        flt.set_name("MP3")
        flt.add_pattern("*.mp3")
        dlg.add_filter(flt)
        dst = dlg.get_filename() if dlg.run() == Gtk.ResponseType.ACCEPT else None
        dlg.destroy()
        if dst:
            self.start_export(dst)

    def start_export(self, dst):
        if not dst.lower().endswith(".mp3"):
            dst += ".mp3"
        args = dict(
            src=self.path, dst=dst, start=self.wave.start, end=self.wave.end,
            fade_in=self.wave.eff_in(), fade_out=self.wave.eff_out(),
            gain_db=0.0, normalize=False,
            speed=1.0, bitrate=BITRATE)
        self.exporting = True
        self.save_btn.set_sensitive(False)
        self.status.hide()
        self.status_box.show()
        self.status_sep.show()
        self.progress.show()
        self._pulse_id = GLib.timeout_add(80, lambda: (self.progress.pulse(), True)[1])

        def work():
            try:
                audio.export(**args)
                GLib.idle_add(self.export_done, "")
            except Exception as ex:
                GLib.idle_add(self.export_done, str(ex))
        t = threading.Thread(target=work, daemon=True)
        t.start()
        self._export_thread = t

    def export_done(self, err):
        self.exporting = False
        if self._pulse_id:
            GLib.source_remove(self._pulse_id)
            self._pulse_id = None
        self.save_btn.set_sensitive(True)
        self.set_status(f"Ошибка экспорта: {err}" if err else "Сохранено", bool(err))
        return False


def main():
    # Gtk.Application не принимает id без точки, поэтому plain Window:
    # prgname/wmclass = "mp3cut" матчится с mp3cut.desktop (StartupWMClass=mp3cut)
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("mp3cut")
    Gtk.Window.set_default_icon_from_file(os.path.join(HERE, "icon.svg"))
    w = Window()
    w.connect("destroy", Gtk.main_quit)
    if len(sys.argv) > 1:
        arg = uris_to_paths([sys.argv[1]]) or ([Path(sys.argv[1])] if os.path.isfile(sys.argv[1]) else [])
        if arg:
            w.load(str(arg[0]))
    Gtk.main()


if __name__ == "__main__":
    main()
