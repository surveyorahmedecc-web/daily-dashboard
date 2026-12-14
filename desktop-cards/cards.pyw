"""أوراق مهامي — every open task becomes a playing card on the Windows desktop.

Click a card: it flies away and the task is marked done (and synced, so the
phone sees it too). Drag a card to move it. The deck card (bottom corner)
refreshes on click; right-click it for the menu.

Data: the same mahami-data.json in the private GitHub repository that the
web app syncs with. The token is stored encrypted for this Windows user
(DPAPI) in %APPDATA%\\mahami-cards\\config.json.
"""
import base64
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import json
import os
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import winreg
from tkinter import messagebox, simpledialog

import arabic_reshaper
from bidi.algorithm import get_display
from PIL import Image, ImageDraw, ImageFont, ImageTk

APP_DIR = os.path.join(os.environ.get("APPDATA", "."), "mahami-cards")
CFG_PATH = os.path.join(APP_DIR, "config.json")
API = "https://api.github.com"
FILE = "mahami-data.json"
POLL_MS = 30_000
GATHER_MS = 45_000          # spread cards gather back after 45 s without a click
KEY_COLOR = "#ff00fe"          # transparent around the rounded corners
FONTS = "C:/Windows/Fonts/"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

# ------------------------------------------------------------------ DPAPI
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    inb = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(inb), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        if cfg.get("token_enc"):
            cfg["token"] = _dpapi(base64.b64decode(cfg["token_enc"]), False).decode()
        return cfg
    except (OSError, ValueError):
        return {}


def save_cfg(cfg):
    os.makedirs(APP_DIR, exist_ok=True)
    out = {k: v for k, v in cfg.items() if k != "token"}
    if cfg.get("token"):
        out["token_enc"] = base64.b64encode(_dpapi(cfg["token"].encode(), True)).decode()
    tmp = CFG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CFG_PATH)

# ------------------------------------------------------------- data + merge
# Same rules as the web app: every record has u (ms); newest wins; per-day
# ticks of a recurring task, goal steps and subscriptions merge on their own.
now_ms = lambda: int(time.time() * 1000)


def _merge_map(a, b, fn):
    a, b = a or {}, b or {}
    return {k: (b[k] if k not in a else a[k] if k not in b else fn(a[k], b[k])) for k in {*a, *b}}


_lww = lambda x, y: y if (y.get("u") or 0) > (x.get("u") or 0) else x
_lww_pair = lambda x, y: y if (y[1] or 0) > (x[1] or 0) else x


def merge(A, B):
    return {
        "v": 2,
        "tasks": _merge_map(A.get("tasks"), B.get("tasks"), _lww),
        "recurring": _merge_map(A.get("recurring"), B.get("recurring"), lambda x, y: {
            **_lww(x, y), "doneOn": _merge_map(x.get("doneOn"), y.get("doneOn"), _lww_pair),
            "skip": _merge_map(x.get("skip"), y.get("skip"), _lww_pair)}),
        "goals": _merge_map(A.get("goals"), B.get("goals"), lambda x, y: {
            **_lww(x, y), "steps": _merge_map(x.get("steps"), y.get("steps"), _lww)}),
        "subs": _merge_map(A.get("subs"), B.get("subs"), _lww),
        "prefs": _lww(A.get("prefs") or {"u": 0}, B.get("prefs") or {"u": 0}),
    }


canon = lambda o: json.dumps(o, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
live = lambda m: [x for x in (m or {}).values() if not x.get("del")]
today = lambda: dt.date.today().isoformat()


def scheduled(r, ds):
    if r.get("del") or ds < r.get("from", "") or (r.get("until") and ds >= r["until"]):
        return False
    days = r.get("days") or []
    if days and len(days) < 7 and (dt.date.fromisoformat(ds).weekday() + 1) % 7 not in days:
        return False
    return not ((r.get("skip") or {}).get(ds) or [0])[0]


def rec_done(r, ds):
    return bool(((r.get("doneOn") or {}).get(ds) or [0])[0])


def open_cards(D):
    """Cards to show: today's and overdue tasks, today's recurring ones, the undated list."""
    t = today()
    out = []
    for x in live(D.get("tasks")):
        if x.get("done"):
            continue
        day = x.get("day")
        if not day:
            out.append(("t:" + x["id"], x["title"], x.get("pr", "mid"), "inbox"))
        elif day <= t:
            out.append(("t:" + x["id"], x["title"], x.get("pr", "mid"), "today" if day == t else "late"))
    for r in live(D.get("recurring")):
        if scheduled(r, t) and not rec_done(r, t):
            out.append((f"r:{r['id']}:{t}", r["title"], r.get("pr", "mid"), "rec"))
    order = {"high": 0, "mid": 1, "low": 2}
    out.sort(key=lambda c: (order.get(c[2], 1), c[3] != "late", c[0]))
    return out


def mark_done(D, key):
    ms, t = now_ms(), today()
    if key.startswith("t:"):
        x = D["tasks"].get(key[2:])
        if x:
            x.update(done=True, doneAt=ms, u=ms)
            if not x.get("day"):
                x["day"] = t           # an undated task is recorded on the day it was done
    elif key.startswith("r:"):
        _, rid, ds = key.split(":")
        r = D["recurring"].get(rid)
        if r:
            r.setdefault("doneOn", {})[ds] = [1, ms]

# ------------------------------------------------------------------ GitHub
class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.data = cfg.get("cache") or {"v": 2, "tasks": {}, "recurring": {}, "goals": {}, "subs": {}, "prefs": {"u": 0}}
        self.error = ""

    def _req(self, path, method="GET", body=None):
        req = urllib.request.Request(API + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer " + self.cfg["token"],
                                              "Accept": "application/vnd.github+json",
                                              "X-GitHub-Api-Version": "2022-11-28",
                                              "User-Agent": "mahami-cards"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                # fine-grained tokens: GitHub says when this one expires, e.g. "2027-12-12 13:00:00 UTC"
                self.token_exp = r.headers.get("github-authentication-token-expiration") or getattr(self, "token_exp", None)
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {}
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}          # no network (e.g. right after Windows starts): try again next round

    def note_token_exp(self):
        """Keep the sync token's expiry in the shared data, so the reminders can warn before it runs out."""
        exp = getattr(self, "token_exp", None)
        prefs = self.data.get("prefs") or {"u": 0}
        if exp and prefs.get("tokenExp") != exp:
            self.data["prefs"] = {**prefs, "tokenExp": exp, "u": now_ms()}

    def _path(self):
        return f"/repos/{self.cfg['owner']}/{self.cfg['repo']}/contents/{FILE}"

    def sync(self):
        """Pull, merge with local, push if different. Safe to call from a thread."""
        with self.lock:
            for _ in range(4):
                st, j = self._req(self._path())
                if st == 404:
                    remote, sha = None, None
                elif st == 200:
                    remote, sha = json.loads(base64.b64decode(j["content"]).decode("utf-8")), j["sha"]
                else:
                    self.error = {0: "مفيش اتصال بالإنترنت", 401: "التوكن غير صالح أو انتهت صلاحيته",
                                  403: "التوكن لا يملك صلاحية Contents على المستودع"}.get(st, f"خطأ من GitHub ({st})")
                    return False
                merged = merge(self.data, remote) if remote else self.data
                self.data = merged
                self.note_token_exp()
                merged = self.data
                if remote and canon(merged) == canon(remote):
                    break
                body = {"message": "sync (desktop cards)",
                        "content": base64.b64encode(json.dumps(merged, ensure_ascii=False).encode()).decode()}
                if sha:
                    body["sha"] = sha
                st, _ = self._req(self._path(), "PUT", body)
                if st in (200, 201):
                    break
                if st not in (409, 422):
                    self.error = f"تعذّر الحفظ ({st})"
                    return False
            self.error = ""
            self.cfg["cache"] = self.data
            return True

# ----------------------------------------------------------------- drawing
def font(name, size):
    try:
        return ImageFont.truetype(FONTS + name, size)
    except OSError:
        return ImageFont.truetype(FONTS + "tahoma.ttf", size)


def ar(text):
    return get_display(arabic_reshaper.reshape(text))


SUITS = {"high": ("♥", (200, 30, 45)), "mid": ("♦", (205, 70, 20)), "low": ("♠", (25, 30, 35)), "rec": ("♣", (15, 105, 95))}
RANKS = {"high": "A", "mid": "K", "low": "Q", "rec": "J"}
FOOT = {"inbox": "من قائمتك", "today": "اليوم", "late": "متأخرة", "rec": "متكررة"}


def wrap(text, fnt, width, max_lines=5):
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if fnt.getlength(ar(trial)) <= width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip() + "…"
    return lines


def draw_card(title, pr, kind, s):
    W, H, R = int(150 * s), int(210 * s), int(12 * s)
    suit_key = "rec" if kind == "rec" else pr
    sym, color = SUITS.get(suit_key, SUITS["mid"])
    img = Image.new("RGB", (W, H), KEY_COLOR)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, W - 1, H - 1], R, fill=(252, 251, 247), outline=(190, 186, 176), width=max(1, int(s)))
    d.rounded_rectangle([int(5 * s), int(5 * s), W - 1 - int(5 * s), H - 1 - int(5 * s)], int(8 * s),
                        outline=tuple(min(255, c + 150) for c in color), width=max(1, int(s)))
    rank_f, suit_f, big_f = font("segoeuib.ttf", int(20 * s)), font("seguisym.ttf", int(18 * s)), font("seguisym.ttf", int(64 * s))
    rank = RANKS.get(suit_key, "K")
    # corners: top-right and bottom-left (reads right to left)
    d.text((W - int(12 * s), int(8 * s)), rank, font=rank_f, fill=color, anchor="ra")
    d.text((W - int(13 * s), int(32 * s)), sym, font=suit_f, fill=color, anchor="ra")
    d.text((int(12 * s), H - int(8 * s)), rank, font=rank_f, fill=color, anchor="ld")
    d.text((int(13 * s), H - int(32 * s)), sym, font=suit_f, fill=color, anchor="ld")
    # faint big suit
    ghost = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(ghost).text((W // 2, H // 2), sym, font=big_f, fill=color + (28,), anchor="mm")
    img.paste(ghost, (0, 0), ghost)
    d = ImageDraw.Draw(img)
    # title
    tf = font("segoeuib.ttf", int(15 * s))
    lines = wrap(title, tf, W - int(34 * s))
    lh = int(21 * s)
    y = H // 2 - (len(lines) * lh) // 2
    for ln in lines:
        d.text((W // 2, y + lh // 2), ar(ln), font=tf, fill=(28, 30, 32), anchor="mm")
        y += lh
    ff = font("segoeui.ttf", int(10 * s))
    d.text((W // 2, H - int(17 * s)), ar(FOOT[kind]), font=ff, fill=(120, 116, 108), anchor="mm")
    return img


def draw_back(s, count, err):
    W, H, R = int(150 * s), int(210 * s), int(12 * s)
    img = Image.new("RGB", (W, H), KEY_COLOR)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, W - 1, H - 1], R, fill=(15, 118, 110), outline=(10, 80, 75), width=max(1, int(s)))
    m = int(7 * s)
    d.rounded_rectangle([m, m, W - 1 - m, H - 1 - m], int(6 * s), outline=(150, 220, 210), width=max(1, int(s)))
    for i in range(-H, W + H, int(12 * s)):   # lattice
        d.line([(i, m), (i + H, H - m)], fill=(25, 135, 126), width=1)
        d.line([(i, H - m), (i + H, m)], fill=(25, 135, 126), width=1)
    d.rounded_rectangle([int(30 * s), int(62 * s), W - int(30 * s), int(148 * s)], int(10 * s), fill=(252, 251, 247))
    d.text((W // 2, int(92 * s)), str(count), font=font("segoeuib.ttf", int(32 * s)), fill=(15, 118, 110), anchor="mm")
    d.text((W // 2, int(128 * s)), ar("⚠ خطأ" if err else "مهمة"), font=font("segoeui.ttf", int(13 * s)),
           fill=(180, 35, 24) if err else (90, 90, 90), anchor="mm")
    return img

# --------------------------------------------------------------------- app
class Card:
    def __init__(self, app, key, img, x, y, on_click, on_move, tip=""):
        self.app, self.key = app, key
        self.win = w = tk.Toplevel(app.root)
        w.overrideredirect(True)
        w.attributes("-transparentcolor", KEY_COLOR)
        w.attributes("-alpha", 0.0)
        w.configure(bg=KEY_COLOR)
        self.photo = ImageTk.PhotoImage(img)
        lbl = tk.Label(w, image=self.photo, bg=KEY_COLOR, bd=0, cursor="hand2")
        lbl.pack()
        w.geometry(f"+{x}+{y}")
        self.on_click, self.on_move = on_click, on_move
        self._press = None
        lbl.bind("<ButtonPress-1>", self._down)
        lbl.bind("<B1-Motion>", self._drag)
        lbl.bind("<ButtonRelease-1>", self._up)
        self.label = lbl
        self._anim = None
        w.update_idletasks()
        self.to_bottom()
        self._fade_in(0)

    def to_bottom(self):
        """Sit under every open window, on the desktop, without taking focus."""
        try:
            self.win.attributes("-topmost", False)
            hwnd = int(self.win.frame(), 16)
            ctypes.windll.user32.SetWindowPos(hwnd, 1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # HWND_BOTTOM; NOSIZE|NOMOVE|NOACTIVATE
        except (tk.TclError, ValueError, OSError):
            pass

    def to_top(self):
        try:
            self.win.attributes("-topmost", True)
            self.win.lift()
        except tk.TclError:
            pass

    def move_to(self, x, y, frames=12, delay=0):
        """Glide to (x, y) with ease-out."""
        if self._anim:
            self.win.after_cancel(self._anim)
        try:
            x0, y0 = self.win.winfo_x(), self.win.winfo_y()
        except tk.TclError:
            return
        if (x0, y0) == (x, y):
            return

        def step(i):
            t = 1 - (1 - i / frames) ** 3
            try:
                self.win.geometry(f"+{int(x0 + (x - x0) * t)}+{int(y0 + (y - y0) * t)}")
            except tk.TclError:
                return
            self._anim = self.win.after(16, step, i + 1) if i < frames else None
        self._anim = self.win.after(delay, step, 1)

    def _fade_in(self, i):
        if i <= 10:
            self.win.attributes("-alpha", i / 10)
            self.win.after(25, self._fade_in, i + 1)

    def _down(self, e):
        self._press = (e.x_root, e.y_root, self.win.winfo_x(), self.win.winfo_y(), False)
        self.win.lift()

    def _drag(self, e):
        if not self._press or not self.on_move:     # task cards are not dragged, only the deck
            return
        x0, y0, wx, wy, moved = self._press
        dx, dy = e.x_root - x0, e.y_root - y0
        if moved or abs(dx) + abs(dy) > 6:
            self._press = (x0, y0, wx, wy, True)
            self.win.geometry(f"+{wx + dx}+{wy + dy}")

    def _up(self, e):
        if not self._press:
            return
        moved = self._press[4]
        self._press = None
        if moved:
            self.on_move(self.key, self.win.winfo_x(), self.win.winfo_y())
        else:
            self.on_click(self)

    def fly_away(self, done_cb=None):
        x, y = self.win.winfo_x(), self.win.winfo_y()

        def step(i):
            if i > 14:
                self.win.destroy()
                if done_cb:
                    done_cb()
                return
            self.win.geometry(f"+{x + int(i * i * 1.2)}+{y - i * 14}")
            self.win.attributes("-alpha", max(0.0, 1 - i / 14))
            self.win.after(18, step, i + 1)
        step(0)

    def destroy(self):
        try:
            self.win.destroy()
        except tk.TclError:
            pass


class App:
    def __init__(self):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
        self.root = tk.Tk()
        self.root.withdraw()
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96)
        self.cfg = load_cfg()
        if not self.cfg.get("token") and not self.setup():
            self.root.destroy()
            sys.exit(0)
        self.store = Store(self.cfg)
        self.cards = {}
        self.deck = None
        self.busy = False
        self.spread = False
        self.render()
        self.root.after(200, self.refresh)

    # ---- setup
    def _front(self, on):
        """The root window is hidden, so dialogs would open behind other apps: hold a tiny topmost parent."""
        if on:
            self.root.deiconify()
            self.root.geometry("1x1+0+0")
            self.root.attributes("-topmost", True)
            self.root.lift()
            self.root.focus_force()
        else:
            self.root.attributes("-topmost", False)
            self.root.withdraw()

    def setup(self):
        self._front(True)
        try:
            return self._setup()
        finally:
            self._front(False)

    def ask_token(self):
        """Token dialog with a Paste button: Tk's Ctrl+V does nothing under an Arabic keyboard layout."""
        res = {"v": None}
        d = tk.Toplevel(self.root)
        d.title("أوراق مهامي")
        d.attributes("-topmost", True)
        d.resizable(False, False)
        tk.Label(d, text="انسخ توكن المزامنة (github_pat_…) واضغط «لصق»\n"
                         "هيتحفظ متشفّر لحساب الويندوز بتاعك بس.", justify="right", padx=16, pady=10).pack()
        var = tk.StringVar()
        ent = tk.Entry(d, textvariable=var, show="•", width=42)
        ent.pack(padx=16)
        status = tk.Label(d, text="", fg="#0f766e")
        status.pack()

        def paste(*_):
            try:
                var.set(self.root.clipboard_get().strip())
                ok = var.get().startswith(("github_pat_", "ghp_"))
                status.config(text="✓ اتلصق" if ok else "⚠ اللي في الحافظة مش توكن", fg="#0f766e" if ok else "#b42318")
            except tk.TclError:
                status.config(text="⚠ الحافظة فاضية", fg="#b42318")
            return "break"

        def done(v):
            res["v"] = v
            d.destroy()
        ent.bind("<Control-KeyPress>", lambda e: paste() if e.keycode == 86 else None)   # V key, any layout
        ent.bind("<Shift-Insert>", paste)
        ent.bind("<Return>", lambda e: done(var.get()))
        row = tk.Frame(d, pady=10)
        row.pack()
        tk.Button(row, text="📋 لصق", width=10, command=paste).pack(side="right", padx=4)
        tk.Button(row, text="حفظ", width=10, command=lambda: done(var.get())).pack(side="right", padx=4)
        tk.Button(row, text="إلغاء", width=10, command=lambda: done(None)).pack(side="right", padx=4)
        d.protocol("WM_DELETE_WINDOW", lambda: done(None))
        d.update_idletasks()
        sw, sh = d.winfo_screenwidth(), d.winfo_screenheight()
        d.geometry(f"+{(sw - d.winfo_width()) // 2}+{(sh - d.winfo_height()) // 3}")
        d.lift()
        d.focus_force()
        ent.focus_set()
        try:
            if self.root.clipboard_get().strip().startswith(("github_pat_", "ghp_")):
                paste()                              # token already copied: fill it in
        except tk.TclError:
            pass
        self.root.wait_window(d)
        return res["v"]

    def _setup(self):
        p = self.root
        token = self.ask_token()
        if not token:
            return False
        token = token.strip()
        cfg = {"token": token, "repo": "mahami-data", "pos": {}}
        try:
            req = urllib.request.Request(API + "/user", headers={"Authorization": "Bearer " + token, "User-Agent": "mahami-cards"})
            with urllib.request.urlopen(req, timeout=20) as r:
                cfg["owner"] = json.loads(r.read())["login"]
        except Exception:
            messagebox.showerror("أوراق مهامي", "التوكن غير صالح أو مفيش إنترنت.", parent=p)
            return False
        self.cfg = cfg
        save_cfg(cfg)
        return True

    # ---- layout
    def screen(self):
        return self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def slot(self, i, n):
        """Spot of the i-th of n spread cards: rows centred on the screen, right to left."""
        sw, sh = self.screen()
        s = self.scale
        cw, ch, gap = int(150 * s), int(210 * s), int(16 * s)
        per_row = max(1, min(n, (sw - int(80 * s)) // (cw + gap)))
        rows = -(-n // per_row)
        r, c = divmod(i, per_row)
        in_row = min(per_row, n - r * per_row)
        row_w = in_row * cw + (in_row - 1) * gap
        top = max(int(20 * s), (sh - int(60 * s) - rows * ch - (rows - 1) * gap) // 2)
        return (sw + row_w) // 2 - (c + 1) * cw - c * gap, top + r * (ch + gap)

    def deck_pos(self):
        sw, sh = self.screen()
        s = self.scale
        return tuple(self.cfg.get("deck") or (sw - int(150 * s) - int(30 * s), sh - int(210 * s) - int(70 * s)))

    def pile_pos(self, i):
        """Stacked under the deck, each card peeking out a little more up-left."""
        dx, dy = self.deck_pos()
        off = (min(i, 5) + 1) * int(4 * self.scale)
        return dx - off, dy - off

    def order(self):
        return [k for k, *_ in open_cards(self.store.data) if k in self.cards]

    def layout(self):
        keys = self.order()
        if self.spread and keys:
            for i, k in enumerate(keys):
                c = self.cards[k]
                c.to_top()
                c.move_to(*self.slot(i, len(keys)), delay=i * 35)
            self.deck.to_top()
        else:
            self.spread = False
            for i, k in enumerate(keys):
                self.cards[k].move_to(*self.pile_pos(i), delay=(len(keys) - i) * 25)
            self.root.after(len(keys) * 25 + 260, self.restack)

    def restack(self):
        """Back on the desktop: deck on top, then the cards under it."""
        if self.spread:
            return
        self.deck.to_bottom()
        for k in self.order():
            self.cards[k].to_bottom()

    # ---- render
    def render(self):
        want = open_cards(self.store.data)
        keys = {k for k, *_ in want}
        for k in list(self.cards):
            if k not in keys:
                self.cards.pop(k).fly_away()       # done on another device
        self.draw_deck(len(want))
        dx, dy = self.deck_pos()
        for k, title, pr, kind in want:
            if k not in self.cards:
                self.cards[k] = Card(self, k, draw_card(title, pr, kind, self.scale), dx, dy, self.card_click, None)
        self.layout()

    def draw_deck(self, n):
        img = draw_back(self.scale, n, bool(self.store.error))
        if self.deck:
            self.deck.photo = ImageTk.PhotoImage(img)
            self.deck.label.configure(image=self.deck.photo)
            return
        self.deck = Card(self, "__deck", img, *self.deck_pos(), lambda c: self.toggle(), self.moved_deck)
        self.deck.label.bind("<Button-3>", self.menu)

    # ---- actions
    def toggle(self):
        self.spread = not self.spread and bool(self.cards)
        self.layout()
        self.touch()
        if self.spread:
            self.refresh()

    def touch(self):
        """Spread cards gather back by themselves after a while without clicks."""
        if getattr(self, "_gather", None):
            self.root.after_cancel(self._gather)
            self._gather = None
        if self.spread:
            self._gather = self.root.after(GATHER_MS, self.gather)

    def gather(self):
        self._gather = None
        if self.spread:
            self.spread = False
            self.layout()

    def card_click(self, card):
        if not self.spread:          # a click on the pile spreads it
            self.toggle()
            return
        mark_done(self.store.data, card.key)
        self.cards.pop(card.key, None)
        card.fly_away()
        self.draw_deck(len(open_cards(self.store.data)))
        if not self.cards:
            self.gather()
        else:
            self.touch()
        self.refresh()

    def moved_deck(self, key, x, y):
        self.cfg["deck"] = [x, y]
        save_cfg(self.cfg)
        self.layout()

    def refresh(self):
        if self.busy:
            self.root.after(1500, self.refresh)
            return
        self.busy = True

        def work():
            try:
                self.store.sync()
            except Exception as e:            # never leave "busy" stuck: the next round must run
                self.store.error = "خطأ في المزامنة"
                with open(os.path.join(APP_DIR, "error.log"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + repr(e) + "\n")
            finally:
                self.root.after(0, self.after_sync)
        threading.Thread(target=work, daemon=True).start()

    def after_sync(self):
        self.busy = False
        self.cfg.pop("pos", None)
        save_cfg(self.cfg)
        self.render()
        if hasattr(self, "_poll"):
            self.root.after_cancel(self._poll)
        self._poll = self.root.after(POLL_MS, self.refresh)

    def menu(self, e):
        m = tk.Menu(self.root, tearoff=0)
        if self.store.error:
            m.add_command(label="⚠ " + self.store.error, state="disabled")
            m.add_separator()
        exp = getattr(self.store, "token_exp", None)
        if exp:
            m.add_command(label="🔑 التوكن بيخلص يوم " + exp[:10], state="disabled")
            m.add_separator()
        m.add_command(label="تحديث الآن", command=self.refresh)
        m.add_command(label="لمّ الأوراق" if self.spread else "فرد الأوراق", command=self.toggle)
        m.add_command(label="رجّع الكومة لمكانها", command=lambda: (self.cfg.pop("deck", None), self.deck.move_to(*self.deck_pos()), self.layout()))
        m.add_command(label=("✓ " if startup_on() else "") + "تشغيل مع الويندوز", command=toggle_startup)
        m.add_command(label="تغيير التوكن", command=self.change_token)
        m.add_separator()
        m.add_command(label="خروج", command=self.quit)
        m.tk_popup(e.x_root, e.y_root)

    def change_token(self):
        if self.setup():
            self.store.cfg = self.cfg
            self.refresh()

    def quit(self):
        save_cfg(self.cfg)
        self.root.destroy()


def _launch_cmd():
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pyw}" "{os.path.abspath(__file__)}"'


def startup_on():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "MahamiCards")
            return True
    except OSError:
        return False


def toggle_startup():
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if startup_on():
            winreg.DeleteValue(k, "MahamiCards")
        else:
            winreg.SetValueEx(k, "MahamiCards", 0, winreg.REG_SZ, _launch_cmd())


if __name__ == "__main__":
    if "--preview" in sys.argv:   # write sample card images, for checking the drawing
        out = sys.argv[sys.argv.index("--preview") + 1]
        samples = [("اتصل بالمقاول بخصوص المناسيب", "high", "inbox"), ("رياضة ٣٠ دقيقة", "mid", "rec"),
                   ("مراجعة ملف النقاط ورفعه على السيفل ثري دي قبل الاجتماع", "low", "late"), ("Total station check", "mid", "today")]
        for i, (t, p, k) in enumerate(samples):
            draw_card(t, p, k, 2).save(os.path.join(out, f"card{i}.png"))
        draw_back(2, 7, False).save(os.path.join(out, "deck.png"))
        sys.exit(0)
    if "--demo" in sys.argv:      # no network: sample data, clicks the first card itself, then quits
        t = today()
        demo = {"v": 2, "subs": {}, "prefs": {"u": 0}, "goals": {}, "recurring": {
            "r1": {"id": "r1", "title": "رياضة ٣٠ دقيقة", "pr": "mid", "from": t, "days": [], "doneOn": {}, "skip": {}, "u": 1}},
            "tasks": {"a": {"id": "a", "day": None, "inbox": 1, "title": "اتصل بالمقاول بخصوص المناسيب", "pr": "high", "u": 1},
                      "b": {"id": "b", "day": t, "title": "مراجعة ملف النقاط", "pr": "low", "u": 1},
                      "c": {"id": "c", "day": t, "title": "تصوير حلقة اليوتيوب", "pr": "mid", "u": 1}}}
        Store.sync = lambda self: True
        load_cfg = lambda: {"token": "demo", "owner": "demo", "repo": "demo", "cache": demo, "pos": {}}
        save_cfg = lambda cfg: None
        app = App()
        app.root.after(1500, lambda: print("pile:", {k: (c.win.winfo_x(), c.win.winfo_y()) for k, c in app.cards.items()}, flush=True))
        app.root.after(2000, app.toggle)
        app.root.after(3000, lambda: print("spread:", app.spread, {k: (c.win.winfo_x(), c.win.winfo_y()) for k, c in app.cards.items()}, flush=True))
        app.root.after(3200, lambda: app.card_click(app.cards["t:a"]))
        app.root.after(3300, lambda: print("done flag:", app.store.data["tasks"]["a"].get("done"), "left:", sorted(app.cards), flush=True))
        app.root.after(3600, app.gather)
        app.root.after(4600, lambda: print("gathered:", app.spread, {k: (c.win.winfo_x(), c.win.winfo_y()) for k, c in app.cards.items()}, flush=True))
        app.root.after(5000, app.root.destroy)
        app.root.mainloop()
        sys.exit(0)
    # pythonw has no console: keep any crash in %APPDATA%\mahami-cards\error.log
    import traceback
    os.makedirs(APP_DIR, exist_ok=True)
    try:
        App().root.mainloop()
    except SystemExit:
        raise
    except BaseException:
        with open(os.path.join(APP_DIR, "error.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + traceback.format_exc() + "\n")
        raise
