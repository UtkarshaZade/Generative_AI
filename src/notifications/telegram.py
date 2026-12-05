"""Telegram Bot API delivery with credential-safe error handling."""

from typing import Any, Dict, Optional

import requests


class TelegramClient:
    def __init__(
        self,
        token: Optional[str],
        chat_id: Optional[str],
        *,
        session: Any = requests,
        timeout_seconds: float = 8.0,
    ) -> None:
        self._token = token.strip() if token and token.strip() else None
        self._chat_id = chat_id.strip() if chat_id and chat_id.strip() else None
        self._session = session
        self._timeout_seconds = timeout_seconds

    @property
    def configured(self) -> bool:
        return bool(self._token and self._chat_id)

    @property
    def token_available(self) -> bool:
        return bool(self._token)

    def get_me(self) -> Dict[str, Any]:
        """Validate bot credentials without returning the token."""
        response = self._get_api_result("getMe")
        if not response["ok"]:
            return response
        result = response["result"]
        if (
            not isinstance(result, dict)
            or result.get("is_bot") is not True
            or result.get("id") is None
        ):
            return {"ok": False, "error": "Telegram returned an invalid bot response."}
        return {
            "ok": True,
            "bot_username": result.get("username"),
            "bot_name": result.get("first_name"),
        }

    def get_updates(self) -> Dict[str, Any]:
        """Return deduplicated private chat identities, never message contents."""
        response = self._get_api_result("getUpdates", {"allowed_updates": ["message"]})
        if not response["ok"]:
            return response
        if not isinstance(response["result"], list):
            return {"ok": False, "error": "Telegram returned invalid update data."}
        chats = {}
        for update in response["result"]:
            if not isinstance(update, dict):
                return {"ok": False, "error": "Telegram returned invalid update data."}
            message = update.get("message") or {}
            if not isinstance(message, dict):
                continue
            chat = message.get("chat") or {}
            if not isinstance(chat, dict):
                continue
            if chat.get("type") != "private" or chat.get("id") is None:
                continue
            chat_id = str(chat["id"])
            name = " ".join(
                item for item in (chat.get("first_name"), chat.get("last_name")) if item
            )
            chats[chat_id] = {
                "chat_id": chat_id,
                "name": name or chat.get("username") or "Private chat",
                "username": chat.get("username"),
            }
        return {"ok": True, "chats": list(chats.values()), "updates_found": len(response["result"])}

    def send_message(self, message: str) -> Dict[str, Any]:
        if not self.configured:
            return {"status": "not_configured", "detail": "Telegram is not configured."}
        try:
            response = self._session.post(
                f"https://api.telegram.org/bot{self._token}/sendMessage",
                json={"chat_id": self._chat_id, "text": message},
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok"):
                return {
                    "status": "failed",
                    "detail": "Telegram rejected the message; credentials were withheld.",
                }
            return {"status": "sent", "detail": "Telegram message delivered."}
        except requests.RequestException:
            return {
                "status": "failed",
                "detail": "Telegram request failed; connection details were withheld.",
            }
        except (ValueError, TypeError, AttributeError):
            return {
                "status": "failed",
                "detail": "Telegram returned an invalid response; credentials were withheld.",
            }

    def _get_api_result(
        self, method: str, params: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        if not self.token_available:
            return {"ok": False, "error": "Telegram bot token is missing from .env."}
        try:
            response = self._session.get(
                f"https://api.telegram.org/bot{self._token}/{method}",
                params=params,
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            if (
                not isinstance(payload, dict)
                or not payload.get("ok")
                or "result" not in payload
            ):
                return {
                    "ok": False,
                    "error": "Telegram rejected the request. Check the bot token and try again.",
                }
            return {"ok": True, "result": payload["result"]}
        except requests.HTTPError as error:
            if method == "getUpdates" and getattr(error.response, "status_code", None) == 409:
                return {
                    "ok": False,
                    "error": (
                        "Telegram getUpdates is unavailable while a webhook is configured. "
                        "Remove the webhook or use a private message update already received."
                    ),
                }
            return {
                "ok": False,
                "error": "Telegram API request failed. Check bot configuration and network access.",
            }
        except requests.RequestException:
            return {
                "ok": False,
                "error": "Telegram API request failed. Check network access and try again.",
            }
        except (ValueError, TypeError, AttributeError):
            return {
                "ok": False,
                "error": "Telegram returned an invalid response.",
            }
