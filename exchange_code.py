#!/usr/bin/env python3
"""
KouVa Energy — One-time SolarEdge v2 OAuth2 Code Exchange (από GitHub Actions / κινητό)
Ανταλλάσσει το authorization code με refresh_token και το αποθηκεύει αυτόματα στο Firestore.
"""

import os
import json
import datetime as dt
from zoneinfo import ZoneInfo
import requests
import firebase_admin
from firebase_admin import credentials, firestore

TZ_GR = ZoneInfo("Europe/Athens")
CLIENT_ID = os.getenv("SOLAREDGE_CLIENT_ID", "11d6ec1d-a5f5-46dd-a5b4-774e151b6e68").strip()
CLIENT_SECRET = os.getenv("SOLAREDGE_CLIENT_SECRET", "").strip()
REDIRECT_URI = "https://stavros84gr.github.io/solar-1mw-monitor/"
AUTH_CODE = "8jyi8PEOPznDiJNvQTZH0vfDwmcVz5FA"
TOKEN_URL = "https://monitoringapi.solaredge.com/v2/oauth2/token"
FIREBASE_SERVICE_ACCOUNT = os.getenv("FIREBASE_SERVICE_ACCOUNT", "").strip()


def init_firestore():
    cred_dict = json.loads(FIREBASE_SERVICE_ACCOUNT)
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(cred_dict))
    return firestore.client()


def main():
    if not CLIENT_SECRET:
        print("❌ Λείπει το SOLAREDGE_CLIENT_SECRET!")
        return

    payload = {
        "grant_type": "authorization_code",
        "code": AUTH_CODE,
        "redirect_uri": REDIRECT_URI,
    }

    for label, kwargs in [
        ("Basic Auth", dict(data=payload, auth=(CLIENT_ID, CLIENT_SECRET))),
        ("Form Body", dict(data={**payload, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET})),
    ]:
        try:
            r = requests.post(TOKEN_URL, timeout=20, **kwargs)
            print(f"[{label}] HTTP {r.status_code}")
            if r.status_code == 200:
                data = r.json()
                rt = data.get("refresh_token")
                if rt:
                    db = init_firestore()
                    db.collection("secrets").document("solaredge_oauth").set(
                        {
                            "refresh_token": rt,
                            "updated_at": dt.datetime.now(TZ_GR).isoformat(),
                        },
                        merge=True,
                    )
                    print("✅ ΕΠΙΤΥΧΙΑ! Το refresh_token αποθηκεύτηκε αυτόματα στο Firestore (secrets/solaredge_oauth).")
                    return
                else:
                    print(f"⚠️ HTTP 200 αλλά χωρίς refresh_token: {data}")
            else:
                print(f"   Απάντηση: {r.text[:300]}")
        except Exception as e:
            print(f"   Σφάλμα ({label}): {e}")


if __name__ == "__main__":
    main()
