#!/usr/bin/env python3
"""
KouVa Energy — Automated Telemetry & Market Sync Collector
Συλλέγει δεδομένα από:
  1. SolisCloud API (500 kW — KOUTSOKOSTAS STAVROS)
  2. SolarEdge v2 API (9.9 kWp — Οικιακό Φ/Β Στέγης) με OAuth2 & εξοικονόμηση credits
  3. EnExGroup / ENTSO-E (Τιμές DAM Αγοράς Επόμενης Ημέρας)
και αποστέλλει ειδοποιήσεις & ημερήσια αναφορά παραγωγής στο Telegram.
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

TZ_GR = ZoneInfo("Europe/Athens")

# ==============================================================================
# ENVIRONMENT VARIABLES (Από GitHub Secrets / monitor.yml)
# ==============================================================================
SOLIS_API_URL = os.getenv("SOLIS_API_URL", "https://www.soliscloud.com:13333").rstrip("/")
SOLIS_KEY_ID = os.getenv("SOLIS_KEY_ID", "").strip()
SOLIS_KEY_SECRET = os.getenv("SOLIS_KEY_SECRET", "").strip()

SOLAREDGE_CLIENT_ID = os.getenv("SOLAREDGE_CLIENT_ID", "11d6ec1d-a5f5-46dd-a5b4-774e151b6e68").strip()
SOLAREDGE_CLIENT_SECRET = os.getenv("SOLAREDGE_CLIENT_SECRET", "").strip()
SOLAREDGE_REFRESH_TOKEN = os.getenv("SOLAREDGE_REFRESH_TOKEN", "").strip()
SOLAREDGE_SITE_ID = os.getenv("SOLAREDGE_SITE_ID", "18760").strip()

FIREBASE_SERVICE_ACCOUNT = os.getenv("FIREBASE_SERVICE_ACCOUNT", "").strip()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


# ==============================================================================
# FIREBASE INIT
# ==============================================================================
def init_firestore():
    if not FIREBASE_SERVICE_ACCOUNT:
        raise RuntimeError("Λείπει το FIREBASE_SERVICE_ACCOUNT secret!")
    cred_dict = json.loads(FIREBASE_SERVICE_ACCOUNT)
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(cred_dict))
    return firestore.client()


# ==============================================================================
# TELEGRAM HELPER (Επιστρέφει True ΜΟΝΟ αν σταλεί όντως HTTP 200)
# ==============================================================================
def send_telegram_message(text: str) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("[TELEGRAM] Παράλειψη αποστολής (λείπουν TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID).", flush=True)
        return False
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
            return False
        print("[TELEGRAM] Το μήνυμα στάλθηκε επιτυχώς.", flush=True)
        return True
    except Exception as e:
        print(f"[TELEGRAM] Εξαίρεση: {e}", flush=True)
        return False


# ==============================================================================
# 1. SOLISCLOUD API COLLECTOR
# ==============================================================================
def solis_signed_post(endpoint: str, body: dict) -> dict:
    body_str = json.dumps(body, separators=(",", ":"))
    content_md5 = base64.b64encode(hashlib.md5(body_str.encode("utf-8")).digest()).decode("utf-8")
    date_str = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    content_type = "application/json"
    sign_str = f"POST\n{content_md5}\n{content_type}\n{date_str}\n{endpoint}"
    signature = base64.b64encode(
        hmac.new(SOLIS_KEY_SECRET.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")

    headers = {
        "Content-MD5": content_md5,
        "Content-Type": content_type,
        "Date": date_str,
        "Authorization": f"API {SOLIS_KEY_ID}:{signature}",
    }
    r = requests.post(f"{SOLIS_API_URL}{endpoint}", data=body_str, headers=headers, timeout=20)
    r.raise_for_status()
    return r.json()


def fetch_solis_data(db) -> dict | None:
    if not SOLIS_KEY_ID or not SOLIS_KEY_SECRET:
        print("[SOLIS] Παράλειψη (λείπουν SOLIS_KEY_ID / SOLIS_KEY_SECRET).", flush=True)
        return None
    try:
        resp = solis_signed_post("/v1/api/inverterList", {"pageNo": 1, "pageSize": 20})
        records = (resp.get("data") or {}).get("page", {}).get("records", [])
        if not records:
            print("[SOLIS] Δεν βρέθηκαν inverters στο inverterList.", flush=True)
            return None

        inverters = []
        total_pac_kw = 0.0
        total_etoday_kwh = 0.0
        total_emonth_kwh = 0.0
        online_count = 0

        # Φίλτρο αποκλειστικά για τα 5 ενεργά inverters (ZILLION - KOUTSOKOSTAS STAVROS)
        ALLOWED_SNS = {
            "118212232100007",
            "110212218310004",
            "110212219040011",
            "110212219040016",
            "110212214280015",
        }

        for rec in records:
            sn = str(rec.get("sn", "")).strip()
            if sn not in ALLOWED_SNS:
                continue

            state = int(rec.get("state", 0))
            is_online = state == 1
            if is_online:
                online_count += 1
            pac_kw = float(rec.get("pac", 0.0) or 0.0)
            etoday_kwh = float(rec.get("etoday", 0.0) or 0.0)
            emonth_kwh = float(rec.get("emonth", 0.0) or 0.0)
            temp_c = float(rec.get("inverterTemperature", 0.0) or 0.0)

            total_pac_kw += pac_kw
            total_etoday_kwh += etoday_kwh
            total_emonth_kwh += emonth_kwh

            inverters.append({
                "sn": str(rec.get("sn", "")),
                "name": str(rec.get("stationName", "Solis")),
                "online": is_online,
                "pac_kw": round(pac_kw, 2),
                "etoday_kwh": round(etoday_kwh, 2),
                "emonth_kwh": round(emonth_kwh, 2),
                "temp_c": round(temp_c, 1),
            })

        now_gr = dt.datetime.now(TZ_GR)
        payload = {
            "online_inverters": online_count,
            "total_inverters": len(inverters),
            "total_pac_kw": round(total_pac_kw, 2),
            "total_etoday_kwh": round(total_etoday_kwh, 2),
            "total_emonth_kwh": round(total_emonth_kwh, 2),
            "inverters": inverters,
            "updated_at": now_gr.isoformat(),
        }
        db.collection("parks").document("solis_500kw").set(payload, merge=True)
        print(f"[SOLIS] Ενημερώθηκε επιτυχώς: {total_pac_kw:.2f} kW | {online_count}/{len(inverters)} online", flush=True)
        return payload
    except Exception as e:
        print(f"[SOLIS] Σφάλμα ανάκτησης: {e}", flush=True)
        return None


# ==============================================================================
# 2. SOLAREDGE v2 API (OAuth2 + Credit Saver)
# ==============================================================================
def get_solaredge_access_token(db) -> str | None:
    if not SOLAREDGE_CLIENT_SECRET:
        return None

    secret_ref = db.collection("secrets").document("solaredge_oauth")
    secret_snap = secret_ref.get()
    saved = secret_snap.to_dict() if secret_snap.exists else {}
    refresh_token = saved.get("refresh_token") or SOLAREDGE_REFRESH_TOKEN
    if not refresh_token:
        return None

    token_url = "https://monitoringapi.solaredge.com/v2/oauth2/token"
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    try:
        r = requests.post(token_url, data=payload, auth=(SOLAREDGE_CLIENT_ID, SOLAREDGE_CLIENT_SECRET), timeout=20)
        if r.status_code != 200:
            print(f"[SOLAREDGE] OAuth2 refresh HTTP {r.status_code}: {r.text[:200]}", flush=True)
            return None
        data = r.json()
        new_rt = data.get("refresh_token")
        if new_rt and new_rt != refresh_token:
            secret_ref.set({"refresh_token": new_rt, "updated_at": dt.datetime.now(TZ_GR).isoformat()}, merge=True)
        return data.get("access_token")
    except Exception as e:
        print(f"[SOLAREDGE] OAuth2 εξαίρεση: {e}", flush=True)
        return None


def fetch_solaredge_data(db) -> dict | None:
    doc_ref = db.collection("parks").document("solaredge_home")
    prev_snap = doc_ref.get()
    prev_data = prev_snap.to_dict() if prev_snap.exists else {}

    now_gr = dt.datetime.now(TZ_GR)
    # Εξοικονόμηση credits: εκτός ηλιοφάνειας (πριν τις 08:00 ή μετά τις 18:59) δεν σπαταλάμε κλήσεις
    if prev_data and (now_gr.hour < 8 or now_gr.hour > 18):
        print("[SOLAREDGE] Νυχτερινή αναμονή — διατηρούνται τα αποθηκευμένα δεδομένα.", flush=True)
        return prev_data

    # Ενημέρωση το πολύ 1 φορά την ώρα
    last_upd = prev_data.get("updated_at")
    if last_upd:
        try:
            last_dt = dt.datetime.fromisoformat(last_upd)
            if (now_gr - last_dt).total_seconds() < 3500:
                print("[SOLAREDGE] Πρόσφατη ενημέρωση (<1h) — skip για εξοικονόμηση credits.", flush=True)
                return prev_data
        except Exception:
            pass

    access_token = get_solaredge_access_token(db)
    if not access_token:
        print("[SOLAREDGE] Δεν υπάρχει έγκυρο access_token — διατηρούνται τα παλιά δεδομένα.", flush=True)
        return prev_data

    headers = {"Authorization": f"Bearer {access_token}"}
    base_url = f"https://monitoringapi.solaredge.com/v2/sites/{SOLAREDGE_SITE_ID}"

    try:
        # 1. Overview (τρέχουσα ισχύς)
        r_ov = requests.get(f"{base_url}/overview", headers=headers, timeout=15)
        if r_ov.status_code == 429:
            print("[SOLAREDGE] API paused/limit (HTTP 429) — διατηρούνται τα παλιά δεδομένα.", flush=True)
            return prev_data
        if r_ov.status_code != 200:
            print(f"[SOLAREDGE] /overview HTTP {r_ov.status_code} — διατηρούνται τα παλιά δεδομένα.", flush=True)
            return prev_data

        ov_json = r_ov.json()
        prod_total = (ov_json.get("production") or {}).get("total")
        current_power_kw = round((float(prod_total) / 1000.0), 2) if prod_total is not None else float(prev_data.get("current_power_kw", 0.0))

        # 2. Ημερήσια δεδομένα τρέχοντος μήνα (1 κλήση)
        month_start = now_gr.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        month_end = now_gr.replace(hour=23, minute=59, second=59, microsecond=0).isoformat()
        r_day = requests.get(
            f"{base_url}/energy",
            headers=headers,
            params={"from": month_start, "to": month_end, "resolution": "DAY"},
            timeout=15,
        )
        if r_day.status_code != 200:
            print(f"[SOLAREDGE] /energy DAY HTTP {r_day.status_code} — διατηρούνται τα παλιά δεδομένα.", flush=True)
            return prev_data

        day_vals = r_day.json().get("values") or []
        daily_list = []
        month_kwh = 0.0
        today_kwh = 0.0
        today_str = now_gr.strftime("%Y-%m-%d")

        for item in day_vals:
            ts = str(item.get("timestamp", ""))[:10]
            val_wh = item.get("value")
            val_kwh = round(float(val_wh) / 1000.0, 2) if val_wh is not None else 0.0
            daily_list.append({"date": ts, "kwh": val_kwh})
            month_kwh += val_kwh
            if ts == today_str:
                today_kwh = val_kwh

        # Διατήρηση υπάρχοντος ιστορικού (2012+) από το Firestore
        history = dict(prev_data.get("history") or {})
        history["daily"] = daily_list

        payload = {
            "current_power_kw": current_power_kw,
            "today_kwh": round(today_kwh, 2),
            "month_kwh": round(month_kwh, 2),
            "year_kwh": prev_data.get("year_kwh", 0.0),
            "lifetime_mwh": prev_data.get("lifetime_mwh", 0.0),
            "history": history,
            "updated_at": now_gr.isoformat(),
        }
        doc_ref.set(payload, merge=True)
        print(f"[SOLAREDGE] Ενημερώθηκε επιτυχώς (v2): {current_power_kw:.2f} kW | Σήμερα {today_kwh:.2f} kWh", flush=True)
        return payload
    except Exception as e:
        print(f"[SOLAREDGE] Σφάλμα ανάκτησης (διατηρούνται τα παλιά δεδομένα): {e}", flush=True)
        return prev_data


# ==============================================================================
# 3. ENEXGROUP / ENTSO-E DAY-AHEAD PRICES
# ==============================================================================
def fetch_enex_day(date_str: str) -> dict | None:
    try:
        r = requests.get(f"https://henex-alert.pages.dev/api/prices?date={date_str}", timeout=15)
        if r.status_code == 200:
            data = r.json()
            if data.get("ok") and len(data.get("slots", [])) >= 20:
                slots = [
                    {
                        "ts": s["timestamp"],
                        "time": s["time"],
                        "hour": s["hour"],
                        "mcp": float(s["mcp_mwh"]),
                        "isPark": bool(s["is_park_hours"]),
                    }
                    for s in data["slots"]
                ]
                return {"date": date_str, "source": data.get("source", "EnEx Group"), "slots": slots}
    except Exception:
        pass
    return None


def sync_enex_prices_and_notify(db):
    now_gr = dt.datetime.now(TZ_GR)
    today_str = now_gr.strftime("%Y-%m-%d")
    tomorrow_str = (now_gr + dt.timedelta(days=1)).strftime("%Y-%m-%d")

    doc_ref = db.collection("market_prices").document("gr_dam")
    snap = doc_ref.get()
    prev = snap.to_dict() if snap.exists else {}

    today_payload = fetch_enex_day(today_str)
    tomorrow_payload = fetch_enex_day(tomorrow_str)

    update_data = {}
    if today_payload:
        update_data["today"] = today_payload
    if tomorrow_payload:
        update_data["tomorrow"] = tomorrow_payload
    if update_data:
        update_data["updated_at"] = now_gr.isoformat()
        doc_ref.set(update_data, merge=True)

    today_slots = len((today_payload or prev.get("today") or {}).get("slots", []))
    tomorrow_slots = len((tomorrow_payload or prev.get("tomorrow") or {}).get("slots", []))
    print(f"[ENEX] Firestore ενημερώθηκε | Σήμερα: {today_slots} slots | Αύριο: {tomorrow_slots} slots", flush=True)

    # Ειδοποίηση για τις αυριανές τιμές (1 φορά την ημέρα, μόλις βγουν)
    if not tomorrow_payload or prev.get("last_notified_tomorrow") == tomorrow_str:
        return

    slots = tomorrow_payload["slots"]
    park_slots = [s for s in slots if s.get("isPark")] or slots
    avg_mwh = sum(s["mcp"] for s in park_slots) / len(park_slots)
    min_slot = min(park_slots, key=lambda s: s["mcp"])
    max_slot = max(park_slots, key=lambda s: s["mcp"])
    slot_hours = 0.25 if (len(slots) >= 2 and (slots[1]["ts"] - slots[0]["ts"]) == 900) else 1.0
    neg_slots = [s for s in park_slots if s["mcp"] < 0]
    zero_slots = [s for s in park_slots if s["mcp"] == 0]
    neg_h = len(neg_slots) * slot_hours
    zero_h = len(zero_slots) * slot_hours

    header = f"⚡ <b>Τιμές Αγοράς Αύριο ({tomorrow_str})</b>\n"
    if neg_h > 0 or zero_h > 0:
        summary = f"🚨 <b>Αρνητικές: {neg_h:.2f} ώρες | Μηδενικές: {zero_h:.2f} ώρες</b>\n"
        details_list = ", ".join(s["time"] for s in sorted(neg_slots + zero_slots, key=lambda x: x["ts"])[:12])
        details = f"• Ώρες: {details_list}\n\n"
    else:
        summary = "✅ Καμία αρνητική ή μηδενική τιμή (06:00–20:59).\n\n"
        details = ""

    stats_txt = (
        f"📊 <b>Στατιστικά Πάρκου (06:00–20:59):</b>\n"
        f"• Μέση τιμή: <b>{avg_mwh / 1000.0:.4f} €/kWh</b> ({avg_mwh:.2f} €/MWh)\n"
        f"• Χαμηλότερη: <b>{min_slot['mcp'] / 1000.0:.4f} €/kWh</b> ({min_slot['time']})\n"
        f"• Υψηλότερη: <b>{max_slot['mcp'] / 1000.0:.4f} €/kWh</b> ({max_slot['time']})\n"
        f"• Πηγή: {tomorrow_payload.get('source', 'EnEx Group')}"
    )

    if send_telegram_message(header + summary + details + stats_txt):
        doc_ref.set({"last_notified_tomorrow": tomorrow_str}, merge=True)


# ==============================================================================
# 4. DAILY PRODUCTION SUMMARY (TELEGRAM 18:00+)
# ==============================================================================
def send_daily_production_summary(db, solis_payload: dict | None, se_payload: dict | None):
    now_gr = dt.datetime.now(TZ_GR)
    if now_gr.hour < 18:
        return

    today_key = now_gr.strftime("%Y-%m-%d")
    summary_ref = db.collection("alerts_state").document("daily_summary")
    snap = summary_ref.get()
    if snap.exists and (snap.to_dict() or {}).get("last_sent_date") == today_key:
        print(f"[TELEGRAM SUMMARY] Skip (έχει ήδη σταλεί για {today_key}).", flush=True)
        return

    lines = [f"☀️ <b>Ημερήσια Αναφορά Παραγωγής ({today_key})</b>\n"]

    if solis_payload:
        s_today = float(solis_payload.get("total_etoday_kwh", 0.0))
        s_month = float(solis_payload.get("total_emonth_kwh", 0.0)) / 1000.0
        lines.append(
            f"🏭 <b>Solis 500 kW (KOUTSOKOSTAS)</b>\n"
            f"• Σήμερα: <b>{s_today:.1f} kWh</b> (~{s_today * 0.07:.2f} €)\n"
            f"• Μήνας: <b>{s_month:.2f} MWh</b>\n"
            f"• Inverters: {solis_payload.get('online_inverters', 0)}/{solis_payload.get('total_inverters', 5)} online\n"
        )

    if se_payload:
        se_today = float(se_payload.get("today_kwh", 0.0))
        se_month = float(se_payload.get("month_kwh", 0.0))
        lines.append(
            f"🏠 <b>Στέγη 9,9 kWp (SolarEdge)</b>\n"
            f"• Σήμερα: <b>{se_today:.2f} kWh</b> (~{se_today * 0.295:.2f} €)\n"
            f"• Μήνας: <b>{se_month:.1f} kWh</b>\n"
        )

    lines.append("— <i>KouVa Energy Command Center</i>")
    if send_telegram_message("\n".join(lines)):
        summary_ref.set({"last_sent_date": today_key, "sent_at": now_gr.isoformat()}, merge=True)
        print(f"[TELEGRAM] Στάλθηκε η ημερήσια σύνοψη παραγωγής ({today_key}).", flush=True)


# ==============================================================================
# MAIN
# ==============================================================================
def main():
    print("=== KouVa Energy Sync Started ===", flush=True)
    db = init_firestore()
    solis_payload = fetch_solis_data(db)
    se_payload = fetch_solaredge_data(db)
    sync_enex_prices_and_notify(db)
    send_daily_production_summary(db, solis_payload, se_payload)
    print("=== KouVa Energy Sync Finished ===", flush=True)


if __name__ == "__main__":
    main()
