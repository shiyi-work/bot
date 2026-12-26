"""监督器、投递进程和运行报告共用的队列条件。"""

SUBSCRIPTION_LANES = {
    "reminder": "私人定时提醒",
    "subscription_external": "外部订阅核验",
    "subscription_group": "订阅管理群通知",
}

LANES = {
    "relay": ("support",), "lookup": ("tron",),
    # 到账通知只对应链上充值，站内充值码不在这个队列里。
    "recharge": ("recharge", "tron"),
    "price_888": ("price_888",), "broadcast": ("broadcasts",),
    **{lane: ("subscriptions",) for lane in SUBSCRIPTION_LANES},
}


def active_lanes(disabled: frozenset[str]) -> tuple[str, ...]:
    if "telegram" in disabled:
        return ()
    return tuple(lane for lane, required in LANES.items() if disabled.isdisjoint(required))
