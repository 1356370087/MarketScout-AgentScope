"""Scoped HMAC service-auth and Ed25519 capability-token primitives."""

from __future__ import annotations

import base64
import hashlib
import heapq
import hmac
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from market_scout.platform.runtime import getenv as config_getenv
from market_scout.sandbox.wire import TaskTokenClaimsV1

TASK_TOKEN_AUDIENCE_GATEWAY = "sandbox-gateway"
_ED25519_PREFIX = "ed25519."


def decode_root_key(encoded: str) -> bytes:
    """Decode and validate a base64 symmetric key (at least 32 raw bytes)."""
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("sandbox_root_signing_key_invalid_base64") from exc
    if len(raw) < 32:
        raise ValueError("sandbox_root_signing_key_too_short")
    return raw


def _hkdf_expand(root: bytes, context: bytes, length: int = 32) -> bytes:
    """Derive a context-separated key with HKDF-SHA256."""
    prk = hmac.new(b"marketscout-sandbox-v1", root, hashlib.sha256).digest()
    output = b""
    previous = b""
    counter = 1
    while len(output) < length:
        previous = hmac.new(
            prk,
            previous + context + bytes([counter]),
            hashlib.sha256,
        ).digest()
        output += previous
        counter += 1
    return output[:length]


def decode_ed25519_private_key(encoded: str) -> Ed25519PrivateKey:
    """Load an Ed25519 private key from PEM text or base64 32-byte raw seed."""
    text = (encoded or "").strip()
    if not text:
        raise ValueError("sandbox_task_token_private_key_missing")
    if "BEGIN PRIVATE KEY" in text:
        loaded = serialization.load_pem_private_key(text.encode("utf-8"), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("sandbox_task_token_private_key_invalid_type")
        return loaded
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("sandbox_task_token_private_key_invalid_base64") from exc
    if len(raw) != 32:
        raise ValueError("sandbox_task_token_private_key_invalid_length")
    return Ed25519PrivateKey.from_private_bytes(raw)


def decode_ed25519_public_key(encoded: str) -> Ed25519PublicKey:
    """Load an Ed25519 public key from PEM text or base64 32-byte raw bytes."""
    text = (encoded or "").strip()
    if not text:
        raise ValueError("sandbox_task_token_public_key_missing")
    if "BEGIN PUBLIC KEY" in text:
        loaded = serialization.load_pem_public_key(text.encode("utf-8"))
        if not isinstance(loaded, Ed25519PublicKey):
            raise ValueError("sandbox_task_token_public_key_invalid_type")
        return loaded
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("sandbox_task_token_public_key_invalid_base64") from exc
    if len(raw) != 32:
        raise ValueError("sandbox_task_token_public_key_invalid_length")
    return Ed25519PublicKey.from_public_bytes(raw)


def generate_task_token_keypair() -> tuple[str, str]:
    """Generate a base64-encoded Ed25519 (private, public) keypair for deployment."""
    private_key = Ed25519PrivateKey.generate()
    priv_raw = private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.b64encode(priv_raw).decode("ascii"), base64.b64encode(pub_raw).decode("ascii")


@dataclass(frozen=True, slots=True)
class SandboxDerivedKeys:
    """Trust-domain-separated keys for API, Gateway, Controller and Workers.

    Trust boundaries:
    - ``controller_service_auth`` / ``policy_signature``: API <-> Controller only.
    - ``service_auth``: API <-> Gateway control and accounting calls.
    - ``worker_token_auth``: Team Worker -> API ``/internal/sandbox/tokens/issue``.
    - ``task_token_private_key`` (Ed25519): held by API only for issuing short-lived
      capability tokens.
    - ``task_token_public_key`` (Ed25519): held by Gateway/Controller to verify
      capability tokens without being able to mint new ones.
    - ``task_token``: legacy symmetric fallback key (empty ``b""`` in pure asymmetric
      scoped-key deployments so HMAC algorithm downgrade is impossible).
    """

    task_token: bytes
    policy_signature: bytes
    service_auth: bytes
    controller_service_auth: bytes = None  # type: ignore[assignment]
    worker_token_auth: bytes = None  # type: ignore[assignment]
    task_token_private_key: Ed25519PrivateKey | None = None
    task_token_public_key: Ed25519PublicKey | None = None

    def __post_init__(self) -> None:
        if self.controller_service_auth is None:
            object.__setattr__(self, "controller_service_auth", self.service_auth)
        if self.worker_token_auth is None:
            object.__setattr__(self, "worker_token_auth", self.service_auth)

    @classmethod
    def from_root(cls, encoded_root: str) -> SandboxDerivedKeys:
        """Derive purpose-separated keys (including deterministic Ed25519) from one root."""
        root = decode_root_key(encoded_root)
        service_auth = _hkdf_expand(root, b"service-auth")
        ed_seed = _hkdf_expand(root, b"task-token-ed25519")
        private_key = Ed25519PrivateKey.from_private_bytes(ed_seed)
        return cls(
            task_token=_hkdf_expand(root, b"task-token"),
            policy_signature=_hkdf_expand(root, b"policy-signature"),
            service_auth=service_auth,
            controller_service_auth=service_auth,
            worker_token_auth=service_auth,
            task_token_private_key=private_key,
            task_token_public_key=private_key.public_key(),
        )

    @classmethod
    def from_env(
        cls,
        fallback_root: str = "",
        *,
        role: Literal["api", "gateway", "controller", "worker"] = "api",
    ) -> SandboxDerivedKeys:
        """Load trust-domain-scoped keys from env, falling back to legacy root when unset."""
        gw_env = (config_getenv("SANDBOX_GATEWAY_SERVICE_KEY") or "").strip()
        ctrl_env = (config_getenv("SANDBOX_CONTROLLER_SERVICE_KEY") or "").strip()
        policy_env = (config_getenv("SANDBOX_POLICY_SIGNING_KEY") or "").strip()
        worker_env = (config_getenv("SANDBOX_WORKER_TOKEN_AUTH_KEY") or "").strip()
        priv_env = (config_getenv("SANDBOX_TASK_TOKEN_PRIVATE_KEY") or "").strip()
        pub_env = (config_getenv("SANDBOX_TASK_TOKEN_PUBLIC_KEY") or "").strip()

        has_scoped = any((gw_env, ctrl_env, policy_env, worker_env, priv_env, pub_env))
        if not has_scoped:
            root_val = (fallback_root or config_getenv("SANDBOX_ROOT_SIGNING_KEY") or "").strip()
            base = cls.from_root(root_val)
            if role in {"gateway", "controller", "worker"}:
                # Never expose signing private key to non-API roles even in root-fallback mode.
                return cls(
                    task_token=base.task_token,
                    policy_signature=base.policy_signature if role != "worker" else b"",
                    service_auth=base.service_auth if role != "controller" else b"",
                    controller_service_auth=(
                        base.controller_service_auth if role == "controller" else b""
                    ),
                    worker_token_auth=base.worker_token_auth if role == "worker" else b"",
                    task_token_private_key=None,
                    task_token_public_key=base.task_token_public_key,
                )
            return base

        # Scoped-key deployment: isolate every trust domain strictly by role.
        root_val = (fallback_root or config_getenv("SANDBOX_ROOT_SIGNING_KEY") or "").strip()
        fallback = cls.from_root(root_val) if root_val else None

        service_auth = (
            _hkdf_expand(decode_root_key(gw_env), b"gateway-service-auth")
            if gw_env
            else (fallback.service_auth if fallback else b"")
        )
        controller_auth = (
            _hkdf_expand(decode_root_key(ctrl_env), b"controller-service-auth")
            if ctrl_env
            else (fallback.controller_service_auth if fallback else b"")
        )
        policy_sig = (
            _hkdf_expand(decode_root_key(policy_env), b"policy-signature")
            if policy_env
            else (
                _hkdf_expand(decode_root_key(ctrl_env), b"policy-signature")
                if ctrl_env
                else (fallback.policy_signature if fallback else b"")
            )
        )
        worker_auth = (
            _hkdf_expand(decode_root_key(worker_env), b"worker-token-auth")
            if worker_env
            else service_auth
        )

        private_key: Ed25519PrivateKey | None = None
        public_key: Ed25519PublicKey | None = None
        if role == "api":
            if priv_env:
                private_key = decode_ed25519_private_key(priv_env)
                public_key = private_key.public_key()
            elif fallback is not None:
                private_key = fallback.task_token_private_key
                public_key = fallback.task_token_public_key
        if pub_env and public_key is None:
            public_key = decode_ed25519_public_key(pub_env)
        elif public_key is None and fallback is not None and not priv_env:
            public_key = fallback.task_token_public_key

        # Pure asymmetric mode: disallow symmetric HMAC task_token fallback when Ed25519 keys are explicitly configured.
        symmetric_task_key = (
            b""
            if (priv_env or pub_env)
            else (fallback.task_token if fallback is not None else b"")
        )

        if role == "gateway":
            if not service_auth:
                raise ValueError("sandbox_gateway_service_key_missing")
            if public_key is None and not symmetric_task_key:
                raise ValueError("sandbox_task_token_public_key_missing")
            return cls(
                task_token=symmetric_task_key,
                policy_signature=b"",
                service_auth=service_auth,
                controller_service_auth=b"",
                worker_token_auth=b"",
                task_token_private_key=None,
                task_token_public_key=public_key,
            )
        if role == "controller":
            if not controller_auth:
                raise ValueError("sandbox_controller_service_key_missing")
            return cls(
                task_token=symmetric_task_key,
                policy_signature=policy_sig,
                service_auth=b"",
                controller_service_auth=controller_auth,
                worker_token_auth=b"",
                task_token_private_key=None,
                task_token_public_key=public_key,
            )
        if role == "worker":
            if not worker_auth:
                raise ValueError("sandbox_worker_token_auth_key_missing")
            return cls(
                task_token=b"",
                policy_signature=b"",
                service_auth=b"",
                controller_service_auth=b"",
                worker_token_auth=worker_auth,
                task_token_private_key=None,
                task_token_public_key=public_key,
            )
        # role == "api"
        if private_key is None and not symmetric_task_key:
            raise ValueError("sandbox_task_token_private_key_missing")
        return cls(
            task_token=symmetric_task_key,
            policy_signature=policy_sig,
            service_auth=service_auth,
            controller_service_auth=controller_auth or service_auth,
            worker_token_auth=worker_auth,
            task_token_private_key=private_key,
            task_token_public_key=public_key,
        )


def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sign_payload(payload: dict[str, Any], key: bytes) -> str:
    """Return a URL-safe HMAC signature for canonical JSON."""
    if not key:
        raise ValueError("sandbox_signing_key_missing")
    return base64.urlsafe_b64encode(hmac.new(key, _canonical(payload), hashlib.sha256).digest()).decode().rstrip("=")


def verify_payload(payload: dict[str, Any], signature: str, key: bytes) -> bool:
    """Verify a canonical JSON signature without timing leakage."""
    if not key:
        return False
    return hmac.compare_digest(sign_payload(payload, key), signature)


def validate_timestamp(timestamp: float, *, max_skew_seconds: int = 30) -> None:
    """Reject stale or future RPC timestamps."""
    if abs(time.time() - float(timestamp)) > max_skew_seconds:
        raise ValueError("sandbox_request_timestamp_out_of_range")


def encode_task_token(
    claims: TaskTokenClaimsV1,
    key: bytes | Ed25519PrivateKey | SandboxDerivedKeys,
) -> str:
    """Encode signed, URL-safe task capability claims (Ed25519 preferred; HMAC fallback)."""
    payload = claims.model_dump(mode="json")
    canonical = _canonical(payload)
    body = base64.urlsafe_b64encode(canonical).decode().rstrip("=")
    if isinstance(key, SandboxDerivedKeys):
        if key.task_token_private_key is not None:
            sig = base64.urlsafe_b64encode(
                key.task_token_private_key.sign(canonical)
            ).decode().rstrip("=")
            return f"{_ED25519_PREFIX}{body}.{sig}"
        if key.task_token:
            return f"{body}.{sign_payload(payload, key.task_token)}"
        raise ValueError("sandbox_task_token_private_key_missing")
    if isinstance(key, Ed25519PrivateKey):
        sig = base64.urlsafe_b64encode(key.sign(canonical)).decode().rstrip("=")
        return f"{_ED25519_PREFIX}{body}.{sig}"
    return f"{body}.{sign_payload(payload, key)}"


def decode_task_token(
    token: str,
    key: bytes | Ed25519PublicKey | Ed25519PrivateKey | SandboxDerivedKeys,
    *,
    expected_audience: str | None = TASK_TOKEN_AUDIENCE_GATEWAY,
    now: float | None = None,
) -> TaskTokenClaimsV1:
    """Verify and decode one task capability token (Ed25519 or symmetric HMAC)."""
    asymmetric = token.startswith(_ED25519_PREFIX)
    try:
        remainder = token[len(_ED25519_PREFIX) :] if asymmetric else token
        body, signature = remainder.split(".", 1)
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        payload = json.loads(raw)
    except (ValueError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("sandbox_task_token_malformed") from exc
    if not isinstance(payload, dict):
        raise ValueError("sandbox_task_token_invalid_signature")

    if asymmetric:
        pub: Ed25519PublicKey | None
        if isinstance(key, Ed25519PublicKey):
            pub = key
        elif isinstance(key, Ed25519PrivateKey):
            pub = key.public_key()
        elif isinstance(key, SandboxDerivedKeys):
            pub = key.task_token_public_key
        else:
            pub = None
        if pub is None:
            raise ValueError("sandbox_task_token_invalid_signature")
        try:
            sig_bytes = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
            pub.verify(sig_bytes, _canonical(payload))
        except (ValueError, InvalidSignature) as exc:
            raise ValueError("sandbox_task_token_invalid_signature") from exc
    else:
        hmac_key = key.task_token if isinstance(key, SandboxDerivedKeys) else (
            key if isinstance(key, bytes) else b""
        )
        if not hmac_key or not verify_payload(payload, signature, hmac_key):
            raise ValueError("sandbox_task_token_invalid_signature")

    claims = TaskTokenClaimsV1.model_validate(payload)
    if expected_audience is not None and claims.aud != expected_audience:
        raise ValueError("sandbox_task_token_audience_mismatch")
    current = time.time() if now is None else now
    if claims.expires_at <= current:
        raise ValueError("sandbox_task_token_expired")
    return claims


class NonceReplayCache:
    """In-memory TTL replay protection scoped by task-token jti."""

    def __init__(self) -> None:
        """Create an empty in-memory replay cache."""
        self._seen: dict[tuple[str, str], float] = {}
        self._expirations: list[tuple[float, tuple[str, str]]] = []
        self._lock = threading.Lock()

    def consume(self, jti: str, nonce: str, *, expires_at: float, now: float | None = None) -> None:
        """Consume a nonce once and retain it until the token expires."""
        if len(nonce) < 16 or len(nonce) > 256:
            raise ValueError("sandbox_nonce_invalid")
        current = time.time() if now is None else now
        with self._lock:
            while self._expirations and self._expirations[0][0] <= current:
                expiry, expired_key = heapq.heappop(self._expirations)
                if self._seen.get(expired_key) == expiry:
                    self._seen.pop(expired_key, None)
            key = (jti, nonce)
            if key in self._seen:
                raise ValueError("sandbox_nonce_replayed")
            self._seen[key] = expires_at
            heapq.heappush(self._expirations, (expires_at, key))
