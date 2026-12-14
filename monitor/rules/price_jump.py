"""价格突然拉升/下跌: 短窗口与长窗口涨跌幅超过阈值"""
from .base import Rule, Signal, register


@register
class PriceJumpRule(Rule):
    type = "price_jump"
    name = "价格急涨急跌"
    description = "N 秒内涨跌幅超过阈值时告警, 支持短/长双窗口"
    param_schema = [
        {"key": "window1_sec", "label": "短窗口(秒)", "default": 60, "step": 10},
        {"key": "pct1", "label": "短窗口阈值(%)", "default": 0.8, "step": 0.1},
        {"key": "window2_sec", "label": "长窗口(秒)", "default": 300, "step": 30},
        {"key": "pct2", "label": "长窗口阈值(%)", "default": 1.5, "step": 0.1},
    ]

    def evaluate(self, ctx):
        price = ctx.quote.get("price")
        if not price:
            return None
        windows = (
            (self.num("window1_sec", 60), self.num("pct1", 0.8), "1分钟"),
            (self.num("window2_sec", 300), self.num("pct2", 1.5), "5分钟"),
        )
        best = None
        for seconds, threshold, label in windows:
            if threshold <= 0:
                continue
            base = ctx.state.price_ago(ctx.now - seconds)
            if not base or base <= 0:
                continue
            change = (price - base) / base * 100
            if abs(change) < threshold:
                continue
            ratio = abs(change) / threshold
            if best is None or ratio > best[0]:
                best = (ratio, change, base, label, seconds, threshold)
        if not best:
            return None

        _, change, base, label, seconds, threshold = best
        direction = "急涨" if change > 0 else "急跌"
        name = ctx.quote.get("name") or ctx.quote.get("symbol")
        return Signal(
            title=f"{label}{direction} {abs(change):.2f}%",
            message=(f"{name} {label}内{direction} {abs(change):.2f}% "
                     f"({base:.2f} → {price:.2f}), 阈值 {threshold:.2f}%"),
            detail={
                "window": seconds,
                "change_pct": round(change, 3),
                "base_price": round(base, 3),
                "price": price,
                "threshold": threshold,
            },
        )
