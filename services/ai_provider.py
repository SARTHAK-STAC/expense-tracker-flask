from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
import json
import os
import re
import urllib.error
import urllib.request


_SECRET_SCRUB_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]+)", re.IGNORECASE)
_PROHIBITED_ADVICE_RE = re.compile(
    r"\b(you should (buy|sell)|buy shares of|sell shares of|strong buy|strong sell|"
    r"guaranteed return|risk[- ]free return|will definitely rise|100% return)\b",
    re.IGNORECASE,
)


class AIProviderError(Exception):
    """Base error raised when an AI provider cannot serve a valid response."""


class AIProviderUnavailable(AIProviderError):
    """Raised when provider credentials or network endpoint are unavailable/timed out."""


class AIResponseValidationError(AIProviderError):
    """Raised when an external AI payload fails safety or schema validation."""


@dataclass
class AIResponse:
    text: str
    provider: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: Decimal = Decimal("0.000000")
    is_fallback: bool = False
    warnings: list = field(default_factory=list)


def scrub_secrets(text: str) -> str:
    return _SECRET_SCRUB_RE.sub("[REDACTED_SECRET]", str(text or ""))


def validate_ai_output(raw_text: str) -> tuple[str, list[str]]:
    """Validate and sanitize LLM response before returning to users."""
    warnings = []
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise AIResponseValidationError("AI provider returned an empty response.")

    cleaned = raw_text.strip()[:4000]
    cleaned = re.sub(r"<\s*script[^>]*>.*?<\s*/\s*script\s*>", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = scrub_secrets(cleaned)

    if _PROHIBITED_ADVICE_RE.search(cleaned):
        cleaned = _PROHIBITED_ADVICE_RE.sub("[informational analysis only]", cleaned)
        warnings.append(
            "Filtered directive buy/sell or guaranteed-return phrasing per informational policy."
        )

    return cleaned, warnings


def _estimate_openai_cost(model: str, prompt_tokens: int, completion_tokens: int) -> Decimal:
    # Conservative reference token rates (USD per 1M tokens) for internal cost accounting
    m = (model or "").lower()
    in_rate = Decimal("0.15") if "mini" in m else Decimal("2.50")
    out_rate = Decimal("0.60") if "mini" in m else Decimal("10.00")
    cost = (
        Decimal(prompt_tokens) * in_rate + Decimal(completion_tokens) * out_rate
    ) / Decimal("1000000")
    return cost.quantize(Decimal("0.000001"))


class AIProvider(ABC):
    name: str = "base"

    def __init__(self, model: str = "deterministic", timeout_seconds: int = 12):
        self.model = model
        self.timeout_seconds = timeout_seconds

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if credentials or endpoint are configured."""

    @abstractmethod
    def generate(
        self, system_prompt: str, user_prompt: str, max_tokens: int = 450
    ) -> AIResponse:
        """Generate narrative text cleanly or raise AIProviderError."""


class DeterministicFallbackProvider(AIProvider):
    """Always-available zero-cost offline fallback provider."""

    name = "deterministic"

    def __init__(self):
        super().__init__(model="deterministic-v1", timeout_seconds=0)

    def is_configured(self) -> bool:
        return True

    def generate(
        self, system_prompt: str, user_prompt: str, max_tokens: int = 450
    ) -> AIResponse:
        raise AIProviderUnavailable("Deterministic fallback uses pre-computed factual narrative.")


class OpenAIProvider(AIProvider):
    """Optional OpenAI Chat Completions provider configured exclusively via environment."""

    name = "openai"

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        timeout_seconds: int | None = None,
        endpoint: str = "https://api.openai.com/v1/chat/completions",
    ):
        self._api_key = (
            api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "")
        ).strip()
        resolved_model = model or os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
        resolved_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else int(os.environ.get("AI_REQUEST_TIMEOUT_SECONDS", "12"))
        )
        super().__init__(model=resolved_model, timeout_seconds=resolved_timeout)
        self.endpoint = endpoint

    def is_configured(self) -> bool:
        return bool(self._api_key)

    def generate(
        self, system_prompt: str, user_prompt: str, max_tokens: int = 450
    ) -> AIResponse:
        if not self._api_key:
            raise AIProviderUnavailable("OPENAI_API_KEY is not configured.")

        payload = json.dumps(
            {
                "model": self.model,
                "temperature": 0.25,
                "max_tokens": int(max_tokens),
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            self.endpoint,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise AIProviderUnavailable(f"OpenAI HTTP {exc.code} error.") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise AIProviderUnavailable(f"OpenAI request failed: {scrub_secrets(str(exc))}") from exc

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AIResponseValidationError("Malformed OpenAI response structure.") from exc

        cleaned, warnings = validate_ai_output(content)
        usage = data.get("usage") or {}
        p_tok = int(usage.get("prompt_tokens") or max(len(user_prompt) // 4, 1))
        c_tok = int(usage.get("completion_tokens") or max(len(cleaned) // 4, 1))
        tot_tok = int(usage.get("total_tokens") or (p_tok + c_tok))
        est_cost = _estimate_openai_cost(self.model, p_tok, c_tok)

        return AIResponse(
            text=cleaned,
            provider=self.name,
            model=self.model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=tot_tok,
            estimated_cost_usd=est_cost,
            is_fallback=False,
            warnings=warnings,
        )


class OllamaProvider(AIProvider):
    """Optional local Ollama provider using /api/chat."""

    name = "ollama"

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: int | None = None,
    ):
        resolved_base = (
            base_url
            if base_url is not None
            else os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
        ).strip().rstrip("/")
        resolved_model = model or os.environ.get("OLLAMA_MODEL", "llama3.1:8b")
        resolved_timeout = (
            timeout_seconds
            if timeout_seconds is not None
            else int(os.environ.get("AI_REQUEST_TIMEOUT_SECONDS", "12"))
        )
        super().__init__(model=resolved_model, timeout_seconds=resolved_timeout)
        self.base_url = resolved_base

    def is_configured(self) -> bool:
        return bool(self.base_url)

    def generate(
        self, system_prompt: str, user_prompt: str, max_tokens: int = 450
    ) -> AIResponse:
        if not self.base_url:
            raise AIProviderUnavailable("OLLAMA_BASE_URL is not configured.")

        url = f"{self.base_url}/api/chat"
        payload = json.dumps(
            {
                "model": self.model,
                "stream": False,
                "options": {"temperature": 0.25, "num_predict": int(max_tokens)},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise AIProviderUnavailable(f"Ollama HTTP {exc.code} error.") from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise AIProviderUnavailable(f"Ollama request failed: {scrub_secrets(str(exc))}") from exc

        try:
            content = data["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise AIResponseValidationError("Malformed Ollama response payload.") from exc

        cleaned, warnings = validate_ai_output(content)
        p_tok = int(data.get("prompt_eval_count") or max(len(user_prompt) // 4, 1))
        c_tok = int(data.get("eval_count") or max(len(cleaned) // 4, 1))

        return AIResponse(
            text=cleaned,
            provider=self.name,
            model=self.model,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            total_tokens=p_tok + c_tok,
            estimated_cost_usd=Decimal("0.000000"),
            is_fallback=False,
            warnings=warnings,
        )


def get_configured_ai_provider(preferred: str | None = None) -> AIProvider:
    """Resolve active AI provider from environment config without failing offline."""
    mode = (preferred or os.environ.get("AI_PROVIDER", "auto")).strip().lower()
    if mode == "openai":
        p = OpenAIProvider()
        return p if p.is_configured() else DeterministicFallbackProvider()
    if mode == "ollama":
        return OllamaProvider()
    if mode == "deterministic":
        return DeterministicFallbackProvider()

    # 'auto' mode: prefer OpenAI only when key is explicitly present; else deterministic
    oa = OpenAIProvider()
    if oa.is_configured():
        return oa
    return DeterministicFallbackProvider()


def get_ai_provider_diagnostics() -> dict:
    """Report provider readiness without exposing secrets or claiming untested live reachability."""
    oa = OpenAIProvider()
    ol = OllamaProvider()
    active = get_configured_ai_provider()
    return {
        "configured_mode": os.environ.get("AI_PROVIDER", "auto").strip().lower(),
        "active_provider": active.name,
        "active_model": active.model,
        "openai_key_configured": oa.is_configured(),
        "openai_model": oa.model,
        "ollama_base_url": ol.base_url,
        "ollama_model": ol.model,
        "deterministic_fallback_ready": True,
    }
