#!/usr/bin/env python3
"""
Prof. Dr. M. Ali Akcayol duyuru sayfasını takip eder ve yeni duyuru
(özellikle BM311 Bilgisayar Mimarisi vize notları) eklendiğinde
Telegram üzerinden bildirim gönderir.

Harici paket gerektirmez (sadece Python standart kütüphanesi).
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

TARGET_URL = "https://bigdata.gazi.edu.tr/akcayol/duyuru.htm"
STATE_FILE = Path(__file__).resolve().parent / "state.json"

COURSE_KEYWORDS = (
    "mimari",
    "bm311",
    "bm 311",
    "bm-311",
    "architecture",
)

EXAM_KEYWORDS = (
    "vize",
    "ara sinav",
    "arasinav",
    "not",
    "sonuc",
    "midterm",
    "sinav",
)

TR_CHAR_MAP = str.maketrans(
    {
        "İ": "i",
        "I": "i",
        "ı": "i",
        "Ğ": "g",
        "ğ": "g",
        "Ü": "u",
        "ü": "u",
        "Ş": "s",
        "ş": "s",
        "Ö": "o",
        "ö": "o",
        "Ç": "c",
        "ç": "c",
    }
)


def normalize_tr(text: str) -> str:
    """Türkçe karakterleri normalize edip küçük harfe çevirir."""
    normalized = text.translate(TR_CHAR_MAP).lower()
    return re.sub(r"\s+", " ", normalized).strip()


def clean_text(raw: str) -> str:
    """Satır içindeki madde işareti ve fazla boşlukları temizler."""
    return re.sub(r"[\s\u00a0\u2022]+", " ", raw).strip()


class AnnouncementParser(HTMLParser):
    """duyuru.htm içindeki table.table-ozgecmis duyuru satırlarını ayrıştırır."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.in_target_table = False
        self.table_depth = 0
        self.in_tr = False
        self.in_td = False
        self.has_td = False
        self.current_texts: list[str] = []
        self.current_links: list[str] = []
        self.items: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if tag == "table":
            if self.in_target_table:
                self.table_depth += 1
            else:
                classes = attr_map.get("class", "").split()
                if "table-ozgecmis" in classes:
                    self.in_target_table = True
                    self.table_depth = 1
            return

        if not self.in_target_table:
            return

        if tag == "tr":
            self.in_tr = True
            self.in_td = False
            self.has_td = False
            self.current_texts = []
            self.current_links = []
        elif tag == "td" and self.in_tr:
            self.in_td = True
            self.has_td = True
        elif tag == "a" and self.in_td:
            href = attr_map.get("href", "").strip()
            if href:
                self.current_links.append(urllib.parse.urljoin(self.base_url, href))
        elif tag == "br" and self.in_td:
            self.current_texts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()

        if tag == "table" and self.in_target_table:
            self.table_depth -= 1
            if self.table_depth <= 0:
                self.in_target_table = False
                self.table_depth = 0
            return

        if not self.in_target_table:
            return

        if tag == "td" and self.in_td:
            self.in_td = False
            self.current_texts.append(" ")
        elif tag == "tr" and self.in_tr:
            if self.has_td:
                text = clean_text("".join(self.current_texts))
                url = self.current_links[0] if self.current_links else ""
                if text or url:
                    self.items.append({"text": text, "url": url})
            self.in_tr = False
            self.in_td = False
            self.has_td = False
            self.current_texts = []
            self.current_links = []

    def handle_data(self, data: str) -> None:
        if self.in_target_table and self.in_td:
            self.current_texts.append(data)


def fetch_page(url: str, retries: int = 3, timeout: int = 20) -> str:
    """Sayfayı indirir ve iso-8859-9 / windows-1254 olarak çözer."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
            # Sayfa meta etiketi charset=iso-8859-9; windows-1254 bunun üst kümesidir.
            return raw_bytes.decode("windows-1254", errors="replace")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            print(f"[Uyarı] Deneme {attempt}/{retries} başarısız: {exc}", file=sys.stderr)
            if attempt < retries:
                time.sleep(attempt * 2)

    raise RuntimeError(f"Sayfa indirilemedi ({url}): {last_error}")


def parse_announcements(html_content: str, base_url: str) -> list[dict[str, str]]:
    parser = AnnouncementParser(base_url)
    parser.feed(html_content)
    parser.close()
    return parser.items


def item_key(item: dict[str, str]) -> str:
    return f"{item['text']}||{item['url']}"


def classify_item(item: dict[str, str]) -> str:
    """Duyurunun önem derecesini belirler: urgent, course, general."""
    haystack = normalize_tr(f"{item['text']} {item['url']}")
    has_course = any(kw in haystack for kw in COURSE_KEYWORDS)
    has_exam = any(kw in haystack for kw in EXAM_KEYWORDS)

    if has_course and has_exam:
        return "urgent"
    if has_course:
        return "course"
    return "general"


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"seen": [], "last_checked_utc": None}
    with STATE_FILE.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_state(seen_keys: list[str]) -> None:
    payload = {
        "seen": seen_keys,
        "last_checked_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with STATE_FILE.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")


def send_telegram(message: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    raw_chat_ids = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if not token or not raw_chat_ids:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID ortam değişkenleri tanımlı olmalı."
        )

    chat_ids = [cid.strip() for cid in raw_chat_ids.split(",") if cid.strip()]
    if not chat_ids:
        raise RuntimeError("Geçerli bir TELEGRAM_CHAT_ID bulunamadı.")

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    errors: list[str] = []

    for chat_id in chat_ids:
        body = json.dumps(
            {
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            api_url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                if not result.get("ok"):
                    errors.append(f"{chat_id}: Telegram API hatası: {result}")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            errors.append(f"{chat_id}: Telegram HTTP {exc.code}: {err_body}")

    if len(errors) == len(chat_ids):
        raise RuntimeError("; ".join(errors))
    if errors:
        print(f"[Uyarı] Bazı alıcılara gönderilemedi: {'; '.join(errors)}", file=sys.stderr)


def format_notification(item: dict[str, str], level: str) -> str:
    if level == "urgent":
        header = "🚨 <b>BİLGİSAYAR MİMARİSİ VİZE / NOT AÇIKLANDI!</b>"
    elif level == "course":
        header = "📢 <b>Bilgisayar Mimarisi (BM311) Yeni Duyuru!</b>"
    else:
        header = "🔔 <b>Hocanın Sayfasına Yeni Duyuru Eklendi</b>"

    safe_text = html.escape(item["text"] or "(Başlıksız duyuru)")
    lines = [header, "", f"📌 {safe_text}"]

    if item["url"]:
        safe_url = html.escape(item["url"], quote=True)
        lines.append(f'🔗 <a href="{safe_url}">Not / Duyuru Linkini Aç</a>')

    safe_page = html.escape(TARGET_URL, quote=True)
    lines.append(f'🌐 <a href="{safe_page}">Tüm Duyurular Sayfası</a>')
    return "\n".join(lines)


def main() -> int:
    test_mode = (
        "--test" in sys.argv
        or os.environ.get("TEST_NOTIFICATION", "").strip().lower() == "true"
    )
    only_matching = os.environ.get("ONLY_MATCHING", "false").strip().lower() == "true"

    print(f"[Bilgi] Sayfa kontrol ediliyor: {TARGET_URL}")
    html_content = fetch_page(TARGET_URL)
    items = parse_announcements(html_content, TARGET_URL)
    print(f"[Bilgi] Sayfada {len(items)} duyuru bulundu.")

    if not items:
        print("[Uyarı] Hiç duyuru ayrıştırılamadı; sayfa yapısı değişmiş olabilir.", file=sys.stderr)
        return 0

    if test_mode:
        preview = "\n".join(f"• {html.escape(i['text'])}" for i in items[:5])
        msg = (
            "✅ <b>Test Bildirimi Başarılı!</b>\n\n"
            "Bilgisayar Mimarisi vize takip botu sorunsuz çalışıyor.\n"
            f"Şu an duyuru sayfasında <b>{len(items)}</b> duyuru görünüyor:\n\n"
            f"{preview}\n\n"
            f'🌐 <a href="{html.escape(TARGET_URL, quote=True)}">Duyurular Sayfası</a>'
        )
        send_telegram(msg)
        print("[Bilgi] Test bildirimi Telegram'a gönderildi.")
        return 0

    state = load_state()
    seen_list: list[str] = list(state.get("seen", []))
    seen_set = set(seen_list)

    new_items = [item for item in items if item_key(item) not in seen_set]
    if not new_items:
        print("[Bilgi] Yeni duyuru yok.")
        return 0

    print(f"[Bilgi] {len(new_items)} yeni duyuru tespit edildi!")
    notified_keys: list[str] = []

    for item in new_items:
        level = classify_item(item)
        key = item_key(item)
        should_notify = (not only_matching) or (level in {"urgent", "course"})

        if should_notify:
            msg = format_notification(item, level)
            send_telegram(msg)
            print(f"[Bilgi] Telegram bildirimi gönderildi ({level}): {item['text']}")
        else:
            print(f"[Bilgi] Filtre nedeniyle atlandı ({level}): {item['text']}")

        notified_keys.append(key)

    # Sadece bildirimler başarıyla gönderildikten sonra state.json'ı güncelle
    updated_seen = seen_list + [k for k in notified_keys if k not in seen_set]
    save_state(updated_seen)
    print("[Bilgi] state.json güncellendi.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
