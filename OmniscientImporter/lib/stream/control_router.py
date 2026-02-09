"""Routing for inbound control messages from iOS/helper."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, Optional


logger = logging.getLogger(__name__)

ControlHandler = Callable[[Dict[str, Any]], Any]


class ControlMessageRouter:
    """Dispatches control messages to named handlers."""

    def __init__(self):
        self._handlers: Dict[str, ControlHandler] = {}
        self._fallback_handler: Optional[ControlHandler] = None

    def register_handler(self, msg_type: str, handler: ControlHandler) -> None:
        self._handlers[msg_type] = handler

    def unregister_handler(self, msg_type: str) -> None:
        self._handlers.pop(msg_type, None)

    def set_fallback_handler(self, handler: Optional[ControlHandler]) -> None:
        self._fallback_handler = handler

    def clear(self) -> None:
        self._handlers.clear()
        self._fallback_handler = None

    def known_message_types(self) -> Dict[str, ControlHandler]:
        return dict(self._handlers)

    def route(self, message: Any) -> bool:
        payload = self._normalize(message)
        if payload is None:
            logger.warning("Stream control router received invalid payload")
            return False

        msg_type = str(payload.get("type", "")).strip()
        if not msg_type:
            logger.warning("Stream control router message missing `type`")
            return False

        handler = self._handlers.get(msg_type, self._fallback_handler)
        if handler is None:
            logger.info("No handler registered for stream control message `%s`", msg_type)
            return False

        try:
            handler(payload)
            return True
        except Exception:
            logger.exception("Control handler failed for `%s`", msg_type)
            return False

    @staticmethod
    def _normalize(message: Any) -> Optional[Dict[str, Any]]:
        if isinstance(message, dict):
            return message
        if isinstance(message, (bytes, bytearray)):
            try:
                return json.loads(message.decode("utf-8"))
            except ValueError:
                return None
        if isinstance(message, str):
            try:
                return json.loads(message)
            except ValueError:
                return None
        return None

