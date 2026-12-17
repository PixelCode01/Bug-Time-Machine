from __future__ import annotations

from typing import Any

import httpx

from shared.constants import HEADER_TOKEN


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class BtmClient:
    def __init__(self, api_url: str, api_token: str, *, timeout: float = 15.0) -> None:
        self._http = httpx.Client(
            base_url=api_url.rstrip("/"),
            headers={HEADER_TOKEN: api_token, "accept": "application/json"},
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as err:
            raise ApiError(0, "NETWORK_ERROR", str(err)) from err
        if response.status_code >= 400:
            code, message = "HTTP_ERROR", response.text[:200]
            try:
                error = response.json().get("error", {})
                code, message = error.get("code", code), error.get("message", message)
            except (ValueError, AttributeError):
                pass
            raise ApiError(response.status_code, code, message)
        return response.json()

    def list_crashes(self, status: str | None, limit: int) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        return dict(self._request("GET", "/crashes", params=params))

    def get_crash(self, crash_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/crashes/{crash_id}"))

    def get_payload(self, crash_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/crashes/{crash_id}/payload"))

    def resolve(self, crash_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return dict(self._request("POST", f"/crashes/{crash_id}/resolve", json=body))

    def submit_crash(self, report_json: str) -> dict[str, Any]:
        return dict(
            self._request("POST", "/crashes", content=report_json, headers={"content-type": "application/json"})
        )

    def trigger(self, scenario_id: str) -> dict[str, Any]:
        return dict(self._request("POST", f"/demo/trigger/{scenario_id}"))
