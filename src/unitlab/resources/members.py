from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ._base import Namespace


class MembersNamespace(Namespace):
    def list(
        self, *, search: str | None = None, role: str | None = None
    ) -> list[Member]:
        """List who can be given work: the members the web's assignee picker offers.

        Needs the Manage data permission. In name order.

        Args:
            search: Only members whose name or email contains this (any case).
            role: Only members with this role, by name (any case), e.g.
                ``"Annotator"``.

        Returns:
            One ``Member`` per person; ``member.email`` or ``member`` itself
            goes to ``task.assign()`` and ``workflow.assign_tasks()``.
        """
        params = {
            key: value
            for key, value in (("search", search), ("role", role))
            if value is not None
        }
        return [
            Member._from_raw(row)
            for row in self._all_pages("/api/sdk/members/", params=params or None)
        ]


@dataclass
class Member:
    """A workspace member who can be given work.

    ``can_annotate``/``can_review`` say whether their role may be given
    annotating or reviewing tasks (None when the role is not known);
    ``invited`` that they have not opened the workspace yet; ``is_you`` that
    they created the API key in use.
    """

    id: str
    name: str
    email: str
    role: str
    can_annotate: bool | None = None
    can_review: bool | None = None
    invited: bool = False
    is_you: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @classmethod
    def _from_raw(cls, raw: dict[str, Any]) -> Member:
        return cls(
            id=str(raw["id"]),
            name=str(raw.get("name") or ""),
            email=str(raw.get("email") or ""),
            role=str(raw.get("role") or ""),
            can_annotate=raw.get("can_annotate"),
            can_review=raw.get("can_review"),
            invited=bool(raw.get("invited", False)),
            is_you=bool(raw.get("is_you", False)),
            raw=raw,
        )


def assignee_payload(user: Any = None, user_id: Any = None) -> dict[str, str]:
    """``{"email": ...}`` or ``{"user_id": ...}`` for the assign routes.

    Exactly one of ``user`` and ``user_id``. ``user`` is an email, a member id
    or a ``Member`` (sent by its id): a string with ``@`` is an email, which
    the server compares in any case. ``user_id`` (scripts written before
    ``user``) is always sent as an id, as it was.
    """
    if (user is None) == (user_id is None):
        raise ValueError("Give the member as user or user_id, not both.")
    if user_id is not None:
        return {"user_id": str(getattr(user_id, "id", user_id))}
    value = str(getattr(user, "id", user)).strip()
    if not value:
        raise ValueError("Name the member: an email, a member id or a Member.")
    return {"email": value} if "@" in value else {"user_id": value}
