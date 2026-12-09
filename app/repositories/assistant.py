"""Tenant-scoped storage for the in-app AI assistant.

Conversations are private to their user: every read that serves a user filters by
``user_id`` as well as by workspace, so another user's conversation is simply not
found. Pending actions are writes the assistant proposed; they leave ``pending``
exactly once (confirm, cancel, fail or expire). Nothing here commits: the caller
owns the transaction, as with the other repositories.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from app.models import AiConversation, AiMessage, AiPendingAction


ROLES = frozenset({"user", "assistant"})
FINAL_STATUSES = frozenset({"confirmed", "cancelled", "expired", "failed"})
TITLE_MAX_LENGTH = 200


class AssistantScopeError(RuntimeError):
    pass


class AssistantConversationNotFoundError(LookupError):
    pass


@dataclass(frozen=True)
class UsageTotals:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    messages: int


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AssistantRepository:
    def __init__(self, session: Session, workspace_id: str) -> None:
        self.session = session
        context_workspace_id = session.scalar(
            text("SELECT current_setting('smartcrm.workspace_id', true)")
        )
        if not context_workspace_id:
            raise AssistantScopeError("workspace context unavailable")
        context_workspace_id = str(context_workspace_id)
        if not workspace_id or workspace_id != context_workspace_id:
            raise AssistantScopeError("workspace context mismatch")
        self.workspace_id = context_workspace_id

    # Conversations -------------------------------------------------------

    def create_conversation(
        self, *, user_id: str, title: str = "", now: datetime | None = None
    ) -> AiConversation:
        moment = now or _utcnow()
        conversation = AiConversation(
            workspace_id=self.workspace_id,
            user_id=user_id,
            title=(title or "").strip()[:TITLE_MAX_LENGTH],
            created_at=moment,
            updated_at=moment,
        )
        self.session.add(conversation)
        self.session.flush()
        return conversation

    def list_conversations(self, user_id: str, *, limit: int | None = None) -> list[AiConversation]:
        query = (
            select(AiConversation)
            .where(
                AiConversation.workspace_id == self.workspace_id,
                AiConversation.user_id == user_id,
            )
            .order_by(AiConversation.updated_at.desc(), AiConversation.created_at.desc(), AiConversation.id)
        )
        if limit is not None:
            query = query.limit(limit)
        return list(self.session.scalars(query).all())

    def get_conversation(self, conversation_id: str, user_id: str) -> AiConversation | None:
        return self.session.scalar(
            select(AiConversation).where(
                AiConversation.workspace_id == self.workspace_id,
                AiConversation.id == conversation_id,
                AiConversation.user_id == user_id,
            )
        )

    def rename_conversation(self, conversation_id: str, user_id: str, title: str) -> AiConversation | None:
        conversation = self.get_conversation(conversation_id, user_id)
        if conversation is not None:
            conversation.title = (title or "").strip()[:TITLE_MAX_LENGTH]
            self.session.flush()
        return conversation

    def delete_conversation(self, conversation_id: str, user_id: str) -> bool:
        deleted = self.session.execute(
            delete(AiConversation).where(
                AiConversation.workspace_id == self.workspace_id,
                AiConversation.id == conversation_id,
                AiConversation.user_id == user_id,
            )
        )
        return bool(deleted.rowcount)

    # Messages -----------------------------------------------------------

    def append_message(
        self,
        conversation_id: str,
        *,
        role: str,
        content: list[dict[str, Any]],
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        now: datetime | None = None,
    ) -> AiMessage:
        """Add the next message of a conversation (its sequence is last + 1).

        The conversation row is locked so concurrent appends take turns, and its
        ``updated_at`` moves to the message time (newest-first listing, retention).
        """
        if role not in ROLES:
            raise ValueError("unsupported assistant message role")
        if not isinstance(content, list):
            raise ValueError("message content must be a list of content blocks")
        conversation = self.session.scalar(
            select(AiConversation)
            .where(
                AiConversation.workspace_id == self.workspace_id,
                AiConversation.id == conversation_id,
            )
            .with_for_update()
        )
        if conversation is None:
            raise AssistantConversationNotFoundError("assistant conversation not found")
        last_sequence = self.session.scalar(
            select(func.max(AiMessage.sequence)).where(
                AiMessage.workspace_id == self.workspace_id,
                AiMessage.conversation_id == conversation_id,
            )
        )
        moment = now or _utcnow()
        message = AiMessage(
            workspace_id=self.workspace_id,
            conversation_id=conversation_id,
            sequence=0 if last_sequence is None else last_sequence + 1,
            role=role,
            content=content,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            created_at=moment,
        )
        self.session.add(message)
        conversation.updated_at = moment
        self.session.flush()
        return message

    def load_messages(self, conversation_id: str) -> list[AiMessage]:
        return list(
            self.session.scalars(
                select(AiMessage)
                .where(
                    AiMessage.workspace_id == self.workspace_id,
                    AiMessage.conversation_id == conversation_id,
                )
                .order_by(AiMessage.sequence.asc())
            ).all()
        )

    # Pending actions ----------------------------------------------------

    def create_pending_action(
        self,
        *,
        conversation_id: str,
        user_id: str,
        tool_use_id: str,
        tool_name: str,
        tool_input: dict[str, Any],
        preview: dict[str, Any],
        expires_at: datetime,
        now: datetime | None = None,
    ) -> AiPendingAction:
        action = AiPendingAction(
            workspace_id=self.workspace_id,
            conversation_id=conversation_id,
            user_id=user_id,
            tool_use_id=tool_use_id,
            tool_name=tool_name,
            tool_input=tool_input,
            preview=preview,
            status="pending",
            expires_at=expires_at,
            created_at=now or _utcnow(),
        )
        self.session.add(action)
        self.session.flush()
        return action

    def get_pending_action(self, action_id: str, user_id: str) -> AiPendingAction | None:
        return self.session.scalar(
            select(AiPendingAction).where(
                AiPendingAction.workspace_id == self.workspace_id,
                AiPendingAction.id == action_id,
                AiPendingAction.user_id == user_id,
            )
        )

    def list_pending_actions(self, conversation_id: str) -> list[AiPendingAction]:
        return list(
            self.session.scalars(
                select(AiPendingAction)
                .where(
                    AiPendingAction.workspace_id == self.workspace_id,
                    AiPendingAction.conversation_id == conversation_id,
                )
                .order_by(AiPendingAction.created_at.asc(), AiPendingAction.id)
            ).all()
        )

    def resolve_pending_action(
        self,
        action_id: str,
        status: str,
        result: dict[str, Any] | None = None,
        *,
        now: datetime | None = None,
    ) -> AiPendingAction | None:
        """Move an action out of ``pending`` exactly once.

        Returns the resolved action, or None when it does not exist or was already
        resolved (a second click, a race). An action past ``expires_at`` can no
        longer be confirmed: it is marked ``expired`` instead and None is returned.
        """
        if status not in FINAL_STATUSES:
            raise ValueError("unsupported pending action status")
        moment = now or _utcnow()
        pending = (
            AiPendingAction.workspace_id == self.workspace_id,
            AiPendingAction.id == action_id,
            AiPendingAction.status == "pending",
        )
        if status == "confirmed":
            expired = self.session.execute(
                update(AiPendingAction)
                .where(*pending, AiPendingAction.expires_at <= moment)
                .values(status="expired", resolved_at=moment)
                .execution_options(synchronize_session=False)
            )
            if expired.rowcount:
                self._refresh(action_id)
                return None
        resolved_id = self.session.scalar(
            update(AiPendingAction)
            .where(*pending)
            .values(status=status, resolved_at=moment, result=result)
            .returning(AiPendingAction.id)
            .execution_options(synchronize_session=False)
        )
        if resolved_id is None:
            return None
        return self._refresh(action_id)

    def expire_pending_actions(self, now: datetime | None = None) -> int:
        moment = now or _utcnow()
        expired = self.session.execute(
            update(AiPendingAction)
            .where(
                AiPendingAction.workspace_id == self.workspace_id,
                AiPendingAction.status == "pending",
                AiPendingAction.expires_at <= moment,
            )
            .values(status="expired", resolved_at=moment)
            .execution_options(synchronize_session=False)
        )
        self.session.expire_all()
        return int(expired.rowcount or 0)

    # Retention and usage ------------------------------------------------

    def delete_conversations_older_than(self, cutoff: datetime) -> int:
        """Delete conversations idle since before ``cutoff`` (messages and actions cascade)."""
        deleted = self.session.execute(
            delete(AiConversation)
            .where(
                AiConversation.workspace_id == self.workspace_id,
                AiConversation.updated_at < cutoff,
            )
            .execution_options(synchronize_session=False)
        )
        self.session.expire_all()
        return int(deleted.rowcount or 0)

    def usage_totals(
        self,
        user_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> UsageTotals:
        """Sum token usage of assistant messages, for the workspace or one user."""
        query = select(
            func.coalesce(func.sum(AiMessage.input_tokens), 0),
            func.coalesce(func.sum(AiMessage.output_tokens), 0),
            func.coalesce(func.sum(AiMessage.cache_read_tokens), 0),
            func.count(AiMessage.id),
        ).where(
            AiMessage.workspace_id == self.workspace_id,
            AiMessage.role == "assistant",
        )
        if user_id is not None:
            query = query.join(AiConversation, AiConversation.id == AiMessage.conversation_id).where(
                AiConversation.user_id == user_id
            )
        if since is not None:
            query = query.where(AiMessage.created_at >= since)
        if until is not None:
            query = query.where(AiMessage.created_at < until)
        input_tokens, output_tokens, cache_read_tokens, messages = self.session.execute(query).one()
        return UsageTotals(
            input_tokens=int(input_tokens),
            output_tokens=int(output_tokens),
            cache_read_tokens=int(cache_read_tokens),
            messages=int(messages),
        )

    def _refresh(self, action_id: str) -> AiPendingAction | None:
        action = self.session.get(AiPendingAction, action_id, populate_existing=True)
        return action
