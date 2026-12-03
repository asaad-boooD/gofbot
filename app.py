#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
As3ad Platform - Router SMS Sender
منصة إرسال SMS عبر راوترات TR1905 / LuCI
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

# ====================== ملفات النظام ======================
SETTINGS_FILE = "settings.json"
TARGETS_FILE = "targets.txt"
TEXTS_FILE = "texts.txt"
CHECKED_FILE = "sms_checked.txt"
SUCCESS_FILE = "sms_success.txt"
JOB_STATUS_FILE = "job_status.json"

# ====================== إعدادات افتراضية ======================
DEFAULT_SMS_USER = "smsuser"
DEFAULT_SMS_PASS = "123456"
DEFAULT_ROUTER_USER = "admin"
DEFAULT_ROUTER_PASS = "admin"

# نصوص جاهزة حقيقية ومتغيرة (عربية + مختلطة طبيعية)
READY_TEXTS = [
    "السلام عليكم، كيف حالك؟",
    "صباح الخير، أتمنى لك يوماً سعيداً",
    "مساء الخير، كيف الأمور معك؟",
    "مرحبا، مشتاقين لك",
    "أهلاً، كيف الصحة؟",
    "وعليكم السلام ورحمة الله",
    "تمام الحمد لله، وأنت؟",
    "إن شاء الله بخير",
    "الله يعطيك العافية",
    "تسلم، كيف العائلة؟",
    "كل شيء تمام؟",
    "وينك من زمان",
    "نورت",
    "الله يحفظك",
    "بارك الله فيك",
    "كيف الشغل؟",
    "إن شاء الله الأيام الجاية أحسن",
    "ولا يهمك",
    "أي خدمة؟",
    "تحت أمرك",
    "الله يسهل أمرك",
    "صحتين",
    "يا هلا وسهلا",
    "منور الدنيا",
    "كيف الدراسة؟",
    "الله يقويك",
    "دمت بخير",
    "تحياتي لك",
    "يسعد مساك",
    "يسعد صباحك",
    "شو أخبارك؟",
    "كل عام وأنت بخير",
    "فرصة سعيدة",
    "مع السلامة",
    "إلى اللقاء",
    "Good morning, how are you?",
    "Hi, hope you're doing well",
    "Hello, just checking in",
    "Hey, long time no see",
    "Thanks, appreciate it",
    "Alright, take care",
    "Have a nice day",
    "See you soon",
    "Best regards",
    "Take care of yourself",
]

# حالة المهمة الحالية (في الذاكرة + ملف)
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
    "use_ready_texts": True,
}

# ====================== دوال مساعدة ======================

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
 
... 
