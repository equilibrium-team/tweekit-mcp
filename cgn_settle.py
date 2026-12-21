"""Non-blocking CGN Sovereign Fabric (cgn-testnet-1) settlement hook for TweekIT MCP.

Strictly opt-in (disabled unless ``TWEEKIT_CGN_SETTLE=true``) and completely
non-blocking: conversion responses are never delayed or failed if the CGN RPC
is unreachable, misconfigured, or returns an error.

Supports two settlement modes:
- ``transfer`` (default): signs a canonical ``CGN/tx/v1`` Ed25519 ``transfer``
  transaction moving micro-``ucgn`` (or a PoPW resource denom) from the funded
  MCP payer key to the configured Tier-1 TweekIT provider address.
- ``settle_compute``: signs a canonical ``CGN/tx/v1`` Ed25519 ``settle_compute``
  transaction debiting a PoPW resource denom (e.g. ``uvpu``) with phi
  burn-refill into reserve ``R_k``.

Supports the Two-Tier Localhost vs. External Enablement economics model:
- Localhost / on-prem Miner Renderery (``external_enablement=False``): uses
  ``TWEEKIT_CGN_LOCAL_AMOUNT`` (default ``1`` micro-unit — nominal on-chain
  work receipt at near-zero fee).
- External Enablement (``TWEEKIT_CGN_EXTERNAL_ENABLEMENT=true``) or Cloud
  Tier-1 Prod shadow-settlement: uses ``TWEEKIT_CGN_EXTERNAL_AMOUNT`` (default
  ``100`` micro-units — substantially higher external payout rate).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import struct
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import httpx

logger = logging.getLogger("tweekit-mcp.cgn-settle")

TX_DOMAIN_TAG = b"CGN/tx/v1"
DEFAULT_RPC_URL = "https://rpc.testnet.cpucoin.io"
DEFAULT_CHAIN_ID = "cgn-testnet-1"
DEFAULT_BECH32_HRP = "cgn"
DEFAULT_RESOURCE_DENOM = "uvpu"
DEFAULT_PHI_FIXED = 100_000  # 10% in 1e6 fixed-point scale
DEFAULT_LOCAL_AMOUNT = 1
DEFAULT_EXTERNAL_AMOUNT = 100
DEFAULT_TIMEOUT_SECONDS = 8.0
# cgn-chain's commit-mode broadcast waits up to 20 s for the block (rpc_server.go BroadcastTxCommit ctx).
# The broadcast request must outlast that wait, or a transfer that commits is reported as failed.
BROADCAST_COMMIT_WAIT_SECONDS = 20.0
BROADCAST_TIMEOUT_SECONDS = BROADCAST_COMMIT_WAIT_SECONDS + 10.0
# Transport errors raised before the request reaches the node: the transaction was not sent.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                    httpx.UnsupportedProtocol, httpx.LocalProtocolError)
MAX_PENDING_TASKS = 256

_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)


def _is_truthy(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _bech32_polymod(values: List[int]) -> int:
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            if (b >> i) & 1:
                chk ^= _BECH32_GEN[i]
    return chk


def _bech32_hrp_expand(hrp: str) -> List[int]:
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _bech32_create_checksum(hrp: str, data: List[int]) -> List[int]:
    values = _bech32_hrp_expand(hrp) + data
    polymod = _bech32_polymod(values + [0, 0, 0, 0, 0, 0]) ^ 1
    return [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]


def _convertbits(data: bytes, frombits: int, tobits: int, pad: bool = True) -> List[int]:
    acc = 0
    bits = 0
    ret: List[int] = []
    maxv = (1 << tobits) - 1
    for value in data:
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad and bits:
        ret.append((acc << (tobits - bits)) & maxv)
    return ret


def bech32_encode(hrp: str, data_bytes: bytes) -> str:
    """Encode raw bytes into a standard Bech32 string (e.g. ``cgn1...``)."""
    five_bit = _convertbits(data_bytes, 8, 5, pad=True)
    combined = five_bit + _bech32_create_checksum(hrp, five_bit)
    return hrp + "1" + "".join(_BECH32_CHARSET[d] for d in combined)


def derive_cgn_address(pubkey_bytes: bytes, hrp: str = DEFAULT_BECH32_HRP) -> str:
    """Derive a CGN Bech32 address from a 32-byte Ed25519 public key.

    Matches CometBFT ``ed25519.PubKey(pub).Address()`` (first 20 bytes of
    SHA-256 of the raw 32-byte Ed25519 public key) encoded with ``hrp="cgn"``.
    """
    if len(pubkey_bytes) != 32:
        raise ValueError(f"Expected 32-byte Ed25519 public key, got {len(pubkey_bytes)}")
    addr_bytes = hashlib.sha256(pubkey_bytes).digest()[:20]
    return bech32_encode(hrp, addr_bytes)


def _lp_field(data: bytes) -> bytes:
    """Length-prefixed canonical field: ``uint32_BE(len(data)) || data``."""
    return struct.pack(">I", len(data)) + data


def build_signing_bytes(
    *,
    chain_id: str,
    tx_type: str,
    nonce: int,
    timestamp: int,
    pubkey_bytes: bytes,
    payload_bytes: bytes,
) -> bytes:
    """Build canonical ``CGN/tx/v1`` signing bytes matching ``cgn-chain/app/tx.go``."""
    payload_hash = hashlib.sha256(payload_bytes).digest()
    return b"".join(
        [
            TX_DOMAIN_TAG,
            _lp_field(chain_id.encode("utf-8")),
            _lp_field(tx_type.encode("utf-8")),
            struct.pack(">Q", nonce),
            struct.pack(">Q", timestamp),
            _lp_field(pubkey_bytes),
            _lp_field(payload_hash),
        ]
    )


def load_ed25519_private_key(
    *,
    privkey_hex: Optional[str] = None,
    key_file: Optional[str] = None,
) -> tuple[Any, bytes, str]:
    """Load an Ed25519 private key from hex or a CGN key JSON file.

    Lazily imports ``cryptography`` so ``server.py`` starts cleanly even on
    platforms where ``cryptography`` is absent when settlement is disabled.
    Returns ``(private_key, pubkey_32_bytes, cgn_bech32_address)``.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    raw_hex = (privkey_hex or "").strip()
    file_address: Optional[str] = None

    if not raw_hex and key_file:
        p = Path(key_file).expanduser()
        data = json.loads(p.read_text(encoding="utf-8"))
        raw_hex = (
            data.get("private_key_hex")
            or data.get("privkey_hex")
            or data.get("seed_hex")
            or ""
        ).strip()
        file_address = data.get("address")

    if not raw_hex:
        raise ValueError("No CGN private key provided (set TWEEKIT_CGN_PRIVKEY_HEX or TWEEKIT_CGN_KEY_FILE)")

    key_bytes = bytes.fromhex(raw_hex)
    if len(key_bytes) == 64:
        # Go ed25519.PrivateKey is 64 bytes: 32-byte seed || 32-byte pubkey
        seed_bytes = key_bytes[:32]
    elif len(key_bytes) == 32:
        seed_bytes = key_bytes
    else:
        raise ValueError(f"Invalid Ed25519 private key length: {len(key_bytes)} bytes (expected 32 or 64)")

    priv = Ed25519PrivateKey.from_private_bytes(seed_bytes)
    pub_bytes = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    derived_addr = derive_cgn_address(pub_bytes)
    if file_address and file_address != derived_addr:
        logger.warning(
            "CGN key file address %s differs from derived address %s; using derived address",
            file_address,
            derived_addr,
        )
    return priv, pub_bytes, derived_addr


def sign_cgn_tx(
    *,
    priv_key: Any,
    pubkey_bytes: bytes,
    chain_id: str,
    tx_type: str,
    nonce: int,
    payload: Dict[str, Any],
    timestamp: Optional[int] = None,
) -> Dict[str, Any]:
    """Construct and sign a canonical ``CGN/tx/v1`` JSON envelope."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    # Compact canonical JSON bytes so the exact payload bytes hashed match what is transmitted.
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signing_bytes = build_signing_bytes(
        chain_id=chain_id,
        tx_type=tx_type,
        nonce=nonce,
        timestamp=ts,
        pubkey_bytes=pubkey_bytes,
        payload_bytes=payload_bytes,
    )
    signature = priv_key.sign(signing_bytes)
    return {
        "chain_id": chain_id,
        "tx_type": tx_type,
        "nonce": nonce,
        "timestamp": ts,
        "pubkey_hex": pubkey_bytes.hex(),
        "payload": json.loads(payload_bytes.decode("utf-8")),
        "signature_hex": signature.hex(),
    }


@dataclass(frozen=True)
class CGNSettleConfig:
    enabled: bool
    rpc_url: str
    chain_id: str
    mode: str  # "transfer" or "settle_compute"
    privkey_hex: Optional[str]
    key_file: Optional[str]
    provider_address: str
    resource_denom: str
    phi_fixed: int
    external_enablement: bool
    local_amount: int
    external_amount: int
    policy_series: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @classmethod
    def from_env(cls) -> "CGNSettleConfig":
        enabled = _is_truthy(os.environ.get("TWEEKIT_CGN_SETTLE"), default=False)
        rpc_url = (os.environ.get("TWEEKIT_CGN_RPC_URL") or DEFAULT_RPC_URL).strip().rstrip("/")
        chain_id = (os.environ.get("TWEEKIT_CGN_CHAIN_ID") or DEFAULT_CHAIN_ID).strip()
        mode = (os.environ.get("TWEEKIT_CGN_MODE") or "transfer").strip().lower()
        if mode not in {"transfer", "settle_compute"}:
            mode = "transfer"
        privkey_hex = (os.environ.get("TWEEKIT_CGN_PRIVKEY_HEX") or "").strip() or None
        key_file = (os.environ.get("TWEEKIT_CGN_KEY_FILE") or "").strip() or None
        provider_address = (os.environ.get("TWEEKIT_CGN_PROVIDER_ADDR") or "").strip()
        resource_denom = (os.environ.get("TWEEKIT_CGN_RESOURCE_DENOM") or DEFAULT_RESOURCE_DENOM).strip()
        external_enablement = _is_truthy(os.environ.get("TWEEKIT_CGN_EXTERNAL_ENABLEMENT"), default=False)

        def _parse_int(name: str, default: int) -> int:
            raw = os.environ.get(name)
            if raw is None or not raw.strip():
                return default
            try:
                return max(0, int(raw.strip()))
            except ValueError:
                return default

        phi_fixed = _parse_int("TWEEKIT_CGN_PHI_FIXED", DEFAULT_PHI_FIXED)
        local_amount = _parse_int("TWEEKIT_CGN_LOCAL_AMOUNT", DEFAULT_LOCAL_AMOUNT)
        external_amount = _parse_int("TWEEKIT_CGN_EXTERNAL_AMOUNT", DEFAULT_EXTERNAL_AMOUNT)
        policy_series = (os.environ.get("TWEEKIT_CGN_POLICY_SERIES") or "").strip()

        timeout_raw = os.environ.get("TWEEKIT_CGN_TIMEOUT_SECONDS")
        try:
            timeout_seconds = float(timeout_raw) if timeout_raw else DEFAULT_TIMEOUT_SECONDS
        except ValueError:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS

        return cls(
            enabled=enabled,
            rpc_url=rpc_url,
            chain_id=chain_id,
            mode=mode,
            privkey_hex=privkey_hex,
            key_file=key_file,
            provider_address=provider_address,
            resource_denom=resource_denom,
            phi_fixed=phi_fixed,
            external_enablement=external_enablement,
            local_amount=local_amount,
            external_amount=external_amount,
            policy_series=policy_series,
            timeout_seconds=timeout_seconds,
        )

    def resolve_tier_and_amount(self, *, is_local_miner: bool) -> tuple[str, int, str]:
        """Return ``(tier_name, amount, policy_series)`` for a conversion."""
        if is_local_miner and not self.external_enablement:
            tier = "localhost"
            amount = self.local_amount
            series = self.policy_series or "tweekit-local-v1"
        elif is_local_miner and self.external_enablement:
            tier = "external-enabled"
            amount = self.external_amount
            series = self.policy_series or "tweekit-external-v1"
        else:
            tier = "prod-tier1-shadow"
            amount = self.external_amount
            series = self.policy_series or "tweekit-tier1-shadow-v1"
        return tier, amount, series


@dataclass
class SettlementReceipt:
    ok: bool
    # True: committed. False: not sent or rejected. None: sent but no answer, so the outcome is unknown.
    executed: Optional[bool]
    mode: str
    tier: str
    chain_id: str
    rpc_url: str
    payer: Optional[str] = None
    provider: Optional[str] = None
    denom: Optional[str] = None
    amount: int = 0
    tx_hash: Optional[str] = None
    block_height: Optional[int] = None
    settlement_id: Optional[str] = None
    inext: Optional[str] = None
    outfmt: Optional[str] = None
    output_bytes: int = 0
    error: Optional[str] = None
    timestamp: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class CGNSettlementClient:
    """Async non-blocking settlement client with per-payer monotonic nonce locking."""

    def __init__(self, config: Optional[CGNSettleConfig] = None) -> None:
        self._config = config
        self._nonce_locks: Dict[str, asyncio.Lock] = {}
        self._nonces: Dict[str, int] = {}
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._recent: Deque[SettlementReceipt] = deque(maxlen=100)

    def _get_config(self) -> CGNSettleConfig:
        return self._config if self._config is not None else CGNSettleConfig.from_env()

    def _get_lock(self, payer: str) -> asyncio.Lock:
        lock = self._nonce_locks.get(payer)
        if lock is None:
            lock = asyncio.Lock()
            self._nonce_locks[payer] = lock
        return lock

    def get_recent_settlements(self) -> List[Dict[str, Any]]:
        return [r.to_dict() for r in self._recent]

    async def _fetch_next_nonce(self, client: httpx.AsyncClient, rpc_url: str, address: str) -> int:
        resp = await client.get(f"{rpc_url}/balances", params={"address": address})
        resp.raise_for_status()
        body = resp.json()
        # /balances reports `account_nonce` as the last committed nonce (0 for fresh accounts);
        # CGN monotonic nonces start at 1, so the next valid nonce is account_nonce + 1.
        return int(body.get("account_nonce", 0)) + 1

    async def settle_conversion(
        self,
        *,
        inext: str,
        outfmt: str,
        output_bytes: int = 0,
        is_local_miner: bool = False,
        config_override: Optional[CGNSettleConfig] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> SettlementReceipt:
        """Sign and broadcast a single conversion settlement to CGN.

        Never raises; returns an honest ``SettlementReceipt`` with
        ``ok=False, executed=False, error=...`` on any failure.
        """
        cfg = config_override or self._get_config()
        tier, amount, policy_series = cfg.resolve_tier_and_amount(is_local_miner=is_local_miner)
        now = int(time.time())

        if not cfg.enabled:
            return SettlementReceipt(
                ok=False,
                executed=False,
                mode=cfg.mode,
                tier=tier,
                chain_id=cfg.chain_id,
                rpc_url=cfg.rpc_url,
                amount=amount,
                inext=inext,
                outfmt=outfmt,
                output_bytes=output_bytes,
                error="TWEEKIT_CGN_SETTLE is disabled",
                timestamp=now,
            )

        if amount <= 0:
            return SettlementReceipt(
                ok=True,
                executed=False,
                mode=cfg.mode,
                tier=tier,
                chain_id=cfg.chain_id,
                rpc_url=cfg.rpc_url,
                amount=0,
                inext=inext,
                outfmt=outfmt,
                output_bytes=output_bytes,
                error="Zero-fee tier configured; skipped on-chain broadcast",
                timestamp=now,
            )

        if not cfg.provider_address:
            receipt = SettlementReceipt(
                ok=False,
                executed=False,
                mode=cfg.mode,
                tier=tier,
                chain_id=cfg.chain_id,
                rpc_url=cfg.rpc_url,
                amount=amount,
                inext=inext,
                outfmt=outfmt,
                output_bytes=output_bytes,
                error="TWEEKIT_CGN_PROVIDER_ADDR is not configured",
                timestamp=now,
            )
            self._recent.append(receipt)
            return receipt

        try:
            priv_key, pub_bytes, payer_addr = load_ed25519_private_key(
                privkey_hex=cfg.privkey_hex,
                key_file=cfg.key_file,
            )
        except Exception as exc:
            receipt = SettlementReceipt(
                ok=False,
                executed=False,
                mode=cfg.mode,
                tier=tier,
                chain_id=cfg.chain_id,
                rpc_url=cfg.rpc_url,
                provider=cfg.provider_address,
                amount=amount,
                inext=inext,
                outfmt=outfmt,
                output_bytes=output_bytes,
                error=f"Key load failed: {exc}",
                timestamp=now,
            )
            self._recent.append(receipt)
            return receipt

        settlement_id = f"tweekit-{tier}-{uuid.uuid4().hex[:12]}"
        denom = cfg.resource_denom if cfg.mode == "settle_compute" else (
            os.environ.get("TWEEKIT_CGN_TRANSFER_DENOM", "ucgn").strip() or "ucgn"
        )

        lock = self._get_lock(payer_addr)
        owns_client = http_client is None
        client = http_client or httpx.AsyncClient(timeout=cfg.timeout_seconds)

        try:
            async with lock:
                if payer_addr not in self._nonces:
                    self._nonces[payer_addr] = await self._fetch_next_nonce(client, cfg.rpc_url, payer_addr)

                last_error: Optional[str] = None
                for attempt in range(2):
                    nonce = self._nonces[payer_addr]
                    if cfg.mode == "settle_compute":
                        tx_type = "settle_compute"
                        endpoint = f"{cfg.rpc_url}/mining/settle-compute"
                        payload: Dict[str, Any] = {
                            "settlement_id": settlement_id,
                            "payer": payer_addr,
                            "provider": cfg.provider_address,
                            "resource_denom": denom,
                            "policy_series": policy_series,
                            "gross_volume": amount,
                            "phi_fixed": cfg.phi_fixed,
                        }
                    else:
                        tx_type = "transfer"
                        endpoint = f"{cfg.rpc_url}/tx/broadcast"
                        payload = {
                            "to_address": cfg.provider_address,
                            "denom": denom,
                            "amount": amount,
                        }

                    envelope = sign_cgn_tx(
                        priv_key=priv_key,
                        pubkey_bytes=pub_bytes,
                        chain_id=cfg.chain_id,
                        tx_type=tx_type,
                        nonce=nonce,
                        payload=payload,
                    )
                    # Pre-serialize compact canonical JSON so transmitted payload bytes
                    # match the exact SHA-256 preimage hashed in sign_cgn_tx regardless of httpx version.
                    envelope_bytes = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")

                    try:
                        resp = await client.post(
                            endpoint,
                            content=envelope_bytes,
                            headers={"Content-Type": "application/json"},
                            timeout=max(cfg.timeout_seconds, BROADCAST_TIMEOUT_SECONDS),
                        )
                    except _NOT_SENT_ERRORS:
                        raise
                    except httpx.TransportError as exc:
                        # The signed tx reached the node but no answer came back (read timeout, dropped
                        # connection). It may still commit, so do not claim it failed. Drop the cached
                        # nonce so the next settlement reads the committed nonce from the chain.
                        self._nonces.pop(payer_addr, None)
                        receipt = SettlementReceipt(
                            ok=False,
                            executed=None,
                            mode=cfg.mode,
                            tier=tier,
                            chain_id=cfg.chain_id,
                            rpc_url=cfg.rpc_url,
                            payer=payer_addr,
                            provider=cfg.provider_address,
                            denom=denom,
                            amount=amount,
                            settlement_id=settlement_id,
                            inext=inext,
                            outfmt=outfmt,
                            output_bytes=output_bytes,
                            error=(
                                f"Outcome unknown: broadcast with nonce {nonce} was sent but no response arrived "
                                f"({type(exc).__name__}: {exc}); the transaction may still commit"
                            ),
                            timestamp=now,
                        )
                        self._recent.append(receipt)
                        logger.warning("CGN %s settlement outcome unknown (%s): %s", cfg.mode, tier, receipt.error)
                        return receipt
                    body: Dict[str, Any]
                    try:
                        parsed = resp.json()
                        body = parsed if isinstance(parsed, dict) else {"raw": resp.text}
                    except Exception:
                        body = {"raw": resp.text}

                    tx_hash = body.get("tx_hash") or body.get("hash")
                    if resp.status_code == 200 and body.get("ok") is True and bool(tx_hash):
                        self._nonces[payer_addr] = nonce + 1
                        block_height = body.get("height") or body.get("block_height")
                        receipt = SettlementReceipt(
                            ok=True,
                            executed=True,
                            mode=cfg.mode,
                            tier=tier,
                            chain_id=cfg.chain_id,
                            rpc_url=cfg.rpc_url,
                            payer=payer_addr,
                            provider=cfg.provider_address,
                            denom=denom,
                            amount=amount,
                            tx_hash=str(tx_hash) if tx_hash else None,
                            block_height=int(block_height) if block_height is not None else None,
                            settlement_id=settlement_id,
                            inext=inext,
                            outfmt=outfmt,
                            output_bytes=output_bytes,
                            timestamp=now,
                        )
                        self._recent.append(receipt)
                        logger.info(
                            "CGN %s settled (%s): %s %s -> %s tx=%s height=%s",
                            cfg.mode,
                            tier,
                            amount,
                            denom,
                            cfg.provider_address,
                            receipt.tx_hash,
                            receipt.block_height,
                        )
                        return receipt

                    err_text = str(body.get("error") or body.get("log") or resp.text)
                    last_error = f"HTTP {resp.status_code}: {err_text}"
                    if attempt == 0 and "NONCE_MISMATCH" in err_text:
                        # Refresh next nonce from chain and retry once
                        self._nonces[payer_addr] = await self._fetch_next_nonce(client, cfg.rpc_url, payer_addr)
                        continue
                    break

                receipt = SettlementReceipt(
                    ok=False,
                    executed=False,
                    mode=cfg.mode,
                    tier=tier,
                    chain_id=cfg.chain_id,
                    rpc_url=cfg.rpc_url,
                    payer=payer_addr,
                    provider=cfg.provider_address,
                    denom=denom,
                    amount=amount,
                    settlement_id=settlement_id,
                    inext=inext,
                    outfmt=outfmt,
                    output_bytes=output_bytes,
                    error=last_error or "Unknown CGN broadcast failure",
                    timestamp=now,
                )
                self._recent.append(receipt)
                logger.warning("CGN %s settlement failed (%s): %s", cfg.mode, tier, receipt.error)
                return receipt
        except Exception as exc:
            receipt = SettlementReceipt(
                ok=False,
                executed=False,
                mode=cfg.mode,
                tier=tier,
                chain_id=cfg.chain_id,
                rpc_url=cfg.rpc_url,
                payer=payer_addr,
                provider=cfg.provider_address,
                denom=denom,
                amount=amount,
                settlement_id=settlement_id,
                inext=inext,
                outfmt=outfmt,
                output_bytes=output_bytes,
                error=f"Network/runtime error: {exc}",
                timestamp=now,
            )
            self._recent.append(receipt)
            logger.warning("CGN settlement exception (%s): %s", tier, exc)
            return receipt
        finally:
            if owns_client:
                await client.aclose()

    def schedule_settlement(
        self,
        *,
        inext: str,
        outfmt: str,
        output_bytes: int = 0,
        is_local_miner: bool = False,
    ) -> Optional[asyncio.Task[SettlementReceipt]]:
        """Fire-and-forget settlement on the active event loop if enabled."""
        cfg = self._get_config()
        if not cfg.enabled:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        if len(self._pending_tasks) >= MAX_PENDING_TASKS:
            logger.warning(
                "CGN settlement backlog full (%d pending tasks); dropping settlement for %s->%s",
                len(self._pending_tasks),
                inext,
                outfmt,
            )
            return None

        task = loop.create_task(
            self.settle_conversion(
                inext=inext,
                outfmt=outfmt,
                output_bytes=output_bytes,
                is_local_miner=is_local_miner,
                config_override=cfg,
            )
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)
        return task

    async def drain(self) -> List[SettlementReceipt]:
        """Await all currently scheduled background settlement tasks (useful for tests/shutdown)."""
        if not self._pending_tasks:
            return []
        tasks = list(self._pending_tasks)
        results = await asyncio.gather(*tasks, return_exceptions=False)
        return list(results)


_DEFAULT_CLIENT = CGNSettlementClient()


def schedule_cgn_settlement(
    *,
    inext: str,
    outfmt: str,
    output_bytes: int = 0,
    is_local_miner: bool = False,
) -> Optional[asyncio.Task[SettlementReceipt]]:
    """Module-level convenience hook called by ``server.py`` after a successful conversion."""
    return _DEFAULT_CLIENT.schedule_settlement(
        inext=inext,
        outfmt=outfmt,
        output_bytes=output_bytes,
        is_local_miner=is_local_miner,
    )


def get_recent_cgn_settlements() -> List[Dict[str, Any]]:
    """Return recent settlement receipts recorded by the default client."""
    return _DEFAULT_CLIENT.get_recent_settlements()


async def drain_pending_cgn_settlements() -> List[SettlementReceipt]:
    """Wait for any in-flight fire-and-forget CGN settlement tasks to complete."""
    return await _DEFAULT_CLIENT.drain()
