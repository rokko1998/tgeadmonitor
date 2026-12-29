"""MTProto listener with runtime source activation."""
from __future__ import annotations
import logging
import time
from datetime import timezone
from typing import Awaitable, Callable
from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError, RPCError
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat as TelegramChat
from src.config.loader import Chat

log = logging.getLogger("listener")

def build_client(api_id: int, api_hash: str, session: str, data_dir) -> TelegramClient:
    sess = StringSession(session) if session else str(data_dir / "account")
    return TelegramClient(sess, api_id, api_hash, connection_retries=None, retry_delay=5,
                          auto_reconnect=True, request_retries=5, flood_sleep_threshold=0)

def message_url(chat_username: str | None, chat_id: int, message_id: int) -> str | None:
    if chat_username:
        return f"https://t.me/{chat_username}/{message_id}"
    s = str(chat_id)
    return f"https://t.me/c/{s[4:]}/{message_id}" if s.startswith("-100") else None

class Listener:
    def __init__(self, client: TelegramClient, chats: list[Chat],
                 on_message: Callable):
        self.client, self.chats, self.on_message = client, chats, on_message
        self.resolved: dict[int, Chat] = {}
        self._registered = False
        self.retry_after = 0.0

    def resolve_dialogs(self, dialogs) -> list[Chat]:
        """Restore known members by peer ID, without making a username request per chat."""
        members = {d.id: d.entity for d in dialogs
                   if isinstance(d.entity, (Channel, TelegramChat))
                   and not getattr(d.entity, "left", False)
                   and not getattr(d.entity, "deactivated", False)
                   and not getattr(d.entity, "migrated_to", None)}
        available = []
        for chat in self.chats:
            if not chat.enabled or chat.chat_id not in members or chat.chat_id in self.resolved:
                continue
            entity = members[chat.chat_id]
            chat.username = getattr(entity, "username", None)
            self.resolved[chat.chat_id] = chat
            available.append(chat)
        return available

    async def resolve_chat(self, chat: Chat, *, by_id: bool = False) -> Chat | None:
        ref = chat.chat_id if by_id or not chat.username else chat.username
        try:
            entity = await self.client.get_entity(ref)
        except FloodWaitError as exc:
            self.retry_after = time.time() + exc.seconds + 1
            log.warning("SOURCE_FLOOD_WAIT %s seconds=%s", chat.id, exc.seconds)
            return None
        except (RPCError, ValueError) as e:
            log.error("SOURCE_UNAVAILABLE %s (%s): %s", chat.id, ref, e)
            return None
        if not isinstance(entity, (Channel, TelegramChat)) or getattr(entity, "left", False):
            log.warning("SOURCE_NOT_JOINED %s", chat.id)
            return None
        peer_id = utils.get_peer_id(entity)
        if not chat.enabled or (chat.chat_id is not None and peer_id != chat.chat_id):
            return None
        chat.chat_id = peer_id
        chat.username = getattr(entity, "username", None)
        self.resolved[chat.chat_id] = chat
        log.info("SOURCE_OK %s -> %s type=%s", chat.id, chat.chat_id, chat.source_type)
        return chat

    async def resolve_chats(self) -> list[Chat]:
        ok = []
        for chat in self.chats:
            if self.retry_after > time.time():
                break
            if not chat.enabled or chat.chat_id in self.resolved or (chat.username and any(
                (c.username or "").lower() == chat.username.lower() for c in self.resolved.values()
            )):
                continue
            resolved = await self.resolve_chat(chat)
            if resolved:
                ok.append(resolved)
        return ok

    async def add_chat(self, chat: Chat) -> Chat:
        # A username can change hands. Restore a known source using the cached peer ID.
        resolved = await self.resolve_chat(chat, by_id=chat.chat_id is not None)
        if not resolved:
            raise ValueError(f"Could not resolve {chat.id}")
        if all(c.chat_id != resolved.chat_id for c in self.chats):
            self.chats.append(resolved)
        return resolved

    def remove_chat(self, chat_id: int) -> None:
        self.resolved.pop(chat_id, None)
        # A background resolve_chats pass may still be iterating the old list.
        for chat in self.chats:
            if chat.chat_id == chat_id:
                chat.enabled = False
        self.chats = [chat for chat in self.chats if chat.chat_id != chat_id]

    def register(self) -> None:
        if self._registered:
            return
        self._registered = True
        from src.storage.models import IncomingMessage

        @self.client.on(events.NewMessage(incoming=True))
        async def handler(event) -> None:
            try:
                chat = self.resolved.get(event.chat_id)
                if chat is None:
                    return
                text = event.message.message
                if not text:
                    return
                sender = await event.get_sender()
                date = event.message.date
                if date and date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                msg = IncomingMessage(
                    chat_id=event.chat_id, chat_title=chat.name,
                    telegram_message_id=event.message.id,
                    user_id=getattr(sender, "id", None),
                    username=getattr(sender, "username", None),
                    first_name=getattr(sender, "first_name", None) or getattr(sender, "title", None),
                    text=text, date=date,
                    message_url=message_url(chat.username, event.chat_id, event.message.id),
                    is_bot=bool(getattr(sender, "bot", False)),
                )
                result = self.on_message(msg)
                if result is not None:
                    await result
            except Exception:
                log.exception("Handler error chat_id=%s", event.chat_id)
