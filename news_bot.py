import json
import os
import time
import feedparser
import requests

GEMINI_MAX_ATTEMPTS = 3

RSS_FEEDS = [
    "https://feeds.feedburner.com/TheHackersNews",
    "https://www.bleepingcomputer.com/feed/",
]

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
DISCORD_WEBHOOK_URL = os.environ["DISCORD_WEBHOOK_URL"]

def collect_items(limit=6):
    items = []
    for url in RSS_FEEDS:
        feed = feedparser.parse(url)
        for entry in feed.entries[:4]:
            items.append({
                "title": entry.get("title", "").strip(),
                "link": entry.get("link", "").strip(),
                "summary": entry.get("summary", "")[:400],
            })
    return items[:limit]

def summarize_with_gemini(items):
    endpoint = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-3.8-flash:generateContent?key={GEMINI_API_KEY}"
    )
    prompt = (
        "Συνόψισε τα παρακάτω άρθρα στα ελληνικά σε σύντομο daily digest για Discord. "
        "Για κάθε άρθρο γράψε 1-2 γραμμές και κράτα το link. Απέφυγε HTML tags.\n\n"
        + json.dumps(items, ensure_ascii=False)
    )
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    for attempt in range(GEMINI_MAX_ATTEMPTS):
        try:
            resp = requests.post(endpoint, json=payload, timeout=30)
        except requests.exceptions.RequestException:
            if attempt == GEMINI_MAX_ATTEMPTS - 1:
                return format_fallback_digest(items)
            time.sleep(2 ** attempt)
            continue

        if not resp.ok:
            print("Gemini error:", resp.status_code, resp.text)

        if resp.status_code == 429 or resp.status_code >= 500:
            if attempt == GEMINI_MAX_ATTEMPTS - 1:
                return format_fallback_digest(items)
            time.sleep(2 ** attempt)
            continue

        resp.raise_for_status()
        data = resp.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]

def format_fallback_digest(items):
    digest_items = []
    for item in items:
        title = item.get("title", "").strip()
        link = item.get("link", "").strip()
        digest_items.append(f"• {title}\n{link}" if title and link else f"• {title or link}")
    return "\n\n".join(digest_items)

def send_to_discord(text):
    chunks = [text[i:i + 1900] for i in range(0, len(text), 1900)]
    for idx, chunk in enumerate(chunks, 1):
        payload = {
            "username": "News Digest Bot",
            "embeds": [{
                "title": f"Daily News Digest (Part {idx})",
                "description": chunk,
                "color": 3447003,
            }],
        }
        r = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=15)
        r.raise_for_status()

if __name__ == "__main__":
    items = collect_items()
    if not items:
        raise SystemExit("No RSS items found.")
    digest = summarize_with_gemini(items)
    send_to_discord(digest)
