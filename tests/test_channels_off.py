# New channels are off by default: the covenant's refund does not work (README.md, "Channels are switched off").
# Nothing may offer, open or fund one by default; channels that exist must still charge, close and be recoverable.
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from k402 import K402, CHANNELS_OFF, ChannelsOff, StaticAddressProvider
from k402.channel import payer_pubkey_from_privkey, sign_voucher
from k402.channel_client import ChannelPayer
from k402.channel_server import FLOOR, ChannelManager

from test_channel_server import (CHAN_VALUE, COVID, MAXFEE, PAYEE_PRIV, PAYER_PRIV, PAYER_PUB, FakeBackend,
                                 FakeCovenant)

EXPIRY = 5000
TXID = "de" * 32


def _manager(daa=1000, value=CHAN_VALUE, **kw):
    cov = FakeCovenant()
    addr = cov.address(PAYER_PUB, payer_pubkey_from_privkey(PAYEE_PRIV), EXPIRY, MAXFEE)
    return cov, ChannelManager(PAYEE_PRIV, FakeBackend(addr, TXID, 0, value, COVID, daa=daa), cov, network="testnet",
                               min_expiry_delta=1000, **kw)


class _NoOpener:
    def open(self, **kw):
        raise AssertionError("a channel was funded")


class _NoBackend:
    async def daa_score(self):
        raise AssertionError("the payer went on to open a channel")


def test_provider_neither_offers_nor_opens_by_default():
    _, mgr = _manager()

    class Chain:
        async def received(self, address):
            return 0
        async def utxos(self, address):
            return []

    app = FastAPI()
    k = K402(address_provider=StaticAddressProvider("kaspatest:x"), backend=Chain(), network="testnet",
             capture_baseline=False, channel_manager=mgr)
    k.install(app)

    @app.post("/work")
    async def work(payment=Depends(k.paid(sompi=10_000_000))):
        return {"ok": True}

    c = TestClient(app)
    r = c.post("/work")
    assert r.status_code == 402
    assert "kaspa-channel" not in r.text and r.json()["accepts"]      # the other ways to pay still stand
    assert c.get("/channel/config").status_code == 503
    r = c.post("/channel/open", json={"payer_pubkey": PAYER_PUB, "expiry_daa": EXPIRY, "txid": TXID})
    assert r.status_code == 503 and r.json()["error"] == CHANNELS_OFF
    assert mgr.status(COVID) is None


@pytest.mark.asyncio
async def test_manager_refuses_directly_too():
    _, mgr = _manager()
    with pytest.raises(ChannelsOff):
        mgr.offer(1)
    with pytest.raises(ValueError, match="switched off"):
        await mgr.verify_open(PAYER_PUB, EXPIRY, TXID)


@pytest.mark.asyncio
async def test_payer_funds_nothing_by_default():
    payer = ChannelPayer(PAYER_PRIV, opener=_NoOpener(), backend=_NoBackend(), registry_url="https://reg")
    prov = {"endpoint": "https://a/x", "payee_pubkey": "aa" * 32}
    for call in (payer.open_channel(prov), payer.pay(prov, "/x"), payer.pay_best("summarize")):
        with pytest.raises(ChannelsOff):
            await call


@pytest.mark.asyncio
async def test_existing_channel_still_charges_and_closes():
    cov, on = _manager(accept_unrefundable_channels=True)
    await on.verify_open(PAYER_PUB, EXPIRY, TXID)
    _, off = _manager()
    off._chans, off.covenant = on._chans, cov                         # the same store, after the upgrade
    off.charge(COVID, 10, 10, sign_voucher(PAYER_PRIV, COVID, 10))
    assert off.close(COVID).startswith("closetxid_") and cov.closed == (COVID, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [CHAN_VALUE, 900_000_000])          # also one above today's size limit
async def test_recovery_after_expiry(value):
    """README steps: the service registers the stuck channel, takes one small voucher, and closes."""
    cov, mgr = _manager(daa=EXPIRY + 1_000_000, value=value)
    assert (await mgr.verify_open(PAYER_PUB, EXPIRY, TXID, recovering=True))["channel"] == COVID
    small = 5_000_000
    with pytest.raises(ValueError, match="nothing to claim"):
        mgr.close(COVID)                                              # not without the payer's voucher
    mgr.charge(COVID, 1, small, sign_voucher(PAYER_PRIV, COVID, small))
    mgr.close(COVID)
    assert cov.closed == (COVID, small) and value - small - MAXFEE >= FLOOR
