"""Unit tests for non-blocking CGN Sovereign Fabric settlement hook (cgn_settle.py)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, PublicFormat, NoEncryption

import cgn_settle
import server


def _generate_test_keypair() -> tuple[str, bytes, str]:
    priv = Ed25519PrivateKey.generate()
    seed = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    addr = cgn_settle.derive_cgn_address(pub)
    return seed.hex(), pub, addr


def test_derive_cgn_address_and_signing_bytes_roundtrip():
    seed_hex, pub_bytes, addr = _generate_test_keypair()
    assert addr.startswith("cgn1")
    assert len(addr) == 42  # "cgn" (3) + "1" (1) + 32 data chars + 6 checksum chars

    priv, loaded_pub, loaded_addr = cgn_settle.load_ed25519_private_key(privkey_hex=seed_hex)
    assert loaded_pub == pub_bytes
    assert loaded_addr == addr

    # Also accepts 64-byte Go-style seed||pubkey hex
    _, loaded_pub_64, loaded_addr_64 = cgn_settle.load_ed25519_private_key(
        privkey_hex=seed_hex + pub_bytes.hex()
    )
    assert loaded_pub_64 == pub_bytes
    assert loaded_addr_64 == addr

    payload = {"to_address": addr, "denom": "ucgn", "amount": 42}
    env = cgn_settle.sign_cgn_tx(
        priv_key=priv,
        pubkey_bytes=pub_bytes,
        chain_id="cgn-testnet-1",
        tx_type="transfer",
        nonce=7,
        payload=payload,
        timestamp=1_700_000_000,
    )
    assert env["chain_id"] == "cgn-testnet-1"
    assert env["tx_type"] == "transfer"
    assert env["nonce"] == 7
    assert env["pubkey_hex"] == pub_bytes.hex()

    # Independently verify Ed25519 signature over canonical CGN/tx/v1 signing bytes
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    expected_msg = cgn_settle.build_signing_bytes(
        chain_id="cgn-testnet-1",
        tx_type="transfer",
        nonce=7,
        timestamp=1_700_000_000,
        pubkey_bytes=pub_bytes,
        payload_bytes=payload_bytes,
    )
    priv.public_key().verify(bytes.fromhex(env["signature_hex"]), expected_msg)


def test_two_tier_rate_resolution():
    cfg_local_only = cgn_settle.CGNSettleConfig(
        enabled=True,
        rpc_url="https://rpc.testnet.cpucoin.io",
        chain_id="cgn-testnet-1",
        mode="transfer",
        privkey_hex="00" * 32,
        key_file=None,
        provider_address="cgn1provider",
        resource_denom="uvpu",
        phi_fixed=100_000,
        external_enablement=False,
        local_amount=1,
        external_amount=100,
        policy_series="",
    )
    assert cfg_local_only.resolve_tier_and_amount(is_local_miner=True) == ("localhost", 1, "tweekit-local-v1")
    assert cfg_local_only.resolve_tier_and_amount(is_local_miner=False) == (
        "prod-tier1-shadow",
        100,
        "tweekit-tier1-shadow-v1",
    )

    cfg_external = cgn_settle.CGNSettleConfig(
        **{**cfg_local_only.__dict__, "external_enablement": True}
    )
    assert cfg_external.resolve_tier_and_amount(is_local_miner=True) == (
        "external-enabled",
        100,
        "tweekit-external-v1",
    )


@pytest.mark.asyncio
async def test_disabled_by_default_does_not_broadcast(monkeypatch):
    monkeypatch.delenv("TWEEKIT_CGN_SETTLE", raising=False)
    client = cgn_settle.CGNSettlementClient()
    assert client.schedule_settlement(inext="png", outfmt="webp", output_bytes=1234) is None
    receipt = await client.settle_conversion(inext="png", outfmt="webp", output_bytes=1234)
    assert receipt.ok is False
    assert receipt.executed is False
    assert "disabled" in (receipt.error or "")


@pytest.mark.asyncio
async def test_transfer_and_settle_compute_with_nonce_locking_and_retry():
    seed_hex, _, payer_addr = _generate_test_keypair()
    _, _, provider_addr = _generate_test_keypair()
    seen_txs: List[Dict[str, Any]] = []
    chain_nonce = 4  # last committed nonce; next valid nonce is 5
    injected_mismatch = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chain_nonce, injected_mismatch
        if request.url.path == "/balances":
            assert request.url.params.get("address") == payer_addr
            return httpx.Response(200, json={"address": payer_addr, "account_nonce": chain_nonce, "balances": {}})
        if request.url.path in {"/tx/broadcast", "/mining/settle-compute"}:
            body = json.loads(request.content.decode("utf-8"))
            if not injected_mismatch and len(seen_txs) == 1:
                injected_mismatch = True
                chain_nonce = 9  # next valid nonce becomes 10
                return httpx.Response(409, json={"ok": False, "error": "NONCE_MISMATCH: expected 10"})
            seen_txs.append({"path": request.url.path, "body": body})
            chain_nonce = body["nonce"]
            return httpx.Response(
                200,
                json={"ok": True, "tx_hash": f"HASH_{body['nonce']}", "height": 14000 + body["nonce"]},
            )
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    cfg_transfer = cgn_settle.CGNSettleConfig(
        enabled=True,
        rpc_url="https://rpc.testnet.cpucoin.io",
        chain_id="cgn-testnet-1",
        mode="transfer",
        privkey_hex=seed_hex,
        key_file=None,
        provider_address=provider_addr,
        resource_denom="uvpu",
        phi_fixed=100_000,
        external_enablement=False,
        local_amount=1,
        external_amount=100,
        policy_series="",
    )
    settle_client = cgn_settle.CGNSettlementClient(config=cfg_transfer)

    async with httpx.AsyncClient(transport=transport) as http_client:
        r1, r2 = await asyncio.gather(
            settle_client.settle_conversion(
                inext="pdf", outfmt="png", output_bytes=2048, is_local_miner=True, http_client=http_client
            ),
            settle_client.settle_conversion(
                inext="docx", outfmt="pdf", output_bytes=4096, is_local_miner=False, http_client=http_client
            ),
        )
        assert r1.ok is True and r1.executed is True
        assert r2.ok is True and r2.executed is True
        assert {r1.tier, r2.tier} == {"localhost", "prod-tier1-shadow"}
        assert {r1.amount, r2.amount} == {1, 100}
        # First tx used nonce 5, second hit NONCE_MISMATCH and retried with refreshed nonce 10
        assert [t["body"]["nonce"] for t in seen_txs] == [5, 10]
        assert all(t["path"] == "/tx/broadcast" and t["body"]["tx_type"] == "transfer" for t in seen_txs)

        # Now verify settle_compute mode
        cfg_compute = cgn_settle.CGNSettleConfig(**{**cfg_transfer.__dict__, "mode": "settle_compute"})
        r3 = await settle_client.settle_conversion(
            inext="png",
            outfmt="webp",
            output_bytes=512,
            is_local_miner=False,
            config_override=cfg_compute,
            http_client=http_client,
        )
        assert r3.ok is True and r3.executed is True
        assert r3.mode == "settle_compute"
        assert r3.denom == "uvpu"
        assert seen_txs[-1]["path"] == "/mining/settle-compute"
        assert seen_txs[-1]["body"]["tx_type"] == "settle_compute"
        assert seen_txs[-1]["body"]["payload"]["phi_fixed"] == 100_000
        assert seen_txs[-1]["body"]["payload"]["resource_denom"] == "uvpu"


@pytest.mark.asyncio
async def test_rpc_failure_is_non_blocking_and_honest():
    seed_hex, _, _ = _generate_test_keypair()
    _, _, provider_addr = _generate_test_keypair()

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("simulated RPC outage", request=request)

    cfg = cgn_settle.CGNSettleConfig(
        enabled=True,
        rpc_url="https://rpc.testnet.cpucoin.io",
        chain_id="cgn-testnet-1",
        mode="transfer",
        privkey_hex=seed_hex,
        key_file=None,
        provider_address=provider_addr,
        resource_denom="uvpu",
        phi_fixed=100_000,
        external_enablement=False,
        local_amount=1,
        external_amount=100,
        policy_series="",
    )
    settle_client = cgn_settle.CGNSettlementClient(config=cfg)
    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as http_client:
        receipt = await settle_client.settle_conversion(
            inext="png", outfmt="jpg", output_bytes=100, http_client=http_client
        )
    assert receipt.ok is False
    assert receipt.executed is False
    assert "simulated RPC outage" in (receipt.error or "")


def _transfer_config(seed_hex: str, provider_addr: str, **overrides: Any) -> "cgn_settle.CGNSettleConfig":
    values: Dict[str, Any] = dict(
        enabled=True,
        rpc_url="https://rpc.testnet.cpucoin.io",
        chain_id="cgn-testnet-1",
        mode="transfer",
        privkey_hex=seed_hex,
        key_file=None,
        provider_address=provider_addr,
        resource_denom="uvpu",
        phi_fixed=100_000,
        external_enablement=False,
        local_amount=1,
        external_amount=100,
        policy_series="",
    )
    values.update(overrides)
    return cgn_settle.CGNSettleConfig(**values)


@pytest.mark.asyncio
async def test_read_timeout_after_send_is_unknown_not_failed_and_drops_cached_nonce():
    seed_hex, _, payer_addr = _generate_test_keypair()
    _, _, provider_addr = _generate_test_keypair()
    balance_reads = 0
    broadcast_timeouts: List[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal balance_reads
        if request.url.path == "/balances":
            balance_reads += 1
            return httpx.Response(200, json={"address": payer_addr, "account_nonce": 4, "balances": {}})
        broadcast_timeouts.append(request.extensions.get("timeout"))
        raise httpx.ReadTimeout("block took longer than the client waited", request=request)

    settle_client = cgn_settle.CGNSettlementClient(config=_transfer_config(seed_hex, provider_addr))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        receipt = await settle_client.settle_conversion(
            inext="png", outfmt="jpg", output_bytes=100, http_client=http_client
        )
        assert receipt.ok is False
        assert receipt.executed is None
        assert "Outcome unknown" in (receipt.error or "")
        assert payer_addr not in settle_client._nonces
        # The broadcast waits longer than the chain's 20 s commit window.
        assert broadcast_timeouts[0]["read"] >= cgn_settle.BROADCAST_TIMEOUT_SECONDS > 20
        await settle_client.settle_conversion(inext="png", outfmt="jpg", output_bytes=100, http_client=http_client)
        assert balance_reads == 2  # the next settlement re-read the committed nonce from the chain


@pytest.mark.asyncio
async def test_server_convert_impl_schedules_cgn_settlement(monkeypatch):
    scheduled: List[Dict[str, Any]] = []

    def fake_schedule(**kwargs: Any):
        scheduled.append(kwargs)
        return None

    monkeypatch.setattr(server, "schedule_cgn_settlement", fake_schedule)

    class _FakeResponse:
        status_code = 200
        headers = {"content-type": "image/png"}
        content = b"\x89PNG\r\n\x1a\nfake"

        def raise_for_status(self) -> None:
            return None

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.headers: Dict[str, str] = {}

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def post(self, url: str, json: Dict[str, Any]) -> _FakeResponse:
            return _FakeResponse()

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeAsyncClient)

    result = await server._convert_impl(
        apiKey="k",
        apiSecret="s",
        inext="jpg",
        outfmt="png",
        blob="YWJj",
        base_url="http://127.0.0.1:16377/api/image/",
    )
    assert isinstance(result, server.Image)
    assert len(scheduled) == 1
    assert scheduled[0]["inext"] == "jpg"
    assert scheduled[0]["outfmt"] == "png"
    assert scheduled[0]["output_bytes"] == len(b"\x89PNG\r\n\x1a\nfake")
    assert scheduled[0]["is_local_miner"] is True
