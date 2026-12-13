"""Claude API client for social posts (official SDK). The key stays here: it is never logged or returned.
Retries (2, with backoff, on 429 / 5xx / 529 and network errors; never on 400 / 401) and the 60 s timeout are the SDK's own."""
import logging
from typing import Any, Dict, List

from app.core.config import get_settings
from app.modules.social_posts.parsing import InvalidPost, parse_post
from app.modules.social_posts.prompt import REMINDER, SCHEMA, SYSTEM, user_message

log = logging.getLogger(__name__)
_client: Any = None            # tests inject a fake
TIMEOUT_SECONDS = 60.0


class ClaudeError(Exception):
    """A message an admin can read. `calls` holds the usage of the calls that did happen (they are billed)."""

    def __init__(self, message: str, calls: List[dict] = None):
        super().__init__(message)
        self.calls = calls or []


def configured() -> bool:
    return bool(get_settings().anthropic_api_key)


def _make_client():
    if _client is not None:
        return _client
    try:
        from anthropic import AsyncAnthropic
    except ImportError as e:
        raise ClaudeError("The anthropic package is not installed in the API (pip install -r requirements.txt, Python 3.10 or later).") from e
    return AsyncAnthropic(api_key=get_settings().anthropic_api_key, timeout=TIMEOUT_SECONDS, max_retries=2)


async def _create(client, messages: list):
    s = get_settings()
    params: Dict[str, Any] = {"model": s.claude_model, "max_tokens": s.anthropic_max_tokens, "system": SYSTEM, "messages": messages,
                              "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}}}
    if s.claude_model == "claude-sonnet-5-5":
        # thinking off so it does not eat the small token budget; if a request is declined the API retries it on a fallback model
        params["thinking"] = {"type": "between_tools"}
        params["output_config"]["effort"] = "low"
        return await client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
    return await client.messages.create(**params)


def _explain(error: Exception) -> str:
    status = getattr(error, "status_code", None)
    if status == 401:
        return "Claude refused the API key (401). Check ANTHROPIC_API_KEY."
    if status in (429, 529):
        return "Claude is busy or the rate limit is used up. Try again in a few minutes."
    if status:
        return f"Claude refused the request ({status}): {getattr(error, 'message', '')}"[:300]
    return f"Could not reach Claude ({type(error).__name__})."


async def generate_social_post(article: dict, instructions: str = "") -> Dict[str, Any]:
    """{"post": the five fields, "model", "calls": [{model, input_tokens, output_tokens, request_id}]}."""
    if not configured():
        raise ClaudeError("ANTHROPIC_API_KEY is not set in the API.")
    client = _make_client()
    content = user_message(article, instructions)
    calls: List[dict] = []
    problem = ""
    for attempt in range(2):
        try:
            message = await _create(client, [{"role": "user", "content": content if attempt == 0 else f"{content}\n\n{REMINDER}"}])
        except Exception as e:  # noqa: BLE001 - every SDK and network failure becomes a readable message
            log.warning("claude request failed status=%s request_id=%s: %s", getattr(e, "status_code", None), getattr(e, "request_id", None), type(e).__name__)
            raise ClaudeError(_explain(e), calls) from e
        call = {"model": message.model, "input_tokens": message.usage.input_tokens, "output_tokens": message.usage.output_tokens,
                "request_id": getattr(message, "_request_id", None)}
        calls.append(call)
        log.info("claude request_id=%s model=%s input_tokens=%s output_tokens=%s", call["request_id"], call["model"], call["input_tokens"], call["output_tokens"])
        if message.stop_reason == "refusal":
            raise ClaudeError("Claude declined to write a post for this article.", calls)
        if message.stop_reason == "max_tokens":
            problem = "the answer was cut off (raise ANTHROPIC_MAX_TOKENS)"
            continue
        try:
            return {"post": parse_post("".join(b.text for b in message.content if b.type == "text")), "model": call["model"], "calls": calls}
        except InvalidPost as e:
            problem = str(e)
    raise ClaudeError(f"Claude's answer was not usable after a retry: {problem}.", calls)
