# ... existing code ...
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
# ... existing code ...
    stats_txt = (
        f"📊 <b>Στατιστικά Πάρκου (06:00–20:59):</b>\n"
        f"• Μέση τιμή: <b>{avg_mwh / 1000.0:.4f} €/kWh</b> ({avg_mwh:.2f} €/MWh)\n"
        f"• Χαμηλότερη: <b>{min_slot['mcp'] / 1000.0:.4f} €/kWh</b> ({min_slot['time']})\n"
        f"• Υψηλότερη: <b>{max_slot['mcp'] / 1000.0:.4f} €/kWh</b> ({max_slot['time']})\n"
        f"• Πηγή: {tomorrow_payload.get('source', 'EnEx Group')}"
    )

    if send_telegram_message(header + summary + details + stats_txt):
        doc_ref.set({"last_notified_tomorrow": tomorrow_str}, merge=True)
# ... existing code ...
    lines.append("— <i>KouVa Energy Command Center</i>")
    if send_telegram_message("\n".join(lines)):
        summary_ref.set({"last_sent_date": today_key, "sent_at": now_gr.isoformat()}, merge=True)
        print(f"[TELEGRAM] Στάλθηκε η ημερήσια σύνοψη παραγωγής ({today_key}).", flush=True)
# ... existing code ...
