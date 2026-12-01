"""Supported first-class agent providers and curated model choices."""

PROVIDERS = ("codex", "claude", "gemini")

PROVIDER_MODELS: dict[str, tuple[str, ...]] = {
    "claude": ("sonnet", "opus", "haiku"),
    "codex": ("gpt-5.4", "gpt-5.3-codex", "gpt-5.2-codex", "o3"),
    "gemini": ("gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-pro-preview"),
}
