"""实盘跟单使用的 Polygon 交易所与 EIP-712 签名域。"""

# 官方 Protocol V2 迁移文档的 Polygon ExchangeV3，同时处理普通和负风险市场。
EXCHANGE_V3 = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
# CLOB 查询 PositionManager 份额时使用的资产类型，SDK 1.2.2 尚未导出这个常量。
CONDITIONAL_V2 = "CONDITIONAL-V2"


def exchange_domain(protocol, neg_risk):
    from py_clob_client_v2.order_builder.builder import get_contract_config

    contracts = get_contract_config(137)
    if protocol == "v2":
        if contracts.exchange_v3.lower() != EXCHANGE_V3.lower():
            raise ValueError("SDK 与官方 V2 交易所地址不一致")
        return "3", EXCHANGE_V3
    if protocol == "v1":
        return "2", contracts.neg_risk_exchange_v2 if neg_risk else contracts.exchange_v2
    raise ValueError("跟单市场协议版本无法核实")
