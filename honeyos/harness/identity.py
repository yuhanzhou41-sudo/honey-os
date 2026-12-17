"""Server-side task and action identity for the harness layer.

Tokens are HMAC-signed by an authority key that lives outside the work session
(``harness/identity.key``, mode 0600).  A model, tool result, browsed page or
plugin can therefore never mint or widen a task: the only issuance API is this
server-side authority, and every child token is a strict subset of its parent
(owner/lane/root inherited, capabilities and budget only shrink).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from honeyos.harness.contracts import Lane, TaskPurpose, canonical_json

TOKEN_VERSION = 1


class IdentityError(RuntimeError):
    """A token is missing, forged, expired, or used outside its scope."""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


@dataclass(frozen=True)
class TokenClaims:
    task_id: str
    root_id: str
    owner: str
    lane: Lane
    purpose: TaskPurpose
    capabilities: tuple[str, ...]
    budget_tokens: int
    budget_requests: int
    permission_revision: int
    budget_revision: int
    issued_at: int
    expires_at: int
    action_id: str = ""
    capability: str = ""

    def allows(self, capability: str) -> bool:
        return capability in self.capabilities


class IdentityAuthority:
    """Issues and verifies task/action capability tokens."""

    def __init__(self, base: Path, *, secret: bytes | None = None) -> None:
        self.base = Path(base)
        self._secret = secret if secret is not None else self._load_or_create_secret()

    # ------------------------------------------------------------------
    # key material
    # ------------------------------------------------------------------
    def _secret_path(self) -> Path:
        return self.base / "identity.key"

    def _load_or_create_secret(self) -> bytes:
        path = self._secret_path()
        if path.exists():
            raw = path.read_bytes().strip()
            if len(raw) < 32:
                raise IdentityError("harness identity key is too short")
            return raw
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(48)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError:  # another process won the race
            return path.read_bytes().strip()
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        return raw

    # ------------------------------------------------------------------
    # signing
    # ------------------------------------------------------------------
    def _sign(self, payload: Mapping[str, object]) -> str:
        body = _b64encode(canonical_json(payload).encode("utf-8"))
        mac = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64encode(mac)}"

    def _verify_signature(self, token: str) -> dict[str, object]:
        if not isinstance(token, str) or token.count(".") != 1:
            raise IdentityError("malformed capability token")
        body, signature = token.split(".", 1)
        expected = hmac.new(
            self._secret, body.encode("ascii"), hashlib.sha256
        ).digest()
        try:
            provided = _b64decode(signature)
        except (ValueError, TypeError) as exc:
            raise IdentityError("malformed capability signature") from exc
        if not hmac.compare_digest(provided, expected):
            raise IdentityError("capability signature mismatch")
        try:
            payload = json.loads(_b64decode(body).decode("utf-8"))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise IdentityError("malformed capability payload") from exc
        if not isinstance(payload, dict):
            raise IdentityError("malformed capability payload")
        return payload

    # ------------------------------------------------------------------
    # issuance
    # ------------------------------------------------------------------
    def issue(
        self,
        *,
        task_id: str,
        owner: str,
        lane: Lane,
        purpose: TaskPurpose,
        capabilities: Iterable[str],
        budget_tokens: int,
        budget_requests: int,
        root_id: str | None = None,
        permission_revision: int = 1,
        budget_revision: int = 1,
        ttl_seconds: int = 3600,
        now: float | None = None,
    ) -> str:
        issued = int(now if now is not None else time.time())
        caps = tuple(sorted({str(item) for item in capabilities if str(item)}))
        if not task_id or not owner:
            raise IdentityError("task identity requires task_id and owner")
        if budget_tokens < 0 or budget_requests < 0:
            raise IdentityError("budget cannot be negative")
        payload = {
            "v": TOKEN_VERSION,
            "task_id": task_id,
            "root_id": root_id or task_id,
            "owner": owner,
            "lane": Lane(lane).value,
            "purpose": TaskPurpose(purpose).value,
            "caps": list(caps),
            "budget_tokens": int(budget_tokens),
            "budget_requests": int(budget_requests),
            "permission_revision": int(permission_revision),
            "budget_revision": int(budget_revision),
            "iat": issued,
            "exp": issued + int(ttl_seconds),
        }
        return self._sign(payload)

    def derive_child(
        self,
        parent_token: str,
        *,
        task_id: str,
        purpose: TaskPurpose | None = None,
        capabilities: Iterable[str] | None = None,
        budget_tokens: int | None = None,
        budget_requests: int | None = None,
        ttl_seconds: int = 1800,
        now: float | None = None,
    ) -> str:
        """Issue a child token that can only narrow the parent's scope."""

        parent = self.verify(parent_token, now=now)
        requested_caps = (
            parent.capabilities
            if capabilities is None
            else tuple(sorted({str(item) for item in capabilities}))
        )
        escalated = [cap for cap in requested_caps if cap not in parent.capabilities]
        if escalated:
            raise IdentityError(
                "child capability exceeds parent scope: " + ", ".join(sorted(escalated))
            )
        child_tokens = parent.budget_tokens if budget_tokens is None else budget_tokens
        child_requests = (
            parent.budget_requests if budget_requests is None else budget_requests
        )
        if child_tokens > parent.budget_tokens or child_requests > parent.budget_requests:
            raise IdentityError("child budget exceeds parent budget")
        issued = int(now if now is not None else time.time())
        payload = {
            "v": TOKEN_VERSION,
            "task_id": task_id,
            "root_id": parent.root_id,
            "owner": parent.owner,
            "lane": parent.lane.value,
            "purpose": (purpose or parent.purpose).value,
            "caps": list(requested_caps),
            "budget_tokens": int(child_tokens),
            "budget_requests": int(child_requests),
            "permission_revision": parent.permission_revision,
            "budget_revision": parent.budget_revision,
            "iat": issued,
            "exp": min(parent.expires_at, issued + int(ttl_seconds)),
        }
        return self._sign(payload)

    def issue_action(
        self,
        task_token: str,
        *,
        action_id: str,
        capability: str,
        now: float | None = None,
    ) -> str:
        """Bind one concrete action to a live task token."""

        claims = self.verify(task_token, now=now)
        if not claims.allows(capability):
            raise IdentityError(f"task is not authorized for capability {capability}")
        payload = {
            "v": TOKEN_VERSION,
            "task_id": claims.task_id,
            "root_id": claims.root_id,
            "owner": claims.owner,
            "lane": claims.lane.value,
            "purpose": claims.purpose.value,
            "action_id": action_id,
            "capability": capability,
            "iat": claims.issued_at,
            "exp": claims.expires_at,
        }
        return self._sign(payload)

    # ------------------------------------------------------------------
    # verification
    # ------------------------------------------------------------------
    def verify(
        self,
        token: str,
        *,
        now: float | None = None,
        expected_owner: str | None = None,
        expected_task_id: str | None = None,
        required_capability: str | None = None,
    ) -> TokenClaims:
        payload = self._verify_signature(token)
        if payload.get("v") != TOKEN_VERSION:
            raise IdentityError("unsupported capability token version")
        current = now if now is not None else time.time()
        expires_at = int(payload.get("exp") or 0)
        if expires_at <= current:
            raise IdentityError("capability token expired")
        task_id = str(payload.get("task_id") or "")
        owner = str(payload.get("owner") or "")
        if not task_id or not owner:
            raise IdentityError("capability token has no task identity")
        if expected_task_id is not None and task_id != expected_task_id:
            raise IdentityError("capability token belongs to another task")
        if expected_owner is not None and owner != expected_owner:
            raise IdentityError("capability token belongs to another owner")
        if "action_id" in payload:
            raise IdentityError("action token cannot be used as a task token")
        capabilities = tuple(payload.get("caps") or ())
        if required_capability and required_capability not in capabilities:
            raise IdentityError(f"capability {required_capability} was not granted")
        return TokenClaims(
            task_id=task_id,
            root_id=str(payload.get("root_id") or task_id),
            owner=owner,
            lane=Lane(payload["lane"]),
            purpose=TaskPurpose(payload["purpose"]),
            capabilities=capabilities,
            budget_tokens=int(payload.get("budget_tokens") or 0),
            budget_requests=int(payload.get("budget_requests") or 0),
            permission_revision=int(payload.get("permission_revision") or 1),
            budget_revision=int(payload.get("budget_revision") or 1),
            issued_at=int(payload.get("iat") or 0),
            expires_at=expires_at,
        )

    def verify_action(
        self,
        token: str,
        *,
        task_id: str,
        action_id: str,
        capability: str,
        now: float | None = None,
    ) -> TokenClaims:
        payload = self._verify_signature(token)
        current = now if now is not None else time.time()
        if int(payload.get("exp") or 0) <= current:
            raise IdentityError("action token expired")
        if payload.get("task_id") != task_id:
            raise IdentityError("action token belongs to another task")
        if payload.get("action_id") != action_id:
            raise IdentityError("action token does not match this action")
        if payload.get("capability") != capability:
            raise IdentityError("action token does not match this capability")
        return TokenClaims(
            task_id=task_id,
            root_id=str(payload.get("root_id") or task_id),
            owner=str(payload.get("owner") or ""),
            lane=Lane(payload["lane"]),
            purpose=TaskPurpose(payload["purpose"]),
            capabilities=(capability,),
            budget_tokens=0,
            budget_requests=0,
            permission_revision=1,
            budget_revision=1,
            issued_at=int(payload.get("iat") or 0),
            expires_at=int(payload.get("exp") or 0),
            action_id=action_id,
            capability=capability,
        )


__all__ = ["IdentityAuthority", "IdentityError", "TokenClaims"]
