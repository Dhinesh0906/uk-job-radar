"""Public web search for Discovery and Scan."""

from __future__ import annotations

import asyncio
import os

import httpx
from ddgs import DDGS


def search_public(query: str, max_results: int = 7) -> list[dict[str, str]]:
    for backend in ("google", "bing"):
        try:
            rows = DDGS(timeout=7).text(query, max_results=max_results, region="uk-en", backend=backend)
        except Exception:
            continue
        if rows:
            return [{"title": row.get("title", ""), "snippet": row.get("body", ""), "url": row.get("href", "")}
                    for row in rows]
    return []


async def indexed_search(client: httpx.AsyncClient, query: str, *, recent: bool = True) -> list[dict[str, str]]:
    key = os.getenv("BRAVE_SEARCH_API_KEY", "").strip()
    if key:
        try:
            params = {"q": query, "country": "GB", "search_lang": "en", "count": 10, "text_decorations": "false"}
            if recent:
                params["freshness"] = "pm"
            response = await client.get(
                "https://api.search.brave.com/res/v1/web/search",
                params=params,
                headers={"X-Subscription-Token": key}, timeout=10, follow_redirects=False,
            )
            response.raise_for_status()
            return [{"title": row.get("title", ""), "snippet": row.get("description", ""), "url": row.get("url", "")}
                    for row in response.json().get("web", {}).get("results", [])]
        except (httpx.HTTPError, ValueError):
            # A failed optional search provider should not prevent the scanner from working.
            pass
    return await asyncio.to_thread(search_public, query)
