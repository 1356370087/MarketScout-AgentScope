"""Token-authenticated HTTP/CONNECT proxy with DNS/IP pinning."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import time
from contextlib import suppress
from urllib.parse import urlsplit

from market_scout.configuration import Configuration
from market_scout.sandbox.approvals import SecurityApproval
from market_scout.sandbox.crypto import decode_task_token, validate_timestamp
from market_scout.sandbox.gateway import GatewayRuntime
from market_scout.sandbox.internal_api import (
    ApprovalConsumeRequest,
    ApprovalCreateRequest,
    EgressTargetCheckRequest,
)
from market_scout.sandbox.schema import (
    resolve_profile,
)
from market_scout.security.network import _is_forbidden_ip


def _public_address(address: str) -> bool:
    return not _is_forbidden_ip(address)


class GatewayEgressProxy:
    """Enforce a task's frozen network Profile for arbitrary TCP clients."""

    def __init__(
        self,
        runtime: GatewayRuntime,
        *,
        max_duration_seconds: float = 120.0,
        idle_timeout_seconds: float = 30.0,
        max_http_request_bytes: int = 8 * 1024 * 1024,
        max_http_response_bytes: int = 16 * 1024 * 1024,
        max_connect_bytes: int = 32 * 1024 * 1024,
        max_concurrent_per_task: int = 16,
    ) -> None:
        """Bind proxy authorization to the Gateway run/token registry."""
        self.runtime = runtime
        self.max_duration_seconds = max_duration_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.max_http_request_bytes = max_http_request_bytes
        self.max_http_response_bytes = max_http_response_bytes
        self.max_connect_bytes = max_connect_bytes
        self.max_concurrent_per_task = max_concurrent_per_task
        self._active_per_task: dict[tuple[str, str], int] = {}

    @staticmethod
    def _normalize_host(host: str) -> str:
        """Canonicalize IP literals and DNS IDNs before every policy lookup."""
        candidate = host.strip().rstrip(".")
        if not candidate or any(ord(character) < 33 for character in candidate):
            raise ValueError("sandbox_proxy_invalid_host")
        if candidate.startswith("[") and candidate.endswith("]"):
            candidate = candidate[1:-1]
        try:
            return ipaddress.ip_address(candidate).compressed.lower()
        except ValueError:
            pass
        try:
            normalized = candidate.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("sandbox_proxy_invalid_host") from exc
        if len(normalized) > 253 or any(
            not label or len(label) > 63 for label in normalized.split(".")
        ):
            raise ValueError("sandbox_proxy_invalid_host")
        return normalized

    async def _resolve(self, host: str, port: int, allow_private: bool) -> str:
        infos = await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: socket.getaddrinfo(host, port, type=socket.SOCK_STREAM),
        )
        addresses = sorted({str(item[4][0]) for item in infos})
        if not addresses or (not allow_private and any(not _public_address(ip) for ip in addresses)):
            raise ValueError("sandbox_private_destination_denied")
        return addresses[0]

    async def _authorize(
        self,
        *,
        task_token: str,
        timestamp: float,
        nonce: str,
        host: str,
        port: int,
        method: str,
        operation_id: str,
    ) -> tuple[bool, str | None, bool]:
        validate_timestamp(timestamp)
        claims = decode_task_token(task_token, self.runtime.keys)
        self.runtime.nonces.consume(claims.jti, nonce, expires_at=claims.expires_at)
        context = self.runtime.runs.get(claims.run_id)
        if context is None or context.fence_token != claims.fence_token:
            raise ValueError("stale_fence")
        _bundle, _profile_id, profile = resolve_profile(
            Configuration.from_runnable_config(context.config)
        )
        # An opaque CONNECT tunnel cannot enforce the HTTP verbs inside TLS.
        # Administrators must explicitly allow CONNECT to grant that capability.
        if method not in profile.network.allow_http_methods:
            return False, None, profile.network.allow_private_destinations
        async def check():
            return await self.runtime._egress_precheck(run_id=claims.run_id,
                task_id=claims.task_id, fence_token=claims.fence_token, stage="researching",
                host=host, port=port, tool_name="proxy", capability="proxy.connect",
                operation_id=operation_id, profile=profile)
        precheck = await check()
        private = profile.network.allow_private_destinations
        if precheck.decision != "ask":
            return precheck.decision == "allow", None, private
        if profile.approval_policy == "never":
            return False, None, private
        target = {"domain": host, "port": port}
        req = self.runtime.internal.signed(EgressTargetCheckRequest, run_id=claims.run_id,
            fence_token=claims.fence_token, capability="proxy.connect", target=target)
        state = await self.runtime.internal.post("/internal/sandbox/egress/target/check", req)
        if state.get("decision") == "block_run":
            return False, None, private
        candidates = [item for item in state.get("approvals", [])
            if item.get("task_id") == claims.task_id
            and item.get("status") in {"pending", "resolved"}
            and (item.get("status") == "pending" or item.get("decision") == "allow_once")
            and (not state.get("decision") or item.get("requested_at", 0) > state.get("updated_at", 0))]
        approval = SecurityApproval.model_validate(candidates[0]) if candidates else None
        if approval is None:
            create = self.runtime.internal.signed(ApprovalCreateRequest,
                run_id=claims.run_id, task_id=claims.task_id, fence_token=claims.fence_token,
                kind="network", capability="proxy.connect", target=target,
                operation_id=f"{operation_id}:{nonce}", stage="researching",
                expires_at=min(claims.expires_at, time.time() + profile.resources.approval_timeout_seconds))
            approval = SecurityApproval.model_validate(await self.runtime.internal.post(
                "/internal/sandbox/approvals/request", create))
        if approval.decision == "allow_once" and approval.status == "resolved":
            consume = self.runtime.internal.signed(ApprovalConsumeRequest, run_id=claims.run_id,
                fence_token=claims.fence_token, approval_id=approval.approval_id,
                operation_id=approval.operation_id)
            await self.runtime.internal.post("/internal/sandbox/approvals/consume", consume)
            fresh = await self.runtime.internal.post("/internal/sandbox/egress/target/check", req)
            latest = await check()
            allowed = latest.decision != "deny" and fresh.get("version", 0) == state.get("version", 0)
            return allowed, approval.approval_id, private
        return False, approval.approval_id, private

    async def _connection_still_allowed(self, claims, host: str, port: int,
                                        operation_id: str, approval_id: str | None) -> bool:
        """Recheck authority after DNS, without consuming a second connection grant."""
        context = self.runtime.runs.get(claims.run_id)
        if context is None or context.fence_token != claims.fence_token:
            return False
        _, _, profile = resolve_profile(Configuration.from_runnable_config(context.config))
        latest = await self.runtime._egress_precheck(run_id=claims.run_id, task_id=claims.task_id,
            fence_token=claims.fence_token, stage="researching", host=host, port=port,
            tool_name="proxy", capability="proxy.connect", operation_id=operation_id, profile=profile)
        if latest.decision != "ask":
            return latest.decision == "allow"
        if not approval_id:
            return False
        request = self.runtime.internal.signed(EgressTargetCheckRequest, run_id=claims.run_id,
            fence_token=claims.fence_token, capability="proxy.connect", target={"domain": host, "port": port})
        state = await self.runtime.internal.post("/internal/sandbox/egress/target/check", request)
        return state.get("decision") != "block_run" and any(
            item.get("approval_id") == approval_id and item.get("decision") == "allow_once"
            and item.get("status") == "consumed"
            and (state.get("decision") != "revoke" or item.get("requested_at", 0) > state.get("updated_at", 0))
            for item in state.get("approvals", []))

    @staticmethod
    async def _reply(
        writer: asyncio.StreamWriter,
        status: int,
        message: str,
        *,
        approval_id: str | None = None,
    ) -> None:
        body = json.dumps(
            {"error": message, "approval_id": approval_id}, separators=(",", ":")
        ).encode()
        reason = {
            200: "OK",
            400: "Bad Request",
            403: "Forbidden",
            407: "Proxy Authentication Required",
            429: "Too Many Requests",
            500: "Internal Server Error",
        }.get(status, "Error")
        headers = [
            f"HTTP/1.1 {status} {reason}",
            "Content-Type: application/json",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        if approval_id and all(
            character.isalnum() or character == "-" for character in approval_id
        ):
            headers.append(f"X-Sandbox-Approval-Id: {approval_id}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        await writer.drain()

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Process one bounded HTTP or CONNECT proxy connection."""
        upstream_writer = None
        response_started = False
        slot_key: tuple[str, str] | None = None
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
            if len(raw) > 65_536:
                raise ValueError("sandbox_proxy_headers_too_large")
            lines = raw.decode("iso-8859-1").split("\r\n")
            if any(ord(character) < 32 or ord(character) == 127 for character in lines[0]):
                raise ValueError("sandbox_proxy_invalid_request_line")
            method, target, version = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if not line:
                    continue
                if ":" not in line:
                    raise ValueError("sandbox_proxy_invalid_header")
                key, value = line.split(":", 1)
                # Bare line breaks must not become a second upstream request.
                if not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", key) or any(
                    (ord(character) < 32 and character != "\t") or ord(character) == 127
                    for character in value
                ):
                    raise ValueError("sandbox_proxy_invalid_header")
                key = key.lower()
                if key in {"content-length", "transfer-encoding"} and key in headers:
                    raise ValueError("sandbox_proxy_ambiguous_body")
                headers[key] = value.strip()
            if "transfer-encoding" in headers:
                raise ValueError("sandbox_proxy_chunked_body_denied")
            content_length = int(headers.get("content-length", "0"))
            if content_length < 0 or content_length > self.max_http_request_bytes:
                raise ValueError("sandbox_proxy_invalid_body_length")
            authorization = headers.get("proxy-authorization", "")
            if not authorization.startswith("Bearer "):
                await self._reply(writer, 407, "Proxy Authentication Required")
                return
            timestamp = float(headers.get("x-sandbox-timestamp", "0"))
            nonce = headers.get("x-sandbox-nonce", "")
            if method.upper() == "CONNECT":
                parsed_connect = urlsplit(f"//{target}")
                if not parsed_connect.hostname or parsed_connect.port is None:
                    raise ValueError("sandbox_proxy_invalid_target")
                host = parsed_connect.hostname
                port = parsed_connect.port
                path = ""
            else:
                parsed = urlsplit(target)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                    raise ValueError("sandbox_proxy_invalid_target")
                host = parsed.hostname
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                path = parsed.path or "/"
                if parsed.query:
                    path += "?" + parsed.query
            host = self._normalize_host(host)
            unverified_claims = decode_task_token(
                authorization[7:], self.runtime.keys, expected_audience="sandbox-gateway"
            )
            candidate_slot = (unverified_claims.run_id, unverified_claims.task_id)
            if self._active_per_task.get(candidate_slot, 0) >= self.max_concurrent_per_task:
                await self._reply(writer, 429, "sandbox_proxy_concurrency_limit")
                return
            self._active_per_task[candidate_slot] = (
                self._active_per_task.get(candidate_slot, 0) + 1
            )
            slot_key = candidate_slot
            operation_id = (
                f"proxy:{unverified_claims.task_id}:{host.lower()}:{port}"
            )
            allowed, approval_id, allow_private = await self._authorize(
                task_token=authorization[7:],
                timestamp=timestamp,
                nonce=nonce,
                host=host,
                port=port,
                method=method.upper(),
                operation_id=operation_id,
            )
            if not allowed:
                await self._reply(writer, 403, "sandbox_egress_denied", approval_id=approval_id)
                return
            address = await self._resolve(host, port, allow_private)
            if not await self._connection_still_allowed(unverified_claims, host, port, operation_id, approval_id):
                await self._reply(writer, 403, "sandbox_egress_changed", approval_id=approval_id)
                return
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(address, port), timeout=10
            )
            if method.upper() == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                response_started = True
            else:
                filtered = [
                    f"{method} {path} {version}",
                    *[
                        f"{key}: {str(content_length) if key == 'content-length' else value}"
                        for key, value in headers.items()
                        if key not in {"proxy-authorization", "x-sandbox-timestamp", "x-sandbox-nonce",
                                       "connection", "proxy-connection", "host", "upgrade"}
                    ],
                    f"Host: {'[' + host + ']' if ':' in host else host}:{port}",
                    "Connection: close",
                    "",
                    "",
                ]
                upstream_writer.write("\r\n".join(filtered).encode("iso-8859-1"))
                await upstream_writer.drain()

            transferred = [0]

            async def copy(source, destination, *, max_bytes: int, mark_started: bool = False):
                nonlocal response_started
                try:
                    while True:
                        data = await asyncio.wait_for(
                            source.read(64 * 1024),
                            timeout=self.idle_timeout_seconds,
                        )
                        if not data:
                            break
                        transferred[0] += len(data)
                        if transferred[0] > max_bytes:
                            raise ValueError("sandbox_proxy_byte_limit_exceeded")
                        if mark_started:
                            response_started = True
                        destination.write(data)
                        await destination.drain()
                finally:
                    with suppress(Exception):
                        destination.close()

            if method.upper() == "CONNECT":
                async with asyncio.timeout(self.max_duration_seconds):
                    await asyncio.gather(
                        copy(reader, upstream_writer, max_bytes=self.max_connect_bytes),
                        copy(upstream_reader, writer, max_bytes=self.max_connect_bytes),
                    )
            else:
                # Forward exactly one framed request. Bytes after its body may
                # be a pipelined request with a different method or destination.
                async with asyncio.timeout(self.max_duration_seconds):
                    while content_length:
                        data = await asyncio.wait_for(
                            reader.readexactly(min(content_length, 64 * 1024)),
                            timeout=self.idle_timeout_seconds,
                        )
                        upstream_writer.write(data)
                        await upstream_writer.drain()
                        content_length -= len(data)
                    await copy(
                        upstream_reader,
                        writer,
                        max_bytes=self.max_http_response_bytes,
                        mark_started=True,
                    )
        except Exception as exc:  # noqa: BLE001 - proxy must return a bounded denial
            if not response_started:
                with suppress(Exception):
                    await self._reply(writer, 403, str(exc)[:200])
        finally:
            if slot_key is not None:
                remaining = self._active_per_task.get(slot_key, 1) - 1
                if remaining <= 0:
                    self._active_per_task.pop(slot_key, None)
                else:
                    self._active_per_task[slot_key] = remaining
            if upstream_writer is not None:
                upstream_writer.close()
                with suppress(Exception):
                    await upstream_writer.wait_closed()
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
