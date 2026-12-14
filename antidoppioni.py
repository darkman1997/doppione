#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bot.py — Media Center Telegram Bot per darkman1997/film
Cerca film, serie TV e anime usando API legali:
  - TMDB (supporta sia API Key v3 che Read Access Token v4)
  - Wikipedia IT + Apple TV Italia (fallback automatico per film)
  - TVMaze (fallback automatico per serie TV)
  - AniList GraphQL (primario per anime, veloce e stabile su GitHub Actions)
"""

from __future__ import annotations

import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TMDB_KEY = os.getenv("TMDB_API_KEY", "").strip()
RUN_MINUTI = int(os.getenv("RUN_MINUTI", "50"))

TMDB = "https://api.themoviedb.org/3"
TMDB_IMG = "https://image.tmdb.org/t/p/w500"
ANILIST = "https://graphql.anilist.co"
TVMAZE = "https://api.tvmaze.com"
WIKI_API = "https://it.wikipedia.org/w/api.php"
WIKI_SUMMARY = "https://it.wikipedia.org/api/rest_v1/page/summary/"
APPLE_MOVIES_IT = "https://itunes.apple.com/it/rss/topmovies/limit=15/json"
JIKAN = "https://api.jikan.moe/v4"

STATE_FILE = "stato.json"
CACHE: dict[str, list[dict]] = {}
RICERCA_IN_ATTESA: dict[str, str] = {}

GENRE_IT = {
    "Action": "Azione",
    "Adventure": "Avventura",
    "Comedy": "Commedia",
    "Drama": "Drammatico",
    "Fantasy": "Fantasy",
    "Horror": "Horror",
    "Mystery": "Mistero",
    "Psychological": "Psicologico",
    "Romance": "Romantico",
    "Sci-Fi": "Fantascienza",
    "Slice of Life": "Quotidiano",
    "Sports": "Sport",
    "Supernatural": "Soprannaturale",
    "Thriller": "Thriller",
    "Crime": "Crime",
    "Animation": "Animazione",
    "Family": "Famiglia",
}


def strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"</p>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def http_get(url: str, timeout: int = 15, headers: dict | None = None) -> dict | list:
    req_headers = {"User-Agent": "FilmMediaCenterBot/2.0 (https://github.com/darkman1997/film)"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"HTTP GET {exc.code} per {url.split('?')[0]}")
        return {}
    except Exception as exc:
        print(f"HTTP GET error per {url.split('?')[0]}: {exc}")
        return {}


def http_post_json(url: str, payload: dict, timeout: int = 15) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "FilmMediaCenterBot/2.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        print(f"HTTP POST error per {url}: {exc}")
        return {}


def telegram(method: str, params: dict | None = None) -> dict:
    if not BOT_TOKEN:
        return {}
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = urllib.parse.urlencode(params or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(req, timeout=35) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        print(f"Telegram {method} error: {exc}")
        return {}


def tmdb_get(endpoint: str, params: dict | None = None) -> dict:
    if not TMDB_KEY:
        return {}
    query = dict(params or {})
    query.setdefault("language", "it-IT")
    headers = {}
    # Supporta sia API Key v3 (32 char) sia Read Access Token v4 (JWT eyJ...)
    if TMDB_KEY.startswith("eyJ") or len(TMDB_KEY) > 45:
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        query["api_key"] = TMDB_KEY
    url = f"{TMDB}{endpoint}?{urllib.parse.urlencode(query)}"
    res = http_get(url, timeout=12, headers=headers)
    return res if isinstance(res, dict) else {}


def esc(value) -> str:
    return html.escape(str(value or ""))


def send_message(chat_id: int, text: str, keyboard: list | None = None) -> None:
    params: dict = {
        "chat_id": chat_id,
        "text": text[:4096],
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }
    if keyboard:
        params["reply_markup"] = json.dumps({"inline_keyboard": keyboard}, ensure_ascii=False)
    result = telegram("sendMessage", params)
    if not result.get("ok"):
        params.pop("parse_mode", None)
        params["text"] = re.sub(r"<[^>]+>", "", text)[:4096]
        retry = telegram("sendMessage", params)
        if not retry.get("ok"):
            params.pop("reply_markup", None)
            telegram("sendMessage", params)


def send_photo(chat_id: int, photo: str | None, caption: str, keyboard: list | None = None) -> None:
    if not photo:
        send_message(chat_id, caption, keyboard)
        return
    params: dict = {
        "chat_id": chat_id,
        "photo": photo,
        "caption": caption[:1024],
        "parse_mode": "HTML",
    }
    if keyboard:
        params["reply_markup"] = json.dumps({"inline_keyboard": keyboard}, ensure_ascii=False)
    result = telegram("sendPhoto", params)
    if not result.get("ok"):
        send_message(chat_id, caption, keyboard)


def answer_callback(callback_id: str) -> None:
    telegram("answerCallbackQuery", {"callback_query_id": callback_id})


def main_menu(chat_id: int) -> None:
    keyboard = [
        [
            {"text": "🎌 Anime", "callback_data": "cat:anime"},
            {"text": "🎬 Film", "callback_data": "cat:movie"},
        ],
        [{"text": "📺 Serie TV", "callback_data": "cat:tv"}],
        [
            {"text": "🔥 Tendenze", "callback_data": "trending"},
            {"text": "🆕 Ultime uscite", "callback_data": "latest"},
        ],
        [
            {"text": "🔎 Cerca titolo", "callback_data": "search:all"},
            {"text": "▶️ Dove vederlo (/watch)", "callback_data": "watch:all"},
        ],
    ]
    send_message(
        chat_id,
        "🎬 <b>MEDIA CENTER</b>\n\nScrivi un titolo, usa <code>/watch titolo</code> per vedere dove guardarlo o scegli dal menu:",
        keyboard,
    )


def category_menu(chat_id: int, category: str) -> None:
    names = {"movie": "🎬 FILM", "tv": "📺 SERIE TV", "anime": "🎌 ANIME"}
    keyboard = [
        [{"text": "⭐ Popolari", "callback_data": f"browse:{category}:popular"}],
        [{"text": "🔥 Tendenze", "callback_data": f"browse:{category}:trending"}],
        [{"text": "🆕 Ultime uscite", "callback_data": f"browse:{category}:latest"}],
        [{"text": "🔎 Cerca", "callback_data": f"search:{category}"}],
        [{"text": "🏠 Menu", "callback_data": "home"}],
    ]
    send_message(chat_id, f"<b>{names[category]}</b>\n\nScegli un'opzione:", keyboard)


def normalize_tmdb(item: dict, category: str) -> dict:
    title = item.get("title") or item.get("name") or "Senza titolo"
    date = item.get("release_date") or item.get("first_air_date") or ""
    poster = item.get("poster_path")
    return {
        "source": "tmdb",
        "type": category,
        "id": item.get("id"),
        "title": title,
        "year": date[:4],
        "vote": round(float(item["vote_average"]), 1) if item.get("vote_average") else None,
        "overview": item.get("overview") or "",
        "poster": TMDB_IMG + poster if poster else None,
    }


def normalize_anilist(item: dict) -> dict:
    t = item.get("title") or {}
    title = t.get("english") or t.get("romaji") or t.get("native") or "Senza titolo"
    year = item.get("seasonYear") or (item.get("startDate") or {}).get("year") or ""
    score = round(item["averageScore"] / 10.0, 1) if item.get("averageScore") else None
    genres = [GENRE_IT.get(g, g) for g in (item.get("genres") or [])]
    links = [
        {"site": l.get("site"), "url": l.get("url")}
        for l in (item.get("externalLinks") or [])
        if l.get("site") and l.get("url") and l.get("type") == "STREAMING"
    ]
    cover = (item.get("coverImage") or {}).get("extraLarge") or (item.get("coverImage") or {}).get("large")
    tr = item.get("trailer") or {}
    trailer_url = (
        f"https://www.youtube.com/watch?v={tr['id']}"
        if tr.get("site") == "youtube" and tr.get("id")
        else None
    )
    return {
        "source": "anilist",
        "type": "anime",
        "id": item.get("id"),
        "title": title,
        "year": str(year) if year else "",
        "vote": score,
        "episodes": item.get("episodes"),
        "genres": genres,
        "overview": strip_html(item.get("description") or ""),
        "poster": cover,
        "url": item.get("siteUrl"),
        "trailer": trailer_url,
        "streaming": links[:5],
    }


def normalize_jikan(item: dict) -> dict:
    images = item.get("images") or {}
    jpg = images.get("jpg") or {}
    aired = item.get("aired") or {}
    date_from = ((aired.get("prop") or {}).get("from")) or {}
    return {
        "source": "jikan",
        "type": "anime",
        "id": item.get("mal_id"),
        "title": item.get("title") or "Senza titolo",
        "year": str(date_from.get("year") or ""),
        "vote": item.get("score"),
        "episodes": item.get("episodes"),
        "genres": [x.get("name", "") for x in (item.get("genres") or []) if x.get("name")],
        "overview": item.get("synopsis") or "",
        "poster": jpg.get("large_image_url"),
        "url": item.get("url"),
        "streaming": [],
    }


def search_anilist(query: str = "", mode: str | None = None, limit: int = 8) -> list[dict]:
    if query:
        gql = """
        query ($search: String, $perPage: Int) {
          Page(page: 1, perPage: $perPage) {
            media(search: $search, type: ANIME, isAdult: false, sort: [POPULARITY_DESC, SEARCH_MATCH]) {
              id
              title { romaji english native }
              seasonYear
              startDate { year }
              averageScore
              episodes
              genres
              description(asHtml: false)
              coverImage { extraLarge large }
              trailer { id site }
              externalLinks { site url type }
              siteUrl
            }
          }
        }
        """
        variables = {"search": query, "perPage": limit}
    else:
        sort_map = {
            "popular": ["POPULARITY_DESC"],
            "trending": ["TRENDING_DESC"],
            "latest": ["START_DATE_DESC", "POPULARITY_DESC"],
        }
        status_filter = ", status: RELEASING" if mode == "latest" else ""
        gql = f"""
        query ($perPage: Int, $sort: [MediaSort]) {{
          Page(page: 1, perPage: $perPage) {{
            media(type: ANIME, isAdult: false{status_filter}, sort: $sort) {{
              id
              title {{ romaji english native }}
              seasonYear
              startDate {{ year }}
              averageScore
              episodes
              genres
              description(asHtml: false)
              coverImage {{ extraLarge large }}
              trailer {{ id site }}
              externalLinks {{ site url type }}
              siteUrl
            }}
          }}
        }}
        """
        variables = {"perPage": limit, "sort": sort_map.get(mode or "trending", ["TRENDING_DESC"])}

    res = http_post_json(ANILIST, {"query": gql, "variables": variables}, timeout=12)
    media = ((res.get("data") or {}).get("Page") or {}).get("media") or []
    return [normalize_anilist(x) for x in media]


def search_tvmaze(query: str = "", limit: int = 6) -> list[dict]:
    if query:
        raw = http_get(f"{TVMAZE}/search/shows?{urllib.parse.urlencode({'q': query})}", timeout=10)
        shows = [row["show"] for row in raw if isinstance(row, dict) and row.get("show")] if isinstance(raw, list) else []
    else:
        raw = http_get(f"{TVMAZE}/shows?page=0", timeout=10)
        shows = (
            sorted(
                [s for s in raw if isinstance(s, dict) and (s.get("rating") or {}).get("average")],
                key=lambda x: (x.get("rating") or {}).get("average") or 0,
                reverse=True,
            )
            if isinstance(raw, list)
            else []
        )

    out = []
    for s in shows[:limit]:
        img = s.get("image") or {}
        net = (s.get("webChannel") or s.get("network") or {}).get("name")
        out.append({
            "source": "tvmaze",
            "type": "tv",
            "id": s.get("id"),
            "title": s.get("name") or "Serie TV",
            "year": (s.get("premiered") or "")[:4],
            "vote": (s.get("rating") or {}).get("average"),
            "genres": [GENRE_IT.get(g, g) for g in (s.get("genres") or [])[:4]],
            "overview": strip_html(s.get("summary") or ""),
            "poster": img.get("original") or img.get("medium"),
            "network": net,
            "url": s.get("url"),
        })
    return out


def search_wikipedia_movies(query: str, limit: int = 5) -> list[dict]:
    params = {
        "action": "query",
        "list": "search",
        "srsearch": f"{query} film",
        "format": "json",
        "srlimit": str(limit),
        "utf8": "1",
    }
    res = http_get(f"{WIKI_API}?{urllib.parse.urlencode(params)}", timeout=10)
    hits = ((res.get("query") or {}).get("search")) or [] if isinstance(res, dict) else []
    out = []
    for hit in hits[:limit + 5]:
        title = hit.get("title") or ""
        tl = title.lower()
        if not title or "(disambigua)" in tl or tl.startswith(("episodi di ", "personaggi di ", "lista ")):
            continue
        summary_url = WIKI_SUMMARY + urllib.parse.quote(title.replace(" ", "_"))
        detail = http_get(summary_url, timeout=8)
        if not isinstance(detail, dict):
            extract = strip_html(hit.get("snippet") or "")
            thumb = None
            page_url = f"https://it.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
        elif detail.get("type") == "disambiguation":
            continue
        else:
            extract = detail.get("extract") or strip_html(hit.get("snippet") or "")
            thumb = (detail.get("originalimage") or detail.get("thumbnail") or {}).get("source")
            page_url = ((detail.get("content_urls") or {}).get("desktop") or {}).get("page")

        year_match = re.search(r"\b(19\d{2}|20\d{2})\b", extract)
        clean_title = re.sub(r"\s*\(film(?:\s+\d{4})?\)\s*$", "", title, flags=re.IGNORECASE)
        out.append({
            "source": "wikipedia",
            "type": "movie",
            "id": title,
            "title": clean_title,
            "year": year_match.group(1) if year_match else "",
            "vote": None,
            "overview": extract,
            "poster": thumb,
            "url": page_url,
        })
        if len(out) >= limit:
            break
    return out


def fetch_apple_top_movies_it(limit: int = 10) -> list[dict]:
    data = http_get(APPLE_MOVIES_IT, timeout=10)
    entries = ((data.get("feed") or {}).get("entry")) or [] if isinstance(data, dict) else []
    out = []
    for idx, e in enumerate(entries[:limit]):
        imgs = e.get("im:image") or []
        raw_img = imgs[-1].get("label") if imgs else None
        poster = (raw_img.rsplit("/", 1)[0] + "/600x900bb.jpg") if raw_img else None
        release = ((e.get("im:releaseDate") or {}).get("label")) or ""
        link = None
        for l in e.get("link") or []:
            attrs = l.get("attributes") or {}
            if attrs.get("rel") == "alternate":
                link = attrs.get("href")
                break
        out.append({
            "source": "apple",
            "type": "movie",
            "id": f"apple-{idx}",
            "title": (e.get("im:name") or {}).get("label") or "Film",
            "year": release[:4],
            "vote": None,
            "genres": [(((e.get("category") or {}).get("attributes")) or {}).get("label") or "Cinema"],
            "overview": strip_html((e.get("summary") or {}).get("label") or ""),
            "poster": poster,
            "url": link,
        })
    return out


def catalog(category: str, mode: str) -> list[dict]:
    if category == "anime":
        res = search_anilist(mode=mode, limit=10)
        if res:
            return res
        ep = "/top/anime" if mode in ("popular", "trending") else "/seasons/now"
        data = http_get(f"{JIKAN}{ep}?limit=10", timeout=6)
        return [normalize_jikan(x) for x in (data.get("data") or [])] if isinstance(data, dict) else []

    endpoints = {
        "movie": {
            "popular": "/movie/popular",
            "trending": "/trending/movie/week",
            "latest": "/movie/now_playing",
        },
        "tv": {
            "popular": "/tv/popular",
            "trending": "/trending/tv/week",
            "latest": "/tv/on_the_air",
        },
    }
    data = tmdb_get(endpoints[category][mode])
    items = [normalize_tmdb(x, category) for x in (data.get("results") or [])[:10]]
    if items:
        return items
    if category == "movie":
        return fetch_apple_top_movies_it(limit=10)
    return search_tvmaze(limit=10)


def search_tmdb(query: str, category: str) -> list[dict]:
    endpoint = "/search/movie" if category == "movie" else "/search/tv"
    data = tmdb_get(endpoint, {"query": query, "include_adult": "false"})
    return [normalize_tmdb(x, category) for x in (data.get("results") or [])[:6]]


def search_all(query: str, category: str) -> list[dict]:
    if category == "anime":
        res = search_anilist(query=query, limit=8)
        if res:
            return res
        data = http_get(f"{JIKAN}/anime?{urllib.parse.urlencode({'q': query, 'limit': 6, 'sfw': 'true'})}", timeout=6)
        return [normalize_jikan(x) for x in (data.get("data") or [])] if isinstance(data, dict) else []

    if category == "movie":
        res = search_tmdb(query, "movie")
        return res if res else search_wikipedia_movies(query, limit=6)

    if category == "tv":
        res = search_tmdb(query, "tv")
        return res if res else search_tvmaze(query, limit=6)

    movies = search_tmdb(query, "movie")
    tvs = search_tmdb(query, "tv")
    anime = search_anilist(query=query, limit=5)

    if not movies:
        movies = search_wikipedia_movies(query, limit=4)
    if not tvs:
        tvs = search_tvmaze(query, limit=4)

    return (movies[:4] + tvs[:3] + anime[:4])[:10]


def show_results(chat_id: int, results: list[dict], query: str) -> None:
    if not results:
        send_message(chat_id, "😕 Nessun risultato trovato. Prova con un altro titolo (anche in inglese).")
        return
    CACHE[str(chat_id)] = results
    icons = {"movie": "🎬", "tv": "📺", "anime": "🎌"}
    lines = [f"🔎 <b>{esc(query)}</b>\nSeleziona un risultato:"]
    keyboard = []
    for index, item in enumerate(results):
        icon = icons.get(item["type"], "🎞")
        year = f" ({esc(item.get('year'))})" if item.get("year") else ""
        vote = item.get("vote")
        rating = f" · ⭐ {esc(vote)}" if vote else ""
        lines.append(f"{index + 1}. {icon} <b>{esc(item['title'])}</b>{year}{rating}")
        keyboard.append([{
            "text": f"{icon} {item['title'][:45]}",
            "callback_data": f"detail:{index}",
        }])
    keyboard.append([{"text": "🏠 Menu", "callback_data": "home"}])
    send_message(chat_id, "\n".join(lines), keyboard)


def tmdb_details(item: dict) -> tuple[dict, str | None]:
    category = item["type"]
    details = tmdb_get(f"/{category}/{item['id']}")
    if not details:
        return item, None
    title = details.get("title") or details.get("name") or item["title"]
    date = details.get("release_date") or details.get("first_air_date") or ""
    genres = ", ".join(x.get("name", "") for x in details.get("genres", []))
    overview = details.get("overview") or item.get("overview") or "Trama non disponibile."
    poster_path = details.get("poster_path")
    if poster_path:
        item["poster"] = TMDB_IMG + poster_path

    providers_data = tmdb_get(f"/{category}/{item['id']}/watch/providers")
    country = (providers_data.get("results") or {}).get("IT") or {}
    providers: list[str] = []
    for group in ("flatrate", "free", "ads", "rent", "buy"):
        for provider in country.get(group, []):
            name = provider.get("provider_name")
            if name and name not in providers:
                providers.append(name)

    vote = round(float(details["vote_average"]), 1) if details.get("vote_average") else "N/D"
    text = (
        f"🎬 <b>{esc(title)}</b>\n\n"
        f"📅 Anno: {esc(date[:4] or 'N/D')}\n"
        f"⭐ Voto: {esc(vote)}\n"
        f"🎭 Generi: {esc(genres or 'N/D')}\n\n"
        f"📝 <b>Trama</b>\n{esc(overview[:600])}"
    )
    if providers:
        text += "\n\n📺 <b>Disponibile in Italia su:</b>\n" + esc(", ".join(providers[:8]))
        link = country.get("link")
        if link:
            text += f'\n\n<a href="{esc(link)}">Verifica disponibilità</a>'
    else:
        jw = f"https://www.justwatch.com/it/cerca?q={urllib.parse.quote(title)}"
        text += f'\n\n<a href="{esc(jw)}">Cerca streaming in Italia</a>'
    return item, text


def generic_details(item: dict) -> str:
    icon = {"movie": "🎬", "tv": "📺", "anime": "🎌"}.get(item["type"], "🎞")
    lines = [f"{icon} <b>{esc(item['title'])}</b>\n"]
    if item.get("year"):
        lines.append(f"📅 Anno: {esc(item['year'])}")
    if item.get("vote"):
        lines.append(f"⭐ Voto: {esc(item['vote'])}")
    if item.get("episodes"):
        lines.append(f"📺 Episodi: {esc(item['episodes'])}")
    if item.get("network"):
        lines.append(f"📡 Rete: {esc(item['network'])}")
    if item.get("genres"):
        lines.append(f"🎭 Generi: {esc(', '.join(item['genres']))}")

    overview = item.get("overview") or "Trama non disponibile."
    lines.append(f"\n📝 <b>Trama</b>\n{esc(overview[:600])}")

    streaming = item.get("streaming") or []
    if streaming:
        sites = ", ".join(s["site"] for s in streaming if s.get("site"))
        if sites:
            lines.append(f"\n📺 <b>Streaming ufficiale:</b> {esc(sites)}")

    jw = f"https://www.justwatch.com/it/cerca?q={urllib.parse.quote(item['title'])}"
    if item.get("url"):
        lines.append(f'\n🔗 <a href="{esc(item["url"])}">Scheda</a> · <a href="{esc(jw)}">Dove vederlo in Italia</a>')
    else:
        lines.append(f'\n🔗 <a href="{esc(jw)}">Dove vederlo in Italia</a>')
    return "\n".join(lines)


def tmdb_trailer_url(category: str, item_id) -> str | None:
    for lang in ("it-IT", "en-US"):
        data = tmdb_get(f"/{category}/{item_id}/videos", {"language": lang})
        for vid in data.get("results") or []:
            if vid.get("site") == "YouTube" and vid.get("key") and vid.get("type") in ("Trailer", "Teaser"):
                return f"https://www.youtube.com/watch?v={vid['key']}"
    return None


def tmdb_watch_providers_it(category: str, item_id) -> dict:
    providers_data = tmdb_get(f"/{category}/{item_id}/watch/providers")
    country = (providers_data.get("results") or {}).get("IT") or {}
    def _names(keys: tuple[str, ...]) -> list[str]:
        seen: list[str] = []
        for k in keys:
            for p in country.get(k) or []:
                n = p.get("provider_name")
                if n and n not in seen:
                    seen.append(n)
        return seen
    return {
        "free": _names(("free", "ads")),
        "flatrate": _names(("flatrate",)),
        "rent_buy": _names(("rent", "buy")),
        "link": country.get("link"),
    }


def search_archive_public_domain(title: str) -> dict | None:
    clean = re.sub(r"[^a-zA-Z0-9\sÀ-ÿ'-]", " ", title).strip()
    if len(clean) < 3:
        return None
    q = f'mediatype:movies AND collection:feature_films AND title:("{clean}")'
    params = urllib.parse.urlencode({
        "q": q,
        "fl[]": "identifier",
        "sort[]": "downloads desc",
        "rows": "3",
        "output": "json",
    })
    url = f"https://archive.org/advancedsearch.php?{params}&fl[]=title&fl[]=year"
    res = http_get(url, timeout=4)
    docs = ((res.get("response") or {}).get("docs")) or [] if isinstance(res, dict) else []
    norm_target = re.sub(r"[^a-z0-9]+", " ", clean.lower()).strip()
    for doc in docs:
        ident = doc.get("identifier")
        doc_title = doc.get("title")
        if isinstance(doc_title, list):
            doc_title = doc_title[0]
        if not ident or not doc_title:
            continue
        norm_doc = re.sub(r"[^a-z0-9]+", " ", str(doc_title).lower()).strip()
        if norm_doc == norm_target or (len(norm_target) >= 5 and norm_target in norm_doc):
            return {
                "title": str(doc_title),
                "year": str(doc.get("year") or ""),
                "url": f"https://archive.org/details/{urllib.parse.quote(str(ident))}",
            }
    return None


def show_detail(chat_id: int, item: dict, item_index: int | None = None) -> None:
    if item.get("source") == "tmdb":
        item, text = tmdb_details(item)
        if not text:
            text = generic_details(item)
    else:
        text = generic_details(item)
    keyboard = []
    if item_index is not None:
        keyboard.append([{"text": "▶️ Dove vederlo (/watch)", "callback_data": f"watch_item:{item_index}"}])
    keyboard.append([{"text": "🏠 Menu", "callback_data": "home"}])
    send_photo(chat_id, item.get("poster"), text, keyboard)


def show_watch(chat_id: int, item: dict, alternatives: list[tuple[int, dict]] | None = None) -> None:
    title = item["title"]
    icon = {"movie": "🎬", "tv": "📺", "anime": "🎌"}.get(item["type"], "🎞")
    year = f" ({esc(item.get('year'))})" if item.get("year") else ""
    lines = [f"▶️ <b>DOVE VEDERE: {icon} {esc(title)}</b>{year}\n"]
    buttons: list[list[dict]] = []
    trailer_url = item.get("trailer")

    if item.get("source") == "tmdb":
        wp = tmdb_watch_providers_it(item["type"], item["id"])
        if not trailer_url:
            trailer_url = tmdb_trailer_url(item["type"], item["id"])
        if wp["free"]:
            lines.append(f"🆓 <b>Gratis / Con pubblicità:</b> {esc(', '.join(wp['free'][:6]))}")
        if wp["flatrate"]:
            lines.append(f"📺 <b>In abbonamento (IT):</b> {esc(', '.join(wp['flatrate'][:6]))}")
        if wp["rent_buy"]:
            lines.append(f"💳 <b>Noleggio / Acquisto:</b> {esc(', '.join(wp['rent_buy'][:6]))}")
        if not (wp["free"] or wp["flatrate"] or wp["rent_buy"]):
            lines.append("ℹ️ Nessuna piattaforma italiana segnalata su TMDB al momento.")
        if wp.get("link"):
            buttons.append([{"text": "📺 Apri scheda streaming (IT)", "url": wp["link"]}])

    elif item.get("source") == "anilist":
        streaming = item.get("streaming") or []
        if streaming:
            sites = ", ".join(s["site"] for s in streaming if s.get("site"))
            lines.append(f"📺 <b>Piattaforme ufficiali:</b> {esc(sites)}")
            row = []
            for s in streaming[:4]:
                if s.get("site") and s.get("url"):
                    row.append({"text": f"▶️ {s['site']}", "url": s["url"]})
                    if len(row) == 2:
                        buttons.append(row)
                        row = []
            if row:
                buttons.append(row)
        else:
            lines.append("ℹ️ Nessun link diretto su AniList: controlla su JustWatch Italia qui sotto.")

    else:
        if item.get("network"):
            lines.append(f"📡 <b>Rete / Piattaforma:</b> {esc(item['network'])}")
        if item.get("source") == "apple" and item.get("url"):
            lines.append("🍎 Disponibile su <b>Apple TV Italia</b> (noleggio/acquisto).")
            buttons.append([{"text": "🍎 Apri su Apple TV", "url": item["url"]}])
        elif item.get("url"):
            buttons.append([{"text": "🔗 Apri scheda informativa", "url": item["url"]}])

    if item["type"] == "movie":
        pd = search_archive_public_domain(title)
        if pd:
            lines.append(f"🏛️ <b>Gratis in Pubblico Dominio:</b> {esc(pd['title'])}")
            buttons.append([{"text": "🆓 Guarda gratis (Internet Archive)", "url": pd["url"]}])

    if trailer_url:
        buttons.append([{"text": "🎬 Guarda Trailer su YouTube", "url": trailer_url}])

    jw_url = f"https://www.justwatch.com/it/cerca?q={urllib.parse.quote(title)}"
    rai_url = f"https://www.raiplay.it/ricerca.html?q={urllib.parse.quote(title)}"
    buttons.append([
        {"text": "🔎 JustWatch IT", "url": jw_url},
        {"text": "🆓 Cerca su RaiPlay", "url": rai_url},
    ])

    if alternatives:
        alt_row = []
        for idx, alt in alternatives[:3]:
            alt_icon = {"movie": "🎬", "tv": "📺", "anime": "🎌"}.get(alt["type"], "🎞")
            alt_row.append({"text": f"{alt_icon} {alt['title'][:18]}", "callback_data": f"watch_item:{idx}"})
        if alt_row:
            buttons.append(alt_row)

    buttons.append([{"text": "🏠 Menu", "callback_data": "home"}])
    send_photo(chat_id, item.get("poster"), "\n".join(lines), buttons)


def handle_watch_query(chat_id: int, query: str) -> None:
    results = search_all(query[:100], "all")
    if not results:
        send_message(chat_id, "😕 Nessun titolo trovato per <b>{}</b>.".format(esc(query)))
        return
    CACHE[str(chat_id)] = results
    alts = [(i, r) for i, r in enumerate(results[1:4], start=1)]
    show_watch(chat_id, results[0], alternatives=alts)


def handle_callback(callback: dict) -> None:
    chat_id = callback["message"]["chat"]["id"]
    data = callback.get("data", "")
    answer_callback(callback["id"])

    if data == "home":
        main_menu(chat_id)
    elif data in ("trending", "latest"):
        mode = data
        title = "🔥 Tendenze" if mode == "trending" else "🆕 Ultime uscite"
        keyboard = [
            [{"text": "🎬 Film", "callback_data": f"browse:movie:{mode}"}],
            [{"text": "📺 Serie TV", "callback_data": f"browse:tv:{mode}"}],
            [{"text": "🎌 Anime", "callback_data": f"browse:anime:{mode}"}],
            [{"text": "🏠 Menu", "callback_data": "home"}],
        ]
        send_message(chat_id, f"<b>{title}</b>\n\nScegli una categoria:", keyboard)
    elif data.startswith("cat:"):
        category_menu(chat_id, data.split(":", 1)[1])
    elif data.startswith("browse:"):
        _, category, mode = data.split(":", 2)
        show_results(chat_id, catalog(category, mode), f"{category} · {mode}")
    elif data.startswith("search:"):
        RICERCA_IN_ATTESA[str(chat_id)] = data.split(":", 1)[1]
        send_message(chat_id, "🔎 Scrivi il titolo da cercare:")
    elif data == "watch:all":
        RICERCA_IN_ATTESA[str(chat_id)] = "watch"
        send_message(chat_id, "▶️ <b>Dove vederlo</b>\n\nScrivi il titolo del film, serie TV o anime:")
    elif data.startswith("watch_item:"):
        try:
            index = int(data.split(":", 1)[1])
            items = CACHE[str(chat_id)]
            alts = [(i, r) for i, r in enumerate(items) if i != index][:3]
            show_watch(chat_id, items[index], alternatives=alts)
        except (KeyError, IndexError, ValueError):
            send_message(chat_id, "Risultato non più disponibile in memoria. Usa /watch seguito dal titolo.")
    elif data.startswith("detail:"):
        try:
            index = int(data.split(":", 1)[1])
            item = CACHE[str(chat_id)][index]
            show_detail(chat_id, item, item_index=index)
        except (KeyError, IndexError, ValueError):
            send_message(chat_id, "Risultato non più disponibile in memoria. Ripeti la ricerca.")


def handle_message(message: dict) -> None:
    chat_id = message["chat"]["id"]
    text = (message.get("text") or "").strip()
    if not text:
        return

    if text.startswith("/"):
        command, _, rest = text.partition(" ")
        command = command.split("@")[0].lower()
        if command in ("/start", "/menu"):
            main_menu(chat_id)
            return
        if command == "/help":
            send_message(
                chat_id,
                "<b>Comandi disponibili</b>\n"
                "• <code>/start</code> — Apri il menu\n"
                "• <code>/watch titolo</code> — Dove vederlo legalmente + trailer\n"
                "• <code>/cerca titolo</code> — Cerca film, serie TV e anime\n"
                "• <code>/film</code> · <code>/serie</code> · <code>/anime</code> — Sfoglia i cataloghi\n"
                "• <code>/stato</code> — Controlla stato API",
            )
            return
        if command == "/stato":
            tmdb_ok = bool(TMDB_KEY and tmdb_get("/configuration").get("images"))
            al_ok = bool(search_anilist(mode="trending", limit=1))
            send_message(
                chat_id,
                f"<b>Stato API bot</b>\n"
                f"• TMDB_API_KEY: {'OK' if tmdb_ok else ('Mancante' if not TMDB_KEY else 'Non valida')}\n"
                f"• AniList (Anime): {'OK' if al_ok else 'Errore'}\n"
                f"• Wikipedia IT + TVMaze + Archive.org: Attivi",
            )
            return
        if command == "/film":
            category_menu(chat_id, "movie")
            return
        if command == "/serie":
            category_menu(chat_id, "tv")
            return
        if command == "/anime":
            category_menu(chat_id, "anime")
            return
        if command == "/watch":
            query = rest.strip()
            if not query:
                RICERCA_IN_ATTESA[str(chat_id)] = "watch"
                send_message(chat_id, "▶️ <b>Dove vederlo</b>\n\nScrivi il titolo del film, serie TV o anime:")
                return
            if len(query) < 2:
                send_message(chat_id, "Inserisci almeno due caratteri.")
                return
            handle_watch_query(chat_id, query)
            return
        if command == "/cerca":
            category = "all"
            text = rest.strip()
            if not text:
                RICERCA_IN_ATTESA[str(chat_id)] = "all"
                send_message(chat_id, "🔎 Scrivi il titolo da cercare:")
                return
        else:
            return
    else:
        category = RICERCA_IN_ATTESA.pop(str(chat_id), "all")
        if category == "watch":
            if len(text) < 2:
                send_message(chat_id, "Inserisci almeno due caratteri.")
                return
            handle_watch_query(chat_id, text)
            return

    if len(text) < 2:
        send_message(chat_id, "Inserisci almeno due caratteri.")
        return

    show_results(chat_id, search_all(text[:100], category or "all"), text[:100])


def handle_update(update: dict) -> None:
    if "callback_query" in update:
        handle_callback(update["callback_query"])
    elif "message" in update:
        handle_message(update["message"])


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except (OSError, ValueError):
        return {}


def save_state(offset: int) -> None:
    temp_file = STATE_FILE + ".tmp"
    try:
        with open(temp_file, "w", encoding="utf-8") as file:
            json.dump({"offset": offset}, file)
        os.replace(temp_file, STATE_FILE)
    except OSError as exc:
        print(f"State save error: {exc}")


def main() -> None:
    if not BOT_TOKEN:
        print("ERRORE: imposta il secret BOT_TOKEN.")
        return
    if not TMDB_KEY:
        print("Avviso: TMDB_API_KEY assente, uso Wikipedia IT + TVMaze + AniList come fallback.")

    offset = int(load_state().get("offset", 0))
    telegram("deleteWebhook", {"drop_pending_updates": "false"})
    deadline = time.time() + RUN_MINUTI * 60
    print("MEDIA CENTER avviato.")

    while time.time() < deadline:
        params = {
            "offset": offset,
            "timeout": 25,
            "allowed_updates": json.dumps(["message", "callback_query"]),
        }
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates?{urllib.parse.urlencode(params)}"
        updates = http_get(url, timeout=35)
        if not isinstance(updates, dict) or not updates.get("ok"):
            time.sleep(3)
            continue
        for update in updates.get("result", []):
            offset = update["update_id"] + 1
            try:
                handle_update(update)
            except Exception as exc:
                print(f"Update error: {exc}")
            save_state(offset)

    save_state(offset)
    print("Ciclo terminato: GitHub Actions potrà riavviare il bot.")


if __name__ == "__main__":
    main()
