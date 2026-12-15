import os
import json
import hmac
import hashlib
import base64
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import requests
import firebase_admin
from firebase_admin import credentials, firestore

# ============================================================================
# KOUVA ENERGY — SOLIS CLOUD & TELEGRAM ALERTS WORKER (GITHUB ACTIONS)
# ============================================================================

SOLIS_API_URL    = "https://www.soliscloud.com:13333"
SOLIS_KEY_ID     = os.environ.get("SOLIS_KEY_ID", "").strip()
SOLIS_KEY_SECRET = os.environ.get("SOLIS_KEY_SECRET", "").strip()
PLANT_ID         = os.environ.get("SOLIS_PLANT_ID", "").strip()

# Ρυθμίσεις Telegram (@kouva_energy_bot -> Ομάδα KouVa Energy Alerts)
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "-5522210533").strip()

# Ρυθμίσεις SolarEdge ONE v2 (Οικιακό Φ/Β Στέγης 9,9 kW — Πενταπλάτανος)
SOLAREDGE_SITE_ID       = "18760"
SOLAREDGE_CLIENT_ID     = os.environ.get("SOLAREDGE_CLIENT_ID", "11d6ec1d-a5f5-46dd-a5b4-774e151b6e68").strip()
SOLAREDGE_CLIENT_SECRET = os.environ.get("SOLAREDGE_CLIENT_SECRET", "G/175qHbOtL3vxxcNMwYQ4No30KYhgGDpNceGBau5RA=").strip()
SOLAREDGE_REDIRECT_URI  = "https://stavros84gr.github.io/solar-1mw-monitor/"
SOLAREDGE_INITIAL_CODE  = ""
SOLAREDGE_TOKEN_URL     = "https://monitoringapi.solaredge.com/v2/oauth2/token"
SOLAREDGE_API_BASE      = "https://monitoringapi.solaredge.com/v2"

ATHENS_TZ = ZoneInfo("Europe/Athens")

# Τα 5 αποκλειστικά Serial Numbers του πάρκου KOUTSOKOSTAS STAVROS (Solis 499,8 kWp)
ALLOWED_SOLIS_SNS = {
    "110212214280015",  # Solis-1
    "110212218310004",  # Solis-2
    "118212232100007",  # Solis-3
    "110212219040011",  # Solis-4
    "110212219040016",  # Solis-5
}

SOLIS_LABELS = {
    "110212214280015": "Solis-1",
    "110212218310004": "Solis-2",
    "118212232100007": "Solis-3",
    "110212219040011": "Solis-4",
    "110212219040016": "Solis-5",
}


def init_firebase():
    if not firebase_admin._apps:
        sa_json = json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])
        cred = credentials.Certificate(sa_json)
        firebase_admin.initialize_app(cred)
    return firestore.client()


def send_telegram(html_text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram: Λείπει το TELEGRAM_BOT_TOKEN ή TELEGRAM_CHAT_ID από τα GitHub Secrets!")
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=15,
        )
        if resp.status_code == 200:
            print("OK Telegram: Το μήνυμα στάλθηκε επιτυχώς!")
            return True
        else:
            print(f"Σφάλμα Telegram ({resp.status_code}): {resp.text[:200]}")
            return False
    except Exception as e:
        print(f"Σφάλμα Telegram: {e}")
        return False


def solis_post(endpoint: str, body: dict) -> dict:
    body_str = json.dumps(body, separators=(",", ":"))
    content_md5 = base64.b64encode(hashlib.md5(body_str.encode("utf-8")).digest()).decode("utf-8")
    content_type = "application/json"
    gmt_date = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")

    sign_str = f"POST\n{content_md5}\n{content_type}\n{gmt_date}\n{endpoint}"
    signature = base64.b64encode(
        hmac.new(SOLIS_KEY_SECRET.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")

    headers = {
        "Content-MD5": content_md5,
        "Content-Type": content_type,
        "Date": gmt_date,
        "Authorization": f"API {SOLIS_KEY_ID}:{signature}",
    }
    resp = requests.post(f"{SOLIS_API_URL}{endpoint}", data=body_str, headers=headers, timeout=20)
    resp.raise_for_status()
    return resp.json()


def fetch_solis_data():
    now_athens = datetime.now(ATHENS_TZ)
    month_str = now_athens.strftime("%Y-%m")
    year_str = now_athens.strftime("%Y")

    # 1. Λίστα Inverters Πάρκου (κρατάμε αποκλειστικά τα 5 SN του πάρκου KOUTSOKOSTAS)
    inv_res = solis_post("/v1/api/inverterList", {"pageNo": 1, "pageSize": 50})
    data_obj = inv_res.get("data") or {}
    records = (data_obj.get("page") or {}).get("records") or []

    inverters = []
    total_pac_kw = 0.0
    total_etoday_kwh = 0.0
    total_emonth_kwh = 0.0
    online_count = 0
    real_station_id = None

    for r in records:
        sn = str(r.get("sn", "")).strip()
        if sn not in ALLOWED_SOLIS_SNS:
            continue

        if not real_station_id and r.get("stationId"):
            real_station_id = str(r.get("stationId"))

        state = int(r.get("state", 0) or 0)
        is_online = (state == 1)
        if is_online:
            online_count += 1

        # Αν ο inverter είναι Offline (π.χ. διακοπή internet), μηδενίζουμε την παγωμένη ισχύ
        pac_kw = round(float(r.get("pac", 0) or 0), 2) if is_online else 0.0
        etoday_kwh = round(float(r.get("etoday", 0) or 0), 1)
        emonth_kwh = round(float(r.get("emonth", 0) or 0), 1)
        temp_c = round(float(r.get("inverterTemperature", 0) or 0), 1)

        total_pac_kw += pac_kw
        total_etoday_kwh += etoday_kwh
        total_emonth_kwh += emonth_kwh

        inverters.append({
            "sn": sn,
            "name": SOLIS_LABELS.get(sn, f"Solis-{sn[-3:]}"),
            "online": is_online,
            "state": state,
            "pac_kw": pac_kw,
            "etoday_kwh": etoday_kwh,
            "emonth_kwh": emonth_kwh,
            "temp_c": temp_c,
        })

    # Ταξινόμηση στη σειρά Solis-1 .. Solis-5
    inverters.sort(key=lambda x: x["name"])

    # 2. Ιστορικό Παραγωγής (Ημέρα / Μήνας / Έτος) με το πραγματικό stationId
    daily_list, monthly_list, yearly_list = [], [], []
    target_station = real_station_id or PLANT_ID
    try:
        d_res = solis_post("/v1/api/stationMonth", {"id": target_station, "month": month_str})
        for item in (d_res.get("data") or []):
            daily_list.append({"date": item.get("dateStr", ""), "kwh": round(float(item.get("energy", 0) or 0), 1)})
    except Exception as e:
        print("Σφάλμα stationMonth:", e)

    # Αν η Solis επέστρεψε 0 στα inverter emonth, υπολογίζουμε το σύνολο του μήνα από το stationMonth
    if total_emonth_kwh <= 0 and daily_list:
        total_emonth_kwh = sum(d["kwh"] for d in daily_list)

    try:
        m_res = solis_post("/v1/api/stationYear", {"id": target_station, "year": year_str})
        for item in (m_res.get("data") or []):
            monthly_list.append({"month": item.get("dateStr", ""), "kwh": round(float(item.get("energy", 0) or 0), 1)})
    except Exception as e:
        print("Σφάλμα stationYear:", e)

    try:
        y_res = solis_post("/v1/api/stationAll", {"id": target_station})
        for item in (y_res.get("data") or []):
            yearly_list.append({"year": str(item.get("year", "")), "kwh": round(float(item.get("energy", 0) or 0), 1)})
    except Exception as e:
        print("Σφάλμα stationAll:", e)

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "online_inverters": online_count,
        "total_inverters": len(inverters),
        "total_pac_kw": round(total_pac_kw, 2),
        "total_etoday_kwh": round(total_etoday_kwh, 1),
        "total_emonth_kwh": round(total_emonth_kwh, 1),
        "inverters": inverters,
        "history": {
            "daily": daily_list,
            "monthly": monthly_list,
            "yearly": yearly_list,
        },
    }


def evaluate_and_notify_telegram(db, solis_data: dict):
    now_athens = datetime.now(ATHENS_TZ)
    hour = now_athens.hour
    today_str = now_athens.strftime("%Y-%m-%d")
    is_daylight = 8 <= hour <= 17
    is_evening_summary_window = (hour == 20 and now_athens.minute >= 15) or (hour == 21 and now_athens.minute < 15)

    # Δεν καταναλώνουμε Firestore reads εκτός ωρών ελέγχου βλαβών & βραδινής σύνοψης
    if not is_daylight and not is_evening_summary_window:
        return

    meta_ref = db.collection("system_meta").document("telegram_alerts")
    meta_snap = meta_ref.get()
    meta = meta_snap.to_dict() if meta_snap.exists else {}

    # ------------------------------------------------------------------------
    # 1. ΑΜΕΣΟ ALERT ΒΛΑΒΗΣ / ΔΙΑΚΟΠΗΣ INTERNET / ΠΤΩΣΗΣ ΑΠΟΔΟΣΗΣ (max 1 ανά 2 ώρες)
    # ------------------------------------------------------------------------
    if is_daylight and solis_data["total_inverters"] > 0:
        online = solis_data["online_inverters"]
        total_inv = solis_data["total_inverters"]
        total_pac = float(solis_data.get("total_pac_kw", 0) or 0)
        inverters = solis_data["inverters"]
        avg_today = (
            sum(i["etoday_kwh"] for i in inverters) / len(inverters)
            if inverters else 0.0
        )

        fault_reasons = []
        if online == 0:
            fault_reasons.append("🚨 <b>ΟΛΙΚΗ ΔΙΑΚΟΠΗ / OFFLINE (0/5 Inverters)</b> — Πιθανή διακοπή internet στο πάρκο ή πτώση γενικής ασφάλειας AC!")
        elif online < total_inv:
            offline_sns = [i["sn"][-3:] for i in inverters if not i["online"]]
            fault_reasons.append(f"⚠️ <b>{total_inv - online} Inverter Offline</b> (SN: {', '.join(offline_sns)})")
        elif 10 <= hour <= 15 and total_pac <= 0.05:
            fault_reasons.append("📡 <b>Μηδενική Ισχύς Εν Ώρα Ηλιοφάνειας (0.00 kW)</b> — Πιθανό «πάγωμα» δεδομένων λόγω διακοπής internet!")

        if avg_today > 15:
            for inv in inverters:
                diff_pct = ((inv["etoday_kwh"] - avg_today) / avg_today) * 100
                if diff_pct <= -12:
                    fault_reasons.append(
                        f"📉 <b>Μειωμένη απόδοση SN ...{inv['sn'][-3:]}</b>: {inv['etoday_kwh']:.1f} kWh ({diff_pct:.1f}% vs Μ.Ο.)"
                    )

        if fault_reasons:
            fault_sig = f"{online}/{total_inv}|{'|'.join(fault_reasons)}"
            last_fault_ts = float(meta.get("last_fault_alert_ts", 0))
            last_fault_sig = str(meta.get("last_fault_sig", ""))
            # Στέλνουμε αμέσως αν είναι νέα βλάβη ή αν πέρασαν 2 ώρες
            if fault_sig != last_fault_sig or (time.time() - last_fault_ts) >= 7200:
                msg = (
                    "🚨 <b>KouVa Energy — Ειδοποίηση Βλάβης / Διακοπής</b>\n"
                    "🏭 Πάρκο: <b>Κουτσοκώστας Σταύρος (Solis)</b>\n"
                    f"🕒 Ώρα: {now_athens.strftime('%H:%M')}\n\n"
                    + "\n".join(fault_reasons)
                )
                if send_telegram(msg):
                    meta_ref.set({
                        "last_fault_alert_ts": time.time(),
                        "last_fault_sig": fault_sig,
                    }, merge=True)
        elif meta.get("last_fault_sig"):
            # Επαναφορά συστήματος: καθαρίζουμε τη βλάβη και ενημερώνουμε
            if send_telegram(
                "✅ <b>KouVa Energy — Επαναφορά Σύνδεσης</b>\n"
                "🏭 Πάρκο: <b>Κουτσοκώστας Σταύρος (Solis)</b>\n"
                f"🕒 Ώρα: {now_athens.strftime('%H:%M')} • Όλα τα inverters (5/5) είναι ξανά <b>Online</b>!"
            ):
                meta_ref.set({"last_fault_sig": "", "last_fault_alert_ts": 0}, merge=True)

    # ------------------------------------------------------------------------
    # 2. ΒΡΑΔΙΝΗ ΣΥΝΟΨΗ ΗΜΕΡΑΣ (Μετά τις 20:15 ώρα Ελλάδας, 1 φορά την ημέρα)
    # ------------------------------------------------------------------------
    if hour >= 20 and meta.get("last_daily_summary_date") != today_str:
        kouts_today_kwh = solis_data["total_etoday_kwh"]
        kouts_today_eur = kouts_today_kwh * 0.07
        kouts_month_mwh = solis_data["total_emonth_kwh"] / 1000.0

        # Έλεγχος αν υπάρχουν live δεδομένα και για τον Βαβουλίδη (Φάση 2)
        vav_snap = db.collection("parks").document("fronius_500kw").get()
        vav_data = vav_snap.to_dict() if vav_snap.exists else None

        if vav_data and vav_data.get("total_etoday_kwh") is not None:
            vav_today_kwh = float(vav_data.get("total_etoday_kwh", 0))
            vav_today_eur = vav_today_kwh * 0.07
            vav_month_mwh = float(vav_data.get("total_emonth_kwh", 0)) / 1000.0
            vav_line = (
                f"🔷 <b>Βαβουλίδης Γεώργιος (Fronius):</b>\n"
                f"   • Σήμερα: <b>{vav_today_kwh:,.1f} kWh</b> (~{vav_today_eur:,.2f} €)\n"
                f"   • Μήνας: {vav_month_mwh:,.2f} MWh\n"
            )
        else:
            vav_today_kwh = 0.0
            vav_today_eur = 0.0
            vav_line = (
                "🔷 <b>Βαβουλίδης Γεώργιος (Fronius):</b>\n"
                "   • <i>Αναμονή σύνδεσης Ethernet (Φάση 2)</i>\n"
            )

        total_kwh = kouts_today_kwh + vav_today_kwh
        total_eur = kouts_today_eur + vav_today_eur

        summary_msg = (
            f"☀️ <b>KouVa Energy — Ημερήσια Σύνοψη ({now_athens.strftime('%d/%m/%Y')})</b>\n\n"
            f"⚡ <b>ΣΥΝΟΛΟ ΧΑΡΤΟΦΥΛΑΚΙΟΥ (1 MW):</b>\n"
            f"   • Παραγωγή Ημέρας: <b>{total_kwh:,.1f} kWh</b>\n"
            f"   • Εκτιμώμενα Έσοδα: <b>{total_eur:,.2f} €</b>\n\n"
            f"☀️ <b>Κουτσοκώστας Σταύρος (Solis):</b>\n"
            f"   • Σήμερα: <b>{kouts_today_kwh:,.1f} kWh</b> (~{kouts_today_eur:,.2f} €)\n"
            f"   • Μήνας: {kouts_month_mwh:,.2f} MWh • Inverters: {solis_data['online_inverters']}/{solis_data['total_inverters']} OK\n\n"
            f"{vav_line}"
        )

        if send_telegram(summary_msg):
            meta_ref.set({"last_daily_summary_date": today_str}, merge=True)


def get_solaredge_access_token(db) -> str:
    """Ανταλλάσσει το initial code την 1η φορά και αποθηκεύει/ανανεώνει το refresh_token στο Firestore."""
    oauth_ref = db.collection("system_meta").document("solaredge_oauth")
    snap = oauth_ref.get()
    stored = snap.to_dict() if snap.exists else {}
    refresh_token = stored.get("refresh_token", "")

    basic_auth = base64.b64encode(
        f"{SOLAREDGE_CLIENT_ID}:{SOLAREDGE_CLIENT_SECRET}".encode("utf-8")
    ).decode("utf-8")
    headers = {
        "Authorization": f"Basic {basic_auth}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    if refresh_token:
        resp = requests.post(
            SOLAREDGE_TOKEN_URL,
            json={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": SOLAREDGE_CLIENT_ID,
                "client_secret": SOLAREDGE_CLIENT_SECRET,
            },
            headers=headers,
            timeout=20,
        )
        if resp.status_code == 200:
            tok = resp.json()
            new_rt = tok.get("refresh_token") or refresh_token
            oauth_ref.set({"refresh_token": new_rt, "updated_at": datetime.now(timezone.utc).isoformat()}, merge=True)
            return tok.get("access_token", "")

    # Πρώτη φορά: ανταλλαγή του authorization_code με μόνιμο refresh_token
    if SOLAREDGE_INITIAL_CODE and not stored.get("initial_code_used"):
        clean_code = SOLAREDGE_INITIAL_CODE.strip()
        if "code=" in clean_code:
            clean_code = clean_code.split("code=", 1)[1].split("&", 1)[0]
        resp = requests.post(
            SOLAREDGE_TOKEN_URL,
            json={
                "grant_type": "authorization_code",
                "code": clean_code,
                "redirect_uri": SOLAREDGE_REDIRECT_URI,
                "client_id": SOLAREDGE_CLIENT_ID,
                "client_secret": SOLAREDGE_CLIENT_SECRET,
            },
            headers=headers,
            timeout=20,
        )
        if resp.status_code == 200:
            tok = resp.json()
            new_rt = tok.get("refresh_token", "")
            oauth_ref.set({
                "refresh_token": new_rt,
                "initial_code_used": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, merge=True)
            return tok.get("access_token", "")
        else:
            print(f"Σφάλμα SolarEdge OAuth ({resp.status_code}): {resp.text[:300]}")

    return ""


def fetch_solaredge_home_data(db):
    """Τραβάει live ισχύ, ημέρα, μήνα, έτος & ιστορικά έτη από το SolarEdge ONE v2 API για το Site 18760."""
    now_athens = datetime.now(ATHENS_TZ)
    park_ref = db.collection("parks").document("solaredge_home")
    prev_snap = park_ref.get()
    prev_data = prev_snap.to_dict() if prev_snap.exists else {}

    # Εξοικονόμηση V2 credits (όριο 2.000/μήνα): συγχρονισμός κάθε 15 λεπτά εν ώρα ηλιοφάνειας
    last_upd_str = prev_data.get("updated_at", "")
    if last_upd_str and prev_data.get("lifetime_mwh", 0) > 0:
        try:
            last_dt = datetime.fromisoformat(last_upd_str)
            mins_since = (datetime.now(timezone.utc) - last_dt).total_seconds() / 60.0
            if mins_since < 14:
                return None
        except Exception:
            pass

    token = get_solaredge_access_token(db)
    if not token:
        print("SolarEdge: Δεν υπάρχει έγκυρο access token.")
        return None

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    today_str = now_athens.strftime("%Y-%m-%d")
    month_start = now_athens.strftime("%Y-%m-01")
    year_str = now_athens.strftime("%Y")

    # 1. Overview (Σημερινή παραγωγή σε WH — default window: midnight today -> now)
    ov_resp = requests.get(f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/overview", headers=headers, timeout=20)
    ov_resp.raise_for_status()
    raw_ov = ov_resp.json()
    ov = raw_ov.get("overview") or raw_ov

    def pick_val(obj, *keys):
        if not isinstance(obj, dict):
            return 0.0
        for k in keys:
            if k in obj and obj[k] is not None:
                v = obj[k]
                if isinstance(v, dict):
                    return float(v.get("total") or v.get("power") or v.get("energy") or v.get("value") or 0)
                return float(v or 0)
        return 0.0

    today_wh = pick_val(ov, "production", "last_day_data", "lastDayData", "today_energy")
    cur_power_w = pick_val(ov, "current_power", "currentPower", "power")

    # 1β. Στιγμιαία Ισχύς από /power (τελευταίες 2 ώρες ώστε να πιάνει πάντα το πιο πρόσφατο 15λεπτο)
    if cur_power_w == 0:
        try:
            now_utc = datetime.now(timezone.utc)
            to_utc = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            from_2h = datetime.fromtimestamp(now_utc.timestamp() - 7200, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            p_resp = requests.get(
                f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/power",
                params={"from": from_2h, "to": to_utc},
                headers=headers,
                timeout=15,
            )
            if p_resp.status_code == 200:
                p_json = p_resp.json()
                p_vals = ((p_json.get("power") or {}).get("values")) or p_json.get("values") or []
                for pv in reversed(p_vals):
                    val = pv.get("value") if pv.get("value") is not None else pv.get("power")
                    if val is not None and float(val) > 0:
                        cur_power_w = float(val)
                        break
        except Exception as e:
            print("Σφάλμα SolarEdge power:", e)

    # 2. Ημερήσια παραγωγή τρέχοντος μήνα (from / to σε ISO-8601 UTC, resolution=DAY)
    daily_map = {}
    try:
        d_resp = requests.get(
            f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/energy",
            params={
                "from": f"{month_start}T00:00:00Z",
                "to": f"{today_str}T23:59:59Z",
                "resolution": "DAY",
            },
            headers=headers,
            timeout=20,
        )
        if d_resp.status_code == 200:
            d_json = d_resp.json()
            vals = ((d_json.get("energy") or {}).get("values")) or d_json.get("values") or []
            for v in vals:
                dt = str(v.get("date") or v.get("timestamp") or "")[:10]
                wh = float(v.get("value") if v.get("value") is not None else (v.get("energy") or 0))
                if len(dt) == 10:
                    daily_map[dt] = round(daily_map.get(dt, 0.0) + (wh / 1000.0), 2)
        else:
            print(f"SolarEdge daily ({d_resp.status_code}): {d_resp.text[:250]}")
    except Exception as e:
        print("Σφάλμα SolarEdge daily:", e)
    daily_list = [{"date": k, "kwh": daily_map[k]} for k in sorted(daily_map.keys())]

    # Έλεγχος αν χρειάζεται ανανέωση των ιστορικών ετών (1η φορά, αν λείπει monthly_by_year ή ανά 6 ώρες)
    prev_hist = prev_data.get("history") or {}
    need_hist_refresh = (
        len(prev_hist.get("yearly") or []) <= 1
        or len(prev_hist.get("monthly_by_year") or {}) == 0
        or (now_athens.hour % 6 == 0 and now_athens.minute < 35)
    )

    if need_hist_refresh:
        # 3. Μηνιαία παραγωγή τρέχοντος έτους + προηγούμενων 4 ετών (ανά έτος για 100% συμβατότητα με SolarEdge V2)
        monthly_by_year = {}
        cur_yr_int = int(year_str)
        for yr_i in range(cur_yr_int - 4, cur_yr_int + 1):
            yr_s = str(yr_i)
            to_bound = f"{today_str}T23:59:59Z" if yr_i == cur_yr_int else f"{yr_s}-12-31T23:59:59Z"
            try:
                m_resp = requests.get(
                    f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/energy",
                    params={
                        "from": f"{yr_s}-01-01T00:00:00Z",
                        "to": to_bound,
                        "resolution": "MONTH",
                    },
                    headers=headers,
                    timeout=20,
                )
                if m_resp.status_code == 200:
                    m_json = m_resp.json()
                    vals = ((m_json.get("energy") or {}).get("values")) or m_json.get("values") or []
                    for v in vals:
                        ym = str(v.get("date") or v.get("timestamp") or "")[:7]
                        kwh = float(v.get("value") if v.get("value") is not None else (v.get("energy") or 0)) / 1000.0
                        if len(ym) == 7 and "-" in ym:
                            yr_k, mo_k = ym.split("-")
                            if yr_k.strip() and mo_k.strip():
                                mo_str = str(int(mo_k))
                                yr_dict = monthly_by_year.setdefault(yr_k.strip(), {})
                                yr_dict[mo_str] = round(yr_dict.get(mo_str, 0.0) + kwh, 1)
                else:
                    print(f"SolarEdge monthly {yr_s} ({m_resp.status_code}): {m_resp.text[:200]}")
            except Exception as e:
                print(f"Σφάλμα SolarEdge monthly {yr_s}:", e)

        # 4. Συνολική παραγωγή ανά έτος από το 2012 μέχρι σήμερα (resolution=YEAR)
        yearly_map = {}
        try:
            y_resp = requests.get(
                f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/energy",
                params={
                    "from": "2012-10-01T00:00:00Z",
                    "to": f"{today_str}T23:59:59Z",
                    "resolution": "YEAR",
                },
                headers=headers,
                timeout=20,
            )
            if y_resp.status_code == 200:
                y_json = y_resp.json()
                vals = ((y_json.get("energy") or {}).get("values")) or y_json.get("values") or []
                for v in vals:
                    yr = str(v.get("date") or v.get("timestamp") or "")[:4].strip()
                    kwh = float(v.get("value") if v.get("value") is not None else (v.get("energy") or 0)) / 1000.0
                    if len(yr) == 4 and yr.isdigit():
                        yearly_map[yr] = round(yearly_map.get(yr, 0.0) + kwh, 1)
            else:
                print(f"SolarEdge yearly ({y_resp.status_code}): {y_resp.text[:250]}")
        except Exception as e:
            print("Σφάλμα SolarEdge yearly:", e)
        yearly_list = [{"year": k, "kwh": yearly_map[k]} for k in sorted(yearly_map.keys())]
    else:
        monthly_by_year = prev_hist.get("monthly_by_year") or {}
        yearly_list = prev_hist.get("yearly") or []

    cur_yr_months = monthly_by_year.get(year_str, {})
    monthly_list = [
        {"month": f"{year_str}-{int(m):02d}", "kwh": cur_yr_months[m]}
        for m in sorted(cur_yr_months.keys(), key=lambda x: int(x))
    ]

    calc_month_kwh = round(sum(d["kwh"] for d in daily_list), 1)
    calc_year_kwh  = round(sum(m["kwh"] for m in monthly_list), 1)
    calc_life_mwh  = round(sum(y["kwh"] for y in yearly_list) / 1000.0, 2)

    return {
        "site_id": SOLAREDGE_SITE_ID,
        "name": "Koutsokostas Stavros — Στέγη (9,9 kWp)",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "current_power_kw": round(cur_power_w / 1000.0, 2),
        "today_kwh": round(today_wh / 1000.0, 2),
        "month_kwh": calc_month_kwh,
        "year_kwh": calc_year_kwh,
        "lifetime_mwh": calc_life_mwh,
        "history": {
            "daily": daily_list,
            "monthly": monthly_list,
            "yearly": yearly_list,
            "monthly_by_year": monthly_by_year,
        },
    }


def main():
    now_athens = datetime.now(ATHENS_TZ)
    # Τις νυχτερινές ώρες (21:30 - 06:30) δεν χρειάζεται να ξοδεύουμε Firestore quota
    if (now_athens.hour == 21 and now_athens.minute >= 30) or now_athens.hour >= 22 or now_athens.hour < 6:
        print("Νυχτερινή εξοικονόμηση Firestore quota (21:30-06:30).")
        return

    db = init_firebase()
    solis_data = fetch_solis_data()
    db.collection("parks").document("solis_500kw").set(solis_data, merge=True)
    evaluate_and_notify_telegram(db, solis_data)
    print(f"OK Solis: {solis_data['total_pac_kw']} kW | {solis_data['total_etoday_kwh']} kWh")

    try:
        se_data = fetch_solaredge_home_data(db)
        if se_data:
            db.collection("parks").document("solaredge_home").set(se_data, merge=True)
            print(f"OK SolarEdge 18760: {se_data['current_power_kw']} kW | {se_data['today_kwh']} kWh")
    except Exception as e:
        print(f"Σφάλμα SolarEdge sync: {e}")


if __name__ == "__main__":
    main()
