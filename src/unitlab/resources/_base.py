from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from unitlab.client import UnitlabClient


class Namespace:
    def __init__(self, client: UnitlabClient):
        self._client = client

    @property
    def _api(self):
        return self._client._api

    def _all_pages(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        check: Callable[[Any], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Every row of a paged list. ``check`` sees the first answer, so a
        caller can refuse an older server's answer before more pages are read.
        """
        payload = self._api.get(endpoint, params=params)
        if check is not None:
            check(payload)
        if isinstance(payload, list):
            return payload
        rows = list(payload.get("results", []))
        next_url = payload.get("next")
        while next_url:
            parsed = urlsplit(next_url)
            page = self._api.get(
                f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
            )
            rows.extend(page.get("results", []))
            next_url = page.get("next")
        return rows


def identifier(value: Any) -> str:
    candidate = getattr(value, "id", value)
    return str(candidate)
