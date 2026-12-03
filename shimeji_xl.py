#!/usr/bin/env python3
"""
Shimeji XL 4 - desktop pets for Windows (pygame + Win32).

You start in the box. It shows the selected character; pick one, send it out
onto your desktop, and repeat to get as many shimejis as you like.

In the box (click it once so it has focus)
    Left / Right    switch character (the Cat is always first)
    Enter or E      send the character out onto the desktop
    J               sprite maker: import your own images or draw a pet
    Delete          remove a custom character (press twice)
    P               shove the box          C   toggle cursor play
    S               toggle pets interacting (applies to pets you send out next)
    Esc             quit everything

On the desktop
    drag            pick a pet up and throw it
    click           pet it (it hops and sends hearts)
    right-click     put it to sleep
    middle-click    send that pet home (closes it)

Pets that share a floor or window ledge notice each other:
    greet       walk over and wave (ghosts say boo, close friends hug)
    nap         a sleeping pet draws others in to curl up beside it; they
                wake up around the same time
    tag         one runs, one chases, the tagged one becomes "it"
    stroll      two pets walk somewhere together
    dance       two pets bob to the same beat
Everything is optional: --no-social turns it off, --social-rate 3 makes it
happen three times as often.

Global hotkeys (work from anywhere)
    Ctrl+Alt+Q      quit everything
    Ctrl+Alt+B      send every desktop pet home
    Ctrl+Alt+H      hide / show every desktop pet
    Ctrl+Alt+S      pause / resume pets interacting with each other

Your choices (selected character, box position, options) and your custom
characters are remembered in %APPDATA%\\ShimejiXL.
Run `python shimeji_xl.py --help` for command-line options.
"""
from __future__ import annotations

import os

# SDL normally swallows the click that focuses a window. For a desktop pet that
# means "click once to focus, click again to grab". This hint passes the first
# click through. It must be set before pygame starts SDL.
os.environ.setdefault("SDL_MOUSE_FOCUS_CLICKTHROUGH", "1")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import argparse
import ctypes
import json
import math
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

import pygame


# ----------------------------------------------------------------------------
# Win32 layer
# ----------------------------------------------------------------------------
class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


def _s32(v: int) -> int:
    """Wrap to a signed 32-bit value (what LONG-typed Win32 calls expect)."""
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v & 0x80000000 else v


class Win32:
    """
    Thin wrapper around the Win32 calls the pets need.

    Everything the rest of the program sees is in *logical* pixels. `self.k`
    is the DPI scale (1.0 = 96 dpi); it is applied here, at the boundary, so
    the physics code never has to care about display scaling.
    """

    GWL_STYLE = -16
    GWL_EXSTYLE = -20
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_MINIMIZEBOX = 0x00020000
    WS_MAXIMIZEBOX = 0x00010000
    WS_SYSMENU = 0x00080000
    WS_EX_LAYERED = 0x00080000
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_NOACTIVATE = 0x08000000
    LWA_COLORKEY = 0x00000001

    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020
    HWND_TOPMOST = ctypes.c_void_p(-1)
    HWND_NOTOPMOST = ctypes.c_void_p(-2)
    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4

    SPI_GETWORKAREA = 0x0030
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    DWMWA_CLOAKED = 14
    VK_CONTROL = 0x11
    VK_MENU = 0x12

    # Windows that should never count as something to stand on (or hide behind).
    IGNORED_CLASSES = {"Progman", "WorkerW"}
    # Visible, but not "real" windows: they can hide a ledge, never be one.
    NON_PERCH_CLASSES = {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Windows.UI.Core.CoreWindow",
        "XamlExplorerHostIslandWindow",
        "TopLevelWindowForOverflowXamlIsland",
    }

    def __init__(self):
        self.k = 1.0
        self.u = u = ctypes.windll.user32
        self.dwm = ctypes.windll.dwmapi
        H = wintypes.HWND

        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = H
        u.GetWindowRect.argtypes = [H, ctypes.POINTER(RECT)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.ClientToScreen.argtypes = [H, ctypes.POINTER(POINT)]
        u.ClientToScreen.restype = wintypes.BOOL
        u.SetWindowPos.argtypes = [H, ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_uint]
        u.SetWindowPos.restype = wintypes.BOOL
        u.ShowWindow.argtypes = [H, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        # GetWindowLongW/SetWindowLongW work on 32-bit LONGs.
        u.GetWindowLongW.argtypes = [H, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        u.SetWindowLongW.argtypes = [H, ctypes.c_int, ctypes.c_long]
        u.SetWindowLongW.restype = ctypes.c_long
        u.SetLayeredWindowAttributes.argtypes = [H, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD]
        u.SetLayeredWindowAttributes.restype = wintypes.BOOL
        u.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        u.GetCursorPos.restype = wintypes.BOOL
        u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u.SetCursorPos.restype = wintypes.BOOL
        u.SystemParametersInfoW.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        u.SystemParametersInfoW.restype = wintypes.BOOL
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.IsWindowVisible.argtypes = [H]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsIconic.argtypes = [H]
        u.IsIconic.restype = wintypes.BOOL
        u.GetWindowTextLengthW.argtypes = [H]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetClassNameW.argtypes = [H, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        self._enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, H, wintypes.LPARAM)
        u.EnumWindows.argtypes = [self._enum_proc, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL
        self.dwm.DwmGetWindowAttribute.argtypes = [H, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        self.dwm.DwmGetWindowAttribute.restype = ctypes.c_long

    # -- scaling -------------------------------------------------------------
    def _P(self, v):  # logical -> physical
        return int(round(v * self.k))

    def _L(self, v):  # physical -> logical
        return v / self.k

    def enable_dpi_awareness(self):
        """Must run before any window exists. Keeps coordinates in real pixels
        so they agree with what DWM reports for other windows."""
        try:
            self.u.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass

    def system_scale(self) -> float:
        try:
            self.u.GetDpiForSystem.restype = ctypes.c_uint
            return max(1.0, min(3.0, self.u.GetDpiForSystem() / 96.0))
        except (AttributeError, OSError):
            return 1.0

    # -- windows -------------------------------------------------------------
    def foreground_window(self):
        return self.u.GetForegroundWindow()

    def get_window_rect(self, hwnd):
        r = RECT()
        self.u.GetWindowRect(hwnd, ctypes.byref(r))
        return (self._L(r.left), self._L(r.top), self._L(r.right - r.left), self._L(r.bottom - r.top))

    def client_origin(self, hwnd):
        """Screen position of the window's client-area top-left corner."""
        pt = POINT(0, 0)
        self.u.ClientToScreen(hwnd, ctypes.byref(pt))
        return self._L(pt.x), self._L(pt.y)

    def move_window(self, hwnd, x, y):
        self.u.SetWindowPos(
            hwnd, ctypes.c_void_p(0), self._P(x), self._P(y), 0, 0,
            self.SWP_NOSIZE | self.SWP_NOZORDER | self.SWP_NOACTIVATE,
        )

    def set_pos(self, hwnd, insert_after, x, y, w, h, flags):
        self.u.SetWindowPos(hwnd, insert_after, self._P(x), self._P(y), self._P(w), self._P(h), flags)

    def set_topmost(self, hwnd, topmost=True):
        if hwnd:
            after = self.HWND_TOPMOST if topmost else self.HWND_NOTOPMOST
            self.u.SetWindowPos(
                hwnd, after, 0, 0, 0, 0,
                self.SWP_NOMOVE | self.SWP_NOSIZE | self.SWP_NOACTIVATE,
            )

    def show_window(self, hwnd, show):
        self.u.ShowWindow(hwnd, self.SW_SHOWNOACTIVATE if show else self.SW_HIDE)

    def get_style(self, hwnd):
        return self.u.GetWindowLongW(hwnd, self.GWL_STYLE)

    def set_style(self, hwnd, v):
        self.u.SetWindowLongW(hwnd, self.GWL_STYLE, _s32(v))

    def get_exstyle(self, hwnd):
        return self.u.GetWindowLongW(hwnd, self.GWL_EXSTYLE)

    def set_exstyle(self, hwnd, v):
        self.u.SetWindowLongW(hwnd, self.GWL_EXSTYLE, _s32(v))

    def set_colorkey(self, hwnd, rgb):
        r, g, b = rgb
        self.u.SetLayeredWindowAttributes(hwnd, r | (g << 8) | (b << 16), 0, self.LWA_COLORKEY)

    # -- screen / input ------------------------------------------------------
    def get_work_area(self):
        r = RECT()
        self.u.SystemParametersInfoW(self.SPI_GETWORKAREA, 0, ctypes.byref(r), 0)
        return self._L(r.left), self._L(r.top), self._L(r.right), self._L(r.bottom)

    def get_cursor(self):
        pt = POINT()
        self.u.GetCursorPos(ctypes.byref(pt))
        return self._L(pt.x), self._L(pt.y)

    def set_cursor(self, x, y):
        self.u.SetCursorPos(self._P(x), self._P(y))

    def key_down(self, vk):
        return bool(self.u.GetAsyncKeyState(vk) & 0x8000)

    def chord(self, letter):
        """Ctrl+Alt+<letter> held right now?"""
        return (
            self.key_down(self.VK_CONTROL) and self.key_down(self.VK_MENU) and self.key_down(ord(letter))
        )

    # -- other windows (for perching) ---------------------------------------
    def extended_rect(self, hwnd):
        """Visible frame of a window in logical px (no invisible resize
        borders), or None if it is hidden or minimized."""
        if not self.u.IsWindowVisible(hwnd) or self.u.IsIconic(hwnd):
            return None
        r = RECT()
        hr = self.dwm.DwmGetWindowAttribute(
            hwnd, self.DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)
        )
        if hr != 0:
            self.u.GetWindowRect(hwnd, ctypes.byref(r))
        return self._L(r.left), self._L(r.top), self._L(r.right), self._L(r.bottom)

    def list_windows(self, skip=()):
        """Visible top-level windows, front-most first.
        Returns [(hwnd, left, top, right, bottom, can_perch)]."""
        out = []
        skip = set(skip)
        cls_buf = ctypes.create_unicode_buffer(64)

        def cb(hwnd, _lparam):
            try:
                if not hwnd or hwnd in skip:
                    return True
                if not self.u.IsWindowVisible(hwnd) or self.u.IsIconic(hwnd):
                    return True
                cloaked = ctypes.c_int(0)
                self.dwm.DwmGetWindowAttribute(
                    hwnd, self.DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                )
                if cloaked.value:  # UWP ghosts, windows on other virtual desktops
                    return True
                ex = self.u.GetWindowLongW(hwnd, self.GWL_EXSTYLE)
                if ex & self.WS_EX_TRANSPARENT:  # click-through overlays
                    return True
                self.u.GetClassNameW(hwnd, cls_buf, 64)
                cls = cls_buf.value
                if cls in self.IGNORED_CLASSES:
                    return True
                # Other shimeji windows (layered + tool window) neither
                # count as ledges nor hide the ledges behind them.
                both = self.WS_EX_LAYERED | self.WS_EX_TOOLWINDOW
                if cls == "SDL_app" and (ex & both) == both:
                    return True
                rect = self.extended_rect(hwnd)
                if rect is None:
                    return True
                l, t, r, b = rect
                if r - l <= 1 or b - t <= 1:
                    return True
                can_perch = (
                    self.u.GetWindowTextLengthW(hwnd) > 0
                    and cls not in self.NON_PERCH_CLASSES
                    and not (ex & (self.WS_EX_TOOLWINDOW | self.WS_EX_NOACTIVATE))
                )
                out.append((int(hwnd), l, t, r, b, can_perch))
            except Exception:
                pass
            return True

        self.u.EnumWindows(self._enum_proc(cb), 0)
        return out


# ----------------------------------------------------------------------------
# Remembered settings
# ----------------------------------------------------------------------------
def data_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    d = Path(appdata) / "ShimejiXL" if appdata else Path.home() / ".shimeji_xl"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


class Settings:
    DEFAULTS = {"selected": "cat", "box_pos": None, "cursor_play": True, "perch": True, "social": True}

    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / "settings.json"
        self.data = dict(self.DEFAULTS)
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update({k: v for k, v in loaded.items() if k in self.DEFAULTS})
        except (OSError, ValueError):
            pass

    def __getitem__(self, key):
        return self.data[key]

    def set(self, key, value):
        self.data[key] = value
        self.save()

    def save(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        except OSError:
            pass


# ----------------------------------------------------------------------------
# Perching: turn the window list into walkable ledges
# ----------------------------------------------------------------------------
@dataclass
class Seg:
    l: float      # left end of the walkable span
    r: float      # right end
    top: float    # y of the ledge
    hwnd: int     # window it belongs to
    wl: float     # that window's left / top (used to carry the pet along)
    wt: float


def _subtract(spans, a, b):
    out = []
    for l, r in spans:
        if b <= l or a >= r:
            out.append((l, r))
            continue
        if a > l:
            out.append((l, a))
        if b < r:
            out.append((b, r))
    return out


def build_segments(windows, work, pet_r):
    """
    windows: front-to-back list from Win32.list_windows().
    A window's top edge is a ledge only where no window in front of it covers
    that edge, and only if it is a sensible height (a maximised window's top
    edge sits at the top of the screen, which is no use as a floor).
    """
    _, wt, _, wb = work
    segs = []
    for i, (hwnd, l, t, r, _b, can_perch) in enumerate(windows):
        if not can_perch or r - l < 100:
            continue
        if not (wt + 2 * pet_r + 20 < t < wb - 2 * pet_r):
            continue
        spans = [(l, r)]
        for _h, hl, ht, hr, hb, _p in windows[:i]:
            if ht <= t < hb:
                spans = _subtract(spans, hl, hr)
                if not spans:
                    break
        for a, c in spans:
            if c - a >= 48:
                segs.append(Seg(a, c, t, hwnd, l, t))
    return segs


# ----------------------------------------------------------------------------
# Image helpers (used when importing / drawing custom characters)
# ----------------------------------------------------------------------------
STATES = ("idle", "sit", "walk", "sleep", "climb", "hang", "fall", "drag", "happy")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tga"}
FRAME_RE = re.compile(r"^(%s)(?:_(\d+))?$" % "|".join(STATES))
SPRITE_SIZE = 100          # logical px a custom sprite is fitted into


def _dist(a, b):
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def has_transparency(surf):
    w, h = surf.get_size()
    for y in range(h):
        for x in range(w):
            if surf.get_at((x, y))[3] < 250:
                return True
    return False


def alpha_bbox(surf):
    w, h = surf.get_size()
    x0, y0, x1, y1 = w, h, -1, -1
    for y in range(h):
        for x in range(w):
            if surf.get_at((x, y))[3] > 8:
                if x < x0: x0 = x
                if x > x1: x1 = x
                if y < y0: y0 = y
                if y > y1: y1 = y
    return None if x1 < 0 else (x0, y0, x1 + 1, y1 + 1)


def crop_to(surf, box):
    x0, y0, x1, y1 = box
    out = pygame.Surface((x1 - x0, y1 - y0), pygame.SRCALPHA)
    out.blit(surf, (0, 0), (x0, y0, x1 - x0, y1 - y0))
    return out


def cap_size(surf, cap=256):
    w, h = surf.get_size()
    m = max(w, h)
    if m <= cap:
        return surf
    f = cap / m
    return pygame.transform.smoothscale(surf, (max(1, int(w * f)), max(1, int(h * f))))


def remove_background(surf, tol=30):
    """If the image has a plain background (all four corners alike), make it
    transparent by flood-filling in from the edges."""
    w, h = surf.get_size()
    if min(w, h) < 4:
        return surf
    cs = [surf.get_at(p) for p in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
    ref = (cs[0][0], cs[0][1], cs[0][2])
    if any(_dist((c[0], c[1], c[2]), ref) > tol for c in cs):
        return surf
    out = surf.copy()
    seen = bytearray(w * h)
    stack = []
    for x in range(w):
        stack += [(x, 0), (x, h - 1)]
    for y in range(h):
        stack += [(0, y), (w - 1, y)]
    while stack:
        x, y = stack.pop()
        if x < 0 or y < 0 or x >= w or y >= h:
            continue
        i = y * w + x
        if seen[i]:
            continue
        seen[i] = 1
        c = out.get_at((x, y))
        if _dist((c[0], c[1], c[2]), ref) > tol:
            continue
        out.set_at((x, y), (c[0], c[1], c[2], 0))
        stack += [(x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)]
    return out


def prepare_import(raw, cutout):
    """Imported images: cap size, optionally strip a plain background, crop
    each frame to its content. Returns (frames, uniform)."""
    out = {}
    for state, lst in raw.items():
        res = []
        for s in lst:
            s = cap_size(s.convert_alpha())
            if cutout and not has_transparency(s):
                s = remove_background(s)
            bb = alpha_bbox(s)
            res.append(crop_to(s, bb) if bb else s)
        out[state] = res
    return out, False


def prepare_drawn(raw):
    """Drawn frames share one canvas, so crop them all to the same box (keeps
    the frames lined up with each other). Returns (frames, uniform)."""
    boxes = [b for b in (alpha_bbox(s) for lst in raw.values() for s in lst) if b]
    if not boxes:
        return raw, True
    box = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
    return {st: [crop_to(s, box) for s in lst] for st, lst in raw.items()}, True


def _fit_factor(w, h, target):
    m = max(w, h)
    if m <= 64:                       # pixel art: whole-number scale, no blur
        return max(1, int(target // m)), True
    return target / m, False


def _apply_factor(surf, f, pixel):
    w, h = surf.get_size()
    if pixel:
        return surf if f == 1 else pygame.transform.scale(surf, (w * f, h * f))
    return pygame.transform.smoothscale(surf, (max(1, int(w * f)), max(1, int(h * f))))


def scale_for_display(frames, uniform, k):
    target = int(SPRITE_SIZE * k)
    out = {}
    if uniform:
        iw, ih = frames["idle"][0].get_size()
        f, pixel = _fit_factor(iw, ih, target)
        for st, lst in frames.items():
            out[st] = [_apply_factor(s, f, pixel) for s in lst]
    else:
        for st, lst in frames.items():
            res = []
            for s in lst:
                f, pixel = _fit_factor(s.get_width(), s.get_height(), target)
                res.append(_apply_factor(s, f, pixel))
            out[st] = res
    return out


def classify_files(paths):
    """Work out which pose each dropped image is for, from its file name.
    Returns (frames, suggested_name). frames: {state: [Surface, ...]}."""
    files = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files += sorted(q for q in p.iterdir() if q.suffix.lower() in IMAGE_EXTS)
        elif p.suffix.lower() in IMAGE_EXTS:
            files.append(p)
    files = sorted(files, key=lambda q: q.name.lower())
    order = ("sleep", "climb", "hang", "fall", "drag", "happy", "walk", "sit", "idle")
    frames, unnamed = {}, []
    for f in files:
        try:
            surf = pygame.image.load(str(f)).convert_alpha()
        except Exception:
            continue
        stem = f.stem.lower()
        state = next((s for s in order if s in stem), None)
        if state:
            frames.setdefault(state, []).append(surf)
        else:
            unnamed.append(surf)
    if "idle" not in frames:
        if unnamed:
            frames["idle"] = [unnamed.pop(0)]
        elif frames:
            frames["idle"] = [next(iter(frames.values()))[0]]
    if unnamed:
        frames.setdefault("walk", []).extend(unnamed)
    name = ""
    if paths:
        p0 = Path(paths[0])
        name = p0.name if p0.is_dir() else re.sub(r"[\d_\- ]*$", "", p0.stem)
    return frames, (name or "My pet")


# ----------------------------------------------------------------------------
# Characters
# ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Species:
    key: str
    name: str
    ink: tuple
    fill: tuple
    accent: tuple
    cheek: tuple
    ears: str = "cat"        # cat | bunny | round | none
    tail: str = "line"       # line | puff | none
    body: str = "plush"      # plush | blob | ghost
    paws: bool = True


# The Cat is the original design, untouched.
BUILTIN_SPECIES = [
    Species("cat", "Cat", (28, 28, 34), (252, 250, 246), (245, 165, 180), (255, 130, 145), "cat", "line", "plush", True),
    Species("bunny", "Bunny", (72, 58, 96), (248, 243, 252), (250, 170, 205), (255, 150, 175), "bunny", "puff", "plush", True),
    Species("bear", "Bear", (62, 38, 24), (196, 148, 102), (238, 198, 162), (232, 120, 112), "round", "puff", "plush", True),
    Species("slime", "Slime", (22, 84, 62), (120, 225, 170), (210, 255, 230), (255, 150, 170), "none", "none", "blob", False),
    Species("ghost", "Ghost", (66, 70, 110), (238, 243, 255), (200, 210, 245), (255, 170, 195), "none", "none", "ghost", False),
]


class PlushCharacter:
    """Drawn in code, same pose logic for every species (see `Species`)."""

    custom = False

    def __init__(self, sp: Species):
        self.sp = sp
        self.key = sp.key
        self.name = sp.name

    def draw(self, app, buf):
        sp = self.sp
        k = app.k
        s = 1.65 * k
        st, face, t = app.state, app.facing, app.tick
        happy = app.happy_ticks > 0 and st not in ("sleep", "drag")
        yawn = app.yawn_ticks > 0 and st == "sit"
        lw = max(2, int(round(3 * k)))
        bw = buf.get_width()
        ox = oy = bw // 2
        ink, fill, accent, cheek = sp.ink, sp.fill, sp.accent, sp.cheek
        draw = pygame.draw

        moving = st in WALKISH or st in ("climb_left", "climb_right", "tug_play")
        fast = st in ("run", "chase")
        bob = int(math.sin(t * (0.55 if fast else 0.35)) * 3 * s) if moving else 0
        if st in ("sit", "sleep", "mingle", "greet"):
            bob = int(math.sin(t * 0.08) * 1.2 * s)            # breathing
        if sp.body == "ghost":
            bob = int(math.sin(t * 0.1) * 4 * s) - int(2 * s)  # floats
        wobble = int(math.sin(t * 1.1) * 3 * s) if st in ("push", "tug_play", "dance") else 0
        stride = int(math.sin(t * (0.7 if fast else 0.45)) * 4 * s) if (st in WALKISH or st in ("push", "tug_play")) else 0
        tail_sway = math.sin(t * (0.5 if happy else 0.18)) * 7 * s

        # tail
        if sp.tail == "line":
            if st == "hang":
                draw.lines(buf, ink, False, [
                    (ox, oy - int(12 * s)),
                    (ox + int(tail_sway * 0.5), oy - int(24 * s)),
                    (ox + int(tail_sway), oy - int(32 * s)),
                ], max(3, int(4 * s)))
            else:
                draw.lines(buf, ink, False, [
                    (ox - int(face * 9 * s), oy + int(8 * s)),
                    (ox - int(face * 19 * s), oy + int(2 * s) + int(tail_sway * 0.6)),
                    (ox - int(face * 24 * s), oy - int(6 * s) + int(tail_sway)),
                ], max(3, int(4 * s)))
        elif sp.tail == "puff":
            if st == "hang":
                c = (ox + int(tail_sway * 0.3), oy - int(17 * s))
            else:
                c = (ox - int(face * 15 * s), oy + int(7 * s) + int(tail_sway * 0.25))
            draw.circle(buf, ink, c, int(5.6 * s))
            draw.circle(buf, fill if sp.key != "bear" else accent, c, int(3.9 * s))

        # paws
        if sp.paws:
            paw_r = max(3, int(4 * s))
            paw_in = max(2, int(2 * s))
            if st in ("climb_left", "climb_right"):
                side = -1 if st == "climb_left" else 1
                px = ox + int(side * 14 * s)
                for py in (oy - int(4 * s) + stride, oy + int(9 * s) - stride):
                    draw.circle(buf, ink, (px, py), paw_r)
                    draw.circle(buf, fill, (px, py), paw_in)
            elif st == "hang":
                for sgn in (-1, 1):
                    draw.circle(buf, ink, (ox + sgn * int(7 * s), oy - int(18 * s)), paw_r)
            elif st == "drag":
                dangle = int(math.sin(t * 0.5) * 3 * s)
                draw.circle(buf, ink, (ox - int(7 * s), oy + int(17 * s) + dangle), paw_r)
                draw.circle(buf, ink, (ox + int(7 * s), oy + int(17 * s) - dangle), paw_r)
            else:
                for sgn in (-1, 1):
                    p = (ox + sgn * int(7 * s) - sgn * stride, oy + int(15 * s))
                    draw.circle(buf, ink, p, paw_r)
                    draw.circle(buf, fill, p, paw_in)

        bx, by = ox + wobble, oy + bob

        # body + head
        if sp.body == "plush":
            draw.ellipse(buf, ink, (bx - int(14 * s), by - int(4 * s), int(28 * s), int(20 * s)))
            draw.ellipse(buf, fill, (bx - int(12 * s), by - int(2 * s), int(24 * s), int(16 * s)))
            hy = by - int(9 * s)
            self._ears(buf, bx, hy, s, t)
            draw.circle(buf, ink, (bx, hy), int(14 * s))
            draw.circle(buf, fill, (bx, hy), int(12 * s))
        elif sp.body == "blob":
            cy = oy + int(4 * s) + bob
            wig = math.sin(t * 0.2)
            hw, hh = int((20 + wig * 1.2) * s), int((15 - wig * 0.9) * s)
            draw.ellipse(buf, ink, (bx - hw, cy - hh, 2 * hw, 2 * hh))
            draw.ellipse(buf, fill, (bx - hw + int(2 * s), cy - hh + int(2 * s), 2 * hw - int(4 * s), 2 * hh - int(4 * s)))
            draw.ellipse(buf, accent, (bx - int(13 * s), cy - int(11 * s), int(8 * s), int(5 * s)))
            hy = cy - int(1 * s)
        else:  # ghost
            hy = by - int(4 * s)
            top_r = int(16 * s)
            bottom = hy + int(20 * s)

            def outline(grow):
                r = top_r + grow
                pts = [(bx + r * math.cos(math.radians(a)), hy + r * math.sin(math.radians(a)))
                       for a in range(180, 361, 15)]
                n = 5
                for i in range(n, -1, -1):
                    x = bx - r + i * (2 * r / n)
                    y = bottom + grow + math.sin(t * 0.2 + i * 1.4) * 2.2 * s + (3.0 * s if i % 2 else 0.0)
                    pts.append((x, y))
                return pts

            sway = int(math.sin(t * 0.3) * 2 * s)
            for sgn in (-1, 1):
                a = (bx + sgn * (top_r + int(2 * s)), hy + int(9 * s) + sgn * sway)
                draw.circle(buf, ink, a, int(4.2 * s))
                draw.circle(buf, fill, a, int(2.6 * s))
            draw.polygon(buf, ink, outline(int(2.2 * s)))
            draw.polygon(buf, fill, outline(0))

        # a raised paw when waving hello
        if app.wave_ticks > 0 and st not in ("sleep", "drag"):
            wp = (bx + face * int(17 * s), hy + int(1 * s) - int(abs(math.sin(t * 0.5)) * 9 * s))
            draw.circle(buf, ink, wp, max(4, int(5 * s)))
            draw.circle(buf, accent if sp.body != "plush" else fill, wp, max(2, int(3.2 * s)))

        # cheeks
        cheek_r = max(3, int(3 * s))
        draw.circle(buf, cheek, (bx - int(8 * s), hy + int(3 * s)), cheek_r)
        draw.circle(buf, cheek, (bx + int(8 * s), hy + int(3 * s)), cheek_r)
        self._face(app, buf, bx, hy, s, lw, happy, yawn)

    def _ears(self, buf, bx, hy, s, t):
        sp, draw = self.sp, pygame.draw
        tilt = int(math.sin(t * 0.12) * 2 * s)
        if sp.ears == "cat":
            for sgn, tl in ((-1, tilt), (1, -tilt)):
                for color, (a, b, c, d, e, f) in (
                    (sp.ink, (12, 4, 10, 19, 2, 9)),
                    (sp.fill, (10, 5, 9, 16, 4, 9)),
                    (sp.accent, (9, 6, 8, 13, 5, 9)),
                ):
                    draw.polygon(buf, color, [
                        (bx + sgn * int(a * s), hy - int(b * s)),
                        (bx + sgn * int(c * s), hy - int(d * s) + tl),
                        (bx + sgn * int(e * s), hy - int(f * s)),
                    ])
        elif sp.ears == "bunny":
            for sgn, tl in ((-1, tilt), (1, -tilt)):
                cx = bx + sgn * int(7 * s) + tl // 2
                draw.ellipse(buf, sp.ink, (cx - int(5 * s), hy - int(32 * s), int(10 * s), int(23 * s)))
                draw.ellipse(buf, sp.fill, (cx - int(3.4 * s), hy - int(30 * s), int(6.8 * s), int(19 * s)))
                draw.ellipse(buf, sp.accent, (cx - int(1.9 * s), hy - int(27 * s), int(3.8 * s), int(13 * s)))
        elif sp.ears == "round":
            for sgn in (-1, 1):
                c = (bx + sgn * int(10.5 * s), hy - int(10 * s))
                draw.circle(buf, sp.ink, c, int(6 * s))
                draw.circle(buf, sp.fill, c, int(4.4 * s))
                draw.circle(buf, sp.accent, c, int(2.6 * s))

    def _face(self, app, buf, bx, hy, s, lw, happy, yawn):
        sp, draw = self.sp, pygame.draw
        ink, st, face, t, k = sp.ink, app.state, app.facing, app.tick, app.k
        lookx, looky = app.look
        calm = st not in ("sleep", "drag", "push")
        ex_off = int(max(-1.0, min(1.0, 0.35 * face + lookx)) * 2.5 * s) if calm else 0
        ey_off = int(looky * 1.5 * s) if calm else 0
        eye_r = max(2, int(2.2 * s))
        if st == "sleep":
            draw.line(buf, ink, (bx - int(7 * s), hy), (bx - int(2 * s), hy), lw)
            draw.line(buf, ink, (bx + int(2 * s), hy), (bx + int(7 * s), hy), lw)
            if (t // 28) % 2 == 0:
                buf.blit(app.z_font.render("z", True, (90, 95, 115)), (bx + int(14 * s), hy - int(20 * s)))
        elif happy:
            for ex in (-5, 3):
                draw.arc(buf, ink, (bx + int(ex * s), hy - int(4 * s), int(4 * s), int(5 * s)), 0, math.pi, lw)
            draw.arc(buf, ink, (bx - int(3 * s), hy + int(2 * s), int(6 * s), int(5 * s)), math.pi, 2 * math.pi, 2)
        elif yawn:
            y0 = hy - int(1 * s)
            draw.line(buf, ink, (bx - int(6 * s), y0), (bx - int(2 * s), y0), lw)
            draw.line(buf, ink, (bx + int(2 * s), y0), (bx + int(6 * s), y0), lw)
            openness = math.sin(math.pi * (1 - app.yawn_ticks / 55.0))
            mh = max(2, int((2 + 6 * openness) * s))
            draw.ellipse(buf, ink, (bx - int(3 * s), hy + int(3 * s), int(6 * s), mh))
        elif st in ("drag", "leap") or (st == "fall" and abs(app.vy) > 4.5):
            big = max(3, int(3.2 * s))
            hi = max(2, int(2 * k))
            draw.circle(buf, ink, (bx - int(5 * s), hy - int(1 * s)), big)
            draw.circle(buf, ink, (bx + int(5 * s), hy - int(1 * s)), big)
            draw.circle(buf, (255, 255, 255), (bx - int(6 * s), hy - int(2 * s)), hi)
            draw.circle(buf, (255, 255, 255), (bx + int(4 * s), hy - int(2 * s)), hi)
            draw.circle(buf, ink, (bx + ex_off // 2, hy + int(4 * s)), max(2, int(2.5 * s)))
        elif app.blinking:
            y0 = hy - int(1 * s) + ey_off
            draw.line(buf, ink, (bx - int(6 * s) + ex_off, y0), (bx - int(2 * s) + ex_off, y0), lw)
            draw.line(buf, ink, (bx + int(2 * s) + ex_off, y0), (bx + int(6 * s) + ex_off, y0), lw)
        else:
            y0 = hy - int(1 * s) + ey_off
            draw.circle(buf, ink, (bx - int(5 * s) + ex_off, y0), eye_r)
            draw.circle(buf, ink, (bx + int(5 * s) + ex_off, y0), eye_r)
            draw.arc(buf, ink, (bx - int(4 * s) + ex_off, hy + int(1 * s), int(4 * s), int(4 * s)), math.pi, 2 * math.pi, 2)
            draw.arc(buf, ink, (bx + ex_off, hy + int(1 * s), int(4 * s), int(4 * s)), math.pi, 2 * math.pi, 2)


class SpriteCharacter:
    """A custom character built from the user's own images (or a drawing).
    One image is enough: it is animated procedurally (bob, tilt, squash).
    Extra poses (walk, sleep, climb, ...) are used when present."""

    custom = True

    def __init__(self, key, name, frames, faces="right", folder=None):
        self.key = key
        self.name = name
        self.frames = frames          # {state: [Surface, ...]} at display size
        self.faces = faces
        self.folder = folder

    def _pick(self, app):
        f, st, t = self.frames, app.state, app.tick
        idle = f["idle"][0]
        if app.happy_ticks > 0 and st not in ("sleep", "drag") and "happy" in f:
            return f["happy"][0]
        if st == "sleep":
            return (f.get("sleep") or [idle])[0]
        if st == "drag":
            return (f.get("drag") or f.get("fall") or [idle])[0]
        if st in ("fall", "leap"):
            return (f.get("fall") or [idle])[0]
        if st in ("climb_left", "climb_right"):
            lst = f.get("climb")
            return lst[(t // 8) % len(lst)] if lst else idle
        if st == "hang":
            return (f.get("hang") or [idle])[0]
        if st in WALKISH or st in ("push", "tug_play"):
            lst = f.get("walk")
            if lst:
                seq = lst if len(lst) > 1 else [idle, lst[0]]
                return seq[(t // 8) % len(seq)]
            return idle
        return (f.get("sit") or [idle])[0]

    def draw(self, app, buf):
        k, st, t, face = app.k, app.state, app.tick, app.facing
        img = self._pick(app)
        bw = buf.get_width()
        ox = oy = bw // 2

        if st not in ("climb_left", "climb_right") and (face == 1) != (self.faces == "right"):
            img = pygame.transform.flip(img, True, False)

        angle, sx, sy, bob = 0.0, 1.0, 1.0, 0.0
        if st in WALKISH or st in ("push", "tug_play"):
            sp = 0.5 if st in ("run", "chase") else 0.3
            angle = math.sin(t * sp) * 5
            bob = -abs(math.sin(t * sp)) * 4 * k
        elif st == "dance":
            angle = math.sin(t * 0.35) * 9
            bob = -abs(math.sin(t * 0.35)) * 3 * k
        elif app.wave_ticks > 0 and st not in ("sleep", "drag"):
            angle = math.sin(t * 0.6) * 9
        elif st == "drag":
            angle = math.sin(t * 0.4) * 10
        elif st == "climb_left":
            angle = 8 + math.sin(t * 0.3) * 3
        elif st == "climb_right":
            angle = -8 + math.sin(t * 0.3) * 3
        elif app.happy_ticks > 0 and st != "sleep":
            angle = math.sin(t * 0.5) * 6
        elif st == "sit":
            bob = -math.sin(t * 0.08) * 1.2 * k          # breathing
        elif st == "sleep":
            sy = 0.94
        if app.yawn_ticks > 0 and st == "sit":
            o = math.sin(math.pi * (1 - app.yawn_ticks / 55.0))
            sx, sy = 1 - 0.04 * o, 1 + 0.07 * o

        w, h = img.get_size()
        if sx != 1.0 or sy != 1.0:
            w, h = max(1, int(w * sx)), max(1, int(h * sy))
            img = pygame.transform.scale(img, (w, h))
        bottom = oy + int((app.R + 2) * k) + bob
        cy = bottom - h / 2
        if abs(angle) > 0.5:
            img = pygame.transform.rotate(img, angle)
        rw, rh = img.get_size()
        buf.blit(img, (int(ox - rw / 2), int(cy - rh / 2)))
        if st == "sleep" and (t // 28) % 2 == 0:
            buf.blit(app.z_font.render("z", True, (90, 95, 115)), (int(ox + w * 0.25), int(bottom - h + 10 * k)))


# ----------------------------------------------------------------------------
# Custom character storage + registry
# ----------------------------------------------------------------------------
def save_custom(root, name, frames, uniform, faces):
    base = Path(root) / "sprites"
    base.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-") or "pet"
    folder = base / slug
    n = 2
    while folder.exists():
        folder = base / f"{slug}-{n}"
        n += 1
    folder.mkdir()
    for st, lst in frames.items():
        for i, surf in enumerate(lst, 1):
            pygame.image.save(surf, str(folder / (f"{st}.png" if len(lst) == 1 else f"{st}_{i}.png")))
    meta = {"name": name, "faces": faces, "uniform": bool(uniform), "created": time.time()}
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return "custom:" + folder.name


def load_custom(folder: Path, k):
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    found = {}
    for p in folder.glob("*.png"):
        m = FRAME_RE.match(p.stem)
        if not m:
            continue
        try:
            surf = pygame.image.load(str(p)).convert_alpha()
        except Exception:
            continue
        found.setdefault(m.group(1), []).append((int(m.group(2) or 0), surf))
    if "idle" not in found:
        return None
    frames = {st: [s for _i, s in sorted(lst, key=lambda e: e[0])] for st, lst in found.items()}
    frames = scale_for_display(frames, bool(meta.get("uniform", False)), k)
    return SpriteCharacter(
        "custom:" + folder.name, str(meta.get("name") or folder.name), frames,
        meta.get("faces", "right"), folder,
    ), float(meta.get("created", 0))


class Registry:
    """All characters: the built-ins (Cat first), then the user's own."""

    def __init__(self, root, k):
        self.root = Path(root)
        self.k = k
        self.items = []
        self.refresh()

    def refresh(self):
        items = [PlushCharacter(sp) for sp in BUILTIN_SPECIES]
        customs = []
        base = self.root / "sprites"
        if base.is_dir():
            for d in base.iterdir():
                if d.is_dir():
                    try:
                        res = load_custom(d, self.k)
                    except Exception:
                        res = None
                    if res:
                        customs.append(res)
        customs.sort(key=lambda e: (e[1], e[0].name))
        self.items = items + [c for c, _t in customs]

    def get(self, key):
        return next((c for c in self.items if c.key == key), None)

    def index_of(self, key):
        return next((i for i, c in enumerate(self.items) if c.key == key), 0)

    def delete(self, ch):
        if getattr(ch, "custom", False) and ch.folder and Path(ch.folder).is_dir():
            shutil.rmtree(ch.folder, ignore_errors=True)
            self.refresh()
            return True
        return False


# ----------------------------------------------------------------------------
# Pets meeting each other
# ----------------------------------------------------------------------------
WALKISH = ("walk", "approach", "run", "chase")
# States the Social controller owns; the physics only keeps them on the ground.
SOCIAL_STATES = ("approach", "run", "chase", "mingle", "greet", "dance")


def live_dir() -> Path:
    """Where pets leave little notes for each other."""
    over = os.environ.get("SHIMEJI_LIVE_DIR")
    return Path(over) if over else Path(tempfile.gettempdir()) / "ShimejiXL_live"


class World:
    """
    Every pet is its own process, so they find each other through small files:
    each pet rewrites <id>.json about ten times a second and reads everyone
    else's. Nothing here raises; a pet that can't see the others just carries
    on alone. Notes from pets that have gone quiet are ignored and cleaned up.
    """

    STALE = 2.5       # seconds of silence before a pet counts as gone

    def __init__(self, me=None, folder=None):
        self.me = me or f"{os.getpid():x}{random.randrange(4096):03x}"
        self.dir = Path(folder) if folder else live_dir()
        self.path = self.dir / f"{self.me}.json"
        self.ok = True
        self._cache = {}
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.ok = False

    def publish(self, rec):
        if not self.ok:
            return
        try:
            self.path.write_text(json.dumps(rec, separators=(",", ":")), encoding="utf-8")
        except OSError:
            pass

    def scan(self, now):
        """{id: record} for every other pet that updated recently."""
        out = {}
        if not self.ok:
            return out
        try:
            entries = list(os.scandir(self.dir))
        except OSError:
            return out
        for e in entries:
            name = e.name
            if not name.endswith(".json") or name == self.path.name:
                continue
            pid = name[:-5]
            try:
                with open(e.path, "r", encoding="utf-8") as fh:
                    rec = json.loads(fh.read())
                self._cache[pid] = rec
            except (OSError, ValueError):
                rec = self._cache.get(pid)       # caught mid-write: keep the last good note
            if not isinstance(rec, dict):
                continue
            try:
                age = now - float(rec.get("t", 0.0))
            except (TypeError, ValueError):
                continue
            if age > self.STALE:
                if age > 12.0:
                    self._cache.pop(pid, None)
                    try:
                        os.remove(e.path)
                    except OSError:
                        pass
                continue
            rec["id"] = pid
            out[pid] = rec
        return out

    def leave(self):
        try:
            os.remove(self.path)
        except OSError:
            pass


class Social:
    """
    What one pet does about the other pets (desktop pets only).

      greeting   a pet that notices another walks over and waves. Ghosts say
                 "boo", old friends hug.
      napping    a sleeping pet is an invitation: others curl up next to it,
                 and everyone wakes up around the same time.
      tag        one runs, one chases; whoever is tagged becomes "it".
      stroll     two pets walk somewhere together.
      dance      two pets bob to the same beat.

    Two-pet activities start with an invite the other pet may accept. If
    anything goes wrong (a pet is dragged, vanishes, falls) the activity just
    ends and both carry on. A bug in here switches the feature off for that
    one pet; it never takes the pet down with it.
    """

    PERIOD = 0.1          # seconds between looking around
    NOTICE = 320.0        # how far away a pet notices another
    STAND = 66.0          # how close two pets stand to chat
    GREET_CD = 180.0      # seconds before the same two greet again
    PLAY_CD = 50.0        # seconds between games for the same two
    ACCEPT = {"tag": 0.85, "stroll": 0.8, "dance": 0.75}
    PLAY_ODDS = (("tag", 0.0025), ("stroll", 0.0025), ("dance", 0.002))   # per look-around
    NEED = {"greet": 120.0, "tag": 340.0, "stroll": 380.0, "dance": 200.0}  # walkable width

    def __init__(self, app, world=None, rate=1.0, clock=time.time, rng=None):
        self.app = app
        self.world = world or World()
        self.id = self.world.me
        self.rate = max(0.0, float(rate))
        self.clock = clock
        self.rng = rng or random
        self.peers = {}
        self.act = None            # what I'm doing with someone, or None
        self.pub = {}              # extra fields I publish while doing it
        self.aff = {}              # peer id -> how well we know each other
        self.cd = {}               # (what, peer id) -> time it may happen again
        self.seen = set()          # waves / invites already dealt with
        self.cool = 0.0            # don't start anything new before this
        self.seq = 0
        self.count = 0             # tag counter
        self.buddies = set()       # who I'm napping next to
        self.napping = False
        self.nap_cool = 0.0        # no joining other people's naps before this
        self.nap_plan = None
        self.followup = None
        self.look = None           # where my eyes point while interacting
        self.paused = False
        self.trace = None          # tests hook this
        self._last = -1e9
        self._scanned = False
        self._dirty = True

    # -- plumbing ------------------------------------------------------------
    def note(self, *what):
        if self.trace:
            self.trace(self.id, *what)

    def leave(self):
        self.world.leave()

    def chance(self, p):
        return self.rng.random() < p * self.rate

    def hold(self, what, peer, secs, now):
        self.cd[(what, peer)] = now + secs

    def record(self, now):
        a, act = self.app, self.act
        sid = act.get("sid", "") if act and act.get("phase") != "invite" else ""
        rec = {
            "id": self.id, "t": round(now, 3), "key": a.character.key,
            "x": round(a.x, 1), "y": round(a.y, 1), "vx": round(a.vx, 2),
            "f": a.facing, "st": a.state, "fl": bool(a.on_floor),
            "sf": int(a.stand_hwnd or 0),
            "free": self.free(now),
            "act": act["kind"] if act else "",
            "sid": sid, "with": act["peer"] if (act and sid) else "",
            "tags": self.count,
            "nap": round(now + max(0, a.sleep_ticks) / a.cfg.fps, 2) if a.state == "sleep" else 0,
        }
        rec.update(self.pub)
        return rec

    def sync(self, now):
        self._last = now
        self._dirty = False
        self.peers = self.world.scan(now)
        self.world.publish(self.record(now))
        self._scanned = True
        if len(self.seen) > 300:
            self.seen.clear()

    def px(self, p, now):
        """Where a peer probably is right now (its note is a little old)."""
        dt = min(0.3, max(0.0, now - float(p.get("t", now))))
        return float(p["x"]) + float(p.get("vx", 0.0)) * dt * self.app.cfg.fps

    def span(self):
        """Walkable x-range on the surface I'm standing on."""
        a = self.app
        min_x, _, max_x, _ = a.bounds()
        lo, hi = min_x, max_x
        s = a.cur_seg
        if s is not None:
            lo, hi = max(lo, s.l), min(hi, s.r)
        if a.soc_lo is not None:
            lo = max(lo, a.soc_lo)
        if a.soc_hi is not None:
            hi = min(hi, a.soc_hi)
        lo, hi = lo + 3.0, hi - 3.0
        if hi < lo:
            lo = hi = (lo + hi) / 2.0
        return lo, hi

    def reach(self, x):
        lo, hi = self.span()
        return lo - 20.0 <= x <= hi + 20.0

    def level_with(self, p):
        a = self.app
        return (
            bool(p.get("fl", True))
            and abs(float(p["y"]) - a.y) < 42.0
            and int(p.get("sf", 0)) == int(a.stand_hwnd or 0)
        )

    def free(self, now=None):
        a = self.app
        return (
            not self.paused and self.act is None and a.state in ("sit", "walk")
            and a.on_floor and not a.dragging and not a.hidden and a.hide_ticks == 0
        )

    # -- small actions -------------------------------------------------------
    def face(self, x):
        a = self.app
        if abs(x - a.x) > 6.0:
            a.facing = 1 if x >= a.x else -1

    def look_at(self, p):
        a = self.app
        self.look = (
            max(-1.0, min(1.0, (float(p["x"]) - a.x) / 160.0)),
            max(-1.0, min(1.0, (float(p["y"]) - a.y) / 160.0)),
        )

    def stand(self):
        a = self.app
        a.state = "mingle"
        a.soc_vx = 0.0

    def move_toward(self, tx, speed, stop=3.0):
        """Walk towards tx. True once there."""
        a = self.app
        dx = tx - a.x
        if abs(dx) <= stop:
            self.stand()
            return True
        a.state = "approach"
        a.soc_vx = math.copysign(min(speed, abs(dx)), dx)
        a.facing = 1 if dx > 0 else -1
        return False

    def shuffle(self, tx, speed):
        """Sidle toward tx without leaving the current pose."""
        a = self.app
        dx = tx - a.x
        a.soc_vx = math.copysign(min(speed, abs(dx)), dx) if abs(dx) > 2.0 else 0.0

    def hop(self, v=5.0):
        a = self.app
        if a.on_floor and not a.hopping:
            a.vy = -v
            a.hopping = True
            a.hop_t = 0
            a.squash(0.88, 1.16)
            return True
        return False

    def emote(self, kind, ticks=70):
        self.app.emote = [kind, ticks, ticks]

    def end(self, now, cool=(5.0, 12.0)):
        """Back to being an ordinary pet."""
        a = self.app
        self.act = None
        self.pub = {}
        self.look = None
        a.soc_vx = 0.0
        a.soc_lo = a.soc_hi = None
        a.wave_ticks = 0
        a.hopping = False
        if a.state in SOCIAL_STATES:
            a.state = "sit"
            a.timer = self.rng.randint(60, 150)
            a.vx = 0.0
        self.cool = now + self.rng.uniform(*cool)
        self._dirty = True

    def done(self, now, pid, gain=1):
        """An activity finished properly: we know each other a bit better."""
        self.aff[pid] = self.aff.get(pid, 0) + gain
        self.hold("p", pid, self.PLAY_CD, now)
        self.note("done", self.act["kind"] if self.act else "", pid)
        self.end(now, (5.0, 12.0))

    # -- every frame ---------------------------------------------------------
    def update(self):
        a = self.app
        now = self.clock()
        if now - self._last >= self.PERIOD or self._dirty:
            self.sync(now)
        scanned, self._scanned = self._scanned, False
        if self.paused:
            if self.act:
                self.end(now, (1.0, 2.0))
            self.nap_plan = self.followup = None
            self.nap_watch(now, scanned)
            return
        if self.act and (a.dragging or a.state not in SOCIAL_STATES):
            self.note("interrupted", self.act["kind"])
            self.end(now, (12.0, 30.0))
        self.nap_watch(now, scanned)
        if self.act:
            kind = self.act["kind"]
            if kind == "greet":
                self._greet(now)
            elif kind == "greeted":
                self._greeted(now)
            elif kind == "nap_walk":
                self._nap_walk(now)
            else:
                self._session(now)
        elif scanned:
            self.consider(now)

    # -- deciding what to do -------------------------------------------------
    def consider(self, now):
        a = self.app
        if not self.free(now):
            return
        near = [p for p in self.peers.values() if self.level_with(p) and self.reach(float(p["x"]))]
        lo, hi = self.span()
        room = hi - lo

        # 1. something aimed at me: a wave or an invitation
        for p in near:
            g = p.get("greet")
            if g and g.get("to") == self.id and (p["id"], g.get("n")) not in self.seen:
                self.seen.add((p["id"], g.get("n")))
                self.start_greeted(now, p, g)
                return
            iv = p.get("inv")
            if iv and iv.get("to") == self.id and iv.get("sid") not in self.seen:
                self.seen.add(iv.get("sid"))
                kind = iv.get("kind")
                if kind in self.ACCEPT and room >= self.NEED[kind] and self.rng.random() < self.ACCEPT[kind]:
                    self.accept(now, p, iv)
                    return

        # 2. after a game: tired pets curl up, ideally next to each other
        if self.nap_plan:
            plan = self.nap_plan
            if now > plan["until"]:
                self.nap_plan = None
            elif self.sleepers():
                self.nap_plan = None
                if self.start_nap_walk(now):
                    return
            elif now >= plan["at"]:
                self.nap_plan = None
                a.go_to_sleep()
                self.note("nap", "solo-after-game")
                return

        # 3. a greeting that went well sometimes turns into a game
        if self.followup:
            f, self.followup = self.followup, None
            if now >= f["at"]:
                p = next((q for q in near if q["id"] == f["peer"]), None)
                if p and p.get("free"):
                    kind = self.pick_play(room, force=True)
                    if kind:
                        self.invite(now, kind, p)
                        return

        if now < self.cool:
            return

        # 4. join somebody's nap
        if now >= self.nap_cool and self.chance(0.025) and self.start_nap_walk(now):
            return

        # 5. notice another pet
        awake = sorted(
            (p for p in near if p.get("free") and abs(float(p["x"]) - a.x) < self.NOTICE),
            key=lambda q: abs(float(q["x"]) - a.x),
        )
        for p in awake:
            pid = p["id"]
            if room >= self.NEED["greet"] and now >= self.cd.get(("g", pid), 0.0) and self.chance(0.05):
                self.start_greet(now, p)
                return
            if self.aff.get(pid, 0) >= 1 and now >= self.cd.get(("p", pid), 0.0):
                kind = self.pick_play(room)
                if kind:
                    self.invite(now, kind, p)
                    return

    def pick_play(self, room, force=False):
        options = [(k, w) for k, w in self.PLAY_ODDS if room >= self.NEED[k]]
        if not options:
            return None
        if force:
            return self.rng.choices([k for k, _ in options], [w for _, w in options])[0]
        r, acc = self.rng.random(), 0.0
        for k, w in options:
            acc += w * self.rate
            if r < acc:
                return k
        return None

    # -- greeting ------------------------------------------------------------
    def start_greet(self, now, p):
        a = self.app
        self.seq += 1
        v = "wave"
        if a.character.key == "ghost" and self.rng.random() < 0.6:
            v = "boo"
        elif self.aff.get(p["id"], 0) >= 3 and self.rng.random() < 0.6:
            v = "hug"
        self.act = {"kind": "greet", "peer": p["id"], "phase": "walk", "t0": now, "v": v, "n": self.seq}
        self.pub = {"greet": {"to": p["id"], "n": self.seq, "v": v, "ph": "walk"}}
        a.hopping = False
        self.stand()
        self.face(float(p["x"]))
        self.hold("g", p["id"], self.GREET_CD, now)
        self._dirty = True
        self.note("greet", v, p["id"])

    def start_greeted(self, now, p, g):
        a = self.app
        self.act = {"kind": "greeted", "peer": p["id"], "phase": "wait", "t0": now, "n": g.get("n")}
        self.pub = {}
        a.hopping = False
        self.stand()
        self.face(float(p["x"]))
        self.hold("g", p["id"], self.GREET_CD, now)
        self._dirty = True
        self.note("greeted", g.get("v"), p["id"])

    def _greet(self, now):
        a, act = self.app, self.act
        p = self.peers.get(act["peer"])
        if p is None or not self.reach(float(p["x"])):
            return self.end(now, (8.0, 16.0))
        og = p.get("greet")
        if og and og.get("to") == self.id and self.id > p["id"]:
            # We both waved at each other at once: the lower id keeps waving.
            self.seen.add((p["id"], og.get("n")))
            return self.start_greeted(now, p, og)
        if not (p.get("free") or p.get("act") == "greeted"):
            return self.end(now, (8.0, 16.0))
        px = self.px(p, now)
        side = 1 if px >= a.x else -1
        self.face(px)
        self.look_at(p)
        if act["phase"] == "walk":
            if now - act["t0"] > 9.0:
                return self.end(now, (8.0, 16.0))
            if abs(px - a.x) > self.STAND + 4.0:
                self.move_toward(px - side * self.STAND, 3.2)
                return
            act["phase"] = "wave"
            act["t2"] = now
            a.state = "greet"
            a.soc_vx = 0.0
            if act["v"] == "boo":
                self.emote("boo!", 80)
                self.hop(6.0)
            else:
                self.emote("hi!", 80)
                a.wave_ticks = 80
                self.hop(4.5)
            self.pub["greet"]["ph"] = "wave"
            self._dirty = True
            return
        el = now - act["t2"]
        if act["v"] == "hug" and el > 0.45:
            a.happy_ticks = max(a.happy_ticks, 40)
            if not act.get("hearted"):
                act["hearted"] = True
                self.emote("heart", 90)
            self.shuffle(px - side * 44.0, 1.8)
        dur = {"wave": 1.5, "hug": 2.3, "boo": 1.6}[act["v"]]
        if el >= dur:
            self.aff[p["id"]] = self.aff.get(p["id"], 0) + 1
            self.hold("g", p["id"], self.GREET_CD, now)
            self.end(now, (5.0, 11.0))
            if self.chance(0.3):
                self.followup = {"at": now + 0.7, "peer": p["id"]}
            self.note("greet-done", p["id"])

    def _greeted(self, now):
        a, act = self.app, self.act
        p = self.peers.get(act["peer"])
        g = p.get("greet") if p else None
        if p is None or not g or g.get("n") != act["n"]:
            if act["phase"] == "wave":      # they finished their wave: so did we
                pid = act["peer"]
                self.aff[pid] = self.aff.get(pid, 0) + 1
                self.hold("g", pid, self.GREET_CD, now)
                self.note("greeted-done", pid)
                return self.end(now, (5.0, 11.0))
            return self.end(now, (4.0, 9.0))
        px = self.px(p, now)
        side = 1 if px >= a.x else -1
        self.face(px)
        self.look_at(p)
        if act["phase"] == "wait":
            if now - act["t0"] > 12.0:
                return self.end(now, (8.0, 16.0))
            if g.get("ph") == "wave":
                act["phase"] = "wave"
                act["t2"] = now
                a.state = "greet"
                a.soc_vx = 0.0
                if g.get("v") == "boo":
                    self.emote("!", 70)
                    self.hop(8.5)
                    a.squash(0.8, 1.25)
                else:
                    self.emote("hi!", 80)
                    a.wave_ticks = 80
                    self.hop(3.5)
                return
            if abs(px - a.x) > self.STAND * 2.2:
                self.move_toward(px - side * self.STAND * 1.4, 1.6)
            else:
                self.stand()
            return
        el = now - act["t2"]
        if g.get("v") == "boo":
            a.soc_vx = -side * 2.2 if el < 0.5 else 0.0      # jumps back, then laughs
            if el > 1.0:
                a.happy_ticks = max(a.happy_ticks, 40)
        elif g.get("v") == "hug" and el > 0.45:
            a.happy_ticks = max(a.happy_ticks, 40)
            self.shuffle(px - side * 44.0, 1.0)

    # -- napping -------------------------------------------------------------
    def sleepers(self):
        a = self.app
        now = self.clock()
        return [
            p for p in self.peers.values()
            if p.get("nap") and p.get("st") == "sleep" and float(p["nap"]) - now > 8.0   # worth joining
            and self.level_with(p) and self.reach(float(p["x"])) and abs(float(p["x"]) - a.x) < 520.0
        ]

    def nap_spot(self, anchor, sleepers):
        a = self.app
        lo, hi = self.span()
        taken = [float(q["x"]) for q in sleepers]
        base = float(anchor["x"])
        first = -1 if a.x < base else 1
        for step in (1, 2, 3):
            for side in (first, -first):
                c = base + side * 56.0 * step
                if lo <= c <= hi and all(abs(c - t) >= 46.0 for t in taken):
                    return c
        return None

    def start_nap_walk(self, now):
        a = self.app
        sl = self.sleepers()
        if not sl:
            return False
        anchor = min(sl, key=lambda q: abs(float(q["x"]) - a.x))
        spot = self.nap_spot(anchor, sl)
        if spot is None:
            return False
        self.act = {"kind": "nap_walk", "peer": anchor["id"], "spot": spot, "t0": now, "phase": "walk"}
        self.pub = {}
        a.hopping = False
        a.state = "approach"
        a.soc_vx = 0.0
        self._dirty = True
        self.note("nap-walk", anchor["id"])
        return True

    def _nap_walk(self, now):
        a, act = self.app, self.act
        p = self.peers.get(act["peer"])
        if p is None or not p.get("nap") or p.get("st") != "sleep" or now - act["t0"] > 14.0:
            return self.end(now, (3.0, 8.0))
        self.look_at(p)
        if self.move_toward(act["spot"], 2.6):
            self.face(float(p["x"]))
            wake = float(p["nap"]) - now
            pid = p["id"]
            self.act = None
            self.pub = {}
            self.look = None
            a.soc_vx = 0.0
            a.go_to_sleep()
            a.sleep_ticks = max(150, int(wake * a.cfg.fps) + self.rng.randint(-15, 45))
            a.squash(1.08, 0.92)
            self.emote("zz", 90)
            self.buddies.add(pid)
            self.aff[pid] = self.aff.get(pid, 0) + 1
            self._dirty = True
            self.note("nap", "joined", pid)

    def nap_watch(self, now, scanned):
        """Nap bookkeeping: wake up together."""
        a = self.app
        asleep = a.state == "sleep"
        if asleep and not self.napping:
            self.napping = True
            self.buddies = set()
            self._dirty = True
        elif not asleep and self.napping:
            self.napping = False
            self.buddies = set()
            a.yawn_ticks = 55
            self.nap_cool = now + self.rng.uniform(45.0, 90.0)
            self.cool = max(self.cool, now + self.rng.uniform(8.0, 16.0))
            self._dirty = True
        if self.napping and scanned:
            for p in self.peers.values():
                if (p.get("nap") and p.get("st") == "sleep" and self.level_with(p)
                        and abs(float(p["x"]) - a.x) < 140.0):
                    self.buddies.add(p["id"])
            for pid in list(self.buddies):
                q = self.peers.get(pid)
                if q is None or not q.get("nap") or q.get("st") != "sleep":
                    self.buddies.discard(pid)      # a neighbour woke up: stir shortly after
                    if a.sleep_ticks > 90:
                        a.sleep_ticks = self.rng.randint(30, 90)
                        self.note("nap", "woken-by-buddy", pid)

    # -- two-pet activities: tag, stroll, dance ------------------------------
    def invite(self, now, kind, p):
        a = self.app
        self.seq += 1
        sid = f"{self.id}:{self.seq}"
        self.act = {"kind": kind, "peer": p["id"], "sid": sid, "role": "inviter", "phase": "invite", "t0": now}
        self.pub = {"inv": {"to": p["id"], "kind": kind, "sid": sid}}
        self.count = 0
        a.hopping = False
        self.stand()
        self.face(float(p["x"]))
        self._dirty = True
        self.note("invite", kind, p["id"])

    def accept(self, now, p, inv):
        a = self.app
        self.act = {"kind": inv["kind"], "peer": p["id"], "sid": inv["sid"], "role": "target",
                    "phase": "setup", "t0": now, "t1": now}
        self.pub = {}
        self.count = 0
        a.hopping = False
        self.stand()
        self.face(float(p["x"]))
        self._dirty = True
        self.note("accept", inv["kind"], p["id"])

    def _session(self, now):
        act = self.act
        p = self.peers.get(act["peer"])
        if act["phase"] == "invite":
            if p is None or now - act["t0"] > 2.0:
                self.hold("p", act["peer"], self.PLAY_CD * 0.6, now)
                self.note("invite-ignored", act["kind"])
                return self.end(now, (3.0, 7.0))
            if p.get("sid") == act["sid"] and p.get("with") == self.id:
                act["phase"] = "setup"
                act["t1"] = now
                self.count = 0
                self.pub.pop("inv", None)
                self._dirty = True
                self.note("session", act["kind"])
            else:
                theirs = p.get("inv")
                if theirs and theirs.get("to") == self.id and self.id > p["id"]:
                    # We invited each other at once: the lower id's invite stands.
                    self.seen.add(theirs.get("sid"))
                    self.accept(now, p, theirs)
                else:
                    self.face(self.px(p, now))
            return
        if p is None:
            return self.end(now, (8.0, 16.0))
        if p.get("sid") != act["sid"] and now - act["t1"] >= 1.6:
            # They stopped. If we were mid-activity, call it finished; else abort.
            if act["phase"] == "setup":
                self.note("session-lost", act["kind"])
                return self.end(now, (8.0, 16.0))
            if act["kind"] == "tag":
                if int(p.get("tags", 0)) >= act.get("mt", 10 ** 6):
                    return self.tag_over(now, p)
                return self.end(now, (8.0, 16.0))
            return self.done(now, p["id"], 1)
        getattr(self, "_" + act["kind"])(now, p)

    # tag ---------------------------------------------------------------------
    def _tag(self, now, p):
        a, act = self.app, self.act
        inviter = act["role"] == "inviter"
        px = self.px(p, now)
        dist = abs(px - a.x)
        self.face(px)
        self.look_at(p)
        if act["phase"] == "setup":
            if now - act["t1"] > 11.0:
                return self.end(now, (8.0, 16.0))
            if inviter:
                if "arrived" not in act:
                    if dist > 84.0 and now - act["t1"] < 7.0:
                        self.move_toward(px - (1 if px >= a.x else -1) * 76.0, 3.4)
                        return
                    act["arrived"] = now
                    self.stand()
                    self.emote("tag!", 70)
                    self.hop(5.0)
                    return
                self.stand()
                if now - act["arrived"] >= 0.9:
                    act["phase"] = "play"
                    act["t2"] = now
                    act["mt"] = self.rng.randint(4, 7)
                    lo, hi = self.span()
                    width = 640.0
                    if hi - lo <= width:
                        ar = (lo, hi)
                    else:
                        c = max(lo + width / 2, min(hi - width / 2, (a.x + px) / 2))
                        ar = (c - width / 2, c + width / 2)
                    a.soc_lo, a.soc_hi = ar
                    self.pub.update({"ph": "play", "mt": act["mt"], "ar": [round(ar[0], 1), round(ar[1], 1)]})
                    self._dirty = True
                    self.note("tag", "play-start", act["mt"])
            else:
                self.stand()
                if dist < 150.0 and not act.get("braced"):
                    act["braced"] = True
                    self.emote("!", 50)
                    self.hop(3.5)
                if p.get("ph") == "play":
                    act["phase"] = "play"
                    act["t2"] = now
                    act["mt"] = int(p.get("mt", 6))
                    ar = p.get("ar")
                    if ar:
                        a.soc_lo, a.soc_hi = float(ar[0]), float(ar[1])
                    act["freeze_until"] = now + 0.95        # runner gets a head start
            return

        # -- playing --
        cnt = self.count
        if p.get("sid") == act["sid"]:
            cnt = max(cnt, int(p.get("tags", 0)))
        if cnt != self.count:                                # they tagged me
            self.count = cnt
            act["freeze_until"] = now + 0.9
            self.emote("!", 50)
            a.squash(1.2, 0.85)
            self._dirty = True
        if self.count >= act["mt"] or now - act["t2"] > 45.0:
            return self.tag_over(now, p)
        lo, hi = self.span()
        # The one who starts as "it" is the invited pet; every tag flips it.
        i_chase = ((self.count % 2) == 0) == (not inviter)
        if i_chase:
            if not p.get("fl", True):                         # runner is in mid-leap: watch it sail over
                act["freeze_until"] = max(act.get("freeze_until", 0.0), now + 0.6)
            if now < act.get("freeze_until", 0.0):
                self.stand()
                return
            a.state = "chase"
            a.soc_vx = math.copysign(4.3, px - a.x) if dist > 6.0 else 0.0
            if dist < 38.0 and abs(float(p["y"]) - a.y) < 34.0 and not a.hopping:
                self.count += 1
                self._dirty = True
                self.emote("tag!", 60)
                self.hop(4.5)
                self.note("tag", "tagged", self.count)
        else:
            a.state = "run"
            if a.hopping:
                return                                         # mid-dodge: let the jump play out
            away = 1 if a.x >= px else -1
            room = (hi - a.x) if away > 0 else (a.x - lo)
            if room < 90.0 and dist < 125.0:
                # Pinned against the wall right next to the chaser (we were just
                # tagged there): slip past it to the open side while it's frozen.
                away = -away
                a.soc_vx = away * 4.6
                a.facing = away
                act["fumble"] = None
                return
            if room < 90.0 and dist < 240.0:                   # cornered
                if act.get("fumble") is None:
                    act["fumble"] = self.rng.random() < 0.45    # sometimes we just don't make it
                if (not act["fumble"]) and 125.0 < dist < 190.0 and now >= act.get("hop_cd", 0.0):
                    if self.hop(9.0):                           # leap over the chaser
                        act["hop_cd"] = now + 1.6
                        act["fumble"] = None
                        a.soc_vx = -away * 4.9
                        a.facing = -away
                        return
                self.stand()
                a.facing = -away
            else:
                act["fumble"] = None
                a.soc_vx = away * 4.6
                a.facing = away

    def tag_over(self, now, p):
        a = self.app
        self.emote("whew", 100)
        a.happy_ticks = 70
        a.squash(1.1, 0.92)
        self.done(now, p["id"], 2)
        if self.rng.random() < 0.5:
            self.nap_plan = {"at": now + 1.2, "until": now + 6.0}

    # stroll ------------------------------------------------------------------
    def _stroll(self, now, p):
        a, act = self.app, self.act
        leader = act["role"] == "inviter"
        px = self.px(p, now)
        dist = abs(px - a.x)
        self.look_at(p)
        if now - act["t1"] > 26.0:
            return self.end(now, (6.0, 12.0))
        ph = act["phase"]
        if ph == "setup":
            self.face(px)
            if leader:
                self.stand()
                if dist < 100.0 or now - act["t1"] > 6.0:
                    lo, hi = self.span()
                    d = 1 if (hi - a.x) > (a.x - lo) else -1
                    if self.rng.random() < 0.3:
                        d = -d
                    dest = max(lo + 40.0, min(hi - 40.0, a.x + d * self.rng.uniform(260.0, 520.0)))
                    if abs(dest - a.x) < 140.0:
                        dest = max(lo + 40.0, min(hi - 40.0, a.x - d * 300.0))
                    act["dest"] = dest
                    act["phase"] = "go"
                    self.pub.update({"ph": "go", "dest": round(dest, 1)})
                    self.emote("note", 80)
                    self._dirty = True
            else:
                if dist > 100.0:
                    self.move_toward(px - (1 if px >= a.x else -1) * 70.0, 3.4)
                else:
                    self.stand()
                if p.get("ph") == "go":
                    act["phase"] = "go"
            return
        if ph == "go":
            if leader:
                if self.move_toward(act["dest"], 2.3, stop=4.0):
                    act["phase"] = "rest"
                    act["t3"] = now
                    self.pub["ph"] = "rest"
                    self._dirty = True
                    self.emote("heart", 90)
            else:
                lf = 1 if int(p.get("f", 1)) >= 0 else -1
                dx = (px - lf * 58.0) - a.x
                v = max(-3.6, min(3.6, dx * 0.12 + float(p.get("vx", 0.0))))
                if abs(v) < 0.3:
                    self.stand()
                else:
                    a.state = "approach"
                    a.soc_vx = v
                a.facing = lf
                if p.get("ph") == "rest":
                    act["phase"] = "rest"
                    act["t3"] = now
                    self.emote("heart", 90)
            return
        self.stand()                                           # resting side by side
        if not leader:
            a.facing = 1 if int(p.get("f", 1)) >= 0 else -1
        if now - act["t3"] > 2.6:
            self.done(now, p["id"], 1)

    # dance -------------------------------------------------------------------
    def _dance(self, now, p):
        a, act = self.app, self.act
        inviter = act["role"] == "inviter"
        px = self.px(p, now)
        dist = abs(px - a.x)
        self.face(px)
        self.look_at(p)
        if act["phase"] == "setup":
            if now - act["t1"] > 10.0:
                return self.end(now, (8.0, 16.0))
            if inviter:
                if dist > 96.0 and now - act["t1"] < 7.0:
                    self.move_toward(px - (1 if px >= a.x else -1) * 90.0, 3.2)
                    return
                act["phase"] = "dance"
                act["t2"] = now
                self.pub.update({"ph": "dance", "dt": round(now, 3)})
                self._dirty = True
                self.emote("note", 80)
            else:
                self.stand()
                if p.get("ph") == "dance":
                    act["phase"] = "dance"
                    act["t2"] = float(p.get("dt", now))
            return
        a.state = "dance"
        a.soc_vx = 0.0
        beat = int((now - act["t2"]) / 0.45)
        if beat != act.get("beat"):
            act["beat"] = beat
            self.hop(3.6)
            if beat % 3 == 0:
                self.emote("note", 50)
        if now - act["t2"] > 4.6:
            a.happy_ticks = 60
            self.done(now, p["id"], 1)


# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
@dataclass
class Config:
    fps: int = 60
    cursor_play: bool = True     # pets grab your cursor during "tug play"
    perch: bool = True           # walk on top of other windows
    pin_terminal: bool = True    # keep the launching console above the box
    scale: float = 0.0           # 0 = auto from system DPI
    max_pets: int = 8            # most shimejis out on the desktop at once
    start_desktop: bool = False  # True for a pet process (no box)
    social: bool = True          # pets greet / nap / play with each other
    social_rate: float = 1.0     # how often (1 = default, 3 = three times as often)


# ----------------------------------------------------------------------------
# One pet (physics, input, drawing). The launcher subclasses this for the box.
# ----------------------------------------------------------------------------
class ShimejiApp:
    BOX_W, BOX_H = 620, 460
    PET_WIN = 160          # desktop window size
    BUF = 156              # sprite buffer size
    R = 30                 # collision radius
    PICKUP = R + 34
    GRAVITY = 0.62
    WALK = 3.4
    CLIMB = 3.0
    KEY = (255, 0, 255)    # transparent colour on the desktop
    CAPTION = "Shimeji XL"

    def __init__(self, cfg: Config, win: Win32, settings: Settings, char_key="cat", start=None, parent_gone=None):
        self.cfg = cfg
        self.win = win
        self.settings = settings
        self.k = win.k
        self.running = True
        self.parent_gone = parent_gone
        self.mode = "desktop" if cfg.start_desktop else "box"

        self.terminal_hwnd = win.foreground_window() if cfg.pin_terminal else None
        if cfg.pin_terminal:
            win.set_topmost(self.terminal_hwnd, True)
        self.work = win.get_work_area()

        pygame.init()
        self.clock = pygame.time.Clock()
        self.font = pygame.font.SysFont("Consolas", max(12, self._P(16)))
        self.big_font = pygame.font.SysFont("Consolas", max(14, self._P(20)), bold=True)
        self.z_font = pygame.font.SysFont("Consolas", max(14, self._P(22)), bold=True)
        self.buf = pygame.Surface((self._P(self.BUF), self._P(self.BUF)), pygame.SRCALPHA)

        # motion state
        self.x, self.y = self.BOX_W / 2.0, self.BOX_H - self.R
        self.vx = self.vy = 0.0
        self.scale_x = self.scale_y = 1.0
        self.state = "sit"
        self.facing = 1
        self.facing_cooldown = 0
        self.tick = 0
        self.timer = 120
        self.blink_timer = 140
        self.blinking = False
        self.push_dir = (1, 0)
        self.push_cooldown = 180
        self.leap_cooldown = random.randint(480, 900)
        self.tug_ticks_left = 0
        self.sleep_ticks = 0
        self.sleep_grace = 0       # after going to sleep, ignore the cursor for a bit
        self.happy_ticks = 0
        self.yawn_ticks = 0
        self.hearts = []           # [dx, dy, life, max_life] relative to the pet
        self.look = (0.0, 0.0)     # where the eyes point (-1..1)
        self.hide_ticks = 0        # >0: pet is temporarily absent (box only)
        self.hidden = False        # all-pets hotkey (desktop only)

        # set by Social (desktop pets); the physics reads them
        self.social = None
        self.soc_vx = 0.0          # horizontal speed Social wants in its states
        self.soc_lo = self.soc_hi = None   # optional play-area limits
        self.hopping = False
        self.hop_t = 0
        self.cur_seg = None        # the ledge I'm standing on (None = desktop floor)
        self.wave_ticks = 0
        self.emote = None          # [text / icon name, ticks left, ticks total]

        self.dragging = False
        self.drag_offset = (0.0, 0.0)
        self.prev_drag = (0.0, 0.0)
        self.throw_vx = self.throw_vy = 0.0
        self.press = (0, 0.0, 0.0)

        self.segments = []
        self.stand_hwnd = None
        self.stand_pos = (0.0, 0.0)
        self.on_floor = True
        self._hk = {"Q": False, "B": False, "H": False, "S": False}
        self.mx = self.my = 0.0

        if self.mode == "box":
            self._create_box_window()
        else:
            sx, sy, sf = start if start else self._default_start()
            self.facing = 1 if sf >= 0 else -1
            self._create_desktop_window(sx, sy)
        self.registry = Registry(settings.root, self.k)
        self.character = self.registry.get(char_key) or self.registry.items[0]
        if self.mode == "desktop" and cfg.social:
            self.social = Social(self, rate=cfg.social_rate)

    # -- helpers -------------------------------------------------------------
    def _P(self, v):
        return int(round(v * self.k))

    def _default_start(self):
        l, t, r, b = self.work
        return (l + r) / 2.0, t + 120.0, 1

    def bounds(self):
        R = self.R
        if self.mode == "box":
            return float(R), float(R), float(self.BOX_W - R), float(self.BOX_H - R)
        l, t, r, b = self.work
        return l + R, t + R, r - R, b - R

    def ground(self, x, feet):
        """Highest surface at or below `feet` under x. Returns (y, Seg|None)."""
        best = self.bounds()[3] + self.R
        seg = None
        if self.mode == "desktop":
            for s in self.segments:
                if s.l <= x <= s.r and feet - 3 <= s.top < best:
                    best, seg = s.top, s
        return best, seg

    def squash(self, sx, sy):
        self.scale_x, self.scale_y = sx, sy

    def face_toward(self, dx, dy, min_gap=18.0, force=False):
        if self.facing_cooldown > 0 and not force:
            return
        if abs(dx) <= min_gap:
            if dy < -12.0 and self.facing != 1:
                self.facing = 1
                self.facing_cooldown = 14
            return
        desired = 1 if dx > 0 else -1
        if desired != self.facing:
            self.facing = desired
            self.facing_cooldown = 14

    # -- windows -------------------------------------------------------------
    def _create_box_window(self):
        pos = self.settings["box_pos"]
        if isinstance(pos, (list, tuple)) and len(pos) == 2:
            l, t, r, b = self.work
            x = max(l - self.BOX_W + 120, min(r - 120, float(pos[0])))
            y = max(t, min(b - 80, float(pos[1])))
            os.environ["SDL_VIDEO_WINDOW_POS"] = f"{self._P(x)},{self._P(y)}"
        self.screen = pygame.display.set_mode((self._P(self.BOX_W), self._P(self.BOX_H)))
        os.environ.pop("SDL_VIDEO_WINDOW_POS", None)
        pygame.display.set_caption(self.CAPTION)
        self.hwnd = pygame.display.get_wm_info()["window"]

    def _create_desktop_window(self, gx, gy):
        win = self.win
        min_x, min_y, max_x, max_y = self.bounds()
        self.x = max(min_x, min(max_x, gx))
        self.y = max(min_y, min(max_y, gy))
        # Ask SDL to create the window where the pet is, so it doesn't flash
        # up in the middle of the screen first.
        os.environ["SDL_VIDEO_WINDOW_POS"] = (
            f"{self._P(self.x - self.PET_WIN / 2)},{self._P(self.y - self.PET_WIN / 2)}"
        )
        self.screen = pygame.display.set_mode((self._P(self.PET_WIN),) * 2, pygame.NOFRAME)
        os.environ.pop("SDL_VIDEO_WINDOW_POS", None)
        pygame.display.set_caption(self.CAPTION)
        self.hwnd = pygame.display.get_wm_info()["window"]

        style = win.get_style(self.hwnd)
        style &= ~(win.WS_CAPTION | win.WS_THICKFRAME | win.WS_MINIMIZEBOX | win.WS_MAXIMIZEBOX | win.WS_SYSMENU)
        win.set_style(self.hwnd, style)
        win.set_exstyle(self.hwnd, win.get_exstyle(self.hwnd) | win.WS_EX_LAYERED | win.WS_EX_TOOLWINDOW)
        win.set_colorkey(self.hwnd, self.KEY)
        self.screen.fill(self.KEY)
        win.set_pos(
            self.hwnd, win.HWND_TOPMOST,
            self.x - self.PET_WIN / 2, self.y - self.PET_WIN / 2, self.PET_WIN, self.PET_WIN,
            win.SWP_NOACTIVATE | win.SWP_FRAMECHANGED,
        )
        self.vx = self.facing * 3.0
        self.vy = -5.5
        self.state = "fall"
        self.timer = 80
        self.squash(0.85, 1.18)
        self.refresh_segments()

    def reset_drop(self):
        """Drop in from the top of the box."""
        self.x, self.y = self.BOX_W / 2.0, self.R + 36.0
        self.vx = self.vy = 0.0
        self.state = "fall"
        self.timer = 90
        self.squash(0.85, 1.18)

    # -- behaviours ----------------------------------------------------------
    def trigger_shove(self, forced_dir=None):
        if self.mode != "box":
            return
        R = self.R
        self.push_dir = forced_dir if forced_dir is not None else random.choice([(-1, 0), (1, 0), (0, 1)])
        if self.push_dir[0] == -1:
            self.x = float(R)
            self.facing = -1
        elif self.push_dir[0] == 1:
            self.x = float(self.BOX_W - R)
            self.facing = 1
        elif self.push_dir[1] == 1:
            self.y = float(self.BOX_H - R)
        self.vx = self.vy = 0.0
        self.state = "push"
        self.timer = random.randint(55, 90)
        self.push_cooldown = random.randint(220, 420)
        self.squash(1.22, 0.82)

    def start_leap(self, tx, ty):
        dx, dy = tx - self.x, ty - self.y
        self.face_toward(dx, dy, force=True)
        self.vx = max(-10.5, min(10.5, dx * 0.08))
        upward_boost = min(0.0, dy * 0.07)
        self.vy = max(-13.0, -6.5 + upward_boost)
        self.state = "leap"
        self.timer = 60
        self.leap_cooldown = random.randint(600, 1200)
        self.squash(0.82, 1.24)

    def pet_it(self):
        """A short click: happy hop + hearts."""
        self.dragging = False
        self.state = "fall"
        self.vx, self.vy = 0.0, -5.5
        self.happy_ticks = 80
        self.squash(0.9, 1.15)

    def go_to_sleep(self):
        self.state = "sleep"
        self.sleep_ticks = random.randint(900, 2400)
        self.sleep_grace = 90
        self.vx = 0.0

    def refresh_segments(self):
        if self.mode == "desktop" and self.cfg.perch:
            self.segments = build_segments(self.win.list_windows(skip={self.hwnd}), self.work, self.R)
        else:
            self.segments = []

    def carry_with_window(self):
        """If we're standing on a window and it moves, move with it."""
        h = self.stand_hwnd
        if not h or self.mode != "desktop":
            return
        r = self.win.extended_rect(h)
        if r is None:
            self.stand_hwnd = None
            return
        dx, dy = r[0] - self.stand_pos[0], r[1] - self.stand_pos[1]
        if abs(dx) > 800 or abs(dy) > 800:
            self.stand_hwnd = None
            return
        if dx or dy:
            self.x += dx
            self.y += dy
            for s in self.segments:
                if s.hwnd == h:
                    s.l += dx
                    s.r += dx
                    s.top += dy
                    s.wl += dx
                    s.wt += dy
            self.stand_pos = (r[0], r[1])
            min_x, min_y, max_x, max_y = self.bounds()
            self.x = max(min_x, min(max_x, self.x))
            self.y = max(min_y, min(max_y, self.y))

    def toggle_hidden(self):
        self.hidden = not self.hidden
        self.win.show_window(self.hwnd, not self.hidden)

    # -- input ---------------------------------------------------------------
    def poll_hotkeys(self):
        for letter in ("Q", "B", "H", "S"):
            down = self.win.chord(letter)
            if down and not self._hk[letter]:
                self.on_hotkey(letter)
            self._hk[letter] = down

    def on_hotkey(self, letter):
        if letter == "Q":
            self.running = False
        elif self.mode == "desktop":
            if letter == "B":          # send home = close this pet
                self.running = False
            elif letter == "H":
                self.toggle_hidden()
            elif letter == "S" and self.social is not None:
                self.social.paused = not self.social.paused
                self.emote = ["solo" if self.social.paused else "pals!", 70, 70]

    def toggle_cursor_play(self):
        self.cfg.cursor_play = not self.cfg.cursor_play

    def on_key(self, event):
        if event.key == pygame.K_ESCAPE:
            self.running = False
        elif self.dragging:
            return
        elif event.key == pygame.K_p and self.mode == "box":
            self.trigger_shove()
        elif event.key == pygame.K_c:
            self.toggle_cursor_play()

    def handle_events(self, events, lx, ly):
        mx, my = self.mx, self.my
        for event in events:
            if event.type == pygame.QUIT:
                self.running = False
            elif event.type == pygame.KEYDOWN:
                self.on_key(event)
            elif event.type == pygame.MOUSEBUTTONDOWN and event.button in (1, 2, 3):
                if self.mode == "box":
                    cx, cy = event.pos[0] / self.k, event.pos[1] / self.k
                    hit = self.hide_ticks == 0 and (
                        math.hypot(cx - self.x, cy - self.y) <= self.PICKUP
                        or math.hypot(cx - self.x, cy - (self.y - 22)) <= self.PICKUP * 0.85
                    )
                else:
                    hit = True
                if not hit:
                    continue
                if event.button == 2:
                    if self.mode == "desktop":
                        self.running = False       # middle-click: send this pet home
                    continue
                if event.button == 3:
                    if self.on_floor and not self.dragging:
                        self.go_to_sleep()
                    continue
                self.dragging = True
                self.state = "drag"
                self.tug_ticks_left = 0
                self.happy_ticks = 0
                self.drag_offset = (self.x - mx, self.y - my)
                self.prev_drag = (self.x, self.y)
                self.vx = self.vy = 0.0
                self.throw_vx = self.throw_vy = 0.0
                self.press = (self.tick, lx, ly)
                self.squash(0.9, 1.12)
            elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and self.dragging:
                self.dragging = False
                held = self.tick - self.press[0]
                moved = math.hypot(lx - self.press[1], ly - self.press[2])
                if held <= 20 and moved < 8:
                    self.pet_it()
                else:
                    self.vx = max(-20.0, min(20.0, self.throw_vx * 0.85))
                    self.vy = max(-20.0, min(20.0, self.throw_vy * 0.85))
                    self.state = "fall"
                    self.squash(1.12, 0.9)

    # -- one frame -----------------------------------------------------------
    def frame(self):
        win = self.win
        self.tick += 1
        for name in ("push_cooldown", "leap_cooldown", "facing_cooldown"):
            if getattr(self, name) > 0:
                setattr(self, name, getattr(self, name) - 1)

        self.scale_x += (1.0 - self.scale_x) * 0.22
        self.scale_y += (1.0 - self.scale_y) * 0.22
        if self.wave_ticks > 0:
            self.wave_ticks -= 1
        if self.emote is not None:
            self.emote[1] -= 1
            if self.emote[1] <= 0:
                self.emote = None

        self.blink_timer -= 1
        blinking = False
        if self.blink_timer <= 0:
            blinking = True
            if self.blink_timer <= -7:
                self.blink_timer = random.randint(90, 210)
        self.blinking = blinking

        lx, ly = win.get_cursor()
        self.poll_hotkeys()
        if self.parent_gone is not None and self.parent_gone.is_set():
            self.running = False        # the box was closed: go home
        events = pygame.event.get()

        if self.hidden:
            for ev in events:
                if ev.type == pygame.QUIT:
                    self.running = False
            self.clock.tick(self.cfg.fps)
            return

        # Ride along with the window we're standing on *before* the ledge list
        # is refreshed, so the refresh and the carry never both apply the move.
        self.carry_with_window()
        if self.mode == "desktop":
            if self.tick % 180 == 0:
                self.work = win.get_work_area()
                win.set_topmost(self.hwnd, True)
            if self.tick % 8 == 0:
                self.refresh_segments()

        if self.mode == "box":
            ox, oy = win.client_origin(self.hwnd)
            self.mx, self.my = lx - ox, ly - oy
        else:
            self.mx, self.my = lx, ly
        mx, my = self.mx, self.my

        self.handle_events(events, lx, ly)

        if self.hide_ticks > 0:
            self.hide_ticks -= 1
            if self.hide_ticks == 0:
                self.reset_drop()
            self.render()
            return

        min_x, min_y, max_x, max_y = self.bounds()

        # hearts float up beside the head
        if self.happy_ticks > 0:
            self.happy_ticks -= 1
            if self.happy_ticks % 7 == 0:
                self.hearts.append([random.choice((-1, 1)) * random.uniform(24, 38), -28.0, 42, 42])
        for h in self.hearts:
            h[1] -= 0.7
            h[2] -= 1
        self.hearts = [h for h in self.hearts if h[2] > 0]

        # eyes follow the cursor
        self.look = (
            max(-1.0, min(1.0, (mx - self.x) / 220.0)),
            max(-1.0, min(1.0, (my - self.y) / 220.0)),
        )

        if self.social is not None:
            self.social_tick()
            if self.social is not None and self.social.look is not None:
                self.look = self.social.look      # looking at a friend

        if self.dragging:
            self.stand_hwnd = None
            new_x = max(min_x, min(max_x, mx + self.drag_offset[0]))
            new_y = max(min_y, min(max_y, my + self.drag_offset[1]))
            self.throw_vx = self.throw_vx * 0.35 + (new_x - self.prev_drag[0]) * 0.65
            self.throw_vy = self.throw_vy * 0.35 + (new_y - self.prev_drag[1]) * 0.65
            self.x, self.y = new_x, new_y
            self.prev_drag = (self.x, self.y)
            self.state = "drag"
            self.on_floor = False
        else:
            self.step_physics(mx, my, lx, ly, (min_x, min_y, max_x, max_y))

        self.render()

    def social_tick(self):
        try:
            self.social.update()
        except Exception:
            # Never let the social layer take the pet down: report once, carry on alone.
            traceback.print_exc()
            try:
                self.social.leave()
            except Exception:
                pass
            self.social = None
            self.soc_vx = 0.0
            self.soc_lo = self.soc_hi = None
            self.hopping = False
            self.wave_ticks = 0
            if self.state in SOCIAL_STATES:
                self.state = "sit"
                self.timer = 90

    def step_physics(self, mx, my, lx, ly, bounds):
        R, G = self.R, self.GRAVITY
        win = self.win
        min_x, min_y, max_x, max_y = bounds

        ground_y, seg = self.ground(self.x, self.y + R)
        self.cur_seg = seg
        on_floor = self.y + R >= ground_y - 0.5
        on_ceiling = self.y <= min_y + 0.5
        on_left = self.x <= min_x + 0.5
        on_right = self.x >= max_x - 0.5
        self.on_floor = on_floor

        dx, dy = mx - self.x, my - self.y
        dist = math.hypot(dx, dy)

        if self.sleep_grace > 0:
            self.sleep_grace -= 1
        if self.state == "sleep" and dist < 75 and self.sleep_grace == 0:
            self.state = "sit"
            self.timer = 60
            self.face_toward(dx, dy)

        # an occasional yawn while idling
        if self.state == "sit" and on_floor:
            if self.yawn_ticks > 0:
                self.yawn_ticks -= 1
            elif random.random() < 0.0012:
                self.yawn_ticks = 55
        else:
            self.yawn_ticks = 0

        if (
            self.mode == "box"
            and self.state not in ("push", "drag", "fall", "leap", "tug_play")
            and self.push_cooldown == 0
            and random.random() < 0.009
        ):
            self.trigger_shove()

        if (
            self.state in ("sit", "walk", "hang")
            and self.leap_cooldown == 0
            and 65 < dist < 240
            and random.random() < 0.008
        ):
            self.start_leap(mx, my)

        if self.state == "push" and self.mode == "box":
            self.timer -= 1
            px_d, py_d = self.push_dir
            wx, wy, ww, wh = win.get_window_rect(self.hwnd)
            wl, wt, wr, wb = self.work
            if px_d == -1:
                self.x = min_x
                self.facing = -1
                if self.timer % 2 == 0:
                    win.move_window(self.hwnd, max(wl, wx - 8), wy)
            elif px_d == 1:
                self.x = max_x
                self.facing = 1
                if self.timer % 2 == 0:
                    win.move_window(self.hwnd, min(wr - ww, wx + 8), wy)
            elif py_d == 1:
                self.y = max_y
                if self.timer % 2 == 0:
                    win.move_window(self.hwnd, wx, min(wb - wh, wy + 8))
            if self.timer <= 0:
                self.state = "fall"
                self.vx = -px_d * 2.5
                self.vy = -2.0

        elif self.state == "leap":
            self.timer -= 1
            self.vy += G * 0.85
            self.x += self.vx
            self.y += self.vy
            if math.hypot(mx - self.x, my - self.y) <= R + 24:
                if self.cfg.cursor_play:
                    self.state = "tug_play"
                    self.tug_ticks_left = random.randint(45, 75)
                    self.vx = self.vy = 0.0
                    self.squash(1.26, 0.78)
                else:                      # nothing to tug on: just be pleased
                    self.state = "fall"
                    self.vx *= 0.3
                    self.happy_ticks = 60
            elif self.timer <= 0:
                self.state = "fall"

        elif self.state == "tug_play":
            self.tug_ticks_left -= 1
            bat_x = math.sin(self.tick * 0.45) * 16.0
            self.x = max(min_x, min(max_x, mx + bat_x))
            self.y = max(min_y, min(max_y, my + 16.0))
            if self.tug_ticks_left % 16 == 0:
                self.facing = 1 if bat_x >= 0 else -1
            if self.cfg.cursor_play:
                wl, wt, wr, wb = self.work
                if self.mode == "box":
                    wl, wt, wr, wb = -1e9, -1e9, 1e9, 1e9
                win.set_cursor(
                    max(wl + 10, min(wr - 10, lx + math.sin(self.tick * 0.45) * 8)),
                    max(wt + 10, min(wb - 10, ly + 11)),
                )
            if self.tug_ticks_left <= 0:
                self.state = "fall"
                self.vx = self.facing * 2.5
                self.vy = -1.5

        elif self.state in ("climb_left", "climb_right"):
            left = self.state == "climb_left"
            self.x = min_x if left else max_x
            self.vx = 0.0
            self.facing = -1 if left else 1
            self.timer -= 1
            self.vy = -self.CLIMB
            if on_ceiling or self.y <= min_y + 1.0:
                self.y = min_y
                self.facing = 1 if left else -1
                self.state = "hang"
                self.timer = random.randint(90, 180)
                self.vy = 0.0
                self.squash(1.15, 0.85)
            elif self.timer <= 0:
                self.state = "fall"
                self.vx = -self.facing * 3.5
                self.vy = -2.5
                self.squash(0.85, 1.18)

        elif self.state == "hang":
            self.y = min_y
            self.vx = self.facing * 1.8
            self.vy = 0.0
            self.timer -= 1
            if self.x <= min_x:
                self.x = min_x
                self.facing = 1
            elif self.x >= max_x:
                self.x = max_x
                self.facing = -1
            if self.timer <= 0:
                self.state = "fall"
                self.vx = self.facing * 1.5
                self.vy = 0.5
                self.squash(0.88, 1.15)

        elif self.state in SOCIAL_STATES:
            # Social decides where to go (soc_vx) and when to hop; this keeps us
            # on the ground and inside the walkable range.
            lo, hi = min_x, max_x
            if self.cur_seg is not None:
                lo, hi = max(lo, self.cur_seg.l), min(hi, self.cur_seg.r)
            if self.soc_lo is not None:
                lo = max(lo, self.soc_lo)
            if self.soc_hi is not None:
                hi = min(hi, self.soc_hi)
            lo, hi = lo + 3.0, hi - 3.0
            if hi < lo:
                lo = hi = (lo + hi) / 2.0
            if self.hopping:
                self.hop_t += 1
                if on_floor and self.hop_t > 2:        # landed
                    self.hopping = False
                    self.squash(1.2, 0.82)
            if not on_floor and not self.hopping:
                self.state = "fall"                    # the ledge went away
                self.soc_vx = 0.0
            self.vx = self.soc_vx
            if (self.x + self.vx < lo and self.vx < 0) or (self.x + self.vx > hi and self.vx > 0):
                self.vx = 0.0
            if on_floor and not self.hopping:
                self.vy = 0.0
            else:
                self.vy += G

        elif self.state == "sleep":
            self.vx = 0.0
            self.sleep_ticks -= 1
            if not on_floor:                    # floor vanished (window closed/moved)
                self.state = "fall"
            else:
                self.vy = 0.0
                if self.sleep_ticks <= 0:
                    self.state = "sit"
                    self.timer = random.randint(60, 120)
                    self.squash(1.1, 0.92)

        else:
            if self.state != "fall":
                if on_floor:
                    self.timer -= 1
                    if self.state == "walk":
                        self.vx = self.facing * self.WALK
                        if seg is not None:       # don't always stroll off a ledge
                            nxt = self.x + self.vx
                            if (nxt < seg.l or nxt > seg.r) and random.random() < 0.7:
                                self.facing = -self.facing
                                self.vx = self.facing * self.WALK
                        if self.timer <= 0:
                            self.state = "sit"
                            self.timer = random.randint(90, 180)
                            self.vx = 0.0
                    else:
                        self.vx = 0.0
                        if self.timer <= 0:
                            roll = random.random()
                            if roll < 0.55:
                                self.state = "walk"
                                self.facing = random.choice([-1, 1])
                                self.vx = self.facing * self.WALK
                                self.timer = random.randint(90, 200)
                            elif roll < 0.80:
                                self.go_to_sleep()
                            else:
                                # head for a side wall and climb to the ceiling
                                self.facing = -1 if random.random() < 0.5 else 1
                                self.state = "walk"
                                self.vx = self.facing * (self.WALK * 1.15)
                                self.timer = 260
                else:
                    if self.state in ("sit", "walk"):
                        self.state = "fall"       # stepped off a ledge
                    self.vx *= 0.96

                if on_left and not on_ceiling and random.random() < 0.75:
                    self.state = "climb_left"
                    self.timer = random.randint(140, 260)
                    self.vy = -self.CLIMB
                elif on_right and not on_ceiling and random.random() < 0.75:
                    self.state = "climb_right"
                    self.timer = random.randint(140, 260)
                    self.vy = -self.CLIMB
            self.vy += G

        prev_feet = self.y + R
        if self.state not in ("push", "hang", "leap", "tug_play"):
            self.x += self.vx
            self.y += self.vy

        # side walls
        if self.x <= min_x:
            self.x = min_x
            if abs(self.vx) > 3.0:
                self.squash(0.76, 1.24)
            if self.state not in ("hang", "tug_play", "push") and not on_ceiling:
                self.state = "climb_left"
                self.timer = random.randint(140, 260)
                self.vx, self.vy = 0.0, -self.CLIMB
            else:
                self.vx = -self.vx * 0.35 if abs(self.vx) > 4.0 else 0.0
        elif self.x >= max_x:
            self.x = max_x
            if abs(self.vx) > 3.0:
                self.squash(0.76, 1.24)
            if self.state not in ("hang", "tug_play", "push") and not on_ceiling:
                self.state = "climb_right"
                self.timer = random.randint(140, 260)
                self.vx, self.vy = 0.0, -self.CLIMB
            else:
                self.vx = -self.vx * 0.35 if abs(self.vx) > 4.0 else 0.0

        # ceiling
        if self.y <= min_y:
            self.y = min_y
            if self.vy < 0:
                self.vy = 0.0
            if self.state in ("climb_left", "climb_right", "fall", "leap"):
                self.state = "hang"
                self.timer = random.randint(90, 180)
                self.vx = self.facing * 1.8

        # floor / ledges
        g_y, g_seg = self.ground(self.x, prev_feet)
        if self.y + R >= g_y:
            self.y = g_y - R
            if self.state in ("fall", "leap"):
                if self.vy > 4.0:
                    self.squash(1.26, 0.75)
                self.vy = 0.0
                self.state = "sit"
                self.timer = random.randint(90, 180)
            else:
                self.vy = 0.0
        standing = self.y + R >= g_y - 0.5
        new_hwnd = g_seg.hwnd if (standing and g_seg is not None) else None
        if new_hwnd != self.stand_hwnd:
            self.stand_hwnd = new_hwnd
            if new_hwnd is not None:
                r = win.extended_rect(new_hwnd)
                if r is None:
                    self.stand_hwnd = None
                else:
                    self.stand_pos = (r[0], r[1])

    # -- drawing -------------------------------------------------------------
    def draw_hud(self):
        """Box only; the launcher draws its title / controls here."""

    def render(self):
        k = self.k
        if self.mode == "box":
            self.screen.fill((245, 242, 236))
            pygame.draw.rect(self.screen, (212, 206, 196), (0, 0, self._P(self.BOX_W), self._P(self.BOX_H)), max(2, self._P(4)))
            self.draw_hud()
            if self.hide_ticks == 0:
                self.draw_pet(self.screen, self.x * k, self.y * k)
        else:
            self.win.move_window(self.hwnd, self.x - self.PET_WIN / 2, self.y - self.PET_WIN / 2)
            self.screen.fill(self.KEY)
            c = self._P(self.PET_WIN / 2)
            self.draw_pet(self.screen, c, c)
        pygame.display.flip()
        self.clock.tick(self.cfg.fps)

    @staticmethod
    def _heart(surf, cx, cy, size, color):
        r = max(2, int(size))
        pygame.draw.circle(surf, color, (int(cx - r * 0.9), int(cy)), r)
        pygame.draw.circle(surf, color, (int(cx + r * 0.9), int(cy)), r)
        pygame.draw.polygon(
            surf, color,
            [(int(cx - r * 1.78), int(cy + r * 0.35)), (int(cx + r * 1.78), int(cy + r * 0.35)), (int(cx), int(cy + r * 2.6))],
        )

    def draw_pet(self, surf, cx, cy):
        k = self.k
        buf = self.buf
        buf.fill((0, 0, 0, 0))
        self.character.draw(self, buf)
        if self.state == "hang":
            buf = pygame.transform.flip(buf, False, True)

        sx, sy = self.scale_x, self.scale_y
        bw = buf.get_width()
        if abs(sx - 1.0) < 0.015 and abs(sy - 1.0) < 0.015:
            sprite = buf
        else:
            size = (max(1, int(bw * sx)), max(1, int(bw * sy)))
            # nearest-neighbour on the desktop: smoothing would blend sprite
            # edges with the magenta colour key and leave pink fringes.
            scaler = pygame.transform.smoothscale if self.mode == "box" else pygame.transform.scale
            sprite = scaler(buf, size)
        surf.blit(sprite, (int(cx - sprite.get_width() / 2), int(cy - sprite.get_height() / 2)))

        for dx, dy, life, max_life in self.hearts:
            size = 3 + 4 * (life / max_life)
            self._heart(surf, cx + dx * k, cy + dy * k, size * k, (255, 110, 140))
        if self.emote is not None:
            self.draw_emote(surf, cx, cy)

    def draw_emote(self, surf, cx, cy):
        """A little speech bubble beside the head ("hi!", a heart, a note...)."""
        kind, left, total = self.emote
        k = self.k
        age = total - left
        grow = min(1.0, (age + 1) / 7.0)
        if left < 10:
            grow *= left / 10.0
        if grow <= 0.05:
            return
        face = self.facing
        bx = cx + face * 36 * k
        by = cy - (44 + math.sin(age * 0.12) * 2) * k
        ink = (58, 54, 72)
        if kind in ("heart", "note"):
            w, h = 28 * k * grow, 26 * k * grow
            img = None
        else:
            img = self.font.render(kind, True, ink)
            w, h = (img.get_width() + 14 * k) * grow, (img.get_height() + 6 * k) * grow
        rect = pygame.Rect(0, 0, max(8, int(w)), max(8, int(h)))
        rect.center = (int(bx), int(by))
        rad = max(4, int(9 * k))
        edge = max(2, int(3 * k))
        pygame.draw.rect(surf, ink, rect.inflate(edge, edge), border_radius=rad + 1)
        pygame.draw.rect(surf, (255, 255, 255), rect, border_radius=rad)
        tx, ty = int(bx - face * 8 * k), rect.bottom       # tail points back at the pet
        t4, t6 = max(2, int(4 * k)), max(3, int(6 * k))
        pygame.draw.polygon(surf, ink, [(tx - t4 - 1, ty - 2), (tx + t4 + 1, ty - 2), (tx - face * t6, ty + t6)])
        pygame.draw.polygon(surf, (255, 255, 255), [(tx - t4 + 1, ty - 3), (tx + t4 - 1, ty - 3), (tx - face * (t6 - 2), ty + t6 - 3)])
        if kind == "heart":
            self._heart(surf, bx, by - 4 * k * grow, 5 * k * grow, (255, 110, 140))
        elif kind == "note":
            u = k * grow
            pygame.draw.circle(surf, ink, (int(bx - 3 * u), int(by + 5 * u)), max(2, int(3.4 * u)))
            pygame.draw.line(surf, ink, (int(bx + 0.2 * u), int(by + 5 * u)), (int(bx + 0.2 * u), int(by - 7 * u)), max(1, int(2 * u)))
            pygame.draw.line(surf, ink, (int(bx + 0.2 * u), int(by - 7 * u)), (int(bx + 6 * u), int(by - 3 * u)), max(1, int(2 * u)))
        else:
            surf.blit(img, (int(bx - img.get_width() / 2), int(by - img.get_height() / 2)))

    # -- main loop -----------------------------------------------------------
    def shutdown(self):
        """Hook for subclasses (save state, stop child processes)."""
        if self.social is not None:
            self.social.leave()

    def run(self):
        try:
            while self.running:
                self.frame()
        finally:
            try:
                self.shutdown()
            finally:
                if self.cfg.pin_terminal:
                    self.win.set_topmost(self.terminal_hwnd, False)
                pygame.quit()


# ----------------------------------------------------------------------------
# Sprite maker screens (shown inside the box window)
# ----------------------------------------------------------------------------
UI_BG = (44, 46, 58)
UI_PANEL = (62, 65, 84)
UI_FG = (235, 235, 240)
UI_DIM = (150, 154, 172)
UI_ACC = (255, 196, 120)
PALETTE = [
    (0, 0, 0), (60, 60, 70), (120, 120, 130), (190, 190, 200), (255, 255, 255), (250, 230, 210),
    (235, 80, 80), (230, 140, 60), (240, 210, 60), (150, 210, 80), (70, 170, 90), (60, 190, 190),
    (70, 130, 230), (60, 70, 170), (150, 90, 210), (230, 110, 190), (120, 70, 40), (190, 130, 80),
    (255, 170, 170), (255, 215, 150), (190, 235, 150), (150, 225, 235), (190, 170, 240), (80, 40, 70),
]


def ui_text(surf, font, text, pos, color=UI_FG, center=False):
    img = font.render(text, True, color)
    x, y = pos
    if center:
        x -= img.get_width() // 2
    surf.blit(img, (int(x), int(y)))
    return img.get_width()


def draw_checker(surf, rect, cell=8):
    x, y, w, h = rect
    for j in range(0, h, cell):
        for i in range(0, w, cell):
            c = (206, 206, 212) if ((i // cell + j // cell) % 2 == 0) else (176, 176, 186)
            pygame.draw.rect(surf, c, (x + i, y + j, min(cell, w - i), min(cell, h - j)))


def in_rect(p, r):
    return r[0] <= p[0] < r[0] + r[2] and r[1] <= p[1] < r[1] + r[3]


def fit_preview(surf, size):
    w, h = surf.get_size()
    m = max(w, h)
    if m <= 64:
        f = max(1, size // m)
        return pygame.transform.scale(surf, (w * f, h * f)) if f > 1 else surf
    f = size / m
    return pygame.transform.smoothscale(surf, (max(1, int(w * f)), max(1, int(h * f))))


class Screen:
    def __init__(self, launcher):
        self.L = launcher

    def handle(self, ev):
        pass

    def draw(self, surf):
        pass


class MakerMenu(Screen):
    def __init__(self, launcher):
        super().__init__(launcher)
        self.msg = ""

    def handle(self, ev):
        L = self.L
        if ev.type == pygame.KEYDOWN:
            if ev.key == pygame.K_ESCAPE:
                L.close_ui()
            elif ev.key == pygame.K_d:
                L.open_ui(PixelEditor(L))
            elif ev.key == pygame.K_o:
                self.msg = L.browse_for_images() or ""

    def draw(self, surf):
        f = self.L.ui_fonts
        surf.fill(UI_BG)
        ui_text(surf, f["l"], "SPRITE MAKER", (310, 28), UI_ACC, center=True)
        pygame.draw.rect(surf, UI_PANEL, (60, 80, 500, 70))
        ui_text(surf, f["m"], "D   draw a pet yourself (pixel editor)", (84, 98))
        pygame.draw.rect(surf, UI_PANEL, (60, 164, 500, 120))
        ui_text(surf, f["m"], "O   import image(s) from your computer", (84, 180))
        ui_text(surf, f["m"], "or just DROP image files / a folder here", (84, 206), UI_ACC)
        ui_text(surf, f["s"], "One image = used for every pose (it gets animated for you).", (84, 238), UI_DIM)
        ui_text(surf, f["s"], "Plain background? It's removed automatically.", (84, 256), UI_DIM)
        pygame.draw.rect(surf, UI_PANEL, (60, 298, 500, 96))
        ui_text(surf, f["s"], "Want custom poses? Name the files:", (84, 308), UI_FG)
        ui_text(surf, f["s"], "idle  sit  walk1 walk2  sleep  climb  hang  fall  drag  happy", (84, 330), UI_DIM)
        ui_text(surf, f["s"], "(anything unnamed: first = idle, the rest = walk frames)", (84, 352), UI_DIM)
        if self.msg:
            ui_text(surf, f["s"], self.msg, (310, 408), (255, 140, 140), center=True)
        ui_text(surf, f["s"], "Esc  back to the box", (310, 432), UI_DIM, center=True)


class PixelEditor(Screen):
    N, CELL, OX, OY = 32, 11, 20, 46
    TABS = ("idle", "walk", "sleep", "climb")
    PAL_X, PAL_Y, SW, GAP, COLS = 392, 46, 24, 4, 6

    def __init__(self, launcher):
        super().__init__(launcher)
        self.canvas = {t: pygame.Surface((self.N, self.N), pygame.SRCALPHA) for t in self.TABS}
        for c in self.canvas.values():
            c.fill((0, 0, 0, 0))
        self.undo = {t: [] for t in self.TABS}
        self.tab = "idle"
        self.tool = "pencil"
        self.color = PALETTE[0]
        self.mirror = True
        self.stroke = None            # (tool, last_cell)
        self.msg = "Left-click draws, right-click erases."
        self.armed = False
        spec = [
            ("Pencil (P)", lambda: self.set_tool("pencil")),
            ("Eraser (E)", lambda: self.set_tool("eraser")),
            ("Fill (F)", lambda: self.set_tool("fill")),
            ("Pick (I)", lambda: self.set_tool("pick")),
            ("Mirror (M)", self.toggle_mirror),
            ("Undo (Z)", self.do_undo),
            ("Clear (X)", self.clear),
            ("Copy idle (C)", self.copy_idle),
            ("Save (S)", self.save),
            ("Cancel (Esc)", self.cancel),
        ]
        self.buttons = [
            (label, fn, (392 + (i % 2) * 110, 184 + (i // 2) * 28, 104, 24))
            for i, (label, fn) in enumerate(spec)
        ]

    # -- canvas ops
    def cur(self):
        return self.canvas[self.tab]

    def set_tool(self, t):
        self.tool = t

    def toggle_mirror(self):
        self.mirror = not self.mirror

    @staticmethod
    def _snap(surf):
        w, h = surf.get_size()
        return [tuple(surf.get_at((x, y))) for y in range(h) for x in range(w)]

    @staticmethod
    def _restore(surf, snap):
        w, h = surf.get_size()
        i = 0
        for y in range(h):
            for x in range(w):
                surf.set_at((x, y), snap[i])
                i += 1

    def push_undo(self):
        st = self.undo[self.tab]
        st.append(self._snap(self.cur()))
        del st[:-40]

    def do_undo(self):
        st = self.undo[self.tab]
        if st:
            self._restore(self.cur(), st.pop())

    def clear(self):
        self.push_undo()
        self.cur().fill((0, 0, 0, 0))

    def copy_idle(self):
        if self.tab == "idle":
            return
        self.push_undo()
        self._restore(self.cur(), self._snap(self.canvas["idle"]))
        self.msg = f"Copied idle into {self.tab} - now tweak it."

    def cell_at(self, p):
        cx, cy = (p[0] - self.OX) // self.CELL, (p[1] - self.OY) // self.CELL
        if 0 <= cx < self.N and 0 <= cy < self.N:
            return int(cx), int(cy)
        return None

    def paint(self, x, y, erase):
        c = (0, 0, 0, 0) if erase else self.color + (255,)
        xs = {x, self.N - 1 - x} if self.mirror else {x}
        for xx in xs:
            self.cur().set_at((xx, y), c)

    def line(self, a, b, erase):
        (x0, y0), (x1, y1) = a, b
        n = max(abs(x1 - x0), abs(y1 - y0), 1)
        for i in range(n + 1):
            self.paint(round(x0 + (x1 - x0) * i / n), round(y0 + (y1 - y0) * i / n), erase)

    def flood(self, x, y):
        surf = self.cur()
        target = tuple(surf.get_at((x, y)))
        new = self.color + (255,)
        if target == new:
            return
        stack = [(x, y)]
        while stack:
            px, py = stack.pop()
            if px < 0 or py < 0 or px >= self.N or py >= self.N:
                continue
            if tuple(surf.get_at((px, py))) != target:
                continue
            surf.set_at((px, py), new)
            stack += [(px + 1, py), (px - 1, py), (px, py + 1), (px, py - 1)]

    # -- flow
    def cancel(self):
        if any(alpha_bbox(c) for c in self.canvas.values()) and not self.armed:
            self.armed = True
            self.msg = "Press Esc / Cancel again to throw this drawing away."
            return
        self.L.close_ui(back=MakerMenu(self.L))

    def save(self):
        frames = {}
        for t in self.TABS:
            if alpha_bbox(self.canvas[t]):
                frames[t] = [self.canvas[t].copy()]
        if "idle" not in frames:
            self.msg = "Draw something on the idle frame first."
            return
        self.armed = False
        self.L.open_ui(NamingScreen(self.L, frames, drawn=True, back=self, default_name="My pet"))

    # -- events
    def handle(self, ev):
        L = self.L
        if ev.type == pygame.KEYDOWN:
            k = ev.key
            if k != pygame.K_ESCAPE:
                self.armed = False
            if k == pygame.K_ESCAPE:
                self.cancel()
            elif k in (pygame.K_TAB, pygame.K_RIGHTBRACKET):
                self.tab = self.TABS[(self.TABS.index(self.tab) + 1) % len(self.TABS)]
            elif k == pygame.K_LEFTBRACKET:
                self.tab = self.TABS[(self.TABS.index(self.tab) - 1) % len(self.TABS)]
            elif k == pygame.K_p:
                self.set_tool("pencil")
            elif k == pygame.K_e:
                self.set_tool("eraser")
            elif k == pygame.K_f:
                self.set_tool("fill")
            elif k == pygame.K_i:
                self.set_tool("pick")
            elif k == pygame.K_m:
                self.toggle_mirror()
            elif k == pygame.K_z:
                self.do_undo()
            elif k == pygame.K_x:
                self.clear()
            elif k == pygame.K_c:
                self.copy_idle()
            elif k == pygame.K_s:
                self.save()
        elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button in (1, 3):
            p = L.logical(ev.pos)
            if ev.button == 1:
                for label, fn, rect in self.buttons:
                    if in_rect(p, rect):
                        self.armed = label.startswith("Cancel") and self.armed
                        fn()
                        return
                for i, t in enumerate(self.TABS):
                    if in_rect(p, (20 + i * 84, 14, 78, 24)):
                        self.tab = t
                        return
                for i, col in enumerate(PALETTE):
                    r = (self.PAL_X + (i % self.COLS) * (self.SW + self.GAP),
                         self.PAL_Y + (i // self.COLS) * (self.SW + self.GAP), self.SW, self.SW)
                    if in_rect(p, r):
                        self.color = col
                        if self.tool in ("eraser", "pick"):
                            self.tool = "pencil"
                        return
            cell = self.cell_at(p)
            if cell is None:
                return
            tool = "eraser" if ev.button == 3 else self.tool
            if tool == "pick":
                c = self.cur().get_at(cell)
                if c[3] > 0:
                    self.color = (c[0], c[1], c[2])
                    self.tool = "pencil"
            elif tool == "fill":
                self.push_undo()
                self.flood(*cell)
            else:
                self.push_undo()
                self.paint(cell[0], cell[1], tool == "eraser")
                self.stroke = (tool, cell)
        elif ev.type == pygame.MOUSEMOTION and self.stroke:
            cell = self.cell_at(L.logical(ev.pos))
            if cell is not None and cell != self.stroke[1]:
                self.line(self.stroke[1], cell, self.stroke[0] == "eraser")
                self.stroke = (self.stroke[0], cell)
        elif ev.type == pygame.MOUSEBUTTONUP:
            self.stroke = None

    # -- drawing
    def draw(self, surf):
        f = self.L.ui_fonts
        surf.fill(UI_BG)
        for i, t in enumerate(self.TABS):
            r = (20 + i * 84, 14, 78, 24)
            full = alpha_bbox(self.canvas[t]) is not None
            pygame.draw.rect(surf, UI_ACC if t == self.tab else UI_PANEL, r)
            ui_text(surf, f["s"], t + ("*" if full else ""), (r[0] + r[2] // 2, r[1] + 4),
                    (40, 36, 30) if t == self.tab else UI_FG, center=True)
        ui_text(surf, f["s"], "Tab: next frame", (366, 18), UI_DIM)

        cv = self.cur()
        for y in range(self.N):
            for x in range(self.N):
                c = cv.get_at((x, y))
                r = (self.OX + x * self.CELL, self.OY + y * self.CELL, self.CELL, self.CELL)
                if c[3] > 0:
                    pygame.draw.rect(surf, (c[0], c[1], c[2]), r)
                else:
                    pygame.draw.rect(surf, (206, 206, 212) if (x + y) % 2 == 0 else (184, 184, 192), r)
        side = self.N * self.CELL
        pygame.draw.rect(surf, UI_DIM, (self.OX - 1, self.OY - 1, side + 2, side + 2), 1)
        if self.mirror:
            mx = self.OX + side // 2
            pygame.draw.line(surf, (255, 120, 120), (mx, self.OY), (mx, self.OY + side), 1)

        for i, col in enumerate(PALETTE):
            r = (self.PAL_X + (i % self.COLS) * (self.SW + self.GAP),
                 self.PAL_Y + (i // self.COLS) * (self.SW + self.GAP), self.SW, self.SW)
            pygame.draw.rect(surf, col, r)
            if col == self.color:
                pygame.draw.rect(surf, UI_ACC, (r[0] - 2, r[1] - 2, r[2] + 4, r[3] + 4), 2)

        for label, fn, r in self.buttons:
            active = (label.startswith("Pencil") and self.tool == "pencil") or \
                     (label.startswith("Eraser") and self.tool == "eraser") or \
                     (label.startswith("Fill") and self.tool == "fill") or \
                     (label.startswith("Pick") and self.tool == "pick") or \
                     (label.startswith("Mirror") and self.mirror)
            pygame.draw.rect(surf, UI_ACC if active else UI_PANEL, r)
            ui_text(surf, f["s"], label, (r[0] + r[2] // 2, r[1] + 4), (40, 36, 30) if active else UI_FG, center=True)

        pv = (392, 336, 64, 64)
        draw_checker(surf, pv, 8)
        surf.blit(pygame.transform.scale(cv, (64, 64)), (pv[0], pv[1]))
        ui_text(surf, f["s"], "preview", (466, 340), UI_DIM)
        ui_text(surf, f["s"], "faces right", (466, 360), UI_DIM)
        ui_text(surf, f["s"], self.msg, (20, 410), UI_ACC)
        ui_text(surf, f["s"], "Fill the idle frame; walk / sleep / climb are optional.", (20, 432), UI_DIM)


class NamingScreen(Screen):
    def __init__(self, launcher, raw, drawn, back=None, default_name="My pet"):
        super().__init__(launcher)
        self.raw = raw
        self.drawn = drawn
        self.back = back
        self.name = default_name[:20]
        self.cutout = True
        self.faces = "right"
        self.frames, self.uniform = None, False
        self.recompute()

    def recompute(self):
        self.frames, self.uniform = prepare_drawn(self.raw) if self.drawn else prepare_import(self.raw, self.cutout)

    def handle(self, ev):
        L = self.L
        if ev.type != pygame.KEYDOWN:
            return
        k = ev.key
        if k == pygame.K_ESCAPE:
            L.close_ui(back=self.back)
        elif k == pygame.K_RETURN:
            L.finish_save(self.name.strip() or "My pet", self.frames, self.uniform, self.faces)
        elif k == pygame.K_BACKSPACE:
            self.name = self.name[:-1]
        elif k == pygame.K_F1 and not self.drawn:
            self.cutout = not self.cutout
            self.recompute()
        elif k == pygame.K_F2:
            self.faces = "left" if self.faces == "right" else "right"
        else:
            ch = getattr(ev, "unicode", "") or ""
            if len(self.name) < 20 and ch and (ch.isalnum() or ch in " -_"):
                self.name += ch

    def draw(self, surf):
        f = self.L.ui_fonts
        surf.fill(UI_BG)
        ui_text(surf, f["l"], "NAME YOUR SHIMEJI", (310, 22), UI_ACC, center=True)
        box = (30, 70, 190, 190)
        draw_checker(surf, box, 10)
        idle = self.frames["idle"][0]
        pv = fit_preview(idle, 170)
        if self.faces == "left":
            pv = pygame.transform.flip(pv, True, False)
        surf.blit(pv, (box[0] + (box[2] - pv.get_width()) // 2, box[1] + (box[3] - pv.get_height()) // 2))
        ui_text(surf, f["s"], "preview", (box[0] + box[2] // 2, box[1] + box[3] + 6), UI_DIM, center=True)

        ui_text(surf, f["m"], "Name:", (250, 76), UI_FG)
        pygame.draw.rect(surf, UI_PANEL, (250, 100, 330, 32))
        caret = "|" if (self.L.tick // 30) % 2 == 0 else " "
        ui_text(surf, f["m"], self.name + caret, (258, 106), UI_ACC)

        poses = ", ".join(f"{st}" + (f" x{len(lst)}" if len(lst) > 1 else "") for st, lst in self.frames.items())
        ui_text(surf, f["s"], "poses: " + poses, (250, 150), UI_FG)
        y = 182
        if not self.drawn:
            ui_text(surf, f["s"], f"F1  background removal: {'ON' if self.cutout else 'OFF'}", (250, y), UI_DIM)
            y += 22
        ui_text(surf, f["s"], f"F2  sprite faces: {self.faces}  (flip if it walks backwards)", (250, y), UI_DIM)
        ui_text(surf, f["s"], "Enter  save and add to the list", (250, 300), UI_FG)
        ui_text(surf, f["s"], "Esc    go back", (250, 322), UI_DIM)


# ----------------------------------------------------------------------------
# The launcher: the box with the character picker
# ----------------------------------------------------------------------------
class Launcher(ShimejiApp):
    CAPTION = "Shimeji XL  -  pick a pet and send it out"
    DEL_BTN = (ShimejiApp.BOX_W - 140, 10, 128, 28)     # logical rect of the on-screen Delete button

    def __init__(self, cfg, win, settings):
        super().__init__(cfg, win, settings, settings["selected"])
        self.index = self.registry.index_of(self.character.key)
        self.character = self.registry.items[self.index]
        self.children = []
        self.ui = None
        self.ui_surf = pygame.Surface((self.BOX_W, self.BOX_H))
        self.ui_fonts = {
            "s": pygame.font.SysFont("Consolas", 13),
            "m": pygame.font.SysFont("Consolas", 16),
            "l": pygame.font.SysFont("Consolas", 22, bold=True),
        }
        self.toast = ("", 0)
        self.delete_armed = 0

    # -- small helpers
    def logical(self, pos):
        return pos[0] / self.k, pos[1] / self.k

    def say(self, text, ticks=260):
        self.toast = (text, ticks)

    def live_children(self):
        self.children = [p for p in self.children if p.poll() is None]
        return self.children

    def open_ui(self, screen):
        self.ui = screen
        self.dragging = False

    def close_ui(self, back=None):
        self.ui = back

    # -- character list
    def cycle(self, d):
        n = len(self.registry.items)
        self.index = (self.index + d) % n
        self.set_character(self.registry.items[self.index])

    def set_character(self, ch):
        self.character = ch
        self.index = self.registry.index_of(ch.key)
        self.settings.set("selected", ch.key)
        self.delete_armed = 0
        self.reset_drop()

    def delete_current(self):
        ch = self.character
        if not ch.custom:
            self.say(f"{ch.name} is built in - only your own characters can be removed.")
            return
        if self.delete_armed <= 0:
            self.delete_armed = 240
            self.say(f"Click Delete (or press Del) again to remove '{ch.name}'.")
            return
        name = ch.name
        self.registry.delete(ch)
        self.delete_armed = 0
        self.set_character(self.registry.items[0])
        self.say(f"Removed '{name}'.")

    # -- sending pets out
    def child_command(self, key, gx, gy):
        exe = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(Path(__file__).resolve())]
        cmd = exe + [
            "--child", "--pet", key, "--x", f"{gx:.0f}", "--y", f"{gy:.0f}",
            "--facing", str(self.facing), "--fps", str(self.cfg.fps), "--scale", f"{self.k}",
        ]
        if not self.cfg.perch:
            cmd.append("--no-perch")
        if not self.cfg.cursor_play:
            cmd.append("--no-cursor-play")
        if not self.cfg.social:
            cmd.append("--no-social")
        elif self.cfg.social_rate != 1.0:
            cmd += ["--social-rate", f"{self.cfg.social_rate}"]
        return cmd

    def spawn(self):
        if len(self.live_children()) >= self.cfg.max_pets:
            self.say(f"That's the max ({self.cfg.max_pets}) - middle-click a pet to send it home.")
            return
        ox, oy = self.win.client_origin(self.hwnd)
        try:
            p = subprocess.Popen(self.child_command(self.character.key, ox + self.x, oy + self.y), stdin=subprocess.PIPE)
        except OSError as e:
            self.say(f"Couldn't start a pet: {e}")
            return
        self.children.append(p)
        self.hide_ticks = 75          # the box empties, then a fresh one drops in
        self.dragging = False
        self.say(f"{self.character.name} is out!  ({len(self.children)}/{self.cfg.max_pets})")

    # -- sprite maker plumbing
    def browse_for_images(self):
        try:
            import tkinter
            from tkinter import filedialog
            root = tkinter.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            files = filedialog.askopenfilenames(
                title="Pick sprite image(s)",
                filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.webp"), ("All files", "*.*")],
            )
            root.destroy()
        except Exception:
            return "No file dialog here - drop the images onto this window instead."
        if files:
            return self.on_drop(list(files))
        return None

    def on_drop(self, paths):
        if isinstance(self.ui, (NamingScreen, PixelEditor)):
            return None
        frames, name = classify_files(paths)
        if not frames:
            msg = "Couldn't read any images from that."
            self.say(msg)
            return msg
        self.open_ui(NamingScreen(self, frames, drawn=False, back=MakerMenu(self) if self.ui else None, default_name=name))
        return None

    def finish_save(self, name, frames, uniform, faces):
        key = save_custom(self.settings.root, name, frames, uniform, faces)
        self.registry.refresh()
        self.ui = None
        self.set_character(self.registry.get(key) or self.registry.items[0])
        self.say(f"Saved '{name}'. Don't like it? Delete is top right.", 420)

    # -- input / frame
    def toggle_cursor_play(self):
        super().toggle_cursor_play()
        self.settings.set("cursor_play", self.cfg.cursor_play)

    def toggle_social(self):
        self.cfg.social = not self.cfg.social
        self.settings.set("social", self.cfg.social)
        self.say("Pets you send out now " + ("greet, nap and play together." if self.cfg.social else "keep to themselves."), 300)

    def take_drops(self, events):
        drops = [e.file for e in events if e.type == pygame.DROPFILE]
        return drops, [e for e in events if e.type != pygame.DROPFILE]

    def handle_events(self, events, lx, ly):
        drops, events = self.take_drops(events)
        if drops:
            self.on_drop(drops)
        rest = []
        for ev in events:
            if (
                ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1 and self.character.custom
                and in_rect(self.logical(ev.pos), self.DEL_BTN)
            ):
                self.delete_current()
                continue
            if ev.type == pygame.KEYDOWN and not self.dragging and ev.key != pygame.K_ESCAPE:
                if ev.key == pygame.K_LEFT:
                    self.cycle(-1)
                    continue
                if ev.key == pygame.K_RIGHT:
                    self.cycle(1)
                    continue
                if ev.key in (pygame.K_RETURN, pygame.K_e):
                    self.spawn()
                    continue
                if ev.key == pygame.K_j:
                    self.open_ui(MakerMenu(self))
                    continue
                if ev.key == pygame.K_s:
                    self.toggle_social()
                    continue
                if ev.key == pygame.K_DELETE:
                    self.delete_current()
                    continue
            rest.append(ev)
        super().handle_events(rest, lx, ly)

    def frame(self):
        if self.delete_armed > 0:
            self.delete_armed -= 1
        if self.toast[1] > 0:
            self.toast = (self.toast[0], self.toast[1] - 1)
        if self.ui is not None:
            self.ui_frame()
            return
        super().frame()

    def ui_frame(self):
        self.tick += 1
        self.poll_hotkeys()
        if self.parent_gone is not None and self.parent_gone.is_set():
            self.running = False
        events = pygame.event.get()
        drops, events = self.take_drops(events)
        if drops:
            self.on_drop(drops)
        for ev in events:
            if ev.type == pygame.QUIT:
                self.running = False
            elif self.ui is not None:
                self.ui.handle(ev)
        if self.ui is not None:
            self.ui.draw(self.ui_surf)
            if self.toast[1] > 0:
                ui_text(self.ui_surf, self.ui_fonts["s"], self.toast[0], (310, 416), UI_ACC, center=True)
            if self.k == 1.0:
                self.screen.blit(self.ui_surf, (0, 0))
            else:
                self.screen.blit(pygame.transform.smoothscale(self.ui_surf, self.screen.get_size()), (0, 0))
        pygame.display.flip()
        self.clock.tick(self.cfg.fps)

    # -- box drawing
    def draw_hud(self):
        P, scr = self._P, self.screen
        ch, n = self.character, len(self.registry.items)
        width = P(self.BOX_W)

        def line(font, text, y, color):
            img = font.render(text, True, color)
            scr.blit(img, ((width - img.get_width()) // 2, P(y)))

        line(self.big_font, f"<  {ch.name}  >", 8, (60, 56, 52))
        line(self.font, f"{self.index + 1} / {n}" + ("   (yours)" if ch.custom else ""), 32, (140, 134, 126))
        line(self.font, "Left/Right: switch    Enter: send out    J: sprite maker", 54, (110, 106, 100))
        tag = "on" if self.cfg.cursor_play else "off"
        extra = "    Del: delete this one" if ch.custom else ""
        line(self.font, f"P: shove    C: cursor play {tag}{extra}    Esc: quit", 72, (110, 106, 100))
        if ch.custom:
            x, y, w, h = self.DEL_BTN
            armed = self.delete_armed > 0
            pygame.draw.rect(scr, (200, 70, 70) if armed else (226, 150, 140), (P(x), P(y), P(w), P(h)))
            img = self.font.render("Click again!" if armed else "Delete this", True, (255, 255, 255))
            scr.blit(img, (P(x) + (P(w) - img.get_width()) // 2, P(y) + (P(h) - img.get_height()) // 2))
        out = len(self.live_children())
        soc = "on" if self.cfg.social else "off"
        line(self.font, f"out: {out}/{self.cfg.max_pets}   S: social {soc}   (middle-click a pet = home)", 90, (150, 144, 136))
        if self.toast[1] > 0:
            line(self.font, self.toast[0], 116, (170, 96, 40))

    def shutdown(self):
        try:
            ox, oy = self.win.client_origin(self.hwnd)
            self.settings.set("box_pos", [round(ox), round(oy)])
        except Exception:
            pass
        for p in self.children:
            try:
                if p.stdin:
                    p.stdin.close()       # the pet sees EOF and goes home
            except Exception:
                pass
        deadline = time.time() + 1.5
        for p in self.children:
            try:
                p.wait(timeout=max(0.05, deadline - time.time()))
            except Exception:
                try:
                    p.terminate()
                except Exception:
                    pass


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------
def watch_parent():
    """For a pet process: an Event that is set when the launcher goes away
    (the pipe the launcher keeps open on our stdin closes)."""
    ev = threading.Event()
    if sys.stdin is None:
        return ev

    def run():
        try:
            while sys.stdin.buffer.read(1024):
                pass
        except Exception:
            pass
        ev.set()

    threading.Thread(target=run, daemon=True).start()
    return ev


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Shimeji XL 4 - desktop pets")
    p.add_argument("--desktop", action="store_true", help="skip the box: put one pet straight on the desktop")
    p.add_argument("--pet", default=None, help="character for --desktop (cat, bunny, bear, slime, ghost, custom:<folder>)")
    p.add_argument("--child", action="store_true", help=argparse.SUPPRESS)   # used by the box itself
    p.add_argument("--x", type=float, default=None, help=argparse.SUPPRESS)
    p.add_argument("--y", type=float, default=None, help=argparse.SUPPRESS)
    p.add_argument("--facing", type=int, default=1, help=argparse.SUPPRESS)
    p.add_argument("--no-perch", action="store_true", help="don't walk on top of other windows")
    p.add_argument("--no-cursor-play", action="store_true", help="never grab the mouse cursor")
    p.add_argument("--no-pin-terminal", action="store_true", help="don't force the console window on top")
    p.add_argument("--no-social", action="store_true", help="pets ignore each other (no greeting / napping / tag)")
    p.add_argument("--social-rate", type=float, default=1.0, help="how often pets interact (default 1, try 3 to see it quickly)")
    p.add_argument("--max-pets", type=int, default=8, help="most pets out at once (default 8)")
    p.add_argument("--fps", type=int, default=60)
    p.add_argument("--scale", type=float, default=0.0, help="UI scale (default: system DPI)")
    return p.parse_args(argv)


def main(argv=None):
    if sys.platform != "win32":
        sys.exit("Shimeji XL uses the Win32 API and only runs on Windows.")
    a = parse_args(argv)
    win = Win32()
    win.enable_dpi_awareness()
    win.k = a.scale if a.scale > 0 else win.system_scale()
    settings = Settings(data_dir())
    lone = a.desktop or a.child
    cfg = Config(
        fps=max(15, min(240, a.fps)),
        cursor_play=(not a.no_cursor_play) and (True if lone else bool(settings["cursor_play"])),
        perch=(not a.no_perch) and (True if lone else bool(settings["perch"])),
        pin_terminal=(not a.no_pin_terminal) and not lone,
        scale=a.scale,
        max_pets=max(1, min(24, a.max_pets)),
        start_desktop=lone,
        social=(not a.no_social) and (True if lone else bool(settings["social"])),
        social_rate=max(0.0, min(20.0, a.social_rate)),
    )
    if lone:
        start = (a.x, a.y, a.facing) if a.x is not None and a.y is not None else None
        app = ShimejiApp(cfg, win, settings, a.pet or settings["selected"], start=start,
                         parent_gone=watch_parent() if a.child else None)
    else:
        app = Launcher(cfg, win, settings)
    app.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
