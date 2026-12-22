"""LLM backend replacing Base44's Core.InvokeLLM.

Two providers, selected on the Settings page (llm_provider):
  - "anthropic": Anthropic Messages API; structured output via forced tool use.
  - "local": any OpenAI-compatible server (vLLM / Ollama). Structured output is
    requested via response_format json_object plus schema-in-prompt, with a
    defensive JSON extraction fallback — small local models are less reliable
    than forced tool use.
"""

import json
import re
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import breeze
from .auth import require_admin
from .config import ANTHROPIC_API_URL
from .db import config_value

router = APIRouter(dependencies=[Depends(require_admin)])

OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
LOCAL_URL_DEFAULT = "unix:///run/glucopilot/llm.sock"
LOCAL_MODEL_DEFAULT = "qwen3-vl-8b"


def _local_client_and_base(raw_url: str) -> tuple[httpx.AsyncClient, str]:
    """Support both unix:///path/to.sock (host vLLM via socket volume) and
    plain http(s):// OpenAI-compatible base URLs."""
    raw_url = raw_url.strip()
    if raw_url.startswith("unix://"):
        uds = raw_url[len("unix://"):]
        transport = httpx.AsyncHTTPTransport(uds=uds)
        # Host must be localhost: Ollama rejects other Host headers with 403
        # (DNS-rebinding guard); vLLM ignores it, so this is safe for both.
        return httpx.AsyncClient(transport=transport, timeout=300), "http://localhost/v1"
    return httpx.AsyncClient(timeout=300), raw_url.rstrip("/")


# Reserved against the model's advertised window for the chat-template wrapper
# and role scaffolding, which are added server-side and never appear in the
# string we measure.
CONTEXT_SAFETY_MARGIN = 256
_CONTEXT_LIMIT_CACHE: dict[str, int] = {}


def _tokenizer_endpoints(raw_url: str) -> tuple[httpx.AsyncClient, str, str]:
    client, base = _local_client_and_base(raw_url)
    # /tokenize sits at the server root, a sibling of the /v1 API surface.
    root = base[: -len("/v1")] if base.endswith("/v1") else base
    return client, base, root


def _configured_limit(raw_url: str) -> int:
    """Operator-declared window for a server that won't advertise one.

    Ollama exposes no max_model_len, but this deployment sets its window itself
    (OLLAMA_CONTEXT_LENGTH), so the same number can be declared in Settings as
    `quality_llm_context`. A declared limit beats the alternative — Ollama
    silently truncates an oversized prompt, which reads as the model ignoring
    half the dossier. Still a fallback, never a baked-in guess: unset means
    unbudgeted, exactly as before.
    """
    if raw_url == config_value("quality_llm_url"):
        try:
            return int(config_value("quality_llm_context", "0") or 0)
        except ValueError:
            return 0
    return 0


async def context_limit(url_override: str | None = None, model_override: str | None = None) -> int | None:
    """The model's usable input window, or None when nobody will say.

    vLLM advertises `max_model_len` on /v1/models. For servers that don't
    (Ollama), an operator-declared `quality_llm_context` fills in; with neither,
    callers must treat None as "no budget enforced" rather than assuming a
    default — guessing here would trim context the model could have used.
    """
    raw_url = url_override or config_value("local_llm_url", LOCAL_URL_DEFAULT)
    model = model_override or config_value("local_llm_model", LOCAL_MODEL_DEFAULT)
    if breeze.is_route_url(raw_url):
        # The quality tier on Breeze: the Router reports the window. A failed
        # discovery raises rather than guessing one (breeze.discovered_limits).
        return (await breeze.discovered_limits(model, strict=True))["max_context_tokens"]
    cache_key = f"{raw_url}|{model}"
    if cache_key in _CONTEXT_LIMIT_CACHE:
        return _CONTEXT_LIMIT_CACHE[cache_key] or None

    client, base, _ = _tokenizer_endpoints(raw_url)
    limit = 0
    try:
        async with client:
            response = await client.get(f"{base}/models", timeout=15)
            if response.status_code == 200:
                for entry in response.json().get("data") or []:
                    if entry.get("id") == model and entry.get("max_model_len"):
                        limit = int(entry["max_model_len"])
                        break
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        limit = 0
    if not limit:
        limit = _configured_limit(raw_url)
    _CONTEXT_LIMIT_CACHE[cache_key] = limit
    return limit or None


# Modern BPE vocabularies land within a few percent of each other on the same
# text; inflating a proxy count by this factor keeps a cross-tokenizer estimate
# on the safe side of the budget.
PROXY_TOKENIZER_MARGIN = 1.15


async def _tokenize_once(raw_url: str, model: str, text: str) -> int | None:
    client, _, root = _tokenizer_endpoints(raw_url)
    try:
        async with client:
            response = await client.post(
                f"{root}/tokenize", json={"model": model, "prompt": text}, timeout=30
            )
            if response.status_code != 200:
                return None
            count = response.json().get("count")
            return int(count) if count is not None else None
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None


async def count_tokens(
    text: str, url_override: str | None = None, model_override: str | None = None
) -> int | None:
    """Input-token count from the serving model, or None if nobody can count.

    Worth the round trip rather than estimating from length: prose runs about
    5 chars/token while the dense JSON in an evidence bundle runs under 2, so a
    single character ratio misjudges a mixed prompt by more than 2x — which is
    how a 96k-char guard let a 15k-token prompt through a 16k window.

    Ollama has no /tokenize, so a budgeted quality-tier prompt is counted by the
    default vLLM server's tokenizer instead, inflated by PROXY_TOKENIZER_MARGIN
    to absorb vocabulary drift between the two models. Breeze has no /tokenize
    either, so the quality tier on Breeze is counted the same way.
    """
    raw_url = url_override or config_value("local_llm_url", LOCAL_URL_DEFAULT)
    model = model_override or config_value("local_llm_model", LOCAL_MODEL_DEFAULT)
    count = None if breeze.is_route_url(raw_url) else await _tokenize_once(raw_url, model, text)
    if count is not None:
        return count
    default_url = config_value("local_llm_url", LOCAL_URL_DEFAULT)
    default_model = config_value("local_llm_model", LOCAL_MODEL_DEFAULT)
    if (raw_url, model) == (default_url, default_model):
        return None
    proxied = await _tokenize_once(default_url, default_model, text)
    if proxied is None:
        return None
    return int(proxied * PROXY_TOKENIZER_MARGIN) + 1


def prompt_char_limit(url_override: str | None = None) -> int | None:
    """The most characters one prompt may have on the route a tier's Settings
    URL names, or None when only the token window bounds it. Breeze caps a
    single message; a local server, and the default model, do not."""
    return breeze.MAX_MESSAGE_CHARS if breeze.is_route_url(url_override) else None


def prompt_chars(text: str) -> int:
    """A prompt's length in the unit prompt_char_limit is given in."""
    return breeze.utf16_units(text)


def _extract_json(text: str) -> Any:
    text = text.strip()
    # strip markdown fences and any <think> blocks defensively
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    # last resort: first {...} span
    brace = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if brace:
        try:
            return json.loads(brace.group(0))
        except ValueError:
            pass
    raise HTTPException(status_code=502, detail="LLM did not return valid JSON.")


async def _invoke_anthropic(
    prompt: str, response_json_schema: dict | None, max_tokens: int, images: list[str] | None = None
) -> Any:
    api_key = config_value("anthropic_api_key")
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="Anthropic API key is not configured. Add it on the Settings page (or switch to the local model).",
        )
    if images:
        content: Any = [
            {
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": b64},
            }
            for media_type, b64 in (img.split("|", 1) for img in images)
        ] + [{"type": "text", "text": prompt}]
    else:
        content = prompt
    payload: dict[str, Any] = {
        "model": config_value("anthropic_model", "claude-sonnet-5"),
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}],
    }
    if response_json_schema:
        payload["tools"] = [
            {
                "name": "structured_response",
                "description": "Return the structured response.",
                "input_schema": response_json_schema,
            }
        ]
        payload["tool_choice"] = {"type": "tool", "name": "structured_response"}

    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(
            ANTHROPIC_API_URL,
            json=payload,
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Anthropic API error: {response.text[:500]}")
    data = response.json()
    if response_json_schema:
        for block in data.get("content", []):
            if block.get("type") == "tool_use":
                return block.get("input")
        raise HTTPException(status_code=502, detail="LLM did not return structured output.")
    return "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")


async def _invoke_openai(prompt: str, response_json_schema: dict | None, max_tokens: int, images: list[str] | None) -> Any:
    api_key = config_value("openai_api_key")
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="OpenAI API key is not configured. Add it on the Settings page (or pick a different provider).",
        )
    if images:
        content: Any = [
            {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{b64}"}}
            for media_type, b64 in (img.split("|", 1) for img in images)
        ] + [{"type": "text", "text": prompt}]
    else:
        content = prompt
    payload: dict[str, Any] = {
        "model": config_value("openai_model", "gpt-4o-mini"),
        "max_completion_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}],
    }
    if response_json_schema:
        # Force a function call so the reply is schema-shaped JSON.
        payload["tools"] = [
            {"type": "function", "function": {"name": "structured_response", "parameters": response_json_schema}}
        ]
        payload["tool_choice"] = {"type": "function", "function": {"name": "structured_response"}}

    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(
            OPENAI_API_URL, json=payload, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"OpenAI API error: {response.text[:500]}")
    message = response.json()["choices"][0]["message"]
    if response_json_schema:
        calls = message.get("tool_calls") or []
        if calls:
            return json.loads(calls[0]["function"]["arguments"])
        raise HTTPException(status_code=502, detail="OpenAI did not return structured output.")
    return message.get("content") or ""


async def _invoke_local(
    prompt: str,
    response_json_schema: dict | None,
    max_tokens: int,
    images: list[str] | None = None,
    url_override: str | None = None,
    model_override: str | None = None,
    temperature: float | None = None,
) -> Any:
    raw_url = url_override or config_value("local_llm_url", LOCAL_URL_DEFAULT)
    model = model_override or config_value("local_llm_model", LOCAL_MODEL_DEFAULT)

    if response_json_schema:
        prompt = (
            f"{prompt}\n\n"
            f"Respond ONLY with a JSON object matching this JSON schema — no prose, no markdown fences:\n"
            f"{json.dumps(response_json_schema)}"
        )
    if images:
        # OpenAI-style multimodal content; Qwen3-VL handles data URLs.
        content: Any = [
            {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{b64}"}}
            for media_type, b64 in (img.split("|", 1) for img in images)
        ] + [{"type": "text", "text": prompt}]
    else:
        content = prompt
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}],
    }
    if response_json_schema:
        payload["response_format"] = {"type": "json_object"}
    if temperature is not None:
        payload["temperature"] = temperature

    client, base_url = _local_client_and_base(raw_url)
    async with client:
        try:
            response = await client.post(f"{base_url}/chat/completions", json=payload)
        except (httpx.ConnectError, FileNotFoundError) as err:
            raise HTTPException(status_code=502, detail=f"Local LLM unreachable at {raw_url}: {err}")
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Local LLM error: {response.text[:500]}")
    text = response.json()["choices"][0]["message"]["content"] or ""
    if response_json_schema:
        return _extract_json(text)
    # strip thinking blocks some local models emit
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


async def _invoke_local_vision(
    prompt: str, response_json_schema: dict | None, max_tokens: int, images: list[str]
) -> Any:
    """Route an image request to the explicitly configured local vision model.

    Used when the active text provider is text-only (Breeze). Images are never
    dropped to make a request fit and never forwarded to a text route: if the
    local vision model is not configured or not reachable, this fails loudly so
    the caller sees a missing capability rather than a silently degraded answer.
    """
    raw_url = config_value("local_llm_url", LOCAL_URL_DEFAULT)
    model = config_value("local_llm_model", LOCAL_MODEL_DEFAULT)
    if not raw_url or not model:
        raise HTTPException(
            status_code=503,
            detail="This request contains images, which require the local vision model. "
                   "It is not configured (local_llm_url / local_llm_model).",
        )
    return await _invoke_local(prompt, response_json_schema, max_tokens, images,
                              url_override=raw_url, model_override=model)


# What the Companion's streamed reply is sampled with. Anti-repetition: the
# small local model otherwise loops. The quality tier on Breeze sends the same
# values, which are the ones its answers were judged with.
_REPLY_SAMPLING = {
    "temperature": 0.6,
    "top_p": 0.9,
    "frequency_penalty": 0.4,
    "presence_penalty": 0.3,
}


def _quality_on_breeze(tier: str, images: list[str] | None = None) -> tuple[str, str] | None:
    """(Settings URL, model alias) when the quality tier is served through the
    Breeze connector, else None. Images never take this route."""
    if tier != "quality" or images:
        return None
    q_url = config_value("quality_llm_url")
    alias = breeze.quality_alias(q_url, config_value("quality_llm_model"))
    return (q_url, alias) if alias else None


async def _complete_quality_on_breeze(
    prompt: str,
    response_json_schema: dict | None,
    max_tokens: int,
    q_url: str,
    alias: str,
    *,
    stop: list[str] | None = None,
    sampling: dict[str, float] | None = None,
    meta: dict | None = None,
) -> Any:
    """One whole quality-tier answer from Breeze. The same rule as every
    Breeze call: once the request has begun, a failure surfaces. It is never
    retried, and never rerouted to another model."""
    if not breeze.enabled():
        raise breeze.BreezeError(
            503, "The quality model is set to use Breeze, but Breeze is not enabled (BREEZE_ENABLED)."
        )
    limits = await breeze.discovered_limits(alias, strict=True)
    breeze._log_route("quality_tier", "breeze", "quality_setting", prompt_tokens=None,
                      output_tokens=max_tokens, limit=limits["max_context_tokens"])
    return await breeze.complete(
        prompt,
        response_json_schema,
        max_tokens,
        alias=alias,
        context_tokens=limits["max_context_tokens"],
        # Counted by the default model's tokenizer with a margin (count_tokens).
        # None falls back to a byte count, which refuses a large prompt rather
        # than risk overrunning the window.
        prompt_tokens=await count_tokens(prompt, q_url, alias),
        stop=stop,
        meta=meta,
        **(sampling or {}),
    )


async def _dispatch_local_text(
    prompt: str,
    response_json_schema: dict | None,
    max_tokens: int,
    images: list[str] | None,
    tier: str,
    temperature: float | None = None,
) -> Any:
    """The existing local provider behaviour, exactly — including the quality
    tier diversion. Shared by provider=local and by hybrid Breeze routing when
    a call stays local. The quality tier itself may be a model on Breeze
    (quality_llm_url = breeze://connector); that is a Settings choice, made
    before any request, not a fallback."""
    on_breeze = _quality_on_breeze(tier, images)
    if on_breeze:
        return await _complete_quality_on_breeze(
            prompt, response_json_schema, max_tokens, *on_breeze,
            sampling=None if temperature is None else {"temperature": temperature},
        )
    if tier == "quality" and not images:
        q_url = config_value("quality_llm_url")
        q_model = config_value("quality_llm_model")
        if q_url and q_model:
            return await _invoke_local(
                prompt, response_json_schema, max_tokens, None, url_override=q_url, model_override=q_model,
                temperature=temperature,
            )
    return await _invoke_local(prompt, response_json_schema, max_tokens, images, temperature=temperature)


async def invoke_llm(
    prompt: str,
    response_json_schema: dict | None = None,
    max_tokens: int = 4000,
    images: list[str] | None = None,
    tier: str = "default",
    site: str = "",
    temperature: float | None = None,
) -> Any:
    """images: list of "media_type|base64" strings (e.g. "image/png|iVBOR...").

    tier="quality" opts a text-only task into the bigger, slower local model
    (e.g. Ollama gemma3:27b) when one is configured — used for the Visit Report
    narrative, where prose quality matters and calls are infrequent. Image
    tasks and frequent/interactive calls stay on the fast default (vision) model.
    With the Anthropic provider, tier is ignored (Claude already serves both).

    site is a fixed, PHI-free call-site identifier. Under llm_provider=breeze it
    drives HYBRID routing: only allowlisted sites whose measured prompt plus
    reserved output plus chat overhead fit the discovered context budget go to
    Breeze; everything else — including an unspecified site — uses the existing
    local providers. The decision is made before any inference request; a
    failure after a Breeze request has begun surfaces without retry or fallback.

    temperature, when given, is sent to the local model (provider=local, or a
    hybrid call that stays local); other providers keep their defaults. None
    leaves every provider's default untouched.
    """
    provider = config_value("llm_provider", "anthropic").strip().lower()
    if provider == "breeze":
        if images:
            # Breeze is a text route. Images must keep going to the explicitly
            # configured local vision model — never stripped, never sent out.
            breeze._log_route(site, "local_vision", "vision", prompt_tokens=None,
                              output_tokens=max_tokens, limit=None)
            return await _invoke_local_vision(prompt, response_json_schema, max_tokens, images)
        route, details = await breeze.route_text_call(site, prompt, max_tokens, count_tokens)
        if route == "breeze":
            return await breeze.complete(
                prompt,
                response_json_schema,
                max_tokens,
                prompt_tokens=details.get("prompt_tokens"),
            )
        return await _dispatch_local_text(prompt, response_json_schema, max_tokens, images, tier, temperature)
    if provider == "local":
        return await _dispatch_local_text(prompt, response_json_schema, max_tokens, images, tier, temperature)
    if provider == "openai":
        return await _invoke_openai(prompt, response_json_schema, max_tokens, images)
    return await _invoke_anthropic(prompt, response_json_schema, max_tokens, images)


class _ThinkStripper:
    """Incrementally strips <think>...</think> spans from a streamed response,
    holding back partial tags that straddle chunk boundaries."""

    def __init__(self) -> None:
        self._buf = ""
        self._in = False

    @staticmethod
    def _partial_tail(s: str, tag: str) -> int:
        for n in range(min(len(s), len(tag) - 1), 0, -1):
            if tag.startswith(s[-n:]):
                return n
        return 0

    def feed(self, text: str) -> str:
        self._buf += text
        out: list[str] = []
        while True:
            if self._in:
                i = self._buf.find("</think>")
                if i == -1:
                    keep = self._partial_tail(self._buf, "</think>")
                    self._buf = self._buf[len(self._buf) - keep:] if keep else ""
                    break
                self._buf = self._buf[i + len("</think>"):]
                self._in = False
            else:
                i = self._buf.find("<think>")
                if i == -1:
                    keep = self._partial_tail(self._buf, "<think>")
                    out.append(self._buf[: len(self._buf) - keep] if keep else self._buf)
                    self._buf = self._buf[len(self._buf) - keep:] if keep else ""
                    break
                out.append(self._buf[:i])
                self._buf = self._buf[i + len("<think>"):]
                self._in = True
        return "".join(out)

    def flush(self) -> str:
        if self._in:
            return ""
        rest, self._buf = self._buf, ""
        return rest


async def _stream_local(prompt: str, max_tokens: int, url_override: str | None = None, model_override: str | None = None, stop: list[str] | None = None, meta: dict | None = None):
    raw_url = url_override or config_value("local_llm_url", LOCAL_URL_DEFAULT)
    model = model_override or config_value("local_llm_model", LOCAL_MODEL_DEFAULT)
    payload: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        **_REPLY_SAMPLING,
    }
    if stop:
        payload["stop"] = stop
    client, base_url = _local_client_and_base(raw_url)
    stripper = _ThinkStripper()
    async with client:
        try:
            async with client.stream("POST", f"{base_url}/chat/completions", json=payload) as response:
                if response.status_code >= 400:
                    body = await response.aread()
                    raise HTTPException(status_code=502, detail=f"Local LLM error: {body[:500]!r}")
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    choice = (chunk.get("choices") or [{}])[0]
                    if meta is not None and choice.get("finish_reason"):
                        meta["finish_reason"] = choice["finish_reason"]
                    delta = choice.get("delta", {}).get("content") or ""
                    if delta:
                        visible = stripper.feed(delta)
                        if visible:
                            yield visible
        except (httpx.ConnectError, FileNotFoundError) as err:
            raise HTTPException(status_code=502, detail=f"Local LLM unreachable at {raw_url}: {err}")
    tail = stripper.flush()
    if tail:
        yield tail


def _local_stream_overrides(tier: str) -> tuple[str | None, str | None]:
    if tier == "quality":
        q_url = config_value("quality_llm_url")
        q_model = config_value("quality_llm_model")
        if q_url and q_model:
            return q_url, q_model
    return None, None


async def _stream_local_tier(prompt: str, max_tokens: int, tier: str, stop: list[str] | None, meta: dict | None):
    """The local provider's reply stream for a tier. When Settings put the
    quality tier on Breeze, the reply is one whole request and one chunk: the
    Companion checks a reply before anyone reads it, so nothing is lost, and a
    caller watching deltas sees real progress or none at all."""
    on_breeze = _quality_on_breeze(tier)
    if on_breeze:
        text = await _complete_quality_on_breeze(
            prompt, None, max_tokens, *on_breeze, stop=stop, sampling=_REPLY_SAMPLING, meta=meta
        )
        yield text if isinstance(text, str) else str(text)
        return
    async for chunk in _stream_local(prompt, max_tokens, *_local_stream_overrides(tier), stop=stop, meta=meta):
        yield chunk


async def invoke_llm_stream(prompt: str, max_tokens: int = 700, tier: str = "default", stop: list[str] | None = None, site: str = "", meta: dict | None = None):
    """Yield reply text incrementally. The local provider streams token-by-token;
    cloud providers yield the full reply once (correct, just not chunked).

    tier="quality" streams from the bigger, slower local model (e.g. Ollama
    gemma3:27b) when one is configured — streaming makes that model usable
    interactively since tokens appear as they're generated.

    Breeze is non-streaming today: it makes one complete request and yields the
    finished reply as a single chunk, so the NDJSON interface above it is
    unchanged. Deliberately not split into fake token-sized pieces — a caller
    watching deltas should see real generation progress or none at all.

    The quality tier can be a model on Breeze instead of a local server
    (Settings: quality_llm_url = breeze://connector). It then also arrives as
    one chunk, with the caller's stop sequences and the reply sampling sent.

    Pass a dict as `meta` to receive the finish_reason ("length" means the
    reply hit max_tokens)."""
    provider = config_value("llm_provider", "anthropic").strip().lower()
    if provider == "breeze":
        route, details = await breeze.route_text_call(site, prompt, max_tokens, count_tokens)
        if route == "breeze":
            # `stop` is intentionally dropped: the route does not accept it, and
            # silently ignoring it here is safer than sending an unsupported field.
            text = await breeze.complete(
                prompt,
                None,
                max_tokens,
                prompt_tokens=details.get("prompt_tokens"),
            )
            yield text if isinstance(text, str) else str(text)
            return
        # Hybrid: this call stays on the local provider, which really streams.
        async for chunk in _stream_local_tier(prompt, max_tokens, tier, stop, meta):
            yield chunk
        return
    if provider == "local":
        async for chunk in _stream_local_tier(prompt, max_tokens, tier, stop, meta):
            yield chunk
        return
    text = await invoke_llm(prompt, max_tokens=max_tokens, tier=tier)
    yield text if isinstance(text, str) else str(text)


class InvokeBody(BaseModel):
    prompt: str
    model: str | None = None  # accepted for shim compatibility; server picks the model
    response_json_schema: dict | None = None


@router.post("/api/llm/invoke")
async def invoke(body: InvokeBody):
    result = await invoke_llm(body.prompt, body.response_json_schema)
    return {"result": result}
