"""实盘跟单钱包的最终确认份额与外部卖出凭证，金额、份额均为百万分之一。"""

import re
import time
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from http.client import HTTPException

from eth_abi import decode, encode
from eth_utils import keccak
from py_clob_client_v2.order_builder.builder import get_contract_config

from .copy_live_protocol import EXCHANGE_V3
from .copy_market import POSITION_MANAGER, PUSD, RPCS, SCALE, address, pages, rpc
from .managed_live_receipts import HASH, ORDER_FILLED

TRANSFER = "0x" + keccak(text="Transfer(address,address,uint256)").hex()
SINGLE = "0x" + keccak(text="TransferSingle(address,address,address,uint256,uint256)").hex()
BATCH = "0x" + keccak(text="TransferBatch(address,address,address,uint256[],uint256[])").hex()
CONFIG = get_contract_config(137)
CONTRACTS = {"v1": CONFIG.conditional_tokens.lower(), "v2": POSITION_MANAGER.lower()}
EXCHANGES = {"v1": {CONFIG.exchange_v2.lower(), CONFIG.neg_risk_exchange_v2.lower()},
             "v2": {EXCHANGE_V3.lower()}}
# 最终区块超过三分钟即不能作为当前可卖份额；查询异常不产生零余额。
BLOCK_TTL = 180
READ_ERRORS = (OSError, HTTPException, LookupError, ValueError, TypeError, ArithmeticError)


@dataclass(frozen=True)
class WalletBlock:
    url: str
    height: str
    hash: str
    at: int
    balances: dict


@dataclass(frozen=True)
class WalletSale:
    tx: str
    token: str
    at: int
    height: int
    block_hash: str
    qty: int
    net: int
    order_hashes: frozenset


def _balances(url, wallet, protocol, tokens, height):
    # 同批份额在同一区块读取；验证 ABI 长度和返回数量，避免将缺项当作零。
    calldata = "0x4e1273f4" + encode(["address[]", "uint256[]"],
                                     [[wallet] * len(tokens), [int(t) for t in tokens]]).hex()
    raw = rpc(url, "eth_call", [{"to": CONTRACTS[protocol], "data": calldata}, height])
    if not isinstance(raw, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", raw) or len(raw) != 2 + 64 * (2 + len(tokens)):
        raise ValueError("链上批量份额响应不完整")
    values = decode(["uint256[]"], bytes.fromhex(raw[2:]))[0]
    if len(values) != len(tokens):
        raise ValueError("链上份额数量不一致")
    return dict(zip(tokens, values))


def read_balances(wallet, protocols):
    wallet = address(wallet)
    groups = defaultdict(list)
    for token, protocol in protocols.items():
        if protocol not in CONTRACTS or not re.fullmatch(r"[1-9][0-9]{0,77}", token) or int(token) >= 2**256:
            raise ValueError("跟单账本的协议或份额编号待核对")
        groups[protocol].append(token)
    for url in RPCS:
        try:
            if int(rpc(url, "eth_chainId", []), 16) != 137:
                continue
            block = rpc(url, "eth_getBlockByNumber", ["finalized", False])
            height, block_hash, at = block["number"], block["hash"], int(block["timestamp"], 16)
            if not HASH.fullmatch(block_hash) or not -5 <= time.time() - at <= BLOCK_TTL:
                continue
            balances = {}
            for protocol, tokens in groups.items():
                for start in range(0, len(tokens), 100):
                    balances.update(_balances(url, wallet, protocol, tokens[start:start+100], height))
            if rpc(url, "eth_getBlockByNumber", [height, False])["hash"] == block_hash:
                return WalletBlock(url, height, block_hash, at, balances)
        except READ_ERRORS:
            continue
    raise ValueError("暂未取得 Polygon 最终确认的钱包份额")


def sale_receipt(wallet, token, protocol, rows, receipt, block):
    """只接受一个钱包单一代币的卖出，买卖混合或净转账无法逐笔归属时留待核对。"""
    owner = "0x" + address(wallet)[2:].zfill(64)
    tx = rows[0]["transaction_hash"].lower()
    bh = receipt["blockHash"].lower()
    height = int(receipt["blockNumber"], 16)
    at = int(rows[0]["timestamp"])
    if (not HASH.fullmatch(tx) or not HASH.fullmatch(bh) or receipt["transactionHash"].lower() != tx
            or int(receipt["status"], 16) != 1 or not 0 < height <= int(block.height, 16) or at > block.at):
        raise ValueError("卖出回执尚未最终确认")
    reported = Decimal(0)
    for row in rows:
        if (address(row["proxy_wallet"]) != wallet or row["side"] != "SELL" or row["type"] != "TRADE"
                or str(row["token_id"]) != token or row["transaction_hash"].lower() != tx or int(row["timestamp"]) != at):
            raise ValueError("官方卖出明细不一致")
        reported += Decimal(str(row["size"])) * SCALE
    shares = proceeds = sent = cash = 0
    order_hashes, seen = set(), set()
    for log in receipt["logs"]:
        topics = [t.lower() for t in log["topics"]]
        contract = log["address"].lower()
        if owner not in topics or not topics:
            continue
        index = int(log["logIndex"], 16)
        if (log.get("removed") or log["transactionHash"].lower() != tx or log["blockHash"].lower() != bh
                or int(log["blockNumber"], 16) != height or index in seen):
            raise ValueError("钱包成交日志重复或区块不一致")
        seen.add(index)
        data = log["data"]
        if topics[0] == ORDER_FILLED and len(topics) == 4 and topics[2] == owner:
            if contract not in EXCHANGES[protocol] or not HASH.fullmatch(topics[1]) or not re.fullmatch(r"0x[\da-fA-F]{448}", data):
                raise ValueError("交易所卖出凭证不匹配")
            side, asset, making, taking, fee, _, _ = [int(data[i:i+64], 16) for i in range(2, len(data), 64)]
            if side != 1 or asset != int(token) or not 0 < taking <= making or not 0 <= fee < taking:
                raise ValueError("同一交易的资金无法独立归属")
            shares += making
            proceeds += taking - fee
            order_hashes.add(topics[1])
        elif topics[0] in (SINGLE, BATCH) and contract in CONTRACTS.values() and owner in topics[2:]:
            if (topics[0] != SINGLE or len(topics) != 4 or contract != CONTRACTS[protocol]
                    or not re.fullmatch(r"0x[\da-fA-F]{128}", data) or int(data[2:66], 16) != int(token)):
                raise ValueError("同一交易包含无法逐笔核实的份额转移")
            sent += int(data[66:], 16) * (int(topics[2] == owner) - int(topics[3] == owner))
        elif topics[0] == TRANSFER and len(topics) == 3 and contract == PUSD.lower():
            if not re.fullmatch(r"0x[\da-fA-F]{64}", data):
                raise ValueError("钱包现金转账格式无效")
            cash += int(data, 16) * (int(topics[2] == owner) - int(topics[1] == owner))
    if not order_hashes or not 0 < shares == sent == reported or not 0 < proceeds == cash:
        raise ValueError("官方卖出、交易所成交与钱包实际到账尚未对齐")
    return WalletSale(tx, token, at, height, bh, shares, cash, frozenset(order_hashes))


def read_sales(wallet, markets, block, starts, known):
    rows = pages("activity", {"type": "TRADE", "start": min(starts.values()), "end": block.at}, wallet=wallet)
    grouped = defaultdict(list)
    for row in rows:
        token, tx = str(row["token_id"]), row["transaction_hash"].lower()
        if token in markets and row["side"] == "SELL" and tx not in known and int(row["timestamp"]) >= starts[token]:
            if row["condition_id"].lower() != markets[token][0].lower() or not HASH.fullmatch(tx):
                raise ValueError("官方活动的交易或市场标识不符")
            grouped[token, tx].append(row)
    sales, incomplete = defaultdict(list), set()
    for (token, tx), parts in grouped.items():
        try:
            receipt = rpc(block.url, "eth_getTransactionReceipt", [tx])
            sale = sale_receipt(wallet, token, markets[token][1], parts, receipt, block)
            canonical = rpc(block.url, "eth_getBlockByNumber", [receipt["blockNumber"], False])
            if canonical["hash"].lower() == sale.block_hash and int(canonical["timestamp"], 16) == sale.at:
                sales[token].append(sale)
            else:
                incomplete.add(token)
        except READ_ERRORS:
            incomplete.add(token)  # 未确认的交易保留读取起点，下次仍核对原回执。
    return sales, incomplete
