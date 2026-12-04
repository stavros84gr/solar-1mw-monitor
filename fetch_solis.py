import os
import json
import time
import hmac
import hashlib
import base64
import smtplib
import requests
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import firebase_admin
from firebase_admin import credentials, firestore

# --- ΡΥΘΜΙΣΕΙΣ & SECRETS ---
MOCK_MODE = os.getenv("MOCK_MODE", "true").lower() == "true"

SOLIS_API_URL = os.getenv("SOLIS_API_URL", "https://www.soliscloud.com:13333")
SOLIS_KEY_ID = os.getenv("SOLIS_KEY_ID", "")
SOLIS_KEY_SECRET = os.getenv("SOLIS_KEY_SECRET", "")
PLANT_ID = "105B60"
ACTIVE_FILTER_KEYWORD = "ZILLION"  # Φιλτράρει μόνο τα 5 ενεργά inverters

# Ρυθμίσεις Email Alert (Gmail App Password)
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
ALERT_TO_EMAIL = os.getenv("ALERT_TO_EMAIL", "")

# --- ΑΡΧΙΚΟΠΟΙΗΣΗ FIREBASE ---
def init_firebase():
    if not firebase_admin._apps:
        cred_json = os.getenv("FIREBASE_SERVICE_ACCOUNT")
        if cred_json:
            cred_dict = json.loads(cred_json)
            cred = credentials.Certificate(cred_dict)
        else:
            cred = credentials.Certificate("serviceAccountKey.json")
        firebase_admin.initialize_app(cred)
    return firestore.client()

# --- ΥΠΟΓΡΑΦΗ SOLISCLOUD API (MD5 + HMAC-SHA1) ---
def solis_request(endpoint: str, payload: dict) -> dict:
    body_str = json.dumps(payload, separators=(',', ':'))
    
    # 1. Content-MD5 (Base64)
    md5_hash = hashlib.md5(body_str.encode('utf-8')).digest()
    content_md5 = base64.b64encode(md5_hash).decode('utf-8')
    
    # 2. GMT Date
    gmt_date = datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')
    content_type = "application/json"
    
    # 3. String to Sign
    string_to_sign = f"POST\n{content_md5}\n{content_type}\n{gmt_date}\n{endpoint}"
    
    # 4. HMAC-SHA1 Signature
    signature = base64.b64encode(
        hmac.new(
            SOLIS_KEY_SECRET.encode('utf-8'),
            string_to_sign.encode('utf-8'),
            hashlib.sha1
        ).digest()
    ).decode('utf-8')
    
    headers = {
        "Content-Type": content_type,
        "Content-MD5": content_md5,
        "Date": gmt_date,
        "Authorization": f"API {SOLIS_KEY_ID}:{signature}"
    }
    
    response = requests.post(f"{SOLIS_API_URL}{endpoint}", data=body_str, headers=headers, timeout=20)
    response.raise_for_status()
    return response.json()

# --- ΔΕΔΟΜΕΝΑ SOLIS (LIVE Ή MOCK) ---
def get_solis_data():
    if MOCK_MODE:
        # Ρεαλιστικά δοκιμαστικά δεδομένα για τα 5 ενεργά Solis 100K-5G
        now_ms = int(time.time() * 1000)
        return [
            {"sn": "105B60_INV1", "stationName": "ZILLION - KOUTSOKOSTAS 1", "state": 1, "pac": 68.4, "eToday": 412.5, "eMonth": 4920.0, "eTotal": 638200.0, "inverterTemperature": 38.2, "dataTimestamp": now_ms},
            {"sn": "105B60_INV2", "stationName": "ZILLION - KOUTSOKOSTAS 2", "state": 1, "pac": 69.1, "eToday": 418.0, "eMonth": 4950.0, "eTotal": 641100.0, "inverterTemperature": 39.0, "dataTimestamp": now_ms},
            {"sn": "105B60_INV3", "stationName": "ZILLION - KOUTSOKOSTAS 3", "state": 1, "pac": 67.9, "eToday": 410.2, "eMonth": 4890.0, "eTotal": 635400.0, "inverterTemperature": 37.8, "dataTimestamp": now_ms},
            {"sn": "105B60_INV4", "stationName": "ZILLION - KOUTSOKOSTAS 4", "state": 1, "pac": 68.8, "eToday": 415.8, "eMonth": 4935.0, "eTotal": 639800.0, "inverterTemperature": 38.5, "dataTimestamp": now_ms},
            {"sn": "105B60_INV5", "stationName": "ZILLION - KOUTSOKOSTAS 5", "state": 1, "pac": 68.2, "eToday": 413.5, "eMonth": 4915.0, "eTotal": 637900.0, "inverterTemperature": 38.1, "dataTimestamp": now_ms},
        ]

    # Live κλήση στο SolisCloud API
    payload = {
        "pageNo": 1,
        "pageSize": 50,
        "stationId": PLANT_ID
    }
    res = solis_request("/v1/api/inverterList", payload)
    records = res.get("data", {}).get("page", {}).get("records", [])
    
    # Κρατάμε μόνο τα 5 ενεργά inverters (ZILLION)
    active_inverters = [
        inv for inv in records
        if ACTIVE_FILTER_KEYWORD.lower() in str(inv.get("stationName", "")).lower()
        or ACTIVE_FILTER_KEYWORD.lower() in str(inv.get("inverterName", "")).lower()
    ]
    # Αν το API επιστρέφει μόνο τα ενεργά του stationId 105B60, παίρνουμε όσα δεν είναι παλιά/deleted
    return active_inverters if active_inverters else records

# --- ΑΠΟΣΤΟΛΗ EMAIL ALERT ---
def send_email_alert(subject: str, body: str):
    if not (SMTP_EMAIL and SMTP_PASSWORD and ALERT_TO_EMAIL):
        print(f"[ALERT LOG - Χωρίς SMTP]: {subject}\n{body}")
        return

    msg = MIMEMultipart()
    msg["From"] = SMTP_EMAIL
    msg["To"] = ALERT_TO_EMAIL
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(SMTP_EMAIL, SMTP_PASSWORD)
        server.send_message(msg)
    print(f"Email alert εστάλη: {subject}")

# --- ΕΛΕΓΧΟΣ ΗΛΙΟΦΑΝΕΙΑΣ (ΩΡΑ ΕΛΛΑΔΑΣ) ---
def is_daylight_hours(dt_athens: datetime) -> bool:
    month = dt_athens.month
    hour = dt_athens.hour + dt_athens.minute / 60.0
    # Χειμερινό ωράριο (Νοέμβριος - Φεβρουάριος): 08:30 - 16:45
    if month in [11, 12, 1, 2]:
        return 8.5 <= hour <= 16.75
    # Μεταβατικοί μήνες (Μάρτιος, Απρίλιος, Σεπτέμβριος, Οκτώβριος): 08:00 - 18:30
    elif month in [3, 4, 9, 10]:
        return 8.0 <= hour <= 18.5
    # Καλοκαίρι (Μάιος - Αύγουστος): 07:30 - 20:00
    else:
        return 7.5 <= hour <= 20.0

# --- ΚΥΡΙΑ ΕΚΤΕΛΕΣΗ ---
def main():
    db = init_firebase()
    now_athens = datetime.now(ZoneInfo("Europe/Athens"))
    now_ms = int(time.time() * 1000)

    inverters_raw = get_solis_data()
    
    processed_inverters = []
    total_pac_kw = 0.0
    total_etoday_kwh = 0.0
    total_emonth_kwh = 0.0
    online_count = 0

    for inv in inverters_raw:
        # Στο Solis API: state == 1 (Online), 2 (Offline), 3 (Alarm)
        state = int(inv.get("state", 2))
        last_ts = int(inv.get("dataTimestamp", 0))
        minutes_since_update = (now_ms - last_ts) / 60000.0 if last_ts else 999
        
        # Θεωρούμε online μόνο αν state == 1 ΚΑΙ έχει στείλει δεδομένα τα τελευταία 20 λεπτά
        is_online = (state == 1) and (minutes_since_update <= 20)
        if is_online:
            online_count += 1

        pac = float(inv.get("pac", 0.0)) if is_online else 0.0
        e_today = float(inv.get("eToday", 0.0))
        e_month = float(inv.get("eMonth", 0.0))

        total_pac_kw += pac
        total_etoday_kwh += e_today
        total_emonth_kwh += e_month

        processed_inverters.append({
            "sn": inv.get("sn", ""),
            "name": inv.get("inverterName") or inv.get("stationName") or inv.get("sn", ""),
            "online": is_online,
            "state_code": state,
            "pac_kw": round(pac, 2),
            "etoday_kwh": round(e_today, 2),
            "emonth_kwh": round(e_month, 2),
            "temp_c": float(inv.get("inverterTemperature", 0.0)),
            "minutes_since_update": round(minutes_since_update, 1)
        })

    # --- ΕΛΕΓΧΟΣ ΠΤΩΣΗΣ ΓΕΝΙΚΗΣ ΑΣΦΑΛΕΙΑΣ AC ---
    park_ref = db.collection("parks").document("solis_500kw")
    prev_doc = park_ref.get().to_dict() or {}
    was_alert_sent = prev_doc.get("outage_alert_sent", False)

    daylight = is_daylight_hours(now_athens)
    all_offline = (len(processed_inverters) > 0) and (online_count == 0)

    if daylight and all_offline:
        if not was_alert_sent:
            send_email_alert(
                subject="🚨 ΕΠΕΙΓΟΝ: Διακοπή ρεύματος / Πτώση ασφάλειας στο Φ/Β Solis (500 kW)",
                body=(
                    f"Ώρα ελέγχου: {now_athens.strftime('%d/%m/%Y %H:%M')}\n\n"
                    f"Και τα {len(processed_inverters)} ενεργά inverters του πάρκου Solis (Plant ID: {PLANT_ID}) "
                    f"εμφανίζονται εκτός σύνδεσης (Offline) εν ώρα ηλιοφάνειας.\n"
                    f"Πιθανή πτώση της γενικής ασφάλειας AC στον Υ/Σ (έχει κοπεί και το router/internet).\n\n"
                    f"Τελευταία καταγεγραμμένη ημερήσια παραγωγή: {round(total_etoday_kwh, 1)} kWh."
                )
            )
            was_alert_sent = True
    elif online_count > 0 and was_alert_sent:
        # Επανήλθε το ρεύμα!
        send_email_alert(
            subject="✅ ΑΠΟΚΑΤΑΣΤΑΣΗ: Επανήλθε η επικοινωνία στο Φ/Β Solis (500 kW)",
            body=(
                f"Ώρα ελέγχου: {now_athens.strftime('%d/%m/%Y %H:%M')}\n\n"
                f"Επανήλθαν {online_count}/{len(processed_inverters)} inverters.\n"
                f"Τρέχουσα ισχύς: {round(total_pac_kw, 2)} kW."
            )
        )
        was_alert_sent = False

    # --- ΑΠΟΘΗΚΕΥΣΗ ΣΤΟ FIRESTORE ---
    park_data = {
        "park_id": "solis_500kw",
        "name": "Πάρκο 1 - Solis (500 kW)",
        "capacity_kw": 499.8,
        "tariff_eur_kwh": 0.07,
        "mock_mode": MOCK_MODE,
        "updated_at": now_athens.isoformat(),
        "updated_ts": now_ms,
        "online_inverters": online_count,
        "total_inverters": len(processed_inverters),
        "total_pac_kw": round(total_pac_kw, 2),
        "total_etoday_kwh": round(total_etoday_kwh, 2),
        "total_emonth_kwh": round(total_emonth_kwh, 2),
        "est_revenue_today_eur": round(total_etoday_kwh * 0.07, 2),
        "est_revenue_month_eur": round(total_emonth_kwh * 0.07, 2),
        "outage_alert_sent": was_alert_sent,
        "inverters": processed_inverters
    }

    park_ref.set(park_data, merge=True)

    # Αποθήκευση ημερήσιου ιστορικού (για γραφήματα & μηνιαίες συγκρίσεις)
    today_key = now_athens.strftime("%Y-%m-%d")
    db.collection("daily_logs").document(f"solis_{today_key}").set({
        "park_id": "solis_500kw",
        "date": today_key,
        "etoday_kwh": round(total_etoday_kwh, 2),
        "est_revenue_eur": round(total_etoday_kwh * 0.07, 2),
        "last_updated": now_athens.isoformat()
    }, merge=True)

    print(f"[{now_athens.strftime('%H:%M')}] Επιτυχής ενημέρωση Solis: {total_pac_kw:.2f} kW | Σήμερα: {total_etoday_kwh:.1f} kWh | Online: {online_count}/{len(processed_inverters)}")

if __name__ == "__main__":
    main()