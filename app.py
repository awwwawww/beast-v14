# -*- coding: utf-8 -*-
"""
BEAST V17 PRO - GitHub Xtream Codes Hunter  (v2 - Speed Edition)

التغييرات الجوهرية مقارنة بالنسخة القديمة:
 1) توكن GitHub أصبح إلزامي (Code Search يرجّع 401 بدون توكن).
 2) حد Code Search = 10 طلب/دقيقة (مش 30) -> Rate Limiter محترم + تشغيل متوازي.
 3) استخراج السيرفرات من text-match بتاعة نتائج البحث (صفر تحميل ملفات).
 4) تحميل الملفات الناقصة من raw.githubusercontent.com (بلا حد rate).
 5) فحص سريع preflight بـ TCP قبل أي طلب HTTP => السيرفرات الميتة بتتخطّى فورًا.
 6) عدّ القنوات/الأفلام/المسلسلات بـ 3 طلبات متوازية بدل متتابعة.
 7) تراكم النتائج بين الجولات (سيرفرات أكتر) + إخراج TXT/JSON.
"""

import os
import re
import json
import time
import socket
import tempfile
import hashlib
import threading
from datetime import datetime
from base64 import b64decode
from urllib.parse import urlsplit, parse_qs, unquote, quote
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import streamlit as st

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==================== إعدادات ====================
GITHUB_API = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"

def _writable_dir(pref):
    """أول مجلد قابل للكتابة (بعض بيئات الـ Cloud بتكون read-only)."""
    try:
        os.makedirs(pref, exist_ok=True)
        probe = os.path.join(pref, ".beast_probe")
        with open(probe, "w") as f:
            f.write("1")
        os.remove(probe)
        return pref
    except Exception:
        return tempfile.gettempdir()


DATA_DIR = _writable_dir(os.environ.get("BEAST_DATA_DIR", os.getcwd()))
DATA_FILE = os.path.join(DATA_DIR, "iptv_data.json")
TOKEN_FILE = os.path.join(DATA_DIR, "gh_token.json")
PASSWORD = os.environ.get("BEAST_PASSWORD", "BEAST_V17_PRO")

REQUEST_TIMEOUT = 15        # طلبات GitHub
CHECK_TIMEOUT = 10          # فحص السيرفرات
TCP_TIMEOUT = 3             # فحص البوابة (preflight)
SEARCH_PER_MIN = 10         # GitHub Code Search: 10 طلب/دقيقة (مع توكن)
CODE_SEARCH_MAX_PAGE = 10   # سقف GitHub: 1000 نتيجة / 10 صفحات
MAX_WORKERS = int(os.environ.get("BEAST_WORKERS", "24"))

# ==================== كلمات بحث (صيغة GitHub الحالية) ====================
# ملاحظة: extension: و filename: و size: مش مدعومين في Code Search الجديد،
#          بنستخدم path: بدلهم، و sort=indexed للأحدث أولًا.
DEFAULT_QUERIES = [
    '"player_api.php?username="',
    '"get.php?username=" "password="',
    '"panel_api.php?username="',
    '"player_api.php?username=" "password="',
    '"username=" "password=" "player_api.php"',
    '"get.php?username=" "password=" "type=m3u_plus"',
    '"player_api.php?username=" "password=" path:*.txt',
    '"player_api.php?username=" "password=" path:*.json',
    '"panel_api.php?username=" "password=" path:*.txt',
    '"get.php?username=" "password=" path:*.txt',
    '"player_api.php" "username" "password" NOT is:archived',
    '"player_api.php?username=" NOT is:archived',
]

# ==================== طبقة HTTP (keep-alive + retries) ====================
_tls = threading.local()


def get_session():
    """Session لكل thread: connection pooling + keep-alive + إعادة محاولة."""
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        retry = Retry(
            total=2, connect=2, read=1, status=2,
            backoff_factor=0.25,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
        )
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=retry)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        s.headers.update({"User-Agent": "BEAST-V17-PRO"})
        _tls.session = s
    return s


# ==================== Rate Limiter لواجهة Code Search ====================
class SearchGate:
    """
    GitHub Code Search يسمح بـ 10 طلبات/دقيقة.
    الـ bucket يمتلئ مرة واحدة ثم يستأنف ببطء: أول 10 طلبات تروح مع بعض
    (سرعة قصوى) وبعدها ننتظر نافذة الحد. لو GitHub قالنا امتى تنتهي
    النافذة (X-RateLimit-Reset) بنقفل البوابة لحد الحين ده بالظبط.
    """

    def __init__(self, per_min=SEARCH_PER_MIN):
        self.capacity = float(per_min)
        self.tokens = float(per_min)
        self.rate = per_min / 60.0
        self.updated = time.time()
        self.lock = threading.Lock()
        self.blocked_until = 0.0

    def _refill(self):
        now = time.time()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def acquire(self):
        while True:
            with self.lock:
                self._refill()
                if time.time() < self.blocked_until:
                    wait = self.blocked_until - time.time()
                elif self.tokens >= 1:
                    self.tokens -= 1
                    return
                else:
                    wait = (1 - self.tokens) / self.rate
            time.sleep(min(max(wait, 0.15), 65))

    def block_until(self, epoch):
        with self.lock:
            self.blocked_until = max(self.blocked_until, float(epoch) + 1.0)
            self.tokens = 0.0
            self.updated = time.time()


# ==================== حفظ وتحميل ====================
def load_data():
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict) and raw.get("_v") == 2:
                raw.setdefault("servers", {})
                raw.setdefault("raw", {})
                raw.setdefault("meta", {})
                return raw
            # ترقية من النسخة القديمة (dict مسطّح)
            return {"_v": 2, "servers": raw if isinstance(raw, dict) else {},
                    "raw": {}, "meta": {"migrated": True}}
        except Exception:
            pass
    return {"_v": 2, "servers": {}, "raw": {}, "meta": {}}


def save_data(data):
    try:
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, DATA_FILE)
    except Exception:
        pass


def load_token():
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE, "r") as f:
                return json.load(f).get("token", "")
        except Exception:
            return ""
    return ""


def save_token(t):
    try:
        with open(TOKEN_FILE, "w") as f:
            json.dump({"token": t}, f)
    except Exception:
        pass


# ==================== GitHub API ====================
def gh_headers(token=None, text_match=True):
    h = {
        "Accept": ("application/vnd.github.text-match+json, application/vnd.github+json"
                   if text_match else "application/vnd.github+json"),
        "User-Agent": "BEAST-V17-PRO",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def token_status(token):
    """فحص التوكن + عرض المتبقي من حد البحث."""
    if not token:
        return None
    try:
        r = get_session().get(GITHUB_API + "/rate_limit", headers=gh_headers(token),
                              timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            return {"ok": False, "msg": "HTTP " + str(r.status_code)}
        d = r.json().get("resources", {})
        core = d.get("core", {})
        search = d.get("search", {})
        return {
            "ok": True,
            "core_remaining": core.get("remaining"),
            "search_limit": search.get("limit"),
            "search_remaining": search.get("remaining"),
            "search_reset": search.get("reset"),
        }
    except Exception as e:
        return {"ok": False, "msg": str(e)[:120]}


def search_code(query, token, per_page=100, page=1, sort_indexed=False, gate=None):
    """
    بحث في كود GitHub. يرجّع (items, error).
    مع text-match بيرجّع fragments فيها نص مطابق => استخراج فوري بلا تحميل.
    """
    params = {"q": query, "per_page": min(int(per_page), 100), "page": int(page)}
    if sort_indexed:
        params["sort"] = "indexed"

    if gate:
        gate.acquire()

    def _call(p):
        try:
            return get_session().get(GITHUB_API + "/search/code",
                                     headers=gh_headers(token),
                                     params=p, timeout=REQUEST_TIMEOUT)
        except Exception as e:
            return e

    r = _call(params)
    if isinstance(r, Exception):
        return None, str(r)[:120]

    if r.status_code == 200:
        try:
            data = r.json()
        except Exception:
            return None, "رد غير صالح"
        return data.get("items", []), None

    if r.status_code == 401:
        if not token:
            return None, "البحث يتطلب توكن (401)"
        return None, "توكن غير صالح أو منتهي"

    if r.status_code == 403:
        reset = r.headers.get("X-RateLimit-Reset")
        if reset and gate:
            try:
                gate.block_until(float(reset))
            except Exception:
                pass
        body = (r.text or "").lower()
        if "secondary" in body or "abuse" in body:
            return None, "تم حظر مؤقت (secondary rate limit)"
        return None, "تجاوزت حد 10 طلب/دقيقة - استنى أو ضيف توكن"

    if r.status_code == 422:
        # sort=indexed ممكن يكون مقفول => أعد بدون sort
        if sort_indexed:
            params.pop("sort", None)
            r = _call(params)
            if not isinstance(r, Exception) and r.status_code == 200:
                try:
                    return r.json().get("items", []), None
                except Exception:
                    pass
        try:
            msg = r.json().get("message", "")
        except Exception:
            msg = ""
        return None, "الكويري غير صالح: " + msg[:120]

    if r.status_code == 503:
        return None, "GitHub مشغول (503) - أعد المحاولة"

    return None, "HTTP " + str(r.status_code)


# ==================== تحميل الملفات ====================
def raw_file_url(item):
    repo = item.get("repository") or {}
    full = repo.get("full_name")
    branch = repo.get("default_branch") or "main"
    path = item.get("path")
    if not full or not path:
        return None
    return RAW_BASE + "/" + full + "/" + quote(branch, safe="") + "/" + quote(path, safe="/")


def fetch_raw(item):
    """تحميل من raw.githubusercontent (بلا حد rate ولا توكن)."""
    url = raw_file_url(item)
    if not url:
        return None
    try:
        r = get_session().get(url, timeout=REQUEST_TIMEOUT)
        if r.status_code == 200:
            return r.text
    except Exception:
        pass
    return None


def fetch_file_api(repo_full_name, path, token, ref=None):
    """احتياطي: Contents API (يقتطع من حد الـ core hourly)."""
    try:
        params = {"ref": ref} if ref else {}
        r = get_session().get(
            GITHUB_API + "/repos/" + repo_full_name + "/contents/" + quote(path, safe="/"),
            headers=gh_headers(token, text_match=False), params=params, timeout=REQUEST_TIMEOUT)
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("encoding") == "base64":
            return b64decode(data["content"]).decode("utf-8", errors="ignore")
        return data.get("content", "") or ""
    except Exception:
        return None


# ==================== استخراج Xtream (أوسع + أدق) ====================
URL_RE = re.compile(r"https?://[^\s\x22\x27<>\)\]\},;]+", re.IGNORECASE)
HOSTPORT_RE = re.compile(
    r"(?<![\w.])(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,}\b(?::(\d{2,5}))?",
    re.IGNORECASE)
IPPORT_RE = re.compile(r"(?<![\w.])((?:\d{1,3}\.){3}\d{1,3})(?::(\d{2,5}))?(?![\w.])")
M3U_RE = re.compile(r"https?://[^\s\x22\x27<>\)\]\},;]+\.m3u8?[^\s\x22\x27<>\)\]\},;]*", re.IGNORECASE)
# كريد صالح: من 1 لـ 64 حرف من غير مسافات أو علامات اقتباس
CRED_RE = re.compile(r"^[^\s\x22\x27<>|\\]{1,64}$")


def _clean_host(host):
    return (host or "").strip().lower().rstrip(".")


def _safe_url_parts(u):
    """
    urlsplit آمن: بعض الروابط فيها بورت غلط (مثال http://host:abc/ أو :99999999)
    فـ u.port بيرمي ValueError的程序 المتوقفة. هنا بنرجّع None بدل ما البرنامج يطيح.
    """
    try:
        host = u.hostname
    except ValueError:
        return None, None
    try:
        port = u.port
    except ValueError:
        port = None
    if port is not None and not (0 < port <= 65535):
        port = None
    return host, port


PORT_IN_URL = re.compile(r":(\d*)$")


def _bad_port(u):
    """True لو الـ URL فيه بورت مش صالح (حروف أو رقم خارج المدى 1-65535)."""
    m = PORT_IN_URL.search((u.netloc or ""))
    if not m:
        return False
    digits = m.group(1)
    if not digits:
        return True
    try:
        p = int(digits)
    except Exception:
        return True
    return not (0 < p <= 65535)


def _base_url(scheme, host, port):
    default = 443 if scheme == "https" else 80
    if port and int(port) != default:
        return scheme + "://" + host + ":" + str(port)
    return scheme + "://" + host


def _pick(params, *names):
    for n in names:
        vals = params.get(n)
        if vals:
            v = vals[0]
            if v:
                return unquote(v)
    return None


def extract_xtream(text):
    """
    يرجّع قائمة entries بصيغة  base|username|password  أو  base  (سيرفر بدون كريد).
    """
    if not text:
        return []
    text = text.replace("&amp;", "&").replace("&#38;", "&")
    found = set()
    cred_bases = set()
    url_spans = []

    for m in URL_RE.finditer(text):
        url_spans.append((m.start(), m.end()))
        raw = m.group(0).rstrip(".,;:)]}\x22\x27")
        try:
            u = urlsplit(raw)
        except Exception:
            continue
        if _bad_port(u):
            continue
        raw_host, raw_port = _safe_url_parts(u)
        host = _clean_host(raw_host)
        if not host or "." not in host:
            continue
        try:
            params = parse_qs(u.query or "")
        except Exception:
            params = {}
        user = _pick(params, "username", "user", "userid", "user_name")
        pwd = _pick(params, "password", "pass", "passwd", "pass_word")
        path = (u.path or "").lower()
        scheme = u.scheme or "http"
        base = _base_url(scheme, host, raw_port)

        if user and pwd and CRED_RE.match(user) and CRED_RE.match(pwd):
            found.add(base + "|" + user + "|" + pwd)
            cred_bases.add(base)
        elif raw_port and (path in ("", "/") or path.endswith(".php")):
            found.add(base)

    def inside_url(pos):
        for s, e in url_spans:
            if s <= pos < e:
                return True
        return False

    # عناوين بصيغة host:port بدون بروتوكول (بس اللي بره الروابط عشان ما يتكررش)
    for m in IPPORT_RE.finditer(text):
        if not m.group(2):
            continue
        if inside_url(m.start()):
            continue
        found.add("http://" + m.group(1) + ":" + str(m.group(2)))
    for m in HOSTPORT_RE.finditer(text):
        port = m.group(1)
        if not port:
            continue
        if inside_url(m.start()):
            continue
        hostpart = m.group(0).split(":")[0]
        found.add("http://" + hostpart + ":" + str(port))

    # شيل البوابة المجردة لو بتاعة رابط ليها كريد (تكرار بلا فايدة في الفحص)
    result = [f for f in found if not ("|" not in f and f in cred_bases)]
    return sorted(result)


def extract_m3u_links(text):
    if not text:
        return []
    return sorted({m.group(0).rstrip(".,;:)]}\x22\x27") for m in M3U_RE.finditer(text)})


# ==================== فحص السيرفرات ====================
def _split_entry(entry):
    if "|" in entry:
        parts = entry.split("|", 2)
        base = parts[0].rstrip("/")
        user = parts[1] if len(parts) > 1 and parts[1] else None
        pwd = parts[2] if len(parts) > 2 and parts[2] else None
        return base, user, pwd
    return entry.rstrip("/"), None, None


def tcp_preflight(host, port, timeout=TCP_TIMEOUT):
    """هل البوابة مفتوحة أصلًا؟ => نسكت السيرفرات الميتة فورًا."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _count_action(api, action, timeout):
    try:
        r = get_session().get(api + "&action=" + action, timeout=timeout,
                              headers={"User-Agent": "Mozilla/5.0"}, verify=False)
        if r.status_code == 200:
            try:
                d = r.json()
                if isinstance(d, list):
                    return len(d)
            except Exception:
                return 0
    except Exception:
        pass
    return 0


def check_xtream(entry, timeout=CHECK_TIMEOUT, fast=False):
    res = {
        "entry": entry, "status": "❌", "channels": 0, "movies": 0, "series": 0,
        "exp": None, "exp_read": None, "max_conn": None, "active": None,
        "tz": None, "err": None, "alive": False, "kind": None,
        "url": None, "user": None, "pass": None, "checked_at": None, "server": None,
    }
    base, u, p = _split_entry(entry)
    res["url"] = base
    res["user"] = u
    res["pass"] = p

    try:
        parsed = urlsplit(base)
        if _bad_port(parsed):
            res["err"] = "بورت غير صالح"
            res["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return res
        raw_host, raw_port = _safe_url_parts(parsed)
        host = _clean_host(raw_host)
        if not host:
            res["err"] = "رابط غير صالح"
            return res
        port = raw_port or (443 if parsed.scheme == "https" else 80)

        # 1) فحص سريع للبوابة: لو مقفولة نوقف هنا (أسرع طريقة لقتل السيرفرات الميتة)
        if not tcp_preflight(host, port, TCP_TIMEOUT):
            res["err"] = "البوابة مقفولة"
            res["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return res

        q = ""
        if u and p:
            q = "?username=" + quote(u, safe="") + "&password=" + quote(p, safe="")
        api = base + "/player_api.php" + q

        r = get_session().get(api, timeout=timeout, verify=False,
                              headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
        body = r.text or ""

        if r.status_code == 200:
            try:
                data = r.json()
            except Exception:
                data = None

            if isinstance(data, dict):
                ui = data.get("user_info") or {}
                si = data.get("server_info") or {}
                if ui:
                    res["status"] = "✅"
                    res["alive"] = True
                    res["kind"] = "xtream"
                    res["exp"] = ui.get("exp_date")
                    res["max_conn"] = ui.get("max_connections")
                    res["active"] = ui.get("active_cons")
                    res["tz"] = si.get("timezone")
                    res["server"] = si.get("server_name") or si.get("server_url")
                    if ui.get("auth") == 0:
                        res["status"] = "⚠️"
                        res["err"] = "منتهي/غير مصرّح"
                    if res["exp"]:
                        try:
                            res["exp_read"] = datetime.fromtimestamp(int(res["exp"])).strftime("%Y-%m-%d")
                        except Exception:
                            res["exp_read"] = str(res["exp"])
                    if not fast:
                        # 3 طلبات متوازية بدل 3 متتابعة
                        acts = [("get_live_streams", "channels"),
                                ("get_vod_streams", "movies"),
                                ("get_series", "series")]
                        with ThreadPoolExecutor(max_workers=3) as ex:
                            futs = {ex.submit(_count_action, api, a, timeout): k for a, k in acts}
                            for fut in as_completed(futs):
                                res[futs[fut]] = fut.result()
                elif "#EXTM3U" in body:
                    res["status"] = "✅"
                    res["alive"] = True
                    res["kind"] = "m3u"
                    res["channels"] = body.count("#EXTINF")
                else:
                    res["err"] = "رد غير متوقع"
            else:
                # player_api ما ردش JSON -> جرّب get.php (M3U)
                try:
                    g = get_session().get(base + "/get.php" + q, timeout=timeout,
                                          verify=False, headers={"User-Agent": "Mozilla/5.0"})
                    if g.status_code == 200 and "#EXTM3U" in (g.text or ""):
                        res["status"] = "✅"
                        res["alive"] = True
                        res["kind"] = "m3u"
                        res["channels"] = g.text.count("#EXTINF")
                    else:
                        res["err"] = "HTTP " + str(r.status_code) + " - بدون user_info"
                except Exception:
                    res["err"] = "HTTP " + str(r.status_code)
        elif r.status_code in (401, 403):
            res["err"] = "بيانات دخول مرفوضة (" + str(r.status_code) + ")"
        else:
            res["err"] = "HTTP " + str(r.status_code)
    except requests.exceptions.Timeout:
        res["err"] = "Timeout"
    except Exception as e:
        res["err"] = str(e)[:100]

    res["checked_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return res


# ==================== شاشة الدخول ====================
def login_screen():
    st.set_page_config(page_title="BEAST V17 PRO", page_icon="🔥", layout="wide")
    st.markdown("""
    <style>
    .main-header {
        background: linear-gradient(90deg,#ff4b2b,#ff416c);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        font-size:3em; font-weight:bold; text-align:center;
    }
    .sub-header { text-align:center; color:#888; margin-bottom:2em; }
    .stButton > button {
        background: linear-gradient(90deg,#ff4b2b,#ff416c);
        color:white; border:none; border-radius:8px; font-weight:bold;
    }
    .warn-box { background:#fff3cd; border-right:4px solid #ff4b2b; padding:10px 14px;
                border-radius:8px; color:#664d03; font-size:.92em; margin:8px 0; }
    </style>
    """, unsafe_allow_html=True)
    st.markdown('<div class="main-header">🔥 BEAST V17 PRO 🔥</div>', unsafe_allow_html=True)
    st.markdown('<div class="sub-header">GitHub Xtream Codes Hunter</div>', unsafe_allow_html=True)
    c1, c2, c3 = st.columns([1, 2, 1])
    with c2:
        pwd = st.text_input("🔐 كلمة المرور", type="password")
        if st.button("🚀 دخول", use_container_width=True):
            if pwd == PASSWORD:
                st.session_state.logged_in = True
                st.rerun()
            else:
                st.error("❌ كلمة مرور خاطئة")


# ==================== الواجهة ====================
def main_app():
    st.set_page_config(page_title="BEAST V17 PRO", page_icon="🔥", layout="wide")
    st.markdown("""
    <style>
    .main-header {
        background: linear-gradient(90deg,#ff4b2b,#ff416c);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        font-size:2.4em; font-weight:bold; text-align:center;
    }
    .sub-header { text-align:center; color:#888; margin-bottom:1.2em; }
    .stButton > button {
        background: linear-gradient(90deg,#ff4b2b,#ff416c);
        color:white; border:none; border-radius:8px; font-weight:bold;
    }
    .warn-box { background:#fff3cd; border-right:4px solid #ff4b2b; padding:10px 14px;
                border-radius:8px; color:#664d03; font-size:.9em; margin:6px 0; }
    </style>
    """, unsafe_allow_html=True)
    st.markdown('<div class="main-header">🔥 BEAST V17 PRO 🔥</div>', unsafe_allow_html=True)
    st.markdown('<div class="sub-header">GitHub Xtream Codes Hunter</div>', unsafe_allow_html=True)

    # ---------- Sidebar ----------
    with st.sidebar:
        st.header("⚙️ الإعدادات")
        st.markdown("### 🔑 GitHub Token")
        if "gh_token" not in st.session_state:
            st.session_state.gh_token = load_token()

        token = st.text_input(
            "التوكن", type="password", value=st.session_state.gh_token,
            help="إلزامي! Code Search يرجّع 401 بدون توكن. "
                 "Personal Access Token (classic) بدون scopes يكفي. "
                 "الحد: 10 طلب/دقيقة للبحث.")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("💾 حفظ", use_container_width=True):
                save_token(token.strip())
                st.session_state.gh_token = token.strip()
                st.success("✅ تم الحفظ")
        with c2:
            if st.button("🗑️ مسح", use_container_width=True):
                save_token("")
                st.session_state.gh_token = ""
                st.rerun()

        if st.button("🔎 حالة التوكن", use_container_width=True):
            stt = token_status(token.strip())
            if stt and stt.get("ok"):
                st.success("✅ توكن صالح")
                st.write("بحث (Code Search): **" + str(stt.get("search_remaining")) +
                         "** متبقي / " + str(stt.get("search_limit")))
                st.write("الأساسي (core): **" + str(stt.get("core_remaining")) + "** متبقي")
            elif stt:
                st.error("❌ " + str(stt.get("msg")))
            else:
                st.warning("⚠️ أدخل توكن الأول")

        st.divider()
        st.markdown("### ⚡ الأداء")
        workers = st.slider("عدد المتوازيات (workers)", 4, 64, MAX_WORKERS, step=4)
        chk_to = st.slider("مهلة فحص السيرفر (ثانية)", 4, 30, CHECK_TIMEOUT)
        new_first = st.checkbox("🆕 الأحدث أولًا (sort=indexed)", value=True,
                                help="يجيب آخر الملفات اللي ات indexed بدل أفضل تطابق")

        st.divider()
        if st.button("🚪 خروج", use_container_width=True):
            st.session_state.logged_in = False
            st.rerun()

        st.divider()
        data_now = load_data()
        st.metric("💾 سيرفرات محفوظة", len(data_now.get("servers", {})))
        st.caption("سقف البحث: 1000 نتيجة / 10 صفحات لكل كلمة")

    tab1, tab2, tab3, tab4 = st.tabs([
        "🔍 بحث Xtream في GitHub",
        "⚡ بحث تلقائي ضخم",
        "🎯 استخراج من نص",
        "💾 المحفوظات",
    ])

    # ---------- TAB 1 ----------
    with tab1:
        st.subheader("🔍 البحث اليدوي عن Xtream Codes")
        if not token.strip():
            st.markdown('<div class="warn-box">🔑 <b>لازم توكن GitHub</b> — بدون توكن البحث '
                        'يرجّع <b>401 Requires authentication</b>. '
                        'توكن عادي (Classic PAT بدون scopes) كفاية.</div>',
                        unsafe_allow_html=True)
        c1, c2 = st.columns([3, 1])
        with c1:
            query = st.text_input("🔎 كلمة البحث", value='"player_api.php?username="',
                                  help="جرّب: get.php?username=, panel_api.php, "
                                       '"username=" "password="')
        with c2:
            pages = st.number_input("صفحات", 1, CODE_SEARCH_MAX_PAGE, 3)

        c1, c2, c3, c4 = st.columns(4)
        with c1:
            per_page = st.slider("نتائج/صفحة", 10, 100, 100)
        with c2:
            auto_check = st.checkbox("فحص تلقائي", value=True)
        with c3:
            max_check = st.number_input("حد الفحص", 5, 3000, 200, step=10)
        with c4:
            fast_mode = st.checkbox("⚡ فحص سريع (بلا عدّ)", value=False,
                                    help="يتخطّى عدّ القنوات/الأفلام => أسرع بكتير")
        open_files = st.slider("عدد الملفات المفتوحة للتحليل", 0, 1000, 400, step=50,
                                help="0 = من غير تحميل (استخراج من نتائج البحث فقط)")

        if st.button("🚀 ابدأ", use_container_width=True, key="btn_tab1"):
            run_search([query], int(pages), int(per_page), auto_check, int(max_check),
                       sort_indexed=new_first, fast=fast_mode, open_files=open_files,
                       workers=workers, check_timeout=int(chk_to))

    # ---------- TAB 2 ----------
    with tab2:
        st.subheader("⚡ بحث تلقائي بكلمات متعددة")
        full_auto = st.checkbox(
            "🔄 وضع شامل: كل الكلمات × كل الصفحات", value=True, key="full_auto",
            help="12 كلمة × 10 صفحات = 120 طلب. حد GitHub 10 طلب/دقيقة "
                 "يعني ~12 دقيقة. شغّله لما تكون فاضي وتبي أكبر عدد.")
        selected = st.multiselect("الكلمات المفتاحية", DEFAULT_QUERIES,
                                   default=DEFAULT_QUERIES[:6], disabled=full_auto)
        c1, c2, c3 = st.columns(3)
        with c1:
            pages2 = st.number_input("صفحات/كلمة", 1, CODE_SEARCH_MAX_PAGE, 2, key="auto_pages",
                                     disabled=full_auto)
        with c2:
            per_page2 = st.slider("نتائج/صفحة", 10, 100, 100, key="auto_pp")
        with c3:
            auto_check2 = st.checkbox("فحص تلقائي", value=True, key="auto_chk")
        fast2 = st.checkbox("⚡ فحص سريع (بلا عدّ)", value=True, key="auto_fast")
        open_files2 = st.slider("عدد الملفات المفتوحة", 0, 1000, 600, step=50, key="auto_open")
        max_check2 = st.number_input("حد الفحص", 5, 3000, 500, step=10, key="auto_max")

        if st.button("⚡ ابدأ البحث الضخم", use_container_width=True, key="btn_auto"):
            if full_auto:
                st.info("🔄 شامل: " + str(len(DEFAULT_QUERIES)) + " كلمة × " +
                        str(CODE_SEARCH_MAX_PAGE) + " صفحات = " +
                        str(len(DEFAULT_QUERIES) * CODE_SEARCH_MAX_PAGE) +
                        " طلب (~" + str(int(len(DEFAULT_QUERIES) * CODE_SEARCH_MAX_PAGE / 10)) +
                        " دقيقة بسبب حد GitHub)")
                run_search(DEFAULT_QUERIES, CODE_SEARCH_MAX_PAGE, int(per_page2),
                           auto_check2, int(max_check2), sort_indexed=new_first,
                           fast=fast2, open_files=open_files2, workers=workers,
                           check_timeout=int(chk_to))
            elif selected:
                run_search(selected, int(pages2), int(per_page2), auto_check2, int(max_check2),
                           sort_indexed=new_first, fast=fast2, open_files=open_files2,
                           workers=workers, check_timeout=int(chk_to))
            else:
                st.warning("⚠️ اختر كلمة على الأقل")

    # ---------- TAB 3 ----------
    with tab3:
        st.subheader("🎯 استخراج سيرفرات من نص")
        text = st.text_area("الصق النص", height=250,
                            placeholder="http://server:8080/get.php?username=USER&password=PASS")
        if st.button("🔎 استخراج", use_container_width=True, key="btn_extract"):
            servers = extract_xtream(text)
            m3u = extract_m3u_links(text)
            if servers:
                st.success("✅ " + str(len(servers)) + " سيرفر")
                st.code("\n".join(servers), language="text")
                st.download_button("📥 تحميل", "\n".join(servers),
                                   file_name="xtream.txt", mime="text/plain")
            else:
                st.warning("⚠️ لا يوجد")
            if m3u:
                st.info("🎬 قوائم m3u/m3u8: " + str(len(m3u)))
                st.code("\n".join(m3u), language="text")

    # ---------- TAB 4 ----------
    with tab4:
        st.subheader("💾 المحفوظات")
        data = load_data()
        servers_map = data.get("servers", {})
        raw_map = data.get("raw", {})
        if not servers_map and not raw_map:
            st.info("📭 فاضي")
        else:
            alive = {k: v for k, v in servers_map.items() if v.get("alive")}
            xt_map = {k: v for k, v in servers_map.items()
                      if v.get("alive") and v.get("kind") == "xtream"}
            st.write("**" + str(len(servers_map)) + "** نتيجة · **" + str(len(alive)) +
                     "** شغّال · **" + str(len(xt_map)) + "** اكستريم · **" +
                     str(len(raw_map)) + "** تم استخراجها (غير مفحوصة)")

            show_xt = st.checkbox("🎬 اعرض الاكستريم الشغال بس", value=True, key="saved_xt")

            if servers_map:
                rows = []
                for k, v in servers_map.items():
                    if show_xt and not (v.get("alive") and v.get("kind") == "xtream"):
                        continue
                    rows.append({
                        "url": v.get("url", ""), "user": v.get("user") or "",
                        "pass": v.get("pass") or "", "status": v.get("status", ""),
                        "channels": v.get("channels", 0), "movies": v.get("movies", 0),
                        "series": v.get("series", 0), "exp": v.get("exp_read") or "",
                        "tz": v.get("tz") or "", "checked": v.get("checked_at") or "",
                    })
                try:
                    import pandas as pd
                    df = pd.DataFrame(rows)
                    st.dataframe(df, use_container_width=True)
                except Exception:
                    for k, v in servers_map.items():
                        with st.expander(str(v.get("status", "")) + " " + str(v.get("url", "?")) +
                                         " — " + str(v.get("channels", 0)) + " قناة"):
                            st.json(v)

            entries_txt = "\n".join(sorted(raw_map.keys()))
            c1, c2, c3 = st.columns(3)
            with c1:
                st.download_button("📥 TXT (كل السيرفرات)", entries_txt,
                                   file_name="xtream_all.txt", mime="text/plain")
            with c2:
                st.download_button("📥 JSON", json.dumps(data, ensure_ascii=False, indent=2),
                                   file_name="export.json", mime="application/json")
            with c3:
                alive_entries = "\n".join(sorted(
                    v.get("entry", "") for v in servers_map.values()
                    if v.get("alive") and v.get("kind") == "xtream"))
                st.download_button("📥 TXT (اكستريم شغال)", alive_entries,
                                   file_name="xtream_alive.txt", mime="text/plain")

            c1, c2 = st.columns(2)
            with c1:
                if st.button("🔬 إعادة فحص المحفوظات", use_container_width=True):
                    run_check(saved_only=True, workers=workers,
                              check_timeout=int(chk_to), fast=fast_mode)
            with c2:
                if st.button("🗑️ حذف الكل", use_container_width=True):
                    save_data({"_v": 2, "servers": {}, "raw": {}, "meta": {}})
                    st.rerun()


# ==================== محرك البحث ====================
def run_search(queries, pages, per_page, auto_check, max_check,
               sort_indexed=True, fast=False, open_files=250,
               workers=MAX_WORKERS, check_timeout=CHECK_TIMEOUT):
    token = (st.session_state.get("gh_token") or "").strip()
    if not token:
        st.error("🔑 لازم توكن GitHub — Code Search يرجّع 401 بدون توكن.")
        return

    queries = list(dict.fromkeys([q.strip() for q in queries if q.strip()]))
    pages = max(1, min(int(pages), CODE_SEARCH_MAX_PAGE))
    tasks = [(q, p) for q in queries for p in range(1, pages + 1)]

    gate = SearchGate(SEARCH_PER_MIN)
    prog = st.progress(0.0)
    stat = st.empty()
    t0 = time.time()

    st.info("🔎 " + str(len(queries)) + " كلمة × " + str(pages) + " صفحة = " +
            str(len(tasks)) + " طلب (حد GitHub 10/دقيقة) · الترتيب: " +
            ("الأحدث (indexed)" if sort_indexed else "أفضل تطابق"))

    items = {}
    errors = []

    def work(t):
        q, p = t
        return q, p, search_code(q, token, per_page, p, sort_indexed, gate)

    with ThreadPoolExecutor(max_workers=min(16, max(1, len(tasks)))) as ex:
        futs = [ex.submit(work, t) for t in tasks]
        done = 0
        for fut in as_completed(futs):
            done += 1
            try:
                q, p, out = fut.result()
                its, err = out
            except Exception as e:
                its, err = None, str(e)[:100]
            if err:
                errors.append((q, p, err))
            elif its:
                for it in its:
                    key = str(it["repository"]["full_name"]) + "::" + str(it.get("path"))
                    if key not in items:
                        items[key] = it
            el = time.time() - t0
            prog.progress(min(done / len(tasks), 1.0))
            eta = (el / done) * (len(tasks) - done)
            stat.text("🔎 " + str(done) + "/" + str(len(tasks)) + " طلب · " +
                      str(len(items)) + " ملف · " + str(int(el)) + "s · ETA " +
                      str(int(eta)) + "s")

    prog.empty()
    stat.empty()

    if errors:
        seen_err = {}
        for q, p, e in errors:
            seen_err.setdefault(e, []).append(q)
        for e, qs in seen_err.items():
            st.warning("⚠️ " + str(e) + " (" + str(len(qs)) + " طلب)")

    if not items:
        st.warning("⚠️ لا نتائج — تأكد من التوكن ومن صيغة الكويري.")
        return

    st.success("✅ " + str(len(items)) + " ملف · تحليل...")

    # ---------- استخراج فوري من نتائج البحث (بدون أي تحميل) ----------
    servers = set()
    m3us = set()
    hit_items = set()
    for key, it in items.items():
        found = False
        for tm in it.get("text_matches") or []:
            frag = tm.get("fragment") or ""
            if not frag:
                continue
            s = extract_xtream(frag)
            servers.update(s)
            m3us.update(extract_m3u_links(frag))
            if s:
                found = True
        if found:
            hit_items.add(key)

    st.info("🎯 " + str(len(servers)) + " سيرفر من نتائج البحث (بدون تحميل ملفات)")

    # ---------- تحميل الملفات الناقصة من raw.githubusercontent ----------
    todo = [it for k, it in items.items() if k not in hit_items]
    if open_files > 0 and todo:
        todo = todo[:open_files]
        prog = st.progress(0.0)
        stat = st.empty()
        dl_ok = 0

        def grab(it):
            return it, fetch_raw(it)

        with ThreadPoolExecutor(max_workers=max(4, int(workers))) as ex:
            futs = [ex.submit(grab, it) for it in todo]
            d = 0
            for fut in as_completed(futs):
                d += 1
                try:
                    it, content = fut.result()
                    if content:
                        dl_ok += 1
                        servers.update(extract_xtream(content))
                        m3us.update(extract_m3u_links(content))
                except Exception:
                    pass
                prog.progress(d / len(todo))
                stat.text("📥 تحميل " + str(d) + "/" + str(len(todo)) + " · ✅ " + str(dl_ok))
        prog.empty()
        stat.empty()
        st.info("📥 تم فتح " + str(dl_ok) + "/" + str(len(todo)) + " ملف · الإجمالي " +
                str(len(servers)) + " سيرفر")
    elif todo:
        st.caption("⏭️ تخطّينا فتح " + str(len(todo)) + " ملف (0 = استخراج من نتائج البحث فقط)")

    servers = sorted(servers)
    st.session_state["last_servers"] = servers

    if servers:
        c1, c2 = st.columns([1, 1])
        with c1:
            st.download_button("📥 تحميل TXT", "\n".join(servers),
                               file_name="xtream_" + str(int(time.time())) + ".txt",
                               mime="text/plain", key="dl_servers")
        with c2:
            with st.expander("👁️ عرض الكل (" + str(len(servers)) + ")"):
                st.code("\n".join(servers[:2000]), language="text")

    # ---------- حفظ كل السيرفرات (تراكم => سيرفرات أكتر) ----------
    data = load_data()
    raw_map = data.setdefault("raw", {})
    added = 0
    for s in servers:
        k = hashlib.sha1(s.encode()).hexdigest()[:12]
        if k not in raw_map:
            raw_map[k] = s
            added += 1
    data.setdefault("meta", {})["last_search"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data["meta"]["last_count"] = len(servers)
    save_data(data)
    st.caption("💾 تراكم: " + str(added) + " جديد · الإجمالي " + str(len(raw_map)) + " في المكتبة")

    # ---------- الفحص ----------
    if auto_check and servers:
        st.divider()
        st.markdown("### 🔬 فحص السيرفرات")
        run_check(entries=servers, workers=workers, check_timeout=check_timeout,
                  fast=fast, limit=max_check)


def run_check(entries=None, saved_only=False, workers=MAX_WORKERS,
              check_timeout=CHECK_TIMEOUT, fast=False, limit=None):
    data = load_data()
    if not entries:
        entries = sorted(data.get("raw", {}).values())
    if not entries:
        st.info("📭 لا توجد سيرفرات لفحصها")
        return
    if limit:
        entries = entries[:limit]

    prog = st.progress(0.0)
    stat = st.empty()
    t0 = time.time()
    results = []

    def job(e):
        return check_xtream(e, timeout=check_timeout, fast=fast)

    with ThreadPoolExecutor(max_workers=max(4, int(workers))) as ex:
        futs = [ex.submit(job, e) for e in entries]
        d = 0
        for fut in as_completed(futs):
            d += 1
            try:
                results.append(fut.result())
            except Exception as e:
                results.append({"entry": "?", "status": "❌", "err": str(e)[:80], "alive": False})
            el = time.time() - t0
            prog.progress(d / len(entries))
            stat.text("⏳ " + str(d) + "/" + str(len(entries)) + " · " + str(int(el)) + "s")
    prog.empty()
    stat.empty()

    results.sort(key=lambda r: (not r.get("alive"), -int(r.get("channels") or 0)))
    ok = sum(1 for r in results if r.get("alive"))
    xt = [r for r in results if r.get("alive") and r.get("kind") == "xtream"]
    other = [r for r in results if r.get("alive") and r.get("kind") != "xtream"]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("🎬 اكستريم شغال", len(xt))
    c2.metric("✅ شغال (m3u)", len(other))
    c3.metric("❌ فاشل", len(results) - ok)
    c4.metric("📊 الإجمالي", len(results))

    if xt:
        st.success("🎬 " + str(len(xt)) + " سيرفر اكستريم شغال · دول بس اللي شغالين")
    for r in xt:
        with st.expander(str(r.get("status", "")) + " " + str(r.get("url", "?")) +
                         " — " + str(r.get("channels", 0)) + " قناة"):
            st.write("👤 " + str(r.get("user")) + " | 🔑 " + str(r.get("pass")))
            st.write("📅 Exp: " + str(r.get("exp_read", "N/A")) + " | 🔗 Conn: " +
                     str(r.get("active")) + "/" + str(r.get("max_conn")))
            st.write("🌍 " + str(r.get("tz", "N/A")))
            st.write("📺 " + str(r.get("channels", 0)) + " | 🎬 " +
                     str(r.get("movies", 0)) + " | 📼 " + str(r.get("series", 0)))

    if other:
        with st.expander("🆕 شغال بس m3u (مش اكستريم): " + str(len(other))):
            for r in other:
                st.write(str(r.get("url", "?")) + " — " + str(r.get("channels", 0)) + " قناة")

    data = load_data()
    smap = data.setdefault("servers", {})
    for r in results:
        if not r.get("entry"):
            continue
        k = hashlib.sha1(r["entry"].encode()).hexdigest()[:12]
        smap[k] = r
    data.setdefault("meta", {})["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_data(data)
    st.success("💾 تم الحفظ")


# ==================== نقطة البداية ====================
def main():
    if "logged_in" not in st.session_state:
        st.session_state.logged_in = False
    if not st.session_state.logged_in:
        login_screen()
    else:
        main_app()


if __name__ == "__main__":
    main()
