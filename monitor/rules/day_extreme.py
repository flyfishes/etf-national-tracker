"""日内新高加速: 创日内新高且 1 分钟内继续上涨"""
from .base import Rule, Signal, register


@register
class DayExtremeRule(Rule):
    type = "day_extreme"
    name = "日内新高加速"
    description = "价格创日内新高, 且 1 分钟内继续上涨超过阈值时告警"
    param_schema = [
        {"key": "pct_1m", "label": "1分钟涨幅(%)", "default": 0.5, "step": 0.1},
    ]

    def evaluate(self, ctx):
        if not ctx.tick.get("new_high"):
            return None
        pct_1m = ctx.tick.get("pct_1m")
        threshold = self.num("pct_1m", 0.5)
        if pct_1m is None or pct_1m < threshold:
            return None

        price = ctx.quote.get("price")
        name = ctx.quote.get("name") or ctx.quote.get("symbol")
        return Signal(
            title=f"日内新高再涨 {pct_1m:.2f}%",
            message=(f"{name} 创日内新高 {price:.2f}, 1 分钟内再涨 {pct_1m:.2f}% "
                     f"(阈值 {threshold:.2f}%)"),
            detail={
                "price": price,
                "prev_high": ctx.tick.get("prev_high"),
                "pct_1m": pct_1m,
                "threshold": threshold,
            },
        )
