"""核对优化版实盘已结算份额的实际到账，仅读取公开活动和已最终确认的区块。"""
import os
import re
from collections import Counter
from eth_abi import decode

from .copy_market import PUSD, address, pages, rpc
from .copy_wallet_chain import BATCH, CONTRACTS, SINGLE, TRANSFER, read_balances
from .managed_live_receipts import HASH
from .tail_market import units


ZERO_TOPIC = "0x" + "0" * 64
# Polygon 官方 V2 Router、BinaryModule、NegRiskModule 与 AutoRedeemer。
# 路由可先取走钱包份额再由模块销毁，整条路径只算一次兑付。
V2_ROUTES = {"0x" + value.lower().zfill(64) for value in (
    "12121212006e4CD160D18e3f00711DA5c3372600", "1000008dD9001B968442c1000017eaE6E0dA00Ba",
    "200000900045e3B6259600682756002200028933", "a1200000d0002264C9a1698e001292D00E1b00af")}


def position_transfers(kind, data):
    if kind == SINGLE:
        if not re.fullmatch(r"0x[0-9a-fA-F]{128}", data):
            raise ValueError("份额转移回执格式无效")
        return [(int(data[2:66],16), int(data[66:],16))]
    ids, amounts = decode(["uint256[]","uint256[]"],bytes.fromhex(data[2:]))
    return list(zip(ids, amounts, strict=True))


def verified_payout(receipt, wallet, token, protocol, expected, tx, block):
    owner = "0x" + address(wallet)[2:].zfill(64)
    routes = V2_ROUTES if protocol == "v2" else set()
    height = int(receipt["blockNumber"], 16)
    block_hash = receipt["blockHash"].lower()
    if (receipt["transactionHash"].lower() != tx or not HASH.fullmatch(tx) or not HASH.fullmatch(block_hash)
            or int(receipt["status"], 16) != 1 or not 0 < height <= int(block.height, 16)):
        return False
    # 每个中转地址收发相抵，同时证明原钱包扣除、链上销毁与 pUSD 到账。
    flow = Counter()
    received = 0
    seen = set()
    for log in receipt["logs"]:
        topics = [topic.lower() for topic in log["topics"]]
        if not topics or (owner not in topics and routes.isdisjoint(topics[2:])):
            continue
        index = int(log["logIndex"], 16)
        if (index in seen or log.get("removed") or log["transactionHash"].lower() != tx
                or log["blockHash"].lower() != block_hash or int(log["blockNumber"], 16) != height):
            return False
        seen.add(index)
        contract, data = log["address"].lower(), log["data"]
        if contract in CONTRACTS.values() and topics[0] in (SINGLE, BATCH):
            if len(topics) != 4:
                return False
            sender, target = topics[2:]
            for asset, qty in position_transfers(topics[0], data):
                if not qty:continue
                if asset != int(token) or contract != CONTRACTS[protocol]:
                    if owner in (sender,target):return False
                    continue
                if sender not in routes and sender != owner or target not in routes and target != ZERO_TOPIC:
                    return False
                flow[sender] -= qty
                flow[target] += qty
        elif contract == PUSD.lower() and topics[0] == TRANSFER and owner in topics[1:]:
            if len(topics) != 3 or topics[2] != owner or topics[1] == owner or not HASH.fullmatch(data):
                return False
            received += int(data,16)
    return (expected > 0 and received == expected and flow[owner] == -expected
            and flow[ZERO_TOPIC] == expected and not any(flow[route] for route in routes))


def confirmed_redemption(position, market, protocol):
    wallet = address(os.environ["POLYBOT2OTHER_LIVE_FUNDER_ADDRESS"])
    token, expected = position["token_id"], units(position["claim_due"])
    rows = pages("activity", {"type": "REDEEM", "condition": market.condition_id,
                              "start": int(market.ends_at)-1}, wallet=wallet)
    for row in rows:
        if (row.get("type") != "REDEEM" or str(row.get("condition_id","")).lower() != market.condition_id.lower()
                or str(row.get("token_id") or "") not in ("", "0", token)):
            continue
        tx = str(row.get("transaction_hash","")).lower()
        if not HASH.fullmatch(tx):
            continue
        block = read_balances(wallet,{token:protocol})
        if block.balances[token] != 0:
            return None
        receipt = rpc(block.url,"eth_getTransactionReceipt",[tx])
        if receipt and verified_payout(receipt,wallet,token,protocol,expected,tx,block):
            canonical = rpc(block.url,"eth_getBlockByNumber",[receipt["blockNumber"],False])
            if canonical["hash"].lower() == receipt["blockHash"].lower():
                return tx, expected
    return None
