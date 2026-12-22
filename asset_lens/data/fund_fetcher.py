"""
Fund data fetcher for asset-lens.
基金数据获取模块 - 获取基金净值、持仓等信息

数据源: AkShare (开源免费，无需注册)
- GitHub: https://github.com/akfamily/akshare
- 文档: https://akshare.akfamily.xyz
"""

import difflib
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ..config import config
from ..utils.http_client import get_session_without_proxy
from .fetchers.base import FetcherCacheMixin

logger = logging.getLogger(__name__)


_SHARE_CLASS_PATTERN = re.compile(r"^(.+?)([ABCDEHITY])$")
_FUND_NAME_NOISE_PATTERN = re.compile(r"\(QDII-LOF\)|QDII-LOF|QDII|LOF")
_FUND_NAME_PUNCT_PATTERN = re.compile(r"[\s\-_·,，、()]")


def _normalize_fund_name(name: str) -> tuple[str, str]:
    """
    归一化基金名称，返回 (去掉份额类别的主名, 份额类别)

    只消掉纯书写差异：全角括号、QDII/LOF 标记、空格标点、“…型证券投资基金”后缀、
    份额类别后缀。措辞不同（“政金债”/“政策性金融债”、“ETF联接”/“ETF发起联接”）
    不属于书写差异，仍需写进 config/fund_stock_codes.json。
    """
    s = str(name).strip().replace("（", "(").replace("）", ")")
    s = _FUND_NAME_NOISE_PATTERN.sub("", s)
    s = _FUND_NAME_PUNCT_PATTERN.sub("", s)
    s = s.replace("型证券投资基金", "").replace("证券投资基金", "")
    m = _SHARE_CLASS_PATTERN.match(s)
    if m:
        return m.group(1), m.group(2)
    return s, ""


@contextmanager
def timeout_context(seconds: float, message: str = "操作超时"):
    """
    超时上下文管理器（基于 SIGALRM / setitimer，仅限 Unix/macOS）

    三点约定：
    1. 只在主线程安装信号处理器。非主线程（线程池 worker、后台任务）装不了
       signal handler，这里降级为"不设超时、照常执行"并留一条 warning，
       而不是让 signal.signal 抛 ValueError 把调用方带崩。
    2. 可嵌套。退出时恢复外层定时器的剩余时间，而不是无条件 alarm(0)，
       否则内层退出会把外层的超时一起清掉。
    3. 用 setitimer 而不是 alarm，支持小数秒。

    Args:
        seconds: 超时秒数（支持小数）
        message: 超时消息
    """
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        logger.warning(
            "timeout_context 在非主线程被调用，SIGALRM 不可用，本次不做超时保护"
        )
        yield
        return

    def _timeout_handler(signum, frame):
        raise TimeoutError(message)

    old_handler = signal.signal(signal.SIGALRM, _timeout_handler)
    # setitimer 返回 (上次剩余秒数, 上次间隔秒数)，据此恢复外层定时器
    prev_remaining, _prev_interval = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        # 先清掉本次定时器，再把外层剩余时间装回去
        signal.setitimer(signal.ITIMER_REAL, 0)
        if prev_remaining > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_remaining)
        signal.signal(signal.SIGALRM, old_handler)


class FundDataFetcher(FetcherCacheMixin):
    # 全量基金列表（fund_open_fund_daily_em）单次约 29s、吃满 CPU，
    # 一次任务里会被搜索多次，因此按进程缓存；失败后短暂冷却，避免重复重试拖死任务。
    _DAILY_TABLE_TTL = 3600
    _DAILY_TABLE_FAIL_COOLDOWN = 120

    def __init__(self, cache_path: Path | None = None):
        self._init_cache(
            cache_path or config.cache_path,
            default_ttl=3600,
        )
        self._fund_codes_map: dict[str, str] | None = None
        self._daily_fund_table: Any | None = None
        self._daily_fund_table_ts: float = 0.0
        self._daily_fund_table_failed_ts: float = 0.0
        self._fund_name_index: dict[str, list[tuple[str, str]]] | None = None

    # 未命中时打印的近似候选，只作人工补配置的提示，不参与匹配
    _SUGGEST_CUTOFF = 0.70
    _SUGGEST_LIMIT = 3

    @property
    def fund_cache_file(self) -> Path:
        return self.cache_path / "fund_quotes.json"

    def _load_fund_codes_config(self) -> dict[str, str]:
        if self._fund_codes_map is not None:
            return self._fund_codes_map

        config_file = config.project_root / "config" / "fund_stock_codes.json"
        result = {}

        data = self._cache.load_file(str(config_file))
        if data is not None:
            try:
                for fund in data.get("funds", []):
                    name = fund.get("name", "")
                    code = fund.get("code", "")
                    if name and code:
                        result[name] = code

                    for keyword in fund.get("keywords", []):
                        if keyword and code:
                            result[keyword] = code

                self._fund_codes_map = result
                return result
            except (json.JSONDecodeError, OSError, ValueError) as e:
                logger.warning(f"加载基金代码配置失败: {e}")

        self._fund_codes_map = {}
        return {}

    def fetch_fund_quote_akshare(self, fund_code: str, timeout: int = 15) -> dict[str, Any] | None:
        """
        获取基金净值（AkShare + 东方财富API 双源，自动重试）

        Args:
            fund_code: 基金代码（如 000001, 110022）
            timeout: 超时秒数

        Returns:
            基金净值数据
        """
        for attempt in range(2):
            try:
                with timeout_context(timeout, f"获取基金 {fund_code} 超时"):
                    df = self.akshare.fund_open_fund_info_em(symbol=fund_code, indicator="单位净值走势")

                    if df is None or df.empty:
                        break

                    if not hasattr(df, "iloc"):
                        break

                    latest = df.iloc[-1]

                    if len(df) > 1:
                        prev = df.iloc[-2]
                        prev_nav = float(prev.get("单位净值", 0))
                    else:
                        prev_nav = float(latest.get("单位净值", 0))

                    current_nav = float(latest.get("单位净值", 0))
                    change_percent = ((current_nav - prev_nav) / prev_nav * 100) if prev_nav > 0 else 0

                    return {
                        "code": fund_code,
                        "name": fund_code,
                        "current_nav": current_nav,
                        "prev_nav": prev_nav,
                        "nav_date": str(latest.get("净值日期", "")),
                        "estimate_nav": current_nav,
                        "estimate_time": str(latest.get("净值日期", "")),
                        "change_percent": round(change_percent, 2),
                        "fund_type": "开放式基金",
                        "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "source": "AkShare",
                    }

            except TimeoutError as e:
                logger.warning(f"获取基金净值超时 (第{attempt + 1}次): {e}")
                if attempt == 0:
                    import time

                    time.sleep(1)
                    continue
            except (ValueError, KeyError, ConnectionError) as e:
                logger.error(f"获取基金净值失败 {fund_code}: {e}")
                if attempt == 0:
                    import time

                    time.sleep(1)
                    continue

        return self._fetch_fund_quote_eastmoney_api(fund_code)

    def _fetch_fund_quote_eastmoney_api(self, fund_code: str) -> dict[str, Any] | None:
        """使用东方财富基金详情API获取净值（AkShare超时时的备用方案）"""
        try:
            url = f"https://fundgz.1234567.com.cn/js/{fund_code}.js"
            session = get_session_without_proxy()
            response = session.get(url, timeout=10)
            response.raise_for_status()

            text = response.text
            if not text or "jsonpgz" not in text:
                return None

            import json

            json_str = text.replace("jsonpgz(", "").rstrip(")")
            data = json.loads(json_str)

            current_nav = float(data.get("gsz", 0))
            prev_nav = float(data.get("dwjz", 0))
            change_percent = float(data.get("gszzl", 0))

            if current_nav == 0 and prev_nav == 0:
                return None

            if current_nav == 0:
                current_nav = prev_nav

            return {
                "code": fund_code,
                "name": data.get("name", fund_code),
                "current_nav": current_nav,
                "prev_nav": prev_nav,
                "nav_date": data.get("jzrq", ""),
                "estimate_nav": current_nav,
                "estimate_time": data.get("gztime", ""),
                "change_percent": change_percent,
                "fund_type": "开放式基金",
                "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "EastMoney-API",
            }
        except (ValueError, KeyError, ConnectionError) as e:
            logger.error(f"东方财富API获取基金 {fund_code} 净值失败: {e}")
            return None
        except TimeoutError as e:
            # ReadTimeout 继承链不在 (ValueError, KeyError, ConnectionError) 内；
            # 备用方案失败应静默降级返回 None，而不是把超时抛给调用方
            logger.warning(f"东方财富API获取基金 {fund_code} 净值超时: {e}")
            return None

    def fetch_fund_quote_eastmoney(self, fund_code: str) -> dict[str, Any] | None:
        """
        获取基金净值（兼容旧接口名）

        Args:
            fund_code: 基金代码（如 000001, 110022）

        Returns:
            基金净值数据
        """
        return self.fetch_fund_quote_akshare(fund_code)

    def fetch_fund_info(self, fund_code: str) -> dict[str, Any] | None:
        """
        获取基金详细信息

        Args:
            fund_code: 基金代码

        Returns:
            基金详细信息
        """
        try:
            df = self.akshare.fund_open_fund_info_em(symbol=fund_code, indicator="单位净值走势")

            if df is None or df.empty:
                return None

            return {
                "code": fund_code,
                "name": fund_code,
                "latest_nav": float(df.iloc[-1].get("单位净值", 0)),
                "nav_date": str(df.iloc[-1].get("净值日期", "")),
                "source": "AkShare",
            }

        except (ValueError, KeyError, ConnectionError) as e:
            logger.error(f"获取基金信息失败 {fund_code}: {e}")
            return None

    def fetch_fund_historical_nav(
        self, fund_code: str, page: int = 1, page_size: int = 20
    ) -> list[dict[str, Any]] | None:
        """
        获取基金历史净值

        Args:
            fund_code: 基金代码
            page: 页码
            page_size: 每页数量

        Returns:
            历史净值列表
        """
        try:
            df = self.akshare.fund_open_fund_info_em(symbol=fund_code, indicator="单位净值走势")

            if df is None or df.empty:
                return None

            result = []
            for _, row in df.tail(page_size).iterrows():
                result.append(
                    {
                        "date": str(row.get("净值日期", "")),
                        "nav": float(row.get("单位净值", 0)),
                        "accumulated_nav": float(row.get("累计净值", 0)) if "累计净值" in row else 0,
                        "change_percent": None,
                    }
                )

            return result

        except (ValueError, KeyError, ConnectionError) as e:
            logger.error(f"获取基金历史净值失败 {fund_code}: {e}")
            return None

    def fund_short_names(self, fund_codes: list[str]) -> dict[str, str]:
        """
        代码 -> 官方基金简称

        和名称索引用的是同一张全表、同一个进程内缓存：匹配阶段通常已经拉过，
        这里几乎不额外耗时；表拉不到时返回空字典，由调用方回退成配置里的产品名。

        Args:
            fund_codes: 基金代码列表

        Returns:
            基金代码到基金简称的映射
        """
        df = self._get_daily_fund_table()
        if df is None or not fund_codes:
            return {}

        wanted = set(fund_codes)
        return {
            code: fund_name
            for code, fund_name in zip(
                df["基金代码"].astype(str), df["基金简称"].astype(str), strict=True
            )
            if code in wanted
        }

    def fetch_multiple_funds(
        self, fund_codes: list[str], code_names: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """
        批量获取基金净值

        Args:
            fund_codes: 基金代码列表
            code_names: 可选的 代码 -> 基金简称 映射，用于把记录里的 name 写成可读名称

        Returns:
            基金净值数据字典
        """
        results = {}

        for code in fund_codes:
            logger.info(f"正在获取基金 {code} 净值...")

            data = self.fetch_fund_quote_akshare(code)

            if data:
                if code_names and code_names.get(code):
                    data["name"] = code_names[code]
                results[code] = data
                logger.info(f"   {data['name']}: {data['change_percent']:+.2f}%")
            else:
                logger.error(f"   {code}: 获取失败")

            time.sleep(0.1)

        cache_data = {
            "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "data": results,
        }

        self._cache.save_file("fund_quotes.json", cache_data, ttl=0)

        return cache_data

    def get_cached_funds(self) -> dict[str, Any]:
        """获取缓存的基金数据"""
        data = self._cache.load_file("fund_quotes.json")
        if data is not None:
            return data
        return {}

    def _get_daily_fund_table(self) -> Any | None:
        """
        获取全量开放式基金列表（进程内缓存）

        AkShare 的 fund_open_fund_daily_em 单次约 29s 且无缓存，
        基金代码匹配（名称索引）和 search_fund 都要用这张全表，
        所以这里把全表缓存在进程内，一次任务只拉一次。

        Returns:
            pandas.DataFrame 或 None（拉取失败）
        """
        now = time.monotonic()

        if self._daily_fund_table is not None and now - self._daily_fund_table_ts < self._DAILY_TABLE_TTL:
            return self._daily_fund_table

        if self._daily_fund_table_failed_ts and now - self._daily_fund_table_failed_ts < self._DAILY_TABLE_FAIL_COOLDOWN:
            logger.debug("全量基金列表刚拉取失败，冷却中，跳过重试")
            return None

        start = time.time()
        try:
            df = self.akshare.fund_open_fund_daily_em()
        except Exception as e:
            self._daily_fund_table_failed_ts = now
            logger.warning(f"拉取全量基金列表失败: {e}")
            return None

        if df is None or getattr(df, "empty", True):
            self._daily_fund_table_failed_ts = now
            return None

        self._daily_fund_table = df
        self._daily_fund_table_ts = now
        self._daily_fund_table_failed_ts = 0.0
        logger.info(f"全量基金列表已缓存: {len(df)} 条，耗时 {time.time() - start:.1f}s")
        return df

    def _get_fund_name_index(self) -> dict[str, list[tuple[str, str]]] | None:
        """归一化基金主名 -> [(基金简称, 代码)]，首次调用时基于全表构建"""
        if self._fund_name_index is not None:
            return self._fund_name_index

        df = self._get_daily_fund_table()
        if df is None:
            return None

        index: dict[str, list[tuple[str, str]]] = {}
        names = df["基金简称"].astype(str).tolist()
        codes = df["基金代码"].astype(str).tolist()
        for fund_name, code in zip(names, codes, strict=True):
            index.setdefault(_normalize_fund_name(fund_name)[0], []).append((fund_name, code))

        self._fund_name_index = index
        return index

    def resolve_fund_code(self, product_name: str) -> tuple[str, str] | None:
        """
        为一个产品名找基金代码（只查进程内缓存的基金全表，不联网、不猜）

        只接受归一化后完全同名的基金简称：优先同份额类别，其次全表唯一。
        名称措辞不同的一律不自动匹配，只打印近似候选，由人工写进
        config/fund_stock_codes.json 固定下来。

        Returns:
            (基金代码, 基金简称) 或 None
        """
        index = self._get_fund_name_index()
        if index is None:
            return None

        base, share_class = _normalize_fund_name(product_name)
        if not base:
            return None

        same = index.get(base)
        if same:
            if share_class:
                for fund_name, code in same:
                    if _normalize_fund_name(fund_name)[1] == share_class:
                        return code, fund_name
            if len(same) == 1:
                return same[0][1], same[0][0]

        self._log_close_fund_names(base, product_name)
        return None

    def _log_close_fund_names(self, base: str, product_name: str) -> None:
        """未命中时打印最接近的基金简称，便于人工补配置（不参与匹配）"""
        if not base or not self._fund_name_index:
            return

        close = difflib.get_close_matches(
            base,
            list(self._fund_name_index),
            n=self._SUGGEST_LIMIT,
            cutoff=self._SUGGEST_CUTOFF,
        )
        if not close:
            return

        hints = "、".join(f"{self._fund_name_index[c][0][0]}({self._fund_name_index[c][0][1]})" for c in close)
        logger.info(f"   未匹配 {product_name}，近似候选: {hints}")

    def search_fund(self, keyword: str) -> list[dict[str, Any]]:
        """
        搜索基金

        Args:
            keyword: 搜索关键词

        Returns:
            基金列表
        """
        try:
            # 使用 AkShare 的基金搜索接口（全表按进程缓存）
            df = self._get_daily_fund_table()

            if df is None or df.empty:
                return []

            # 搜索匹配的基金
            # 按字面量匹配：产品名常带括号/加号等正则元字符，用正则会把整类产品漏掉甚至抛错
            mask = df["基金简称"].str.contains(keyword, na=False, regex=False)
            matched = df[mask]

            result = []
            for _, row in matched.head(10).iterrows():
                result.append(
                    {
                        "code": str(row.get("基金代码", "")),
                        "name": str(row.get("基金简称", "")),
                        "type": str(row.get("基金类型", "")),
                        "pinyin": "",
                        "nav": float(row.get("单位净值", 0)) if row.get("单位净值") else 0,
                        "manager": "",
                        "company": "",
                    }
                )

            return result

        except (ValueError, KeyError, ConnectionError) as e:
            logger.error(f"搜索基金失败: {e}")
            return []


fund_fetcher = FundDataFetcher()


def auto_match_fund_codes(product_names: list[str]) -> dict[str, str | None]:
    """
    自动匹配基金代码

    Args:
        product_names: 产品名称列表

    Returns:
        产品名称到基金代码的映射
    """
    result: dict[str, str | None] = {}

    config_map = fund_fetcher._load_fund_codes_config()

    for name in product_names:
        if not name or name.strip() == "":
            result[name] = None
            continue

        skip_keywords = [
            "余额宝",
            "朝朝宝",
            "活期富",
            "现金宝",
            "活期",
            "零钱通",
            "理财宝",
            "薪金煲",
            "货币",
            "现金",
            "存款",
            "理财",
            "定期",
            "通知存款",
            "白银",
            "原油",
            "期货",
            "期权",
            "外汇",
        ]

        should_skip = False
        for keyword in skip_keywords:
            if keyword in name:
                should_skip = True
                break

        if should_skip:
            result[name] = None
            continue

        if name in config_map:
            result[name] = config_map[name]
            continue

        for keyword, code in config_map.items():
            if keyword in name or name in keyword:
                result[name] = code
                break

        if name in result:
            continue

        resolved = fund_fetcher.resolve_fund_code(name)

        if resolved:
            code, fund_name = resolved
            logger.info(f"   匹配 {name} -> {fund_name}({code})")
            result[name] = code
        else:
            result[name] = None

    return result


def fetch_portfolio_fund_quotes() -> dict[str, Any]:
    """
    获取投资组合中所有基金的净值

    Returns:
        基金净值数据
    """
    from .csv_parser import CSVParser

    logger.info(" 正在加载投资产品数据...")
    products = CSVParser.load_data()

    fund_products = []
    for p in products:
        name = p.name
        inv_type = p.investment_type.value if p.investment_type else ""

        if inv_type in ["基金", "混合", "股票", "指数", "债券"]:
            fund_products.append(name)

    if not fund_products:
        logger.info(" 没有找到基金类产品")
        return {}

    logger.info(f"📋 找到 {len(fund_products)} 个基金类产品")

    logger.info("🔍 正在匹配基金代码...")
    fund_codes_map = auto_match_fund_codes(fund_products)

    matched_codes = []
    unmatched_names = []
    product_names_by_code: dict[str, str] = {}

    for name, code in fund_codes_map.items():
        if code:
            matched_codes.append(code)
            product_names_by_code.setdefault(code, name)
            logger.info(f"   {name} -> {code}")
        else:
            unmatched_names.append(name)
            logger.info(f"   {name} -> 未匹配")

    if unmatched_names:
        logger.info(f"  有 {len(unmatched_names)} 个产品未能匹配基金代码:")
        for name in unmatched_names:
            logger.info(f"  - {name}")

    if not matched_codes:
        logger.info(" 没有匹配到任何基金代码")
        return {}

    # name 字段写官方基金简称；全表里查不到的代码回退成配置里的产品名
    code_names = {**product_names_by_code, **fund_fetcher.fund_short_names(matched_codes)}

    logger.info(f" 正在获取 {len(matched_codes)} 只基金的净值...")
    return fund_fetcher.fetch_multiple_funds(matched_codes, code_names)
