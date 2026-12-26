#!/usr/bin/env python3
"""
Мониторинг сбросов лимитов ChatGPT / Codex с уведомлениями в Telegram.
Работает без сторонних библиотек (Python 3.9+).

Режимы запуска:
  python reset_watcher.py --test   # проверить Telegram и доступность источников
  python reset_watcher.py --once   # одна проверка (для GitHub Actions / cron / планировщика)
  python reset_watcher.py --loop   # постоянный цикл на ПК или VPS
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ==================== НАСТРОЙКИ ====================
# Можно задать здесь, но лучше через переменные окружения / GitHub Secrets.
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()

# Необязательно: если есть Bearer Token из X Developer Portal,
# включится прямая проверка постов всех аккаунтов ниже (максимальная скорость).
X_BEARER_TOKEN = os.environ.get("X_BEARER_TOKEN", "").strip()

# Интервал проверки в режиме --loop (в секундах)
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "120"))

# Файл для хранения уже увиденных постов
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

# Часовой пояс для уведомлений (Ташкент, UTC+5)
LOCAL_TZ = timezone(timedelta(hours=5))

# Аккаунты X, которые могут объявлять сбросы (без @, можно дополнять)
TRACKED_X_ACCOUNTS = [
    "thsottiaux",   # Thibault Sottiaux (основной голос по сбросам)
    "OpenAI",       # официальный аккаунт OpenAI
    "OpenAIDevs",   # аккаунт для разработчиков
    "sama",         # Sam Altman
    "gdb",          # Greg Brockman
]
extra_accounts = os.environ.get("EXTRA_X_ACCOUNTS", "").strip()
if extra_accounts:
    for acc in extra_accounts.split(","):
        clean = acc.strip().lstrip("@")
        if clean and clean.lower() not in {a.lower() for a in TRACKED_X_ACCOUNTS}:
            TRACKED_X_ACCOUNTS.append(clean)

TRACKED_LOWER = {a.lower() for a in TRACKED_X_ACCOUNTS}

# Страницы трекеров, с которых вытягиваются ссылки на твиты о сбросах
TRACKER_URLS = [
    "https://opentherank.com/codex-reset/",
    "https://codexresettracker.com/",
    "https://costgoat.com/resets/codex",
    "https://resetalerts.com/codex-reset-almanac",
    "https://github.com/openai/codex/discussions/57348",
]

# RSS/Atom-ленты сообщества
COMMUNITY_RSS_FEEDS = [
    "https://www.reddit.com/r/codex/new/.rss",
]

# Необязательно: свои RSS-ленты через запятую (например, форум или RSS-мост для X)
EXTRA_RSS_FEEDS = [
    u.strip() for u in os.environ.get("EXTRA_RSS_FEEDS", "").split(",") if u.strip()
]

MAX_SEEN = 1000
REQUEST_TIMEOUT = 20

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
REDDIT_UA = "codex-reset-tg-watcher/1.0 (personal notification script)"

STATUS_RE = re.compile(
    r"https?://(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/(\d{15,22})",
    re.IGNORECASE,
)

RESET_WORD_RE = re.compile(r"\b(reset\w*|propagat\w*|banked|сброс\w*)\b", re.IGNORECASE)
PERSON_OR_OFFICIAL_RE = re.compile(
    r"\b(thsottiaux|tibo|thibault|openai|openaidevs|sama|altman|gdb|brockman)\b",
    re.IGNORECASE,
)
ANNOUNCE_PHRASE_RE = re.compile(
    r"(reset\s+(is\s+live|landed|landing|dropping|incoming|today|tomorrow|tonight|propagated)|"
    r"mostly\s+propagated|new\s+reset|second\s+reset|bonus\s+reset|banked\s+reset|"
    r"global\s+reset|free\s+reset|daily\s+reset|holiday\s+reset|christmas\s+reset|"
    r"just\s+reset|they\s+reset|he\s+reset|limits?\s+reset|quota\s+reset|codex\s+reset)",
    re.IGNORECASE,
)
QUESTION_SPAM_RE = re.compile(
    r"^\s*(when|any|anyone|is\s+there|will\s+there|did\s+anyone|where|why|how\s+long|does)\b.*\?",
    re.IGNORECASE,
)
EXTRA_FEED_FILTER_RE = re.compile(
    r"\b(reset\w*|quota|usage\s+limit|limits?|banked|propagat\w*|сброс\w*)\b",
    re.IGNORECASE,
)


# ==================== УТИЛИТЫ ====================
def now_str() -> str:
    return datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M")


def strip_html(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", " ", text or "")
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def truncate(text: str, limit: int = 350) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def http_get(url: str, headers: dict[str, str] | None = None) -> str:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": BROWSER_UA})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def extract_status_links(raw_text: str) -> dict[str, tuple[str, str]]:
    """Находит ссылки на твиты даже внутри JSON-скриптов Next.js/React."""
    normalized = (
        raw_text.replace("\\/", "/")
        .replace("\\u002f", "/")
        .replace("\\u002F", "/")
    )
    found: dict[str, tuple[str, str]] = {}
    for match in STATUS_RE.finditer(normalized):
        handle, status_id = match.group(1), match.group(2)
        if status_id not in found:
            found[status_id] = (handle, f"https://x.com/{handle}/status/{status_id}")
    return found


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {
            "startup_notified": False,
            "seeded_sources": [],
            "seen_tweets": [],
            "seen_rss": [],
        }
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        for key in ("seeded_sources", "seen_tweets", "seen_rss"):
            if not isinstance(data.get(key), list):
                data[key] = []
        data.setdefault("startup_notified", False)
        return data
    except (json.JSONDecodeError, OSError):
        return {
            "startup_notified": False,
            "seeded_sources": [],
            "seen_tweets": [],
            "seen_rss": [],
        }


def save_state(state: dict) -> None:
    state["seen_tweets"] = state["seen_tweets"][-MAX_SEEN:]
    state["seen_rss"] = state["seen_rss"][-MAX_SEEN:]
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def send_telegram(text_html: str) -> bool:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("Ошибка: задайте TG_BOT_TOKEN и TG_CHAT_ID.", file=sys.stderr)
        return False

    api_url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = json.dumps(
        {
            "chat_id": TG_CHAT_ID,
            "text": text_html[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        api_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not body.get("ok"):
                print(f"Telegram API вернул ошибку: {body}", file=sys.stderr)
                return False
            return True
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        print(f"Telegram HTTP {exc.code}: {detail}", file=sys.stderr)
        return False
    except Exception as exc:
        print(f"Ошибка отправки в Telegram: {exc}", file=sys.stderr)
        return False


def local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1].lower()


def parse_feed(xml_text: str) -> list[dict[str, str]]:
    """Универсальный парсер RSS 2.0 и Atom."""
    root = ET.fromstring(xml_text)
    entries: list[dict[str, str]] = []
    for elem in root.iter():
        kind = local_tag(elem.tag)
        if kind not in ("item", "entry"):
            continue
        item_id = ""
        title = ""
        link = ""
        raw_body = ""
        for child in elem:
            ctag = local_tag(child.tag)
            if ctag in ("guid", "id") and child.text:
                item_id = child.text.strip()
            elif ctag == "title" and child.text:
                title = child.text.strip()
            elif ctag == "link":
                href = child.attrib.get("href", "").strip()
                txt = (child.text or "").strip()
                if href and not link:
                    link = href
                elif txt and not link:
                    link = txt
            elif ctag in ("description", "summary", "content") and child.text:
                if len(child.text) > len(raw_body):
                    raw_body = child.text
        uid = item_id or link or title
        if uid:
            entries.append(
                {
                    "id": uid,
                    "title": strip_html(title),
                    "link": link,
                    "raw_body": raw_body,
                    "body": strip_html(raw_body),
                }
            )
    return entries


def is_relevant_community_post(title: str, body: str, has_x_link: bool) -> bool:
    combined = f"{title}\n{body}"
    if not RESET_WORD_RE.search(combined):
        return False
    if QUESTION_SPAM_RE.search(title) and not has_x_link:
        return False
    if has_x_link or PERSON_OR_OFFICIAL_RE.search(combined) or ANNOUNCE_PHRASE_RE.search(combined):
        return True
    return False


# ==================== ИСТОЧНИКИ ====================
def fetch_x_api() -> list[dict[str, str]]:
    """Прямой запрос в X API v2 (только если задан X_BEARER_TOKEN)."""
    authors_q = " OR ".join(f"from:{a}" for a in TRACKED_X_ACCOUNTS)
    query = f'({authors_q}) (reset OR quota OR "usage limit" OR limits OR banked OR propagated) -is:retweet'
    params = urllib.parse.urlencode(
        {
            "query": query,
            "max_results": "20",
            "tweet.fields": "created_at,author_id",
            "expansions": "author_id",
            "user.fields": "username",
        }
    )
    url = f"https://api.x.com/2/tweets/search/recent?{params}"
    raw = http_get(
        url,
        headers={
            "Authorization": f"Bearer {X_BEARER_TOKEN}",
            "User-Agent": BROWSER_UA,
        },
    )
    data = json.loads(raw)
    users = {
        u["id"]: u["username"]
        for u in data.get("includes", {}).get("users", [])
        if "id" in u and "username" in u
    }
    results = []
    for tw in data.get("data", []):
        tid = str(tw["id"])
        handle = users.get(tw.get("author_id", ""), "unknown")
        results.append(
            {
                "id": tid,
                "handle": handle,
                "url": f"https://x.com/{handle}/status/{tid}",
                "text": tw.get("text", ""),
                "created_at": tw.get("created_at", ""),
            }
        )
    return results


# ==================== ОСНОВНАЯ ПРОВЕРКА ====================
def run_check(test_mode: bool = False) -> None:
    state = load_state()
    seeded_sources = set(state["seeded_sources"])
    seen_tweets_set = set(state["seen_tweets"])
    seen_rss_set = set(state["seen_rss"])

    diagnostics: list[str] = []
    # Список (сообщение_html, tweet_ids_to_mark, rss_ids_to_mark)
    alerts: list[tuple[str, list[str], list[str]]] = []

    def mark_tweet_seen(tid: str) -> None:
        if tid not in seen_tweets_set:
            seen_tweets_set.add(tid)
            state["seen_tweets"].append(tid)

    def mark_rss_seen(rid: str) -> None:
        if rid not in seen_rss_set:
            seen_rss_set.add(rid)
            state["seen_rss"].append(rid)

    # 1. Прямой X API (если задан токен)
    if X_BEARER_TOKEN:
        skey = "x_api_v2"
        try:
            tweets = fetch_x_api()
            diagnostics.append(f"✅ X API v2: OK ({len(tweets)} постов)")
            if skey not in seeded_sources:
                for tw in tweets:
                    mark_tweet_seen(tw["id"])
                seeded_sources.add(skey)
            else:
                for tw in tweets:
                    if tw["id"] in seen_tweets_set:
                        continue
                    handle_esc = html.escape(tw["handle"])
                    text_esc = html.escape(truncate(tw["text"], 500))
                    url_esc = html.escape(tw["url"])
                    msg = (
                        f"🚨 <b>Сброс лимитов — @{handle_esc} (прямо из X)</b>\n"
                        f"{text_esc}\n\n"
                        f"🔗 <a href=\"{url_esc}\">Открыть пост в X</a>\n"
                        f"🕒 {now_str()} (Ташкент)"
                    )
                    alerts.append((msg, [tw["id"]], []))
        except Exception as exc:
            diagnostics.append(f"⚠️ X API v2: {html.escape(str(exc)[:120])}")

    # 2. Трекеры сбросов (ловят твиты Тибо И любых других авторов)
    for url in TRACKER_URLS:
        skey = f"tracker:{url}"
        domain = urllib.parse.urlparse(url).netloc
        try:
            page_html = http_get(url)
            links = extract_status_links(page_html)
            diagnostics.append(f"✅ {domain}: OK ({len(links)} ссылок на X)")
            if skey not in seeded_sources:
                for tid in links:
                    mark_tweet_seen(tid)
                seeded_sources.add(skey)
            else:
                new_items = [
                    (tid, handle, turl)
                    for tid, (handle, turl) in links.items()
                    if tid not in seen_tweets_set
                ]
                if len(new_items) == 1:
                    tid, handle, turl = new_items[0]
                    is_known = handle.lower() in TRACKED_LOWER
                    badge = (
                        "🚨 <b>Новый пост о сбросе</b>"
                        if is_known
                        else "🔔 <b>Новая ссылка на сброс (проверьте автора)</b>"
                    )
                    msg = (
                        f"{badge}\n"
                        f"Автор: <b>@{html.escape(handle)}</b>\n"
                        f"Источник: {html.escape(domain)}\n\n"
                        f"🔗 <a href=\"{html.escape(turl)}\">Открыть пост в X</a>\n"
                        f"🧭 <a href=\"{html.escape(url)}\">Открыть трекер</a>\n"
                        f"🕒 {now_str()} (Ташкент)"
                    )
                    alerts.append((msg, [tid], []))
                elif len(new_items) > 1:
                    # Если за раз появилось сразу несколько ссылок — отправляем одной сводкой
                    lines = []
                    for tid, handle, turl in new_items[:8]:
                        mark = "🚨" if handle.lower() in TRACKED_LOWER else "🔔"
                        lines.append(
                            f"{mark} <a href=\"{html.escape(turl)}\">@{html.escape(handle)}/status/{tid}</a>"
                        )
                    more = f"\n…и ещё {len(new_items) - 8}" if len(new_items) > 8 else ""
                    msg = (
                        f"🚨 <b>Новые ссылки о сбросе ({len(new_items)})</b>\n"
                        f"Источник: {html.escape(domain)}\n\n"
                        + "\n".join(lines)
                        + more
                        + f"\n\n🧭 <a href=\"{html.escape(url)}\">Открыть трекер</a>\n"
                        f"🕒 {now_str()} (Ташкент)"
                    )
                    all_tids = [tid for tid, _, _ in new_items]
                    alerts.append((msg, all_tids, []))
        except Exception as exc:
            diagnostics.append(f"⚠️ {domain}: {html.escape(str(exc)[:100])}")

    # 3. RSS-лента r/codex (подстраховка, если сброс анонсировал кто-то новый)
    for url in COMMUNITY_RSS_FEEDS:
        skey = f"rss:{url}"
        domain = urllib.parse.urlparse(url).netloc
        try:
            raw_xml = http_get(url, headers={"User-Agent": REDDIT_UA})
            entries = parse_feed(raw_xml)
            diagnostics.append(f"✅ {domain} (r/codex): OK ({len(entries)} постов)")
            if skey not in seeded_sources:
                for ent in entries:
                    mark_rss_seen(ent["id"])
                    for tid in extract_status_links(ent["raw_body"] + " " + ent["link"]):
                        mark_tweet_seen(tid)
                seeded_sources.add(skey)
            else:
                for ent in entries:
                    if ent["id"] in seen_rss_set:
                        continue
                    x_links = extract_status_links(ent["raw_body"] + " " + ent["link"])
                    # Отбрасываем твиты, о которых уже уведомили через трекер
                    fresh_x = {
                        tid: val for tid, val in x_links.items() if tid not in seen_tweets_set
                    }
                    if x_links and not fresh_x:
                        mark_rss_seen(ent["id"])
                        continue
                    if not is_relevant_community_post(ent["title"], ent["body"], bool(fresh_x)):
                        mark_rss_seen(ent["id"])
                        continue
                    extra_links = ""
                    if fresh_x:
                        first_handle, first_url = next(iter(fresh_x.values()))
                        extra_links = (
                            f"\n🐦 <a href=\"{html.escape(first_url)}\">"
                            f"Пост @{html.escape(first_handle)} в X</a>"
                        )
                    snippet = truncate(ent["body"], 280)
                    snippet_line = f"\n{html.escape(snippet)}" if snippet else ""
                    msg = (
                        f"💬 <b>Сигнал о сбросе в r/codex</b>\n"
                        f"<b>{html.escape(ent['title'])}</b>"
                        f"{snippet_line}\n"
                        f"{extra_links}\n"
                        f"🔗 <a href=\"{html.escape(ent['link'])}\">Открыть тред</a>\n"
                        f"🕒 {now_str()} (Ташкент)"
                    )
                    alerts.append((msg, list(fresh_x.keys()), [ent["id"]]))
        except Exception as exc:
            diagnostics.append(f"⚠️ {domain} (r/codex): {html.escape(str(exc)[:100])}")

    # 4. Дополнительные пользовательские RSS-ленты (если заданы)
    for url in EXTRA_RSS_FEEDS:
        skey = f"extra_rss:{url}"
        domain = urllib.parse.urlparse(url).netloc or url
        try:
            raw_xml = http_get(url)
            entries = parse_feed(raw_xml)
            diagnostics.append(f"✅ {domain} (RSS): OK ({len(entries)} записей)")
            if skey not in seeded_sources:
                for ent in entries:
                    mark_rss_seen(ent["id"])
                seeded_sources.add(skey)
            else:
                for ent in entries:
                    if ent["id"] in seen_rss_set:
                        continue
                    if not EXTRA_FEED_FILTER_RE.search(f"{ent['title']} {ent['body']}"):
                        mark_rss_seen(ent["id"])
                        continue
                    msg = (
                        f"🚨 <b>Сигнал о сбросе ({html.escape(domain)})</b>\n"
                        f"<b>{html.escape(ent['title'])}</b>\n"
                        f"{html.escape(truncate(ent['body'], 300))}\n\n"
                        f"🔗 <a href=\"{html.escape(ent['link'])}\">Открыть запись</a>\n"
                        f"🕒 {now_str()} (Ташкент)"
                    )
                    alerts.append((msg, [], [ent["id"]]))
        except Exception as exc:
            diagnostics.append(f"⚠️ {domain} (RSS): {html.escape(str(exc)[:100])}")

    # Вывод в консоль для логов
    print(f"[{now_str()}] Проверка завершена:")
    for line in diagnostics:
        print("  ", strip_html(line))

    if test_mode:
        report = (
            "🧪 <b>Тест мониторинга сбросов Codex / GPT</b>\n\n"
            + "\n".join(diagnostics)
            + f"\n\nОтслеживаемые аккаунты: {', '.join('@' + a for a in TRACKED_X_ACCOUNTS)}"
            f"\n🕒 {now_str()} (Ташкент)"
        )
        ok = send_telegram(report)
        print("Тест в Telegram:", "успешно отправлен" if ok else "ОШИБКА")
        return

    # Первый запуск: сохраняем базу и отправляем статус подключения
    state["seeded_sources"] = sorted(seeded_sources)
    if not state["startup_notified"]:
        startup_msg = (
            "✅ <b>Мониторинг сбросов запущен!</b>\n"
            "Старые анонсы добавлены в базу без спама.\n\n"
            + "\n".join(diagnostics)
            + f"\n\n🕒 {now_str()} (Ташкент)"
        )
        if send_telegram(startup_msg):
            state["startup_notified"] = True
        save_state(state)
        return

    # Отправляем новые уведомления (помечаем увиденными только после успешной доставки)
    for msg, tids, rids in alerts:
        if send_telegram(msg):
            for tid in tids:
                mark_tweet_seen(tid)
            for rid in rids:
                mark_rss_seen(rid)

    save_state(state)


def main() -> None:
    parser = argparse.ArgumentParser(description="Telegram-монитор сбросов лимитов Codex/GPT")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--test", action="store_true", help="Отправить тест и проверить источники")
    group.add_argument("--once", action="store_true", help="Выполнить одну проверку и выйти")
    group.add_argument("--loop", action="store_true", help="Проверять бесконечно в цикле")
    args = parser.parse_args()

    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print(
            "Задайте переменные окружения TG_BOT_TOKEN и TG_CHAT_ID (или впишите их в скрипт).",
            file=sys.stderr,
        )
        sys.exit(1)

    if args.test:
        run_check(test_mode=True)
    elif args.loop:
        print(f"Запущен цикл проверки каждые {CHECK_INTERVAL} сек. Остановка: Ctrl+C")
        try:
            while True:
                run_check(test_mode=False)
                time.sleep(CHECK_INTERVAL)
        except KeyboardInterrupt:
            print("\nОстановлено.")
    else:
        run_check(test_mode=False)


if __name__ == "__main__":
    main()
