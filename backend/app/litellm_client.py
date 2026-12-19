from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from app.money import ZERO, to_decimal, to_micro_dollar_down


class LiteLLMError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


@dataclass(frozen=True)
class LiteLLMUserInfo:
    user_id: str
    spend: Decimal
    max_budget: Decimal | None
    user_email: str | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class LiteLLMGeneratedKey:
    key: str
    token_ref: str
    key_alias: str | None = None
    raw: dict[str, Any] | None = None


@dataclass(frozen=True)
class LiteLLMModelGroup:
    model_group: str
    max_input_tokens: int
    max_output_tokens: int
    input_cost_per_token: Decimal
    output_cost_per_token: Decimal


def compute_worst_case_request_cost(model_groups: list[LiteLLMModelGroup]) -> Decimal:
    """Compute max(max_input_tokens * input_cost + max_output_tokens * output_cost).

    Design §4.4 / §4.9: uses LiteLLM /model_group/info metadata directly.
    """
    worst = ZERO
    for mg in model_groups:
        cost = (
            Decimal(mg.max_input_tokens) * mg.input_cost_per_token
            + Decimal(mg.max_output_tokens) * mg.output_cost_per_token
        )
        if cost > worst:
            worst = cost
    return worst


class LiteLLMClient:
    """Async adapter for LiteLLM Proxy management API (locked to v1.108.2 semantics)."""

    def __init__(
        self,
        base_url: str,
        master_key: str,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._master_key = master_key
        self._max_retries = max_retries
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_seconds,
            headers={"Authorization": f"Bearer {master_key}"} if master_key else {},
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry: bool = False,
    ) -> Any:
        attempts = (self._max_retries + 1) if retry else 1
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                resp = await self._client.request(method, path, params=params, json=json_body)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    continue
                raise LiteLLMError(f"LiteLLM transport error on {method} {path}: {exc}") from exc

            if resp.status_code >= 500 and attempt + 1 < attempts:
                continue

            if resp.status_code >= 400:
                try:
                    body = resp.json()
                except ValueError:
                    body = resp.text
                raise LiteLLMError(
                    f"LiteLLM {method} {path} failed with HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    body=body,
                )

            if not resp.content:
                return {}
            return resp.json()

        raise LiteLLMError(f"LiteLLM {method} {path} failed: {last_exc}")

    async def create_user(
        self,
        *,
        user_id: str,
        user_email: str,
        max_budget: Decimal = ZERO,
    ) -> dict[str, Any]:
        """POST /user/new with internal_user_viewer, no password, no budget_duration."""
        payload = {
            "user_id": user_id,
            "user_email": user_email,
            "user_role": "internal_user_viewer",
            "max_budget": float(to_micro_dollar_down(max_budget)),
            "budget_duration": None,
            "auto_create_key": False,
        }
        return await self._request("POST", "/user/new", json_body=payload)

    async def update_user_budget(self, *, user_id: str, max_budget: Decimal) -> dict[str, Any]:
        """POST /user/update with max_budget rounded DOWN to 6 decimals (micro-dollar)."""
        budget_micro = to_micro_dollar_down(max_budget)
        payload = {
            "user_id": user_id,
            "max_budget": float(budget_micro),
        }
        return await self._request("POST", "/user/update", json_body=payload)

    async def update_user_email(self, *, user_id: str, user_email: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/user/update",
            json_body={"user_id": user_id, "user_email": user_email},
        )

    async def get_user_info(self, user_id: str) -> LiteLLMUserInfo:
        """GET /v2/user/info?user_id=...

        Real LiteLLM v1.108.2 returns a flat object at top level (no ``user_info``
        wrapper, no ``blocked``, and no ``max_parallel_requests`` fields).
        """
        data = await self._request("GET", "/v2/user/info", params={"user_id": user_id}, retry=True)
        info = data if isinstance(data, dict) else {}
        if "user_info" in info and isinstance(info["user_info"], dict):
            info = info["user_info"]
        max_budget_raw = info.get("max_budget")
        return LiteLLMUserInfo(
            user_id=info.get("user_id", user_id),
            spend=to_decimal(info.get("spend", 0)),
            max_budget=to_decimal(max_budget_raw) if max_budget_raw is not None else None,
            user_email=info.get("user_email"),
            raw=data if isinstance(data, dict) else None,
        )

    async def list_users(self, *, page: int = 1, page_size: int = 100) -> tuple[list[LiteLLMUserInfo], int]:
        """GET /user/list -> (users, total_pages)."""
        data = await self._request(
            "GET",
            "/user/list",
            params={"page": page, "page_size": page_size},
            retry=True,
        )
        raw_users = data.get("users", []) if isinstance(data, dict) else []
        total_pages = int(data.get("total_pages", 1)) if isinstance(data, dict) else 1
        result: list[LiteLLMUserInfo] = []
        for item in raw_users:
            if not isinstance(item, dict) or not item.get("user_id"):
                continue
            max_budget_raw = item.get("max_budget")
            result.append(
                LiteLLMUserInfo(
                    user_id=str(item["user_id"]),
                    spend=to_decimal(item.get("spend", 0)),
                    max_budget=to_decimal(max_budget_raw) if max_budget_raw is not None else None,
                    user_email=item.get("user_email"),
                    raw=item,
                )
            )
        return result, total_pages

    async def generate_key(
        self,
        *,
        user_id: str,
        max_parallel_requests: int,
        key_alias: str | None = None,
        allowed_routes: list[str] | None = None,
    ) -> LiteLLMGeneratedKey:
        """POST /key/generate bound to user_id, no key max_budget, explicit max_parallel_requests."""
        payload: dict[str, Any] = {
            "user_id": user_id,
            "max_parallel_requests": max_parallel_requests,
            "allowed_routes": allowed_routes or ["llm_api_routes"],
        }
        if key_alias:
            payload["key_alias"] = key_alias
        data = await self._request("POST", "/key/generate", json_body=payload)
        key = str(data.get("key", ""))
        token_ref = str(data.get("token", ""))
        if not key or not token_ref:
            raise LiteLLMError("LiteLLM /key/generate response missing key or token", body=data)
        return LiteLLMGeneratedKey(
            key=key,
            token_ref=token_ref,
            key_alias=data.get("key_alias") or key_alias,
            raw=data if isinstance(data, dict) else None,
        )

    async def delete_key(self, key_ref: str) -> dict[str, Any]:
        """POST /key/delete by key hash/token ref."""
        return await self._request("POST", "/key/delete", json_body={"keys": [key_ref]})

    async def list_keys(
        self,
        *,
        user_id: str,
        page: int = 1,
        page_size: int = 100,
        return_full_object: bool = True,
    ) -> tuple[list[str], int]:
        """GET /key/list?user_id=... -> (list of token hashes, total_pages)."""
        data = await self._request(
            "GET",
            "/key/list",
            params={
                "user_id": user_id,
                "page": page,
                "page_size": page_size,
                "return_full_object": str(return_full_object).lower(),
            },
            retry=True,
        )
        raw_keys = data.get("keys", []) if isinstance(data, dict) else []
        total_pages = int(data.get("total_pages", 1)) if isinstance(data, dict) else 1
        refs: list[str] = []
        for item in raw_keys:
            if isinstance(item, str):
                refs.append(item)
            elif isinstance(item, dict) and item.get("token"):
                refs.append(str(item["token"]))
        return refs, total_pages

    async def get_daily_activity(
        self,
        *,
        user_id: str,
        start_date: str,
        end_date: str,
        timezone_offset_minutes: int,
        page: int = 1,
        page_size: int = 100,
        include_current_utc_day: bool = True,
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/user/daily/activity",
            params={
                "user_id": user_id,
                "start_date": start_date,
                "end_date": end_date,
                "timezone": timezone_offset_minutes,
                "page": page,
                "page_size": page_size,
                "include_current_utc_day": str(include_current_utc_day).lower(),
            },
            retry=True,
        )

    async def get_daily_activity_aggregated(
        self,
        *,
        user_id: str,
        start_date: str,
        end_date: str,
        timezone_offset_minutes: int,
        include_current_utc_day: bool = True,
    ) -> dict[str, Any]:
        """GET /user/daily/activity/aggregated (POC-09b primary choice, non-Beta).

        Note (LiteLLM v1.108.2 contract): ``metrics.api_requests`` also counts
        HTTP 422 budget-rejected requests, and ``breakdown.models`` keys include
        provider prefixes (e.g. ``openai/fake-small``) whereas
        ``breakdown.model_groups`` uses unprefixed model group names.
        """
        return await self._request(
            "GET",
            "/user/daily/activity/aggregated",
            params={
                "user_id": user_id,
                "start_date": start_date,
                "end_date": end_date,
                "timezone": timezone_offset_minutes,
                "include_current_utc_day": str(include_current_utc_day).lower(),
            },
            retry=True,
        )

    async def get_model_group_info(self) -> list[LiteLLMModelGroup]:
        data = await self._request("GET", "/model_group/info", retry=True)
        items = data.get("data", []) if isinstance(data, dict) else []
        groups: list[LiteLLMModelGroup] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            groups.append(
                LiteLLMModelGroup(
                    model_group=str(item.get("model_group", "")),
                    max_input_tokens=int(item.get("max_input_tokens") or 0),
                    max_output_tokens=int(item.get("max_output_tokens") or 0),
                    input_cost_per_token=to_decimal(item.get("input_cost_per_token") or 0),
                    output_cost_per_token=to_decimal(item.get("output_cost_per_token") or 0),
                )
            )
        return groups
