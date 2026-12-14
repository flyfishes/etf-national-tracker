"""内置规则注册"""
from .base import (  # noqa: F401
    Rule, Signal, RULES, register, get_rule_class, rule_types,
)
from . import price_jump, volume_spike, day_extreme  # noqa: F401  触发注册

__all__ = ["Rule", "Signal", "RULES", "register", "get_rule_class", "rule_types"]
