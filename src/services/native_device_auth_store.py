from __future__ import annotations

import time
import threading

_TABLES_LOCK = threading.Lock()
_TABLES_READY = False


class NativeDeviceAuthStore:
    """Persistence for one-time mobile pairing codes and hashed device tokens."""

    @staticmethod
    def ensure(conn) -> None:
        global _TABLES_READY
        if _TABLES_READY:
            return
        with _TABLES_LOCK:
            if _TABLES_READY:
                return
            conn.execute(
                """CREATE TABLE IF NOT EXISTS secretary_native_pair_codes (
                    code_hash TEXT PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used_at INTEGER
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS secretary_native_devices (
                    token_hash TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL UNIQUE,
                    owner_id INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL
                )"""
            )
            _TABLES_READY = True

    @classmethod
    def issue_pair_code(cls, conn, code_hash: str, owner_id: int, expires_at: int) -> None:
        cls.ensure(conn)
        now = int(time.time())
        conn.execute("DELETE FROM secretary_native_devices WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM secretary_native_pair_codes WHERE expires_at <= ? OR used_at IS NOT NULL", (now,))
        conn.execute("DELETE FROM secretary_native_pair_codes WHERE owner_id = ? AND used_at IS NULL", (owner_id,))
        conn.execute(
            "INSERT INTO secretary_native_pair_codes (code_hash, owner_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (code_hash, owner_id, now, expires_at),
        )

    @classmethod
    def exchange_pair_code(cls, conn, code_hash: str, token_hash: str, device_id: str,
                           owner_id: int, label: str, token_expires_at: int) -> bool:
        cls.ensure(conn)
        now = int(time.time())
        # Claim in one statement, even if multiple workers receive the same code.
        claimed = conn.execute(
            "UPDATE secretary_native_pair_codes SET used_at=? WHERE code_hash=? AND owner_id=? "
            "AND expires_at>? AND used_at IS NULL RETURNING owner_id",
            (now, code_hash, owner_id, now),
        ).fetchone()
        if claimed is None:
            return False
        conn.execute(
            "INSERT INTO secretary_native_devices (token_hash, device_id, owner_id, label, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (token_hash, device_id, owner_id, label[:80], now, token_expires_at),
        )
        return True

    @classmethod
    def owner_for_token(cls, conn, token_hash: str) -> int | None:
        cls.ensure(conn)
        row = conn.execute(
            "SELECT owner_id FROM secretary_native_devices WHERE token_hash = ? AND expires_at > ?",
            (token_hash, int(time.time())),
        ).fetchone()
        return int(row[0]) if row else None

    @classmethod
    def list_devices(cls, conn, owner_id: int) -> list[dict]:
        cls.ensure(conn)
        rows = conn.execute(
            "SELECT device_id, label, created_at, expires_at FROM secretary_native_devices WHERE owner_id = ? AND expires_at > ? ORDER BY created_at DESC LIMIT 50",
            (owner_id, int(time.time())),
        ).fetchall()
        return [{"device_id": str(row[0]), "label": str(row[1] or "Android"), "created_at": int(row[2]), "expires_at": int(row[3])}
                for row in rows]

    @classmethod
    def revoke_device(cls, conn, owner_id: int, device_id: str) -> bool:
        cls.ensure(conn)
        exists = conn.execute(
            "SELECT 1 FROM secretary_native_devices WHERE owner_id = ? AND device_id = ? LIMIT 1",
            (owner_id, device_id),
        ).fetchone()
        if exists is None:
            return False
        conn.execute(
            "DELETE FROM secretary_native_devices WHERE owner_id = ? AND device_id = ?",
            (owner_id, device_id),
        )
        return True

    @classmethod
    def revoke_all(cls, conn, owner_id: int) -> int:
        cls.ensure(conn)
        conn.execute("DELETE FROM secretary_native_pair_codes WHERE owner_id = ?", (owner_id,))
        row = conn.execute(
            "SELECT COUNT(*) FROM secretary_native_devices WHERE owner_id = ?",
            (owner_id,),
        ).fetchone()
        conn.execute("DELETE FROM secretary_native_devices WHERE owner_id = ?", (owner_id,))
        return max(0, int(row[0] if row else 0))
