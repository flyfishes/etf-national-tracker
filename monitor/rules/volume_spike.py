"""成交量突然放大: 最新完成分钟成交量 vs 前 N 分钟均量 (过滤集合竞价与开盘初期)"""
from ..state import is_open_noise_minute
from .base import Rule, Signal, register


@register
class VolumeSpikeRule(Rule):
    type = "volume_spike"
    name = "成交量突然放大"
    description = "最新分钟成交量超过前 N 分钟均量的指定倍数时告警 (过滤集合竞价及开盘后前 5 分钟)"
    param_schema = [
        {"key": "lookback", "label": "基线分钟数", "default": 20, "step": 1},
        {"key": "multiple", "label": "放量倍数", "default": 3, "step": 0.5},
        {"key": "min_volume", "label": "最小成交量(手)", "default": 1000, "step": 100},
    ]

    def evaluate(self, ctx):
        volume = ctx.tick.get("completed_volume")
        minute = ctx.tick.get("completed_minute")
        if volume is None or minute is None or volume <= 0:
            return None
        # 集合竞价 (含盘前) 与开盘后初期波动不视为放量异动
        if is_open_noise_minute(minute):
            return None
        lookback = max(int(self.num("lookback", 20)), 2)
        multiple = self.num("multiple", 3)
        min_volume = self.num("min_volume", 1000)

        # 排除刚完成的最新分钟, 基线取更早的 lookback 个分钟
        baseline = ctx.state.baseline(lookback=lookback, exclude_completed=1)
        if not baseline or baseline <= 0:
            return None
        ratio = volume / baseline
        if ratio < multiple or volume < min_volume:
            return None

        name = ctx.quote.get("name") or ctx.quote.get("symbol")
        return Signal(
            title=f"分钟成交量放大 {ratio:.1f} 倍",
            message=(f"{name} {minute} 分钟成交量 {volume:,.0f} 手, "
                     f"为前 {lookback} 分钟均量 {baseline:,.0f} 手的 {ratio:.1f} 倍"),
            detail={
                "minute": minute,
                "volume": round(volume, 2),
                "baseline": round(baseline, 2),
                "ratio": round(ratio, 2),
                "multiple": multiple,
            },
            dedupe=f"minute:{minute}",
        )
