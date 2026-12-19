import json
from decimal import Decimal

import httpx
import pytest
import respx

from app.litellm_client import LiteLLMClient, compute_worst_case_request_cost
from app.services.usage_service import _aggregate_activity_payload


@pytest.mark.asyncio
async def test_litellm_client_core_calls():
    async with respx.mock(base_url="http://litellm.test") as mock:
        new_route = mock.post("/user/new").mock(
            return_value=httpx.Response(200, json={"user_id": "u1"})
        )
        upd_route = mock.post("/user/update").mock(
            return_value=httpx.Response(200, json={"user_id": "u1", "max_budget": 1.234567})
        )
        # Real LiteLLM v1.108.2 /v2/user/info returns a flat dict (no user_info, blocked, max_parallel_requests)
        info_route = mock.get("/v2/user/info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "user_id": "u1",
                    "user_email": "u1@test.com",
                    "user_role": "internal_user_viewer",
                    "spend": 0.0061,
                    "max_budget": 1.234567,
                    "budget_duration": None,
                    "budget_reset_at": None,
                },
            )
        )
        gen_route = mock.post("/key/generate").mock(
            return_value=httpx.Response(200, json={"key": "sk-1234567890abcdef", "token": "hash-abc", "key_alias": "main"})
        )
        mg_route = mock.get("/model_group/info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "model_group": "fake-small",
                            "max_input_tokens": 16000,
                            "max_output_tokens": 4000,
                            "input_cost_per_token": 0.000001,
                            "output_cost_per_token": 0.000002,
                        },
                        {
                            "model_group": "fake-pro",
                            "max_input_tokens": 128000,
                            "max_output_tokens": 8000,
                            "input_cost_per_token": 0.00001,
                            "output_cost_per_token": 0.00003,
                        },
                    ]
                },
            )
        )

        client = LiteLLMClient(base_url="http://litellm.test", master_key="sk-test", max_retries=0)
        try:
            await client.create_user(user_id="u1", user_email="u1@test.com", max_budget=Decimal("0"))
            sent_new = json.loads(new_route.calls.last.request.content)
            assert sent_new["user_role"] == "internal_user_viewer"
            assert sent_new["budget_duration"] is None
            assert "password" not in sent_new

            await client.update_user_budget(user_id="u1", max_budget=Decimal("1.23456799"))
            sent_upd = json.loads(upd_route.calls.last.request.content)
            assert sent_upd["max_budget"] == 1.234567  # ROUND_DOWN to 6 decimals

            info = await client.get_user_info("u1")
            assert info.spend == Decimal("0.0061")
            assert info.max_budget == Decimal("1.234567")
            assert info.user_email == "u1@test.com"
            assert info.raw is not None and "user_info" not in info.raw
            assert info_route.called

            key = await client.generate_key(user_id="u1", max_parallel_requests=2, key_alias="main")
            sent_gen = json.loads(gen_route.calls.last.request.content)
            assert "max_budget" not in sent_gen
            assert sent_gen["max_parallel_requests"] == 2
            assert sent_gen["allowed_routes"] == ["llm_api_routes"]
            assert key.token_ref == "hash-abc"

            groups = await client.get_model_group_info()
            assert mg_route.called
            worst = compute_worst_case_request_cost(groups)
            assert worst == Decimal("1.52")
        finally:
            await client.aclose()


def test_aggregate_activity_prefers_model_groups_and_normalizes_fallback():
    # Case 1: breakdown.model_groups present alongside provider-prefixed breakdown.models
    payload_with_groups = {
        "results": [
            {
                "date": "2026-12-19",
                "metrics": {
                    "spend": 0.0061,
                    "prompt_tokens": 120,
                    "completion_tokens": 1001,
                    "api_requests": 4,  # includes 422 rejected requests in LiteLLM v1.108.2
                },
                "breakdown": {
                    "model_groups": {
                        "fake-small": {
                            "metrics": {
                                "spend": 0.0061,
                                "prompt_tokens": 120,
                                "completion_tokens": 1001,
                                "api_requests": 4,
                            }
                        }
                    },
                    "models": {
                        "openai/fake-small": {
                            "metrics": {
                                "spend": 0.0061,
                                "prompt_tokens": 120,
                                "completion_tokens": 1001,
                                "api_requests": 4,
                            }
                        }
                    },
                },
            }
        ]
    }
    spend, ptok, ctok, reqs, models, daily = _aggregate_activity_payload(payload_with_groups)
    assert spend == Decimal("0.00610000")
    assert ptok == 120 and ctok == 1001 and reqs == 4
    assert list(models.keys()) == ["fake-small"]
    assert list(daily[0]["models"].keys()) == ["fake-small"]

    # Case 2: fallback to breakdown.models with provider prefix stripped
    payload_models_only = {
        "results": [
            {
                "date": "2026-12-19",
                "metrics": {
                    "spend": 0.0021,
                    "prompt_tokens": 100,
                    "completion_tokens": 1000,
                    "api_requests": 2,
                },
                "breakdown": {
                    "models": {
                        "openai/fake-small": {
                            "metrics": {
                                "spend": 0.0021,
                                "prompt_tokens": 100,
                                "completion_tokens": 1000,
                                "api_requests": 2,
                            }
                        }
                    }
                },
            }
        ]
    }
    _, _, _, _, models_fb, daily_fb = _aggregate_activity_payload(payload_models_only)
    assert list(models_fb.keys()) == ["fake-small"]
    assert list(daily_fb[0]["models"].keys()) == ["fake-small"]
