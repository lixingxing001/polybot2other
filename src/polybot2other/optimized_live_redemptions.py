"""核对优化版实盘已结算份额的实际到账，仅读取公开活动和已最终确认的区块。"""
import os
import re

from .copy_market import PUSD, address, pages, rpc
from .copy_wallet_chain import BATCH, CONTRACTS, SINGLE, TRANSFER, read_balances
from .managed_live_receipts import HASH
from .tail_market import units


def verified_payout(receipt, wallet, token, protocol, expected, tx, block):
    owner = "0x" + address(wallet)[2:].zfill(64)
    zero = "0x" + "0" * 64
    height = int(receipt["blockNumber"], 16)
    block_hash = receipt["blockHash"].lower()
    if (receipt["transactionHash"].lower() != tx or not HASH.fullmatch(tx) or not HASH.fullmatch(block_hash)
            or int(receipt["status"], 16) != 1 or not 0 < height <= int(block.height, 16)):
        return False
    burned = received = 0
    seen = set()
    for log in receipt["logs"]:
        topics = [topic.lower() for topic in log["topics"]]
        if owner not in topics:
            continue
        index = int(log["logIndex"], 16)
        if (index in seen or log.get("removed") or log["transactionHash"].lower() != tx
                or log["blockHash"].lower() != block_hash or int(log["blockNumber"], 16) != height):
            return False
        seen.add(index)
        contract, data = log["address"].lower(), log["data"]
        if contract in CONTRACTS.values() and topics[0] in (SINGLE, BATCH):
            # 一次烧掉多种份额时总回款无法单独归属，保留待领取。
            if (contract != CONTRACTS[protocol] or topics[0] != SINGLE or len(topics) != 4
                    or topics[2:] != [owner,zero] or not re.fullmatch(r"0x[0-9a-fA-F]{128}", data)
                    or int(data[2:66],16) != int(token)):
                return False
            burned += int(data[66:],16)
        elif contract == PUSD.lower() and topics[0] == TRANSFER:
            if len(topics) != 3 or topics[2] != owner or topics[1] == owner or not HASH.fullmatch(data):
                return False
            received += int(data,16)
    return burned == received == expected and expected > 0


def confirmed_redemption(position, market, protocol):
    wallet = address(os.environ["POLYBOT2OTHER_LIVE_FUNDER_ADDRESS"])
    token, expected = position["token_id"], units(position["claim_due"])
    rows = pages("activity", {"type": "REDEEM", "condition": market.condition_id,
                              "start": int(market.ends_at)-1}, wallet=wallet)
    for row in rows:
        if (row.get("type") != "REDEEM" or str(row.get("condition_id","")).lower() != market.condition_id.lower()
                or str(row.get("token_id") or token) != token):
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
