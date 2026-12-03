"""The local ConversationService shipped with Antigravity 2.35 and later."""

from __future__ import annotations

import http.client
import json
from dataclasses import dataclass, field
from pathlib import Path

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
            response = connection.getresponse()
            if response.status != 200:
                raise RuntimeError(f"Antigravity {method} failed (HTTP {response.status})")
            return json.load(response)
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
            items.extend(result.get("conversations", []))
            page_token = result.get("nextPageToken")
            if not page_token:
                return items
            if page_token in seen_tokens:
                raise RuntimeError("Antigravity returned a repeated conversation page")
            seen_tokens.add(page_token)

    def set_title(
        self, conversation_id: str, title: str, old_title: str | None,
        update_time: str | None,
    ) -> None:
        body = {"conversationId": conversation_id}
        current = self.request("GetConversation", body)
        current = current.get("conversation", current)
        state = current.get("state", {})
        if current.get("annotations", {}).get("archived") or state.get("runState") != _IDLE:
            raise RuntimeError("Antigravity conversation is archived or no longer idle")
        if display_title(current) != old_title or state.get("updateTime") != update_time:
            raise RuntimeError("Antigravity conversation changed during rename")

        result = self.request("UpdateConversation", {
            **body, "annotations": {"title": title},
        })
        saved = result.get("conversation", result)
        if saved.get("id") != conversation_id or display_title(saved) != title:
            raise RuntimeError("Antigravity did not confirm the new conversation title")


def display_title(conversation: dict) -> str | None:
    return (conversation.get("annotations", {}).get("title")
            or conversation.get("state", {}).get("summary"))


def discover_conversations(root: Path) -> tuple[ConversationService, list[dict]] | None:
    # The running desktop app publishes its local server connection here.
    # Each attempt uses that descriptor's credentials on loopback only.
    for descriptor in sorted((root / "daemon").glob("hub_*.json")):
        try:
            data = json.loads(descriptor.read_text(encoding="utf-8"))
            port, token = data["httpPort"], data["csrfToken"]
            if not isinstance(port, int) or not 0 < port < 65536:
                continue
            if not isinstance(token, str) or not token:
                continue
            client = ConversationService(port, token)
            return client, client.list_conversations()
        except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, RuntimeError):
            continue
    return None
