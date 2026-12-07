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
MOCK_MODE = os.getenv("MOCK_MODE", "false").strip().lower() == "true"

SOLIS_API_URL = os.getenv("SOLIS_API_URL", "https://www.soliscloud.com:13333").strip().rstrip("/")
SOLIS_KEY_ID = os.getenv("SOLIS_KEY_ID", "").strip()
SOLIS_KEY_SECRET = os.getenv("SOLIS_KEY_SECRET", "").strip()
ACTIVE_FILTER_KEYWORD = "ZILLION"

SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
ALERT_TO_EMAIL = os.getenv("ALERT_TO_EMAIL", "").strip()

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

def solis_request(endpoint: str, payload: dict, retries: int = 3) -> dict:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            body_str = json.dumps(payload, separators=(',', ':'))
            md5_hash = hashlib.md5(body_str.encode('utf-8')).digest()
            content_md5 = base64.b64encode(md5_hash).decode('utf-8')
            
            gmt_date = datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S GMT')
            content_type = "application/json"
            
            string_to_sign = f"POST\n{content_md5}\n{content_type}\n{gmt_date}\n{endpoint}"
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
            
            url = f"{SOLIS_API_URL}{endpoint}"
            response = requests.post(url, data=body_str, headers=headers, timeout=25)
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code} από {url}: {response.text}")
            
            data = response.json()
            if not data.get("success") or data.get("data") is None:
                raise RuntimeError(f"Solis API Error ({endpoint}): {json.dumps(data, ensure_ascii=False)}")
            return data
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.2 * attempt)
    raise last_err

def pick_float(d: dict, keys: list, default: float = 0.0) -> float:
    for k in keys:
        if k in d and d[k] is not None and d[k] != "":
            try:
                return float(d[k])
            except (ValueError, TypeError):
                continue
    return default

def get_inverter_detail(inv_id: str, inv_sn: str) -> dict:
    try:
        payload = {}
        if inv_id:
            payload["id"] = str(inv_id)
        if inv_sn:
            payload["sn"] = str(inv_sn)
        res = solis_request("/v1/api/inverterDetail", payload, retries=3)
        return res.get("data") or {}
    except Exception as e:
        print(f"Προειδοποίηση inverterDetail ({inv_sn}): {e}")
        return {}

def normalize_solis_energy_kwh(record: dict, keys: list) -> float:
    val = pick_float(record, keys)
    unit_str = str(record.get("energyStr") or record.get("eTodayStr") or record.get("eMonthStr") or "").strip()
    if unit_str == "MWh" and val < 500:
        return val * 1000.0
    if unit_str == "GWh":
        return val * 1000000.0
    return val

# --- ΙΣΤΟΡΙΚΑ ΣΤΑΤΙΣΤΙΚΑ ΑΘΡΟΙΖΟΝΤΑΣ ΑΠΟ ΤΑ 5 ΕΝΕΡΓΑ INVERTERS ---
def get_inverters_history(inverters: list, station_id: str, now_athens: datetime) -> dict:
    daily_map = {}
    monthly_map = {}
    yearly_list = []

    month_str = now_athens.strftime("%Y-%m")
    year_str = now_athens.strftime("%Y")

    for idx, inv in enumerate(inverters):
        inv_id = str(inv.get("id", ""))
        inv_sn = str(inv.get("sn", ""))
        if not inv_sn and not inv_id:
            continue

        # 1. Ημερήσια παραγωγή τρέχοντος μήνα (/v1/api/inverterMonth με month: YYYY-MM)
        try:
            time.sleep(0.5)
            r_month = solis_request("/v1/api/inverterMonth", {
                "id": inv_id,
                "sn": inv_sn,
                "money": "EUR",
                "month": month_str,
                "timeZone": 2
            }, retries=2)
            rows = r_month.get("data") or []
            if isinstance(rows, dict):
                rows = rows.get("records", [])
            if idx == 0:
                print(f"Sample inverterMonth ({inv_sn}): {len(rows)} μέρες", rows[:2] if rows else "ΚΕΝΟ")
            for r in rows:
                d_key = str(r.get("dateStr") or r.get("date") or "")
                val = normalize_solis_energy_kwh(r, ["energy", "eToday", "dayEnergy"])
                if d_key:
                    daily_map[d_key] = daily_map.get(d_key, 0.0) + val
        except Exception as e:
            print(f"Προειδοποίηση inverterMonth ({inv_sn}): {e}")

        # 2. Μηνιαία παραγωγή τρέχοντος έτους (/v1/api/inverterYear με year: YYYY)
        try:
            time.sleep(0.5)
            r_year = solis_request("/v1/api/inverterYear", {
                "id": inv_id,
                "sn": inv_sn,
                "money": "EUR",
                "year": year_str,
                "timeZone": 2
            }, retries=2)
            rows = r_year.get("data") or []
            if isinstance(rows, dict):
                rows = rows.get("records", [])
            if idx == 0:
                print(f"Sample inverterYear ({inv_sn}): {len(rows)} μήνες", rows[:2] if rows else "ΚΕΝΟ")
            for r in rows:
                m_key = str(r.get("dateStr") or r.get("date") or "")
                val = normalize_solis_energy_kwh(r, ["energy", "eMonth", "monthEnergy"])
                if m_key:
                    monthly_map[m_key] = monthly_map.get(m_key, 0.0) + val
        except Exception as e:
            print(f"Προειδοποίηση inverterYear ({inv_sn}): {e}")

    # 3. Ετήσια παραγωγή όλων των ετών (/v1/api/inverterAll για κάθε ενεργό inverter)
    yearly_map = {}
    for idx, inv in enumerate(inverters):
        inv_id = str(inv.get("id", ""))
        inv_sn = str(inv.get("sn", ""))
        if not inv_sn and not inv_id:
            continue
        try:
            time.sleep(0.5)
            r_all = solis_request("/v1/api/inverterAll", {
                "id": inv_id,
                "sn": inv_sn,
                "money": "EUR",
                "timeZone": 2
            }, retries=2)
            rows = r_all.get("data") or []
            if isinstance(rows, dict):
                rows = rows.get("records", [])
            if idx == 0:
                print(f"Sample inverterAll ({inv_sn}): {len(rows)} έτη", rows[:3] if rows else "ΚΕΝΟ")
            for r in rows:
                y_key = str(r.get("dateStr") or r.get("date") or r.get("year") or "")[:4]
                val = normalize_solis_energy_kwh(r, ["energy", "eYear", "yearEnergy"])
                if y_key:
                    yearly_map[y_key] = yearly_map.get(y_key, 0.0) + val
        except Exception as e:
            print(f"Προειδοποίηση inverterAll ({inv_sn}): {e}")

    yearly_list = [{"year": k, "kwh": round(yearly_map[k], 1)} for k in sorted(yearly_map.keys())]

    history = {
        "daily": [{"date": k, "kwh": round(daily_map[k], 1)} for k in sorted(daily_map.keys())],
        "monthly": [{"month": k, "kwh": round(monthly_map[k], 1)} for k in sorted(monthly_map.keys())],
        "yearly": yearly_list,
    }
    print(f"Ιστορικό Solis: {len(history['daily'])} μέρες, {len(history['monthly'])} μήνες, {len(history['yearly'])} έτη.")
    return history

def get_solis_data(now_athens: datetime):
    if MOCK_MODE:
        now_ms = int(time.time() * 1000)
        return [
            {"sn": "105B60_INV1", "stationName": "ZILLION - KOUTSOKOSTAS STAVROS 1", "state": 1, "pac": 68.4, "eToday": 412.5, "eMonth": 4920.0, "inverterTemperature": 38.2, "dataTimestamp": now_ms},
        ], {}, {"daily": [], "monthly": [], "yearly": []}

    stations_res = solis_request("/v1/api/userStationList", {"pageNo": 1, "pageSize": 20})
    station_records = stations_res.get("data", {}).get("page", {}).get("records", [])

    inv_payload = {"pageNo": 1, "pageSize": 50}
    target_station = {}
    station_id = ""
    if station_records:
        target_station = next(
            (s for s in station_records if "koutsokostas" in str(s.get("stationName", "")).lower() or "zillion" in str(s.get("stationName", "")).lower()),
            station_records[0]
        )
        station_id = str(target_station.get("id", ""))
        inv_payload["stationId"] = station_id

    time.sleep(0.5)
    res = solis_request("/v1/api/inverterList", inv_payload)
    records = res.get("data", {}).get("page", {}).get("records", [])

    active_inverters = [
        inv for inv in records
        if ACTIVE_FILTER_KEYWORD.lower() in str(inv.get("stationName", "")).lower()
        or ACTIVE_FILTER_KEYWORD.lower() in str(inv.get("inverterName", "")).lower()
        or ACTIVE_FILTER_KEYWORD.lower() in str(inv.get("collectorName", "")).lower()
    ]
    final_list = active_inverters if active_inverters else records

    enriched_list = []
    for inv in final_list:
        time.sleep(0.45)
        detail = get_inverter_detail(inv.get("id", ""), inv.get("sn", ""))
        enriched_list.append({**inv, **detail})

    history = get_inverters_history(final_list, station_id, now_athens)
    return enriched_list, target_station, history

def send_email_alert(subject: str, body: str):
    if not (SMTP_EMAIL and SMTP_PASSWORD and ALERT_TO_EMAIL):
        print(f"[ALERT LOG - Χωρίς SMTP]: {subject}\n{body}")
        return

    recipients = [email.strip() for email in ALERT_TO_EMAIL.split(",") if email.strip()]

    msg = MIMEMultipart()
    msg["From"] = SMTP_EMAIL
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.attach(MIMEText(body, "plain", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(SMTP_EMAIL, SMTP_PASSWORD)
        server.sendmail(SMTP_EMAIL, recipients, msg.as_string())
    print(f"Email alert εστάλη σε {len(recipients)} παραλήπτες: {subject}")

def is_daylight_hours(dt_athens: datetime) -> bool:
    month = dt_athens.month
    hour = dt_athens.hour + dt_athens.minute / 60.0
    if month in [11, 12, 1, 2]:
        return 8.5 <= hour <= 16.75
    elif month in [3, 4, 9, 10]:
        return 8.0 <= hour <= 18.5
    else:
        return 7.5 <= hour <= 20.0

def main():
    db = init_firebase()
    now_athens = datetime.now(ZoneInfo("Europe/Athens"))
    now_ms = int(time.time() * 1000)

    inverters_raw, station_info, history = get_solis_data(now_athens)
    
    processed_inverters = []
    total_pac_kw = 0.0
    total_etoday_kwh = 0.0
    total_emonth_kwh = 0.0
    online_count = 0

    for inv in inverters_raw:
        state = int(inv.get("state", 2))
        last_ts = int(inv.get("dataTimestamp", 0))
        minutes_since_update = (now_ms - last_ts) / 60000.0 if last_ts else 999
        
        is_online = (state == 1) and (minutes_since_update <= 20)
        if is_online:
            online_count += 1

        raw_pac = pick_float(inv, ["pac"]) if is_online else 0.0
        pac = (raw_pac / 1000.0) if (raw_pac > 500 or str(inv.get("pacStr", "")).strip() == "W") else raw_pac

        e_today = pick_float(inv, ["eToday", "etoday", "dayEnergy", "todayEnergy"])
        if str(inv.get("eTodayStr", inv.get("dayEnergyStr", ""))).strip() == "MWh":
            e_today *= 1000.0

        e_month = pick_float(inv, ["eMonth", "emonth", "monthEnergy"])
        if str(inv.get("eMonthStr", inv.get("monthEnergyStr", ""))).strip() == "MWh":
            e_month *= 1000.0

        temp_c = pick_float(inv, ["inverterTemperature", "temperature", "temp", "moduleTemp"])
        
        v_ac1 = pick_float(inv, ["uAc1", "uab", "ua"])
        v_ac2 = pick_float(inv, ["uAc2", "ubc", "ub"])
        v_ac3 = pick_float(inv, ["uAc3", "uca", "uc"])
        dc_pac = pick_float(inv, ["dcPac"])
        if dc_pac > 500 or str(inv.get("dcPacStr", "")).strip() == "W":
            dc_pac /= 1000.0

        total_pac_kw += pac
        total_etoday_kwh += e_today
        total_emonth_kwh += e_month

        processed_inverters.append({
            "sn": inv.get("sn", ""),
            "name": inv.get("inverterName") or inv.get("stationName") or inv.get("sn", ""),
            "online": is_online,
            "state_code": state,
            "pac_kw": round(pac, 2),
            "dc_pac_kw": round(dc_pac, 2),
            "etoday_kwh": round(e_today, 2),
            "emonth_kwh": round(e_month, 2),
            "temp_c": round(temp_c, 1),
            "vac": [round(v_ac1, 1), round(v_ac2, 1), round(v_ac3, 1)],
            "minutes_since_update": round(minutes_since_update, 1)
        })

    if total_etoday_kwh == 0 and station_info:
        st_today = pick_float(station_info, ["dayEnergy", "eToday", "etoday"])
        if str(station_info.get("dayEnergyStr", "")).strip() == "MWh":
            st_today *= 1000.0
        total_etoday_kwh = st_today

    if total_emonth_kwh == 0 and station_info:
        st_month = pick_float(station_info, ["monthEnergy", "eMonth", "emonth"])
        if str(station_info.get("monthEnergyStr", "")).strip() == "MWh":
            st_month *= 1000.0
        total_emonth_kwh = st_month

    park_ref = db.collection("parks").document("solis_500kw")
    prev_doc = park_ref.get().to_dict() or {}
    was_alert_sent = prev_doc.get("outage_alert_sent", False)

    daylight = is_daylight_hours(now_athens)
    all_offline = (len(processed_inverters) > 0) and (online_count == 0)

    if daylight and all_offline:
        if not was_alert_sent:
            send_email_alert(
                subject="🚨 ΕΠΕΙΓΟΝ: Διακοπή ρεύματος / Πτώση ασφάλειας — KOUTSOKOSTAS STAVROS (Solis 500 kW)",
                body=(
                    f"Ώρα ελέγχου: {now_athens.strftime('%d/%m/%Y %H:%M')}\n\n"
                    f"Πάρκο: KOUTSOKOSTAS STAVROS (Solis 500 kW)\n"
                    f"Και τα {len(processed_inverters)} ενεργά inverters εμφανίζονται εκτός σύνδεσης (Offline) εν ώρα ηλιοφάνειας.\n"
                    f"Πιθανή πτώση της γενικής ασφάλειας AC στον Υ/Σ (έχει κοπεί και το router/internet).\n\n"
                    f"Τελευταία καταγεγραμμένη ημερήσια παραγωγή: {round(total_etoday_kwh, 1)} kWh."
                )
            )
            was_alert_sent = True
    elif online_count > 0 and was_alert_sent:
        send_email_alert(
            subject="✅ ΑΠΟΚΑΤΑΣΤΑΣΗ: Επανήλθε η επικοινωνία — KOUTSOKOSTAS STAVROS (Solis 500 kW)",
            body=(
                f"Ώρα ελέγχου: {now_athens.strftime('%d/%m/%Y %H:%M')}\n\n"
                f"Πάρκο: KOUTSOKOSTAS STAVROS (Solis 500 kW)\n"
                f"Επανήλθαν {online_count}/{len(processed_inverters)} inverters.\n"
                f"Τρέχουσα ισχύς: {round(total_pac_kw, 2)} kW."
            )
        )
        was_alert_sent = False

    park_data = {
        "park_id": "solis_500kw",
        "name": "KOUTSOKOSTAS STAVROS — Solis (500 kW)",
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
        "inverters": processed_inverters,
        "history": history
    }

    park_ref.set(park_data, merge=True)

    today_key = now_athens.strftime("%Y-%m-%d")
    db.collection("daily_logs").document(f"solis_{today_key}").set({
        "park_id": "solis_500kw",
        "park_name": "KOUTSOKOSTAS STAVROS",
        "date": today_key,
        "etoday_kwh": round(total_etoday_kwh, 2),
        "est_revenue_eur": round(total_etoday_kwh * 0.07, 2),
        "last_updated": now_athens.isoformat()
    }, merge=True)

    print(f"[{now_athens.strftime('%H:%M')}] Επιτυχής ενημέρωση KOUTSOKOSTAS STAVROS (Solis): {total_pac_kw:.2f} kW | Σήμερα: {total_etoday_kwh:.1f} kWh | Μήνας: {total_emonth_kwh/1000:.2f} MWh | Online: {online_count}/{len(processed_inverters)}")

if __name__ == "__main__":
    main()
