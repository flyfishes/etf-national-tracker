"""
ETF 资金流看板 — 全市场 ETF 份额 / 行情采集

数据来源:
- 沪市份额: 上交所官方接口 (按日期批量返回全市场, 可回填历史)
- 深市份额: 深交所 ETF 基金规模报表 (可回填历史, 日度累积)
- 全市场行情: 东方财富 clist 批量报价 (直连/代理池多通道, 被拦截时新浪批量兜底)
- 基金元数据: 新浪基金概况 (业绩比较基准 / 管理人 / 成立日期)

用法:
    python flow_collector.py                 # 每日增量: 行情快照 + 份额快照 + 补全新代码元数据
    python flow_collector.py --init          # 首次初始化: 额外回填近 3 年沪市份额
    python flow_collector.py --init --years 2
    python flow_collector.py --init --skip-backfill   # 只采快照和元数据
    python flow_collector.py --backfill-quotes        # 回填近 3 年日线行情 (新浪)
    python flow_collector.py --backfill-sz-shares     # 回填近 3 年深市份额 (深交所基金规模)
"""
import os
import re
import sys
import time
import json
import random
import argparse
import hashlib
import threading
from datetime import datetime, date, timedelta
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import urllib3
import psycopg2
from psycopg2.extras import execute_values

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import DB_CONFIG
from daily_collector import fetch_sse_shares

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
SCHEMA_FILE = os.path.join(PROJECT_ROOT, "flow_schema.sql")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
# 反爬: 多 UA 轮换, 降低单一指纹被识别的概率
UA_LIST = (
    UA,
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0 Safari/537.36 Edg/119.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
)
EM_REFERER = "https://quote.eastmoney.com/"
SZSE_REFERER = "https://www.szse.cn/"
SINA_REFERER = "https://stock.finance.sina.com.cn/"

REQUEST_TIMEOUT = 30
RETRY = 3
SLEEP = 0.8


# ─── 基准指数识别规则 (按特异性从高到低) ─────────────────────
BENCHMARK_RULES = [
    ("沪深300", "CSI300", "沪深300"),
    ("中证A500", "CSI_A500", "中证A500"),
    ("中证A50", "CSI_A50", "中证A50"),
    ("中证500", "CSI500", "中证500"),
    ("中证1000", "CSI1000", "中证1000"),
    ("中证2000", "CSI2000", "中证2000"),
    ("中证800", "CSI800", "中证800"),
    ("中证100", "CSI100", "中证100"),
    ("上证50", "SSE50", "上证50"),
    ("上证180", "SSE180", "上证180"),
    ("上证380", "SSE380", "上证380"),
    ("科创50", "STAR50", "科创50"),
    ("科创100", "STAR100", "科创100"),
    ("科创综指", "STAR_COMP", "科创综指"),
    ("创业板50", "CYB50", "创业板50"),
    ("创业板", "CYB", "创业板指"),
    ("深证100", "SZ100", "深证100"),
    ("深证成指", "SZ_COMP", "深证成指"),
    ("北证50", "BSE50", "北证50"),
    ("双创50", "SC50", "双创50"),
    ("恒生科技", "HSTECH", "恒生科技"),
    ("恒生指数", "HSI", "恒生指数"),
    ("恒生", "HSI", "恒生指数"),
    ("港股通", "HK_CONNECT", "港股通"),
    ("纳斯达克100", "NDX100", "纳斯达克100"),
    ("纳指", "NDX100", "纳斯达克100"),
    ("标普500", "SPX500", "标普500"),
    ("道琼斯", "DJI", "道琼斯"),
    ("日经225", "N225", "日经225"),
    ("日经", "N225", "日经225"),
    ("德国DAX", "DAX", "德国DAX"),
    ("法国CAC", "CAC40", "法国CAC40"),
    ("黄金", "GOLD", "黄金"),
    ("上海金", "GOLD", "黄金"),
    ("白银", "SILVER", "白银"),
    ("原油", "OIL", "原油"),
    ("中证全债", "BOND", "中证全债"),
    ("国债", "BOND", "国债"),
    ("政金债", "POLICY_BOND", "政金债"),
    ("转债", "CB", "中证转债"),
    ("短融", "SHORT_BOND", "短融"),
    ("货币", "MONEY", "货币"),
    ("红利低波", "DIV_LOWVOL", "红利低波"),
    ("红利", "DIVIDEND", "红利"),
    ("医药", "MED", "医药"),
    ("医疗", "MED", "医疗"),
    ("证券", "BROKER", "证券"),
    ("券商", "BROKER", "券商"),
    ("半导体", "SEMI", "半导体"),
    ("芯片", "CHIP", "芯片"),
    ("军工", "MILITARY", "军工"),
    ("新能源", "NEW_ENERGY", "新能源"),
    ("光伏", "PV", "光伏"),
    ("电池", "BATTERY", "电池"),
    ("银行", "BANK", "银行"),
    ("消费", "CONSUMER", "消费"),
    ("白酒", "LIQUOR", "白酒"),
    ("食品饮料", "FOOD", "食品饮料"),
    ("人工智能", "AI", "人工智能"),
    ("机器人", "ROBOT", "机器人"),
    ("云计算", "CLOUD", "云计算"),
    ("通信", "TELECOM", "通信"),
    ("科技", "TECH", "科技"),
    ("央企", "SOE", "央企"),
    ("国企", "SOE", "国企"),
    ("碳中和", "CARBON", "碳中和"),
    ("ESG", "ESG", "ESG"),
    ("MSCI", "MSCI", "MSCI"),
]

T0_KEYWORDS = (
    "港股", "恒生", "恒指", "纳指", "纳斯达克", "标普", "道琼斯", "日经",
    "德国", "法国", "海外", "QDII", "H股", "美国", "日本", "黄金", "原油",
    "白银", "债", "货币", "短融", "REIT",
)

# ─── 分类规则: 宽基 / 行业 / 主题 / 跨境 / 商品 / 债券 ───────
CATEGORY_BY_BENCHMARK = {
    # 宽基
    "CSI300": "宽基", "CSI_A500": "宽基", "CSI_A50": "宽基", "CSI500": "宽基",
    "CSI1000": "宽基", "CSI2000": "宽基", "CSI800": "宽基", "CSI100": "宽基",
    "SSE50": "宽基", "SSE180": "宽基", "SSE380": "宽基",
    "STAR50": "宽基", "STAR100": "宽基", "STAR_COMP": "宽基",
    "CYB50": "宽基", "CYB": "宽基", "SZ100": "宽基", "SZ_COMP": "宽基",
    "BSE50": "宽基", "SC50": "宽基", "MSCI": "宽基",
    # 跨境
    "HSTECH": "跨境", "HSI": "跨境", "HK_CONNECT": "跨境", "NDX100": "跨境",
    "SPX500": "跨境", "DJI": "跨境", "N225": "跨境", "DAX": "跨境", "CAC40": "跨境",
    # 商品
    "GOLD": "商品", "SILVER": "商品", "OIL": "商品",
    # 债券
    "BOND": "债券", "POLICY_BOND": "债券", "CB": "债券", "SHORT_BOND": "债券",
    "MONEY": "债券",
}

CATEGORY_KEYWORDS = [
    ("债券", ("债", "货币", "现金", "短融", "存单")),
    ("商品", ("黄金", "白银", "原油", "豆粕", "白糖", "商品", "能源化工", "饲料")),
    ("跨境", ("港股", "恒生", "恒指", "H股", "纳指", "纳斯达克", "标普", "道琼斯",
              "日经", "德国", "法国", "海外", "全球", "美国", "日本", "亚太",
              "东南亚", "沙特", "越南", "印度", "QDII", "中概")),
    ("宽基", ("沪深300", "中证A500", "中证A50", "中证500", "中证1000", "中证2000",
              "中证800", "中证100", "上证50", "上证180", "上证380", "科创50",
              "科创100", "科创综指", "创业板50", "创业板", "深证100", "深证成指",
              "北证50", "双创50", "中证全指", "MSCI")),
    ("行业", ("医药", "医疗", "生物", "证券", "券商", "半导体", "芯片", "军工",
              "新能源", "光伏", "电池", "银行", "消费", "白酒", "食品", "饮料",
              "煤炭", "钢铁", "化工", "有色", "地产", "农业", "养殖", "家电",
              "汽车", "机械", "建材", "电力", "环保", "游戏", "传媒", "旅游",
              "保险", "通信", "石油")),
    ("主题", ("红利", "科技", "人工智能", "机器人", "云计算", "央企", "国企",
              "碳中和", "低碳", "ESG", "成长", "价值", "质量", "策略", "龙头",
              "创新", "数字经济", "信创", "大数据", "航天", "卫星", "低空")),
]


def infer_category(name, benchmark_code):
    """按跟踪基准优先、名称关键词兜底推断分类"""
    cat = CATEGORY_BY_BENCHMARK.get(benchmark_code or "")
    if cat:
        return cat
    text = name or ""
    for cat, kws in CATEGORY_KEYWORDS:
        if any(k in text for k in kws):
            return cat
    return "其他"


def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


# ─── 基础工具 ────────────────────────────────────────────────

def get_db_conn():
    return psycopg2.connect(**DB_CONFIG)


def ensure_schema(conn):
    with open(SCHEMA_FILE, "r", encoding="utf-8") as f:
        sql = f.read()
    cur = conn.cursor()
    cur.execute(sql)
    conn.commit()


CODE_RE = re.compile(r"^\d{6}$")
TAG_RE = re.compile(r"<[^>]+>")


def clean_text(v, limit=80):
    """去除 HTML 标签/实体并截断 (深交所名称字段含 <a> 标签)"""
    s = TAG_RE.sub("", str(v or ""))
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&")
          .replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"'))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def clean_code(code):
    """从原始值中提取 6 位数字代码 (深交所部分字段为 <a href=...>159001</a>)"""
    s = str(code or "").strip()
    if CODE_RE.match(s):
        return s
    m = re.search(r"(?<!\d)(\d{6})(?!\d)", s)
    if m:
        return m.group(1)
    if s:
        log("  跳过非标准代码: %r" % s[:40])
    return None


def _num(v):
    """把东财/交易所的数值字段转成 float, '-' 或空返回 None"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "")
    if not s or s in ("-", "--", "null", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


# 代理运行时评分: 成功优先、连续失败熔断 (免费代理存活时间短)
_proxy_stat = {}
_host_fail = {}
PROXY_DEAD_COOLDOWN = 600   # 连续失败后冷却秒数
PROXY_FAIL_LIMIT = 2        # 连续失败多少次判定为不可用
HOST_BLOCK_AFTER = 3        # 直连连续失败多少次后本次运行跳过直连


def _proxy_ok(p):
    st = _proxy_stat.setdefault(p, {"ok": 0, "fail": 0, "dead_until": 0})
    st["ok"] += 1
    st["fail"] = 0


def _proxy_fail(p):
    st = _proxy_stat.setdefault(p, {"ok": 0, "fail": 0, "dead_until": 0})
    st["fail"] += 1
    if st["fail"] >= PROXY_FAIL_LIMIT:
        st["dead_until"] = time.time() + PROXY_DEAD_COOLDOWN


def _pick_proxies(cap=None, n=3):
    """按运行时评分挑代理: 成功过的优先, 冷却中的跳过 (全冷却时回退)"""
    now = time.time()
    cands = _proxy_candidates(cap)
    live = [p for p in cands
            if _proxy_stat.get(p, {}).get("dead_until", 0) <= now]
    if not live:
        live = cands
    random.shuffle(live)
    live.sort(key=lambda p: (-_proxy_stat.get(p, {}).get("ok", 0),
                             _proxy_stat.get(p, {}).get("fail", 0)))
    return live[:n]


def _transport_chain(url):
    """请求通道: 直连 -> 系统代理 -> 目标站点可用的代理 (应对封 IP / 反爬)

    直连连续失败 HOST_BLOCK_AFTER 次后, 本次运行内跳过直连/系统代理通道
    (如深交所对本机网络级封禁), 避免每页都白等。
    """
    host = urlparse(url).netloc
    chain = []
    if _host_fail.get(host, 0) < HOST_BLOCK_AFTER:
        chain.append({"name": "直连", "proxies": None, "trust_env": False})
        chain.append({"name": "系统代理", "proxies": None, "trust_env": True})
    for p in _pick_proxies(_cap_of(url), 3):
        chain.append({"name": "代理 %s" % p,
                      "proxies": {"http": p, "https": p}, "trust_env": False})
    if not chain:
        chain.append({"name": "直连", "proxies": None, "trust_env": False})
    return chain


def _fetch_once(url, headers, timeout, proxies=None, trust_env=False):
    """单次请求, 带硬超时

    socks 代理握手偶尔不遵守 requests 的 timeout, 用线程 join 兜底;
    超时直接放弃该连接 (不 close, 避免阻塞在连接池锁上), 防止卡死采集流程。
    """
    session = requests.Session()
    session.trust_env = trust_env
    if proxies:
        session.proxies = proxies
    box = {}

    def run():
        try:
            box["r"] = session.get(url, headers=headers, timeout=timeout, verify=False)
        except Exception as exc:
            box["e"] = exc

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout + 3)
    if th.is_alive():
        raise TimeoutError("request timeout after %ss" % (timeout + 3))
    session.close()
    if "e" in box:
        raise box["e"]
    return box["r"]


def _get(url, headers, timeout=REQUEST_TIMEOUT):
    """逐级兜底请求: 直连 -> 系统代理 -> 目标站点可用的代理

    每次重试重新挑选代理, 并按结果更新代理评分 (成功优先, 连续失败冷却)。
    """
    host = urlparse(url).netloc
    last = None
    for attempt in range(RETRY + 1):
        for ch in _transport_chain(url):
            try:
                # 代理通道用短超时, 避免个别死代理拖慢整轮
                r = _fetch_once(url, headers,
                                min(timeout, PROXY_TEST_TIMEOUT + 8)
                                if ch["proxies"] else timeout,
                                ch["proxies"], ch["trust_env"])
                if ch["proxies"]:
                    _proxy_ok(ch["proxies"]["http"])
                return r
            except Exception as e:
                if ch["proxies"]:
                    _proxy_fail(ch["proxies"]["http"])
                elif not ch["trust_env"]:
                    _host_fail[host] = _host_fail.get(host, 0) + 1
                last = e
        time.sleep(2 + attempt * 3 + random.random())
    raise last


def normalize_benchmark(raw, name=""):
    """从业绩比较基准/基金名称推断 (code, 中文名)"""
    for text in (raw or "", name or ""):
        if not text:
            continue
        for kw, code, disp in BENCHMARK_RULES:
            if kw in text:
                return code, disp
    seg = re.split(r"[×+＋]|收益率|业绩比较基准", raw or "")[0].strip(" （）()：:")
    if seg:
        seg = seg[:60]
        return "X" + hashlib.md5(seg.encode("utf-8")).hexdigest()[:8], seg
    return "OTHER", "其他"


def is_t0(name):
    return any(k in (name or "") for k in T0_KEYWORDS)


def exchange_of(code):
    return "SH" if code.startswith("5") else "SZ"


# ─── 行情: 东方财富全市场 clist (多通道 + 代理池 + 新浪兜底) ──

EM_QUOTE_URL = (
    "{scheme}://push2.eastmoney.com/api/qt/clist/get?"
    "pn={page}&pz=100&po=0&np=1&fltt=2&invt=2&fid=f12"
    "&fs=b:MK0021,b:MK0022,b:MK0023,b:MK0024"
    "&fields=f2,f3,f6,f12,f14,f18"
)
SINA_HQ_URL = "https://hq.sinajs.cn/list={codes}"
SINA_BATCH = 800           # 新浪批量行情单次代码数
CHANNEL_MAX_FAILS = 2      # 通道连续失败页数, 超过则本次运行内停用

PROXY_SOURCE_URLS = (
    "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/"
    "proxies/protocols/http/data.txt",
    "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/"
    "proxies/protocols/socks5/data.txt",
    "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/"
    "proxies/protocols/socks4/data.txt",
)
PROXY_TEST_TIMEOUT = 6      # 单个代理实测超时
PROXY_CACHE_FILE = os.path.join(PROJECT_ROOT, ".flow_proxy_pool.json")
PROXY_CACHE_AGE = 12 * 3600  # 实测结果默认 12 小时内复用, 可用 FLOW_PROXY_CACHE_HOURS 覆盖
PROXY_TARGETS = {
    "em": {
        "url": EM_QUOTE_URL.format(scheme="https", page=1).replace("pz=100", "pz=1"),
        "referer": "https://quote.eastmoney.com/",
    },
    "szse": {
        "url": ("https://www.szse.cn/api/report/ShowReport/data?"
                "SHOWTYPE=JSON&CATALOGID=1945&TABKEY=tab1&PAGENO=1"),
        "referer": SZSE_REFERER,
    },
}
_proxy_list = None
_proxy_pool = None
_proxy_pool_logged = False


def _load_proxy_list():
    """显式代理: FLOW_PROXY_URLS(逗号分隔) 或 FLOW_PROXY_FILE(每行一个)

    代理格式 host:port 或 http://host:port; 未配置时返回空列表。
    """
    global _proxy_list
    if _proxy_list is not None:
        return _proxy_list
    raw = []
    urls = os.environ.get("FLOW_PROXY_URLS", "")
    if urls:
        raw += [x.strip() for x in urls.split(",") if x.strip()]
    path = os.environ.get("FLOW_PROXY_FILE", "")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            raw += [ln.strip() for ln in f
                    if ln.strip() and not ln.strip().startswith("#")]
    proxies = []
    for p in raw:
        if "://" not in p:
            p = "http://" + p
        if p not in proxies:
            proxies.append(p)
    _proxy_list = proxies
    return _proxy_list


def _proxy_cache_load():
    """返回 (代理池, 缓存时间戳); 文件不存在/损坏时返回 ([], 0)"""
    try:
        with open(PROXY_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("pool") or [], float(data.get("ts") or 0)
    except Exception:
        return [], 0


def _proxy_cache_save(pool):
    try:
        with open(PROXY_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "pool": pool}, f)
    except Exception as e:
        log("代理池缓存写入失败: %s" % type(e).__name__)


def _proxy_probe(p):
    """单个代理实测: 分别验证能否取到东财行情 / 深交所报表"""
    caps = []
    for cap, spec in PROXY_TARGETS.items():
        try:
            r = _fetch_once(spec["url"],
                            {"User-Agent": random.choice(UA_LIST),
                             "Referer": spec["referer"]},
                            PROXY_TEST_TIMEOUT, {"http": p, "https": p}, False)
            if cap == "em":
                ok = bool((r.json().get("data") or {}).get("diff"))
            else:
                tabs = r.json() or []
                ok = bool(tabs and tabs[0].get("data"))
            if ok:
                caps.append(cap)
        except Exception:
            pass
    return {"url": p, "caps": caps} if caps else None


def _proxy_cache_ttl():
    """代理池缓存有效期(秒): 环境变量 FLOW_PROXY_CACHE_HOURS, 非法值回退 PROXY_CACHE_AGE"""
    raw = os.environ.get("FLOW_PROXY_CACHE_HOURS", "").strip()
    if raw:
        try:
            hours = float(raw)
            if hours > 0:
                return hours * 3600
        except ValueError:
            pass
    return PROXY_CACHE_AGE


def _refresh_proxy_pool(force=False, ttl=None):
    """实时拉取最新免费代理并实测 (参考 proxy_manager.py 的加载+校验逻辑)

    FLOW_PROXY_AUTO=0 可关闭; FLOW_PROXY_SAMPLE 抽样数(默认 200);
    FLOW_PROXY_MAX 每目标保留数(默认 10); FLOW_PROXY_WORKERS 并发(默认 40)。
    实测结果写 PROXY_CACHE_FILE 缓存 12 小时 (FLOW_PROXY_CACHE_HOURS 可调, ttl 参数可覆盖),
    缓存过期自动重新拉取; FLOW_PROXY_REFRESH=1 强制刷新。
    """
    global _proxy_pool, _proxy_pool_logged
    if _proxy_pool:
        return _proxy_pool
    if os.environ.get("FLOW_PROXY_REFRESH", "") in ("1", "true", "yes"):
        force = True
    ttl = _proxy_cache_ttl() if ttl is None else ttl
    cached, ts = _proxy_cache_load()
    age = (time.time() - ts) if ts else None
    fresh = bool(cached) and age is not None and age < ttl
    if cached and fresh and not force:
        _proxy_pool = cached
        if not _proxy_pool_logged:
            log("代理池: 复用缓存 %d 只 (%.1f 小时前实测, 有效期 %.1f 小时)"
                % (len(cached), age / 3600.0, ttl / 3600.0))
            _proxy_pool_logged = True
        return _proxy_pool
    if cached and not fresh and not force:
        if os.environ.get("FLOW_PROXY_AUTO", "1") not in ("1", "true", "yes"):
            _proxy_pool = cached
            return _proxy_pool
        log("代理池: 缓存已过期 (%.1f 小时前实测, 有效期 %.1f 小时), 重新拉取"
            % ((age or 0) / 3600.0, ttl / 3600.0))
    if os.environ.get("FLOW_PROXY_AUTO", "1") not in ("1", "true", "yes"):
        _proxy_pool = cached
        return _proxy_pool

    raw = []
    for src in PROXY_SOURCE_URLS:
        try:
            r = _get_direct(src, {"User-Agent": UA}, timeout=20)
            raw += r.text.split()
        except Exception as e:
            log("代理源拉取失败 (%s): %s" % (src.split("/")[-1], type(e).__name__))
    proxies = []
    for p in raw:
        p = p if "://" in p else "http://" + p
        if p not in proxies:
            proxies.append(p)
    if not proxies:
        log("代理池: 代理源为空, 仅走直连")
        _proxy_pool = cached
        return _proxy_pool

    sample_n = min(len(proxies), int(os.environ.get("FLOW_PROXY_SAMPLE", "200")))
    keep = int(os.environ.get("FLOW_PROXY_MAX", "6"))
    workers = int(os.environ.get("FLOW_PROXY_WORKERS", "40"))
    found = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for res in pool.map(_proxy_probe, random.sample(proxies, sample_n)):
            if res:
                found.append(res)
    found.sort(key=lambda x: -len(x["caps"]))
    pool = found[:keep * 2]
    log("代理池: 候选 %d 只, 实测可用 %d 只 (东财 %d / 深交所 %d)" % (
        sample_n, len(pool),
        sum(1 for x in pool if "em" in x["caps"]),
        sum(1 for x in pool if "szse" in x["caps"])))
    if pool:
        _proxy_cache_save(pool)
        _proxy_pool = pool
    else:
        _proxy_pool = cached
    return _proxy_pool


def _proxy_candidates(cap=None):
    """可用代理: 显式配置优先, 否则用实时代理池; cap 按目标站点筛选"""
    explicit = _load_proxy_list()
    if explicit:
        return explicit
    return [x["url"] for x in _refresh_proxy_pool()
            if not cap or cap in x["caps"]]


def _cap_of(url):
    if "szse.cn" in url:
        return "szse"
    if "eastmoney.com" in url:
        return "em"
    return None


def _quote_channels():
    """行情请求通道: 直连 https -> 直连 http -> 东财可用的代理"""
    chans = [
        {"name": "直连https", "proxies": None, "scheme": "https"},
        {"name": "直连http", "proxies": None, "scheme": "http"},
    ]
    for p in _proxy_candidates("em"):
        chans.append({"name": "代理 %s" % p, "proxies": {"http": p, "https": p},
                      "scheme": "https"})
    return chans


def _request_page(channel, page, headers):
    """按指定通道请求一页行情 (独立 session, 不走系统代理)"""
    url = EM_QUOTE_URL.format(scheme=channel["scheme"], page=page)
    timeout = PROXY_TEST_TIMEOUT + 6 if channel["proxies"] else REQUEST_TIMEOUT
    return _fetch_once(url, headers, timeout, channel["proxies"], False)


def fetch_em_quotes():
    """返回 {code: {name, close, pct_chg, amount}}

    反爬处理: 每页在可用通道间轮换 (直连https/直连http/代理池), 失败通道
    连续失败 CHANNEL_MAX_FAILS 页后本次运行停用; UA 随机轮换。
    """
    headers = {
        "Referer": "https://quote.eastmoney.com/center/gridlist.html",
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    channels = _quote_channels()
    fails = {c["name"]: 0 for c in channels}
    out = {}
    page = 1
    while page <= 40:
        items = None
        total = 0
        for ch in channels:
            if fails[ch["name"]] >= CHANNEL_MAX_FAILS:
                continue
            for attempt in range(2):
                h = dict(headers)
                h["User-Agent"] = random.choice(UA_LIST)
                try:
                    r = _request_page(ch, page, h)
                    data = r.json().get("data") or {}
                    items = data.get("diff") or []
                    total = data.get("total") or 0
                    break
                except Exception as e:
                    if attempt == 1:
                        fails[ch["name"]] += 1
                        log("  行情通道 %s 第 %d 页失败: %s" % (
                            ch["name"], page, type(e).__name__))
                    time.sleep(0.5 + attempt + random.random())
            if items is not None:
                break
        if items is None:
            log("  行情第 %d 页所有通道失败, 停止抓取" % page)
            break
        if not items:
            break
        for it in items:
            code = clean_code(it.get("f12"))
            if not code:
                continue
            out[code] = {
                "name": it.get("f14") or "",
                "close": _num(it.get("f2")),
                "pct_chg": _num(it.get("f3")),
                "amount": _num(it.get("f6")),
            }
        if len(out) >= total:
            break
        page += 1
        time.sleep(SLEEP + random.random() * 0.6)
    log("东财行情: %d 只" % len(out))
    return out


def fetch_sina_quotes(codes):
    """新浪批量行情兜底: 返回 {code: {name, close, pct_chg, amount}}

    字段: 名称,今开,昨收,现价,最高,最低,买一,卖一,成交量(股),成交额(元),...
    """
    out = {}
    codes = list(codes)
    for start in range(0, len(codes), SINA_BATCH):
        batch = codes[start:start + SINA_BATCH]
        symbols = ",".join(("sh" if exchange_of(c) == "SH" else "sz") + c
                           for c in batch)
        try:
            r = _get_direct(SINA_HQ_URL.format(codes=symbols),
                            {"User-Agent": UA,
                             "Referer": "https://finance.sina.com.cn/"})
            text = r.content.decode("gbk", errors="replace")
        except Exception as e:
            log("  新浪行情第 %d 批失败: %s" % (start // SINA_BATCH + 1,
                                          type(e).__name__))
            continue
        for line in text.splitlines():
            m = re.match(r'var hq_str_(?:sh|sz)(\d{6})="([^"]*)"', line.strip())
            if not m:
                continue
            code, body = m.group(1), m.group(2)
            parts = body.split(",")
            if len(parts) < 10 or not parts[0]:
                continue
            close = _num(parts[3])
            prev = _num(parts[2])
            if close is None:
                continue
            pct = ((close - prev) / prev * 100) if (prev) else None
            out[code] = {
                "name": clean_text(parts[0]),
                "close": close,
                "pct_chg": pct,
                "amount": _num(parts[9]),
            }
        time.sleep(SLEEP)
    log("新浪行情兜底: %d 只" % len(out))
    return out


# ─── 份额: 深交所 ETF 列表 ──────────────────────────────────

SZSE_DAILY_URL = ("https://www.szse.cn/api/report/ShowReport/data?"
                  "SHOWTYPE=JSON&CATALOGID=1945&TABKEY=tab1&PAGENO=%d")
SZSE_WORKERS = 6


def _parse_szse_tab(tab, out):
    for row in tab.get("data") or []:
        code = clean_code(row.get("sys_key"))
        share = _num(row.get("dqgm"))
        if not code or share is None:
            continue
        out[code] = {
            "name": clean_text(row.get("kzjcurl")),
            "share": share * 10000,   # 万份 -> 份
            "manager": clean_text(row.get("glrmc")),
        }


def fetch_szse_shares():
    """返回 {code: {name, share, manager}}; 当前快照 (多页并发, 走代理通道)"""
    headers = {"User-Agent": UA, "Referer": SZSE_REFERER}
    try:
        first = _get(SZSE_DAILY_URL % 1, headers).json()[0]
    except Exception as e:
        log("深交所第 1 页失败: %s" % e)
        log("深交所份额: 0 只")
        return {}
    pagecount = min(int((first.get("metadata") or {}).get("pagecount") or 1), 200)
    out = {}
    _parse_szse_tab(first, out)

    def load(page):
        try:
            return _get(SZSE_DAILY_URL % page, headers).json()[0]
        except Exception as e:
            log("深交所第 %d 页失败: %s" % (page, e))
            return None

    if pagecount > 1:
        with ThreadPoolExecutor(max_workers=SZSE_WORKERS) as pool:
            for tab in pool.map(load, range(2, pagecount + 1)):
                if tab:
                    _parse_szse_tab(tab, out)
    log("深交所份额: %d 只" % len(out))
    return out


def fetch_sse_shares_for_latest():
    """探测最近 8 天, 取上交所已发布的最新份额"""
    today = date.today()
    for back in range(0, 8):
        d = today - timedelta(days=back)
        rows = fetch_sse_shares(d.strftime("%Y%m%d"))
        if rows:
            shares = {}
            for it in rows:
                code = clean_code(it.get("SEC_CODE"))
                share = _num(it.get("TOT_VOL"))
                if code and share is not None:
                    shares[code] = share * 10000
            if shares:
                log("上交所份额: %s, %d 只" % (d.isoformat(), len(shares)))
                return d, shares
    log("上交所份额: 最近 8 天均无数据")
    return None, {}


def latest_trading_date(conn):
    """上一个交易日 (不含今天)"""
    cur = conn.cursor()
    cur.execute("SELECT MAX(trade_date) FROM index_valuation WHERE trade_date < CURRENT_DATE")
    row = cur.fetchone()
    if row and row[0]:
        return row[0]
    d = date.today() - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


# ─── 元数据: 新浪基金概况 ────────────────────────────────────

def fetch_sina_meta(code):
    url = ("https://stock.finance.sina.com.cn/fundInfo/api/openapi.php/"
           "FundPageInfoService.tabjjgk?symbol=%s" % code)
    try:
        r = _get(url, {"User-Agent": UA, "Referer": SINA_REFERER}, timeout=12)
        d = (r.json().get("result") or {}).get("data") or {}
        if not isinstance(d, dict):
            return None
        raw = d.get("bjjz") or ""
        name = d.get("jjjc") or ""
        code_bm, name_bm = normalize_benchmark(raw, "")
        clrq = _parse_date(d.get("clrq"))
        return {
            "code": code,
            "fund_type": d.get("NewType2Name") or d.get("Type2Name") or "",
            "manager": d.get("glr") or "",
            "list_date": clrq,
            "benchmark_code": code_bm,
            "benchmark_name": name_bm,
        }
    except Exception:
        return None


def _parse_date(v):
    if not v:
        return None
    m = re.match(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(v).strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def refresh_metadata(conn, only_missing=True, workers=5):
    cur = conn.cursor()
    if only_missing:
        cur.execute("""
            SELECT ts_code FROM flow_etf_info
            WHERE manager IS NULL OR benchmark_code IS NULL OR benchmark_code IN ('OTHER', '')
            ORDER BY ts_code
        """)
    else:
        cur.execute("SELECT ts_code FROM flow_etf_info ORDER BY ts_code")
    codes = [r[0] for r in cur.fetchall()]
    if not codes:
        log("元数据: 无需更新")
        return
    log("元数据: 待抓取 %d 只" % len(codes))
    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_sina_meta, c): c for c in codes}
        done = 0
        for fut in as_completed(futures):
            done += 1
            try:
                meta = fut.result()
            except Exception:
                meta = None
            if meta:
                results.append(meta)
            if done % 200 == 0:
                log("  元数据进度 %d/%d" % (done, len(codes)))
    if not results:
        log("元数据: 未获取到有效数据")
        return
    rows = [(
        m["code"], clean_text(m["fund_type"], 40), clean_text(m["manager"], 80),
        m["list_date"], m["benchmark_code"], clean_text(m["benchmark_name"], 80),
    ) for m in results]
    execute_values(cur, """
        UPDATE flow_etf_info AS f SET
            fund_type = COALESCE(NULLIF(v.fund_type, ''), f.fund_type),
            manager = COALESCE(NULLIF(v.manager, ''), f.manager),
            list_date = COALESCE(v.list_date, f.list_date),
            benchmark_code = COALESCE(NULLIF(v.benchmark_code, ''), f.benchmark_code),
            benchmark_name = COALESCE(NULLIF(v.benchmark_name, ''), f.benchmark_name),
            updated_at = NOW()
        FROM (VALUES %s) AS v(code, fund_type, manager, list_date, benchmark_code, benchmark_name)
        WHERE f.ts_code = v.code
    """, rows, page_size=200)
    conn.commit()
    log("元数据: 已更新 %d 只" % len(results))


# ─── 分类回填 ────────────────────────────────────────────────

def refresh_categories(conn):
    """按名称 + 跟踪基准重新推断全部 ETF 分类"""
    cur = conn.cursor()
    cur.execute("SELECT ts_code, name, benchmark_code FROM flow_etf_info")
    rows = [(code, infer_category(name, bm)) for code, name, bm in cur.fetchall()]
    if not rows:
        return
    execute_values(cur, """
        UPDATE flow_etf_info AS f SET category = v.category
        FROM (VALUES %s) AS v(code, category)
        WHERE f.ts_code = v.code
    """, rows, page_size=500)
    conn.commit()
    log("分类: 已更新 %d 只" % len(rows))


# ─── 快照采集 ────────────────────────────────────────────────

def collect_snapshot(conn):
    now = datetime.now()
    quotes = fetch_em_quotes()
    sse_date, sse_shares = fetch_sse_shares_for_latest()
    szse_date = latest_trading_date(conn)
    szse_shares = fetch_szse_shares()

    # 行情兜底: 东财反爬拦截时, 用新浪批量行情补齐缺失代码
    cur0 = conn.cursor()
    cur0.execute("SELECT ts_code FROM flow_etf_info")
    known_codes = {r[0] for r in cur0.fetchall()}
    cur0.close()
    conn.commit()   # 结束只读事务, 避免抓取期间持有表锁
    expected_codes = known_codes | set(sse_shares) | set(szse_shares) | set(quotes)
    if expected_codes and len(quotes) < len(expected_codes) * 0.8:
        missing = [c for c in expected_codes if c not in quotes]
        log("东财行情覆盖不足 (%d/%d), 新浪补齐 %d 只" % (
            len(quotes), len(expected_codes), len(missing)))
        quotes.update(fetch_sina_quotes(missing))

    # 1) ETF 基础信息 (先用名称启发式, 后续由新浪元数据覆盖)
    info_rows = {}
    for code, q in quotes.items():
        name = clean_text(q["name"]) or code
        bm_code, bm_name = normalize_benchmark("", name)
        info_rows[code] = (code, name, exchange_of(code), is_t0(name), bm_code, bm_name,
                           infer_category(name, bm_code))
    for code, s in szse_shares.items():
        if code in info_rows:
            continue
        name = clean_text(s["name"]) or code
        bm_code, bm_name = normalize_benchmark("", name)
        info_rows[code] = (code, name, "SZ", is_t0(name), bm_code, bm_name,
                           infer_category(name, bm_code))
    for code in sse_shares:
        if code in info_rows:
            continue
        bm_code, bm_name = normalize_benchmark("", "")
        info_rows[code] = (code, code, "SH", False, bm_code, bm_name,
                           infer_category(code, bm_code))

    cur = conn.cursor()
    execute_values(cur, """
        INSERT INTO flow_etf_info
            (ts_code, name, exchange, is_t0, benchmark_code, benchmark_name, category)
        VALUES %s
        ON CONFLICT (ts_code) DO UPDATE SET
            name = EXCLUDED.name,
            exchange = EXCLUDED.exchange,
            is_t0 = EXCLUDED.is_t0,
            updated_at = NOW()
    """, list(info_rows.values()), page_size=500)
    conn.commit()
    log("基础信息: %d 只" % len(info_rows))

    # 2) 份额
    share_rows = []
    if sse_date:
        share_rows += [(c, sse_date, s) for c, s in sse_shares.items()]
    if szse_shares:
        share_rows += [(c, szse_date, s["share"]) for c, s in szse_shares.items()]
    if share_rows:
        execute_values(cur, """
            INSERT INTO flow_etf_share (ts_code, trade_date, total_share)
            VALUES %s
            ON CONFLICT (ts_code, trade_date) DO UPDATE
            SET total_share = EXCLUDED.total_share
        """, share_rows, page_size=1000)
        conn.commit()
    log("份额快照: 上交所 %d (%s), 深交所 %d (%s)" % (
        len(sse_shares), sse_date, len(szse_shares), szse_date))

    # 3) 行情快照 (周末跳过)
    if now.weekday() >= 5:
        log("行情快照: 周末, 跳过")
    else:
        quote_rows = []
        for code, q in quotes.items():
            if q["close"] is None:
                continue
            quote_rows.append((code, now.date(), q["close"], q["pct_chg"], q["amount"], q["close"]))
        expected = max(len(expected_codes), len(info_rows))
        if quote_rows and expected and len(quote_rows) < expected * 0.6:
            # 覆盖度保护: 部分快照会把成交额/涨跌家数拉低, 宁可保留上一交易日
            log("行情快照: 覆盖不足 (%d/%d), 跳过当日写入" % (len(quote_rows), expected))
        elif quote_rows:
            execute_values(cur, """
                INSERT INTO flow_etf_quote (ts_code, trade_date, close, pct_chg, amount, iopv)
                VALUES %s
                ON CONFLICT (ts_code, trade_date) DO UPDATE SET
                    close = EXCLUDED.close,
                    pct_chg = EXCLUDED.pct_chg,
                    amount = EXCLUDED.amount,
                    iopv = EXCLUDED.iopv
            """, quote_rows, page_size=1000)
            conn.commit()
        log("行情快照: %s, %d 只" % (now.date(), len(quote_rows)))


# ─── 沪市份额回填 ────────────────────────────────────────────

def backfill_sse_shares(conn, years=3):
    cur = conn.cursor()
    start = date.today() - timedelta(days=365 * years + 15)
    cur.execute("""
        SELECT DISTINCT trade_date FROM index_valuation
        WHERE trade_date >= %s ORDER BY trade_date DESC
    """, (start,))
    calendar = [r[0] for r in cur.fetchall()]
    if not calendar:
        log("回填: 交易日历为空, 跳过")
        return

    cur.execute("""
        SELECT trade_date, COUNT(*) FROM flow_etf_share
        GROUP BY trade_date HAVING COUNT(*) >= 300
    """)
    done = {r[0] for r in cur.fetchall()}
    todo = [d for d in calendar if d not in done]
    log("回填: 日历 %d 天, 已完成 %d 天, 待回填 %d 天" % (len(calendar), len(done), len(todo)))

    ok = 0
    for i, d in enumerate(todo, 1):
        rows = fetch_sse_shares(d.strftime("%Y%m%d"))
        if rows:
            vals = []
            for it in rows:
                code = clean_code(it.get("SEC_CODE"))
                share = _num(it.get("TOT_VOL"))
                if code and share is not None:
                    vals.append((code, d, share * 10000))
            if vals:
                execute_values(cur, """
                    INSERT INTO flow_etf_share (ts_code, trade_date, total_share)
                    VALUES %s
                    ON CONFLICT (ts_code, trade_date) DO UPDATE
                    SET total_share = EXCLUDED.total_share
                """, vals, page_size=1000)
                conn.commit()
                ok += 1
        if i % 20 == 0 or i == len(todo):
            log("  回填进度 %d/%d (成功 %d 天)" % (i, len(todo), ok))
        time.sleep(SLEEP)
    log("回填完成: 成功 %d 天" % ok)


# ─── 历史行情回填 (新浪日线) ─────────────────────────────────

SINA_KLINE_URL = (
    "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?"
    "symbol={sym}&scale=240&ma=no&datalen=1023"
)

_direct_session = None


def _get_direct(url, headers, timeout=20):
    """直连 (不走系统代理)"""
    global _direct_session
    for i in range(RETRY + 1):
        try:
            if _direct_session is None:
                _direct_session = requests.Session()
                _direct_session.trust_env = False
            return _direct_session.get(url, headers=headers,
                                       timeout=timeout, verify=False)
        except Exception as e:
            last = e
            try:
                _direct_session.close()
            except Exception:
                pass
            _direct_session = None
            time.sleep(2 + i * 2 + random.random())
    raise last


def fetch_sina_kline(code, beg_date):
    """新浪历史日线; 单次返回最近 1023 根; 返回 [(date, close)]"""
    sym = ("sh" if exchange_of(code) == "SH" else "sz") + code
    r = _get_direct(SINA_KLINE_URL.format(sym=sym),
                    {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"})
    out = {}
    for line in r.json() or []:
        d = _parse_date(line.get("day"))
        close = _num(line.get("close"))
        if d is not None and close is not None and d >= beg_date:
            out[d] = close
    return sorted(out.items())


def backfill_quotes(conn, years=3, workers=4, min_rows=200):
    """回填全市场 ETF 历史日线, 已有足够行数的代码跳过 (可断点续跑)"""
    cur = conn.cursor()
    beg_date = date.today() - timedelta(days=365 * years + 15)
    cur.execute("""
        SELECT i.ts_code, COUNT(q.trade_date)
        FROM flow_etf_info i
        LEFT JOIN flow_etf_quote q ON q.ts_code = i.ts_code
        GROUP BY i.ts_code
        ORDER BY i.ts_code
    """)
    todo = [r[0] for r in cur.fetchall() if (r[1] or 0) < min_rows]
    log("行情回填: 待回填 %d 只 (每只起始 %s, 已有 >= %d 行跳过)"
        % (len(todo), beg_date.isoformat(), min_rows))
    if not todo:
        return

    def work(code):
        try:
            time.sleep(0.1 + random.random() * 0.2)
            return code, fetch_sina_kline(code, beg_date)
        except Exception:
            return code, None

    ok = fail = done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(work, c) for c in todo]
        for fut in as_completed(futures):
            code, rows = fut.result()
            done += 1
            if not rows:
                fail += 1
            else:
                vals = [(code, d, close, None, None, None)
                        for d, close in rows]
                execute_values(cur, """
                    INSERT INTO flow_etf_quote
                        (ts_code, trade_date, close, pct_chg, amount, iopv)
                    VALUES %s
                    ON CONFLICT (ts_code, trade_date) DO UPDATE SET
                        close = EXCLUDED.close,
                        amount = COALESCE(EXCLUDED.amount, flow_etf_quote.amount)
                """, vals, page_size=500)
                conn.commit()
                ok += 1
            if done % 100 == 0:
                log("  行情回填进度 %d/%d (成功 %d, 失败 %d)" % (done, len(todo), ok, fail))
    log("行情回填完成: 成功 %d 只, 失败 %d 只" % (ok, fail))


# ─── 深市份额回填 (深交所基金规模报表) ──────────────────────

SZSE_SHARE_URL = (
    "https://www.szse.cn/api/report/ShowReport/data?"
    "SHOWTYPE=JSON&CATALOGID=scsj_fund_jjgm&jjlb=ETF"
    "&txtStart={beg}&txtEnd={end}&PAGENO={page}"
)


def fetch_szse_share_page(beg, end, page):
    """深交所 ETF 基金规模报表单页; 返回 ([(date, code, share)], pagecount)"""
    r = _get(SZSE_SHARE_URL.format(beg=beg, end=end, page=page),
             {"User-Agent": UA, "Referer": SZSE_REFERER}, timeout=40)
    tabs = r.json() or []
    if not tabs:
        return [], 0
    tab = tabs[0]
    meta = tab.get("metadata") or {}
    rows = []
    for it in tab.get("data") or []:
        d = _parse_date(it.get("size_date"))
        code = clean_code(it.get("fund_code"))
        size = _num(it.get("current_size"))
        if d is not None and code and size is not None:
            rows.append((d, code, size * 10000))  # current_size 单位: 万份
    return rows, int(meta.get("pagecount") or 0)


def _month_windows(start, end):
    """按自然月切分 [start, end]"""
    cur = date(start.year, start.month, 1)
    while cur <= end:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        yield max(cur, start), min(nxt - timedelta(days=1), end)
        cur = nxt


def backfill_szse_shares(conn, years=3, workers=6):
    """回填深市 ETF 历史份额; 按月分批, 以交易日历判断月份是否已完成 (可断点续跑)"""
    cur = conn.cursor()
    start = date.today() - timedelta(days=365 * years + 15)
    end = date.today()

    # 交易日历 (以上交所行情日期为准) 与已有深市份额日期对比
    cur.execute("""
        SELECT date_trunc('month', trade_date)::date AS m,
               COUNT(DISTINCT trade_date)
        FROM flow_etf_quote WHERE trade_date >= %s GROUP BY m
    """, (start,))
    calendar = {r[0]: r[1] for r in cur.fetchall()}
    cur.execute("""
        SELECT date_trunc('month', s.trade_date)::date AS m,
               COUNT(DISTINCT s.trade_date)
        FROM flow_etf_share s
        JOIN flow_etf_info i ON i.ts_code = s.ts_code AND i.exchange = 'SZ'
        WHERE s.trade_date >= %s GROUP BY m
    """, (start,))
    have = {r[0]: r[1] for r in cur.fetchall()}

    windows = [(b, e) for b, e in _month_windows(start, end)
               if have.get(b, 0) < calendar.get(b, 0)]
    log("深市份额回填: 起始 %s, 待处理 %d 个月" % (start.isoformat(), len(windows)))

    ok = 0
    for b, e in windows:
        beg, end_s = b.isoformat(), e.isoformat()
        try:
            rows, pages = fetch_szse_share_page(beg, end_s, 1)
        except Exception as exc:
            log("  深市份额回填失败 %s~%s: %s" % (beg, end_s, exc))
            continue
        failed_pages = 0
        if pages > 1:
            failed = []
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut2page = {pool.submit(fetch_szse_share_page, beg, end_s, p): p
                            for p in range(2, pages + 1)}
                for fut in as_completed(fut2page):
                    try:
                        part, _ = fut.result()
                        rows.extend(part)
                    except Exception:
                        failed.append(fut2page[fut])
            if failed:
                log("  %s~%s 补抓失败页 %d 页" % (beg, end_s, len(failed)))
                left = []
                with ThreadPoolExecutor(max_workers=min(workers, len(failed))) as pool:
                    fut2page = {pool.submit(fetch_szse_share_page, beg, end_s, p): p
                                for p in failed}
                    for fut in as_completed(fut2page):
                        try:
                            part, _ = fut.result()
                            rows.extend(part)
                        except Exception:
                            left.append(fut2page[fut])
                failed_pages = len(left)
        uniq = {(d, c): s for d, c, s in rows}
        vals = [(c, d, s) for (d, c), s in uniq.items()]
        if vals:
            execute_values(cur, """
                INSERT INTO flow_etf_share (ts_code, trade_date, total_share)
                VALUES %s
                ON CONFLICT (ts_code, trade_date) DO UPDATE
                SET total_share = EXCLUDED.total_share
            """, vals, page_size=1000)
            conn.commit()
        ok += 1
        log("  深市份额 %s~%s: %d 行, %d 页, 失败页 %d"
            % (beg, end_s, len(vals), pages, failed_pages))
    log("深市份额回填完成: 成功 %d 个月" % ok)


# ─── 入口 ────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="ETF 资金流数据采集")
    parser.add_argument("--init", action="store_true", help="初始化: 回填历史份额 + 全量元数据")
    parser.add_argument("--years", type=int, default=3, help="份额回填年数 (默认 3)")
    parser.add_argument("--skip-backfill", action="store_true", help="跳过沪市份额回填")
    parser.add_argument("--skip-meta", action="store_true", help="跳过基金元数据抓取")
    parser.add_argument("--backfill-quotes", action="store_true",
                        help="仅回填历史日线行情 (新浪日线), 完成后退出")
    parser.add_argument("--quote-years", type=int, default=3, help="行情回填年数 (默认 3)")
    parser.add_argument("--quote-workers", type=int, default=4, help="行情回填并发数 (默认 4)")
    parser.add_argument("--backfill-sz-shares", action="store_true",
                        help="仅回填深市历史份额 (深交所基金规模), 完成后退出")
    parser.add_argument("--share-years", type=int, default=3, help="深市份额回填年数 (默认 3)")
    parser.add_argument("--share-workers", type=int, default=6, help="深市份额回填并发数 (默认 6)")
    args = parser.parse_args()

    conn = get_db_conn()
    try:
        ensure_schema(conn)
        log("表结构就绪")
        if args.backfill_quotes:
            refresh_categories(conn)
            backfill_quotes(conn, years=args.quote_years, workers=args.quote_workers)
            return
        if args.backfill_sz_shares:
            backfill_szse_shares(conn, years=args.share_years,
                                 workers=args.share_workers)
            return
        collect_snapshot(conn)
        if not args.skip_meta:
            refresh_metadata(conn, only_missing=not args.init, workers=5 if not args.init else 6)
        refresh_categories(conn)
        if args.init and not args.skip_backfill:
            backfill_sse_shares(conn, years=args.years)
    finally:
        conn.close()
    log("全部完成")


if __name__ == "__main__":
    main()
