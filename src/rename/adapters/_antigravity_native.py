"""The local ConversationService shipped with Antigravity 2.35 and later."""

from __future__ import annotations

import http.client
import json
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from .. import util

_IDLE = "RUN_STATE_IDLE"


@dataclass(frozen=True)
class ConversationService:
    port: int
    token: str = field(repr=False)

    def request(self, method: str, payload: dict) -> dict:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(
                "POST", f"/product.v1.ConversationService/{method}", json.dumps(payload),
                {
                    "Content-Type": "application/json",
                    "Connect-Protocol-Version": "1",
                    "x-antigravity-csrf-token": self.token,
                },
            )
            with closing(connection.getresponse()) as response:
                if response.status != 200:
                    raise RuntimeError(f"Antigravity {method} failed (HTTP {response.status})")
                return util.json_object(response.read(), unique_keys=True)
        finally:
            connection.close()

    def list_conversations(self) -> list[dict]:
        items = []
        page_token = None
        seen_tokens = set()
        while True:
            payload = {"pageSize": 100}
            if page_token:
                payload["pageToken"] = page_token
            result = self.request("ListConversations", payload)
            page = result.get("conversations", [])
            if not isinstance(page, list):
                raise ValueError("invalid conversation list")
            items.extend(page)
            page_token = result.get("nextPageToken")
            if not page_token:
                return items
            if not isinstance(page_token, str) or page_token in seen_tokens:
                raise RuntimeError("Antigravity returned a repeated conversation page")
            seen_tokens.add(page_token)

    def set_title(
        self, conversation_id: str, title: str, old_title: str | None,
        update_time: str | None,
    ) -> None:
        body = {"conversationId": conversation_id}
        current = self.request("GetConversation", body)
        current = current.get("conversation", current)
        if not isinstance(current, dict) or current.get("id") != conversation_id:
            raise RuntimeError("Antigravity returned a different conversation")
        state = current.get("state", {})
        annotations = current.get("annotations")
        if annotations is None:
            annotations = {}
        if not isinstance(annotations, dict) or not isinstance(state, dict):
            raise RuntimeError("invalid conversation metadata")
        if annotations.get("archived") or state.get("runState") != _IDLE:
            raise RuntimeError("Antigravity conversation is archived or no longer idle")
        if display_title(current) != old_title or state.get("updateTime") != update_time:
            raise RuntimeError("Antigravity conversation changed during rename")

        result = self.request("UpdateConversation", {
            **body, "annotations": {"title": title},
        })
        saved = result.get("conversation", result)
        if (not isinstance(saved, dict) or saved.get("id") != conversation_id
                or display_title(saved) != title):
            raise RuntimeError("Antigravity did not confirm the new conversation title")


def display_title(conversation: dict) -> str | None:
    for field_name, key in (("annotations", "title"), ("state", "summary")):
        obj = conversation.get(field_name)
        if isinstance(obj, dict) and isinstance(obj.get(key), str) and obj[key].strip():
            return obj[key]
    return None


def discover_conversations(root: Path) -> tuple[ConversationService, list[dict]] | None:
    # The running desktop app publishes its local server connection here.
    # Each attempt uses that descriptor's credentials on loopback only.
    for descriptor in sorted((root / "daemon").glob("hub_*.json")):
        try:
            data = util.json_object(util.read_regular(descriptor), unique_keys=True)
        except (OSError, ValueError, RecursionError):
            continue
        port, token = data.get("httpPort"), data.get("csrfToken")
        if type(port) is not int or not 0 < port < 65536:
            continue
        if (not isinstance(token, str) or not token.strip()
                or not token.isascii() or not token.isprintable()):
            continue
        client = ConversationService(port, token)
        try:
            return client, client.list_conversations()
        except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, RuntimeError):
            continue
    return None
