"""Validate catalog identities for direct, viewer-region Atomics playback."""

import re
from urllib.parse import parse_qs, urlsplit

import kinogoo


def source_descriptor(source):
    """Return only a verified first-season source; never accept an arbitrary URL."""
    if not source or source["embed_host"] != "api.atomics.ws":
        return None
    if source["provider_id"] != "kinogoo-atomics" or source["anime_source"] != "kinogoo":
        return None
    embed = source["embed_url"]
    number = source["episode_number"]
    if not isinstance(embed, str) or len(embed) > 4096:
        return None
    if not isinstance(number, str) or not re.fullmatch(r"[1-9]\d{0,3}", number):
        return None
    try:
        parsed = urlsplit(embed)
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        page_id = kinogoo.page_id(source["anime_url"])
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != "https" or parsed.netloc != "api.atomics.ws" or parsed.fragment
        or not re.fullmatch(r"/embed/kp/[1-9]\d{0,14}", parsed.path)
        or query != {"season": ["1"], "episode": [number]}
        or urlsplit(source["anime_url"]).netloc != "kinogoo.co"
    ):
        return None
    anime_id, source_id = kinogoo.title_identity(page_id, 1, "kinogoo.co")
    if source["anime_id"] != anime_id or source["anime_source_id"] != source_id:
        return None
    episode_id = source["episode_id"]
    if type(episode_id) is not int or not kinogoo.EPISODE_OFFSET < episode_id < kinogoo.EPISODE_OFFSET + 500_000_000:
        return None
    return {
        "embed_url": embed,
        "season": 1,
        "episode": number,
        "playlist_episode_id": episode_id - kinogoo.EPISODE_OFFSET,
    }
