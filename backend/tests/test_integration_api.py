from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.litellm_client import LiteLLMClient
from app.models import Alert, BillingCycle, Notification, User, UserKey
from app.services.balance_cache import BalanceCache
from app.services.billing import close_and_roll_cycle, compute_prorated_min_fee
from app.tasks import run_month_end_reminder_task, run_reconcile_task
from tests.conftest import LITELLM_BASE_URL, seed_admin


async def _login(client: AsyncClient, email: str, password: str) -> str:
    resp = await client.post("/api/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


@pytest.mark.asyncio
async def test_health_endpoint(app_client: AsyncClient):
    resp = await app_client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_full_m1_user_lifecycle_and_security(
    app_client: AsyncClient,
    db_session_factory: async_sessionmaker[AsyncSession],
):
    _, admin_email, admin_pw = await seed_admin(db_session_factory)
    admin_csrf = await _login(app_client, admin_email, admin_pw)
    admin_headers = {"X-CSRF-Token": admin_csrf}

    # CSRF must be enforced on state-changing requests
    bad_csrf = await app_client.put("/admin/config/default_min_fee", json={"value": "50.00"})
    assert bad_csrf.status_code == 403

    # Update system config
    cfg_resp = await app_client.put(
        "/admin/config/default_min_fee",
        json={"value": "50.00"},
        headers=admin_headers,
    )
    assert cfg_resp.status_code == 200
    assert cfg_resp.json()["value"] == "50.00"

    litellm_state = {"spend": 0.0, "max_budget": 0.0, "key_counter": 0}
    call_log: list[str] = []

    def handle_user_info(request: httpx.Request) -> httpx.Response:
        uid = request.url.params.get("user_id", "")
        return httpx.Response(
            200,
            json={
                "user_id": uid,
                "spend": litellm_state["spend"],
                "max_budget": litellm_state["max_budget"],
                "budget_duration": None,
                "budget_reset_at": None,
            },
        )

    def handle_user_update(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content)
        call_log.append(f"update_budget:{body.get('max_budget')}")
        if "max_budget" in body:
            litellm_state["max_budget"] = body["max_budget"]
        return httpx.Response(200, json=body)

    def handle_key_generate(request: httpx.Request) -> httpx.Response:
        litellm_state["key_counter"] += 1
        n = litellm_state["key_counter"]
        call_log.append(f"key_generate:{n}")
        return httpx.Response(
            200,
            json={"key": f"sk-user-key-0000{n}", "token": f"hash-{n}", "key_alias": f"alias-{n}"},
        )

    def handle_key_delete(request: httpx.Request) -> httpx.Response:
        call_log.append("key_delete")
        return httpx.Response(200, json={"deleted_keys": 1})

    with respx.mock(base_url=LITELLM_BASE_URL) as mock:
        mock.post("/user/new").mock(return_value=httpx.Response(200, json={"user_id": "ok"}))
        mock.get("/v2/user/info").mock(side_effect=handle_user_info)
        mock.post("/user/update").mock(side_effect=handle_user_update)
        mock.post("/key/generate").mock(side_effect=handle_key_generate)
        mock.post("/key/delete").mock(side_effect=handle_key_delete)

        # Admin creates user
        create_resp = await app_client.post(
            "/admin/users",
            json={"email": "alice@test.com"},
            headers=admin_headers,
        )
        assert create_resp.status_code == 201, create_resp.text
        alice_id = create_resp.json()["user"]["id"]
        invite_token = create_resp.json()["invite_token"]

        # Admin topup fails with wrong admin password
        wrong_pw = await app_client.post(
            f"/admin/users/{alice_id}/topup",
            json={"order_id": "ord-1", "amount": "100.00", "admin_password": "wrong"},
            headers=admin_headers,
        )
        assert wrong_pw.status_code == 403

        # Admin topup succeeds and activates cycle
        topup_resp = await app_client.post(
            f"/admin/users/{alice_id}/topup",
            json={"order_id": "ord-1", "amount": "100.00", "admin_password": admin_pw},
            headers=admin_headers,
        )
        assert topup_resp.status_code == 200, topup_resp.text
        assert topup_resp.json()["status"] == "applied"
        assert litellm_state["max_budget"] == 100.0

        # Idempotent retry of same order_id does not double-credit
        topup_dup = await app_client.post(
            f"/admin/users/{alice_id}/topup",
            json={"order_id": "ord-1", "amount": "100.00", "admin_password": admin_pw},
            headers=admin_headers,
        )
        assert topup_dup.status_code == 200
        assert litellm_state["max_budget"] == 100.0

        # Admin hold / unhold
        hold_resp = await app_client.post(f"/admin/users/{alice_id}/hold", headers=admin_headers)
        assert hold_resp.status_code == 200
        assert hold_resp.json()["in_service"] is False
        assert litellm_state["max_budget"] == 0.0

        unhold_resp = await app_client.post(f"/admin/users/{alice_id}/unhold", headers=admin_headers)
        assert unhold_resp.status_code == 200
        assert unhold_resp.json()["in_service"] is True
        assert litellm_state["max_budget"] == 100.0

        # Alice sets password and logs in
        set_pw = await app_client.post(
            "/api/auth/password/set",
            json={"token": invite_token, "password": "AliceStrongPassword123!"},
        )
        assert set_pw.status_code == 200

        alice_csrf = await _login(app_client, "alice@test.com", "AliceStrongPassword123!")
        alice_headers = {"X-CSRF-Token": alice_csrf}

        # Create key: verify budget was LOWERED BEFORE key/generate
        call_log.clear()
        k_resp = await app_client.post(
            "/api/me/keys",
            json={"key_alias": "primary", "max_parallel_requests": 2},
            headers=alice_headers,
        )
        assert k_resp.status_code == 201, k_resp.text
        key_id = k_resp.json()["item"]["id"]
        assert k_resp.json()["safety_reserve"] == "3.04"  # 2 * 1.52
        assert call_log[0] == "update_budget:96.96"
        assert call_log[1] == "key_generate:1"

        # Rotate key: creates new key then deletes old key
        rot_resp = await app_client.post(f"/api/me/keys/{key_id}/rotate", headers=alice_headers)
        assert rot_resp.status_code == 200, rot_resp.text
        new_key_id = rot_resp.json()["item"]["id"]
        assert rot_resp.json()["safety_reserve"] == "3.04"

        # Balance check reflects safety reserve
        bal = await app_client.get("/api/me/balance")
        assert bal.status_code == 200
        assert bal.json()["wallet_balance"] == "100.00"
        assert bal.json()["safety_reserve"] == "3.04"
        assert bal.json()["available_balance"] == "96.96"

        # API token: read-only, allowed on /api/me/balance, forbidden on /admin/* and write endpoints
        tok_resp = await app_client.post(
            "/api/me/tokens",
            json={"name": "agent", "password": "AliceStrongPassword123!", "expires_in_days": 30},
            headers=alice_headers,
        )
        assert tok_resp.status_code == 201
        raw_api_token = tok_resp.json()["token"]
        assert raw_api_token.startswith("aim_")

        tok_headers = {"Authorization": f"Bearer {raw_api_token}"}
        assert (await app_client.get("/api/me/balance", headers=tok_headers)).status_code == 200
        assert (await app_client.get("/admin/config", headers=tok_headers)).status_code == 403
        assert (await app_client.post("/api/me/keys", json={}, headers=tok_headers)).status_code == 403

        # Sessions endpoint
        sess_resp = await app_client.get("/api/me/sessions")
        assert sess_resp.status_code == 200
        assert len(sess_resp.json()) >= 1

        # Create user Bob and verify IDOR protection on Alice's key
        admin_csrf2 = await _login(app_client, admin_email, admin_pw)
        bob_resp = await app_client.post(
            "/admin/users",
            json={"email": "bob@test.com"},
            headers={"X-CSRF-Token": admin_csrf2},
        )
        assert bob_resp.status_code == 201, bob_resp.text
        bob_invite = bob_resp.json()["invite_token"]
        await app_client.post(
            "/api/auth/password/set",
            json={"token": bob_invite, "password": "BobStrongPassword123!"},
        )
        bob_csrf = await _login(app_client, "bob@test.com", "BobStrongPassword123!")
        idor_del = await app_client.delete(f"/api/me/keys/{new_key_id}", headers={"X-CSRF-Token": bob_csrf})
        assert idor_del.status_code == 404


@pytest.mark.asyncio
async def test_reconcile_settlement_and_reminder_tasks(
    db_session_factory: async_sessionmaker[AsyncSession],
    litellm_client: LiteLLMClient,
):
    cache = BalanceCache(ttl_seconds=20.0)
    async with db_session_factory() as db:
        user = User(id="u-bill", email="bill@test.com", role="user", status="active", min_fee=Decimal("50.00"))
        db.add(user)
        await db.flush()
        cycle = BillingCycle(
            user_id=user.id,
            month="2026-12",
            spend_start=Decimal("10.00000000"),
            min_fee=Decimal("50.00"),
            min_fee_cycle=Decimal("50.00"),
            activated_at=datetime(2026, 12, 1, tzinfo=UTC),
            wallet_start=Decimal("60.00"),
            topups_total=Decimal("0.00"),
            status="open",
        )
        db.add(cycle)
        known_key = UserKey(
            id="k1",
            user_id=user.id,
            litellm_key_ref="known-hash",
            key_last4="1111",
            max_parallel_requests=1,
        )
        db.add(known_key)
        await db.commit()

    # Check mid-month proration helper (30-day month, day 16 -> 15 remaining days)
    prorated = compute_prorated_min_fee(Decimal("50.00"), datetime(2026, 4, 16, 12, 0, tzinfo=UTC), "UTC")
    assert prorated == Decimal("25.00")

    with respx.mock(base_url=LITELLM_BASE_URL) as mock:
        mock.get("/user/list").mock(
            return_value=httpx.Response(
                200,
                json={
                    "users": [
                        {"user_id": "foreign-user", "spend": 999.0, "max_budget": 1000.0},
                        {"user_id": "u-bill", "spend": 30.0, "max_budget": 100.0},
                    ],
                    "total_pages": 1,
                },
            )
        )
        mock.post("/user/update").mock(return_value=httpx.Response(200, json={"ok": True}))
        mock.get("/key/list").mock(
            return_value=httpx.Response(
                200,
                json={"keys": [{"token": "known-hash"}, {"token": "rogue-hash"}], "total_pages": 1},
            )
        )
        mock.get("/v2/user/info").mock(
            return_value=httpx.Response(
                200,
                json={"user_id": "u-bill", "spend": 30.0, "max_budget": 0.0, "budget_duration": None, "budget_reset_at": None},
            )
        )

        # Reconcile ignores foreign-user, alerts rogue-hash once
        async with db_session_factory() as db:
            stats = await run_reconcile_task(db, litellm_client, cache, worst_case_request_cost=Decimal("0"))
            assert stats["users_checked"] == 1
            assert stats["unknown_keys"] == 1

            # Second run dedupes unknown_key alert
            stats2 = await run_reconcile_task(db, litellm_client, cache, worst_case_request_cost=Decimal("0"))
            assert stats2["unknown_keys"] == 0

        # Reminder task (Dec 24 -> 7 days left until Dec 31)
        async with db_session_factory() as db:
            r_stats = await run_month_end_reminder_task(
                db, litellm_client, now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
            )
            assert r_stats["reminded"] == 1

            # Deduped on repeat
            r_stats2 = await run_month_end_reminder_task(
                db, litellm_client, now=datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
            )
            assert r_stats2["reminded"] == 0

        # Close and roll cycle: usage=20, min_fee=50 -> charge=50, wallet_end=10 (<50) -> next month stopped!
        async with db_session_factory() as db:
            user = await db.get(User, "u-bill")
            cycle = await db.get(BillingCycle, ("u-bill", "2026-12"))
            closed, next_c = await close_and_roll_cycle(
                db,
                litellm_client,
                cache,
                user=user,
                cycle=cycle,
                next_month="2027-01",
                now=datetime(2027, 1, 1, 0, 1, tzinfo=UTC),
            )
            await db.commit()
            assert closed.charge == Decimal("50.00")
            assert closed.wallet_end == Decimal("10.00")
            assert next_c.activated_at is None

            alerts = (await db.execute(select(Alert))).scalars().all()
            assert any(a.type == "unknown_key" for a in alerts)
            notifs = (await db.execute(select(Notification))).scalars().all()
            assert any(n.type == "month_end_reminder" for n in notifs)
            assert any(n.type == "next_month_stopped" for n in notifs)
