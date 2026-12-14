"""规则基类 / 注册表

新增规则只需:
1. 在 rules/ 下新建模块, 继承 Rule, 设置 type/name/param_schema, 实现 evaluate;
2. 用 @register 装饰, 并在 rules/__init__.py 中 import。
Web 端即可按 type 动态创建/删除规则实例 (参数存 monitor_rule.params)。
"""
from dataclasses import dataclass, field


@dataclass
class Signal:
    """规则命中结果"""
    title: str
    message: str = ""
    detail: dict = field(default_factory=dict)
    level: str = ""           # 留空则用规则实例配置的级别
    dedupe: str = ""          # 同一规则+指数下, 相同去重键不重复告警


class Rule:
    type = ""
    name = ""
    description = ""
    # 参数说明, 供前端生成表单提示: [{"key","label","default","step"}]
    param_schema = []

    def __init__(self, rule_id=None, name=None, params=None, level="warn",
                 cooldown_sec=300):
        self.id = rule_id
        self.name = name or self.name
        self.params = params if isinstance(params, dict) else {}
        self.level = level or "warn"
        self.cooldown_sec = max(int(cooldown_sec or 0), 0)

    @classmethod
    def from_row(cls, row):
        return cls(
            rule_id=row.get("id"),
            name=row.get("name"),
            params=row.get("params"),
            level=row.get("level"),
            cooldown_sec=row.get("cooldown_sec"),
        )

    # ─── 参数读取 ────────────────────────────────────────────
    def num(self, key, default):
        try:
            return float(self.params.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    def evaluate(self, ctx):
        """ctx: {quote, state, tick, now}; 命中返回 Signal, 否则 None"""
        raise NotImplementedError


RULES = {}


def register(cls):
    RULES[cls.type] = cls
    return cls


def get_rule_class(rule_type):
    return RULES.get(rule_type)


def rule_types():
    """规则类型元数据 (前端动态渲染)"""
    return [{
        "type": cls.type,
        "name": cls.name,
        "description": cls.description,
        "param_schema": cls.param_schema,
    } for cls in RULES.values()]
