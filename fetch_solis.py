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
# KOUVA ENERGY — SOLIS CLOUD, SOLAREDGE, ENEX DAM & TELEGRAM WORKER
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

    inverters.sort(key=lambda x: x["name"])

    daily_list, monthly_list, yearly_list = [], [], []
    target_station = real_station_id or PLANT_ID
    try:
        d_res = solis_post("/v1/api/stationMonth", {"id": target_station, "month": month_str})
        for item in (d_res.get("data") or []):
            daily_list.append({"date": item.get("dateStr", ""), "kwh": round(float(item.get("energy", 0) or 0), 1)})
    except Exception as e:
        print("Σφάλμα stationMonth:", e)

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

    if not is_daylight and not is_evening_summary_window:
        return

    meta_ref = db.collection("system_meta").document("telegram_alerts")
    meta_snap = meta_ref.get()
    meta = meta_snap.to_dict() if meta_snap.exists else {}

    # 1. ΑΜΕΣΟ ALERT ΒΛΑΒΗΣ / ΔΙΑΚΟΠΗΣ INTERNET / ΠΤΩΣΗΣ ΑΠΟΔΟΣΗΣ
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
            recovery_msg = (
                "✅ <b>KouVa Energy — Επαναφορά Σύνδεσης Πάρκου</b>\n"
                "🏭 Πάρκο: <b>Κουτσοκώστας Σταύρος (Solis)</b>\n"
                f"🕒 Ώρα: {now_athens.strftime('%H:%M')}\n"
                f"🟢 Όλα τα Inverters επέστρεψαν <b>Online ({online}/{total_inv})</b>."
            )
            if send_telegram(recovery_msg):
                meta_ref.set({"last_fault_sig": "", "last_fault_alert_ts": 0}, merge=True)

    # 2. ΒΡΑΔΙΝΗ ΗΜΕΡΗΣΙΑ ΣΥΝΟΨΗ ΠΑΡΑΓΩΓΗΣ (20:15 - 21:15)
    if is_evening_summary_window and meta.get("last_summary_date") != today_str:
        solis_kwh = solis_data["total_etoday_kwh"]
        solis_eur = solis_kwh * 0.07
        month_mwh = solis_data["total_emonth_kwh"] / 1000.0
        online = solis_data["online_inverters"]
        total_inv = solis_data["total_inverters"]

        summary_msg = (
            f"📊 <b>KouVa Energy — Ημερήσια Σύνοψη ({now_athens.strftime('%d/%m/%Y')})</b>\n\n"
            f"⚡ <b>ΣΥΝΟΛΟ ΧΑΡΤΟΦΥΛΑΚΙΟΥ (1 MW):</b>\n"
            f"   • Παραγωγή Ημέρας: <b>{solis_kwh:.1f} kWh</b>\n"
            f"   • Εκτιμώμενα Έσοδα: <b>{solis_eur:.2f} €</b>\n\n"
            f"☀️ <b>Κουτσοκώστας Σταύρος (Solis):</b>\n"
            f"   • Σήμερα: <b>{solis_kwh:.1f} kWh</b> (~{solis_eur:.2f} €)\n"
            f"   • Μήνας: {month_mwh:.2f} MWh • Inverters: {online}/{total_inv} OK\n\n"
            f"🔷 <b>Βαβουλίδης Γεώργιος (Fronius):</b>\n"
            f"   • <i>Αναμονή σύνδεσης Ethernet (Φάση 2)</i>"
        )
        if send_telegram(summary_msg):
            meta_ref.set({"last_summary_date": today_str}, merge=True)


def fetch_gr_dam_for_date(date_str: str) -> dict:
    """Τραβάει τις τιμές GR DAM (πρώτα από henex-alert API, μετά EnEx/Energy-Charts) για YYYY-MM-DD."""
    try:
        r = requests.get(f"https://henex-alert.pages.dev/api/prices?date={date_str}", timeout=20)
        if r.status_code == 200:
            data = r.json()
            if data.get("ok") and data.get("slots"):
                return {
                    "date": date_str,
                    "source": data.get("source", "EnEx Group (Επίσημο Αρχείο)"),
                    "slot_hours": float(data.get("slot_hours", 0.25)),
                    "slots": [
                        {
                            "ts": int(s["timestamp"]),
                            "time": str(s["time"]),
                            "hour": int(s["hour"]),
                            "mcp": float(s["mcp_mwh"]),
                            "isPark": bool(s.get("is_park_hours", 6 <= int(s["hour"]) <= 20)),
                        }
                        for s in data["slots"]
                    ],
                }
    except Exception as e:
        print(f"henex-alert API error ({date_str}): {e}")

    try:
        r = requests.get(
            "https://api.energy-charts.info/price",
            params={"bzn": "GR", "start": f"{date_str}T00:00+02:00", "end": f"{date_str}T23:59+02:00"},
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=20,
        )
        if r.status_code == 200:
            data = r.json()
            unix_seconds = data.get("unix_seconds") or []
            prices = data.get("price") or []
            slots = []
            for ts, p in zip(unix_seconds, prices):
                if p is None:
                    continue
                dt_gr = datetime.fromtimestamp(ts, tz=ATHENS_TZ)
                if dt_gr.strftime("%Y-%m-%d") == date_str:
                    slots.append({
                        "ts": int(ts),
                        "time": dt_gr.strftime("%H:%M"),
                        "hour": dt_gr.hour,
                        "mcp": round(float(p), 2),
                        "isPark": 6 <= dt_gr.hour <= 20,
                    })
            if slots:
                slot_h = 0.25 if (len(slots) >= 2 and (slots[1]["ts"] - slots[0]["ts"]) == 900) else 1.0
                return {
                    "date": date_str,
                    "source": "ENTSO-E / Energy-Charts (GR)",
                    "slot_hours": slot_h,
                    "slots": slots,
                }
    except Exception as e:
        print(f"Energy-Charts fallback error ({date_str}): {e}")

    return {"date": date_str, "source": "Pending", "slot_hours": 0.25, "slots": []}


def sync_and_notify_enex_prices(db):
    """Αποθηκεύει τις τιμές Σήμερα & Αύριο στο Firestore (για το Dashboard) και στέλνει Telegram alert μετά τις 14:15."""
    now_athens = datetime.now(ATHENS_TZ)
    today_str = now_athens.strftime("%Y-%m-%d")
    tomorrow_date = datetime.fromtimestamp(now_athens.timestamp() + 86400, tz=ATHENS_TZ).date()
    tomorrow_str = tomorrow_date.strftime("%Y-%m-%d")

    today_payload = fetch_gr_dam_for_date(today_str)
    tomorrow_payload = fetch_gr_dam_for_date(tomorrow_str)

    db.collection("market_prices").document("gr_dam").set({
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "today": today_payload,
        "tomorrow": tomorrow_payload,
    }, merge=True)

    if now_athens.hour < 14 or (now_athens.hour == 14 and now_athens.minute < 15):
        return
    if not tomorrow_payload["slots"]:
        return

    meta_ref = db.collection("system_meta").document("telegram_alerts")
    snap = meta_ref.get()
    meta = snap.to_dict() if snap.exists else {}
    if meta.get("last_enex_alert_date") == tomorrow_str:
        return

    park_slots = [s for s in tomorrow_payload["slots"] if s["isPark"]]
    if not park_slots:
        return

    slot_hours = tomorrow_payload["slot_hours"]
    neg_slots = [s for s in park_slots if s["mcp"] < 0]
    zero_slots = [s for s in park_slots if s["mcp"] == 0]
    neg_h = len(neg_slots) * slot_hours
    zero_h = len(zero_slots) * slot_hours

    min_s = min(park_slots, key=lambda x: x["mcp"])
    max_s = max(park_slots, key=lambda x: x["mcp"])
    avg_p = sum(s["mcp"] for s in park_slots) / len(park_slots)

    if neg_h > 0 or zero_h > 0:
        header = f"🚨 <b>ΠΡΟΣΟΧΗ: {neg_h:.2f} ώρες αρνητικές & {zero_h:.2f} ώρες μηδενικές!</b>"
        alert_lines = "\n".join(
            f"   • {s['time']} → <b>{s['mcp'] / 1000.0:.4f} €/kWh</b> ({s['mcp']:.2f} €/MWh)"
            for s in sorted(neg_slots + zero_slots, key=lambda x: x["ts"])[:16]
        )
        details = f"\n\n⚠️ <b>Διαστήματα Μηδενικών/Αρνητικών:</b>\n{alert_lines}"
    else:
        header = "✅ <b>Καμία αρνητική και καμία μηδενική τιμή αύριο.</b>"
        details = ""

    msg = (
        f"⚡ <b>EnExGroup DAM — Αυριανές Τιμές ({tomorrow_date.strftime('%d/%m/%Y')})</b>\n"
        f"🕒 Ζώνη Πάρκου: 06:00 – 20:59 • Πηγή: {tomorrow_payload['source']}\n\n"
        f"{header}{details}\n\n"
        f"📊 <b>Στατιστικά Ημέρας:</b>\n"
        f"   • Μέση τιμή: <b>{avg_p / 1000.0:.4f} €/kWh</b> ({avg_p:.2f} €/MWh)\n"
        f"   • Ελάχιστη: <b>{min_s['mcp'] / 1000.0:.4f} €/kWh</b> (στις {min_s['time']})\n"
        f"   • Μέγιστη: <b>{max_s['mcp'] / 1000.0:.4f} €/kWh</b> (στις {max_s['time']})"
    )
    if send_telegram(msg):
        meta_ref.set({"last_enex_alert_date": tomorrow_str}, merge=True)


def get_solaredge_access_token(db) -> str:
    token_ref = db.collection("system_meta").document("solaredge_oauth")
    snap = token_ref.get()
    saved = snap.to_dict() if snap.exists else {}

    now_ts = time.time()
    if saved.get("access_token") and now_ts < float(saved.get("expires_at", 0)) - 120:
        return saved["access_token"]

    if saved.get("refresh_token"):
        resp = requests.post(
            SOLAREDGE_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": saved["refresh_token"],
                "client_id": SOLAREDGE_CLIENT_ID,
                "client_secret": SOLAREDGE_CLIENT_SECRET,
            },
            timeout=20,
        )
        if resp.status_code == 200:
            tok = resp.json()
            token_ref.set({
                "access_token": tok["access_token"],
                "refresh_token": tok.get("refresh_token", saved["refresh_token"]),
                "expires_at": now_ts + int(tok.get("expires_in", 3600)),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, merge=True)
            return tok["access_token"]

    auth_code = os.environ.get("SOLAREDGE_AUTH_CODE", SOLAREDGE_INITIAL_CODE).strip()
    if auth_code:
        resp = requests.post(
            SOLAREDGE_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": auth_code,
                "redirect_uri": SOLAREDGE_REDIRECT_URI,
                "client_id": SOLAREDGE_CLIENT_ID,
                "client_secret": SOLAREDGE_CLIENT_SECRET,
            },
            timeout=20,
        )
        if resp.status_code == 200:
            tok = resp.json()
            token_ref.set({
                "access_token": tok["access_token"],
                "refresh_token": tok.get("refresh_token", ""),
                "expires_at": now_ts + int(tok.get("expires_in", 3600)),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, merge=True)
            return tok["access_token"]
        else:
            print(f"SolarEdge OAuth code error ({resp.status_code}): {resp.text[:200]}")

    return ""


def fetch_solaredge_home_data(db):
    token = get_solaredge_access_token(db)
    if not token:
        print("SolarEdge: Δεν υπάρχει ενεργό token ακόμα.")
        return None

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    now_athens = datetime.now(ATHENS_TZ)
    today_str = now_athens.strftime("%Y-%m-%d")
    month_start_str = now_athens.strftime("%Y-%m-01")
    year_start_str = now_athens.strftime("%Y-01-01")

    ov_resp = requests.get(f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/overview", headers=headers, timeout=20)
    if ov_resp.status_code != 200:
        print(f"SolarEdge overview error ({ov_resp.status_code}): {ov_resp.text[:200]}")
        return None

    ov = ov_resp.json().get("overview", ov_resp.json())
    cur_power_w = float((ov.get("currentPower") or {}).get("power", 0) or 0)
    today_wh = float((ov.get("lastDayData") or {}).get("energy", 0) or 0)
    month_wh = float((ov.get("lastMonthData") or {}).get("energy", 0) or 0)
    year_wh = float((ov.get("lastYearData") or {}).get("energy", 0) or 0)
    life_wh = float((ov.get("lifeTimeData") or {}).get("energy", 0) or 0)

    daily_list, monthly_list, yearly_list = [], [], []
    monthly_by_year = {}

    try:
        d_resp = requests.get(
            f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/energy",
            params={"startDate": month_start_str, "endDate": today_str, "timeUnit": "DAY"},
            headers=headers,
            timeout=20,
        )
        if d_resp.status_code == 200:
            vals = (d_resp.json().get("energy") or {}).get("values") or []
            for v in vals:
                if v.get("value") is not None:
                    daily_list.append({"date": str(v["date"])[:10], "kwh": round(float(v["value"]) / 1000.0, 2)})
    except Exception as e:
        print("SolarEdge daily error:", e)

    try:
        m_resp = requests.get(
            f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/energy",
            params={"startDate": "2012-01-01", "endDate": today_str, "timeUnit": "MONTH"},
            headers=headers,
            timeout=25,
        )
        if m_resp.status_code == 200:
            vals = (m_resp.json().get("energy") or {}).get("values") or []
            cur_year = now_athens.strftime("%Y")
            for v in vals:
                if v.get("value") is None:
                    continue
                dt_s = str(v["date"])[:10]
                yr = dt_s[:4]
                mo = str(int(dt_s[5:7]))
                kwh_val = round(float(v["value"]) / 1000.0, 1)
                monthly_by_year.setdefault(yr, {})[mo] = kwh_val
                if yr == cur_year:
                    monthly_list.append({"month": dt_s[:7], "kwh": kwh_val})
    except Exception as e:
        print("SolarEdge monthly error:", e)

    try:
        y_resp = requests.get(
            f"{SOLAREDGE_API_BASE}/sites/{SOLAREDGE_SITE_ID}/energy",
            params={"startDate": "2012-01-01", "endDate": today_str, "timeUnit": "YEAR"},
            headers=headers,
            timeout=20,
        )
        if y_resp.status_code == 200:
            vals = (y_resp.json().get("energy") or {}).get("values") or []
            for v in vals:
                if v.get("value") is not None:
                    yearly_list.append({"year": str(v["date"])[:4], "kwh": round(float(v["value"]) / 1000.0, 1)})
    except Exception as e:
        print("SolarEdge yearly error:", e)

    if today_wh <= 0 and daily_list and daily_list[-1]["date"] == today_str:
        today_wh = daily_list[-1]["kwh"] * 1000.0
    if month_wh <= 0 and daily_list:
        month_wh = sum(d["kwh"] for d in daily_list) * 1000.0
    if year_wh <= 0 and monthly_list:
        year_wh = sum(m["kwh"] for m in monthly_list) * 1000.0

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "site_id": SOLAREDGE_SITE_ID,
        "current_power_kw": round(cur_power_w / 1000.0, 2),
        "today_kwh": round(today_wh / 1000.0, 2),
        "month_kwh": round(month_wh / 1000.0, 1),
        "year_kwh": round(year_wh / 1000.0, 1),
        "lifetime_mwh": round(life_wh / 1_000_000.0, 2),
        "history": {
            "daily": daily_list,
            "monthly": monthly_list,
            "yearly": yearly_list,
            "monthly_by_year": monthly_by_year,
        },
    }


def main():
    db = init_firebase()
    solis_data = fetch_solis_data()
    db.collection("parks").document("solis_500kw").set(solis_data, merge=True)
    evaluate_and_notify_telegram(db, solis_data)
    sync_and_notify_enex_prices(db)
    print(f"OK Solis: {solis_data['total_pac_kw']} kW | {solis_data['total_etoday_kwh']} kWh")

    se_data = fetch_solaredge_home_data(db)
    if se_data:
        db.collection("parks").document("solaredge_home").set(se_data, merge=True)
        print(f"OK SolarEdge 18760: {se_data['current_power_kw']} kW | {se_data['today_kwh']} kWh")


if __name__ == "__main__":
    main()
