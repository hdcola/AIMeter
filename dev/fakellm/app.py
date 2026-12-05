"""FakeLLM: OpenAI-compatible fake upstream with deterministic token usage.

Usage rules (see docs/dev-environment.md 3.2):
  prompt_tokens     = ceil(total chars of all message contents / 4)
  completion_tokens = 20 by default, overridable with [fake:out=N]
Directives in the LAST user message (combinable):
  [fake:out=N]      completion_tokens = N
  [fake:delay=MS]   sleep MS milliseconds before responding
  [fake:error=CODE] return HTTP CODE (e.g. 429/500/503)
"""
import asyncio
import json
import math
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="FakeLLM")

MODELS = ["fake-small", "fake-pro"]
DIRECTIVE = re.compile(r"\[fake:(out|delay|error)=(\d+)\]")
DEFAULT_OUT = 20


def _text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # multi-part content
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content)


def _parse(messages: list) -> tuple[int, dict]:
    total_chars = sum(len(_text(m.get("content"))) for m in messages)
    prompt_tokens = math.ceil(total_chars / 4)
    last_user = next(
        (_text(m.get("content")) for m in reversed(messages) if m.get("role") == "user"), ""
    )
    directives = {k: int(v) for k, v in DIRECTIVE.findall(last_user)}
    return prompt_tokens, directives


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/v1/models")
async def models():
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": 0, "owned_by": "fakellm"} for m in MODELS
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    model = body.get("model", "fake-small")
    messages = body.get("messages", [])
    prompt_tokens, d = _parse(messages)
    out = d.get("out", DEFAULT_OUT)

    if "delay" in d:
        await asyncio.sleep(d["delay"] / 1000)
    if "error" in d:
        code = d["error"]
        return JSONResponse(
            status_code=code,
            content={"error": {"message": f"fakellm injected error {code}",
                               "type": "fakellm_error", "code": str(code)}},
        )

    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": out,
        "total_tokens": prompt_tokens + out,
    }
    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())
    words = ["tok"] * out

    if body.get("stream"):
        async def gen():
            def chunk(delta, finish=None, with_usage=False):
                payload = {
                    "id": cid, "object": "chat.completion.chunk", "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                if with_usage:
                    payload["usage"] = usage
                return f"data: {json.dumps(payload)}\n\n"

            yield chunk({"role": "assistant", "content": ""})
            # Emit content in pieces of up to 50 tokens.
            for i in range(0, out, 50):
                piece = " ".join(words[i:i + 50]) + (" " if i + 50 < out else "")
                yield chunk({"content": piece})
            yield chunk({}, finish="stop")
            # Final chunk: empty choices + usage (OpenAI include_usage shape).
            final = {"id": cid, "object": "chat.completion.chunk", "created": created,
                     "model": model, "choices": [], "usage": usage}
            yield f"data: {json.dumps(final)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    return {
        "id": cid, "object": "chat.completion", "created": created, "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": " ".join(words)},
            "finish_reason": "stop",
        }],
        "usage": usage,
    }
