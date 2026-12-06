import json
import logging
import re
from datetime import datetime
from typing import Any

from ..config import config

logger = logging.getLogger(__name__)


class ForeignIndexFetcherMixin:
    @staticmethod
    def _normalize_date(value: Any) -> str | None:
        """把各数据源返回的日期/时间戳统一成 YYYY-MM-DD。"""
        if value is None:
            return None

        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d")
            except (OSError, OverflowError, ValueError):
                return None

        text = str(value).strip().replace("/", "-")
        if len(text) >= 10:
            text = text[:10]
        try:
            return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            return None

    @staticmethod
    def _parse_gb_trade_date(parts: list[str]) -> str | None:
        """从 gb_ 的 "Dec 4 04:48PM EST" 字段里取美东交易日。

        gb_ 第 3 段是行情写入时间（北京时间），美股收盘时它已经是次日，
        拿它当数据日期会把「昨晚的收盘」当成今天的新数据。
        """
        trade_time = None
        for part in parts:
            text = part.strip()
            if re.match(r"^[A-Z][a-z]{2} \d{1,2} \d{1,2}:\d{2}(AM|PM)\b", text):
                trade_time = text
                break

        if not trade_time:
            return None

        # 年份在同一个列表里单独一个字段（gb_ixic 后面还有尾随 0.0000），按 4 位整数找。
        year = next((p.strip() for p in parts if re.match(r"^(19|20)\d{2}$", p.strip())), None)
        if not year:
            year = str(datetime.now().year)

        match = re.match(r"^([A-Z][a-z]{2}) (\d{1,2}) ", trade_time)
        if not match:
            return None

        try:
            return datetime.strptime(f"{match.group(1)} {match.group(2)} {year}", "%b %d %Y").strftime("%Y-%m-%d")
        except ValueError:
            return None

    def _fetch_from_akshare_global(self, symbol: str) -> dict[str, Any] | None:
        try:
            ak_names = {
                "^DJI": "道琼斯",
                "^GSPC": "标普500",
                "^IXIC": "纳斯达克",
                "^N225": "日经225",
                "^HSI": "恒生指数",
            }

            ak_name = ak_names.get(symbol)
            if not ak_name:
                return None

            df = self.akshare.index_global_hist_em(symbol=ak_name)  # type: ignore[attr-defined]
            if df is None or df.empty:
                return None

            latest = df.iloc[-1]
            prev = df.iloc[-2] if len(df) > 1 else latest

            current_price = float(latest.get("最新价", 0))
            prev_close = float(prev.get("最新价", 0))

            if current_price == 0:
                return None

            return {
                "name": ak_name,
                "code": symbol,
                "current_price": current_price,
                "open": float(latest.get("今开", 0)),
                "prev_close": prev_close,
                "high": float(latest.get("最高", 0)),
                "low": float(latest.get("最低", 0)),
                "volume": 0,
                "amount": 0,
                "change_amount": current_price - prev_close,
                "change_percent": float(latest.get("振幅", 0)),
                "date": self._normalize_date(latest.get("日期")),
                "source": "akshare",
            }
        except (ValueError, KeyError, TypeError) as e:
            logger.debug(f"AkShare 数据解析失败 {symbol}: {e}")
            return None
        except (ConnectionError, RuntimeError, OSError) as e:
            logger.debug(f"AkShare 获取失败 {symbol}: {e}")
            return None

    def _fetch_from_eastmoney(self, symbol: str) -> dict[str, Any] | None:
        try:
            em_codes = {
                "^DJI": "100.DJIA",
                "^GSPC": "100.SPX",
                "^IXIC": "100.NDX",
                "^N225": "100.N225",
                "^HSI": "100.HSI",
            }

            em_code = em_codes.get(symbol)
            if not em_code:
                return None

            url = f"http://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&secids={em_code}&fields=f2,f3,f4,f12,f14,f124"

            # 以前是 subprocess 调 curl，但运行镜像里没有 curl（FileNotFoundError），这一路一直空转。
            data = self._http_client.get_json(url, timeout=15)  # type: ignore[attr-defined]
            if data is None:
                return None

            # 东财查到不存在的 secid 时返回 {"data": null}，这里一并当没数据。
            diff = (data.get("data") or {}).get("diff") or []
            if not diff:
                return None

            item = diff[0]
            current_price = float(item.get("f2", 0))
            change_percent = float(item.get("f3", 0))
            change_amount = float(item.get("f4", 0))
            name = item.get("f14", "")

            if current_price == 0:
                return None

            prev_close = current_price - change_amount if change_amount else current_price

            return {
                "name": name,
                "code": symbol,
                "current_price": current_price,
                "open": 0,
                "prev_close": prev_close,
                "high": 0,
                "low": 0,
                "volume": 0,
                "amount": 0,
                "change_amount": change_amount,
                "change_percent": change_percent,
                "date": self._normalize_date(item.get("f124")),
                "source": "eastmoney",
            }
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            logger.debug(f"东方财富数据解析失败 {symbol}: {e}")
            return None
        except OSError as e:
            logger.debug(f"东方财富IO错误 {symbol}: {e}")
            return None
        except (ConnectionError, RuntimeError) as e:
            logger.debug(f"东方财富获取失败 {symbol}: {e}")
            return None

    def _fetch_from_sina_global(self, symbol: str) -> dict[str, Any] | None:
        try:
            import requests

            sina_codes = {
                "^DJI": "gb_dji",
                "^GSPC": "gb_inx",
                "^IXIC": "gb_ixic",
                # 日经 225 在 gb_ 命名空间下是空串，真实代码是 b_NKY（znb_NKY 同布局）。
                "^N225": "b_NKY",
                "^HSI": "hkHSI",
            }

            sina_code = sina_codes.get(symbol)
            if not sina_code:
                return None

            url = f"http://hq.sinajs.cn/list={sina_code}"
            headers = {
                "Referer": "http://finance.sina.com.cn",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            }

            response = requests.get(url, headers=headers, timeout=15)
            response.encoding = "gbk"
            content = response.text

            pattern = f'var hq_str_{sina_code}="'
            start = content.find(pattern)

            if start == -1:
                logger.warning(f"新浪全球指数 pattern 未找到 {symbol}")
                return None

            start += len(pattern)
            end = content.find('";', start)
            data_str = content[start:end]

            if not data_str:
                return None

            parts = data_str.split(",")
            quote_date = None

            if sina_code.startswith("hk"):
                current_price = float(parts[6]) if len(parts) > 6 else 0
                prev_close = float(parts[2]) if len(parts) > 2 else 0
                open_price = float(parts[3]) if len(parts) > 3 else 0
                high = float(parts[4]) if len(parts) > 4 else 0
                low = float(parts[5]) if len(parts) > 5 else 0
                name = parts[1] if len(parts) > 1 else ""
                # hk 格式：15 52周高, 16 52周低, 17 交易日期(2026/12/04), 18 时间
                quote_date = self._normalize_date(parts[17]) if len(parts) > 17 else None
            elif sina_code.startswith(("b_", "znb_")):
                # b_/znb_ 是新浪的「外盘实时」格式，字段顺序与 gb_ 不同，不能沿用上面的下标：
                # 0 名称, 1 最新价, 2 涨跌额, 3 涨跌幅, 4~7 时间/日期, 8 今开, 9 昨收, 10 最高, 11 最低
                current_price = float(parts[1]) if len(parts) > 1 else 0
                change_amount = float(parts[2]) if len(parts) > 2 else 0
                open_price = float(parts[8]) if len(parts) > 8 else 0
                prev_close = float(parts[9]) if len(parts) > 9 else 0
                high = float(parts[10]) if len(parts) > 10 else 0
                low = float(parts[11]) if len(parts) > 11 else 0
                name = parts[0] if parts else ""
                if prev_close <= 0:
                    prev_close = current_price - change_amount
                # b_ 格式：6 日期(2026-12-04), 7 时间
                quote_date = self._normalize_date(parts[6]) if len(parts) > 6 else None
            else:
                current_price = float(parts[1]) if len(parts) > 1 else 0
                change_percent = float(parts[2]) if len(parts) > 2 else 0
                change_amount = float(parts[4]) if len(parts) > 4 else 0
                open_price = float(parts[5]) if len(parts) > 5 else 0
                high = float(parts[6]) if len(parts) > 6 else 0
                low = float(parts[7]) if len(parts) > 7 else 0
                prev_close = current_price - change_amount if change_amount else current_price
                name = parts[0] if len(parts) > 0 else ""
                # gb_ 格式：25 美东交易时间(Dec 4 04:48PM EST) + 年份字段，3 是行情时间戳。
                # 优先用交易时间取交易日（北京时间已跨日，收盘 12-04 时时间戳是 12-05）；
                # 交易时间解析不出来时，才退回用时间戳的日期。
                quote_date = self._parse_gb_trade_date(parts) or (
                    self._normalize_date(parts[3]) if len(parts) > 3 else None
                )

            if current_price == 0:
                return None

            change_amount = current_price - prev_close if prev_close > 0 else 0
            change_percent = (change_amount / prev_close * 100) if prev_close > 0 else 0

            return {
                "name": name,
                "code": symbol,
                "current_price": current_price,
                "open": open_price,
                "prev_close": prev_close,
                "high": high,
                "low": low,
                "volume": 0,
                "amount": 0,
                "change_amount": change_amount,
                "change_percent": change_percent,
                "date": quote_date,
                "source": "sina_global",
            }
        except (ConnectionError, TimeoutError, ValueError, KeyError, OSError) as e:
            logger.debug(f"新浪全球指数获取失败 {symbol}: {e}")
            return None

    def _fetch_from_finnhub(self, symbol: str) -> dict[str, Any] | None:
        if not config.finnhub_api_key:
            logger.debug("未配置 FINNHUB_API_KEY（.env），跳过 finnhub 数据源")
            return None

        try:
            url = f"https://api.finnhub.io/api/v1/quote?symbol={symbol}&token={config.finnhub_api_key}"

            data = self._http_client.get_json(url, timeout=15)  # type: ignore[attr-defined]
            if data is None:
                return None

            current_price = float(data.get("c", 0))
            prev_close = float(data.get("pc", 0))

            if current_price == 0 or prev_close == 0:
                return None

            return {
                "name": self.FOREIGN_INDEXES.get(symbol, symbol),  # type: ignore[attr-defined]
                "code": symbol,
                "current_price": current_price,
                "open": float(data.get("o", 0)),
                "prev_close": prev_close,
                "high": float(data.get("h", 0)),
                "low": float(data.get("l", 0)),
                "volume": 0,
                "amount": 0,
                "change_amount": current_price - prev_close,
                "change_percent": ((current_price - prev_close) / prev_close * 100) if prev_close > 0 else 0,
                "date": self._normalize_date(data.get("t")),
                "source": "finnhub",
            }
        except (ConnectionError, TimeoutError, ValueError, KeyError) as e:
            logger.debug(f"Finnhub 获取失败 {symbol}: {e}")
            return None

    def _fetch_from_yahoo(self, symbol: str) -> dict[str, Any] | None:
        # yahoo 对本机恒定返回 429。走 _http_client 会命中 RATE_LIMIT 分支：5s→10s→20s 各睡一次，
        # 而且 _request 在 handler 之后再按自己的 backoff 睡一遍，实测单个指数白等 55s（成了一次
        # 「最后兜底」的成本上限）。这里改成单次直连、不看状态码以外的任何重试：拿到 429 立刻返回 None，
        # 既保留 yahoo 作为最后一路可用来源，又不会拖慢整轮抓取。
        try:
            import requests

            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1d"

            response = requests.get(url, timeout=10)
            if response.status_code != 200:
                logger.debug(f"Yahoo Finance 返回 {response.status_code}，放弃 {symbol}（不重试）")
                return None

            data = response.json()

            result = data.get("chart", {}).get("result", [])
            if not result:
                return None

            meta = result[0].get("meta", {})
            current_price = float(meta.get("regularMarketPrice", 0))
            prev_close = float(meta.get("previousClose", 0))

            if current_price == 0 or prev_close == 0:
                return None

            return {
                "name": self.FOREIGN_INDEXES.get(symbol, symbol),  # type: ignore[attr-defined]
                "code": symbol,
                "current_price": current_price,
                "open": float(meta.get("regularMarketOpen", 0)),
                "prev_close": prev_close,
                "high": float(meta.get("regularMarketDayHigh", 0)),
                "low": float(meta.get("regularMarketDayLow", 0)),
                "volume": 0,
                "amount": 0,
                "change_amount": current_price - prev_close,
                "change_percent": ((current_price - prev_close) / prev_close * 100) if prev_close > 0 else 0,
                "date": self._normalize_date(meta.get("regularMarketTime")),
                "source": "yahoo",
            }
        except (ConnectionError, TimeoutError, ValueError, KeyError) as e:
            logger.debug(f"Yahoo Finance 获取失败 {symbol}: {e}")
            return None
        except OSError as e:  # requests 的 HTTPError/SSLError 等都继承自 IOError，一律当没数据
            logger.debug(f"Yahoo Finance 请求异常 {symbol}: {e}")
            return None

    def fetch_foreign_index(self, symbol: str) -> dict[str, Any] | None:
        cache_key = f"foreign_{symbol}"
        cached = self._get_from_cache(cache_key)  # type: ignore[attr-defined]
        if cached:
            return cached  # type: ignore[no-any-return]

        # 不含 alpha_vantage：它的 GLOBAL_QUOTE 只有 ETF 代理（^N225→EWJ、^GSPC→SPY 等），
        # 会把 ETF 价格（如 90.76 美元）当成指数点位写进「最新价」，比缺失更糟。
        fetchers = [
            ("sina_global", self._fetch_from_sina_global),
            ("akshare", self._fetch_from_akshare_global),
            ("eastmoney", self._fetch_from_eastmoney),
            ("finnhub", self._fetch_from_finnhub),
            ("yahoo", self._fetch_from_yahoo),
        ]

        for source_name, fetcher in fetchers:
            try:
                data = fetcher(symbol)
                if data:
                    self._set_cache(cache_key, data)  # type: ignore[attr-defined]
                    logger.info(f"成功从 {source_name} 获取 {symbol}")
                    return data
            except (ValueError, KeyError, ConnectionError, RuntimeError) as e:
                logger.debug(f"{source_name} 获取失败: {e}")
                continue

        logger.error(f"所有数据源都失败: {symbol}")
        return None

    def fetch_all_foreign_indexes(self) -> dict[str, Any]:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        logger.info("正在获取国外市场指数...")

        indexes = {}

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:  # type: ignore[attr-defined]
            future_to_symbol = {
                executor.submit(self.fetch_foreign_index, symbol): symbol
                for symbol in self.FOREIGN_INDEXES  # type: ignore[attr-defined]
            }

            for future in as_completed(future_to_symbol):
                symbol = future_to_symbol[future]
                name = self.FOREIGN_INDEXES[symbol]  # type: ignore[attr-defined]

                try:
                    data = future.result()
                    if data:
                        indexes[name] = {
                            "名称": name,
                            "代码": symbol,
                            "最新价": data["current_price"],
                            "涨跌额": data["change_amount"],
                            "涨跌幅": data["change_percent"],
                            "昨收": data["prev_close"],
                            "今开": data["open"],
                            "最高": data["high"],
                            "最低": data["low"],
                            "成交量": data["volume"],
                            "成交额": data["amount"],
                            "数据日期": data.get("date") or datetime.now().strftime("%Y-%m-%d"),
                            "数据来源": data.get("source", "未知"),
                        }
                        logger.info(f"✅ {name}: {data['change_percent']:+.2f}%")
                    else:
                        logger.warning(f"❌ {name}: 获取失败")
                except (ValueError, KeyError, RuntimeError) as e:
                    logger.error(f"❌ {name}: {e}")

        from ..utils.json_cache import read_json_cache, write_json_cache

        symbol_by_name = {name: symbol for symbol, name in self.FOREIGN_INDEXES.items()}  # type: ignore[attr-defined]
        expected_names = list(self.FOREIGN_INDEXES.values())  # type: ignore[attr-defined]
        missing_names = [name for name in expected_names if name not in indexes]

        # 与国内指数一致：部分成功时不能用残缺结果覆盖原本完整的缓存。
        # 没抓到的指数沿用上一份缓存里的记录（保留它自己的 数据日期，不伪装成今天），
        # 缺哪几个同时写进 缺失指数，task-status / run-daily-tasks 都直接读得到。
        carried_names: list[str] = []
        previous = read_json_cache(self.foreign_cache_file)  # type: ignore[attr-defined]
        previous_indexes = previous.get("指数数据") if isinstance(previous, dict) else None
        if indexes and isinstance(previous_indexes, dict):
            for name in missing_names:
                prev_record = previous_indexes.get(name)
                if isinstance(prev_record, dict) and prev_record.get("最新价"):
                    indexes[name] = dict(prev_record)
                    carried_names.append(name)

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        def _codes(names: list[str]) -> list[str]:
            return [symbol_by_name.get(name, name) for name in names]

        def _names(names: list[str]) -> dict[str, str]:
            return {symbol_by_name.get(name, name): name for name in names}

        if not indexes:
            # 一个指数都没抓到：保留盘上的上一份可用数据，不写空文件覆盖它。
            logger.warning(
                "国外指数全部抓取失败，保留 cache/foreign_indexes.json 中原有数据，缺失: %s",
                "、".join(missing_names),
            )
            return {
                "指数数据": {},
                "更新时间": now_str,
                "抓取状态": "失败",
                "缺失指数": _codes(expected_names),
                "缺失指数名称": _names(expected_names),
            }

        cache_data = {
            "更新时间": now_str,
            "指数数据": indexes,
            # 完整 / 部分（部分时缺失的已用上一份数据补上，见 沿用上次数据）
            "抓取状态": "完整" if not missing_names else "部分",
            "缺失指数": _codes(missing_names),
            "缺失指数名称": _names(missing_names),
            "沿用上次数据": _codes(carried_names),
        }

        if missing_names:
            logger.warning(
                "国外指数部分抓取成功：%s 个更新，缺失 %s（其中 %s 已沿用上一份数据）",
                len(indexes) - len(carried_names),
                "、".join(f"{name}({symbol_by_name.get(name, name)})" for name in missing_names),
                len(carried_names),
            )

        write_json_cache(self.foreign_cache_file, cache_data)  # type: ignore[attr-defined]

        return cache_data
