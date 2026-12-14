"""热门指数实时监控模块

- feed       行情抓取 (腾讯快照/分钟K, 新浪回退)
- state      单指数滑动窗口与分钟量能状态
- rules      异动规则 (注册表 + 内置规则)
- store      数据库访问
- notifier   Webhook 推送 (HMAC 签名 / 重试 / 限流)
- engine     轮询引擎 (交易时段判断 / 热加载 / 冷却去重)
- api        页面与 API
"""
