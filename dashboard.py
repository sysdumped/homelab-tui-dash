#!/usr/bin/env python3
"""Homelab dashboard TUI — Proxmox VE, OPNsense, QNAP.

Pensata per un monitor 1366x768 a schermo intero (cage + foot), circa 165x47 celle.

Uso:
    dashboard.py [config.toml]      # dati reali
    dashboard.py --demo             # dati finti, per provare il layout
"""
from __future__ import annotations

import asyncio
import random
import re
import sys
import time
import tomllib
from collections import deque
from datetime import datetime
from pathlib import Path

import httpx
from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Grid, Horizontal, Vertical
from textual.renderables.digits import Digits as DigitsR
from textual.widget import Widget
from textual.widgets import Static

HISTORY = 450       # campioni WAN nel grafico (15 min a 2 s)
NODE_HISTORY = 30   # campioni CPU per la sparkline dei nodi


# ───────────────────────── helper di formattazione ─────────────────────────
def hbytes(n: float) -> str:
    n = float(n or 0)
    for u in ("B", "K", "M", "G", "T", "P"):
        if abs(n) < 1024:
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}E"


def hbits(n: float) -> str:
    n = float(n or 0)
    for u in ("b", "Kb", "Mb", "Gb"):
        if n < 1000:
            return f"{n:5.1f} {u}/s"
        n /= 1000
    return f"{n:.1f} Tb/s"


def hdur(s: float) -> str:
    s = int(s or 0)
    d, s = divmod(s, 86400)
    h = s // 3600
    return f"{d}g{h:02d}h" if d else f"{h}h{(s % 3600) // 60:02d}m"


def first_key(d: dict, *keys, default=0):
    for k in keys:
        if k in d:
            return d[k]
    return default


_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4, "PB": 1024**5}


def parse_num(s: str) -> float:
    m = re.search(r"-?\d+(?:\.\d+)?", s or "")
    return float(m.group()) if m else 0.0


def parse_size(s: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KMGTP]?B)", (s or "").upper())
    return float(m.group(1)) * _UNITS[m.group(2)] if m else 0.0


# ───────────────────────── sorgenti dati ─────────────────────────
class PVE:
    """Proxmox VE via API token (ruolo PVEAuditor è sufficiente)."""

    def __init__(self, c: dict):
        self.c = c
        self.http = httpx.AsyncClient(
            base_url=c["url"].rstrip("/") + "/api2/json",
            headers={"Authorization": f"PVEAPIToken={c['token_id']}={c['token_secret']}"},
            verify=c.get("verify_tls", True),
            timeout=8,
        )
        self.prev_net: dict[int, tuple[float, int, int]] = {}
        # vmid -> (scadenza, % disco o None); le VM QEMU passano dal guest agent
        self.disk_cache: dict[int, tuple[float, float | None]] = {}
        self.disk_sem = asyncio.Semaphore(4)

    # filesystem da ignorare nel calcolo dello spazio (virtuali, read-only, CD)
    SKIP_FS = {"tmpfs", "devtmpfs", "squashfs", "overlay", "iso9660", "udf", "cdfs", "ramfs",
               "proc", "sysfs", "efivarfs", "vfat", "fat32"}

    async def _qemu_disk(self, node: str, vmid: int) -> float | None:
        """% del filesystem più pieno secondo il guest agent; None se l'agent non risponde."""
        async with self.disk_sem:
            try:
                data = await self._get(f"/nodes/{node}/qemu/{vmid}/agent/get-fsinfo")
            except Exception:
                return None
        fss = data.get("result", data) if isinstance(data, dict) else data
        worst, seen = None, set()
        for fs in fss or []:
            total, used = fs.get("total-bytes"), fs.get("used-bytes")
            if not total or used is None or str(fs.get("type", "")).lower() in self.SKIP_FS:
                continue
            key = fs.get("name") or fs.get("mountpoint")
            if key in seen:            # bind mount dello stesso device
                continue
            seen.add(key)
            p = used / total * 100
            worst = p if worst is None else max(worst, p)
        return worst

    async def _fill_disk(self, guests: list[dict]) -> None:
        now = time.monotonic()
        ttl = self.c.get("vm_disk_interval", 60)
        todo = []
        for g in guests:
            vmid = g.get("vmid")
            if g.get("type") == "lxc":
                # per i container PVE riporta già l'occupazione reale del rootfs
                g["disk_pct"] = g["disk"] / g["maxdisk"] * 100 if g.get("maxdisk") else None
                continue
            exp, val = self.disk_cache.get(vmid, (0, None))
            g["disk_pct"] = val
            if now >= exp:
                todo.append(g)
        if not todo:
            return
        vals = await asyncio.gather(*(self._qemu_disk(g["node"], g["vmid"]) for g in todo))
        for g, v in zip(todo, vals):
            # senza agent riprova meno spesso, per non bussare inutilmente ogni minuto
            self.disk_cache[g["vmid"]] = (now + (ttl if v is not None else ttl * 5), v)
            g["disk_pct"] = v

    async def _get(self, path: str):
        r = await self.http.get(path)
        r.raise_for_status()
        return r.json()["data"]

    async def fetch(self) -> dict:
        res = await self._get("/cluster/resources")
        now = time.monotonic()
        guests = []
        for g in res:
            if g.get("type") not in ("qemu", "lxc") or g.get("status") != "running":
                continue
            prev = self.prev_net.get(g.get("vmid"))
            nin, nout = g.get("netin", 0), g.get("netout", 0)
            if prev and now > prev[0]:
                dt = now - prev[0]
                g["rate"] = max(0, (nin - prev[1]) + (nout - prev[2])) * 8 / dt
            else:
                g["rate"] = 0
            self.prev_net[g.get("vmid")] = (now, nin, nout)
            guests.append(g)
        if self.c.get("vm_disk", True):
            await self._fill_disk(guests)

        storage, seen = [], set()
        for s in res:
            if s.get("type") != "storage" or s.get("status") != "available" or not s.get("maxdisk"):
                continue
            key = s["storage"] if s.get("shared") else f"{s['node']}/{s['storage']}"
            if key in seen or s["storage"] in self.c.get("hide_storage", []):
                continue
            seen.add(key)
            s["label"] = key
            storage.append(s)

        out = {
            "nodes": sorted((r for r in res if r.get("type") == "node"), key=lambda r: r.get("node", "")),
            "guests": guests,
            "storage": sorted(storage, key=lambda s: s["label"]),
            "ceph": None,
        }
        if self.c.get("ceph"):
            try:
                out["ceph"] = await self._get("/cluster/ceph/status")
            except Exception as e:  # Ceph opzionale: non deve far cadere il pannello
                out["ceph"] = {"error": str(e)}
        return out


class OPNsense:
    """OPNsense via API key/secret (utente con privilegi Diagnostics + Gateways)."""

    def __init__(self, c: dict):
        self.c = c
        self.http = httpx.AsyncClient(
            base_url=c["url"].rstrip("/") + "/api",
            auth=(c["key"], c["secret"]),
            verify=c.get("verify_tls", True),
            timeout=15,  # /traffic/top campiona per qualche secondo
        )
        self.prev: dict[str, tuple[float, int, int]] = {}
        self.names: dict[str, str] = c.get("names", {})

    async def _get(self, path: str):
        r = await self.http.get(path)
        r.raise_for_status()
        return r.json()

    def _wan_list(self) -> list[str]:
        w = self.c.get("wan", "wan")
        items = w if isinstance(w, list) else str(w).split(",")
        return [i.strip() for i in items if i.strip()]

    @staticmethod
    def _find_if(ifs: dict, want: str) -> dict:
        """Cerca per id interno (wan, opt1...), poi per descrizione (WAN1, ...)."""
        if want in ifs:
            return ifs[want]
        for k, v in ifs.items():
            if isinstance(v, dict) and str(v.get("name", "")).lower() == want.lower():
                return v
        avail = ", ".join(f"{k}={v.get('name', '?')}" for k, v in ifs.items() if isinstance(v, dict))
        raise KeyError(f"interfaccia '{want}' non trovata; disponibili: {avail}")

    async def fetch_wan(self) -> dict:
        data = await self._get("/diagnostics/traffic/interface")
        ifs = data.get("interfaces", data)
        now = time.monotonic()
        per = []
        for name in self._wan_list():
            w = self._find_if(ifs, name)
            ib = int(first_key(w, "bytes received", "inbytes"))
            ob = int(first_key(w, "bytes transmitted", "outbytes"))
            prev = self.prev.get(name)
            rx = tx = None
            if prev and now > prev[0]:
                dt = now - prev[0]
                rx = max(0, ib - prev[1]) * 8 / dt
                tx = max(0, ob - prev[2]) * 8 / dt
            self.prev[name] = (now, ib, ob)
            per.append({"name": w.get("name", name), "rx": rx, "tx": tx})
        ready = [p for p in per if p["rx"] is not None]
        rx = sum(p["rx"] for p in ready) if len(ready) == len(per) else None
        tx = sum(p["tx"] for p in ready) if len(ready) == len(per) else None
        try:
            gws = (await self._get("/routes/gateway/status")).get("items", [])
        except Exception:
            gws = []
        return {"rx": rx, "tx": tx, "per_wan": per if len(per) > 1 else [], "gateways": gws}

    async def fetch_top(self) -> list[dict]:
        ifaces = self.c.get("top_interfaces", ["lan"])
        if isinstance(ifaces, str):
            ifaces = [i.strip() for i in ifaces.split(",") if i.strip()]
        data = await self._get(f"/diagnostics/traffic/top/{','.join(ifaces)}")
        # OPNsense risponde [] (lista PHP vuota) quando nessuna interfaccia richiesta esiste
        if isinstance(data, list):
            if not data:
                raise KeyError(f"top_interfaces {ifaces} non riconosciute: usa gli id interni (lan, opt1...)")
            contents = data
        else:
            contents = list(data.values())
        agg: dict[str, dict] = {}
        for content in contents:
            records = content.get("records", []) if isinstance(content, dict) else content
            for r in records or []:
                if not isinstance(r, dict):
                    continue
                addr = r.get("address")
                if not addr:
                    continue
                e = agg.setdefault(addr, {"addr": addr, "down": 0.0, "up": 0.0,
                                          "name": self.names.get(addr) or r.get("rname") or ""})
                # Su un'interfaccia LAN: "out" dal firewall = download dell'host
                e["down"] += float(r.get("rate_bits_out", 0) or 0)
                e["up"] += float(r.get("rate_bits_in", 0) or 0)
        return sorted(agg.values(), key=lambda e: e["down"] + e["up"], reverse=True)


class QNAP:
    """QNAP via SNMP v2c (NAS-MIB, enterprise 24681). Richiede net-snmp (snmpget/snmpwalk)."""

    BASE = "1.3.6.1.4.1.24681.1.2"

    def __init__(self, c: dict):
        self.c = c

    async def _snmp(self, cmd: str, *oids: str) -> list[str]:
        p = await asyncio.create_subprocess_exec(
            cmd, "-v2c", "-c", self.c["community"], "-Oqv", "-t", "3", "-r", "1",
            self.c["host"], *oids,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await p.communicate()
        if p.returncode:
            raise RuntimeError(err.decode().strip() or f"{cmd} rc={p.returncode}")
        return [l.strip().strip('"') for l in out.decode().splitlines() if l.strip()]

    async def fetch(self) -> dict:
        b = self.BASE
        cpu, tmem, fmem, stemp = await self._snmp(
            "snmpget", f"{b}.1.0", f"{b}.2.0", f"{b}.3.0", f"{b}.6.0")
        d_name, d_temp, d_smart, v_name, v_tot, v_free, v_stat = await asyncio.gather(
            self._snmp("snmpwalk", f"{b}.11.1.2"), self._snmp("snmpwalk", f"{b}.11.1.3"),
            self._snmp("snmpwalk", f"{b}.11.1.7"), self._snmp("snmpwalk", f"{b}.17.1.2"),
            self._snmp("snmpwalk", f"{b}.17.1.4"), self._snmp("snmpwalk", f"{b}.17.1.5"),
            self._snmp("snmpwalk", f"{b}.17.1.6"),
        )
        tm, fm = parse_size(tmem), parse_size(fmem)
        return {
            "cpu": parse_num(cpu),
            "mem": (tm - fm) / tm * 100 if tm else 0,
            "mem_total": tm,
            "temp": parse_num(stemp),
            "disks": [{"name": n, "temp": parse_num(t), "smart": s}
                      for n, t, s in zip(d_name, d_temp, d_smart)],
            "volumes": [{"name": n, "total": parse_size(t), "free": parse_size(f), "status": st}
                        for n, t, f, st in zip(v_name, v_tot, v_free, v_stat)],
        }


class QNAPs:
    """Uno o più QNAP; un NAS irraggiungibile non nasconde gli altri."""

    def __init__(self, c):
        items = c if isinstance(c, list) else [c]
        self.nas = [(i.get("name") or i["host"], QNAP(i)) for i in items]
        self.interval = min(i.get("interval", 30) for i in items)

    async def fetch(self) -> list[dict]:
        async def one(name, q):
            try:
                return {"name": name, **await q.fetch()}
            except Exception as e:
                return {"name": name, "error": f"{type(e).__name__}: {e}"}
        res = await asyncio.gather(*(one(n, q) for n, q in self.nas))
        if all("error" in r for r in res):
            raise RuntimeError(res[0]["error"])
        return list(res)


# ───────────────────────── dati demo ─────────────────────────
class Demo:
    def __init__(self):
        self.t = 0

    async def pve(self) -> dict:
        nodes = [{"node": n, "status": "online", "cpu": random.uniform(.05, .6),
                  "mem": random.uniform(40, 80) * 1e9 / 100 * 64, "maxmem": 64e9,
                  "uptime": random.randint(2, 90) * 86400} for n in ("pve-a", "pve-b", "pve-c")]
        names = ["rke2-cp1", "rke2-w1", "rke2-w2", "authentik", "nextcloud", "immich", "zammad",
                 "librenms", "checkmk", "n8n", "rproxy", "netbox", "openobserve", "guac"]
        guests = [{"vmid": 100 + i, "name": n, "type": "qemu", "node": random.choice(nodes)["node"],
                   "cpu": random.betavariate(1.2, 6), "mem": random.uniform(.2, .9) * 8e9,
                   "maxmem": 8e9, "rate": random.expovariate(1 / 4e6),
                   "disk_pct": None if n in ("guac", "n8n") else random.uniform(15, 95)}
                  for i, n in enumerate(names)]
        storage = [{"label": "ceph-rbd", "disk": 3.1e12, "maxdisk": 7.2e12},
                   {"label": "cephfs", "disk": 0.8e12, "maxdisk": 7.2e12},
                   {"label": "pve-a/local", "disk": 88e9, "maxdisk": 98e9}]
        ceph = {"health": {"status": "HEALTH_WARN", "checks": {"X": {"summary": {
            "message": "1 pool(s) have no replicas configured"}}}},
                "pgmap": {"bytes_used": 3.9e12, "bytes_total": 14.4e12}}
        return {"nodes": nodes, "guests": guests, "storage": storage, "ceph": ceph}

    async def wan(self) -> dict:
        self.t += 1
        base = 60e6 + 50e6 * (1 + __import__("math").sin(self.t / 9))
        rx, tx = base * random.uniform(.6, 1.4), base * random.uniform(.05, .3)
        return {"rx": rx, "tx": tx,
                "per_wan": [{"name": "WAN1", "rx": rx * .8, "tx": tx * .7},
                            {"name": "WAN2", "rx": rx * .2, "tx": tx * .3}],
                "gateways": [{"name": "WAN_DHCP", "status_translated": "Online",
                              "delay": f"{random.uniform(6, 9):.1f} ms", "loss": "0.0 %"},
                             {"name": "WAN_LTE", "status_translated": "Online",
                              "delay": f"{random.uniform(28, 45):.1f} ms", "loss": "1.0 %"}]}

    async def top(self) -> list[dict]:
        hosts = [("192.168.10.21", "immich"), ("192.168.10.40", "pc-ale"), ("192.168.10.12", "nextcloud"),
                 ("192.168.20.5", "tv-sala"), ("192.168.10.30", "qnap"), ("192.168.20.11", "iphone"),
                 ("192.168.10.15", "rke2-w1"), ("192.168.30.2", "ap-studio"), ("192.168.10.50", ""),
                 ("192.168.20.8", "switch-casa"), ("192.168.10.60", "gophish"), ("192.168.10.61", "")]
        rows = [{"addr": a, "name": n, "down": random.expovariate(1 / 15e6),
                 "up": random.expovariate(1 / 3e6)} for a, n in hosts]
        return sorted(rows, key=lambda e: e["down"] + e["up"], reverse=True)

    async def qnap(self) -> list[dict]:
        a = await self._qnap_one("nas-main", 4, 8)
        b = await self._qnap_one("nas-backup", 2, 6)
        return [a, b]

    async def _qnap_one(self, name: str, ndisks: int, nvol: int = 2) -> dict:
        return {"name": name, "cpu": random.uniform(3, 35), "mem": random.uniform(45, 60), "mem_total": 16 * 1024**3,
                "temp": random.uniform(38, 44),
                "disks": [{"name": f"HDD{i}", "temp": random.uniform(33, 46), "smart": "GOOD"}
                          for i in range(1, ndisks + 1)],
                "volumes": [{"name": f"{n}", "total": 4 * 1024**4,
                             "free": random.uniform(.05, .9) * 4 * 1024**4, "status": "Ready"}
                            for n in ("DataVol1", "Backup", "Media", "Foto", "VM-iSCSI",
                                      "Docker", "Archivio", "Scratch")[:nvol]]}


    # storico per il grafico WAN e per le sparkline dei nodi, così l'anteprima non parte vuota
    def wan_history(self, n: int) -> tuple[list[float], list[float]]:
        import math
        rx, tx = [], []
        for i in range(n):
            base = 60e6 + 50e6 * (1 + math.sin(i / 23)) + 30e6 * math.sin(i / 5.3) ** 2
            burst = 120e6 if 140 < i % 260 < 170 else 0
            rx.append(max(2e6, base * random.uniform(.7, 1.2) + burst))
            tx.append(max(5e5, base * random.uniform(.05, .22) + (25e6 if 60 < i % 190 < 75 else 0)))
        return rx, tx

    def node_history(self, n: int) -> list[float]:
        import math
        ph = random.uniform(0, 6)
        return [max(2, min(98, 35 + 22 * math.sin(i / 4 + ph) + random.uniform(-8, 8))) for i in range(n)]


# ───────────────────────── stile ─────────────────────────
C = {
    "bg": "#0b0e14", "panel": "#0e1119", "tile": "#121624", "track": "#232a3d",
    "border": "#1f2536", "text": "#c0caf5", "dim": "#4c5375", "mute": "#7a83ad",
    "green": "#9ece6a", "yellow": "#e0af68", "orange": "#ff9e64", "red": "#f7768e",
    "cyan": "#7dcfff", "blue": "#7aa2f7", "purple": "#bb9af7", "teal": "#73daca",
}
ACCENT = {"pve": C["orange"], "guests": C["orange"], "net": C["cyan"], "nas": C["purple"]}

ICONS = {
    "plain": {"vm": "▣", "ct": "◇", "node": "◆", "nas": "▤", "gw": "◉", "down": "↓", "up": "↑",
              "alert": "▲", "ok": "●", "bad": "✖", "clock": "◷", "net": "⇅", "guest": "▣"},
    # richiede un Nerd Font (es. JetBrainsMono Nerd Font)
    "nerd": {"vm": "\U000f048b", "ct": "\uf1b2", "node": "\uf233", "nas": "\U000f02ca", "gw": "\uf0ac",
             "down": "\uf063", "up": "\uf062", "alert": "\uf071", "ok": "\uf058", "bad": "\uf057",
             "clock": "\uf017", "net": "\U000f0317", "guest": "\uf108"},
}
IC = ICONS["plain"]


def _rgb(c: str) -> tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def mix(a: str, b: str, t: float) -> str:
    t = max(0.0, min(1.0, t))
    ra, rb = _rgb(a), _rgb(b)
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(ra, rb))


def grad(p: float, warn: float = 70, crit: float = 90) -> str:
    """Colore continuo per una percentuale: verde → giallo (warn) → arancio → rosso (crit)."""
    stops = [(0, C["green"]), (max(0, warn - 15), C["green"]), (warn, C["yellow"]),
             ((warn + crit) / 2, C["orange"]), (crit, C["red"]), (100.1, C["red"])]
    p = max(0.0, min(100.0, float(p or 0)))
    for (p0, c0), (p1, c1) in zip(stops, stops[1:]):
        if p <= p1:
            return mix(c0, c1, (p - p0) / (p1 - p0) if p1 > p0 else 1)
    return C["red"]


def level(p: float, warn: float = 70, crit: float = 90) -> str:
    return grad(p, warn, crit)


EIGHTHS = " ▏▎▍▌▋▊▉█"
SPARK = "▁▂▃▄▅▆▇█"


def sbar(p: float, width: int = 8, warn: float = 70, crit: float = 90, label: bool = True) -> Text:
    """Barra a linea spessa (risoluzione mezza cella), con il colore che sfuma lungo la barra
    e la parte vuota in grigio scuro. Le righe vicine restano separate."""
    p = max(0.0, min(100.0, float(p or 0)))
    full = p / 100 * width
    t = Text(no_wrap=True)
    for i in range(width):
        f = max(0.0, min(1.0, full - i))
        col = grad((i + 1) / width * 100, warn, crit)
        if f >= .75:
            t.append("━", style=col)
        elif f >= .25:
            t.append("╸", style=col)
            # la metà destra della cella resta "vuota": niente carattere per mezza traccia
        else:
            t.append("━", style=C["track"])
    if label:
        t.append(f" {p:3.0f}%", style=f"bold {grad(p, warn, crit)}")
    return t


def hbar(v: float, vmax: float, width: int, color: str) -> Text:
    """Barra orizzontale senza fondo, che si accende verso la punta."""
    full = (v / vmax * width) if vmax else 0
    t = Text(no_wrap=True)
    for i in range(width):
        idx = round(max(0.0, min(1.0, full - i)) * 8)
        t.append(EIGHTHS[idx] if idx else " ", style=mix(C["dim"], color, (i + 1) / max(1, full)))
    return t


def spark(values, width: int, warn: float = 70, crit: float = 90) -> Text:
    vals = list(values)[-width:]
    t = Text(" " * (width - len(vals)), no_wrap=True)
    for v in vals:
        t.append(SPARK[min(7, int(max(0, v) / 100 * 8))], style=grad(v, warn, crit))
    return t


def pct(p: float, warn: float = 70, crit: float = 90) -> Text:
    p = float(p or 0)
    return Text(f"{p:3.0f}%", style=grad(p, warn, crit))


def hshort(bits: float) -> str:
    """Bit/s in forma breve per assi e KPI: 950K, 12.5M, 1.2G."""
    b = float(bits or 0)
    for u in ("", "K", "M", "G"):
        if b < 1000:
            return f"{b:.0f}{u}" if b >= 100 or not u else f"{b:.1f}{u}"
        b /= 1000
    return f"{b:.1f}T"


def nice(v: float) -> float:
    """Arrotonda in su a 1/2/2.5/5 × 10^k, per una scala che si legge."""
    import math
    if v <= 0:
        return 1.0
    e = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * e:
            return m * e
    return 10 * e


def mbps_digits(bits: float | None) -> tuple[str, str]:
    """Valore per le cifre grandi e la sua unità."""
    if bits is None:
        return "--", "Mb/s"
    if bits >= 1e9:
        return f"{bits / 1e9:.2f}", "Gb/s"
    if bits >= 100e6:
        return f"{bits / 1e6:.0f}", "Mb/s"
    return f"{bits / 1e6:.1f}", "Mb/s"


# ───────────────────────── animazione ─────────────────────────
class Anim:
    """I valori mostrati inseguono quelli veri: niente salti tra un aggiornamento e l'altro."""

    def __init__(self, speed: float = 0.28):
        self.v: dict = {}
        self.t: dict = {}
        self.speed = speed

    def __call__(self, key, target: float) -> float:
        target = float(target or 0)
        self.t[key] = target
        if key not in self.v:
            self.v[key] = 0.0          # al primo dato le barre "crescono" da zero
        return self.v[key]

    def step(self) -> bool:
        moved = False
        for k, tgt in self.t.items():
            cur = self.v.get(k, 0.0)
            d = tgt - cur
            if abs(d) > max(0.05, abs(tgt) * 0.002):
                self.v[k] = cur + d * self.speed
                moved = True
            elif cur != tgt:
                self.v[k] = tgt
                moved = True
        return moved


NOANIM = lambda key, v: float(v or 0)  # noqa: E731


# ───────────────────────── rendering ─────────────────────────
def _tbl(**kw) -> Table:
    # una sola colonna vuota tra le celle: a 1366 px ogni carattere conta
    return Table(box=None, expand=True, pad_edge=False, header_style=f"{C['dim']}",
                 show_edge=False, padding=(0, 1), collapse_padding=True, **kw)


def render_pve(d: dict, height: int = 10, hist: dict | None = None, a=NOANIM) -> Group:
    hist = hist or {}
    t = _tbl()
    t.add_column("nodo", no_wrap=True)
    t.add_column("CPU", no_wrap=True)
    t.add_column("", no_wrap=True)
    t.add_column("RAM", no_wrap=True)
    t.add_column("up", justify="right", style=C["dim"], no_wrap=True)
    for n in d["nodes"]:
        name = n.get("node", "?")
        if n.get("status") != "online":
            t.add_row(Text(f"{IC['bad']} {name}", style=f"bold {C['red']}"),
                      Text("OFFLINE", style=f"bold {C['red']}"), "", "", "")
            continue
        cpu = a(("n", name, "cpu"), n.get("cpu", 0) * 100)
        mem = a(("n", name, "mem"), n.get("mem", 0) / n["maxmem"] * 100 if n.get("maxmem") else 0)
        t.add_row(Text(f"{IC['node']} ", style=ACCENT["pve"]) + Text(name, style="bold"),
                  sbar(cpu, 6), spark(hist.get(name, []), 10), sbar(mem, 6, 80, 92),
                  hdur(n.get("uptime", 0)))
    parts: list = [t]

    ceph = d.get("ceph")
    if ceph:
        parts.append(Text())
        if "error" in ceph:
            parts.append(Text(f"Ceph: {ceph['error'][:60]}", style=C["red"]))
        else:
            st = ceph.get("health", {}).get("status", "?")
            col = {"HEALTH_OK": C["green"], "HEALTH_WARN": C["yellow"]}.get(st, C["red"])
            line = Text("Ceph ", style=C["mute"])
            line.append(st.replace("HEALTH_", ""), style=f"bold {col}")
            pg = ceph.get("pgmap", {})
            used, tot = pg.get("bytes_used", 0), pg.get("bytes_total", 0) or 1
            line.append("   raw ", style=C["dim"])
            line.append_text(sbar(used / tot * 100, 8, 75, 85))
            parts.append(line)
            for chk in list(ceph.get("health", {}).get("checks", {}).values())[:1]:
                msg = chk.get("summary", {}).get("message", "?")
                parts.append(Text("  " + msg, style=C["yellow"], overflow="ellipsis", no_wrap=True))

    parts.append(Text())
    st = _tbl(show_header=False)
    st.add_column(no_wrap=True, overflow="ellipsis", ratio=1)
    st.add_column(no_wrap=True)
    st.add_column(justify="right", style=C["dim"], no_wrap=True)
    used_rows = sum(1 + len(p.rows) if isinstance(p, Table) else 1 for p in parts)
    room = max(1, height - used_rows)
    stor = sorted(d["storage"], key=lambda s: -(s.get("disk", 0) / s["maxdisk"]))
    shown = stor if len(stor) <= room else stor[:room - 1]
    for s in shown:
        p = a(("s", s["label"]), s.get("disk", 0) / s["maxdisk"] * 100)
        st.add_row(Text(s["label"], style=C["mute"]), sbar(p, 10, 80, 90),
                   f"{hbytes(s.get('disk', 0))}/{hbytes(s['maxdisk'])}")
    if len(shown) < len(stor):
        st.add_row(Text(f"+{len(stor) - len(shown)} altri", style=C["dim"]), "", "")
    parts.append(st)
    return Group(*parts)


def render_guests(guests: list[dict], n: int = 16, a=NOANIM) -> Table:
    t = _tbl()
    t.add_column("nome", no_wrap=True, overflow="ellipsis", ratio=1)
    t.add_column("nodo", style=C["dim"], no_wrap=True)
    t.add_column("CPU", no_wrap=True)
    t.add_column("RAM", justify="right", no_wrap=True)
    t.add_column("disco", justify="right", no_wrap=True)
    t.add_column("rete", justify="right", no_wrap=True)
    for g in sorted(guests, key=lambda g: g.get("cpu", 0), reverse=True)[:n]:
        vid = g.get("vmid")
        qemu = g.get("type") == "qemu"
        name = Text(f"{IC['vm'] if qemu else IC['ct']} ", style=ACCENT["guests"] if qemu else C["teal"])
        name.append(g.get("name", "?"), style=C["text"])
        cpu = a(("g", vid, "cpu"), g.get("cpu", 0) * 100)
        mem = a(("g", vid, "mem"), g.get("mem", 0) / g["maxmem"] * 100 if g.get("maxmem") else 0)
        dp = g.get("disk_pct")
        disk = pct(dp, 80, 90) if dp is not None else Text("  —", style=C["dim"])
        rate = g.get("rate", 0)
        net = Text(hbits(rate).strip(), style=mix(C["dim"], C["cyan"], min(1, rate / 20e6) ** .5))
        t.add_row(name, g.get("node", "?"), sbar(cpu, 4), pct(mem, 85, 95), disk, net)
    return t


class WanChart(Widget):
    """Grafico braille (2×4 punti per cella): download sopra la linea, upload sotto."""

    DEFAULT_CSS = "WanChart { height: 1fr; }"
    BITS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))   # [colonna][riga]

    def __init__(self, rx: deque, tx: deque, **kw):
        super().__init__(**kw)
        self.rx, self.tx = rx, tx

    @staticmethod
    def _fit(vals: list, n: int) -> list:
        """Porta lo storico (fino a HISTORY campioni) su n colonne di punti: il grafico copre
        sempre lo stesso intervallo di tempo; ogni colonna tiene il massimo del suo gruppo."""
        cap = max(HISTORY, n)
        step = cap / n
        vals = [None] * (cap - len(vals)) + vals[-cap:]
        out = []
        for i in range(n):
            chunk = [v for v in vals[int(i * step):max(int(i * step) + 1, int((i + 1) * step))]
                     if v is not None]
            out.append(max(chunk) if chunk else None)
        return out

    def _half(self, vals: list, rows: int, vmax: float, color: str, upward: bool) -> list[Text]:
        dots = rows * 4
        out = []
        for r in range(rows):
            # distanza della cella dalla linea centrale, in righe di celle
            dist = (rows - 1 - r) if upward else r
            line = Text(no_wrap=True)
            for c in range(len(vals) // 2):
                bits = 0
                for sub in (0, 1):
                    v = vals[2 * c + sub]
                    if v is None:
                        continue
                    k = v / vmax * dots
                    k = max(1, round(k)) if v > 0 else 0
                    for j in range(4):
                        gi = dist * 4 + ((3 - j) if upward else j)
                        if gi < k:
                            bits |= self.BITS[sub][j]
                shade = mix(mix(C["bg"], color, .35), color, (dist + 1) / rows)
                line.append(chr(0x2800 + bits) if bits else " ", style=shade)
            out.append(line)
        return out

    def render(self) -> Text:
        w, h = self.size.width, self.size.height
        gut = 6
        cw = max(1, w - gut)
        if w < 12 or h < 4:
            return Text("")
        n = cw * 2
        rx, tx = self._fit(list(self.rx), n), self._fit(list(self.tx), n)
        up = max(2, round(h * 0.62))           # più spazio al download
        dn = h - up
        mrx = nice(max([v for v in rx if v] or [1e6]))
        mtx = nice(max([v for v in tx if v] or [1e6]))
        top = self._half(rx, up, mrx, C["green"], upward=True)
        bot = self._half(tx, dn, mtx, C["cyan"], upward=False)
        labels = {0: (hshort(mrx), C["green"]), up // 2: (hshort(mrx / 2), C["dim"]),
                  up - 1: ("↓ 0", C["dim"]), up: ("↑ 0", C["dim"]), h - 1: (hshort(mtx), C["cyan"])}
        lines = []
        for i, body in enumerate(top + bot):
            lab, col = labels.get(i, ("", C["dim"]))
            row = Text(f"{lab:>{gut - 1}} ", style=col, no_wrap=True)
            row.append_text(body)
            lines.append(row)
        return Text("\n").join(lines)


def render_wan_head(d: dict, peak_rx: float, peak_tx: float, minutes: int) -> Group:
    rows = []
    for p in d.get("per_wan", []):
        t = Text(f"{p['name'][:8]:<8}", style=C["mute"])
        if p["rx"] is not None:
            t.append(f" {IC['down']}{hbits(p['rx'])}", style=C["green"])
            t.append(f"  {IC['up']}{hbits(p['tx'])}", style=C["cyan"])
        rows.append(t)
    pk = Text(f"picco {minutes} min", style=C["dim"])
    pk.append(f"  {IC['down']}{hbits(peak_rx).strip()}", style=mix(C["dim"], C["green"], .6))
    pk.append(f"  {IC['up']}{hbits(peak_tx).strip()}", style=mix(C["dim"], C["cyan"], .6))
    rows.append(pk)
    return Group(*rows)


def render_gateways(gws: list[dict]) -> Group:
    rows = []
    for g in gws:
        status = g.get("status_translated") or g.get("status", "?")
        ok = status.lower() in ("online", "none")
        loss = parse_num(str(g.get("loss", "0")))
        col = C["red"] if not ok else C["yellow"] if loss >= 5 else C["green"]
        t = Text(f"{IC['gw']} ", style=col)
        t.append(f"{g.get('name', '?'):<11}", style=C["text"])
        t.append(f"{g.get('delay', '–'):>9}", style=C["mute"])
        t.append(f"  loss {g.get('loss', '–')}", style=C["yellow"] if loss >= 1 else C["dim"])
        rows.append(t)
    return Group(*rows) if rows else Group(Text("nessun gateway", style=C["dim"]))


def render_top(rows: list[dict], n: int = 14) -> Table:
    t = _tbl()
    t.add_column("#", style=C["dim"], width=3)
    t.add_column("host", no_wrap=True, overflow="ellipsis", ratio=2)
    t.add_column("indirizzo", style=C["dim"], ratio=2, no_wrap=True)
    t.add_column(f"{IC['down']} download", justify="right", no_wrap=True)
    t.add_column("", ratio=3, no_wrap=True)
    t.add_column(f"{IC['up']} upload", justify="right", no_wrap=True)
    t.add_column("", ratio=2, no_wrap=True)
    rows = rows[:n]
    vmax = max((max(r["down"], r["up"]) for r in rows), default=0)
    for i, r in enumerate(rows, 1):
        strong = r["down"] + r["up"] >= vmax * .25 if vmax else False
        t.add_row(str(i), Text(r["name"] or "—", style=C["text"] if r["name"] else C["dim"]),
                  r["addr"], Text(hbits(r["down"]), style=C["green"] if strong else mix(C["dim"], C["green"], .6)),
                  hbar(r["down"], vmax, 22, C["green"]),
                  Text(hbits(r["up"]), style=C["cyan"] if strong else mix(C["dim"], C["cyan"], .6)),
                  hbar(r["up"], vmax, 14, C["cyan"]))
    if not rows:
        t.add_row("", Text("nessun traffico rilevato", style=C["dim"]), "", "", "", "", "")
    return t


def _qnap_head(d: dict) -> Text:
    head = Text(f"{IC['nas']} ", style=ACCENT["nas"])
    head.append(d["name"], style=f"bold {C['text']}")
    if "error" in d:
        head.append(f"  {IC['bad']} " + d["error"][:60], style=f"bold {C['red']}")
        return head
    head.append(f"  {d['temp']:.0f}°C", style=grad(d["temp"], 50, 60))
    head.append("   CPU ", style=C["dim"])
    head.append(f"{d['cpu']:.0f}%", style=grad(d["cpu"]))
    head.append("  RAM ", style=C["dim"])
    head.append(f"{d['mem']:.0f}%", style=grad(d["mem"], 80, 92))
    head.append(f" {hbytes(d['mem_total'])}", style=C["dim"])
    return head


def _qnap_disks(d: dict) -> Text:
    disks = Text(no_wrap=True, overflow="ellipsis")
    for dk in d["disks"]:
        good = dk["smart"].upper() in ("GOOD", "NORMAL", "OK")
        disks.append(dk["name"].replace("HDD", "D"), style=C["dim"] if good else f"bold {C['red']}")
        disks.append(f" {dk['temp']:.0f}°", style=grad(dk["temp"], 45, 52))
        if not good:
            disks.append(f" [{dk['smart']}]", style=f"bold {C['red']}")
        disks.append("   ")
    return disks


def _vol_ok(v: dict) -> bool:
    return v["status"].lower() in ("ready", "ok", "good")


def _vol_pct(v: dict) -> float:
    return (v["total"] - v["free"]) / v["total"] * 100 if v["total"] else 0


def render_qnaps(nas: list[dict], height: int = 20, hide: dict | None = None) -> Group:
    """Tutti i NAS nello spazio disponibile. Se i volumi non entrano, mostra prima quelli
    in errore e i più pieni, e riassume gli altri in una riga."""
    hide = hide or {}
    vols = {}
    for d in nas:
        vs = [v for v in d.get("volumes", []) if v["name"] not in hide.get(d["name"], [])]
        vols[d["name"]] = sorted(vs, key=lambda v: (_vol_ok(v), -_vol_pct(v)))
    fixed = sum(1 if "error" in d else 2 for d in nas) + max(0, len(nas) - 1)
    budget = max(0, height - fixed)
    want = {n: len(v) for n, v in vols.items()}
    alloc = {n: 0 for n in want}
    while budget > 0 and any(alloc[n] < want[n] for n in want):
        for n in want:
            if budget and alloc[n] < want[n]:
                alloc[n] += 1
                budget -= 1

    parts = []
    for i, d in enumerate(nas):
        if i:
            parts.append(Text())
        parts.append(_qnap_head(d))
        if "error" in d:
            continue
        vs, n = vols[d["name"]], alloc[d["name"]]
        hidden = vs[n:] if n < len(vs) else []
        if hidden and n:
            vs, hidden = vs[:n - 1], vs[n - 1:]
        else:
            vs = vs[:n]
        vt = _tbl(show_header=False)
        vt.add_column(no_wrap=True, overflow="ellipsis", ratio=1)
        vt.add_column(no_wrap=True)
        vt.add_column(justify="right", style=C["dim"], no_wrap=True)
        for v in vs:
            ok = _vol_ok(v)
            name = Text(("  " if ok else f"{IC['bad']} ") + v["name"],
                        style=C["mute"] if ok else f"bold {C['red']}")
            vt.add_row(name, sbar(_vol_pct(v), 10, 80, 90),
                       f"{hbytes(v['total'] - v['free'])}/{hbytes(v['total'])}")
        if hidden:
            worst = max(_vol_pct(v) for v in hidden)
            vt.add_row(Text(f"  +{len(hidden)} altri", style=C["dim"]),
                       Text(f"max {worst:.0f}%", style=grad(worst, 80, 90)), "")
        if vs or hidden:
            parts.append(vt)
        parts.append(_qnap_disks(d))
    return Group(*parts)


# ───────────────────────── alert ─────────────────────────
def collect_alerts(data: dict, errors: dict[str, str], stale: list[str]) -> list[tuple[int, str]]:
    """(gravità, testo): 2 = critico, 1 = attenzione. Ordinati dal più grave."""
    out: list[tuple[int, str]] = []
    for src, err in errors.items():
        out.append((2, f"{src}: {err.split(':')[0]}"))
    for src in stale:
        out.append((1, f"{src}: dati vecchi"))
    pve = data.get("pve")
    if pve:
        for n in pve["nodes"]:
            if n.get("status") != "online":
                out.append((2, f"{n.get('node')} offline"))
            elif n.get("maxmem") and n.get("mem", 0) / n["maxmem"] >= .92:
                out.append((1, f"{n['node']} RAM {n['mem'] / n['maxmem'] * 100:.0f}%"))
        for s in pve["storage"]:
            p = s.get("disk", 0) / s["maxdisk"] * 100
            if p >= 80:
                out.append((2 if p >= 90 else 1, f"{s['label']} {p:.0f}%"))
        for g in pve["guests"]:
            dp = g.get("disk_pct")
            if dp is not None and dp >= 85:
                out.append((2 if dp >= 92 else 1, f"{g.get('name')} disco {dp:.0f}%"))
        ceph = pve.get("ceph")
        if ceph and "error" not in ceph:
            st = ceph.get("health", {}).get("status", "")
            if st and st != "HEALTH_OK":
                out.append((1 if st == "HEALTH_WARN" else 2, "Ceph " + st.replace("HEALTH_", "")))
    wan = data.get("wan")
    if wan:
        for g in wan.get("gateways", []):
            status = (g.get("status_translated") or g.get("status", "")).lower()
            if status not in ("online", "none"):
                out.append((2, f"{g.get('name')} {status}"))
            elif parse_num(str(g.get("loss", "0"))) >= 5:
                out.append((1, f"{g.get('name')} loss {g.get('loss')}"))
    for d in data.get("qnap") or []:
        if "error" in d:
            out.append((2, f"{d['name']} irraggiungibile"))
            continue
        for v in d["volumes"]:
            p = _vol_pct(v)
            if not _vol_ok(v):
                out.append((2, f"{d['name']}/{v['name']} {v['status']}"))
            elif p >= 85:
                out.append((2 if p >= 92 else 1, f"{d['name']}/{v['name']} {p:.0f}%"))
        for dk in d["disks"]:
            if dk["smart"].upper() not in ("GOOD", "NORMAL", "OK"):
                out.append((2, f"{d['name']} {dk['name']} SMART {dk['smart']}"))
            elif dk["temp"] >= 52:
                out.append((1, f"{d['name']} {dk['name']} {dk['temp']:.0f}°C"))
    return sorted(out, key=lambda a: -a[0])


# ───────────────────────── app ─────────────────────────
class Panel(Static):
    def __init__(self, title: str, accent: str = "", **kw):
        super().__init__(**kw)
        self.border_title = title
        self.add_class("panel")
        if accent:
            self.add_class(accent)


class Tile(Static):
    """Riquadro KPI: etichetta, valore in cifre grandi con unità, riga di dettaglio."""

    def __init__(self, label: str, **kw):
        super().__init__(**kw)
        self.label = label
        self.add_class("tile")

    def show(self, value: str, unit: str, sub: Text | str, color: str, label_extra: Text | None = None):
        lab = Text(self.label.upper(), style=f"bold {C['mute']}")
        if label_extra is not None:
            lab.append("   ")
            lab.append_text(label_extra)
        g = Table.grid(padding=(0, 1))
        g.add_column(no_wrap=True)
        g.add_column(vertical="bottom", no_wrap=True)
        g.add_row(DigitsR(value, style=f"bold {color}"), Text(unit, style=C["mute"]))
        sub = sub if isinstance(sub, Text) else Text(sub, style=C["dim"])
        sub.no_wrap, sub.overflow = True, "ellipsis"
        self.update(Group(lab, g, sub))


class Dashboard(App):
    TITLE = "homelab"
    BINDINGS = [("q", "quit", "esci")]
    CSS = f"""
    Screen {{ background: {C['bg']}; }}
    #kpis {{ height: 6; padding: 0 1; }}
    .tile {{ background: {C['tile']}; padding: 0 2; margin: 0 1 1 0; width: 1fr; height: 5; }}
    #k-alerts {{ width: 2fr; margin-right: 0; }}
    #grid {{
        grid-size: 3 3; grid-columns: 1fr 1fr 1fr; grid-rows: 12 13 1fr;
        grid-gutter: 0 1; padding: 0 1;
    }}
    .panel {{
        border: round {C['border']}; border-title-style: bold; border-title-color: {C['blue']};
        border-subtitle-color: {C['dim']}; padding: 0 1; height: 100%; background: {C['panel']};
    }}
    .panel.pve {{ border-title-color: {C['orange']}; }}
    .panel.net {{ border-title-color: {C['cyan']}; }}
    .panel.nas {{ border-title-color: {C['purple']}; }}
    .panel.stale {{ border: round {C['yellow']}; }}
    .panel.error {{ border: round {C['red']}; }}
    #top {{ column-span: 2; }}
    #wanbox, #qnap, #guests {{ row-span: 2; }}
    #wanbox Static {{ height: auto; }}
    #wan-head {{ margin-bottom: 1; }}
    #gateways {{ margin-top: 1; }}
    """

    def __init__(self, cfg: dict, demo: bool = False):
        super().__init__()
        global IC
        self.cfg, self.demo = cfg, demo
        IC = ICONS.get(cfg.get("ui", {}).get("icons", "plain"), ICONS["plain"])
        self.anim = Anim() if cfg.get("ui", {}).get("animate", True) else None
        self.last_ok: dict[str, float] = {}
        self.last_data: dict[str, object] = {}
        self.errors: dict[str, str] = {}
        self.rx_hist: deque = deque(maxlen=HISTORY)
        self.tx_hist: deque = deque(maxlen=HISTORY)
        self.node_hist: dict[str, deque] = {}

    @property
    def a(self):
        return self.anim or NOANIM

    def compose(self) -> ComposeResult:
        with Horizontal(id="kpis"):
            yield Tile("ora", id="k-clock")
            yield Tile("internet", id="k-wan")
            yield Tile("guest", id="k-guests")
            yield Tile("alert", id="k-alerts")
        with Grid(id="grid"):
            yield Panel(f"{IC['node']} Proxmox VE", "pve", id="pve")
            with Vertical(id="wanbox", classes="panel net"):
                yield Static(id="wan-head")
                yield WanChart(self.rx_hist, self.tx_hist, id="wan-chart")
                yield Static(id="gateways")
            yield Panel(f"{IC['nas']} QNAP", "nas", id="qnap")
            yield Panel(f"{IC['guest']} Guest", "pve", id="guests")
            yield Panel(f"{IC['net']} Top host per banda", "net", id="top")

    def on_mount(self) -> None:
        self.query_one("#wanbox").border_title = f"{IC['net']} Internet · OPNsense"
        if self.demo:
            d = Demo()
            rx, tx = d.wan_history(HISTORY)
            self.rx_hist.extend(rx)
            self.tx_hist.extend(tx)
            for n in ("pve-a", "pve-b", "pve-c"):
                self.node_hist[n] = deque(d.node_history(NODE_HISTORY), maxlen=NODE_HISTORY)
            jobs = [("pve", d.pve, 5, self.show_pve), ("wan", d.wan, 2, self.show_wan),
                    ("top", d.top, 5, self.show_top), ("qnap", d.qnap, 30, self.show_qnap)]
        else:
            jobs = []
            if c := self.cfg.get("pve"):
                jobs.append(("pve", PVE(c).fetch, c.get("interval", 5), self.show_pve))
            if c := self.cfg.get("opnsense"):
                opn = OPNsense(c)
                jobs.append(("wan", opn.fetch_wan, c.get("interval", 2), self.show_wan))
                jobs.append(("top", opn.fetch_top, c.get("top_interval", 6), self.show_top))
            if c := self.cfg.get("qnap"):
                q = QNAPs(c)
                jobs.append(("qnap", q.fetch, q.interval, self.show_qnap))
        self.intervals = {name: iv for name, _, iv, _ in jobs}
        for job in jobs:
            self.run_worker(self.poll(*job), name=job[0])
        self.set_interval(1, self.tick)
        if self.anim:
            self.set_interval(1 / 8, self.frame)
        self.tick()

    async def poll(self, name, fetch, interval, show) -> None:
        while True:
            try:
                show(await fetch())
                if not self.query_one(self.PANEL_OF[name]).content_region.height:
                    self.call_after_refresh(self._redraw)
                self.last_ok[name] = time.monotonic()
                self.errors.pop(LABEL[name], None)
                self.mark(name, None)
            except Exception as e:
                self.errors[LABEL[name]] = f"{type(e).__name__}: {e}"
                self.mark(name, f"{type(e).__name__}: {e}")
            await asyncio.sleep(interval)

    PANEL_OF = {"pve": "#pve", "wan": "#wanbox", "top": "#top", "qnap": "#qnap"}

    def mark(self, name: str, err: str | None) -> None:
        w = self.query_one(self.PANEL_OF[name])
        w.set_class(err is not None, "error")
        w.border_subtitle = err[:70] if err else datetime.now().strftime("%H:%M:%S")

    def frame(self) -> None:
        if self.anim and self.anim.step():
            self._redraw(only_anim=True)

    def tick(self) -> None:
        now = time.monotonic()
        stale = []
        dots = Text()
        for name in ("pve", "wan", "top", "qnap"):
            if name not in self.intervals:
                continue
            age = now - self.last_ok.get(name, -1e9)
            is_stale = age > self.intervals[name] * 3 + 5
            if is_stale and name in self.last_ok:
                stale.append(LABEL[name])
            bad = LABEL[name] in self.errors or is_stale
            dots.append("● ", style=C["red"] if bad else C["green"])
            self.query_one(self.PANEL_OF[name]).set_class(is_stale and name in self.last_ok, "stale")

        t = datetime.now()
        self.query_one("#k-clock", Tile).show(
            t.strftime("%H:%M"), t.strftime(":%S"),
            Text(f"{GIORNI[t.weekday()]} {t.day} {MESI[t.month - 1]}", style=C["mute"]), C["text"])

        alerts = collect_alerts(self.last_data, self.errors, stale)
        crit = sum(1 for s, _ in alerts if s == 2)
        col = C["red"] if crit else C["yellow"] if alerts else C["green"]
        sub = Text()
        for i, (s, msg) in enumerate(alerts[:4]):
            if i:
                sub.append("  ·  ", style=C["dim"])
            sub.append(msg, style=C["red"] if s == 2 else C["yellow"])
        if not alerts:
            sub.append("tutto in ordine", style=C["green"])
        extra = Text("DEMO  ", style=f"bold {C['yellow']}") if self.demo else Text()
        extra.append_text(dots)
        self.query_one("#k-alerts", Tile).show(str(len(alerts)), "attivi" if alerts else "", sub, col, extra)
        self._kpi_numbers()

    def _kpi_numbers(self) -> None:
        wan = self.last_data.get("wan")
        rx = self.a("kpi-rx", wan["rx"]) if wan and wan.get("rx") is not None else None
        val, unit = mbps_digits(rx)
        sub = Text(f"{IC['up']} ", style=C["cyan"])
        sub.append(hbits(wan["tx"]).strip() if wan and wan.get("tx") is not None else "…", style=C["cyan"])
        gws = (wan or {}).get("gateways", [])
        if gws:
            up = sum(1 for g in gws if (g.get("status_translated") or g.get("status", "")).lower()
                     in ("online", "none"))
            sub.append(f"   gateway {up}/{len(gws)}", style=C["dim"])
        self.query_one("#k-wan", Tile).show(val, f"{IC['down']} {unit}", sub, C["green"])

        pve = self.last_data.get("pve")
        if pve:
            gs = pve["guests"]
            vms = sum(1 for g in gs if g.get("type") == "qemu")
            nodes = [n for n in pve["nodes"] if n.get("status") == "online"]
            avg = sum(n.get("cpu", 0) for n in nodes) / len(nodes) * 100 if nodes else 0
            sub = Text(f"{vms} VM · {len(gs) - vms} CT", style=C["mute"])
            if len(nodes) < len(pve["nodes"]):
                sub.append(f"  {len(nodes)}/{len(pve['nodes'])} nodi", style=C["red"])
            sub.append("   CPU ", style=C["dim"])
            sub.append(f"{self.a('kpi-cpu', avg):.0f}%", style=grad(avg))
            self.query_one("#k-guests", Tile).show(str(len(gs)), "attivi", sub, C["orange"])
        else:
            self.query_one("#k-guests", Tile).show("--", "", "in attesa di PVE", C["dim"])

    # ── aggiornamento pannelli
    def _rows(self, sel: str, reserved: int = 1) -> int:
        h = self.query_one(sel).content_region.height
        return max(3, h - reserved) if h else 14

    def _redraw(self, only_anim: bool = False) -> None:
        if "pve" in self.last_data:
            self._render_pve(self.last_data["pve"])
        if only_anim:
            self._kpi_numbers()
            return
        if "top" in self.last_data:
            self.show_top(self.last_data["top"])
        if "qnap" in self.last_data:
            self.show_qnap(self.last_data["qnap"])

    def on_resize(self) -> None:
        self.call_after_refresh(self._redraw)

    def _render_pve(self, d: dict) -> None:
        hist = {k: list(v) for k, v in self.node_hist.items()}
        self.query_one("#pve", Static).update(render_pve(d, self._rows("#pve", 0), hist, self.a))
        g = self.query_one("#guests", Static)
        g.border_title = f"{IC['guest']} Guest · {len(d['guests'])} in esecuzione"
        g.update(render_guests(d["guests"], self._rows("#guests"), self.a))

    def show_pve(self, d: dict) -> None:
        self.last_data["pve"] = d
        for n in d["nodes"]:
            if n.get("status") == "online":
                self.node_hist.setdefault(n["node"], deque(maxlen=NODE_HISTORY)).append(
                    n.get("cpu", 0) * 100)
        self._render_pve(d)
        self._kpi_numbers()

    def show_wan(self, d: dict) -> None:
        self.last_data["wan"] = d
        if d["rx"] is not None:
            self.rx_hist.append(d["rx"])
            self.tx_hist.append(d["tx"])
        minutes = round(HISTORY * self.intervals.get("wan", 2) / 60)
        self.query_one("#wanbox").border_subtitle = f"ultimi {minutes} min"
        self.query_one("#wan-head", Static).update(render_wan_head(
            d, max(self.rx_hist, default=0), max(self.tx_hist, default=0), minutes))
        self.query_one("#wan-chart", WanChart).refresh()
        self.query_one("#gateways", Static).update(render_gateways(d["gateways"]))
        self._kpi_numbers()

    def show_top(self, rows: list[dict]) -> None:
        self.last_data["top"] = rows
        self.query_one("#top", Static).update(render_top(rows, self._rows("#top")))

    def show_qnap(self, nas: list[dict]) -> None:
        self.last_data["qnap"] = nas
        hide = {q.get("name") or q["host"]: q.get("hide_volumes", [])
                for q in (self.cfg.get("qnap") if isinstance(self.cfg.get("qnap"), list)
                          else [self.cfg["qnap"]] if self.cfg.get("qnap") else [])}
        self.query_one("#qnap", Static).update(
            render_qnaps(nas, self._rows("#qnap", 0), hide))


GIORNI = ("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica")
MESI = ("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto",
        "settembre", "ottobre", "novembre", "dicembre")
LABEL = {"pve": "PVE", "wan": "OPNsense", "top": "top host", "qnap": "QNAP"}


def main() -> None:
    args = sys.argv[1:]
    demo = "--demo" in args
    args = [a for a in args if a != "--demo"]
    path = Path(args[0]) if args else Path.home() / ".config/homelab-dash/config.toml"
    cfg = {} if demo else tomllib.loads(path.read_text())
    if demo and "--nerd" in sys.argv:
        cfg = {"ui": {"icons": "nerd"}}
    Dashboard(cfg, demo=demo).run()


if __name__ == "__main__":
    main()
