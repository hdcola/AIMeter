"""Contract tests against a live LiteLLM Proxy instance (v1.108.2).

Reads LITELLM_BASE_URL / LITELLM_MASTER_KEY from repository .env (via app.config.Settings)
or environment variables. Never prints secret keys or tokens.
All temporary users use prefix ``test-contract-<timestamp>-*`` and are deleted in cleanup.
"""

from __future__ import annotations

import asyncio
import os
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from app.config import Settings
from app.litellm_client import (
    LiteLLMClient,
    LiteLLMError,
    compute_worst_case_request_cost,
)
from app.services.usage_service import _aggregate_activity_payload

CONTRACT_PREFIX = f"test-contract-{int(time.time())}"
REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = REPO_ROOT / ".env"


def _load_litellm_settings() -> tuple[str, str, str]:
    settings = Settings(_env_file=ENV_FILE if ENV_FILE.exists() else None)
    base_url = os.getenv("LITELLM_BASE_URL", settings.litellm_base_url).rstrip("/")
    master_key = os.getenv("LITELLM_MASTER_KEY", settings.litellm_master_key)
    if not master_key:
        pytest.skip("LITELLM_MASTER_KEY is not configured; skipping live contract tests.")
    # Derive user-facing proxy URL (same as base_url locally)
    proxy_url = base_url
    return base_url, master_key, proxy_url


async def _delete_user_raw(base_url: str, master_key: str, user_id: str) -> httpx.Response:
    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=10.0,
        headers={"Authorization": f"Bearer {master_key}"},
    ) as raw:
        return await raw.post("/user/delete", json={"user_ids": [user_id]})


async def _list_all_users(client: LiteLLMClient) -> list[str]:
    found: list[str] = []
    page = 1
    while True:
        users, total_pages = await client.list_users(page=page, page_size=100)
        found.extend(u.user_id for u in users)
        if page >= max(total_pages, 1):
            break
        page += 1
    return found


async def _chat_completion(
    proxy_url: str,
    api_key: str,
    *,
    model: str = "fake-small",
    content: str = "hi [fake:out=1]",
    timeout: float = 15.0,
) -> httpx.Response:
    async with httpx.AsyncClient(
        base_url=proxy_url,
        timeout=timeout,
        headers={"Authorization": f"Bearer {api_key}"},
    ) as raw:
        return await raw.post(
            "/v1/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": content}],
            },
        )


async def _wait_for_spend_at_least(
    client: LiteLLMClient,
    user_id: str,
    expected_min: Decimal,
    *,
    timeout_seconds: float = 35.0,
) -> Decimal:
    deadline = time.monotonic() + timeout_seconds
    last_spend = Decimal("0")
    while time.monotonic() < deadline:
        info = await client.get_user_info(user_id)
        last_spend = info.spend
        if last_spend >= expected_min:
            return last_spend
        await asyncio.sleep(1.0)
    return last_spend


@pytest_asyncio.fixture(scope="function")
async def contract_env():
    base_url, master_key, proxy_url = _load_litellm_settings()
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as probe:
            resp = await probe.get("/health/liveliness")
            if resp.status_code != 200:
                pytest.skip(f"LiteLLM not healthy at {base_url}: HTTP {resp.status_code}")
    except httpx.HTTPError as exc:
        pytest.skip(f"LiteLLM unreachable at {base_url}: {exc}")

    client = LiteLLMClient(base_url=base_url, master_key=master_key, timeout_seconds=15.0, max_retries=1)
    created_users: list[str] = []
    created_keys: list[str] = []

    ctx = {
        "client": client,
        "base_url": base_url,
        "master_key": master_key,
        "proxy_url": proxy_url,
        "created_users": created_users,
        "created_keys": created_keys,
        "prefix": CONTRACT_PREFIX,
    }
    try:
        yield ctx
    finally:
        # Clean up keys first, then users
        for ref in list(reversed(created_keys)):
            try:
                await client.delete_key(ref)
            except LiteLLMError:
                pass
        for uid in list(reversed(created_users)):
            try:
                await _delete_user_raw(base_url, master_key, uid)
            except httpx.HTTPError:
                pass
        await client.aclose()


@pytest.mark.asyncio
async def test_01_model_group_info_contract(contract_env: dict[str, Any]):
    client: LiteLLMClient = contract_env["client"]
    groups = await client.get_model_group_info()
    assert len(groups) >= 2

    by_name = {g.model_group: g for g in groups}
    assert "fake-small" in by_name
    assert "fake-pro" in by_name

    small = by_name["fake-small"]
    assert isinstance(small.max_input_tokens, int) and small.max_input_tokens > 0
    assert isinstance(small.max_output_tokens, int) and small.max_output_tokens > 0
    assert small.input_cost_per_token > 0
    assert small.output_cost_per_token > 0

    pro = by_name["fake-pro"]
    assert pro.max_input_tokens == 128000
    assert pro.max_output_tokens == 8000
    assert pro.input_cost_per_token == Decimal("0.00001")
    assert pro.output_cost_per_token == Decimal("0.00003")

    worst = compute_worst_case_request_cost(groups)
    assert worst == Decimal("1.52")


@pytest.mark.asyncio
async def test_02_user_crud_and_list_contract(contract_env: dict[str, Any]):
    client: LiteLLMClient = contract_env["client"]
    uid = f"{contract_env['prefix']}-crud"
    email = f"{uid}@example.test"
    contract_env["created_users"].append(uid)

    # POST /user/new
    created = await client.create_user(user_id=uid, user_email=email, max_budget=Decimal("0"))
    assert isinstance(created, dict)
    assert created.get("user_id") == uid
    assert created.get("user_email") == email
    assert created.get("user_role") == "internal_user_viewer"
    assert created.get("budget_duration") is None

    # GET /v2/user/info — real v1.108.2 returns a flat object (NO "user_info" wrapper)
    info = await client.get_user_info(uid)
    assert info.user_id == uid
    assert info.user_email == email
    assert info.spend == Decimal("0")
    assert info.max_budget == Decimal("0")
    assert isinstance(info.raw, dict)
    assert "user_info" not in info.raw
    assert "blocked" not in info.raw
    assert "max_parallel_requests" not in info.raw
    assert info.raw.get("budget_duration") is None
    assert info.raw.get("budget_reset_at") is None
    expected_keys = {
        "user_id",
        "user_email",
        "user_role",
        "spend",
        "max_budget",
        "budget_duration",
        "budget_reset_at",
    }
    assert expected_keys.issubset(info.raw.keys())

    # Duplicate user_id on POST /user/new must fail (never silently overwrite)
    with pytest.raises(LiteLLMError) as dup_exc:
        await client.create_user(user_id=uid, user_email=f"dup-{email}", max_budget=Decimal("0"))
    assert dup_exc.value.status_code in (400, 409)

    # POST /user/update budget (verify ROUND_DOWN to 6 decimals)
    upd = await client.update_user_budget(user_id=uid, max_budget=Decimal("1.23456799"))
    assert isinstance(upd, dict)
    info_after_budget = await client.get_user_info(uid)
    assert info_after_budget.max_budget == Decimal("1.234567")
    assert info_after_budget.spend == Decimal("0")

    # POST /user/update email (must not clobber max_budget)
    new_email = f"{uid}-updated@example.test"
    upd_email = await client.update_user_email(user_id=uid, user_email=new_email)
    assert isinstance(upd_email, dict)
    info_after_email = await client.get_user_info(uid)
    assert info_after_email.user_email == new_email
    assert info_after_email.max_budget == Decimal("1.234567")

    # GET /user/list pagination & field presence
    page1_users, total_pages = await client.list_users(page=1, page_size=100)
    assert total_pages >= 1
    found_user = None
    for p in range(1, total_pages + 1):
        users, tp = await client.list_users(page=p, page_size=100)
        assert tp == total_pages
        for u in users:
            if u.user_id == uid:
                found_user = u
                break
        if found_user is not None:
            break
    assert found_user is not None, f"Created user {uid} not found in /user/list"
    assert found_user.max_budget == Decimal("1.234567")
    assert found_user.spend == Decimal("0")
    assert found_user.user_email == new_email

    # Nonexistent user contract on /v2/user/info
    missing_uid = f"{contract_env['prefix']}-does-not-exist"
    with pytest.raises(LiteLLMError) as exc_info:
        await client.get_user_info(missing_uid)
    assert exc_info.value.status_code in (400, 404)


@pytest.mark.asyncio
async def test_03_key_lifecycle_and_allowed_routes_contract(contract_env: dict[str, Any]):
    client: LiteLLMClient = contract_env["client"]
    base_url: str = contract_env["base_url"]
    uid = f"{contract_env['prefix']}-keys"
    contract_env["created_users"].append(uid)

    await client.create_user(user_id=uid, user_email=f"{uid}@example.test", max_budget=Decimal("1"))

    k1 = await client.generate_key(user_id=uid, max_parallel_requests=2, key_alias=f"{uid}-k1")
    contract_env["created_keys"].append(k1.token_ref)
    assert k1.key.startswith("sk-")
    assert len(k1.token_ref) == 64  # SHA-256 hex digest
    assert k1.key_alias == f"{uid}-k1"
    assert k1.raw is not None
    assert k1.raw.get("max_budget") is None
    assert k1.raw.get("max_parallel_requests") == 2

    k2 = await client.generate_key(user_id=uid, max_parallel_requests=1, key_alias=f"{uid}-k2")
    contract_env["created_keys"].append(k2.token_ref)

    # GET /key/list with return_full_object=True and False
    refs_full, tp_full = await client.list_keys(user_id=uid, return_full_object=True)
    refs_short, tp_short = await client.list_keys(user_id=uid, return_full_object=False)
    assert tp_full == 1 and tp_short == 1
    assert set(refs_full) == {k1.token_ref, k2.token_ref}
    assert set(refs_short) == {k1.token_ref, k2.token_ref}

    # allowed_routes=["llm_api_routes"] must block management endpoints
    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=10.0,
        headers={"Authorization": f"Bearer {k1.key}"},
    ) as user_http:
        r_info = await user_http.get("/v2/user/info", params={"user_id": uid})
        r_gen = await user_http.post("/key/generate", json={"user_id": uid})
    assert r_info.status_code == 403
    assert r_gen.status_code == 403

    # POST /key/delete removes key cleanly
    del_resp = await client.delete_key(k2.token_ref)
    assert isinstance(del_resp, dict)
    contract_env["created_keys"].remove(k2.token_ref)

    refs_after, _ = await client.list_keys(user_id=uid, return_full_object=True)
    assert refs_after == [k1.token_ref]

    # Deleting k1 too
    await client.delete_key(k1.token_ref)
    contract_env["created_keys"].remove(k1.token_ref)
    refs_empty, _ = await client.list_keys(user_id=uid, return_full_object=True)
    assert refs_empty == []

    # Deleting an already-deleted key returns 404/400 (contract check)
    with pytest.raises(LiteLLMError) as del_exc:
        await client.delete_key(k1.token_ref)
    assert del_exc.value.status_code in (400, 404)


@pytest.mark.asyncio
async def test_04_budget_exhaustion_422_recovery_and_daily_activity(contract_env: dict[str, Any]):
    client: LiteLLMClient = contract_env["client"]
    proxy_url: str = contract_env["proxy_url"]
    uid = f"{contract_env['prefix']}-budget"
    contract_env["created_users"].append(uid)

    await client.create_user(user_id=uid, user_email=f"{uid}@example.test", max_budget=Decimal("0"))
    key = await client.generate_key(user_id=uid, max_parallel_requests=2, key_alias=f"{uid}-k")
    contract_env["created_keys"].append(key.token_ref)

    # max_budget == 0 must reject with HTTP 422
    r_zero = await _chat_completion(proxy_url, key.key, content="hello [fake:out=10]")
    assert r_zero.status_code == 422

    # Raise budget to exact cost of 400 chars prompt (100 tokens * 1e-6 = 0.0001)
    # plus 1000 completion tokens (1000 * 2e-6 = 0.0020) => 0.0021
    # Note: FakeLLM uses ceil(chars/4); message framing may add overhead, so measure actual spend first.
    await client.update_user_budget(user_id=uid, max_budget=Decimal("0.0021"))
    r_ok = await _chat_completion(
        proxy_url,
        key.key,
        model="fake-small",
        content=("a" * 380) + " [fake:out=1000]",
    )
    assert r_ok.status_code == 200, f"Expected 200, got {r_ok.status_code}: {r_ok.text[:200]}"

    spend = await _wait_for_spend_at_least(client, uid, Decimal("0.0020"), timeout_seconds=35.0)
    assert spend > Decimal("0"), "spend did not update within 35s"

    # Set max_budget == exact current spend to test >= boundary deterministically
    await client.update_user_budget(user_id=uid, max_budget=spend)
    r_eq = await _chat_completion(proxy_url, key.key, content="hi [fake:out=1]")
    assert r_eq.status_code == 422, f"Expected 422 at spend==max_budget ({spend}), got {r_eq.status_code}"

    # Recovery after raising max_budget
    await client.update_user_budget(user_id=uid, max_budget=Decimal("10"))
    r_rec = await _chat_completion(proxy_url, key.key, content="hi [fake:out=1]")
    assert r_rec.status_code == 200

    # Verify spend never decreases after max_budget updates
    info_before = await client.get_user_info(uid)
    await client.update_user_budget(user_id=uid, max_budget=Decimal("5"))
    info_after = await client.get_user_info(uid)
    assert info_after.spend >= info_before.spend
    assert info_after.max_budget == Decimal("5")

    # Wait briefly for the recovery call's spend to settle before querying daily activity
    spend_final = await _wait_for_spend_at_least(
        client,
        uid,
        spend + Decimal("0.000001"),
        timeout_seconds=30.0,
    )

    today = datetime.now(UTC).date()
    start_date = (today - timedelta(days=1)).isoformat()
    end_date = today.isoformat()

    # GET /user/daily/activity/aggregated (primary choice)
    agg_utc = await client.get_daily_activity_aggregated(
        user_id=uid,
        start_date=start_date,
        end_date=end_date,
        timezone_offset_minutes=0,
        include_current_utc_day=True,
    )
    assert isinstance(agg_utc, dict)
    assert "results" in agg_utc and isinstance(agg_utc["results"], list)
    assert "metadata" in agg_utc and isinstance(agg_utc["metadata"], dict)

    agg_spend, prompt_tok, comp_tok, reqs, models, daily_rows = _aggregate_activity_payload(agg_utc)
    assert reqs >= 2
    assert prompt_tok > 0
    assert comp_tok >= 1000
    # Real LiteLLM v1.108.2 keys breakdown.models by provider-prefixed name (e.g. "openai/fake-small"),
    # while breakdown.model_groups uses the model group name ("fake-small").
    # _aggregate_activity_payload prefers model_groups (falling back to prefix-normalized models).
    assert any("fake-small" in name for name in models), f"Unexpected model keys: {list(models.keys())}"
    assert "fake-small" in models
    assert len(daily_rows) >= 1
    assert abs(agg_spend - spend_final) < Decimal("0.0001"), (
        f"aggregated spend {agg_spend} differs from user info spend {spend_final}"
    )

    # Check raw breakdown.models uses provider-prefixed name and breakdown.model_groups uses "fake-small"
    day0 = agg_utc["results"][0]
    day_metrics = day0.get("metrics", {})
    assert "api_requests" in day_metrics
    assert "spend" in day_metrics
    assert "prompt_tokens" in day_metrics
    assert "completion_tokens" in day_metrics
    day_models = (day0.get("breakdown") or {}).get("models") or {}
    assert "openai/fake-small" in day_models
    day_model_groups = (day0.get("breakdown") or {}).get("model_groups") or {}
    assert "fake-small" in day_model_groups

    # Verify timezone offset parameter acceptance (UTC+8 => -480)
    agg_tz = await client.get_daily_activity_aggregated(
        user_id=uid,
        start_date=start_date,
        end_date=end_date,
        timezone_offset_minutes=-480,
        include_current_utc_day=True,
    )
    assert isinstance(agg_tz, dict) and "results" in agg_tz

    # GET /user/daily/activity (Beta fallback)
    daily_raw = await client.get_daily_activity(
        user_id=uid,
        start_date=start_date,
        end_date=end_date,
        timezone_offset_minutes=0,
        page=1,
        page_size=100,
        include_current_utc_day=True,
    )
    assert isinstance(daily_raw, dict)
    assert "results" in daily_raw and "metadata" in daily_raw


@pytest.mark.asyncio
async def test_05_key_max_parallel_requests_429_contract(contract_env: dict[str, Any]):
    client: LiteLLMClient = contract_env["client"]
    proxy_url: str = contract_env["proxy_url"]
    uid = f"{contract_env['prefix']}-parallel"
    contract_env["created_users"].append(uid)

    await client.create_user(user_id=uid, user_email=f"{uid}@example.test", max_budget=Decimal("10"))
    key = await client.generate_key(user_id=uid, max_parallel_requests=2, key_alias=f"{uid}-p2")
    contract_env["created_keys"].append(key.token_ref)

    tasks = [
        _chat_completion(
            proxy_url,
            key.key,
            model="fake-small",
            content="parallel [fake:delay=2500] [fake:out=1]",
            timeout=20.0,
        )
        for _ in range(4)
    ]
    responses = await asyncio.gather(*tasks)
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 200, 429, 429], f"Expected [200, 200, 429, 429], got {statuses}"
