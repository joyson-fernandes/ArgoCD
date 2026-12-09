#!/usr/bin/env python3
"""External collectors exporter: TrueNAS, UDM Pro (SNMP) and ZTE 5G router.

Replaces the old truenas/udmpro/zte collector scripts that wrote node_exporter textfiles on the
automation host. Serves Prometheus metrics on :9100/metrics, collecting live (cached for a few
seconds) so every scrape reflects the devices. Standard library only.
"""
import base64
import hashlib
import http.cookiejar
import ipaddress
import json
import os
import random
import socket
import ssl
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TIMEOUT = float(os.environ.get("COLLECT_TIMEOUT", "12"))
CACHE_SECONDS = float(os.environ.get("CACHE_SECONDS", "15"))

TRUENAS_URL = os.environ.get("TRUENAS_URL", "").rstrip("/")
TRUENAS_USER = os.environ.get("TRUENAS_USER", "")
TRUENAS_PASSWORD = os.environ.get("TRUENAS_PASSWORD", "")
TRUENAS_API_KEY = os.environ.get("TRUENAS_API_KEY", "")
UDM_HOST = os.environ.get("UDM_HOST", "")
UDM_COMMUNITY = os.environ.get("UDM_COMMUNITY", "public")
ZTE_URL = os.environ.get("ZTE_URL", "").rstrip("/")
ZTE_USER = os.environ.get("ZTE_USER", "user")
ZTE_PASSWORD = os.environ.get("ZTE_PASSWORD", "")

_INSECURE = ssl.create_default_context()
_INSECURE.check_hostname = False
_INSECURE.verify_mode = ssl.CERT_NONE  # TrueNAS uses a self-signed certificate on the LAN.


# ---------------------------------------------------------------- metric output

class Metrics:
    def __init__(self):
        self.series = {}  # name -> (type, help, [(labels, value)])

    def add(self, name, value, mtype="gauge", help_="", **labels):
        s = self.series.setdefault(name, (mtype, help_, []))
        s[2].append((labels, float(value)))

    def render(self):
        out = []
        for name, (mtype, help_, samples) in self.series.items():
            if help_:
                out.append("# HELP %s %s" % (name, help_))
            out.append("# TYPE %s %s" % (name, mtype))
            for labels, value in samples:
                if labels:
                    ls = ",".join('%s="%s"' % (k, str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " "))
                                  for k, v in sorted(labels.items()))
                    out.append("%s{%s} %s" % (name, ls, repr(value)))
                else:
                    out.append("%s %s" % (name, repr(value)))
        return "\n".join(out) + "\n"


# ---------------------------------------------------------------- TrueNAS (REST v2.0)

def _tn_request(path, body=None):
    headers = {"Content-Type": "application/json"}
    if TRUENAS_API_KEY:
        headers["Authorization"] = "Bearer " + TRUENAS_API_KEY
    else:
        tok = base64.b64encode(("%s:%s" % (TRUENAS_USER, TRUENAS_PASSWORD)).encode()).decode()
        headers["Authorization"] = "Basic " + tok
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(TRUENAS_URL + "/api/v2.0" + path, data=data, headers=headers,
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=_INSECURE) as r:
        return json.load(r)


def _flatten_datasets(nodes, depth=0, max_depth=1):
    for d in nodes:
        if depth <= max_depth:
            yield d
        yield from _flatten_datasets(d.get("children") or [], depth + 1, max_depth)


def _last_row(graph):
    for row in reversed(graph.get("data") or []):
        if all(v is not None for v in row):
            return dict(zip(graph["legend"], row))
    return {}


def collect_truenas(m):
    if not TRUENAS_URL:
        return
    info = _tn_request("/system/info")
    m.add("truenas_physical_memory_bytes", info["physmem"], help_="Installed physical memory")

    for p in _tn_request("/pool"):
        online = 1 if p.get("status") in ("ONLINE", "DEGRADED") else 0
        m.add("truenas_pool_online", online, help_="1 if the pool is imported and online", pool=p["name"])
        m.add("truenas_pool_healthy", 1 if p.get("healthy") else 0, help_="1 if the pool reports healthy", pool=p["name"])

    seen = set()  # the API can list a dataset both at top level and as a child; Prometheus drops the duplicate series
    for d in _flatten_datasets(_tn_request("/pool/dataset")):
        if d["name"] in seen:
            continue
        seen.add(d["name"])
        try:
            used = d["used"]["parsed"]
            avail = d["available"]["parsed"]
        except (KeyError, TypeError):
            continue
        if used + avail > 0:
            m.add("truenas_dataset_used_percent", used * 100.0 / (used + avail),
                  help_="Dataset used space as a percentage", dataset=d["name"])

    for disk, temp in (_tn_request("/disk/temperatures", {"name": []}) or {}).items():
        if temp is not None:
            m.add("truenas_disk_temperature_celsius", temp, help_="Disk temperature", disk=disk)

    for s in _tn_request("/service"):
        m.add("truenas_service_running", 1 if s.get("state") == "RUNNING" else 0,
              help_="1 if the service is running", service=s["service"])

    counts = {lvl: 0 for lvl in ("INFO", "NOTICE", "WARNING", "ERROR", "CRITICAL", "ALERT", "EMERGENCY")}
    for a in _tn_request("/alert/list"):
        counts[a.get("level", "INFO")] = counts.get(a.get("level", "INFO"), 0) + 1
    for lvl, n in counts.items():
        m.add("truenas_alerts", n, help_="Active alerts by level", level=lvl)

    now = int(time.time())
    graphs = [{"name": "cpu"}, {"name": "load"}, {"name": "arcsize"}, {"name": "cputemp"}, {"name": "memory"}]
    ifaces = [g.get("identifiers") or [] for g in _tn_request("/reporting/graphs") if g["name"] == "interface"]
    for ident in (ifaces[0] if ifaces else []):
        graphs.append({"name": "interface", "identifier": ident})
    res = _tn_request("/reporting/get_data", {"graphs": graphs, "query": {"start": now - 180, "end": now, "aggregate": True}})
    for g in res:
        last = _last_row(g)
        name = g["name"]
        if name == "cpu" and "cpu" in last:
            m.add("truenas_cpu_usage_percent", last["cpu"], help_="Total CPU usage")
        elif name == "load":
            for key, period in (("shortterm", "1m"), ("midterm", "5m"), ("longterm", "15m")):
                if key in last:
                    m.add("truenas_load_average", last[key], help_="Load average", period=period)
        elif name == "arcsize" and "size" in last:
            m.add("truenas_arc_size_bytes", last["size"], help_="ZFS ARC size")
        elif name == "cputemp":
            for key, val in last.items():
                if key.startswith("cpu") and key != "cpu":
                    m.add("truenas_cpu_temperature_celsius", val, help_="CPU core temperature", core=key[3:])
        elif name == "memory" and "available" in last:
            m.add("truenas_memory_available_bytes", last["available"], help_="Available memory in bytes")
            m.add("truenas_memory_available_percent", last["available"] * 100.0 / info["physmem"],
                  help_="Available memory as a percentage of physical memory")
        elif name == "interface":
            ident = (g.get("identifier") or "").strip()
            for key, direction in (("received", "rx"), ("sent", "tx")):
                if key in last:
                    m.add("truenas_network_kbps", last[key], help_="Network throughput in kilobits per second",
                          interface=ident, direction=direction)


# ---------------------------------------------------------------- UDM Pro (SNMP v2c)

def _tlv(tag, body):
    n = len(body)
    if n < 128:
        ln = bytes([n])
    elif n < 256:
        ln = bytes([0x81, n])
    else:
        ln = bytes([0x82, n >> 8, n & 0xFF])
    return bytes([tag]) + ln + body


def _int(n):
    b = n.to_bytes(max(1, (n.bit_length() + 8) // 8), "big", signed=True)
    return _tlv(0x02, b)


def _enc_oid(s):
    p = [int(x) for x in s.strip(".").split(".")]
    b = bytes([40 * p[0] + p[1]])
    for n in p[2:]:
        chunk = [n & 0x7F]
        n >>= 7
        while n:
            chunk.append(0x80 | (n & 0x7F))
            n >>= 7
        b += bytes(reversed(chunk))
    return _tlv(0x06, b)


def _dec(buf, i=0):
    tag = buf[i]
    ln = buf[i + 1]
    j = i + 2
    if ln & 0x80:
        k = ln & 0x7F
        ln = int.from_bytes(buf[j:j + k], "big")
        j += k
    return tag, buf[j:j + ln], j + ln


def _dec_oid(b):
    parts = [b[0] // 40, b[0] % 40]
    n = 0
    for c in b[1:]:
        n = (n << 7) | (c & 0x7F)
        if not c & 0x80:
            parts.append(n)
            n = 0
    return ".".join(str(x) for x in parts)


def _dec_value(tag, b):
    if tag in (0x02,):
        return int.from_bytes(b, "big", signed=True)
    if tag in (0x41, 0x42, 0x43, 0x46):  # Counter32, Gauge32, TimeTicks, Counter64
        return int.from_bytes(b, "big")
    if tag == 0x04:
        return b.decode("utf-8", "replace")
    if tag in (0x80, 0x81, 0x82):
        return None  # noSuchObject / noSuchInstance / endOfMibView
    return b


def _snmp(host, pdu_tag, oids, community, bulk=False):
    rid = random.randint(1, 2 ** 30)
    vbs = b"".join(_tlv(0x30, _enc_oid(o) + _tlv(0x05, b"")) for o in oids)
    if bulk:
        head = _int(rid) + _int(0) + _int(25)  # non-repeaters 0, max-repetitions 25
    else:
        head = _int(rid) + _int(0) + _int(0)
    pdu = _tlv(pdu_tag, head + _tlv(0x30, vbs))
    msg = _tlv(0x30, _int(1) + _tlv(0x04, community.encode()) + pdu)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(TIMEOUT / 3)
    try:
        for _ in range(3):
            s.sendto(msg, (host, 161))
            try:
                resp = s.recv(65535)
                break
            except socket.timeout:
                continue
        else:
            raise TimeoutError("SNMP timeout from %s" % host)
    finally:
        s.close()
    _, body, _ = _dec(resp)
    _, _, i = _dec(body)            # version
    _, _, i = _dec(body, i)         # community
    _, pdu_body, _ = _dec(body, i)  # response PDU
    _, _, j = _dec(pdu_body)        # request id
    _, err, j = _dec(pdu_body, j)   # error status
    _, _, j = _dec(pdu_body, j)     # error index
    if int.from_bytes(err, "big"):
        raise RuntimeError("SNMP error status %d" % int.from_bytes(err, "big"))
    _, vbl, _ = _dec(pdu_body, j)
    out, k = [], 0
    while k < len(vbl):
        _, vb, k = _dec(vbl, k)
        _, ob, x = _dec(vb)
        tag, val, _ = _dec(vb, x)
        out.append((_dec_oid(ob), _dec_value(tag, val)))
    return out


def snmp_get(host, oids, community):
    return {o: v for o, v in _snmp(host, 0xA0, oids, community)}


def snmp_walk(host, base, community):
    results, cur = [], base
    while True:
        rows = _snmp(host, 0xA5, [cur], community, bulk=True)
        advanced = False
        for oid, val in rows:
            if val is None or not (oid + ".").startswith(base + "."):
                return results
            results.append((oid, val))
            cur = oid
            advanced = True
        if not advanced:
            return results


def collect_udm(m):
    if not UDM_HOST:
        return
    c = UDM_COMMUNITY
    sys_ = snmp_get(UDM_HOST, ["1.3.6.1.2.1.1.3.0"], c)
    m.add("udmpro_uptime_seconds", (sys_.get("1.3.6.1.2.1.1.3.0") or 0) / 100.0, help_="UDM uptime")

    cpu = [v for _, v in snmp_walk(UDM_HOST, "1.3.6.1.2.1.25.3.3.1.2", c) if isinstance(v, int)]
    if cpu:
        m.add("udmpro_cpu_usage_percent", sum(cpu) / len(cpu), help_="CPU usage", mode="total")
    else:
        idle = snmp_get(UDM_HOST, ["1.3.6.1.4.1.2021.11.11.0"], c).get("1.3.6.1.4.1.2021.11.11.0")
        if isinstance(idle, int):
            m.add("udmpro_cpu_usage_percent", 100 - idle, help_="CPU usage", mode="total")

    mem = snmp_get(UDM_HOST, ["1.3.6.1.4.1.2021.4.5.0", "1.3.6.1.4.1.2021.4.6.0",
                              "1.3.6.1.4.1.2021.4.14.0", "1.3.6.1.4.1.2021.4.15.0"], c)
    total, avail = mem.get("1.3.6.1.4.1.2021.4.5.0"), mem.get("1.3.6.1.4.1.2021.4.6.0")
    if total and avail is not None:
        cache = (mem.get("1.3.6.1.4.1.2021.4.14.0") or 0) + (mem.get("1.3.6.1.4.1.2021.4.15.0") or 0)
        m.add("udmpro_memory_used_percent", max(0, total - avail - cache) * 100.0 / total, help_="Memory used")

    names = {o.rsplit(".", 1)[1]: v for o, v in snmp_walk(UDM_HOST, "1.3.6.1.2.1.31.1.1.1.1", c)}  # ifName
    if not names:
        names = {o.rsplit(".", 1)[1]: v for o, v in snmp_walk(UDM_HOST, "1.3.6.1.2.1.2.2.1.2", c)}  # ifDescr
    for base, metric in (("1.3.6.1.2.1.31.1.1.1.6", "udmpro_interface_in_bytes_total"),
                         ("1.3.6.1.2.1.31.1.1.1.10", "udmpro_interface_out_bytes_total")):
        for o, v in snmp_walk(UDM_HOST, base, c):
            name = names.get(o.rsplit(".", 1)[1])
            if name and isinstance(v, int):
                m.add(metric, v, "counter", "Interface octets", interface=name)


# ---------------------------------------------------------------- ZTE 5G router

_GEN = {"ENDC": 5, "NSA": 5, "SA": 5, "NR": 5, "NR5G": 5, "LTE": 4, "LTE-A": 4, "FDD": 4, "TDD": 4, "4G": 4,
        "WCDMA": 3, "HSPA": 3, "HSPA+": 3, "DC-HSPA+": 3, "UMTS": 3, "3G": 3, "EDGE": 2, "GPRS": 2, "GSM": 2}


def collect_zte(m):
    if not ZTE_URL:
        return
    cmds = "network_type,signalbar,ppp_status,network_provider,modem_main_state"
    url = "%s/goform/goform_get_cmd_process?isTest=false&multi_data=1&cmd=%s" % (ZTE_URL, urllib.parse.quote(cmds, safe=""))
    try:
        req = urllib.request.Request(url, headers={"Referer": ZTE_URL + "/index.html"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            d = json.load(r)
    except Exception:
        m.add("zte_router_up", 0, help_="1 if the router API answered")
        raise
    m.add("zte_router_up", 1, help_="1 if the router API answered")
    try:
        m.add("zte_signal_bars", int(d.get("signalbar") or 0), help_="Signal strength, 0-5 bars")
    except ValueError:
        pass
    m.add("zte_connected", 1 if d.get("ppp_status") == "ppp_connected" else 0, help_="1 if the data connection is up")
    m.add("zte_network_generation", _GEN.get((d.get("network_type") or "").upper(), 0),
          help_="Mobile network generation (2-5), 0 if unknown")
    m.add("zte_network_info", 1, help_="Network type and provider code", network_type=d.get("network_type", ""),
          provider=d.get("network_provider", ""))
    try:
        _zte_radio(m)
    except Exception as e:  # radio detail is optional; never fail the basic ZTE metrics
        print("zte radio: %s" % e, flush=True)


_ZTE_RADIO_CMDS = ("lte_rsrp,lte_snr,lte_rsrq,lte_rssi,lte_pci,cell_id,wan_active_band,wan_active_channel,"
                   "Z5g_rsrp,Z5g_SINR,Z5g_rsrq,nr5g_pci,nr5g_cell_id,nr5g_action_band,nr5g_action_channel")
_zte = {"opener": None, "next_login": 0.0}


def _zte_get(query):
    req = urllib.request.Request("%s/goform/goform_get_cmd_process?isTest=false&%s" % (ZTE_URL, query),
                                 headers={"Referer": ZTE_URL + "/index.html"})
    with _zte["opener"].open(req, timeout=TIMEOUT) as r:
        return json.load(r)


def _zte_login():
    """Challenge-response login. Rate limited so a wrong password can never lock the router."""
    if time.time() < _zte["next_login"]:
        return False
    _zte["next_login"] = time.time() + 900
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    _zte["opener"] = op
    ld = _zte_get("cmd=LD").get("LD", "")
    pw = hashlib.sha256((hashlib.sha256(ZTE_PASSWORD.encode()).hexdigest().upper() + ld).encode()).hexdigest().upper()
    data = urllib.parse.urlencode({"isTest": "false", "goformId": "LOGIN", "user": ZTE_USER, "password": pw}).encode()
    req = urllib.request.Request(ZTE_URL + "/goform/goform_set_cmd_process", data=data,
                                 headers={"Referer": ZTE_URL + "/index.html"})
    with op.open(req, timeout=TIMEOUT) as r:
        ok = json.load(r).get("result") == "0"
    if ok:
        _zte["next_login"] = 0.0
    return ok


def _zte_radio(m):
    if not ZTE_PASSWORD:
        return
    if _zte["opener"] is None and not _zte_login():
        m.add("zte_login_ok", 0, help_="1 if the router admin login works")
        return
    q = "multi_data=1&cmd=" + urllib.parse.quote(_ZTE_RADIO_CMDS, safe="")
    d = _zte_get(q)
    if not d.get("lte_rsrp") and not d.get("Z5g_rsrp"):  # empty = session expired or not logged in
        if not _zte_login():
            m.add("zte_login_ok", 0, help_="1 if the router admin login works")
            return
        d = _zte_get(q)
    m.add("zte_login_ok", 1, help_="1 if the router admin login works")

    def num(k):
        try:
            return float(d.get(k))
        except (TypeError, ValueError):
            return None
    for rat, rsrp, sinr, rsrq, pci, cell, band, chan in (
            ("lte", "lte_rsrp", "lte_snr", "lte_rsrq", "lte_pci", "cell_id", "wan_active_band", "wan_active_channel"),
            ("nr", "Z5g_rsrp", "Z5g_SINR", "Z5g_rsrq", "nr5g_pci", "nr5g_cell_id", "nr5g_action_band", "nr5g_action_channel")):
        for metric, key, help_ in (("zte_rsrp_dbm", rsrp, "Reference signal received power"),
                                   ("zte_sinr_db", sinr, "Signal to interference plus noise ratio"),
                                   ("zte_rsrq_db", rsrq, "Reference signal received quality")):
            v = num(key)
            if v is not None:
                m.add(metric, v, help_=help_, rat=rat)
        if d.get(pci) or d.get(cell):
            m.add("zte_cell_info", 1, help_="Serving cell identity", rat=rat, pci=d.get(pci, ""),
                  cell_id=d.get(cell, ""), band=d.get(band, ""), channel=d.get(chan, ""))


# ---------------------------------------------------------------- hourly speed test

SPEEDTEST_INTERVAL = float(os.environ.get("SPEEDTEST_INTERVAL", "3600"))  # 0 disables
SPEEDTEST_SECONDS = float(os.environ.get("SPEEDTEST_SECONDS", "8"))
_ST_BASE = "https://speed.cloudflare.com"
_ST_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; speedcheck)"}
_speed = {"ok": None, "down": 0.0, "up": 0.0, "latency": 0.0, "ts": 0.0, "dur": 0.0}


def _st_open(path, data=None):
    req = urllib.request.Request(_ST_BASE + path, data=data, headers=_ST_HEADERS)
    return urllib.request.urlopen(req, timeout=20)


def _st_retry(fn, tries=3):
    for i in range(tries):
        try:
            return fn()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2)


def _speedtest_once():
    t0 = time.time()
    lat = []
    for _ in range(3):
        s = time.time()
        _st_retry(lambda: _st_open("/__down?bytes=0").read())
        lat.append((time.time() - s) * 1000)
    # download: stream until the time budget is used, measure bytes over elapsed time
    got, start = 0, time.time()
    while time.time() - start < SPEEDTEST_SECONDS:
        with _st_retry(lambda: _st_open("/__down?bytes=25000000")) as r:
            while time.time() - start < SPEEDTEST_SECONDS:
                chunk = r.read(65536)
                if not chunk:
                    break
                got += len(chunk)
    down = got * 8 / max(time.time() - start, 0.001) / 1e6
    # upload: repeated 1 MB posts for the same budget
    sent, start, blob = 0, time.time(), b"0" * 1000000
    while time.time() - start < SPEEDTEST_SECONDS:
        _st_retry(lambda: _st_open("/__up", blob).read())
        sent += len(blob)
    up = sent * 8 / max(time.time() - start, 0.001) / 1e6
    return {"ok": 1, "down": down, "up": up, "latency": sorted(lat)[1], "ts": time.time(), "dur": time.time() - t0}


def _speedtest_loop():
    time.sleep(30)  # let the first scrapes happen before loading the line
    while True:
        try:
            _speed.update(_speedtest_once())
        except Exception as e:
            _speed.update({"ok": 0, "ts": time.time()})
            print("speedtest: %s" % e, flush=True)
        time.sleep(SPEEDTEST_INTERVAL)


def collect_speedtest(m):
    if _speed["ok"] is None:
        return
    m.add("speedtest_ok", _speed["ok"], help_="1 if the last speed test completed")
    if _speed["ok"]:
        m.add("speedtest_download_mbps", _speed["down"], help_="Download throughput of the last test, Mbit/s")
        m.add("speedtest_upload_mbps", _speed["up"], help_="Upload throughput of the last test, Mbit/s")
        m.add("speedtest_latency_ms", _speed["latency"], help_="Median HTTP latency of the last test, ms")
    m.add("speedtest_last_run_timestamp_seconds", _speed["ts"], help_="Unix time of the last test")


# ---------------------------------------------------------------- Cloudflare DDNS (follows the active WAN)

CF_API_TOKEN = os.environ.get("CF_API_TOKEN", "")
DDNS_RECORDS = [r.strip().lower() for r in os.environ.get("DDNS_RECORDS", "").split(",") if r.strip()]
DDNS_INTERVAL = float(os.environ.get("DDNS_INTERVAL", "30"))  # 0 disables
DDNS_TTL = int(os.environ.get("DDNS_TTL", "60"))  # seconds; Cloudflare minimum for DNS-only records is 60
_CF = "https://api.cloudflare.com/client/v4"
_ddns = {"ip": "", "ip_ok": None, "pending": {}, "rec": {}}  # rec[name] = {ok, match, ts}
_zone_ids = {}


def _cf(method, path, body=None):
    req = urllib.request.Request(
        _CF + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + CF_API_TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        out = json.load(r)
    if not out.get("success"):
        raise RuntimeError("cloudflare: %s" % out.get("errors"))
    return out["result"]


def _public_ip():
    """Public IPv4 the cluster currently egresses from (changes with the active WAN)."""
    for url, parse in (("https://1.1.1.1/cdn-cgi/trace", lambda t: dict(l.split("=", 1) for l in t.split() if "=" in l).get("ip", "")),
                       ("https://api.ipify.org", lambda t: t.strip())):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; ddns)"}), timeout=10) as r:
                ip = ipaddress.ip_address(parse(r.read().decode()))
            if ip.version == 4 and ip.is_global:
                return str(ip)
        except Exception:
            continue
    return ""


def _ddns_once():
    ip = _public_ip()
    if not ip:
        _ddns["ip_ok"] = 0
        return
    _ddns["ip_ok"], _ddns["ip"] = 1, ip
    for name in DDNS_RECORDS:
        st = _ddns["rec"].setdefault(name, {"ok": 0, "match": 0, "ts": 0.0})
        try:
            zone = ".".join(name.split(".")[-2:])
            if zone not in _zone_ids:
                zs = _cf("GET", "/zones?name=" + zone)
                if not zs:
                    raise RuntimeError("zone %s not found" % zone)
                _zone_ids[zone] = zs[0]["id"]
            recs = _cf("GET", "/zones/%s/dns_records?type=A&name=%s" % (_zone_ids[zone], name))
            if not recs:
                raise RuntimeError("no A record %s (create it first; this never creates records)" % name)
            rec = recs[0]
            st["match"] = int(rec["content"] == ip)
            if rec["content"] == ip and rec.get("ttl") != DDNS_TTL:
                _cf("PATCH", "/zones/%s/dns_records/%s" % (_zone_ids[zone], rec["id"]), {"ttl": DDNS_TTL})
                print("ddns: %s ttl %s -> %s" % (name, rec.get("ttl"), DDNS_TTL), flush=True)
            if rec["content"] != ip:
                # require the same new IP on two consecutive checks so one odd lookup cannot repoint the record
                last, n = _ddns["pending"].get(name, ("", 0))
                n = n + 1 if last == ip else 1
                _ddns["pending"][name] = (ip, n)
                if n >= 2:
                    _cf("PATCH", "/zones/%s/dns_records/%s" % (_zone_ids[zone], rec["id"]), {"content": ip, "ttl": DDNS_TTL})
                    print("ddns: %s %s -> %s" % (name, rec["content"], ip), flush=True)
                    st["match"], st["ts"] = 1, time.time()
            else:
                _ddns["pending"].pop(name, None)
            st["ok"] = 1
        except Exception as e:
            st["ok"] = 0
            print("ddns %s: %s" % (name, e), flush=True)


def _ddns_loop():
    time.sleep(45)
    while True:
        try:
            _ddns_once()
        except Exception as e:
            print("ddns: %s" % e, flush=True)
        time.sleep(DDNS_INTERVAL)


def collect_ddns(m):
    if _ddns["ip_ok"] is None:
        return
    m.add("ddns_public_ip_lookup_ok", _ddns["ip_ok"], help_="1 if the last public-IP lookup returned a public IPv4")
    if _ddns["ip"]:
        m.add("ddns_public_ip_info", 1, help_="Current public IPv4 of the active WAN", ip=_ddns["ip"])
    for name, st in _ddns["rec"].items():
        m.add("ddns_record_ok", st["ok"], help_="1 if the last Cloudflare check for the record worked", record=name)
        m.add("ddns_record_matches_ip", st["match"], help_="1 if the DNS record equals the current public IP", record=name)
        if st["ts"]:
            m.add("ddns_record_updated_timestamp_seconds", st["ts"], help_="Unix time of the last record update", record=name)


# ---------------------------------------------------------------- scrape handling

COLLECTORS = (("truenas", collect_truenas), ("udmpro", collect_udm), ("zte", collect_zte), ("speedtest", collect_speedtest), ("ddns", collect_ddns))
_lock = threading.Lock()
_cache = {"t": 0.0, "body": ""}


def collect_all():
    m = Metrics()
    for name, fn in COLLECTORS:
        t0 = time.time()
        part = Metrics()
        ok = 1
        try:
            fn(part)
        except Exception as e:  # keep the other collectors alive; surface the failure as a metric
            ok = 0
            print("collector %s failed: %s: %s" % (name, type(e).__name__, e), flush=True)
        for k, v in part.series.items():
            if ok or k == "zte_router_up":
                m.series[k] = v
        m.add("external_collector_up", ok, help_="1 if the last collection from the device succeeded", collector=name)
        m.add("external_collector_duration_seconds", time.time() - t0, help_="Time spent collecting", collector=name)
    return m.render()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/healthz"):
            body, code = b"ok\n", 200
        elif self.path.startswith("/metrics"):
            with _lock:
                if time.time() - _cache["t"] > CACHE_SECONDS:
                    _cache["body"], _cache["t"] = collect_all(), time.time()
                body, code = _cache["body"].encode(), 200
        else:
            body, code = b"not found\n", 404
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "9100"))
    print("external-collectors listening on :%d" % port, flush=True)
    if SPEEDTEST_INTERVAL > 0:
        threading.Thread(target=_speedtest_loop, daemon=True).start()
    if CF_API_TOKEN and DDNS_RECORDS and DDNS_INTERVAL > 0:
        threading.Thread(target=_ddns_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
