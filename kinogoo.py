"""Explicit Kinogoo imports; never infer playable episodes from page counters."""

import argparse
import datetime as dt
import json
import re
from urllib.parse import urljoin, urlparse, parse_qsl, urlencode, urlunparse

from bs4 import BeautifulSoup
import requests

import scrape_animego as catalog
from scripts.operation_lock import DatabaseOperationLock

TITLE_OFFSET = 30_000_000
CO_TITLE_OFFSET = 900_000_000
EPISODE_OFFSET = 1_500_000_000
PLAYER_HOST = "api.nextembed.ws"
PAGE_PLAYER_HOSTS = {"kinogoo.fm": PLAYER_HOST, "kinogoo.co": "api.atomics.ws"}


def title_identity(source_id, season, page_host="kinogoo.fm"):
    if type(season) is not int or not 1 <= season <= 99:
        raise ValueError("Season must be between 1 and 99")
    if page_host == "kinogoo.co":
        suffix = "" if season == 1 else f":season:{season}"
        return CO_TITLE_OFFSET + source_id * 100 + season, f"co:{source_id}{suffix}"
    if page_host != "kinogoo.fm":
        raise ValueError("Unsupported Kinogoo page host")
    if season == 1:
        return TITLE_OFFSET + source_id, str(source_id)
    return 40_000_000 + source_id * 100 + season, f"{source_id}:season:{season}"


def page_id(url):
    p = urlparse(url)
    match = re.fullmatch(r"/(\d+)-[a-z0-9-]+\.html", p.path)
    if p.scheme != "https" or p.netloc not in PAGE_PLAYER_HOSTS or not match or p.query or p.fragment:
        raise ValueError("Expected a Kinogoo title URL")
    value = int(match[1])
    if not 0 < value < 1_000_000:
        raise ValueError("Kinogoo title ID out of range")
    return value


def player_url(html, url):
    page_id(url)
    expected_host = PAGE_PLAYER_HOSTS[urlparse(url).netloc]
    soup = BeautifulSoup(html, "html.parser")
    for frame in soup.select("iframe[src]"):
        target = urljoin(url, frame["src"])
        p = urlparse(target)
        if (p.scheme == "https" and p.netloc == expected_host and not p.fragment
                and re.fullmatch(r"/embed/kp/\d+", p.path)):
            return target
    raise ValueError("No supported Kinogoo player found")


def parse_episode_snapshot(html, embed, season):
    player = urlparse(embed)
    if (player.scheme != "https" or player.netloc not in PAGE_PLAYER_HOSTS.values()
            or player.fragment or not re.fullmatch(r"/embed/kp/\d+", player.path)):
        raise ValueError("Unsupported Kinogoo player URL")
    match = re.search(r"\bseasons\s*:\s*(\[)", html)
    if not match:
        raise ValueError("Player playlist missing")
    seasons, _ = json.JSONDecoder().raw_decode(html[match.start(1):])
    result = []
    seen = set()
    complete = True
    for entry in seasons:
        if entry.get("season") != season:
            continue
        if entry.get("blocked"):
            complete = False
            continue
        for ep in entry.get("episodes", []):
            if ep.get("blocked") or not (ep.get("hls") or ep.get("dash")):
                complete = False
                continue
            raw_id = ep.get("id")
            number = str(ep.get("episode", ""))
            # Unnumbered extras are not part of the season's main episode list.
            if number == "0":
                complete = False
                continue
            if type(raw_id) is not int or not 0 < raw_id < 500_000_000 or not re.fullmatch(r"[1-9]\d*", number):
                raise ValueError("Invalid playlist episode")
            episode_id = EPISODE_OFFSET + raw_id
            if episode_id in seen:
                raise ValueError("Duplicate playlist episode")
            seen.add(episode_id)
            p = urlparse(embed)
            params = dict(parse_qsl(p.query))
            params.update(season=str(season), episode=number)
            url = urlunparse(p._replace(query=urlencode(params)))
            provider_id = "kinogoo-atomics" if player.netloc == "api.atomics.ws" else "kinogoo-nextembed"
            result.append({"episode": {"id": episode_id, "number": number, "title": f"Серия {number}"},
                           "providers": [{"provider_id": provider_id, "provider_title": "Kinogoo",
                                          "translation_id": 0, "translation_title": "Оригинал",
                                          "embed_host": player.netloc, "embed_url": url,
                                          "embed_url_redacted": catalog.redact_embed_url(url)}]})
    if not result:
        raise ValueError("No playable episodes for the requested season")
    return result, complete


def parse_episodes(html, embed, season):
    return parse_episode_snapshot(html, embed, season)[0]


def fetch_page(url):
    """Follow only same-host, same-title page redirects; never redirect a player."""
    expected_id = page_id(url)
    expected_host = urlparse(url).netloc
    current = url
    for _ in range(4):
        response = requests.get(current, timeout=30, allow_redirects=False,
                                headers={"User-Agent": "Mozilla/5.0"})
        if response.status_code not in (301, 302, 303, 307, 308):
            response.raise_for_status()
            return response.text, current
        location = response.headers.get("Location")
        if not location:
            raise ValueError("Kinogoo redirect has no location")
        target = urljoin(current, location)
        if page_id(target) != expected_id or urlparse(target).netloc != expected_host:
            raise ValueError("Kinogoo page redirected to another source or title")
        current = target
    raise ValueError("Too many Kinogoo page redirects")


def import_title(db, url, season, *, create_only=False):
    source_id = page_id(url)
    page_host = urlparse(url).netloc
    anime_id, source_key = title_identity(source_id, season, page_host)
    html, final_url = fetch_page(url)
    embed = player_url(html, final_url)
    response = requests.get(embed, timeout=30, allow_redirects=False,
                            headers={"Referer": final_url, "User-Agent": "Mozilla/5.0"})
    response.raise_for_status()
    if 300 <= response.status_code < 400:
        raise ValueError("Kinogoo player redirected")
    episodes = parse_episodes(response.text, embed, season)
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one("h1")
    title = heading.get_text(" ", strip=True) if heading else ""
    year_match = re.search(r"\((\d{4})\)\s*$", title)
    year = year_match[1] if year_match else None
    if page_host == "kinogoo.co":
        year_node = soup.select_one('[itemprop="dateCreated"]')
        year = year_node.get_text(" ", strip=True) if year_node else None
        source_season = re.search(r"\s+(\d+)\s+сезон$", title)
        if not source_season or int(source_season[1]) != season:
            raise ValueError("Kinogoo page does not identify the requested season")
    if not title or not year or not re.fullmatch(r"\d{4}", year):
        raise ValueError("Missing title/year")
    if year_match:
        title = title[:year_match.start()].strip()
    base_title = re.sub(r"\s+\d+(?:\s*[-–]\s*\d+)?\s+сезон(?:ы|ов)?$", "", title).strip()
    title = f"{base_title} {season} сезон"
    poster = soup.select_one('meta[property="og:image"]')
    if not poster:
        poster = soup.select_one('.full-poster img, .fposter img, .poster img, .pmovie-poster img')
    cover = urljoin(final_url, poster.get("content") or poster.get("src")) if poster else None
    timestamp = dt.datetime.now(dt.timezone.utc).isoformat()
    with DatabaseOperationLock(db, operation="import Kinogoo title"):
        con = catalog.init_db(db)
        try:
            existing = con.execute("select source, source_id from anime where id=?", (anime_id,)).fetchone()
            if existing and create_only:
                raise ValueError("Title already exists; create-only import stopped")
            if existing and tuple(existing) != ("kinogoo", source_key):
                raise ValueError("Title ID collision")
            item = {"id": anime_id, "source": "kinogoo", "source_id": source_key,
                    "slug": urlparse(url).path[1:-5] + (f"-season-{season}" if season > 1 else ""),
                    # The catalog requires unique URLs. A fragment distinguishes
                    # seasons without changing the upstream HTTP request.
                    "url": url + (f"#season-{season}" if season > 1 else ""),
                    "title": title, "year": year if season == 1 else None}
            description = soup.select_one('.kino-h-sub2 p, [itemprop="description"]')
            fields = {"Тип": "Сериал", "Kinogoo season": str(season),
                      **({"Выпуск": year} if season == 1 and page_host == "kinogoo.fm" else {})}
            genres = []
            if page_host == "kinogoo.co":
                for node in soup.select('.pmovie-meta-item'):
                    label = node.select_one('.pmovie-meta__label')
                    value = node.select_one('.pmovie-meta__value')
                    if label and value and label.get_text(" ", strip=True) in ("Длительность", "Режиссёр", "В главных ролях"):
                        fields[label.get_text(" ", strip=True)] = value.get_text(" ", strip=True)
                genres = [a.get_text(" ", strip=True) for a in soup.select('[itemprop="genre"] a')
                          if a.get_text(" ", strip=True) in {"Боевик", "Фантастика", "Детективы", "Фэнтези", "Драмы"}]
            detail = {"title": title, "cover_url": cover,
                      "description": description.get_text(" ", strip=True) if description and season == 1 else None,
                      "genres": genres, "dubbings": [], "fields": fields}
            catalog.upsert_anime(con, item, detail, timestamp, authoritative_metadata=False)
            for snapshot in episodes:
                ep = snapshot["episode"]
                owner = con.execute("select anime_id from episodes where id=?", (ep["id"],)).fetchone()
                if owner and owner[0] != anime_id:
                    raise ValueError("Episode ID collision")
                catalog.upsert_episode(con, anime_id, ep, True, None, timestamp)
                for provider in snapshot["providers"]:
                    catalog.upsert_provider(con, anime_id, ep["id"], provider, True, timestamp)
            con.commit()
        finally:
            con.close()
    return {"id": anime_id, "title": title, "episodes": len(episodes)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--db", default="db/animego.sqlite")
    parser.add_argument("--season", type=int, required=True)
    parser.add_argument("--create-only", action="store_true", help="Refuse to modify an existing title")
    args = parser.parse_args()
    print(json.dumps(import_title(args.db, args.url, args.season, create_only=args.create_only), ensure_ascii=False))
