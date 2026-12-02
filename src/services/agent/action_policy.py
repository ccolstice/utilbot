"""Default-deny gates for side-effecting Telegram actions."""

from __future__ import annotations

from dataclasses import dataclass


AGENT_REACTION_POOL = ("💩", "💊", "💀", "🤮")


@dataclass(frozen=True, slots=True)
class ActionPolicy:
    agent_enabled: bool
    allow_archive: bool = False
    allow_replies: bool = False
    allow_reactions: bool = False

    def permits(self, capability: str, *, owner_confirmed: bool = False,
                 autonomous: bool = False) -> bool:
        if not self.agent_enabled:
            return False
        if capability in {"read", "propose_action"}:
            return True
        if capability == "archive":
            return self.allow_archive and owner_confirmed
        if capability == "send_message":
            return self.allow_replies and (owner_confirmed or autonomous)
        if capability == "send_reaction":
            return self.allow_reactions and (owner_confirmed or autonomous)
        return False

    def require(self, capability: str, *, owner_confirmed: bool = False,
                autonomous: bool = False) -> None:
        if not self.permits(capability, owner_confirmed=owner_confirmed, autonomous=autonomous):
            raise PermissionError(f"Agent action is disabled by policy: {capability}.")
