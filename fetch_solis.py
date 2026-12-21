#!/usr/bin/env python3
"""
KouVa Energy — Solar Command Center Data Fetcher
Ανακτά δεδομένα από:
1. SolisCloud API (Πάρκο KOUTSOKOSTAS STAVROS 499.8 kWp)
2. SolarEdge API (Οικιακό Φ/Β Στέγης 9.9 kWp)
3. EnExGroup / ENTSO-E GR DAM (Τιμές Αγοράς Επόμενης Ημέρας — Σήμερα & Αύριο)
Αποθηκεύει τα δεδομένα στο Firebase Firestore και στέλνει ειδοποιήσεις στο Telegram.
"""

import os
import json
import time
import hmac
import hashlib
import base64
import datetime as dt
from zoneinfo import ZoneInfo
import requests
import firebase_admin
from firebase_admin import credentials, firestore

# ==============================================================================
# ΡΥΘΜΙΣΕΙΣ & ENVIRONMENT SECRETS
# ==============================================================================
TZ_GR = ZoneInfo("Europe/Athens")

# SolisCloud Credentials
SOLIS_API_URL = os.getenv("SOLIS_API_URL", "https://www.soliscloud.com:13333").rstrip("/")
SOLIS_KEY_ID = os.getenv("SOLIS_KEY_ID", "").strip()
SOLIS_KEY_SECRET = os.getenv("SOLIS_KEY_SECRET", "").strip()
SOLIS_PLANT_ID = os.getenv("SOLIS_PLANT_ID", "").strip()

# SolarEdge Credentials
SOLAREDGE_API_KEY = os.getenv("SOLAREDGE_API_KEY", "").strip()
SOLAREDGE_SITE_ID = os.getenv("SOLAREDGE_SITE_ID", "18760").strip()
SOLAREDGE_CLIENT_ID = os.getenv("SOLAREDGE_CLIENT_ID", "").strip()
SOLAREDGE_CLIENT_SECRET = os.getenv("SOLAREDGE_CLIENT_SECRET", "").strip()
SOLAREDGE_REFRESH_TOKEN = os.getenv("SOLAREDGE_REFRESH_TOKEN", "").strip()

# Telegram Credentials
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# Firebase Service Account JSON
FIREBASE_SERVICE_ACCOUNT = os.getenv("FIREBASE_SERVICE_ACCOUNT", "").strip()


# ==============================================================================
# ΑΡΧΙΚΟΠΟΙΗΣΗ FIREBASE
# ==============================================================================
def init_firestore():
    if not FIREBASE_SERVICE_ACCOUNT:
        raise RuntimeError("Λείπει το secret FIREBASE_SERVICE_ACCOUNT!")
    cred_dict = json.loads(FIREBASE_SERVICE_ACCOUNT)
    if not firebase_admin._apps:
        cred = credentials.Certificate(cred_dict)
        firebase_admin.initialize_app(cred)
    return firestore.client()


# ==============================================================================
# TELEGRAM HELPER
# ==============================================================================
def send_telegram_message(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TELEGRAM] Παράλειψη αποστολής (λείπουν TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID).", flush=True)
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code != 200:
            print(f"[TELEGRAM] Σφάλμα HTTP {r.status_code}: {r.text}", flush=True)
        else:
            print("[TELEGRAM] Το μήνυμα στάλθηκε επιτυχώς.", flush=True)
    except Exception as e:
        print(f"[TELEGRAM] Εξαίρεση: {e}", flush=True)


# ==============================================================================
# 1. SOLISCLOUD API CLIENT
# ==============================================================================
def solis_post(endpoint: str, body_dict: dict) -> dict:
    if not (SOLIS_KEY_ID and SOLIS_KEY_SECRET):
        raise RuntimeError("Λείπουν SOLIS_KEY_ID / SOLIS_KEY_SECRET")

    body_str = json.dumps(body_dict, separators=(",", ":"))
    content_md5 = base64.b64encode(hashlib.md5(body_str.encode("utf-8")).digest()).decode("utf-8")
    content_type = "application/json"
    gmt_date = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")

    sign_str = f"POST\n{content_md5}\n{content_type}\n{gmt_date}\n{endpoint}"
    signature = base64.b64encode(
        hmac.new(SOLIS_KEY_SECRET.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")

    headers = {
        "Content-Type": content_type,
        "Content-MD5": content_md5,
        "Date": gmt_date,
        "Authorization": f"API {SOLIS_KEY_ID}:{signature}",
    }

    url = f"{SOLIS_API_URL}{endpoint}"
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(url, data=body_str.encode("utf-8"), headers=headers, timeout=45)
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.RequestException as e:
            last_err = e
            print(f"[SOLIS] Προσπάθεια {attempt + 1}/2 απέτυχε ({endpoint}): {e}", flush=True)
            if attempt == 0:
                time.sleep(3)
    raise last_err


def fetch_solis_data(db):
    if not (SOLIS_KEY_ID and SOLIS_KEY_SECRET):
        print("[SOLIS] Παράλειψη (δεν έχουν οριστεί κλειδιά Solis).", flush=True)
        return None

    now_gr = dt.datetime.now(TZ_GR)
    plant_id = SOLIS_PLANT_ID

    if not plant_id:
        res_list = solis_post("/v1/api/userStationList", {"pageNo": 1, "pageSize": 20})
        records = res_list.get("data", {}).get("page", {}).get("records", [])
        if not records:
            print("[SOLIS] Δεν βρέθηκαν σταθμοί στον λογαριασμό.", flush=True)
            return None
        plant_id = str(records[0].get("id"))

    inv_res = solis_post("/v1/api/inverterList", {"pageNo": 1, "pageSize": 50, "stationId": plant_id})
    inv_records = inv_res.get("data", {}).get("page", {}).get("records", [])

    inverters = []
    total_pac_kw = 0.0
    total_etoday_kwh = 0.0
    total_emonth_kwh = 0.0
    online_count = 0

    for item in inv_records:
        sn = str(item.get("sn", ""))
        name = str(item.get("stationName") or item.get("name") or f"Inverter {sn[-3:]}")
        state = int(item.get("state", 0))
        is_online = (state == 1)
        if is_online:
            online_count += 1

        pac_raw = float(item.get("pac", 0) or 0)
        pac_unit = str(item.get("pacStr", "kW")).lower()
        pac_kw = (pac_raw / 1000.0 if pac_unit == "w" else pac_raw) if is_online else 0.0

        etoday_raw = float(item.get("etoday", 0) or 0)
        etoday_unit = str(item.get("etodayStr", "kWh")).lower()
        etoday_kwh = etoday_raw * 1000.0 if etoday_unit == "mwh" else etoday_raw

        emonth_raw = float(item.get("emonth", 0) or 0)
        emonth_unit = str(item.get("emonthStr", "kWh")).lower()
        emonth_kwh = emonth_raw * 1000.0 if emonth_unit == "mwh" else emonth_raw

        temp_c = float(item.get("inverterTemperature", 0) or 0) if is_online else 0.0

        total_pac_kw += pac_kw
        total_etoday_kwh += etoday_kwh
        total_emonth_kwh += emonth_kwh

        inverters.append({
            "sn": sn,
            "name": name,
            "online": is_online,
            "state": state,
            "pac_kw": round(pac_kw, 2),
            "etoday_kwh": round(etoday_kwh, 2),
            "emonth_kwh": round(emonth_kwh, 2),
            "temp_c": round(temp_c, 1),
        })

    if online_count == 0 and len(inverters) > 0:
        total_pac_kw = 0.0
        total_etoday_kwh = 0.0
        for inv in inverters:
            inv["pac_kw"] = 0.0
            inv["etoday_kwh"] = 0.0

    daily_hist = []
    monthly_hist = []
    yearly_hist = []

    try:
        month_str = now_gr.strftime("%Y-%m")
        d_res = solis_post("/v1/api/stationMonth", {"id": plant_id, "money": "EUR", "month": month_str, "timeZone": 2})
        for d in d_res.get("data", []) or []:
            date_val = str(d.get("dateStr") or d.get("timeStr") or "")
            kwh_val = float(d.get("energy", 0) or 0)
            if str(d.get("energyStr", "")).lower() == "mwh":
                kwh_val *= 1000.0
            if date_val:
                daily_hist.append({"date": date_val, "kwh": round(kwh_val, 1)})
    except Exception as e:
        print(f"[SOLIS] Σφάλμα stationMonth: {e}", flush=True)

    try:
        year_str = now_gr.strftime("%Y")
        m_res = solis_post("/v1/api/stationYear", {"id": plant_id, "money": "EUR", "year": year_str, "timeZone": 2})
        for m in m_res.get("data", []) or []:
            mo_val = str(m.get("dateStr") or m.get("timeStr") or "")
            kwh_val = float(m.get("energy", 0) or 0)
            if str(m.get("energyStr", "")).lower() == "mwh":
                kwh_val *= 1000.0
            if mo_val:
                monthly_hist.append({"month": mo_val, "kwh": round(kwh_val, 1)})
    except Exception as e:
        print(f"[SOLIS] Σφάλμα stationYear: {e}", flush=True)

    try:
        y_res = solis_post("/v1/api/stationAll", {"id": plant_id, "money": "EUR", "timeZone": 2})
        for y in y_res.get("data", []) or []:
            yr_val = str(y.get("dateStr") or y.get("timeStr") or "")
            kwh_val = float(y.get("energy", 0) or 0)
            if str(y.get("energyStr", "")).lower() == "mwh":
                kwh_val *= 1000.0
            if yr_val:
                yearly_hist.append({"year": yr_val, "kwh": round(kwh_val, 1)})
    except Exception as e:
        print(f"[SOLIS] Σφάλμα stationAll: {e}", flush=True)

    doc_ref = db.collection("parks").document("solis_500kw")
    prev_snap = doc_ref.get()
    prev_data = prev_snap.to_dict() if prev_snap.exists else {}
    monthly_by_year = dict(prev_data.get("history", {}).get("monthly_by_year", {}))

    for m_item in monthly_hist:
        parts = m_item["month"].split("-")
        if len(parts) == 2:
            yr_k, mo_k = parts[0], str(int(parts[1]))
            monthly_by_year.setdefault(yr_k, {})[mo_k] = m_item["kwh"]

    payload = {
        "plant_id": plant_id,
        "updated_at": now_gr.isoformat(),
        "total_pac_kw": round(total_pac_kw, 2),
        "total_etoday_kwh": round(total_etoday_kwh, 2),
        "total_emonth_kwh": round(total_emonth_kwh, 2),
        "online_inverters": online_count,
        "total_inverters": len(inverters),
        "inverters": inverters,
        "history": {
            "daily": daily_hist,
            "monthly": monthly_hist,
            "yearly": yearly_hist,
            "monthly_by_year": monthly_by_year,
        },
    }

    doc_ref.set(payload, merge=True)
    print(f"[SOLIS] Ενημερώθηκε επιτυχώς: {total_pac_kw:.2f} kW | {online_count}/{len(inverters)} online", flush=True)
    return payload, prev_data


# ==============================================================================
# 2. SOLAREDGE API CLIENT (HOME ROOFTOP 9.9 kWp — v2 OAuth2)
# ==============================================================================
def get_solaredge_v2_token(db) -> str | None:
    """Ανακτά/ανανεώνει OAuth2 Access Token για το SolarEdge v2 API."""
    if not (SOLAREDGE_CLIENT_ID and SOLAREDGE_CLIENT_SECRET):
        return None

    refresh_token = ""
    doc = db.collection("secrets").document("solaredge_oauth").get()
    if doc.exists:
        refresh_token = (doc.to_dict() or {}).get("refresh_token", "")
    if not refresh_token:
        refresh_token = SOLAREDGE_REFRESH_TOKEN

    if not refresh_token:
        print("[SOLAREDGE] Λείπει το SOLAREDGE_REFRESH_TOKEN (χρειάζεται OAuth2 Authorization Code 1 φορά).", flush=True)
        return None

    token_url = "https://monitoringapi.solaredge.com/v2/oauth2/token"
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    try:
        r = requests.post(
            token_url,
            data=payload,
            auth=(SOLAREDGE_CLIENT_ID, SOLAREDGE_CLIENT_SECRET),
            timeout=20,
        )
        if r.status_code == 200:
            tok_data = r.json()
            new_rt = tok_data.get("refresh_token")
            if new_rt:
                db.collection("secrets").document("solaredge_oauth").set(
                    {"refresh_token": new_rt, "updated_at": dt.datetime.now(TZ_GR).isoformat()},
                    merge=True,
                )
            return tok_data.get("access_token")
        print(f"[SOLAREDGE] Σφάλμα OAuth2 token: HTTP {r.status_code}: {r.text[:200]}", flush=True)
    except Exception as e:
        print(f"[SOLAREDGE] Σφάλμα OAuth2 token: {e}", flush=True)
    return None


def fetch_solaredge_data(db):
    access_token = None
    if not SOLAREDGE_API_KEY and SOLAREDGE_CLIENT_ID and SOLAREDGE_CLIENT_SECRET:
        access_token = get_solaredge_v2_token(db)

    if not (SOLAREDGE_API_KEY or access_token) or not SOLAREDGE_SITE_ID:
        print("[SOLAREDGE] Παράλειψη (λείπει SOLAREDGE_API_KEY ή OAuth2 token).", flush=True)
        return None

    now_gr = dt.datetime.now(TZ_GR)
    base_url = f"https://monitoringapi.solaredge.com/v2/sites/{SOLAREDGE_SITE_ID}"
    req_headers = (
        {"Authorization": f"Bearer {access_token}"}
        if access_token
        else {"X-API-Key": SOLAREDGE_API_KEY}
    )

    try:
        # 1) Στιγμιαία ισχύς & overview
        pac_kw = 0.0
        overview_today_kwh = 0.0
        live_resp = requests.get(f"{base_url}/overview", headers=req_headers, timeout=20)
        if live_resp.status_code == 200:
            live_data = live_resp.json()
            prod_total = (live_data.get("production") or {}).get("total")
            if prod_total is not None:
                overview_today_kwh = round(float(prod_total) / 1000.0, 2)
            pac_raw = (
                (live_data.get("power") or {}).get("current")
                if isinstance(live_data.get("power"), dict)
                else live_data.get("power")
            ) or (live_data.get("currentPower") or {}).get("power") or 0
            pac_kw = round(float(pac_raw) / 1000.0, 2)

        # 2) Ημερήσια παραγωγή τρέχοντος μήνα (v2 uses from / to / resolution)
        from_month = now_gr.replace(day=1).strftime("%Y-%m-%dT00:00:00+02:00")
        to_now = now_gr.strftime("%Y-%m-%dT23:59:59+02:00")
        end_today = now_gr.strftime("%Y-%m-%d")

        d_resp = requests.get(
            f"{base_url}/energy",
            params={"resolution": "DAY", "from": from_month, "to": to_now},
            headers=req_headers,
            timeout=20,
        )
        daily_list = []
        today_kwh = overview_today_kwh
        month_kwh = 0.0
        if d_resp.status_code == 200:
            d_json = d_resp.json()
            d_values = d_json.get("values") or d_json.get("energy", {}).get("values") or []
            for item in d_values:
                val = item.get("value")
                if val is not None:
                    kwh_v = round(float(val) / 1000.0, 2)
                    d_str = str(item.get("timestamp") or item.get("date") or "")[:10]
                    if d_str:
                        daily_list.append({"date": d_str, "kwh": kwh_v})
                        month_kwh += kwh_v
                        if d_str == end_today:
                            today_kwh = kwh_v
        else:
            print(f"[SOLAREDGE] v2 /energy (DAY) HTTP {d_resp.status_code}: {d_resp.text[:160]}", flush=True)

        # 3) Μηνιαία παραγωγή έτος-έτος (2012 -> τρέχον έτος) γιατί το v2 έχει όριο ανά κλήση
        monthly_current_year = []
        yearly_totals = {}
        monthly_by_year = {}
        cur_yr_str = now_gr.strftime("%Y")
        year_kwh = 0.0
        lifetime_mwh = 0.0

        for yr_int in range(2012, now_gr.year + 1):
            start_m = "10" if yr_int == 2012 else "01"
            yr_from = f"{yr_int}-{start_m}-01T00:00:00+02:00"
            if yr_int == now_gr.year:
                yr_to = now_gr.strftime("%Y-%m-%dT%H:%M:%S+02:00")
            else:
                yr_to = f"{yr_int}-12-31T23:59:59+02:00"

            # Μικρή παύση για αποφυγή rate-limit (HTTP 429) από SolarEdge v2
            time.sleep(1.2)
            m_resp = requests.get(
                f"{base_url}/energy",
                params={"resolution": "MONTH", "from": yr_from, "to": yr_to},
                headers=req_headers,
                timeout=20,
            )
            if m_resp.status_code == 429:
                print(f"[SOLAREDGE] Rate limit (429) στο {yr_int} — αναμονή 5s και επανάληψη...", flush=True)
                time.sleep(5)
                m_resp = requests.get(
                    f"{base_url}/energy",
                    params={"resolution": "MONTH", "from": yr_from, "to": yr_to},
                    headers=req_headers,
                    timeout=20,
                )
            if m_resp.status_code != 200 and yr_int == now_gr.year:
                # Fallback: δοκιμάζουμε μέχρι την αρχή της σημερινής ημέρας
                yr_to_alt = now_gr.strftime("%Y-%m-%dT00:00:00+02:00")
                m_resp = requests.get(
                    f"{base_url}/energy",
                    params={"resolution": "MONTH", "from": yr_from, "to": yr_to_alt},
                    headers=req_headers,
                    timeout=20,
                )
            m_values = []
            if m_resp.status_code == 200:
                m_json = m_resp.json()
                m_values = m_json.get("values") or m_json.get("energy", {}).get("values") or []
            else:
                print(f"[SOLAREDGE] v2 /energy (MONTH {yr_int}) HTTP {m_resp.status_code}: {m_resp.text[:140]}", flush=True)

            # Αν για το τρέχον έτος (2026) το MONTH απέτυχε ή ήρθε κενό, το φέρνουμε με DAY και το αθροίζουμε ανά μήνα
            if yr_int == now_gr.year and len(m_values) == 0:
                d_yr_resp = requests.get(
                    f"{base_url}/energy",
                    params={"resolution": "DAY", "from": yr_from, "to": yr_to},
                    headers=req_headers,
                    timeout=25,
                )
                if d_yr_resp.status_code == 200:
                    d_yr_json = d_yr_resp.json()
                    d_yr_vals = d_yr_json.get("values") or d_yr_json.get("energy", {}).get("values") or []
                    month_sums = {}
                    for item in d_yr_vals:
                        val = item.get("value")
                        if val is None:
                            continue
                        ym_k = str(item.get("timestamp") or item.get("date") or "")[:7]
                        if "-" in ym_k:
                            month_sums[ym_k] = month_sums.get(ym_k, 0.0) + float(val)
                    m_values = [{"timestamp": f"{ym_k}-01T00:00:00+02:00", "value": v} for ym_k, v in sorted(month_sums.items())]
                    print(f"[SOLAREDGE] Fallback DAY->MONTH για {yr_int}: {len(m_values)} μήνες", flush=True)

            for item in m_values:
                val = item.get("value")
                if val is None:
                    continue
                kwh_v = round(float(val) / 1000.0, 2)
                ym = str(item.get("timestamp") or item.get("date") or "")[:7]
                if "-" not in ym:
                    continue
                yr_k, mo_k = ym.split("-")
                mo_num = str(int(mo_k))
                monthly_by_year.setdefault(yr_k, {})[mo_num] = kwh_v
                yearly_totals[yr_k] = round(yearly_totals.get(yr_k, 0.0) + kwh_v, 1)
                lifetime_mwh += kwh_v / 1000.0
                if yr_k == cur_yr_str:
                    monthly_current_year.append({"month": ym, "kwh": kwh_v})
                    year_kwh += kwh_v

        # Αν για οποιονδήποτε λόγο ο τρέχων μήνας (2026-12) δεν περιέχεται στο MONTH, τον προσθέτουμε από το daily sum (419.5 kWh)
        cur_ym = now_gr.strftime("%Y-%m")
        if month_kwh > 0 and not any(x["month"] == cur_ym for x in monthly_current_year):
            monthly_current_year.append({"month": cur_ym, "kwh": round(month_kwh, 2)})
            monthly_by_year.setdefault(cur_yr_str, {})[str(now_gr.month)] = round(month_kwh, 2)
            yearly_totals[cur_yr_str] = round(yearly_totals.get(cur_yr_str, 0.0) + month_kwh, 1)
            year_kwh += month_kwh
            lifetime_mwh += month_kwh / 1000.0

        yearly_list = [{"year": y, "kwh": yearly_totals[y]} for y in sorted(yearly_totals.keys())]

        payload = {
            "site_id": SOLAREDGE_SITE_ID,
            "updated_at": now_gr.isoformat(),
            "current_power_kw": round(pac_kw, 2),
            "today_kwh": round(today_kwh, 2),
            "month_kwh": round(month_kwh, 2),
            "year_kwh": round(year_kwh, 2),
            "lifetime_mwh": round(lifetime_mwh, 2),
            "history": {
                "daily": daily_list,
                "monthly": monthly_current_year,
                "yearly": yearly_list,
                "monthly_by_year": monthly_by_year,
            },
        }

        db.collection("parks").document("solaredge_home").set(payload, merge=True)
        print(
            f"[SOLAREDGE] Ενημερώθηκε επιτυχώς (v2): {pac_kw:.2f} kW | Σήμερα {today_kwh:.2f} kWh | "
            f"Μήνας {month_kwh:.1f} kWh | Σύνολο {lifetime_mwh:.2f} MWh",
            flush=True,
        )
        return payload
    except Exception as e:
        print(f"[SOLAREDGE] Σφάλμα ανάκτησης: {e}", flush=True)
        return None


# ==============================================================================
# 3. ENEXGROUP / ENTSO-E GR DAM PRICES (ΣΗΜΕΡΑ & ΑΥΡΙΟ)
# ==============================================================================
def fetch_gr_dam_prices_for_date(target_date: dt.date) -> dict | None:
    date_str = target_date.strftime("%Y-%m-%d")

    try:
        r = requests.get(f"https://henex-alert.pages.dev/api/prices?date={date_str}", timeout=20)
        if r.status_code == 200:
            data = r.json()
            raw_slots = data.get("slots") or []
            if data.get("ok") and len(raw_slots) >= 20:
                slots = [
                    {
                        "ts": int(s["timestamp"]),
                        "time": s["time"],
                        "hour": int(s["hour"]),
                        "mcp": round(float(s["mcp_mwh"]), 2),
                        "isPark": bool(6 <= int(s["hour"]) <= 20),
                    }
                    for s in raw_slots
                ]
                slot_h = 0.25 if (len(slots) >= 2 and (slots[1]["ts"] - slots[0]["ts"]) == 900) else 1.0
                return {
                    "date": date_str,
                    "source": data.get("source") or "EnEx Group / ENTSO-E (GR)",
                    "slot_hours": slot_h,
                    "slots": slots,
                }
    except Exception as e:
        print(f"[ENEX] Σφάλμα henex-alert API ({date_str}): {e}", flush=True)

    try:
        prev_day = (target_date - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        next_day = (target_date + dt.timedelta(days=1)).strftime("%Y-%m-%d")
        api_url = f"https://api.energy-charts.info/price?bzn=GR&start={prev_day}T00:00Z&end={next_day}T23:59Z"
        r = requests.get(api_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=25)
        if r.status_code == 200:
            data = r.json()
            unix_seconds = data.get("unix_seconds") or []
            prices = data.get("price") or []
            slots = []
            for ts, p in zip(unix_seconds, prices):
                if p is None:
                    continue
                dt_gr = dt.datetime.fromtimestamp(ts, tz=TZ_GR)
                if dt_gr.strftime("%Y-%m-%d") == date_str:
                    slots.append({
                        "ts": int(ts),
                        "time": dt_gr.strftime("%H:%M"),
                        "hour": dt_gr.hour,
                        "mcp": round(float(p), 2),
                        "isPark": 6 <= dt_gr.hour <= 20,
                    })
            if len(slots) >= 20:
                slot_h = 0.25 if (len(slots) >= 2 and (slots[1]["ts"] - slots[0]["ts"]) == 900) else 1.0
                return {
                    "date": date_str,
                    "source": "ENTSO-E / Energy-Charts (GR DAM Live)",
                    "slot_hours": slot_h,
                    "slots": slots,
                }
    except Exception as e:
        print(f"[ENEX] Σφάλμα Energy-Charts API ({date_str}): {e}", flush=True)

    return None


def sync_enex_prices_and_notify(db):
    now_gr = dt.datetime.now(TZ_GR)
    today_date = now_gr.date()
    tomorrow_date = today_date + dt.timedelta(days=1)

    today_payload = fetch_gr_dam_prices_for_date(today_date)
    tomorrow_payload = fetch_gr_dam_prices_for_date(tomorrow_date)

    doc_ref = db.collection("market_prices").document("gr_dam")
    prev_snap = doc_ref.get()
    prev_data = prev_snap.to_dict() if prev_snap.exists else {}

    update_body = {
        "updated_at": now_gr.isoformat(),
    }
    if today_payload:
        update_body["today"] = today_payload
    if tomorrow_payload:
        update_body["tomorrow"] = tomorrow_payload
    else:
        update_body["tomorrow"] = {
            "date": tomorrow_date.strftime("%Y-%m-%d"),
            "source": "Pending",
            "slot_hours": 0.25,
            "slots": [],
        }

    doc_ref.set(update_body, merge=True)
    print(
        f"[ENEX] Firestore ενημερώθηκε | Σήμερα: {len(today_payload['slots']) if today_payload else 0} slots | "
        f"Αύριο: {len(tomorrow_payload['slots']) if tomorrow_payload else 0} slots",
        flush=True,
    )

    if now_gr.hour < 14 or (now_gr.hour == 14 and now_gr.minute < 15):
        return
    if not tomorrow_payload or len(tomorrow_payload.get("slots", [])) < 20:
        return

    tomorrow_str = tomorrow_date.strftime("%Y-%m-%d")
    if prev_data.get("last_notified_tomorrow") == tomorrow_str:
        return

    slots = tomorrow_payload["slots"]
    slot_h = float(tomorrow_payload.get("slot_hours", 0.25))
    park_slots = [s for s in slots if s.get("isPark")] or slots

    avg_mwh = sum(s["mcp"] for s in park_slots) / len(park_slots)
    min_slot = min(park_slots, key=lambda x: x["mcp"])
    max_slot = max(park_slots, key=lambda x: x["mcp"])

    neg_slots = [s for s in park_slots if s["mcp"] < 0]
    zero_slots = [s for s in park_slots if s["mcp"] == 0]
    neg_hours = len(neg_slots) * slot_h
    zero_hours = len(zero_slots) * slot_h

    if neg_hours > 0 or zero_hours > 0:
        header = f"🚨 <b>ΠΡΟΣΟΧΗ EnExGroup ({tomorrow_date.strftime('%d/%m/%Y')})</b>\n"
        summary = f"Εντοπίστηκαν <b>{neg_hours:.2f} ώρες αρνητικές</b> και <b>{zero_hours:.2f} ώρες μηδενικές</b> (06:00–20:59)!\n\n"
        details_lines = []
        for s in sorted(neg_slots + zero_slots, key=lambda x: x["ts"])[:16]:
            details_lines.append(f"• {s['time']} → <b>{s['mcp'] / 1000.0:.4f} €/kWh</b> ({s['mcp']:.2f} €/MWh)")
        details = "\n".join(details_lines) + "\n\n"
    else:
        header = f"⚡ <b>Τιμές Αγοράς EnExGroup ({tomorrow_date.strftime('%d/%m/%Y')})</b>\n"
        summary = "✅ Καμία αρνητική και καμία μηδενική τιμή στη ζώνη 06:00–20:59.\n\n"
        details = ""

    stats_txt = (
        f"📊 <b>Στατιστικά Πάρκου (06:00–20:59):</b>\n"
        f"• Μέση τιμή: <b>{avg_mwh / 1000.0:.4f} €/kWh</b> ({avg_mwh:.2f} €/MWh)\n"
        f"• Χαμηλότερη: <b>{min_slot['mcp'] / 1000.0:.4f} €/kWh</b> ({min_slot['time']})\n"
        f"• Υψηλότερη: <b>{max_slot['mcp'] / 1000.0:.4f} €/kWh</b> ({max_slot['time']})\n"
        f"• Πηγή: {tomorrow_payload.get('source', 'EnEx Group')}"
    )

    send_telegram_message(header + summary + details + stats_txt)
    doc_ref.set({"last_notified_tomorrow": tomorrow_str}, merge=True)


# ==============================================================================
# 4. SMART ALERTS FOR SOLIS PARK (OUTAGES & UNDERPERFORMANCE)
# ==============================================================================
def check_solis_alerts(db, solis_payload: dict, prev_data: dict):
    if not solis_payload:
        return

    now_gr = dt.datetime.now(TZ_GR)
    if not (8 <= now_gr.hour <= 17):
        return

    online = solis_payload.get("online_inverters", 0)
    total = solis_payload.get("total_inverters", 5)
    inverters = solis_payload.get("inverters", [])

    alert_ref = db.collection("alerts_state").document("solis_500kw")
    alert_snap = alert_ref.get()
    alert_state = alert_snap.to_dict() if alert_snap.exists else {}
    today_key = now_gr.strftime("%Y-%m-%d")

    if total > 0 and online == 0:
        if alert_state.get("last_outage_date") != today_key:
            send_telegram_message(
                f"🚨 <b>ΕΠΕΙΓΟΝ: Πιθανή Διακοπή Ρεύματος / Υ/Σ</b>\n"
                f"Πάρκο: <b>KOUTSOKOSTAS STAVROS (500 kW)</b>\n"
                f"Και τα {total} inverters εμφανίζονται <b>OFFLINE</b> στις {now_gr.strftime('%H:%M')}!"
            )
            alert_ref.set({"last_outage_date": today_key}, merge=True)
        return

    offline_invs = [i for i in inverters if not i.get("online")]
    if offline_invs:
        off_sns = ",".join(sorted(i["sn"][-3:] for i in offline_invs))
        sig = f"{today_key}_{off_sns}"
        if alert_state.get("last_inv_offline_sig") != sig:
            names = ", ".join(f"SN ...{i['sn'][-3:]}" for i in offline_invs)
            send_telegram_message(
                f"⚠️ <b>Σφάλμα Inverter (Solis 500 kW)</b>\n"
                f"Εκτός λειτουργίας: <b>{names}</b> ({online}/{total} online) στις {now_gr.strftime('%H:%M')}."
            )
            alert_ref.set({"last_inv_offline_sig": sig}, merge=True)


# ==============================================================================
# 5. DAILY PRODUCTION SUMMARY TO TELEGRAM (AFTER 18:00)
# ==============================================================================
def send_daily_production_summary(db, solis_payload: dict | None, se_payload: dict | None):
    now_gr = dt.datetime.now(TZ_GR)
    if now_gr.hour < 18:
        return

    today_key = now_gr.strftime("%Y-%m-%d")
    summary_ref = db.collection("alerts_state").document("daily_summary")
    summary_snap = summary_ref.get()
    summary_state = summary_snap.to_dict() if summary_snap.exists else {}

    if summary_state.get("last_sent_date") == today_key:
        return

    if not solis_payload and not se_payload:
        return

    lines = [
        f"☀️ <b>Ημερήσια Αναφορά Παραγωγής ({now_gr.strftime('%d/%m/%Y')})</b>",
        "",
    ]

    if solis_payload:
        s_today = float(solis_payload.get("total_etoday_kwh", 0) or 0)
        s_month_mwh = float(solis_payload.get("total_emonth_kwh", 0) or 0) / 1000.0
        s_online = int(solis_payload.get("online_inverters", 0) or 0)
        s_total = int(solis_payload.get("total_inverters", 5) or 5)
        s_eur = s_today * 0.07
        lines.extend([
            "🏭 <b>Solis 500 kW (KOUTSOKOSTAS):</b>",
            f"• Σήμερα: <b>{s_today:.1f} kWh</b> (~{s_eur:.2f} €)",
            f"• Μήνας: <b>{s_month_mwh:.2f} MWh</b>",
            f"• Inverters: {s_online}/{s_total} Online",
            "",
        ])

    if se_payload:
        se_today = float(se_payload.get("today_kwh", 0) or 0)
        se_month = float(se_payload.get("month_kwh", 0) or 0)
        se_eur = se_today * 0.295
        lines.extend([
            "🏠 <b>SolarEdge 9,9 kW (Στέγη):</b>",
            f"• Σήμερα: <b>{se_today:.2f} kWh</b> (~{se_eur:.2f} €)",
            f"• Μήνας: <b>{se_month:.1f} kWh</b>",
            "",
        ])

    lines.append("— <i>KouVa Energy Command Center</i>")
    send_telegram_message("\n".join(lines))
    summary_ref.set({"last_sent_date": today_key, "sent_at": now_gr.isoformat()}, merge=True)
    print(f"[TELEGRAM] Στάλθηκε η ημερήσια σύνοψη παραγωγής ({today_key}).", flush=True)


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
def main():
    print("=== KouVa Energy Sync Started ===", flush=True)
    db = init_firestore()

    solis_payload = None
    try:
        solis_res = fetch_solis_data(db)
        if solis_res:
            solis_payload, prev_solis = solis_res
            check_solis_alerts(db, solis_payload, prev_solis)
    except Exception as e:
        print(f"[SOLIS] Αδυναμία ανάκτησης σε αυτόν τον κύκλο (θα ξαναδοκιμάσει): {e}", flush=True)

    se_payload = fetch_solaredge_data(db)
    sync_enex_prices_and_notify(db)
    send_daily_production_summary(db, solis_payload, se_payload)

    print("=== KouVa Energy Sync Finished ===", flush=True)


if __name__ == "__main__":
    main()
