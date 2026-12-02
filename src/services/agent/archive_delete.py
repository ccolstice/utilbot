"""Retryable Telegram deletion of known private-archive message IDs."""

from __future__ import annotations


async def delete_archive_copies(client, archive_ids: dict[int, list[int]], *, batch_size: int = 100) -> int:
    """Delete only IDs stored under archive-chat keys; propagate partial API errors."""
    if not 1 <= int(batch_size) <= 100:
        raise ValueError("Archive deletion batch size must be between 1 and 100.")
    deleted = 0
    for archive_chat_id, ids in archive_ids.items():
        entity = await client.get_entity(int(archive_chat_id))
        unique_ids = sorted({int(value) for value in ids if int(value) > 0})
        for offset in range(0, len(unique_ids), int(batch_size)):
            batch = unique_ids[offset:offset + int(batch_size)]
            await client.delete_messages(entity, batch)
            deleted += len(batch)
    return deleted
