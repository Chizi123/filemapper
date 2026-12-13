"""Optional external book metadata lookup via OpenLibrary."""

from __future__ import annotations

from typing import Any

import httpx


def search_openlibrary(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Query OpenLibrary search API and return normalized book candidates."""
    resp = httpx.get(
        "https://openlibrary.org/search.json",
        params={"q": query, "limit": limit, "fields": "title,author_name,first_publish_year,key"},
        timeout=10.0,
    )
    resp.raise_for_status()
    docs = resp.json().get("docs", [])
    results: list[dict[str, Any]] = []
    for doc in docs:
        authors = doc.get("author_name") or []
        results.append(
            {
                "title": doc.get("title"),
                "author": ", ".join(authors) if authors else None,
                "year": str(doc["first_publish_year"]) if doc.get("first_publish_year") else None,
                "key": doc.get("key"),
            }
        )
    return results
