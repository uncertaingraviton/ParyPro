"""Latest @tridenthyderabad video posts (reels) for the Home page embeds.

Reads the public profile embed (no login). Videos are preferred; if fewer than
`limit` videos are present the newest other posts fill the remaining slots.
"""

from __future__ import annotations

import re

import requests

from instagram import CRAWLER_HEADERS, HANDLE


def get_reels(limit: int = 3) -> list[str]:
    resp = requests.get(
        f"https://www.instagram.com/{HANDLE}/embed/",
        headers=CRAWLER_HEADERS,
        timeout=25,
    )
    resp.raise_for_status()
    text = resp.text.replace('\\"', '"')
    videos: list[str] = []
    others: list[str] = []
    for m in re.finditer(r'"shortcode":"([A-Za-z0-9_-]+)"', text):
        code = m.group(1)
        if code in videos or code in others:
            continue
        window = text[max(0, m.start() - 600) : m.start() + 200]
        flags = re.findall(r'"is_video":(true|false)', window)
        (videos if flags and flags[-1] == "true" else others).append(code)
    picked = (videos + others)[:limit]
    if not picked:
        raise RuntimeError("no posts found in profile embed")
    return picked
