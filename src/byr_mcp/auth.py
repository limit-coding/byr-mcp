import json
import os
from dataclasses import dataclass

import keyring
from keyring.errors import KeyringError

SERVICE_NAME = "byr-mcp"
SESSION_ACCOUNT = "forum-session"


class SessionStoreError(RuntimeError):
    pass


@dataclass(frozen=True)
class SavedSession:
    username: str
    cookie: str


class SessionStore:
    """Keep the forum session in the OS credential store, never in the index."""

    def load(self) -> SavedSession | None:
        env_cookie = os.getenv("BYR_SESSION_COOKIE")
        if env_cookie:
            return SavedSession(
                username=os.getenv("BYR_USERNAME", "environment"), cookie=env_cookie
            )
        try:
            raw = keyring.get_password(SERVICE_NAME, SESSION_ACCOUNT)
        except KeyringError as exc:
            raise SessionStoreError(f"无法读取系统凭据存储：{exc}") from exc
        if not raw:
            return None
        try:
            payload = json.loads(raw)
            return SavedSession(username=str(payload["username"]), cookie=str(payload["cookie"]))
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise SessionStoreError("系统凭据存储中的 BYR 会话格式已损坏") from exc

    def save(self, session: SavedSession) -> None:
        try:
            keyring.set_password(
                SERVICE_NAME,
                SESSION_ACCOUNT,
                json.dumps(
                    {"username": session.username, "cookie": session.cookie},
                    ensure_ascii=False,
                ),
            )
        except KeyringError as exc:
            raise SessionStoreError(f"无法保存到系统凭据存储：{exc}") from exc

    def delete(self) -> bool:
        if self.load() is None:
            return False
        try:
            keyring.delete_password(SERVICE_NAME, SESSION_ACCOUNT)
        except KeyringError as exc:
            raise SessionStoreError(f"无法从系统凭据存储删除会话：{exc}") from exc
        return True

    def available(self) -> bool:
        try:
            return self.load() is not None
        except SessionStoreError:
            return False
