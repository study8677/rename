"""Namer that calls the Anthropic or OpenAI API directly (stdlib urllib only).

Fast and high quality. Requires an API key in the environment:
  - anthropic -> ANTHROPIC_API_KEY
  - openai    -> OPENAI_API_KEY
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .. import util
from .base import INSTRUCTION, Namer, build_excerpt

_TIMEOUT = 30
_ENDPOINTS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "anthropic": "https://api.anthropic.com/v1/messages",
}

_DEFAULT_MODEL = {
    "anthropic": "claude-haiku-4-5",
    "openai": "gpt-4o-mini",
}
_ENV_KEY = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}


def _title(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


class ApiNamer(Namer):
    def __init__(self, name: str, options: dict | None = None):
        self.name = name  # "anthropic" or "openai"
        self.options = options or {}
        model = self.options.get("model")
        self.model = (model.strip() if isinstance(model, str) else "") or _DEFAULT_MODEL[name]

    def _api_key(self) -> str | None:
        for value in (self.options.get("api_key"), os.environ.get(_ENV_KEY[self.name])):
            if isinstance(value, str) and (key := value.strip()):
                if key.isascii() and key.isprintable() and " " not in key:
                    return key
        return None

    def available(self) -> bool:
        return self._api_key() is not None

    def _post(self, url: str, headers: dict, payload: dict) -> dict | None:
        try:
            # Only send credentials to the fixed provider endpoint. Redirects
            # must never carry API keys to a second host.
            parts = urlsplit(url.strip().rstrip("/"))
            endpoint = parts._replace(netloc=parts.netloc.lower()).geturl()
            if endpoint != _ENDPOINTS[self.name]:
                return None
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(endpoint, data=data, method="POST")
            for key, value in headers.items():
                req.add_unredirected_header(key, value)
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                return util.json_object(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            exc.close()
            util.log(f"{self.name} API HTTP {exc.code}", level="debug")
        except (OSError, ValueError, http.client.HTTPException, RecursionError) as exc:
            util.log(f"{self.name} API call failed: {type(exc).__name__}", level="debug")
        return None

    def generate(self, messages, *, old_title=None, cwd=None, tool=None):
        key = self._api_key()
        if not key:
            return None
        excerpt = build_excerpt(messages)
        if not excerpt:
            return None
        user_content = f"--- conversation ---\n{excerpt}\n--- end ---"

        if self.name == "anthropic":
            resp = self._post(
                _ENDPOINTS[self.name],
                {
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                {
                    "model": self.model,
                    "max_tokens": 32,
                    "system": INSTRUCTION,
                    "messages": [{"role": "user", "content": user_content}],
                },
            )
            if not resp:
                return None
            try:
                return _title(resp["content"][0]["text"])
            except (KeyError, IndexError, TypeError):
                return None

        # openai
        resp = self._post(
            _ENDPOINTS[self.name],
            {"authorization": f"Bearer {key}", "content-type": "application/json"},
            {
                "model": self.model,
                "max_tokens": 32,
                "messages": [
                    {"role": "system", "content": INSTRUCTION},
                    {"role": "user", "content": user_content},
                ],
            },
        )
        if not resp:
            return None
        try:
            return _title(resp["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError):
            return None
