#!/usr/bin/env python3
"""Генератор RSS-лент для Discord-бота: TikTok, Instagram, Twitch.

Запускается по расписанию в GitHub Actions (см. .github/workflows/feeds.yml). Читает accounts.json,
для каждого аккаунта собирает последние видео и записывает ленту в docs/rss/<платформа>_<ник>.xml.
GitHub Pages отдаёт папку docs/ как сайт, а бот читает ленты по ссылке.
YouTube в генераторе не нужен: бот читает его официальную ленту сам.
Секреты (токены, cookies) берутся ТОЛЬКО из переменных окружения/GitHub Secrets и в файлы не пишутся.
"""
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "accounts.json"
OUT = ROOT / "docs" / "rss"
STATE = ROOT / "state.json"          # когда мы впервые увидели видео (если платформа не отдаёт дату)
STATUS = ROOT / "status.json"        # итог последнего запуска по каждому аккаунту
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{2,40}$")   # ник попадает в имя файла — других символов не допускаем
PLATFORM_NAMES = {"tiktok": "TikTok", "instagram": "Instagram", "twitch": "Twitch"}


# ───────────────────────── общие помощники ─────────────────────────
def clean(text, limit=250):
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def rfc822(ts):
    return format_datetime(datetime.fromtimestamp(ts, timezone.utc))


def build_rss(platform, username, display, link, entries):
    items = []
    for e in entries:
        thumb = f'<img src="{e["thumb"]}"/>' if e.get("thumb") else ""
        items.append(
            "<item>"
            f"<title>{escape(clean(e['title']) or 'Новое видео')}</title>"
            f"<link>{escape(e['url'])}</link>"
            f'<guid isPermaLink="false">{escape(str(e["id"]))}</guid>'
            f"<pubDate>{rfc822(e['ts'])}</pubDate>"
            f"<description>{escape(thumb)}</description>"
            "</item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
            f"<title>{escape(display)}</title><link>{escape(link)}</link>"
            f"<description>{escape(PLATFORM_NAMES[platform])}: {escape(username)}</description>"
            + "".join(items) + "</channel></rss>\n")


def ytdlp_entries(url, limit, cookies_text=None):
    """Последние видео страницы через yt-dlp (без скачивания)."""
    from yt_dlp import YoutubeDL
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "extract_flat": "in_playlist",
            "playlistend": limit, "socket_timeout": 30}
    tmp = None
    if cookies_text:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        tmp.write(cookies_text)
        tmp.close()
        opts["cookiefile"] = tmp.name
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    finally:
        if tmp:
            os.unlink(tmp.name)
    out = []
    for e in (info or {}).get("entries") or []:
        if not e or not e.get("id"):
            continue
        thumbs = e.get("thumbnails") or []
        out.append({"id": str(e["id"]), "title": e.get("title") or e.get("description") or "",
                    "url": e.get("webpage_url") or e.get("url") or "", "ts": e.get("timestamp") or e.get("release_timestamp"),
                    "thumb": e.get("thumbnail") or (thumbs[-1].get("url") if thumbs else "")})
    return out


# ───────────────────────── TikTok ─────────────────────────
async def tiktok_via_api(username, token, limit):
    """Запасной путь: библиотека TikTokApi с вашим msToken (нужны playwright и chromium)."""
    from TikTokApi import TikTokApi
    out = []
    async with TikTokApi() as api:
        await api.create_sessions(ms_tokens=[token], num_sessions=1, sleep_after=3,
                                  browser=os.getenv("TIKTOK_BROWSER", "chromium"))
        async for v in api.user(username=username).videos(count=limit):
            d = v.as_dict or {}
            vid = str(d.get("id") or getattr(v, "id", ""))
            if vid:
                out.append({"id": vid, "title": d.get("desc") or "", "url": f"https://www.tiktok.com/@{username}/video/{vid}",
                            "ts": int(d.get("createTime") or 0) or None, "thumb": (d.get("video") or {}).get("cover") or ""})
    return out


def fetch_tiktok(username, limit, acc):
    errors = []
    try:
        entries = ytdlp_entries(f"https://www.tiktok.com/@{username}", limit, os.getenv("TIKTOK_COOKIES"))
        for e in entries:   # единый вид ссылки
            e["url"] = f"https://www.tiktok.com/@{username}/video/{e['id']}"
        return username, f"https://www.tiktok.com/@{username}", entries
    except Exception as err:
        errors.append(f"yt-dlp: {clean(err, 200)}")
    token = os.getenv("TIKTOK_MS_TOKEN")
    if token:
        try:
            entries = asyncio.run(tiktok_via_api(username, token, limit))
            return username, f"https://www.tiktok.com/@{username}", entries
        except Exception as err:
            errors.append(f"TikTokApi: {clean(err, 200)}")
    else:
        errors.append("секрет TIKTOK_MS_TOKEN не задан (запасной способ отключён)")
    raise RuntimeError("; ".join(errors))


# ───────────────────────── Instagram ─────────────────────────
def fetch_instagram(username, limit, acc):
    cookies = os.getenv("INSTAGRAM_COOKIES")
    if not cookies:
        raise RuntimeError("не задан секрет INSTAGRAM_COOKIES: без входа Instagram ленту не отдаёт")
    entries = ytdlp_entries(f"https://www.instagram.com/{username}/", limit, cookies)
    return username, f"https://www.instagram.com/{username}/", entries


# ───────────────────────── Twitch (официальный API) ─────────────────────────
def fetch_twitch(username, limit, acc):
    import requests
    cid, secret = os.getenv("TWITCH_CLIENT_ID"), os.getenv("TWITCH_CLIENT_SECRET")
    if not cid or not secret:
        raise RuntimeError("не заданы секреты TWITCH_CLIENT_ID и TWITCH_CLIENT_SECRET")
    tok = requests.post("https://id.twitch.tv/oauth2/token", timeout=20,
                        data={"client_id": cid, "client_secret": secret, "grant_type": "client_credentials"})
    tok.raise_for_status()
    headers = {"Client-Id": cid, "Authorization": f"Bearer {tok.json()['access_token']}"}
    api = "https://api.twitch.tv/helix"

    def get(path, **params):
        r = requests.get(f"{api}/{path}", headers=headers, params=params, timeout=20)
        r.raise_for_status()
        return r.json().get("data", [])

    users = get("users", login=username)
    if not users:
        raise RuntimeError("такого канала на Twitch нет")
    uid, display = users[0]["id"], users[0]["display_name"]
    link = f"https://www.twitch.tv/{username}"
    entries = []
    for s in get("streams", user_id=uid):            # прямо сейчас в эфире
        started = datetime.fromisoformat(s["started_at"].replace("Z", "+00:00")).timestamp()
        game = f" · {s['game_name']}" if s.get("game_name") else ""
        entries.append({"id": f"live-{s['id']}", "title": f"🔴 В эфире: {s.get('title', '')}{game}", "url": link,
                        "ts": started, "thumb": s.get("thumbnail_url", "").replace("{width}", "1280").replace("{height}", "720")})
    if acc.get("vods"):                                 # записи прошедших эфиров (по желанию)
        for v in get("videos", user_id=uid, type="archive", first=min(limit, 20)):
            created = datetime.fromisoformat(v["created_at"].replace("Z", "+00:00")).timestamp()
            entries.append({"id": f"vod-{v['id']}", "title": f"Запись эфира: {v.get('title', '')}", "url": v["url"],
                            "ts": created, "thumb": v.get("thumbnail_url", "").replace("%{width}", "1280").replace("%{height}", "720")})
    return display, link, entries


FETCHERS = {"tiktok": fetch_tiktok, "instagram": fetch_instagram, "twitch": fetch_twitch}


# ───────────────────────── запуск ─────────────────────────
def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def main():
    cfg = load_json(CONFIG, None)
    if not cfg or not cfg.get("accounts"):
        print("accounts.json пуст: добавьте аккаунты (см. README)")
        return 0
    limit = max(1, min(int(cfg.get("max_items", 15)), 30))
    OUT.mkdir(parents=True, exist_ok=True)
    state = load_json(STATE, {})
    status, ok, failed, now = {}, 0, 0, time.time()
    written = []
    for acc in cfg["accounts"]:
        platform = str(acc.get("platform", "")).lower()
        username = str(acc.get("username", "")).lstrip("@").strip().lower()
        label = f"{platform}/{username}"
        if platform not in FETCHERS or not USERNAME_RE.match(username):
            print(f"::warning::{label}: неверная платформа или ник")
            status[label] = {"ok": False, "error": "неверная платформа или ник", "at": now}
            failed += 1
            continue
        try:
            display, link, entries = FETCHERS[platform](username, limit, acc)
            for e in entries:   # если платформа не дала дату — берём момент, когда увидели видео впервые
                key = f"{platform}:{e['id']}"
                state.setdefault(key, now)
                e["ts"] = e.get("ts") or state[key]
                if not e["url"]:
                    raise RuntimeError("у видео нет ссылки")
            entries.sort(key=lambda e: e["ts"], reverse=True)
            xml = build_rss(platform, username, display, link, entries[:limit])
            path = OUT / f"{platform}_{username}.xml"
            if not path.exists() or path.read_text(encoding="utf-8") != xml:   # не трогаем файл без изменений
                path.write_text(xml, encoding="utf-8")
            written.append((platform, username, len(entries)))
            status[label] = {"ok": True, "items": len(entries), "at": now}
            ok += 1
            print(f"{label}: видео в ленте — {len(entries)}")
        except Exception as err:
            msg = clean(err, 300)
            print(f"::warning::{label}: {msg}")      # старая лента остаётся как была
            status[label] = {"ok": False, "error": msg, "at": now}
            failed += 1
    if len(state) > 3000:
        state = dict(sorted(state.items(), key=lambda kv: kv[1])[-2000:])
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=0), encoding="utf-8")
    STATUS.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    rows = "".join(f'<li><a href="rss/{p}_{u}.xml">{p}_{u}.xml</a> ({n})</li>' for p, u, n in written)
    (ROOT / "docs" / "index.html").write_text(
        f'<!doctype html><meta charset="utf-8"><title>Ленты</title><h1>Ленты для бота</h1><ul>{rows}</ul>', encoding="utf-8")
    (ROOT / "docs" / ".nojekyll").write_text("", encoding="utf-8")
    return 1 if failed and not ok else 0      # красный запуск только если не сработал ни один аккаунт


if __name__ == "__main__":
    sys.exit(main())
