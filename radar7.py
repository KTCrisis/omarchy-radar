#!/usr/bin/env python3
"""radar7: a terminal radar of what broadcasts around this machine.

Sources, all read the ordinary way, nothing sniffed and nothing stored:
  - Wi-Fi access points, from NetworkManager's scan (D-Bus)
  - Bluetooth devices, from a BlueZ discovery held open while radar7 runs (D-Bus)
  - the phone's serving cell, over adb, when a phone is attached

Distances come from signal strength with a log-distance path-loss model; they are
rough ("near / mid / far"), and a single antenna gives no bearing: Wi-Fi sits in the
upper half, Bluetooth in the lower, and the angle inside a half is derived from the id
(it means nothing, and the screen says so). Keys: arrows select, Enter opens a group or
hunts one source, w / b toggle Wi-Fi / Bluetooth, q quits.
"""
import curses
import argparse
import hashlib
import json
import locale
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

try:
    import dbus
except ImportError:
    # Exit 2 is what the panel reads as "engine missing"; a bare ImportError (exit 1) left it blank.
    # The usual cause: a python3 from mise, pyenv or a venv ahead of the system one on PATH.
    sys.stderr.write("radar7: the dbus module is missing for %s (install python-dbus, or put the system "
                     "python3 first on PATH)\n" % sys.executable)
    sys.exit(2)

FR = os.environ.get("RADAR7_LANG", "en").lower().startswith("fr")


def L(fr, en):
    """Every label in English, or in French with RADAR7_LANG=fr."""
    return fr if FR else en


NM = "org.freedesktop.NetworkManager"
BLUEZ = "org.bluez"
PROPS = "org.freedesktop.DBus.Properties"

DMAX = 40.0                   # outer ring, metres
RINGS = (1, 3, 10, 30)
STALE = 45.0                  # seconds before a source fades out
FORGET = 600.0                # seconds before a silent source is dropped: phones rotate their
                              # Bluetooth address every ~15 min, a crowded place adds hundreds an hour
EMA = 0.35                    # smoothing of signal readings


# ---------------------------------------------------------------- model

def wifi_dbm(pct):
    """Invert NetworkManager's quality: 100 - |dBm + 40| * 100 / 60, clamped to [-100, -40]."""
    return -40.0 - (100 - max(0, min(100, int(pct)))) * 0.6


def distance(dbm, p1m, n):
    """Log-distance path loss: d = 10 ^ ((P1m - RSSI) / (10 n))."""
    return max(0.3, min(200.0, 10 ** ((p1m - dbm) / (10.0 * n))))


def wifi_distance(dbm, freq):
    p1m = -35.0 if freq < 3000 else -41.0      # 5 GHz loses about 6 dB more at 1 m
    return distance(dbm, p1m, 3.0)


def bt_distance(dbm, txpower):
    p1m = (txpower - 41.0) if txpower is not None else -59.0
    return distance(dbm, p1m, 2.5)


def angle_of(key, kind):
    """Wi-Fi in the upper half of the screen, Bluetooth in the lower; arbitrary inside."""
    h = hashlib.sha1(key.encode()).digest()
    frac = (h[0] << 8 | h[1]) / 65536.0
    a = (0.10 + 0.80 * frac) * math.pi          # 0..pi is the lower half (screen y grows down)
    return a + math.pi if kind == "wifi" else a


class Source:
    __slots__ = ("key", "kind", "name", "detail", "dbm", "prev", "dist", "seen", "angle", "hit", "sec")

    def __init__(self, key, kind, name):
        self.key, self.kind, self.name = key, kind, name
        self.detail, self.dbm, self.prev, self.dist = "", None, None, None
        self.seen, self.angle, self.hit = 0.0, angle_of(key, kind), 0.0
        self.sec = ""

    def update(self, dbm, dist_fn):
        self.prev = self.dbm
        self.dbm = dbm if self.dbm is None else self.dbm + EMA * (dbm - self.dbm)
        self.dist = dist_fn(self.dbm)
        self.seen = time.monotonic()

    @property
    def trend(self):
        if self.prev is None or self.dbm is None:
            return 0
        d = self.dbm - self.prev
        return 1 if d > 0.4 else -1 if d < -0.4 else 0


class World:
    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}
        self.cell = None          # (label, dbm) from the phone
        self.phones = 0           # probable phones seen in BLE advertisements
        self.status = {"wifi": "…", "bt": "…", "phone": "…", "fw": "…"}
        self.refused = {}         # (src, proto, port, iface) -> [count, first, last]
        self.known = {}           # saved Wi-Fi profiles: ssid -> security class
        self.bt_events = []       # (time, device, what)
        self.stop = threading.Event()
        self.procs = []           # child processes (journal followers), reaped on exit

    def track(self, proc):
        """Keep a child to reap on exit; one started after the stop is ended at once."""
        with self.lock:
            self.procs.append(proc)
        if self.stop.is_set():
            reap(self)

    def put(self, key, kind, name, detail, dbm, dist_fn, sec=""):
        with self.lock:
            s = self.items.get(key)
            if s is None:
                s = self.items[key] = Source(key, kind, name)
            s.name, s.detail, s.sec = name, detail, sec
            s.update(dbm, dist_fn)

    def groups(self, items):
        """Sources sharing a kind and a name (one network's access points, an anonymous
        maker's devices) as one row: best signal first."""
        out = {}
        for s in items:
            out.setdefault((s.kind, s.name), []).append(s)
        gs = [sorted(m, key=lambda s: s.dist or 1e9) for m in out.values()]
        return sorted(gs, key=lambda m: (m[0].kind != "wifi", m[0].dist or 1e9))

    def snapshot(self, show):
        now = time.monotonic()
        with self.lock:
            for k in [k for k, s in self.items.items() if now - s.seen > FORGET]:
                del self.items[k]
            live = [s for s in self.items.values() if now - s.seen < STALE and s.kind in show]
        return sorted(live, key=lambda s: s.dist or 1e9)


# ---------------------------------------------------------------- sources

def wifi_security(flags, wpa, rsn):
    """NetworkManager's 802.11 flags as a neutral code. 'open' = anyone can join, unencrypted."""
    keys = int(wpa) | int(rsn)
    if keys & (0x200 | 0x2000):
        return "enterprise"
    if int(rsn) & 0x400:
        return "WPA2/3" if keys & 0x100 else "WPA3"
    if int(rsn) & 0x100:
        return "WPA2"
    if int(wpa) & 0x100:
        return "WPA"
    if int(rsn) & 0x800:
        return "OWE"                      # "enhanced open": no password, but encrypted
    if int(flags) & 0x1:
        return "WEP"
    return "open"


def known_networks(bus):
    """Security of the Wi-Fi profiles saved in NetworkManager, by SSID, as a class
    (open, wep, owe, personal, enterprise). Read from the profiles only, never secrets."""
    out = {}
    try:
        st = dbus.Interface(bus.get_object(NM, "/org/freedesktop/NetworkManager/Settings"), NM + ".Settings")
        for c in st.ListConnections():
            cfg = dbus.Interface(bus.get_object(NM, c), NM + ".Settings.Connection").GetSettings()
            wl = cfg.get("802-11-wireless")
            if not wl or "ssid" not in wl:
                continue
            ssid = bytes(wl["ssid"]).decode("utf-8", "replace")
            km = str(cfg.get("802-11-wireless-security", {}).get("key-mgmt", ""))
            out[ssid] = ("open" if not km else "wep" if km == "none" else "owe" if km == "owe"
                         else "enterprise" if km.startswith("wpa-eap") or km == "ieee8021x" else "personal")
    except dbus.DBusException:
        pass
    return out


SEC_CLASS = {"open": "open", "WEP": "wep", "OWE": "owe", "enterprise": "enterprise",
             "WPA": "personal", "WPA2": "personal", "WPA3": "personal", "WPA2/3": "personal"}
WEAK = {"open", "wep"}


def twins(groups, known):
    """Possible evil twins, by SSID: {ssid: (level, reason)}. Nothing is stored; each call
    looks at what is in the air now and at the saved profiles.
      open_twin        the same name announced open (or WEP) and protected
      enterprise_twin  the same name announced as enterprise and as a shared password
      known_downgrade  a saved network seen weaker than its profile (the classic lure)
    WPA2 beside WPA3 is the usual transition mode and is not flagged."""
    out = {}
    hidden = {L("(caché)", "(hidden)")}
    for g in groups:
        if g[0].kind != "wifi" or g[0].name in hidden:
            continue
        name = g[0].name
        classes = {SEC_CLASS.get(m.sec, "personal") for m in g}
        saved = known.get(name)
        if saved in ("personal", "enterprise", "owe") and classes & WEAK:
            out[name] = ("high", "known_downgrade")
        elif saved == "enterprise" and "personal" in classes:
            out[name] = ("high", "known_downgrade")
        elif classes & WEAK and classes - WEAK:
            out[name] = ("high", "open_twin")
        elif "enterprise" in classes and "personal" in classes:
            out[name] = ("high", "enterprise_twin")
    return out


def wifi_loop(w, passive=False):
    """passive: read what NetworkManager already knows, never ask the card for a scan."""
    try:
        bus = dbus.SystemBus(private=True)
        nm = dbus.Interface(bus.get_object(NM, "/org/freedesktop/NetworkManager"), NM)
        dev = None
        for d in nm.GetDevices():
            p = dbus.Interface(bus.get_object(NM, d), PROPS)
            if p.Get(NM + ".Device", "DeviceType") == 2:
                dev = d
                break
        if dev is None:
            w.status["wifi"] = L("pas de carte Wi-Fi", "no Wi-Fi card")
            return
        wl = dbus.Interface(bus.get_object(NM, dev), NM + ".Device.Wireless")
        wp = dbus.Interface(bus.get_object(NM, dev), PROPS)
    except dbus.DBusException as e:
        w.status["wifi"] = L("NetworkManager absent", "NetworkManager missing")
        return
    last_scan = last_known = 0.0
    while not w.stop.is_set():
        if time.monotonic() - last_known > 60:
            w.known = known_networks(bus)
            last_known = time.monotonic()
        if not passive and time.monotonic() - last_scan > 12:
            try:
                wl.RequestScan({})
            except dbus.DBusException:
                pass                      # a scan already running, or too soon: fine
            last_scan = time.monotonic()
        try:
            aps = wp.Get(NM + ".Device.Wireless", "AccessPoints")
            for a in aps:
                p = dbus.Interface(bus.get_object(NM, a), PROPS)
                ap = p.GetAll(NM + ".AccessPoint")
                ssid = bytes(ap.get("Ssid", b"")).decode("utf-8", "replace") or L("(caché)", "(hidden)")
                freq = int(ap.get("Frequency", 2437))
                bssid = str(ap.get("HwAddress", a))
                dbm = wifi_dbm(ap.get("Strength", 0))
                band = L("2,4 GHz", "2.4 GHz") if freq < 3000 else ("5 GHz" if freq < 5925 else "6 GHz")
                sec = wifi_security(ap.get("Flags", 0), ap.get("WpaFlags", 0), ap.get("RsnFlags", 0))
                w.put("w:" + bssid, "wifi", ssid, band, dbm, lambda x, f=freq: wifi_distance(x, f), sec)
            w.status["wifi"] = L("%d points d'accès", "%d access points") % len(aps)
        except dbus.DBusException:
            w.status["wifi"] = L("lecture impossible", "unreadable")
        w.stop.wait(2.0)


BT_KIND_FR = {
    "phone": "téléphone", "audio-headset": "audio", "audio-headphones": "audio",
    "audio-card": "audio", "computer": "ordinateur", "video-display": "écran",
    "input-keyboard": "clavier", "input-mouse": "souris", "input-gaming": "manette",
    "multimedia-player": "lecteur", "camera-video": "caméra",
}
BT_KIND_EN = {
    "phone": "phone", "audio-headset": "audio", "audio-headphones": "audio",
    "audio-card": "audio", "computer": "computer", "video-display": "display",
    "input-keyboard": "keyboard", "input-mouse": "mouse", "input-gaming": "gamepad",
    "multimedia-player": "player", "camera-video": "camera",
}
BT_KIND = BT_KIND_FR if FR else BT_KIND_EN


# Company ids (Bluetooth SIG) and service UUIDs that phones put in their public BLE
# advertisements. Addresses rotate every few minutes, so this counts devices, not people.
MAKERS = {0x004C: "Apple", 0x0075: "Samsung", 0x00E0: "Google", 0x038F: "Xiaomi",
          0x027D: "Huawei", 0x0006: "Microsoft", 0x0499: "Ruuvi", 0x0087: "Garmin"}
PHONE_MAKERS = {"Apple", "Samsung", "Google", "Xiaomi", "Huawei"}
PHONE_SERVICES = {"0000fe9f": "Google", "0000fef3": "Google", "0000fd5a": "Samsung",
                  "0000fd6f": "exposition", "0000fe2c": "Google Fast Pair"}


def bt_guess(d):
    """(label, probable_phone) from what a device advertises, when it gives no name."""
    maker = None
    for cid in d.get("ManufacturerData", {}).keys():
        maker = MAKERS.get(int(cid)) or maker
    for uuid in d.get("ServiceData", {}).keys():
        maker = maker or PHONE_SERVICES.get(str(uuid)[:8])
    for uuid in d.get("UUIDs", []):
        maker = maker or PHONE_SERVICES.get(str(uuid)[:8])
    icon = str(d.get("Icon", ""))
    phone = icon == "phone" or maker in PHONE_MAKERS or maker in ("exposition", "Google Fast Pair")
    return maker, phone


def bt_loop(w):
    try:
        bus = dbus.SystemBus(private=True)
        om = dbus.Interface(bus.get_object(BLUEZ, "/"), "org.freedesktop.DBus.ObjectManager")
        adapter = None
        for path, ifs in om.GetManagedObjects().items():
            if BLUEZ + ".Adapter1" in ifs:
                adapter = path
                break
        if adapter is None:
            w.status["bt"] = L("pas d'adaptateur", "no adapter")
            return
        ad = dbus.Interface(bus.get_object(BLUEZ, adapter), BLUEZ + ".Adapter1")
        ap = dbus.Interface(bus.get_object(BLUEZ, adapter), PROPS)
        if not ap.Get(BLUEZ + ".Adapter1", "Powered"):
            w.status["bt"] = L("Bluetooth éteint", "Bluetooth off")
            return
        try:                              # report every advertisement, so RSSI stays live
            ad.SetDiscoveryFilter({"Transport": "auto", "DuplicateData": dbus.Boolean(True)})
        except dbus.DBusException:
            pass
        ad.StartDiscovery()               # held for as long as this connection lives
    except dbus.DBusException as e:
        w.status["bt"] = "BlueZ : " + str(e.get_dbus_name()).split(".")[-1]
        return
    state = {}                            # address -> (connected, paired)
    try:
        while not w.stop.is_set():
            n = phones = 0
            try:
                for path, ifs in om.GetManagedObjects().items():
                    d = ifs.get(BLUEZ + ".Device1")
                    if not d:
                        continue
                    addr = str(d.get("Address"))
                    now_state = (bool(d.get("Connected")), bool(d.get("Paired")))
                    was = state.get(addr)
                    if was is not None and now_state != was:
                        label = str(d.get("Name", d.get("Alias", addr)))
                        what = ("connected" if now_state[0] else "disconnected") if now_state[0] != was[0] else \
                               ("paired" if now_state[1] else "unpaired")
                        with w.lock:
                            w.bt_events.append((time.time(), label, what))
                            w.bt_events = w.bt_events[-50:]
                    state[addr] = now_state
                    if "RSSI" not in d:
                        continue
                    n += 1
                    maker, phone = bt_guess(d)
                    named = "Name" in d
                    name = str(d.get("Name")) if named else ((L("%s (anonyme)", "%s (anonymous)") % maker) if maker else L("anonyme", "anonymous"))
                    kind = BT_KIND.get(str(d.get("Icon", "")), "")
                    if phone and not kind:
                        kind = L("téléphone probable", "probable phone")
                    tx = int(d["TxPower"]) if "TxPower" in d else None
                    detail = (L("appairé ", "paired ") if d.get("Paired") else "") + kind
                    if phone:
                        phones += 1
                    w.put("b:" + str(d.get("Address")), "bt", name, detail.strip(),
                          float(int(d["RSSI"])), lambda x, t=tx: bt_distance(x, t))
                w.status["bt"] = L("%d appareils", "%d devices") % n
                w.phones = phones
            except dbus.DBusException:
                w.status["bt"] = L("lecture impossible", "unreadable")
            w.stop.wait(1.0)
    finally:
        try:
            ad.StopDiscovery()
        except dbus.DBusException:
            pass


FW_ON = L("pare-feu suivi", "firewall watched")
UFW = re.compile(r"\[UFW (DOCKER )?BLOCK\].*?IN=(\S*).*?SRC=(\S+) DST=(\S+).*?PROTO=(\S+)(?:.*?DPT=(\d+))?")


def firewall_loop(w):
    """Connections the firewall refused, from the kernel log (ufw logs at most 3 a minute)."""
    if not shutil.which("journalctl"):
        w.status["fw"] = L("journalctl absent", "journalctl missing")
        return
    try:
        proc = subprocess.Popen(["journalctl", "-k", "-f", "--since", "-24h", "-o", "short-unix", "--no-pager",
                                 "-g", "UFW (DOCKER )?BLOCK"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True)
    except OSError:
        w.status["fw"] = L("journal illisible", "journal unreadable")
        return
    w.track(proc)
    w.status["fw"] = FW_ON
    for line in proc.stdout:
        if w.stop.is_set():
            break
        m = UFW.search(line)
        if not m:
            continue
        try:
            ts = float(line.split(" ", 1)[0])
        except ValueError:
            ts = time.time()
        docker, iface, src, dst, proto, port = m.groups()
        k = (src, proto.lower(), port or "-", iface or "?", "docker" if docker else "")
        with w.lock:
            e = w.refused.setdefault(k, [0, ts, ts])
            e[0] += 1
            e[2] = ts


def reap(w):
    """End every child process, whether or not its output is moving: a follower blocked on a quiet
    journal never sees the stop flag, so it is terminated from here, waited for, killed if it lingers."""
    with w.lock:
        procs, w.procs = w.procs, []
    for p in procs:
        if p.poll() is None:
            p.terminate()
    for p in procs:
        try:
            p.wait(timeout=1)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


REFUSED_KEEP = 24 * 3600      # what "toward me" covers
REFUSED_SENT = 40             # rows in the JSON: the panel reads 40 at most


def prune_refused(w):
    """Drop the refusals older than 24 h (call with w.lock held): the background watcher runs for days."""
    old = time.time() - REFUSED_KEEP
    for k in [k for k, v in w.refused.items() if v[2] < old]:
        del w.refused[k]


INVALID = 2147483647


def phone_loop(w):
    if not shutil.which("adb"):
        w.status["phone"] = L("adb absent", "adb missing")
        return
    while not w.stop.is_set():
        try:
            out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=5).stdout
            serials = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith("device")]
            if not serials:
                w.status["phone"] = L("pas de téléphone (adb)", "no phone (adb)")
                w.cell = None
            else:
                s = serials[0]
                reg = subprocess.run(["adb", "-s", s, "shell", "dumpsys telephony.registry"],
                                     capture_output=True, text=True, timeout=8).stdout
                op = subprocess.run(["adb", "-s", s, "shell", "getprop gsm.operator.alpha"],
                                    capture_output=True, text=True, timeout=5).stdout.strip().split(",")[0]
                dbm, tech = None, ""
                m = re.search(r"ssRsrp\s*=\s*(-?\d+)", reg)
                if m and int(m.group(1)) not in (INVALID, -INVALID) and int(m.group(1)) < 0:
                    dbm, tech = int(m.group(1)), "5G"
                if dbm is None:
                    m = re.search(r"CellSignalStrengthLte:.*?rsrp=(-?\d+)", reg)
                    if m and int(m.group(1)) < 0 and int(m.group(1)) != -INVALID:
                        dbm, tech = int(m.group(1)), "4G"
                w.cell = ("%s %s" % (op[:16], tech)).strip(), dbm
                w.status["phone"] = L("téléphone %s", "phone %s") % s[:18]
        except (subprocess.SubprocessError, OSError):
            w.status["phone"] = L("adb ne répond pas", "adb not answering")
        w.stop.wait(10.0)


# ---------------------------------------------------------------- drawing

C_DIM, C_WIFI, C_BT, C_CELL, C_RING, C_SWEEP, C_SEL, C_HOT, C_COLD = range(1, 10)


def colors():
    """The terminal's 16 base colours, so radar7 follows the Omarchy theme."""
    curses.start_color()
    curses.use_default_colors()
    grey = 8 if curses.COLORS >= 16 else curses.COLOR_BLUE
    pal = {
        C_DIM: grey, C_RING: grey, C_WIFI: curses.COLOR_CYAN, C_BT: curses.COLOR_MAGENTA,
        C_CELL: curses.COLOR_YELLOW, C_SWEEP: curses.COLOR_CYAN, C_SEL: -1,
        C_HOT: curses.COLOR_RED, C_COLD: curses.COLOR_BLUE,
    }
    for k, v in pal.items():
        curses.init_pair(k, v, -1)


def put(win, y, x, s, attr=0):
    h, wd = win.getmaxyx()
    if y < 0 or y >= h or x >= wd:
        return
    if x < 0:
        s, x = s[-x:], 0
    try:
        win.addstr(y, x, s[: max(0, wd - x - (1 if y == h - 1 else 0))], attr)
    except curses.error:
        pass


def radius_of(d, R):
    return R * math.log10(1 + min(d, DMAX)) / math.log10(1 + DMAX)


def bars(dbm, lo=-100, hi=-40, width=10):
    f = 0 if dbm is None else max(0.0, min(1.0, (dbm - lo) / (hi - lo)))
    k = int(round(f * width))
    return "█" * k + "░" * (width - k)


def fmt_m(d):
    return "?" if d is None else ("%.1f m" % d if d < 10 else "%d m" % round(d))


def glyph(kind):
    return "◆" if kind == "wifi" else "●"


def kcol(kind):
    return C_WIFI if kind == "wifi" else C_BT


def arrow(t):
    return "▲" if t > 0 else "▼" if t < 0 else " "


TWIN_LABEL = {"open_twin": L("copie ouverte d'un réseau protégé", "open copy of a protected network"),
              "enterprise_twin": L("copie à mot de passe d'un réseau d'entreprise", "shared-password copy of an enterprise network"),
              "known_downgrade": L("plus faible que ton réseau enregistré", "weaker than your saved network")}


def draw_radar(scr, w, items, sel_keys, sweep, x0, width, height, tw=None):
    tw = tw or {}
    cy = height // 2
    R = max(3, min(height // 2 - 1, width // 4 - 1))
    cx = x0 + width // 2
    ring_attr = curses.color_pair(C_RING)
    for ring in RINGS:
        r = radius_of(ring, R)
        steps = max(24, int(r * 12))
        for i in range(steps):
            a = 2 * math.pi * i / steps
            put(scr, cy + int(round(r * math.sin(a))), cx + int(round(2 * r * math.cos(a))), "·", ring_attr)
    # the axis between the two halves, with the ring distances on it
    for x in range(cx - 2 * R, cx + 2 * R + 1):
        put(scr, cy, x, "─", ring_attr)
    for ring in RINGS:
        r = radius_of(ring, R)
        label = " %d m " % ring
        put(scr, cy, cx + int(round(2 * r)) - len(label) // 2, label, curses.color_pair(C_DIM))
    put(scr, cy - R, cx - 2 * R, "◆ Wi-Fi", curses.color_pair(C_WIFI) | curses.A_BOLD)
    put(scr, cy + R, cx - 2 * R, "● Bluetooth", curses.color_pair(C_BT) | curses.A_BOLD)
    # sweep line and its afterglow
    for k, glow in ((0, curses.A_BOLD), (0.12, 0), (0.24, curses.A_DIM)):
        a = sweep - k
        for t in range(1, int(R) + 1):
            put(scr, cy + int(round(t * math.sin(a))), cx + int(round(2 * t * math.cos(a))),
                "•" if k == 0 else "·", curses.color_pair(C_SWEEP) | glow)
    put(scr, cy, cx, "◎", curses.color_pair(C_SEL) | curses.A_BOLD)
    # blips light up when the beam passes, then fade
    now = time.monotonic()
    label = None
    for s in items:
        if s.dist is None:
            continue
        if (sweep - s.angle) % (2 * math.pi) < 0.15:
            s.hit = now
        glow = now - s.hit
        r = radius_of(s.dist, R)
        y, x = cy + int(round(r * math.sin(s.angle))), cx + int(round(2 * r * math.cos(s.angle)))
        if s.key in sel_keys:
            put(scr, y, x - 1, "[" + glyph(s.kind) + "]", curses.color_pair(C_SEL) | curses.A_BOLD)
            label = label or (y, x, s.name)
        else:
            col = C_HOT if (s.kind == "wifi" and s.name in tw) else C_CELL if s.sec == "open" else kcol(s.kind)
            attr = curses.color_pair(col) | (curses.A_BOLD if glow < 1.2 else (0 if glow < 3 else curses.A_DIM))
            put(scr, y, x, glyph(s.kind), attr)
    if label:
        y, x, name = label
        put(scr, y, x + 3, " " + name[:22] + " ", curses.color_pair(C_SEL) | curses.A_BOLD)
    # top lines: phones counted from BLE, and the phone's cell (far away, no bearing here)
    put(scr, 0, x0 + 1, (L("≈ %d téléphone%s à proximité", "≈ %d phone%s nearby") % (w.phones, "s" if w.phones > 1 else "")),
        curses.color_pair(C_BT) | curses.A_BOLD)
    if tw:
        name, (lvl, why) = next(iter(tw.items()))
        more = L("  (+%d autres)", "  (+%d more)") % (len(tw) - 1) if len(tw) > 1 else ""
        put(scr, 2, x0 + 1, L("⚠ sosie possible : %s, %s%s", "⚠ possible evil twin: %s, %s%s") % (name[:24], TWIN_LABEL[why], more),
            curses.color_pair(C_HOT) | curses.A_BOLD)
    if w.cell:
        lab, dbm = w.cell
        put(scr, 1, x0 + 1, L("antenne %s  %s  %s", "cell %s  %s  %s") % (lab, bars(dbm, -125, -75, 6), "%d dBm" % dbm if dbm is not None else "?"),
            curses.color_pair(C_CELL))


def build_rows(groups, open_groups):
    """List rows: section titles, groups, and the members of opened groups."""
    rows = []
    for kind, title in (("wifi", "WI-FI"), ("bt", "BLUETOOTH")):
        gs = [g for g in groups if g[0].kind == kind]
        if not gs:
            continue
        n = sum(len(g) for g in gs)
        sub = (L("%d réseaux · %d points d'accès", "%d networks · %d access points") % (len(gs), n)) if kind == "wifi" else (L("%d appareils", "%d devices") % n)
        rows.append(("title", kind, title + "  " + sub))
        for g in gs:
            gid = (kind, g[0].name)
            rows.append(("group", gid, g, gid in open_groups))
            if len(g) > 1 and gid in open_groups:
                for s in g:
                    rows.append(("member", s.key, s))
    return rows


def row_id(row):
    return (row[0], row[1])


def draw_list(scr, rows, sel, x0, width, height, top, tw=None):
    tw = tw or {}
    put(scr, 0, x0, "SOURCE".ljust(26) + "  dBm    dist", curses.color_pair(C_DIM) | curses.A_BOLD)
    nrows = height - 3
    for i, row in enumerate(rows[top: top + nrows]):
        y = 1 + i
        kind_row = row[0]
        if kind_row == "title":
            put(scr, y, x0, row[2][: width - 1], curses.color_pair(kcol(row[1])) | curses.A_BOLD)
            continue
        if kind_row == "group":
            g = row[2]
            s = g[0]
            name = s.name if len(g) == 1 else "%s ×%d" % (s.name, len(g))
            bands = sorted({m.detail for m in g if m.detail}) if s.kind == "wifi" else [s.detail]
            more = ("▾ " if row[3] else "▸ ") if len(g) > 1 else "  "
            sec = ""
            if s.kind == "wifi":
                secs = sorted({m.sec for m in g if m.sec})
                sec = ("⚠ " + SEC_LABEL["open"] if "open" in secs else "/".join(SEC_LABEL.get(x, x) for x in secs)).ljust(11)
                if s.name in tw:
                    sec = (L("⚠ SOSIE", "⚠ TWIN")).ljust(11)
            line = "%s%s %-22s %5s %7s %s %s%s" % (more, glyph(s.kind), name[:22],
                   "%d" % round(s.dbm) if s.dbm is not None else "?", fmt_m(s.dist), arrow(s.trend),
                   sec, " ".join(b for b in bands if b))
        else:
            s = row[2]
            addr = s.key.split(":", 1)[1][-8:]
            line = "    └ %-20s %5s %7s %s" % ((s.detail + " " + addr).strip()[:20],
                   "%d" % round(s.dbm) if s.dbm is not None else "?", fmt_m(s.dist), arrow(s.trend))
        attr = curses.color_pair(kcol(s.kind))
        if s.kind == "wifi" and any(m.sec == "open" for m in (row[2] if kind_row == "group" else [s])):
            attr = curses.color_pair(C_CELL)
        if s.kind == "wifi" and s.name in tw:
            attr = curses.color_pair(C_HOT) | curses.A_BOLD
        if sel is not None and row_id(row) == sel:
            attr = curses.color_pair(C_SEL) | curses.A_REVERSE
        put(scr, y, x0, line.ljust(width - 1)[: width - 1], attr)


def slope(hist, window=5.0):
    """dB per second over the last `window` seconds (least squares)."""
    if len(hist) < 3:
        return 0.0
    t_end = hist[-1][0]
    pts = [(t, v) for t, v in hist if t_end - t <= window]
    if len(pts) < 3:
        return 0.0
    n = len(pts)
    mt = sum(t for t, _ in pts) / n
    mv = sum(v for _, v in pts) / n
    den = sum((t - mt) ** 2 for t, _ in pts)
    return 0.0 if den == 0 else sum((t - mt) * (v - mv) for t, v in pts) / den


def draw_hunt(scr, s, H, W, hist):
    put(scr, 1, 2, L("CHASSE  ", "HUNT  ") + glyph(s.kind) + " " + ("Wi-Fi " if s.kind == "wifi" else "Bluetooth ") + s.name,
        curses.color_pair(C_SEL) | curses.A_BOLD)
    put(scr, 2, 2, (s.detail + "  " + s.key.split(":", 1)[1]).strip(), curses.color_pair(C_DIM))
    dbm = s.dbm
    put(scr, 5, 4, "%d dBm" % round(dbm) if dbm is not None else "?", curses.color_pair(C_SEL) | curses.A_BOLD)
    put(scr, 5, 20, "≈ " + fmt_m(s.dist), curses.color_pair(C_SEL))
    lo, hi = -100, -35
    width = max(10, min(60, W - 12))
    put(scr, 7, 4, bars(dbm, lo, hi, width), curses.color_pair(C_HOT if (dbm or lo) > -60 else kcol(s.kind)))
    put(scr, 8, 4, L("loin", "far"), curses.color_pair(C_DIM))
    put(scr, 8, 4 + width - len(L("tout près", "very near")), L("tout près", "very near"), curses.color_pair(C_DIM))
    vals = [v for _, v in hist]
    if vals:
        peak = max(vals)
        t_peak = next(t for t, v in reversed(hist) if v == peak)
        px = 4 + int(round(max(0.0, min(1.0, (peak - lo) / (hi - lo))) * width)) - 1
        put(scr, 6, max(4, px), "▼", curses.color_pair(C_CELL) | curses.A_BOLD)
        put(scr, 10, 4, L("pic %d dBm, il y a %d s", "peak %d dBm, %d s ago") % (round(peak), time.monotonic() - t_peak), curses.color_pair(C_CELL))
    k = slope(hist)
    word, col = (L("plus chaud", "warmer"), C_HOT) if k > 0.3 else (L("plus froid", "colder"), C_COLD) if k < -0.3 else (L("stable", "steady"), C_DIM)
    put(scr, 5, 34, "%s  %+.1f dB/s" % (word, k), curses.color_pair(col) | curses.A_BOLD)
    if vals:
        ticks = "▁▂▃▄▅▆▇█"
        sp = "".join(ticks[max(0, min(7, int((v - lo) / (hi - lo) * 8)))] for v in vals[-width:])
        put(scr, 12, 4, sp, curses.color_pair(kcol(s.kind)))
        put(scr, 13, 4, L("30 dernières secondes", "last 30 seconds") if len(vals) >= 60 else "", curses.color_pair(C_DIM))
    put(scr, 15, 4, L("Déplace-toi avec le portable : le signal monte quand tu t'approches ; le ▼ garde le meilleur endroit.", "Walk around with the laptop: the signal rises as you get closer; the ▼ keeps the best spot."),
        curses.color_pair(C_DIM))


SEC_LABEL = {"open": L("ouvert", "open"), "enterprise": L("entreprise", "enterprise")}
BT_WHAT = {"connected": L("connecté", "connected"), "disconnected": L("déconnecté", "disconnected"),
           "paired": L("appairé", "paired"), "unpaired": L("appairage retiré", "unpaired")}


def ago(ts):
    d = max(0, time.time() - ts)
    return "%d s" % d if d < 90 else ("%d min" % (d / 60) if d < 5400 else "%d h" % (d / 3600))


def draw_toward(scr, w, H, W):
    """What reached for this machine: connections the firewall refused, Bluetooth links."""
    put(scr, 1, 2, L("VERS MOI", "TOWARD ME"), curses.color_pair(C_SEL) | curses.A_BOLD)
    put(scr, 1, 13, L("ce qui a cherché à joindre ce portable (24 h)", "what reached for this laptop (24 h)"), curses.color_pair(C_DIM))
    with w.lock:
        prune_refused(w)
        refused = sorted(w.refused.items(), key=lambda kv: -kv[1][2])
        events = list(reversed(w.bt_events))
    y = 3
    put(scr, y, 2, L("PARE-FEU  connexions refusées (ufw en garde au plus 3 par minute)", "FIREWALL  refused connections (ufw keeps at most 3 a minute)"), curses.color_pair(C_HOT) | curses.A_BOLD)
    y += 1
    if not refused:
        put(scr, y, 4, L("rien depuis 24 h", "nothing in 24 h") if w.status["fw"] == FW_ON else w.status["fw"], curses.color_pair(C_DIM))
        y += 1
    half = max(6, (H - 10) // 2)
    for (src, proto, port, iface, docker), (n, first, last) in refused[:half]:
        line = "%-8s %-39s → %s %-5s  %-10s ×%-4d %s" % (ago(last), src[:39], proto, port, iface[:10], n,
                                                         L("vers un conteneur", "to a container") if docker else "")
        put(scr, y, 4, line[: W - 6], curses.color_pair(C_SEL))
        y += 1
    y += 1
    put(scr, y, 2, L("BLUETOOTH  connexions et appairages (entrants ou sortants : BlueZ ne dit pas qui a commencé)", "BLUETOOTH  links and pairings (in or out: BlueZ does not say who started)"),
        curses.color_pair(C_BT) | curses.A_BOLD)
    y += 1
    if not events:
        put(scr, y, 4, L("rien depuis le lancement de radar7", "nothing since radar7 started"), curses.color_pair(C_DIM))
    for ts, dev, what in events[: max(0, H - y - 3)]:
        put(scr, y, 4, ("%-8s %-30s %s" % (ago(ts), dev[:30], BT_WHAT.get(what, what)))[: W - 6], curses.color_pair(C_SEL))
        y += 1


def bottom_bar(scr, H, W, help_txt, status):
    """Help on the left, sources' state on the right; the state yields when space is short."""
    put(scr, H - 1, 1, help_txt, curses.color_pair(C_DIM))
    room = W - len(help_txt) - 5
    if room > 10:
        st = status if len(status) <= room else status[: room - 1] + "…"
        put(scr, H - 1, W - len(st) - 2, st, curses.color_pair(C_DIM))


def main(scr, demo=False, phone=False):
    locale.setlocale(locale.LC_ALL, "")
    curses.curs_set(0)
    try:
        curses.set_escdelay(25)
    except AttributeError:
        pass
    scr.nodelay(True)
    scr.keypad(True)
    colors()
    w = World()
    loops = (wifi_loop, bt_loop, firewall_loop) + ((phone_loop,) if phone else ())
    if not phone:
        w.status["phone"] = L("désactivé (--phone)", "off (--phone)")
    for fn in ((demo_loop,) if demo else loops):
        threading.Thread(target=fn, args=(w,), daemon=True).start()
    show = {"wifi", "bt"}
    sel, hunt_key, top = None, None, 0
    toward = False
    open_groups = set()
    hist = []
    sweep, last = 0.0, time.monotonic()
    try:
        while True:
            now = time.monotonic()
            sweep = (sweep + (now - last) * 1.6) % (2 * math.pi)
            last = now
            items = w.snapshot(show)
            by_key = {s.key: s for s in items}
            groups_now = w.groups(items)
            tw = twins(groups_now, w.known) if "wifi" in show else {}
            rows = build_rows(groups_now, open_groups)
            pick = [i for i, r in enumerate(rows) if r[0] != "title"]
            ids = [row_id(rows[i]) for i in pick]
            if sel not in ids:
                sel = ids[0] if ids else None
            pos = ids.index(sel) if sel in ids else None
            ch = scr.getch()
            if ch in (ord("q"), ord("Q")):
                break
            if ch == 27:
                hunt_key, toward = None, False
            elif ch == ord("v") and hunt_key is None:
                toward = not toward
            elif hunt_key is None and ch in (curses.KEY_DOWN, ord("j")) and ids:
                sel = ids[min(len(ids) - 1, (pos or 0) + 1)]
            elif hunt_key is None and ch in (curses.KEY_UP, ord("k")) and ids:
                sel = ids[max(0, (pos or 0) - 1)]
            elif hunt_key is None and ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT, curses.KEY_LEFT) and sel:
                row = rows[pick[pos]]
                if row[0] == "group" and len(row[2]) > 1 and ch != curses.KEY_ENTER and ch not in (10, 13):
                    (open_groups.add if ch == curses.KEY_RIGHT else open_groups.discard)(row[1])
                elif row[0] == "group" and len(row[2]) > 1:
                    open_groups ^= {row[1]}
                elif ch in (10, 13, curses.KEY_ENTER):
                    hunt_key, hist = (row[2][0].key if row[0] == "group" else row[1]), []
            elif ch == ord("w"):
                show ^= {"wifi"}
            elif ch == ord("b"):
                show ^= {"bt"}
            H, W = scr.getmaxyx()
            scr.erase()
            status = "  ".join("%s %s" % (k, v) for k, v in (("Wi-Fi", w.status["wifi"] if "wifi" in show else L("masqué", "hidden")),
                                                             ("BT", w.status["bt"] if "bt" in show else L("masqué", "hidden")),
                                                             (L("tél", "phone"), w.status["phone"]),
                                                             (L("refus", "refused"), "%d" % sum(e[0] for e in w.refused.values()))))
            if toward:
                draw_toward(scr, w, H, W)
                bottom_bar(scr, H, W, L("v ou Échap retour   q quitter", "v or Esc back   q quit"), status)
            elif hunt_key is not None:
                s = by_key.get(hunt_key)
                if s is None:
                    put(scr, 2, 2, L("La source ne se fait plus entendre.", "The source has gone quiet."), curses.color_pair(C_DIM))
                else:
                    if s.dbm is not None and (not hist or now - hist[-1][0] > 0.5):
                        hist.append((now, s.dbm))
                        hist = hist[-400:]
                    draw_hunt(scr, s, H, W, hist)
                bottom_bar(scr, H, W, L("Échap retour   q quitter", "Esc back   q quit"), status)
            else:
                row = rows[pick[pos]] if pos is not None else None
                sel_keys = set()
                if row is not None:
                    sel_keys = {m.key for m in row[2]} if row[0] == "group" else {row[1]}
                rw = max(30, int(W * 0.55)) if W >= 90 else W
                draw_radar(scr, w, items, sel_keys, sweep, 0, rw, H - 2, tw)
                if W >= 90:
                    lw = W - rw - 1
                    nrows = H - 3
                    rpos = pick[pos] if pos is not None else 0
                    if rpos < top:
                        top = max(0, rpos - 1)
                    elif rpos >= top + nrows:
                        top = rpos - nrows + 1
                    draw_list(scr, rows, sel, rw + 1, lw, H, top, tw)
                put(scr, H - 2, 1, L("◆ Wi-Fi  ◆ ouvert  ● Bluetooth  ▲▼ tendance  ·  une seule antenne : l'angle ne dit rien, la distance est approximative", "◆ Wi-Fi  ◆ open  ● Bluetooth  ▲▼ trend  ·  one antenna: the angle means nothing, the distance is rough"),
                    curses.color_pair(C_DIM))
                bottom_bar(scr, H, W, L("↑↓ choisir  Entrée ouvrir/chasser  v vers moi  w Wi-Fi  b Bluetooth  q quitter", "↑↓ select  Enter open/hunt  v toward me  w Wi-Fi  b Bluetooth  q quit"), status)
            scr.refresh()
            time.sleep(0.06)
    finally:
        w.stop.set()
        reap(w)
        time.sleep(0.2)          # let the Bluetooth thread stop its discovery


# ---------------------------------------------------------------- json

LOOPS = {"wifi": wifi_loop, "wifi-passive": lambda w: wifi_loop(w, passive=True),
         "bt": bt_loop, "phone": phone_loop, "fw": firewall_loop}


def snapshot_json(w, sources):
    """The state of the world as one JSON-ready dict (what the Omarchy plugin reads)."""
    now_m, now = time.monotonic(), time.time()
    items = w.snapshot({"wifi", "bt"})
    out_groups = []
    gs = w.groups(items)
    tw = twins(gs, w.known)
    for g in gs:
        alert = tw.get(g[0].name) if g[0].kind == "wifi" else None
        out_groups.append({
            "kind": g[0].kind, "name": g[0].name,
            "alert": None if not alert else {"level": alert[0], "reason": alert[1]},
            "members": [{
                "key": s.key, "detail": s.detail, "sec": s.sec,
                "dbm": None if s.dbm is None else round(s.dbm, 1),
                "dist": None if s.dist is None else round(s.dist, 2),
                "trend": s.trend, "angle": round(s.angle, 4),
                "age": round(now_m - s.seen, 1),
            } for s in g],
        })
    with w.lock:
        prune_refused(w)
        refused = [{"src": k[0], "proto": k[1], "port": k[2], "iface": k[3], "docker": bool(k[4]),
                    "count": v[0], "first": round(v[1]), "last": round(v[2])}
                   for k, v in sorted(w.refused.items(), key=lambda kv: -kv[1][2])[:REFUSED_SENT]]
        events = [{"time": round(t), "device": d, "what": x} for t, d, x in reversed(w.bt_events)]
    return {
        "time": round(now, 1), "sources": sorted(sources),
        "status": {k: v for k, v in w.status.items() if k in sources or (k == "wifi" and "wifi-passive" in sources)},
        "phones": w.phones,
        "cell": None if not w.cell else {"label": w.cell[0], "dbm": w.cell[1]},
        "groups": out_groups, "refused": refused, "bt_events": events,
    }


DEMO = [  # fictional sources for screenshots and tests: (kind, name, detail, sec, dbm)
    ("wifi", "Studio", "5 GHz", "WPA3", -48), ("wifi", "Studio", "2.4 GHz", "WPA3", -55),
    ("wifi", "Studio", "2.4 GHz", "open", -63),                       # an evil twin, for the demo
    ("wifi", "Harbour Cafe", "2.4 GHz", "open", -71), ("wifi", "Station Free Wi-Fi", "5 GHz", "open", -83),
    ("wifi", "Office-North", "5 GHz", "enterprise", -66), ("wifi", "Neighbour_42", "2.4 GHz", "WPA2", -74),
    ("bt", "Headphones", "audio", "", -58), ("bt", "Keyboard", "keyboard", "", -62),
    ("bt", "Apple (anonymous)", "probable phone", "", -77), ("bt", "Speaker", "audio", "", -81),
]


def demo_loop(w):
    import random
    rng = random.Random(7)
    while not w.stop.is_set():
        for i, (kind, name, detail, sec, dbm) in enumerate(DEMO):
            v = dbm + rng.uniform(-2.5, 2.5)
            fn = (lambda x: wifi_distance(x, 2437)) if kind == "wifi" else (lambda x: bt_distance(x, None))
            w.put("%s:demo:%02d" % (kind[0], i), kind, name, detail, v, fn, sec)
        w.phones = 1
        w.status.update({"wifi": "demo", "bt": "demo", "fw": "demo"})
        with w.lock:
            w.refused = {("203.0.113.24", "tcp", "22", "wlan0", ""): [3, time.time() - 400, time.time() - 120]}
        w.stop.wait(1.0)


def run_json(sources, interval, demo=False):
    """One JSON object per line on stdout until stdin closes, SIGTERM, or a broken pipe."""
    w = World()
    for name in ([] if demo else sources):
        threading.Thread(target=LOOPS[name], args=(w,), daemon=True).start()
    if demo:
        threading.Thread(target=demo_loop, args=(w,), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: w.stop.set())
    try:
        while not w.stop.is_set():
            sys.stdout.write(json.dumps(snapshot_json(w, sources), ensure_ascii=False) + "\n")
            sys.stdout.flush()
            w.stop.wait(interval)
    except BrokenPipeError:
        # the reader went away: silence the interpreter's final flush as well
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except KeyboardInterrupt:
        pass
    finally:
        w.stop.set()
        reap(w)
        time.sleep(0.3)          # let the Bluetooth thread stop its discovery


def cli():
    p = argparse.ArgumentParser(prog="radar7", description="What broadcasts around this machine.")
    p.add_argument("--json", action="store_true", help="print the state as JSON lines instead of the terminal view")
    p.add_argument("--sources", default="wifi,bt,fw",
                   help="comma list among wifi, wifi-passive (no scan request), bt, phone, fw (default: wifi,bt,fw; "
                        "phone, over adb, is opt-in); --json only")
    p.add_argument("--phone", action="store_true",
                   help="terminal view: also read the serving cell of a phone over adb (off by default)")
    p.add_argument("--interval", type=float, default=1.0, help="seconds between JSON lines (default 1)")
    p.add_argument("--demo", action="store_true", help="fictional sources instead of the radios")
    a = p.parse_args()
    if a.json:
        sources = [x for x in a.sources.split(",") if x in LOOPS]
        run_json(sources, max(0.2, a.interval), a.demo)
        return
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(main, a.demo, a.phone)


if __name__ == "__main__":
    cli()
