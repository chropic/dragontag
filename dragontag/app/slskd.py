"""Pinned slskd 0.26.2 REST API adapter used by album completion."""
from __future__ import annotations

from time import monotonic, sleep
from urllib.parse import quote
from uuid import UUID

import requests

API_VERSION = "v0"


class SlskdClient:
    def __init__(
        self, base_url: str, api_key: str, timeout: float = 15.0, *, http=None
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.http = http or requests.Session()
        self.http.headers.update({"X-API-Key": api_key})

    @property
    def api(self) -> str:
        return f"{self.base_url}/api/{API_VERSION}"

    def _request(self, method: str, path: str, **kwargs):
        response = self.http.request(
            method, f"{self.api}{path}", timeout=self.timeout, allow_redirects=False, **kwargs
        )
        response.raise_for_status()
        if 300 <= response.status_code < 400:
            raise requests.HTTPError("Unexpected redirect from slskd", response=response)
        if response.status_code == 204 or method in {"PUT", "DELETE"}:
            return None
        return response.json()

    def start_search(self, query: str) -> str:
        search = self._request(
            "POST",
            "/searches",
            json={
                "searchText": query,
                "searchTimeout": 8000,  # slskd 0.26.2 passes milliseconds to Soulseek.NET.
                "responseLimit": 40,
                "fileLimit": 400,
            },
        )
        return str(UUID(str(search["id"])))

    def search_responses(self, search_id: str, ctx=None) -> list[dict]:
        search_id = str(UUID(search_id))
        deadline = monotonic() + 60
        try:
            while monotonic() < deadline:
                if ctx:
                    ctx.check_cancelled()
                state = self._request("GET", f"/searches/{search_id}")
                if state.get("isComplete"):
                    responses = self._request("GET", f"/searches/{search_id}/responses")
                    return responses if isinstance(responses, list) else []
                sleep(0.5)
        except Exception as exc:
            from .tasks import TaskCancelled

            if isinstance(exc, TaskCancelled):
                try:
                    self.cancel_search(search_id)
                except requests.RequestException:
                    pass
            raise
        try:
            self.cancel_search(search_id)
        except requests.RequestException:
            pass
        raise TimeoutError("slskd search did not complete within 60 seconds")

    def cancel_search(self, search_id: str) -> None:
        self._request("PUT", f"/searches/{UUID(search_id)}")

    def enqueue_download(
        self,
        *,
        username: str,
        filename: str,
        size: int,
        search_id: str | None,
        batch_id: str,
        destination: str,
    ) -> dict:
        return self._request(
            "POST",
            "/transfers/downloads/batches",
            json={
                "id": str(UUID(batch_id)),
                "searchId": str(UUID(search_id)) if search_id else None,
                "username": username,
                "files": [{"filename": filename, "size": size}],
                "options": {"destination": destination},
            },
        )

    def get_batch(self, batch_id: str) -> dict:
        return self._request(
            "GET", f"/transfers/downloads/batches/{UUID(batch_id)}"
        )

    def cancel_download(self, username: str, transfer_id: str) -> None:
        self._request(
            "DELETE",
            f"/transfers/downloads/{quote(username, safe='')}/{UUID(transfer_id)}",
        )
