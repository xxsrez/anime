#!/usr/bin/env python3
"""Run an Anime Catalog scan through its API using direct source requests."""

import argparse
import datetime as dt
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urlsplit
from urllib.request import Request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import animego_scans  # noqa: E402
import kinogoo  # noqa: E402
import scrape_animego as animego  # noqa: E402
from scripts.animego_push_worker import (  # noqa: E402
    DEFAULT_PRODUCTION_URL, bearer_request, validate_https_url,
)
from scripts.http_safety import open_validated_url  # noqa: E402

RAILWAY_WEB = (
    "--project", "1b064836-595d-49de-b6e9-2378c83b9f93",
    "--environment", "ea1858a3-bf2a-4de5-877f-6655ddf4d66b",
    "--service", "92bf5eb9-69d1-4b54-b180-48ef78563179",
)
NETWORK_ERRORS = (URLError, TimeoutError, ConnectionError, IncompleteRead)
RETRYABLE = {408, 423, 500, 502, 503, 504}
RELEASE_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
RELEASE_ZONES = {
    "москва": "Europe/Moscow", "самара": "Europe/Samara",
    "екатеринбург": "Asia/Yekaterinburg", "красноярск": "Asia/Krasnoyarsk",
    "чехия": "Europe/Prague",
}


class SourceBlocked(RuntimeError):
    pass


class ApiError(RuntimeError):
    def __init__(self, status, detail):
        self.status = status
        super().__init__(f"Catalog API HTTP {status}: {detail}")


def railway_grant():
    # Keep the grant in the client process. The signing key stays on Railway.
    command = "python -c 'import server; print(server.issue_catalog_scan_grant())'"
    result = subprocess.run(
        ["railway", "ssh", *RAILWAY_WEB, command],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    grant = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"[0-9]{1,12}\.[0-9a-f]{32}\.[0-9a-f]{64}", grant):
        raise RuntimeError("could not obtain a catalog scan grant through Railway SSH")
    return grant


def request_api(origin, path, token, payload, *, attempts=3):
    for attempt in range(attempts):
        try:
            return bearer_request(origin + path, token, payload=payload)[1]
        except HTTPError as exc:
            with exc:
                try:
                    response = json.loads(exc.read(8192))
                    message = response.get("error") or exc.reason
                    if exc.code == 409 and isinstance(response.get("job"), dict):
                        message = f"{message} (scan #{response['job'].get('id')})"
                except (ValueError, AttributeError):
                    message = exc.reason
            if attempt + 1 == attempts or exc.code not in RETRYABLE:
                raise ApiError(exc.code, message) from None
        except NETWORK_ERRORS:
            if attempt + 1 == attempts:
                raise
        time.sleep(2 ** attempt)


def read_source(url, host, *, ajax=False, referer=None, strict=False):
    headers = {"User-Agent": "Anime Catalog scan client/1"}
    if ajax:
        headers["X-Requested-With"] = "XMLHttpRequest"
    if referer:
        headers["Referer"] = referer
    for attempt in range(3):
        time.sleep(0.4 if attempt == 0 else 2 ** attempt)
        try:
            with open_validated_url(Request(url, headers=headers), timeout=20, allowed_hosts=(host,),
                                    exact_hosts=strict, allow_redirects=not strict) as response:
                body = response.read(animego_scans.MAX_RESULT_BODY_BYTES + 1)
            if len(body) > animego_scans.MAX_RESULT_BODY_BYTES:
                raise ValueError("source response exceeds scan limit")
            content = body.decode("utf-8", "replace")
            if re.search(r"cf-chl-|challenge-platform|ddos-guard|verify you are human|проверка браузера",
                         content, re.IGNORECASE):
                raise SourceBlocked(f"{host} returned a browser challenge")
            return content
        except HTTPError as exc:
            exc.close()
            if exc.code in {403, 429}:
                raise SourceBlocked(f"{host} returned HTTP {exc.code}") from None
            if attempt == 2 or exc.code not in RETRYABLE:
                raise
        except NETWORK_ERRORS:
            if attempt == 2:
                raise


def animego_player(path, card):
    raw = read_source(animego.BASE_URL + path, "animego.me", ajax=True, referer=card)
    response = json.loads(raw)
    data = response.get("data") if isinstance(response, dict) else None
    content = data.get("content") if isinstance(data, dict) else None
    if not isinstance(content, str):
        raise ValueError("AnimeGO response has no player markup")
    selected, episodes, _, providers = animego.parse_player_content(content)
    unavailable = data.get("content_online")
    reason = animego.parse_unavailable_reason(unavailable) if isinstance(unavailable, str) else None
    return selected, episodes, providers, reason


def announced_episode(reason):
    if re.fullmatch(
        r"Серия вышла \d+ (?:минут\w*|час\w*|день|дня|дней|недел\w*|месяц\w*|год\w*|лет) "
        r"назад Появится здесь сразу как её переведут[.!]?",
        reason or "", re.IGNORECASE,
    ):
        return True
    match = re.match(
        r"эпизод выйдет\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})"
        r"(?:\s+(\d{1,2}):(\d{2}))?(?:\s+\(([^)]+)\))?(?:\s|$)",
        (reason or "").lower(),
    )
    if not match:
        return False
    day, month, year, hour, minute, zone = match.groups()
    try:
        tz_name = RELEASE_ZONES.get(zone)
        tz = ZoneInfo(tz_name) if tz_name else dt.timezone(dt.timedelta(hours=14))
        release = dt.datetime(
            int(year), RELEASE_MONTHS.index(month) + 1, int(day),
            int(hour or 0), int(minute or 0), tzinfo=tz,
        )
    except (ValueError, ZoneInfoNotFoundError):
        return False
    return release > dt.datetime.now(dt.timezone.utc)


def collect_animego(task):
    anime_id = task["anime_id"]
    card = task["url"]
    parsed = urlsplit(card)
    if (parsed.scheme, parsed.netloc) != ("https", "animego.me") or not parsed.path.startswith("/anime/"):
        raise ValueError("invalid AnimeGO title URL")
    if parsed.query or parsed.fragment or animego.parse_anime_id(card) != anime_id:
        raise ValueError("AnimeGO URL does not identify the assigned title")

    selected, episodes, first, initial_reason = animego_player(f"/player/{anime_id}", card)
    episodes = list({episode["id"]: episode for episode in episodes}.values())
    if not episodes and first:
        episodes = [animego.synthetic_episode(anime_id, task["title"])]
    if len(episodes) > animego_scans.MAX_RESULT_EPISODES:
        raise ValueError("AnimeGO episode count exceeds scan limit")
    no_video = []
    unreadable_episodes = 0
    unknown_gaps = 0
    malformed_players = 0
    snapshots = []
    for episode in episodes:
        episode_id = episode["id"]
        try:
            if first and (episode_id in {selected, anime_id * 1000 + 1} or len(episodes) == 1):
                providers, reason = first, initial_reason
            else:
                _, _, providers, reason = animego_player(f"/player/videos/{episode_id}", card)
        except (ValueError, *NETWORK_ERRORS):
            unreadable_episodes += 1
            continue
        unique = {}
        for provider in providers:
            if not provider["embed_url"] or not provider["provider_id"]:
                malformed_players += 1
                continue
            # Keep fallback addresses until the server can apply its URL policy.
            identity = (provider["provider_id"], provider["translation_id"], provider["embed_url"])
            unique.setdefault(identity, provider)
        if unique:
            snapshots.append({"episode": episode, "providers": list(unique.values())})
        elif (reason or "").casefold() == "нет видео":
            number = str(episode["number"] or "")
            no_video.append(number if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", number) else f"#{episode_id}")
        elif not announced_episode(reason):
            unknown_gaps += 1

    errors = []
    if no_video:
        listed = ", ".join(no_video[:8])
        suffix = f" и ещё {len(no_video) - 8}" if len(no_video) > 8 else ""
        errors.append(f"AnimeGO сообщает «Нет видео» для серий: {listed}{suffix}.")
    if unreadable_episodes:
        errors.append(f"Не удалось получить ответ AnimeGO по сериям: {unreadable_episodes}.")
    if unknown_gaps:
        errors.append(f"AnimeGO не вернул плееры или объяснение их отсутствия для серий: {unknown_gaps}.")
    if malformed_players:
        errors.append(f"Пропущено неполных записей о плеерах AnimeGO: {malformed_players}.")
    payload = {"anime_id": anime_id, "episodes": snapshots}
    try:
        detail = read_source(card, "animego.me")
        if not animego.parse_detail(detail)["title"]:
            raise ValueError("AnimeGO title markup could not be read")
        payload["detail_html"] = detail
    except (ValueError, *NETWORK_ERRORS):
        errors.append("Не удалось обновить сведения карточки AnimeGO.")
    if not snapshots and not errors:
        errors.append("AnimeGO не вернул ни одной серии с плеером.")
    payload["full_content_checked"] = not errors and len(snapshots) == len(episodes)
    if errors:
        payload["metadata_error"] = " ".join(errors)
    return payload


def collect_task(task):
    anime_id = task["anime_id"]
    source = task.get("source", "animego")
    if source not in {"animego", "kinogoo"}:
        return "source", {"anime_id": anime_id}
    try:
        if task.get("source_retired"):
            return "results", {"anime_id": anime_id, "error": "Source was retired", "upstream_status": 404}
        if source == "animego":
            return "results", collect_animego(task)
        card, _ = urldefrag(task["url"])
        kinogoo.page_id(card)
        card_host = urlsplit(card).netloc
        strict = card_host == "kinogoo.co"
        embed = kinogoo.player_url(read_source(card, card_host, strict=strict), card)
        player_host = kinogoo.PAGE_PLAYER_HOSTS[card_host]
        snapshots, complete = kinogoo.parse_episode_snapshot(
            read_source(embed, player_host, referer=card, strict=strict), embed, task["season"],
        )
        return "results", {
            "anime_id": anime_id, "episodes": snapshots, "full_content_checked": complete,
            "metadata_error": None if complete else "Kinogoo did not return all episode players",
        }
    except HTTPError as exc:
        return "results", {"anime_id": anime_id, "error": f"{source} HTTP {exc.code}", "upstream_status": exc.code}
    except (ValueError, *NETWORK_ERRORS):
        return "results", {"anime_id": anime_id, "error": f"{source} title could not be checked"}


def run_scan(origin, grant, mode):
    # Creation is not idempotent. Replay only operations under the returned job token.
    created = request_api(origin, "/api/catalog-scans", grant, {"mode": mode}, attempts=1)
    job = created["job"]
    if job["status"] == "completed":
        return job
    prefix = f"/api/animego-scans/{job['id']}"
    kinogoo_block = None

    def post(action, payload):
        return request_api(origin, f"{prefix}/{action}", created["token"], payload)

    def check_tasks(tasks):
        nonlocal kinogoo_block
        for task in tasks:
            try:
                if kinogoo_block and task.get("source") == "kinogoo":
                    raise SourceBlocked(kinogoo_block)
                action, payload = collect_task(task)
            except SourceBlocked as exc:
                if task.get("source") != "kinogoo":
                    raise
                kinogoo_block = str(exc)
                action = "results"
                payload = {"anime_id": task["anime_id"], "error": kinogoo_block}
            try:
                response = post(action, payload)
            except ApiError as exc:
                if action != "results" or exc.status not in {400, 413}:
                    raise
                response = post("results", {
                    "anime_id": task["anime_id"],
                    "error": f"Catalog rejected the source result (HTTP {exc.status})",
                })
            progress = response["job"]
            result = response.get("result") or {}
            detail = f" — {result['error']}" if result.get("error") else ""
            print(f"[{progress['checked_items']}/{progress['total_items']}] {task['title']}{detail}", file=sys.stderr)

    print(f"Scan #{job['id']} ({job['mode']}), {job['total_items']} assigned", file=sys.stderr)
    try:
        check_tasks(created["tasks"])
        if created["discovery"]:
            for page in range(1, animego_scans.MAX_DISCOVERY_PAGES + 1):
                try:
                    path = "/anime" if page == 1 else f"/anime/{page}"
                    html = read_source(animego.BASE_URL + path, "animego.me")
                    payload = {"page": page, "html": html}
                except HTTPError as exc:
                    if exc.code != 404 or page == 1:
                        raise
                    payload = {"page": page, "not_found": True}
                discovered = post("discover", payload)
                check_tasks(discovered["tasks"])
                if discovered["done"]:
                    break
            else:
                raise RuntimeError("AnimeGO discovery did not finish within the page limit")
        if created["yummy_discovery"]:
            for page in range(1, animego_scans.MAX_YUMMY_DISCOVERY_PAGES + 1):
                discovered = post("discover-yummy", {"page": page})
                check_tasks(discovered["tasks"])
                if discovered["done"]:
                    break
            else:
                raise RuntimeError("YummyAnime discovery did not finish within the page limit")
        return post("complete", {})["job"]
    except (Exception, KeyboardInterrupt):
        try:
            stopped = post("complete", {"stopped": True})["job"]
            print(json.dumps(stopped, ensure_ascii=False), file=sys.stderr)
        except Exception as exc:
            print(f"Could not confirm stop for scan #{job['id']}: {exc}", file=sys.stderr)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=sorted(animego_scans.SCAN_MODES), default="partial")
    parser.add_argument("--origin", default=DEFAULT_PRODUCTION_URL)
    args = parser.parse_args(argv)
    try:
        origin = validate_https_url(args.origin, require_origin=True)
        grant = os.environ.get("ANIME_CATALOG_SCAN_GRANT", "").strip()
        if not grant and origin != DEFAULT_PRODUCTION_URL:
            raise ValueError("ANIME_CATALOG_SCAN_GRANT is required for a custom origin")
        job = run_scan(origin, grant or railway_grant(), args.mode)
    except KeyboardInterrupt:
        return 130
    except (RuntimeError, ValueError, OSError, IncompleteRead, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(job, ensure_ascii=False))
    return 0 if job["status"] == "completed" and not job["error_count"] else 1


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
