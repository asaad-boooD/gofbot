#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
As3ad Platform - Router SMS Sender
SMS sending platform via TR1905 / LuCI routers
"""

import os
import json
import time
import random
import threading
import queue
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from flask import Flask, request, render_template_string, session, redirect, url_for, Response, jsonify

try:
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except ImportError:
    pass

app = Flask(__name__)
app.secret_key = "As3ad_Enterprise_Secret_2024"

# ====================== System Files ======================
SETTINGS_FILE = "settings.json"
TARGETS_FILE = "targets.txt"
TEXTS_FILE = "texts.txt"
IPS_FILE = "ips.txt"
CHECKED_FILE = "sms_checked.txt"
SUCCESS_FILE = "sms_success.txt"
CONFIRMED_FILE = "confirmed_routers.txt"
JOB_STATUS_FILE = "job_status.json"

# ====================== Default Settings ======================
DEFAULT_SMS_USER = "smsuser"
DEFAULT_SMS_PASS = "123456"
DEFAULT_ROUTER_USER = "admin"
DEFAULT_ROUTER_PASS = "admin"

# Ready texts - English only
READY_TEXTS = [
    "Hello, how are you?",
    "Good morning, I wish you a happy day",
    "Good evening, how are things with you?",
    "Hi, we miss you",
    "Hello, how is your health?",
    "Peace be upon you",
    "I am fine thank God, and you?",
    "Hopefully you are well",
    "God give you health",
    "Thanks, how is the family?",
    "Is everything fine?",
    "Where have you been for so long",
    "Welcome",
    "God protect you",
    "God bless you",
    "How is work?",
    "Hopefully coming days will be better",
    "Do not worry",
    "Any service?",
    "At your service",
    "God make it easy for you",
    "Good health",
    "Welcome",
    "You light up the world",
    "How is study?",
    "God give you strength",
    "Stay well",
    "Greetings to you",
    "Good evening",
    "Good morning",
    "What is new with you?",
    "Happy new year",
    "Nice to meet you",
    "Goodbye",
    "See you soon",
    "Good morning, how are you?",
    "Hi, hope you are doing well",
    "Hello, just checking in",
    "Hey, long time no see",
    "Thanks, appreciate it",
    "Alright, take care",
    "Have a nice day",
    "See you soon",
    "Best regards",
    "Take care of yourself",
]

# Current job state (in memory + file)
job_lock = threading.Lock()
current_job = {
    "running": False,
    "stop_requested": False,
    "total": 0,
    "done": 0,
    "success": 0,
    "failed": 0,
    "current_target": "",
    "started_at": None,
    "messages_per_ip": 1,
    "workers": 4,
    "delay_min": 8,
    "delay_max": 18,
    "phone": "",
    "use_ready_texts": False,
}

# ====================== Helper Functions ======================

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
        return ""
    target = target.replace(" ", "").replace("-", "")
    return target

def normalize_ip(value):
    value = value.strip()
    if not value:
        return ""
    return value

# ====================== IP List Functions ======================

def load_routers():
    """
    Load IP list from ips.txt and return numbered routers.
    Supported formats per line:
    1) 192.168.1.1
    2) 192.168.1.1:8080
    3) Label,192.168.1.1,80
    4) Label,192.168.1.1,80,admin,admin,smsuser,123456
    """
    routers = []
    lines = load_lines(IPS_FILE)
    number = 1
    for line in lines:
        if "," in line:
            parts = [p.strip() for p in line.split(",")]
            while len(parts) < 7:
                parts.append("")
            label, ip, port_str, router_user, router_pass, sms_user, sms_pass = parts[:7]
            try:
                port = int(port_str) if port_str else 80
            except ValueError:
                port = 80
            if not label:
                label = f"Router {number}"
            if not router_user:
                router_user = DEFAULT_ROUTER_USER
            if not router_pass:
                router_pass = DEFAULT_ROUTER_PASS
            if not sms_user:
                sms_user = DEFAULT_SMS_USER
            if not sms_pass:
                sms_pass = DEFAULT_SMS_PASS
        elif ":" in line:
            ip, port_str = line.rsplit(":", 1)
            ip = ip.strip()
            try:
                port = int(port_str.strip())
            except ValueError:
                port = 80
            label = f"Router {number}"
            router_user = DEFAULT_ROUTER_USER
            router_pass = DEFAULT_ROUTER_PASS
            sms_user = DEFAULT_SMS_USER
            sms_pass = DEFAULT_SMS_PASS
        else:
            ip = line
            port = 80
            label = f"Router {number}"
            router_user = DEFAULT_ROUTER_USER
            router_pass = DEFAULT_ROUTER_PASS
            sms_user = DEFAULT_SMS_USER
            sms_pass = DEFAULT_SMS_PASS

        routers.append({
            "number": number,
            "label": label,
            "ip": ip,
            "port": port,
            "router_user": router_user,
            "router_pass": router_pass,
            "sms_user": sms_user,
            "sms_pass": sms_pass,
            "online": None,
            "last_result": "",
            "confirmed": False,
        })
        number += 1
    return routers

def load_confirmed_numbers():
    confirmed = set()
    for line in load_lines(CONFIRMED_FILE):
        try:
            confirmed.add(int(line.strip()))
        except ValueError:
            pass
    return confirmed

def is_router_online(ip, port):
    import socket
    try:
        sock = socket.create_connection((ip, port), timeout=3)
        sock.close()
        return True
    except Exception:
        return False

def send_sms_via_router(router, phone):
    """
    Send SMS from one router.
    Message is router number only, so user can identify router from his phone.
    Example: Router 3 sends message "3"
    """
    router_number = router["number"]
    router_ip = router["ip"]
    router_port = router.get("port", 80)
    message = str(router_number)

    if router_port == 80:
        base_url = f"http://{router_ip}"
    else:
        base_url = f"http://{router_ip}:{router_port}"

    session = requests.Session()
    session.auth = (router.get("router_user", DEFAULT_ROUTER_USER), router.get("router_pass", DEFAULT_ROUTER_PASS))

    try:
        send_url = f"{base_url}/cgi-bin/luci/admin/services/sms/send"
        payload = {
            "phone": phone,
            "message": message,
            "sms_user": router.get("sms_user", DEFAULT_SMS_USER),
            "sms_pass": router.get("sms_pass", DEFAULT_SMS_PASS),
        }
        response = session.post(send_url, data=payload, timeout=15, verify=False)
        if response.status_code == 200:
            return True, "SENT - CHECK PHONE"
        return False, f"HTTP {response.status_code}"
    except Exception as e:
        return False, f"FAILED - {str(e)}"

# ====================== HTML Template ======================

HTML_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>As3ad Platform - Router SMS Sender</title>
<style>
body { font-family: Arial, sans-serif; background: #f4f4f4; padding: 20px; }
.container { max-width: 950px; margin: auto; background: white; padding: 20px; border-radius: 10px; }
h1, h3 { text-align: center; }
table { width: 100%; border-collapse: collapse; margin-top: 15px; }
th, td { border: 1px solid #ddd; padding: 10px; text-align: center; }
th { background: #222; color: white; }
input[type=text], input[type=password], input[type=number] { padding: 8px; width: 95%; }
button { padding: 9px 16px; cursor: pointer; border: none; border-radius: 6px; background: #007bff; color: white; }
button.green { background: #28a745; }
button.red { background: #dc3545; }
.online { color: green; font-weight: bold; }
.offline { color: red; font-weight: bold; }
.confirmed { color: green; font-weight: bold; }
.form-row { display: flex; gap: 10px; margin-top: 10px; }
.form-row input { flex: 1; }
code { background: #eee; padding: 3px 6px; border-radius: 4px; }
</style>
<script>
function toggleAll(source) {
    var boxes = document.querySelectorAll('input[name="selected"]');
    boxes.forEach(b => b.checked = source.checked);
}
</script>
</head>
<body>
<div class="container">
<h1>As3ad Platform - Router SMS Sender</h1>
<p style="text-align:center;">Message is router number only. Check your phone, the number in the message tells you which router sent it.</p>
<p style="text-align:center;">IP list is loaded from <code>ips.txt</code> file.</p>

<form method="POST" action="/save_phone">
<label><b>Your Phone Number (Receiver)</b></label><br>
<input type="text" name="phone" value="{{ phone }}" placeholder="Example: 970599000000" required>
<button type="submit">Save Phone</button>
</form>
<hr>

<form method="POST" action="/send_test">
<table>
<tr>
<th><input type="checkbox" onclick="toggleAll(this)"> All</th>
<th>Number</th>
<th>IP Address</th>
<th>Port</th>
<th>Label</th>
<th>Online Check</th>
<th>Last Result</th>
<th>Phone Confirmed</th>
<th>Actions</th>
</tr>
{% for router in routers %}
<tr>
<td><input type="checkbox" name="selected" value="{{ router.number }}"></td>
<td><b>{{ router.number }}</b></td>
<td>{{ router.ip }}</td>
<td>{{ router.port }}</td>
<td>{{ router.label }}</td>
<td>
{% if router.online == True %}<span class="online">Online</span>
{% elif router.online == False %}<span class="offline">Offline</span>
{% else %}Unknown{% endif %}
</td>
<td>{{ router.last_result or "-" }}</td>
<td>{% if router.confirmed %}<span class="confirmed">YES - Received</span>{% else %}No{% endif %}</td>
<td><button type="submit" formaction="/test_single/{{ router.number }}">Test This</button></td>
</tr>
{% endfor %}
</table>
<br>
<button type="submit">Send Test SMS to Selected</button>
<a href="/check_online"><button type="button" class="green">Check Online Status</button></a>
</form>

<hr>
<h3>Confirm From Phone</h3>
<p style="text-align:center;">If you received message with number 3 on your phone, confirm router 3 here.</p>
<form method="POST" action="/confirm">
<input type="number" name="router_number" placeholder="Router Number - Example: 3" required>
<button type="submit" class="green">I Received It On My Phone</button>
</form>

<hr>
<h3>Add New IP</h3>
<form method="POST" action="/add_ip">
<div class="form-row">
<input type="text" name="label" placeholder="Label - Router 1" required>
<input type="text" name="ip" placeholder="IP Address - 192.168.1.1" required>
<input type="text" name="port" placeholder="Port - 80" value="80">
</div>
<br><button type="submit">Add IP</button>
</form>

<p style="text-align:center; margin-top:20px; color:#666;">Sent: {{ job.sent if job.sent is defined else job.success }} | Failed: {{ job.failed }} | Confirmed: {{ job.confirmed if job.confirmed is defined else 0 }}</p>
</div>
</body>
</html>
"""

# ====================== Routes ======================

@app.route("/")
def index():
    settings = load_json(SETTINGS_FILE, {})
    phone = settings.get("phone", "")
    routers = load_routers()
    confirmed = load_confirmed_numbers()
    saved = load_json(JOB_STATUS_FILE, {})
    results_map = saved.get("results", {})
    for r in routers:
        key = str(r["number"])
        if key in results_map:
            r["last_result"] = results_map[key].get("last_result", "")
            r["online"] = results_map[key].get("online")
        if r["number"] in confirmed:
            r["confirmed"] = True
    return render_template_string(HTML_TEMPLATE, routers=routers, phone=phone, job=current_job)

@app.route("/save_phone", methods=["POST"])
def save_phone():
    settings = load_json(SETTINGS_FILE, {})
    settings["phone"] = request.form.get("phone", "").strip()
    save_json(SETTINGS_FILE, settings)
    current_job["phone"] = settings["phone"]
    return redirect(url_for("index"))

@app.route("/add_ip", methods=["POST"])
def add_ip():
    label = request.form.get("label", "").strip()
    ip = request.form.get("ip", "").strip()
    port = request.form.get("port", "80").strip()
    if ip:
        append_line(IPS_FILE, f"{label},{ip},{port}")
    return redirect(url_for("index"))

@app.route("/check_online")
def check_online():
    routers = load_routers()
    results = load_json(JOB_STATUS_FILE, {}).get("results", {})
    for r in routers:
        online = is_router_online(r["ip"], r["port"])
        r["online"] = online
        results[str(r["number"])] = {"online": online, "last_result": r.get("last_result", "")}
    save_json(JOB_STATUS_FILE, {"results": results})
    return redirect(url_for("index"))

def run_send_test(selected_numbers, phone):
    routers = load_routers()
    selected_routers = [r for r in routers if str(r["number"]) in selected_numbers]
    results = load_json(JOB_STATUS_FILE, {}).get("results", {})

    def do_send(router):
        sent, detail = send_sms_via_router(router, phone)
        return router, sent, detail

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(do_send, r) for r in selected_routers]
        for future in as_completed(futures):
            router, sent, detail = future.result()
            log_line = f"{router['number']} | {router['ip']} | {detail} | Message: {router['number']}"
            append_line(CHECKED_FILE, log_line)
            if sent:
                append_line(SUCCESS_FILE, str(router["number"]))
            results[str(router["number"])] = {"online": sent, "last_result": detail}
            with job_lock:
                current_job["done"] += 1
                if sent:
                    current_job["success"] += 1
                else:
                    current_job["failed"] += 1
    save_json(JOB_STATUS_FILE, {"results": results})

@app.route("/send_test", methods=["POST"])
def send_test():
    settings = load_json(SETTINGS_FILE, {})
    phone = settings.get("phone", "")
    selected = request.form.getlist("selected")
    if not phone or not selected:
        return redirect(url_for("index"))
    with job_lock:
        current_job["running"] = True
        current_job["total"] = len(selected)
        current_job["done"] = 0
    run_send_test(selected, phone)
    with job_lock:
        current_job["running"] = False
    return redirect(url_for("index"))

@app.route("/test_single/<int:router_number>", methods=["POST"])
def test_single(router_number):
    settings = load_json(SETTINGS_FILE, {})
    phone = settings.get("phone", "")
    if not phone:
        return redirect(url_for("index"))
    run_send_test([str(router_number)], phone)
    return redirect(url_for("index"))

@app.route("/confirm", methods=["POST"])
def confirm():
    try:
        router_number = int(request.form.get("router_number", 0))
    except ValueError:
        return redirect(url_for("index"))
    if router_number > 0:
        append_line(CONFIRMED_FILE, str(router_number))
    return redirect(url_for("index"))

@app.route("/status")
def status():
    return jsonify(current_job)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
