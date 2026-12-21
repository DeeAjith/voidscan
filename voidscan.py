#!/usr/bin/env python3
"""voidscan: futuristic macOS storage scanner for the terminal. Python stdlib only.

  voidscan            interactive deep scan   (npm i -g voidscan)
  voidscan --mute     no sound
  voidscan --private  mask file names and paths (for screenshots and streams)
  voidscan --test     self-check of the delete and orphan logic
"""
import curses, locale, math, os, random, re, shutil, struct, subprocess, sys, tempfile, threading, time, wave
from concurrent.futures import ThreadPoolExecutor

HOME = os.path.expanduser("~")
H = lambda p: os.path.join(HOME, p)
SAFE, TRASH, LOOK = "SAFE", "TRASH", "LOOK"   # SAFE: deleted for good, TRASH: moved to ~/.Trash, LOOK: browse with →

TARGETS = [
    ("User caches",            H("Library/Caches"),                                   SAFE, "apps rebuild these"),
    ("Logs",                   H("Library/Logs"),                                     SAFE, "old diagnostic logs"),
    ("Trash",                  H(".Trash"),                                           SAFE, "already binned, empties it"),
    ("Xcode DerivedData",      H("Library/Developer/Xcode/DerivedData"),              SAFE, "build intermediates"),
    ("iOS DeviceSupport",      H("Library/Developer/Xcode/iOS DeviceSupport"),        SAFE, "re-fetched when a device connects"),
    ("watchOS DeviceSupport",  H("Library/Developer/Xcode/watchOS DeviceSupport"),    SAFE, "re-fetched when a watch connects"),
    ("Simulator caches",       H("Library/Developer/CoreSimulator/Caches"),           SAFE, "dyld shared caches"),
    ("iOS update files",       H("Library/iTunes/iPhone Software Updates"),           SAFE, "old .ipsw firmware"),
    ("npm cache",              H(".npm/_cacache"),                                    SAFE, "package tarballs"),
    ("pnpm store",             H("Library/pnpm/store"),                               SAFE, "package store"),
    ("Yarn cache",             H(".yarn/berry/cache"),                                SAFE, "package zips"),
    ("Bun cache",              H(".bun/install/cache"),                               SAFE, "package cache"),
    ("pip cache",              H(".cache/pip"),                                       SAFE, "wheel cache"),
    ("uv cache",               H(".cache/uv"),                                        SAFE, "wheel cache"),
    ("Conda pkgs",             H("miniconda3/pkgs"),                                  SAFE, "same as conda clean -a"),
    ("Anaconda pkgs",          H("anaconda3/pkgs"),                                   SAFE, "same as conda clean -a"),
    ("Gradle caches",          H(".gradle/caches"),                                   SAFE, "build dependencies"),
    ("Cargo registry",         H(".cargo/registry"),                                  SAFE, "crate sources"),
    ("Mail attachments",       H("Library/Containers/com.apple.mail/Data/Library/Mail Downloads"), SAFE, "re-downloadable"),
    ("Xcode Archives",         H("Library/Developer/Xcode/Archives"),                 LOOK, "old builds, keep for crash symbols"),
    ("Simulator devices",      H("Library/Developer/CoreSimulator/Devices"),          LOOK, "try: xcrun simctl delete unavailable"),
    ("Android emulators",      H(".android/avd"),                                     LOOK, "emulator disk images"),
    ("iOS backups",            H("Library/Application Support/MobileSync/Backup"),    LOOK, "device backups"),
    ("Messages attachments",   H("Library/Messages/Attachments"),                     LOOK, "photos and files from chats"),
    ("Go modules",             H("go/pkg/mod"),                                       LOOK, "try: go clean -modcache"),
    ("Hugging Face models",    H(".cache/huggingface"),                               LOOK, "large, slow to re-download"),
    ("Ollama models",          H(".ollama/models"),                                   LOOK, "local LLM weights"),
    ("Docker disk",            H("Library/Containers/com.docker.docker/Data"),        LOOK, "try: docker system prune"),
    ("Downloads",              H("Downloads"),                                        LOOK, "your downloads"),
]

# build folders inside projects: dir name -> (label, check, note). check: ("sib", f) file next to it, ("in", f) file inside it
ARTIFACTS = {
    "node_modules": ("node_modules",   None,                   "reinstall with npm i"),
    "target":       ("Rust target/",   ("sib", "Cargo.toml"),  "cargo build recreates"),
    ".venv":        ("Python .venv",   ("in", "pyvenv.cfg"),   "recreate the virtualenv"),
    "venv":         ("Python venv",    ("in", "pyvenv.cfg"),   "recreate the virtualenv"),
    "Pods":         ("CocoaPods Pods/", ("sib", "Podfile"),    "pod install recreates"),
    ".next":        ("Next.js .next/", None,                   "next build recreates"),
}


PRIVATE = "--private" in sys.argv
TARGET_PATHS = {p for _, p, _, _ in TARGETS}


def shown(it):
    """Label and note as drawn; with --private, names of your own files and their folders are masked."""
    if not PRIVATE:
        return it.label, it.note
    label, note = it.label, it.note
    p = it.paths[0]
    if len(it.paths) == 1 and p not in TARGET_PATHS and os.path.basename(p).startswith(label.rstrip("/")):   # label is your own file name
        stem, ext = os.path.splitext(label.rstrip("/"))
        ext = ext if re.fullmatch(r"\.[A-Za-z0-9]{1,5}", ext) else ""
        label = "•" * min(12, max(4, len(stem))) + ext + ("/" if label.endswith("/") else "")
    if note.startswith("~"):
        note = "~/" + "•" * 10
    return label, note


class Item:
    def __init__(s, label, paths, kind, note, mode="contents"):
        s.label, s.paths, s.kind, s.note, s.mode = label, paths, kind, note, mode
        s.kb, s.marked, s.born, s.boom = 0, False, time.time(), False


def human(kb):
    b = kb * 1024.0
    for u in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024 or u == "TB":
            return ("%.0f %s" if u == "B" else "%.1f %s") % (b, u)
        b /= 1024


def du(path):
    try:
        out = subprocess.run(["du", "-sk", path], capture_output=True, text=True).stdout
        return int(out.split()[0])
    except (ValueError, IndexError, OSError):
        return 0


def mdfind(query, where=HOME, attr=None):
    cmd = ["mdfind", "-onlyin", where] + (["-attr", attr] if attr else []) + [query]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout.splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return []


def walk_home(max_depth=7, min_bytes=500 << 20):
    """One pass over ~: project build folders and files over min_bytes (works with Spotlight off)."""
    found, big, base = {k: [] for k in ARTIFACTS}, [], HOME.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(HOME, onerror=lambda e: None):
        hit = set()
        for d in dirs:
            if d in ARTIFACTS:
                chk, p = ARTIFACTS[d][1], os.path.join(root, d)
                if chk is None or (chk[0] == "sib" and chk[1] in files) or (chk[0] == "in" and os.path.exists(os.path.join(p, chk[1]))):
                    found[d].append(p); hit.add(d)
        for f in files:
            p = os.path.join(root, f)
            try:
                if os.lstat(p).st_size > min_bytes:
                    big.append(p)
            except OSError:
                pass
        if root.count(os.sep) - base >= max_depth:
            dirs[:] = []
        else:
            dirs[:] = [d for d in dirs if d not in hit and not d.startswith(".") and d != "Library"
                       and not d.endswith((".app", ".photoslibrary", ".musiclibrary"))]
    return found, big


def installed_bundle_ids():
    import plistlib, glob
    ids = set()
    for app in glob.glob("/Applications/*.app") + glob.glob("/Applications/*/*.app") + glob.glob(H("Applications/*.app")) \
            + glob.glob("/System/Applications/*.app") + glob.glob("/System/Applications/*/*.app"):
        try:
            with open(os.path.join(app, "Contents/Info.plist"), "rb") as f:
                ids.add(plistlib.load(f)["CFBundleIdentifier"].lower())
        except (OSError, KeyError, ValueError, plistlib.InvalidFileException):
            pass
    return ids


VENDOR_ALIAS = {"com.facebook": "net.whatsapp"}   # shared group folders owned by another vendor id


def is_orphan(name, ids):
    """Container folder name -> True if no installed app shares its vendor (e.g. com.foo). Conservative on purpose."""
    n = name.lower()
    n = re.sub(r"^((groups?|[a-z0-9]{10})\.)+", "", n)
    parts = n.split(".")
    if len(parts) < 3 or "apple" in parts[:2] or n.startswith("is.workflow"):   # is.workflow = Apple Shortcuts
        return False
    vendor = ".".join(parts[:2])
    vendor = VENDOR_ALIAS.get(vendor, vendor)
    return not any(i == vendor or i.startswith(vendor + ".") for i in ids)


def find_orphans():
    ids = installed_bundle_ids()
    if len(ids) < 20:   # Spotlight off or broken: guessing would flag everything
        return []
    out = []
    for d in (H("Library/Containers"), H("Library/Group Containers")):
        try:
            out += [e.path for e in os.scandir(d) if e.is_dir(follow_symlinks=False) and is_orphan(e.name, ids)]
        except OSError:
            pass
    return out


def find_unused_apps(days=180):   # needs Spotlight; empty when indexing is off
    apps = []
    for where in ("/Applications", H("Applications")):
        apps += [p for p in mdfind("kMDItemContentType == 'com.apple.application-bundle' && kMDItemLastUsedDate < $time.today(-%d)" % days, where)
                 if ".app/" not in p]
    return apps


def purge(it):
    """Free an item's space. Returns KB freed."""
    for p in it.paths:
        if it.kind == TRASH:
            dst = os.path.join(HOME, ".Trash", os.path.basename(p))
            if os.path.exists(dst):
                dst += time.strftime(" %H.%M.%S")
            try:
                shutil.move(p, dst)
            except OSError:
                pass
        elif it.mode == "self":
            if os.path.isdir(p) and not os.path.islink(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError:
                    pass
        else:  # empty the folder, keep the folder itself
            try:
                entries = list(os.scandir(p))
            except OSError:
                entries = []
            for e in entries:
                try:
                    if e.is_dir(follow_symlinks=False):
                        shutil.rmtree(e.path, ignore_errors=True)
                    else:
                        os.remove(e.path)
                except OSError:
                    pass
    before = it.kb
    it.kb = sum(du(p) for p in it.paths if os.path.lexists(p))
    return before - it.kb


# ---------------------------------------------------------------- sound
SR = 22050
SOUNDS = {  # (start Hz, end Hz, seconds, volume, noise mix)
    "tick":  [(1200, 1200, .018, .10, 0)],
    "blip":  [(1700, 2600, .05, .22, 0)],
    "open":  [(400, 1600, .07, .22, 0)],
    "back":  [(1600, 400, .07, .22, 0)],
    "mark":  [(500, 1400, .08, .28, 0)],
    "deny":  [(240, 150, .16, .30, .15)],
    "scan":  [(140, 1900, .5, .28, 0), (1900, 1900, .06, .18, 0)],
    "done":  [(660, 660, .08, .26, 0), (990, 990, .08, .26, 0), (1320, 1320, .25, .26, 0)],
    "purge": [(1500, 50, .8, .45, .55)],
    "alert": [(880, 880, .07, .28, 0), (0, 0, .04, 0, 0), (880, 880, .07, .28, 0)],
}


class Sfx:
    def __init__(s, muted):
        s.muted, s.last = muted or not shutil.which("afplay"), 0
        s.dir = tempfile.mkdtemp(prefix="voidscan-")
        for name, segs in SOUNDS.items():
            frames = []
            for f0, f1, dur, vol, noise in segs:
                n, ph = int(SR * dur), 0.0
                for i in range(n):
                    k = i / n
                    ph += 2 * math.pi * (f0 + (f1 - f0) * k) / SR
                    env = min(1.0, i / (SR * .004)) * (1 - k) ** 2
                    tone = (math.sin(ph) + .3 * math.sin(2.01 * ph)) / 1.3
                    frames.append(int(32767 * vol * env * (tone * (1 - noise) + random.uniform(-1, 1) * noise)))
            with wave.open(os.path.join(s.dir, name + ".wav"), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR)
                w.writeframes(struct.pack("<%dh" % len(frames), *frames))

    def __call__(s, name):
        now = time.time()
        if s.muted or (name == "tick" and now - s.last < .05):
            return
        s.last = now
        subprocess.Popen(["afplay", os.path.join(s.dir, name + ".wav")],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------- state / workers
class State:
    def __init__(s, sfx):
        s.sfx, s.items, s.lock, s.stack = sfx, [], threading.Lock(), []
        s.cur = s.scroll = 0
        s.scanning = s.busy = s.confirm = False
        s.current, s.msg, s.freed, s.top = "", "", 0, 5

    def add(s, it, view):
        if it.kb <= 0:
            return
        with s.lock:
            view.append(it)
            view.sort(key=lambda i: -i.kb)
        s.sfx("blip")


def scan(st):
    st.scanning, st.msg, st.stack = True, "", []
    view = []
    with st.lock:
        st.items, st.cur, st.scroll = view, 0, 0
    st.sfx("scan")

    def measure(it):
        st.current = shown(it)[0]
        it.kb = sum(du(p) for p in it.paths)
        it.born = time.time()
        st.add(it, view)

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(measure, [Item(l, [p], k, n) for l, p, k, n in TARGETS if os.path.exists(p)]))
        st.current = "deep walk: build folders + files over 500 MB"
        artifacts, bigfiles = walk_home()
        for name, paths in artifacts.items():
            if paths:
                label, _, note = ARTIFACTS[name]
                it = Item("%s x%d" % (label, len(paths)), paths, SAFE, note, mode="self")
                it.kb = sum(ex.map(du, paths)); it.born = time.time(); st.add(it, view)
        st.current = "leftovers of uninstalled apps"
        orphans = find_orphans()
        if orphans:
            measure(Item("Uninstalled app data x%d" % len(orphans), orphans, TRASH, "vendor has no installed app (guess, → to check)"))
        st.current = "apps unused for 6 months"
        unused = find_unused_apps()
        if unused:
            measure(Item("Unused apps x%d" % len(unused), unused, TRASH, "not opened in 180 days, → to pick"))
        st.current = "measuring large files"
        big = [Item(os.path.basename(p)[:40], [p], TRASH, os.path.dirname(p).replace(HOME, "~"), mode="self") for p in bigfiles]
        list(ex.map(measure, big))
    st.scanning = False
    st.sfx("done")


def list_children(st, parent, view):
    """Fill view with what is inside parent: its folder's entries, or its paths if it groups several."""
    st.scanning = True
    if len(parent.paths) > 1:
        paths = parent.paths
    else:
        try:
            paths = [e.path for e in os.scandir(parent.paths[0])]
        except OSError:
            paths = []
            st.msg = "NO ACCESS (give your terminal Full Disk Access)"
    trash_dir = H(".Trash")

    def one(p):
        st.current = "•••" if PRIVATE else os.path.basename(p)
        isdir = os.path.isdir(p) and not os.path.islink(p)
        in_trash = p.startswith(trash_dir + os.sep)
        note = os.path.dirname(p).replace(HOME, "~") if len(parent.paths) > 1 else ("folder  →" if isdir else "")
        it = Item(os.path.basename(p) + ("/" if isdir else ""), [p], SAFE if in_trash else TRASH, note, mode="self")
        it.kb = du(p); it.born = time.time()
        st.add(it, view)

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(one, paths))
    if not view and not st.msg:
        st.msg = "EMPTY"
    st.scanning = False


def do_purge(st):
    st.busy = True
    st.sfx("purge")
    view, freed = st.items, 0
    for it in [i for i in view if i.marked]:
        st.current = it.label
        freed += purge(it)
        it.marked, it.boom = False, True
        time.sleep(.15)
    with st.lock:
        view[:] = [i for i in view if i.kb > 0]
        st.cur = min(st.cur, max(0, len(view) - 1))
    if st.stack:
        st.stack[-1][4] = True   # parent sizes are stale now
    st.freed += freed
    st.msg = "RECLAIMED %s" % human(freed)
    st.busy = False
    st.sfx("done")


def remeasure(st, it, view):
    it.kb = sum(du(p) for p in it.paths if os.path.lexists(p))
    with st.lock:
        view[:] = [i for i in view if i.kb > 0]
        view.sort(key=lambda i: -i.kb)


# ---------------------------------------------------------------- particles
class Star:
    __slots__ = ("x", "y", "z")

    def __init__(s):
        s.reset(); s.z = random.uniform(.05, 1)

    def reset(s):
        s.x, s.y, s.z = random.uniform(-1, 1), random.uniform(-1, 1), 1.0


class Spark:
    __slots__ = ("x", "y", "vx", "vy", "life", "col")

    def __init__(s, x, y, col):
        a, v = random.uniform(0, 2 * math.pi), random.uniform(.3, 2.2)
        s.x, s.y, s.vx, s.vy, s.life, s.col = x, y, math.cos(a) * v * 2, math.sin(a) * v, random.uniform(.6, 1), col


# ---------------------------------------------------------------- ui
C, RAMP = {}, []
LOGO = [
    "██╗   ██╗ ██████╗ ██╗██████╗ ███████╗ ██████╗ █████╗ ███╗   ██╗",
    "██║   ██║██╔═══██╗██║██╔══██╗██╔════╝██╔════╝██╔══██╗████╗  ██║",
    "██║   ██║██║   ██║██║██║  ██║███████╗██║     ███████║██╔██╗ ██║",
    "╚██╗ ██╔╝██║   ██║██║██║  ██║╚════██║██║     ██╔══██║██║╚██╗██║",
    " ╚████╔╝ ╚██████╔╝██║██████╔╝███████║╚██████╗██║  ██║██║ ╚████║",
    "  ╚═══╝   ╚═════╝ ╚═╝╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝╚═╝  ╚═══╝",
]


def glow(v):
    return RAMP[max(0, min(len(RAMP) - 1, int(v * (len(RAMP) - 1))))]


def draw_logo(scr, y0, x0, t):
    """Slow breath, a ripple running across the letters, a scanline every 7 s, and a rare 1-frame glitch."""
    breath = .5 + .5 * math.sin(t * 1.3)
    sweep = (t % 7) * 4 - 2
    glitch = random.randrange(len(LOGO)) if random.random() < .015 else -1
    for r, line in enumerate(LOGO):
        dx = 1 if r == glitch else 0
        for c, ch in enumerate(line):
            if ch == " ":
                continue
            if ch == "█":
                v = .2 + .5 * breath + .2 * math.sin(t * 2.2 - c * .18) + (.45 if abs(r - sweep) < .8 else 0)
                put(scr, y0 + r, x0 + c + dx, ch, glow(v))
            else:
                put(scr, y0 + r, x0 + c + dx, ch, C["shadow"])


def init_colors():
    curses.start_color()
    try:
        curses.use_default_colors(); bg = -1
    except curses.error:
        bg = curses.COLOR_BLACK
    rich = curses.COLORS >= 256
    spec = {"cyan": (116, curses.COLOR_CYAN), "mag": (175, curses.COLOR_MAGENTA), "green": (108, curses.COLOR_GREEN),
            "amber": (180, curses.COLOR_YELLOW), "red": (167, curses.COLOR_RED), "white": (252, curses.COLOR_WHITE),
            "dim": (60, curses.COLOR_BLUE), "purple": (140, curses.COLOR_MAGENTA), "blue": (67, curses.COLOR_BLUE),
            "faint": (237, curses.COLOR_BLUE), "shadow": (238, curses.COLOR_BLUE)}
    for n, (name, (c256, c8)) in enumerate(spec.items(), 1):
        curses.init_pair(n, c256 if rich else c8, bg)
        C[name] = curses.color_pair(n)
    curses.init_pair(19, 152 if rich else curses.COLOR_BLACK, 236 if rich else curses.COLOR_CYAN)
    C["sel"] = curses.color_pair(19)
    if rich:   # dark-to-pale teal, the logo breathes along this
        for i, c in enumerate((236, 23, 24, 30, 37, 73, 109, 116, 152)):
            curses.init_pair(20 + i, c, bg)
            RAMP.append(curses.color_pair(20 + i))
    else:
        RAMP.extend([C["dim"], C["cyan"] | curses.A_DIM, C["cyan"], C["cyan"] | curses.A_BOLD])


def put(scr, y, x, s, attr=0):
    h, w = scr.getmaxyx()
    if 0 <= y < h and 0 <= x < w:
        try:
            scr.addstr(y, x, s[:max(0, w - x - (1 if y == h - 1 else 0))], attr)
        except curses.error:
            pass


def bar(scr, y, x, width, frac, col):
    half = max(0, min(width * 2, int(width * 2 * frac)))   # braille: each cell holds 2 columns of dots
    full, part = divmod(half, 2)
    put(scr, y, x, "⣿" * full + ("⡇" if part else ""), col)
    put(scr, y, x + full + part, "⣀" * (width - full - part), C["faint"])


KIND_COL = {SAFE: "green", TRASH: "amber", LOOK: "purple"}


def draw(scr, st, stars, sparks, t):
    h, w = scr.getmaxyx()
    scr.erase()
    cx, cy = w / 2, h / 2
    for s in stars:
        sx, sy = int(cx + s.x / s.z * cx), int(cy + s.y / s.z * cy)
        ch = "." if s.z > .7 else "·" if s.z > .4 else "+" if s.z > .2 else "*"
        put(scr, sy, sx, ch, C["faint"] if s.z > .4 else C["dim"])
    for p in sparks:
        ch = "@" if p.life > .8 else "*" if p.life > .6 else "+" if p.life > .4 else "·" if p.life > .2 else "."
        put(scr, int(p.y), int(p.x), ch, C[p.col])

    if h < 14 or w < 72:
        put(scr, int(cy), max(0, int(cx) - 16), "ENLARGE TERMINAL  (min 72x14)", C["red"] | curses.A_BOLD)
        return

    if h >= 26 and w >= len(LOGO[0]) + 6:
        draw_logo(scr, 1, 3, t)
        put(scr, 7, 4, "// storage reclamation console", C["dim"])
        b = 6
    else:
        breath = .5 + .5 * math.sin(t * 1.3)
        for i, ch in enumerate("V O I D S C A N"):
            put(scr, 1, 4 + i, ch, glow(.3 + .5 * breath + .2 * math.sin(t * 2.2 - i * .4)))
        put(scr, 1, 21, "// storage reclamation console", C["dim"])
        b = 0
    du_ = shutil.disk_usage(HOME)
    put(scr, b + 2, 4, "DISK ", C["dim"])
    bar(scr, b + 2, 9, 30, du_.used / du_.total, C["red"] if du_.used / du_.total > .85 else C["cyan"])
    put(scr, b + 2, 41, "%s used · %s free" % (human(du_.used // 1024), human(du_.free // 1024)), C["white"])
    crumbs = " ▸ ".join(["ROOT"] + [shown(e[0])[0].rstrip("/") for e in st.stack])
    put(scr, b + 3, 4, crumbs[-(w - 6):], C["cyan"] if st.stack else C["dim"])

    # sweeping separator
    put(scr, b + 4, 0, "─" * w, C["faint"])
    pos = int(t * (60 if st.scanning or st.busy else 12)) % (w + 16) - 16
    put(scr, b + 4, max(0, pos), "━" * (16 + min(0, pos)), C["blue"])

    items = list(st.items)
    top = st.top = b + 5
    rows = h - top - 4
    if st.cur >= len(items):
        st.cur = max(0, len(items) - 1)
    if st.cur < st.scroll:
        st.scroll = st.cur
    if st.cur >= st.scroll + rows:
        st.scroll = st.cur - rows + 1
    maxkb = max([i.kb for i in items] or [1])
    lw, barw = min(34, w - 62), 16
    for r, it in enumerate(items[st.scroll:st.scroll + rows]):
        y, idx = top + r, st.scroll + r
        a = min(1.0, (t - it.born) / .6)
        ease = 1 - (1 - a) ** 3
        if it.boom:
            it.boom = False
            for _ in range(60):
                sparks.append(Spark(random.uniform(6, 6 + lw), y, random.choice(["mag", "cyan", "amber", "red"])))
        sel = idx == st.cur
        kc = C[KIND_COL[it.kind]]
        put(scr, y, 1, "▶" if sel else " ", C["cyan"])
        put(scr, y, 3, "◉" if it.marked else ("○" if it.kind != LOOK else "·"), C["mag"] | curses.A_BOLD if it.marked else C["dim"])
        put(scr, y, 5, "%-5s" % it.kind, kc)
        label, note = shown(it)
        put(scr, y, 11, (" %-*s " % (lw, label[:lw])), C["sel"] if sel else C["white"])
        x = 13 + lw
        put(scr, y, x, "%10s" % human(int(it.kb * ease)), C["white"] | curses.A_BOLD)
        bar(scr, y, x + 11, barw, it.kb / maxkb * ease, kc)
        put(scr, y, x + 13 + barw, note, C["dim"])
    if not items:
        put(scr, top + 1, 4, "awaiting telemetry...", C["dim"])

    # footer
    put(scr, h - 4, 0, "─" * w, C["dim"])
    marked = [i for i in items if i.marked]
    spin = "◐◓◑◒"[int(t * 10) % 4]
    if st.scanning or st.busy:
        put(scr, h - 3, 2, "%s %s ▸ %s" % (spin, "SCANNING" if st.scanning else "PURGING", st.current), C["cyan"] | curses.A_BOLD)
    else:
        put(scr, h - 3, 2, st.msg or "SCAN COMPLETE", C["green"] | curses.A_BOLD)
    pool = sum(i.kb for i in items if i.kind == SAFE)
    put(scr, h - 2, 2, "MARKED %d · %s" % (len(marked), human(sum(i.kb for i in marked))), C["mag"] | curses.A_BOLD)
    put(scr, h - 2, 30, "SAFE POOL %s" % human(pool), C["green"])
    put(scr, h - 2, 54, "RECLAIMED %s" % human(st.freed), C["amber"])
    put(scr, h - 1, 2, "↑↓ move  → open  ← back  ␣ mark  a mark all safe  d purge  r rescan  m %s  q quit"
        % ("unmute" if st.sfx.muted else "mute"), C["dim"])

    if st.confirm:
        lines = ["⚠  CONFIRM PURGE", "",
                 "%d targets · %s" % (len(marked), human(sum(i.kb for i in marked)))]
        if any(i.kind == SAFE for i in marked):
            lines.append("SAFE  → deleted permanently, no undo")
        if any(i.kind == TRASH for i in marked):
            lines.append("TRASH → moved to ~/.Trash")
        lines += ["quit apps using these files first", "", "[y] engage        [n] abort"]
        bw = max(len(l) for l in lines) + 6
        bx, by = int(cx - bw / 2), int(cy - len(lines) / 2) - 1
        bc = C["red" if int(t * 2) % 2 else "dim"]
        put(scr, by, bx, "╭" + "─" * (bw - 2) + "╮", bc)
        for i, l in enumerate(lines):
            put(scr, by + 1 + i, bx, "│" + " " * (bw - 2) + "│", bc)
            put(scr, by + 1 + i, bx + 3, l, C["white"] | (curses.A_BOLD if i in (0, len(lines) - 1) else 0))
        put(scr, by + 1 + len(lines), bx, "╰" + "─" * (bw - 2) + "╯", bc)


def main(scr, muted):
    curses.curs_set(0)
    scr.timeout(33)
    init_colors()
    st = State(Sfx(muted))
    stars = [Star() for _ in range(140)]
    sparks = []
    threading.Thread(target=scan, args=(st,), daemon=True).start()
    while True:
        t = time.time()
        speed = .04 if st.busy else .022 if st.scanning else .004
        for s in stars:
            s.z -= speed
            if s.z <= .03 or abs(s.x / s.z) > 1 or abs(s.y / s.z) > 1:
                s.reset()
        for p in sparks:
            p.x += p.vx; p.y += p.vy * .5; p.vy += .03; p.vx *= .95; p.life -= .03
        sparks[:] = [p for p in sparks if p.life > 0]
        draw(scr, st, stars, sparks, t)
        scr.refresh()

        k = scr.getch()
        if k == -1:
            continue
        items = st.items
        if st.confirm:
            if k in (ord("y"), ord("Y")):
                st.confirm = False
                threading.Thread(target=do_purge, args=(st,), daemon=True).start()
            elif k in (ord("n"), ord("N"), 27, ord("q")):
                st.confirm = False; st.sfx("deny")
            continue
        if k == ord("q"):
            return
        if k in (curses.KEY_UP, ord("k")) and st.cur > 0:
            st.cur -= 1; st.sfx("tick")
        elif k in (curses.KEY_DOWN, ord("j")) and st.cur < len(items) - 1:
            st.cur += 1; st.sfx("tick")
        elif k in (curses.KEY_RIGHT, ord("l"), 10, 13) and items and not st.busy:
            it = items[st.cur]
            p = it.paths[0]
            if len(it.paths) > 1 or (os.path.isdir(p) and not os.path.islink(p)):
                st.stack.append([it, st.items, st.cur, st.scroll, False])
                view = []
                st.items, st.cur, st.scroll, st.msg = view, 0, 0, ""
                threading.Thread(target=list_children, args=(st, it, view), daemon=True).start()
                st.sfx("open")
            else:
                st.msg = "THAT IS A FILE, NOTHING INSIDE"; st.sfx("deny")
        elif k in (curses.KEY_LEFT, ord("h"), 127, curses.KEY_BACKSPACE, 8) and st.stack and not st.busy:
            it, st.items, st.cur, st.scroll, dirty = st.stack.pop()
            st.msg = ""
            if dirty:
                if st.stack:
                    st.stack[-1][4] = True
                threading.Thread(target=remeasure, args=(st, it, st.items), daemon=True).start()
            st.sfx("back")
        elif k == ord(" ") and items:
            it = items[st.cur]
            if it.kind == LOOK:
                st.msg = "LOOK: press → to go inside and mark single items"; st.sfx("deny")
            else:
                it.marked = not it.marked
                st.sfx("mark")
                if it.marked:
                    sparks.extend(Spark(3, st.top + st.cur - st.scroll, "mag") for _ in range(14))
        elif k == ord("a"):
            for i in items:
                if i.kind == SAFE:
                    i.marked = True
            st.sfx("mark")
        elif k == ord("d"):
            if st.scanning or st.busy:
                st.msg = "WAIT FOR SCAN TO FINISH"; st.sfx("deny")
            elif any(i.marked for i in items):
                st.confirm = True; st.sfx("alert")
            else:
                st.msg = "NOTHING MARKED (space to mark)"; st.sfx("deny")
        elif k == ord("r") and not (st.scanning or st.busy):
            threading.Thread(target=scan, args=(st,), daemon=True).start()
        elif k == ord("m"):
            st.sfx.muted = not st.sfx.muted


def selftest():
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "cache/sub"))
    with open(os.path.join(d, "cache/sub/f"), "wb") as f:
        f.write(os.urandom(200_000))
    os.makedirs(os.path.join(d, "proj/node_modules/x"))
    with open(os.path.join(d, "proj/node_modules/x/f"), "wb") as f:
        f.write(os.urandom(200_000))
    c = Item("c", [os.path.join(d, "cache")], SAFE, "")
    c.kb = du(c.paths[0])
    assert purge(c) > 0 and os.path.isdir(c.paths[0]) and not os.listdir(c.paths[0]), "contents mode"
    n = Item("n", [os.path.join(d, "proj/node_modules")], SAFE, "", mode="self")
    n.kb = du(n.paths[0])
    assert purge(n) > 0 and not os.path.exists(n.paths[0]) and os.path.isdir(os.path.join(d, "proj")), "self mode"
    global PRIVATE
    PRIVATE = True
    lbl, note = shown(Item("Windows 11-0.hdd.0.{5fba}.hds", ["/x/Windows 11-0.hdd.0.{5fba}.hds"], TRASH, "~/Parallels/Win"))
    assert "Windows" not in lbl and lbl.endswith(".hds") and "Parallels" not in note
    lbl, _ = shown(Item("Windows 11-0.hdd.0.{5fbaabe3-6958-", ["/x/Windows 11-0.hdd.0.{5fbaabe3-6958-40ff}.hds"], TRASH, ""))
    assert "{" not in lbl and "5fba" not in lbl, lbl
    assert shown(Item("Downloads", [H("Downloads")], LOOK, "your downloads"))[0] == "Downloads"
    assert shown(Item("Rust target/ x1", ["/p/target"], SAFE, "cargo build recreates"))[0] == "Rust target/ x1"
    assert shown(Item("User caches", [TARGETS[0][1]], SAFE, "apps rebuild these"))[0] == "User caches"
    PRIVATE = False
    assert human(1) == "1.0 KB" and human(1024 * 1024) == "1.0 GB"
    ids = {"com.tinyspeck.slackmacgap", "com.microsoft.vscode"}
    assert is_orphan("com.oldvendor.app", ids)
    assert not is_orphan("com.microsoft.vscode.helper", ids)
    assert not is_orphan("ABCDE12345.com.tinyspeck.shared", ids)
    assert not is_orphan("group.com.apple.notes", ids) and not is_orphan("com.apple.Safari", ids)
    assert not is_orphan("weird", ids)
    assert not is_orphan("243LU875E5.groups.com.apple.podcasts", ids) and not is_orphan("group.is.workflow.shortcuts", ids)
    assert not is_orphan("md.obsidian.quicklook", {"md.obsidian"})
    shutil.rmtree(d)
    print("selftest ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    else:
        locale.setlocale(locale.LC_ALL, "")
        if "UTF-8" not in locale.nl_langinfo(locale.CODESET).upper():
            locale.setlocale(locale.LC_ALL, "en_US.UTF-8")
        os.environ.setdefault("ESCDELAY", "25")
        if os.environ.get("TERM", "").startswith("xterm-"):
            # ponytail: e.g. xterm-ghostty has `rep`; macOS ncurses 6.0 sends only the first byte of a repeated ▰. Plain xterm has no `rep`.
            os.environ["TERM"] = "xterm-256color"
        try:
            curses.wrapper(main, "--mute" in sys.argv)
        except KeyboardInterrupt:   # Ctrl+C: leave quietly
            pass
