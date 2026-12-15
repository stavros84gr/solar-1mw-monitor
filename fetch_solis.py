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


def check_and_notify_enex_tomorrow(db):
    """Ελέγχει μετά τις 14:15 ώρα Ελλάδας αν δημοσιεύτηκαν οι αυριανές τιμές GR DAM και στέλνει σύνοψη στο Telegram."""
    now_athens = datetime.now(ATHENS_TZ)
    if now_athens.hour < 14 or (now_athens.hour == 14 and now_athens.minute < 15):
        return

    tomorrow_date = (now_athens + timedelta(days=1)).date() if "timedelta" in globals() else datetime.fromtimestamp(now_athens.timestamp() + 86400, tz=ATHENS_TZ).date()
    tomorrow_str = tomorrow_date.strftime("%Y-%m-%d")

    meta_ref = db.collection("system_meta").document("telegram_alerts")
    snap = meta_ref.get()
    meta = snap.to_dict() if snap.exists else {}
    if meta.get("last_enex_alert_date") == tomorrow_str:
        return

    try:
        resp = requests.get(
            "https://api.energy-charts.info/price",
            params={"bzn": "GR", "start": f"{tomorrow_str}T00:00+02:00", "end": f"{tomorrow_str}T23:59+02:00"},
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=20,
        )
        if resp.status_code != 200:
            return
        data = resp.json()
        unix_seconds = data.get("unix_seconds") or []
        prices = data.get("price") or []

        park_slots = []
        for ts, p in zip(unix_seconds, prices):
            if p is None:
                continue
            dt_gr = datetime.fromtimestamp(ts, tz=ATHENS_TZ)
            if dt_gr.date() == tomorrow_date and 6 <= dt_gr.hour <= 20:
                park_slots.append((dt_gr, float(p)))

        if not park_slots:
            return

        park_slots.sort(key=lambda x: x[0])
        slot_hours = 0.25 if (len(park_slots) >= 2 and (park_slots[1][0] - park_slots[0][0]).total_seconds() == 900) else 1.0

        neg_slots = [(t, p) for t, p in park_slots if p < 0]
        zero_slots = [(t, p) for t, p in park_slots if p == 0]
        neg_h = len(neg_slots) * slot_hours
        zero_h = len(zero_slots) * slot_hours

        min_t, min_p = min(park_slots, key=lambda x: x[1])
        max_t, max_p = max(park_slots, key=lambda x: x[1])
        avg_p = sum(p for _, p in park_slots) / len(park_slots)

        if neg_h > 0 or zero_h > 0:
            header = f"🚨 <b>ΠΡΟΣΟΧΗ: {neg_h:.2f} ώρες αρνητικές & {zero_h:.2f} ώρες μηδενικές!</b>"
            alert_lines = "\n".join(
                f"   • {t.strftime('%H:%M')} → <b>{p / 1000.0:.4f} €/kWh</b> ({p:.2f} €/MWh)"
                for t, p in sorted(neg_slots + zero_slots, key=lambda x: x[0])[:16]
            )
            details = f"\n\n⚠️ <b>Διαστήματα Μηδενικών/Αρνητικών:</b>\n{alert_lines}"
        else:
            header = "✅ <b>Καμία αρνητική και καμία μηδενική τιμή αύριο.</b>"
            details = ""

        msg = (
            f"⚡ <b>EnExGroup DAM — Αυριανές Τιμές ({tomorrow_date.strftime('%d/%m/%Y')})</b>\n"
            f"🕒 Ζώνη Πάρκου: 06:00 – 20:59 (Ώρα Ελλάδας)\n\n"
            f"{header}{details}\n\n"
            f"📊 <b>Στατιστικά Ημέρας:</b>\n"
            f"   • Μέση τιμή: <b>{avg_p / 1000.0:.4f} €/kWh</b> ({avg_p:.2f} €/MWh)\n"
            f"   • Ελάχιστη: <b>{min_p / 1000.0:.4f} €/kWh</b> (στις {min_t.strftime('%H:%M')})\n"
            f"   • Μέγιστη: <b>{max_p / 1000.0:.4f} €/kWh</b> (στις {max_t.strftime('%H:%M')})"
        )
        if send_telegram(msg):
            meta_ref.set({"last_enex_alert_date": tomorrow_str}, merge=True)
    except Exception as e:
        print(f"Σφάλμα EnExGroup DAM check: {e}")


def get_solaredge_access_token(db) -> str:
# ... existing code ... -->
    db = init_firebase()
    solis_data = fetch_solis_data()
    db.collection("parks").document("solis_500kw").set(solis_data, merge=True)
    evaluate_and_notify_telegram(db, solis_data)
    check_and_notify_enex_tomorrow(db)
    print(f"OK Solis: {solis_data['total_pac_kw']} kW | {solis_data['total_etoday_kwh']} kWh")
# ... existing code ... -->
