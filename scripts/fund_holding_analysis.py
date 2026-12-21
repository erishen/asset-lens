#!/usr/bin/env python3
"""
基金持仓分析脚本 - 分析你投资的基金持有的股票
从投资产品CSV中读取基金代码，从东方财富API获取基金持仓数据
"""

import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(_REPO_ROOT, ".env"))
sys.path.insert(0, _REPO_ROOT)

logger = logging.getLogger(__name__)


def load_investment_products() -> list[dict[str, Any]]:
    """从投资产品CSV中加载所有产品"""
    # 首先尝试从 REAL_DATA_PATH（默认 data/real）下的最新 money_csv 目录加载
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    real_data_path = os.getenv("REAL_DATA_PATH", "data/real")
    if not os.path.isabs(real_data_path):
        real_data_path = os.path.join(repo_root, real_data_path)

    # 查找最新的 money_csv 目录
    money_csv_dirs = []
    csv_path = None
    if os.path.exists(real_data_path):
        for item in os.listdir(real_data_path):
            if item.startswith("money_csv_") and os.path.isdir(os.path.join(real_data_path, item)):
                money_csv_dirs.append(item)

    if money_csv_dirs:
        # 按日期排序，取最新的
        money_csv_dirs.sort(reverse=True)
        latest_dir = money_csv_dirs[0]
        csv_path = os.path.join(real_data_path, latest_dir, "投资产品-表格 1.csv")

        if os.path.exists(csv_path):
            logger.info("从 REAL_DATA_PATH 加载投资产品数据: %s", csv_path)
        else:
            logger.warning("REAL_DATA_PATH 中未找到投资产品文件，尝试其他路径")
            csv_path = None

    # 如果 REAL_DATA_PATH 中没有找到，回退到原来的逻辑
    if not csv_path or not os.path.exists(csv_path):
        data_mode = os.getenv("DATA_MODE", "sample")

        if data_mode == "real":
            csv_path = "data/real/投资产品.csv"
        else:
            csv_path = "data/sample_data/投资产品-脱敏.csv"

    if not os.path.exists(csv_path):
        logger.error("文件不存在: %s", csv_path)
        return []

    products = []
    with open(csv_path, encoding="utf-8") as f:
        lines = f.readlines()

        header = lines[0].strip().split(",")

        for line in lines[1:]:
            values = line.strip().split(",")
            product = dict(zip(header, values, strict=True))

            # 平台列由 CSV 表头决定（不硬编码账户/机构名）：旧格式=基金代码(5-6位)，
            # 新格式=金额（浮点）；只有像代码的才填 product["代码"]。
            platform_columns = [
                c
                for c in header
                if c.lstrip("\ufeff") not in {"类型", "名称", "风险", "代码", "到期时间", "平台A"}
            ]

            # 提取基金代码和平台
            # 平台列两种语义: 旧格式=基金代码(5-6位数字), 新格式=金额(浮点, 如 14246.00)
            # 只有像代码的才填 product["代码"]; 金额列不填, 由 get_fund_products 用名称匹配
            fund_code = ""
            platform = ""
            for plat_col in platform_columns:
                if plat_col in header:
                    code = product.get(plat_col, "").strip()
                    if not code or code in (",", " "):
                        continue
                    if code.isdigit() and len(code) in (5, 6):
                        fund_code = code
                        platform = plat_col
                        break

            # 无论有无平台代码都保留产品（新格式靠名称匹配代码, 不因金额列丢弃）
            product["代码"] = fund_code
            product["平台A"] = platform
            products.append(product)

    return products


_FUND_CONFIG_CACHE: dict | None = None


def _fund_config() -> dict:
    """加载 fund_stock_codes.json（基金名称关键词→代码映射），带缓存。"""
    global _FUND_CONFIG_CACHE
    if _FUND_CONFIG_CACHE is None:
        cfg_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "config", "fund_stock_codes.json")
        try:
            with open(cfg_path, encoding="utf-8") as f:
                _FUND_CONFIG_CACHE = json.load(f)
        except Exception:
            _FUND_CONFIG_CACHE = {"funds": [], "stocks": []}
    return _FUND_CONFIG_CACHE


# 手动补充: config keywords 未覆盖但已确认代码的基金（自用, 非公开敏感）
_FUND_CODE_OVERRIDE = {
    "摩根港股红利指数A": "005051",
}


def match_fund_code(name: str) -> str:
    """用名称关键词匹配基金代码（REAL_DATA_PATH 投资产品 CSV 平台列是金额, 非代码）。

    优先 override, 再 config keywords; 返回 "" 表示未匹配。
    """
    name = name or ""
    for kw, code in _FUND_CODE_OVERRIDE.items():
        if kw in name:
            return code
    for f in _fund_config().get("funds", []):
        for kw in f.get("keywords", []):
            kw = kw.strip()
            if kw and kw in name:
                return f.get("code", "")
    return ""


# 投资产品类型的股票相关分类（含定投/美元/股息基金; 债/货币/理财/固收由 analyze 层过滤）
_STOCK_FUND_TYPES = {"基金", "混合", "股票", "指数", "债券", "ETF",
                     "定投基金", "美元基金（美元）", "债券基金（美元）", "股息基金（港元）"}


def get_fund_products() -> list[dict[str, Any]]:
    """筛选基金类型产品。

    平台列现为**金额**（非代码），基金代码改用名称关键词匹配（fund_stock_codes.json）;
    匹配不到则回退平台列（旧格式兼容）。类型含定投/美元/股息基金（原只认 6 类）。
    """
    products = load_investment_products()

    fund_products = []
    for p in products:
        product_type = p.get("类型", "")
        name = p.get("名称", "")
        platform_code = p.get("代码", "")
        # 名称关键词匹配优先; 平台列现为金额(非代码), 仅当 6 位纯数字才回退(旧格式兼容)
        code = match_fund_code(name) or (platform_code if len(platform_code) == 6 and platform_code.isdigit() else "")

        if product_type in _STOCK_FUND_TYPES:
            fund_products.append(
                {
                    "type": product_type,
                    "name": name,
                    "code": code,
                    "amount": p.get("初始金额", ""),
                    "platform": p.get("平台A", "") or p.get("平台B", ""),
                }
            )

    return fund_products


STOCK_INDUSTRY_CACHE: dict[str, str] = {}


def fetch_stock_industry(stock_code: str) -> str:
    """获取股票所属行业"""
    if stock_code in STOCK_INDUSTRY_CACHE:
        return STOCK_INDUSTRY_CACHE[stock_code]

    try:
        market = "1" if stock_code.startswith("6") else "0"
        url = f"http://push2.eastmoney.com/api/qt/stock/get?secid={market}.{stock_code}&fields=f127"

        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
        )

        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))

            if data and "data" in data and data["data"]:
                industry = str(data["data"].get("f127", ""))
                if industry:
                    STOCK_INDUSTRY_CACHE[stock_code] = industry
                    return industry

        STOCK_INDUSTRY_CACHE[stock_code] = "其他"
        return "其他"

    except Exception:
        STOCK_INDUSTRY_CACHE[stock_code] = "其他"
        return "其他"


def fetch_stock_realtime_price(stock_codes: list[str]) -> dict[str, dict[str, Any]]:
    """批量获取股票实时价格 - 使用腾讯财经API"""
    if not stock_codes:
        return {}

    result = {}

    try:
        codes_param = []
        for code in stock_codes:
            code = normalize_stock_code(code)
            if code.startswith("6"):
                codes_param.append(f"sh{code}")
            elif code.startswith(("0", "3")):
                codes_param.append(f"sz{code}")
            else:
                codes_param.append(f"sh{code}")

        batch_size = 100
        for i in range(0, len(codes_param), batch_size):
            batch = codes_param[i : i + batch_size]
            url = f"https://qt.gtimg.cn/q={','.join(batch)}"

            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
                )

                no_proxy_handler = urllib.request.ProxyHandler({})
                opener = urllib.request.build_opener(no_proxy_handler)

                with opener.open(req, timeout=15) as response:
                    text = response.read().decode("gbk")

                    for line in text.strip().split("\n"):
                        if not line or "~" not in line:
                            continue

                        parts = line.split("~")
                        if len(parts) < 35:
                            continue

                        code_part = parts[0]
                        if "=" in code_part:
                            code_part = code_part.split("=")[0]
                        code_part = code_part.replace("v_", "").replace('"', "")

                        code = code_part[2:] if code_part.startswith(("sh", "sz")) else code_part

                        try:
                            price = float(parts[3]) if parts[3] else 0
                            prev_close = float(parts[5]) if parts[5] else 0
                            change = (price - prev_close) / prev_close * 100 if prev_close > 0 else 0
                        except (ValueError, IndexError):
                            price = 0
                            change = 0

                        name = parts[1] if len(parts) > 1 else ""

                        if code and len(code) == 6:
                            result[code] = {"price": price, "change": change, "name": name}
            except Exception as e:
                logger.error("获取价格失败: %s", e)
                continue

        return result

    except Exception as e:
        logger.error("获取价格异常: %s", e)
        return {}


def fetch_stock_industry_batch(stock_codes: list[str]) -> dict[str, str]:
    """批量获取股票行业信息"""
    if not stock_codes:
        return {}

    result = {}

    for code in stock_codes:
        if code in STOCK_INDUSTRY_CACHE:
            result[code] = STOCK_INDUSTRY_CACHE[code]
            continue

        try:
            market = "SH" if code.startswith("6") else "SZ"
            url = f"http://emweb.eastmoney.com/PC_HSF10/CompanySurvey/CompanySurveyAjax?code={market}{code}"

            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
            )

            with urllib.request.urlopen(req, timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))

                if data and "jbzl" in data:
                    industry = data["jbzl"].get("sshy", "其他")
                    if industry:
                        result[code] = industry
                        STOCK_INDUSTRY_CACHE[code] = industry
                        continue

            result[code] = "其他"

        except Exception:
            result[code] = "其他"

        time.sleep(0.1)

    return result


def normalize_stock_code(code: str) -> str:
    """标准化股票代码 - 统一为6位数字格式"""
    if not code:
        return ""

    code = str(code).strip()

    if "." in code:
        parts = code.split(".")
        if len(parts) == 2:
            return parts[1] if len(parts[1]) == 6 else code

    if code.isdigit() and len(code) == 6:
        return code

    if code.startswith(("0.", "1.")):
        return code[2:]

    return code


def _guess_market(code: str) -> str:
    """按代码形态猜市场。注: QDII 中 6 位数字可能是海外股(如韩股 000660), 调用方须知悉。"""
    if re.fullmatch(r"\d{6}", code):
        return "A股"
    if re.fullmatch(r"\d{5}", code):
        return "港股"
    if re.fullmatch(r"[A-Za-z.]+", code):
        return "美股/海外"
    return "其他"


def parse_holdings_table(html: str) -> list[dict[str, Any]]:
    """从 F10 jjcc HTML 解析**最新季度**股票投资明细（行级, 兼容 A股/QDII/港股/美股）。

    F10 返回多个季度表（新→旧），只取第一个表=最新季度。
    每行 td 顺序: [序号, 代码, 名称, 最新价, 涨跌幅, 资讯, 占净值比, 持股数, 市值]。
    修复旧 pattern 正则解析不了 QDII(代码为 5 位/字母) 的问题。
    """
    tables = re.findall(r"<table[^>]*>.*?</table>", html, re.DOTALL)
    if not tables:
        return []
    rows = re.findall(r"<tr>(.*?)</tr>", tables[0], re.DOTALL)
    holdings: list[dict[str, Any]] = []
    for row in rows:
        cells = [re.sub(r"<[^>]+>", "", c).strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)]
        if len(cells) < 8:
            continue
        code_cell, name_cell, ratio_cell = cells[1], cells[2], cells[6]
        if not name_cell or not ratio_cell.endswith("%"):
            continue
        try:
            ratio = float(ratio_cell.rstrip("%"))
        except ValueError:
            continue
        holdings.append({"code": code_cell, "name": name_cell, "ratio": ratio,
                         "market": _guess_market(code_cell)})
    return holdings


def merge_duplicates(funds_holdings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并多只基金的重仓股 → 每只股票被几只基金持有（重复优先）。

    Args:
        funds_holdings: [{"name","code","holdings":[{code,name,ratio}]}, ...]
    Returns:
        按被持基金数降序的股票列表, 每项含 funds=[{fund,code,ratio}], 同基金多账户已去重。
    """
    merged: dict[tuple, dict[str, Any]] = {}
    for f in funds_holdings:
        fcode = f.get("code", "")
        for s in f.get("holdings", []):
            key = (s["code"], s["name"])
            entry = merged.setdefault(key, {
                "code": s["code"], "name": s["name"], "market": s.get("market", "其他"),
                "funds": [], "max_ratio": 0.0,
            })
            existing = next((x for x in entry["funds"] if x["code"] == fcode), None)
            if existing:
                existing["ratio"] = max(existing["ratio"], s["ratio"])
            else:
                entry["funds"].append({"fund": f.get("name", ""), "code": fcode, "ratio": s["ratio"]})
            entry["max_ratio"] = max(entry["max_ratio"], s["ratio"])
    return sorted(merged.values(), key=lambda v: (-len(v["funds"]), -v["max_ratio"]))


def fetch_fund_holdings_eastmoney(fund_code: str) -> dict[str, Any] | None:
    """从东方财富API获取基金持仓数据

    支持的基金类型:
    - 普通股票/混合基金
    - QDII基金（投资海外股票）
    - ETF联接基金
    - 指数基金
    """
    url = f"https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jjcc&code={fund_code}&topline=10&rt=0.123456"

    try:
        req = urllib.request.Request(
            url, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                # 东财 F10 现在要求 Referer, 缺它返回 404
                "Referer": "https://fundf10.eastmoney.com/",
            }
        )

        with urllib.request.urlopen(req, timeout=10) as response:
            html = response.read().decode("utf-8", "ignore")

            if "暂无数据" in html or len(html) < 100:
                return None

            holdings = parse_holdings_table(html)
            if not holdings:
                return None
            total_stock_ratio = sum(h["ratio"] for h in holdings)

            return {
                "code": fund_code,
                "holdings": holdings,
                "stock_count": len(holdings),
                "total_stock_ratio": total_stock_ratio,
            }

    except Exception:
        return None


def fetch_etf_connect_holdings(fund_code: str, fund_name: str) -> dict[str, Any] | None:
    """获取 ETF 联接基金的持仓数据

    ETF 联接基金主要投资 ETF，所以需要获取其投资的 ETF 的持仓数据

    Args:
        fund_code: 基金代码
        fund_name: 基金名称

    Returns:
        持仓数据
    """

    try:
        url = f"https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=jjcc&code={fund_code}&topline=10&rt=0.123456"

        req = urllib.request.Request(
            url, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                "Referer": "https://fundf10.eastmoney.com/",
            }
        )

        with urllib.request.urlopen(req, timeout=10) as response:
            html = response.read().decode("utf-8", "ignore")

            if "暂无数据" in html or len(html) < 100:
                return None

            holdings = parse_holdings_table(html)
            if holdings:
                total_stock_ratio = sum(h["ratio"] for h in holdings)
                return {
                    "code": fund_code,
                    "holdings": holdings,
                    "stock_count": len(holdings),
                    "total_stock_ratio": total_stock_ratio,
                    "is_etf_connect": True,
                }

            return None

    except Exception:
        return None


def get_fund_type_description(fund_code: str, fund_name: str) -> str:
    """根据基金代码和名称判断基金类型"""
    fund_name_lower = fund_name.lower()

    if (
        "qdii" in fund_name_lower
        or "纳斯达克" in fund_name
        or "标普" in fund_name
        or "恒生" in fund_name
        or "港股" in fund_name
        or "亚洲" in fund_name
        or "全球" in fund_name
        or "环球" in fund_name
    ):
        return "QDII基金(投资海外)"

    if "etf" in fund_name_lower and "联接" in fund_name:
        return "ETF联接基金(主要投资ETF)"

    if "etf" in fund_name_lower:
        return "ETF基金"

    if "黄金" in fund_name or "油气" in fund_name or "原油" in fund_name or "商品" in fund_name:
        return "商品基金(投资商品而非股票)"

    if "lof" in fund_name_lower:
        return "LOF基金"

    if "债券" in fund_name or "债" in fund_name:
        return "债券基金"

    if "货币" in fund_name:
        return "货币基金"

    if "指数" in fund_name:
        return "指数基金"

    return "混合/股票基金(数据可能未更新)"


def analyze_my_fund_holdings(min_stock_ratio: float = 20.0, exclude_bond: bool = True):
    """分析你投资的基金持有的股票

    Args:
        min_stock_ratio: 最小股票仓位比例筛选，默认20%
        exclude_bond: 是否排除债券类型基金，默认True
    """
    console = Console()

    fund_products = get_fund_products()

    if not fund_products:
        console.print("[red]❌ 没有找到基金产品[/red]")
        return

    console.print("\n[bold cyan]📊 我的基金持仓分析[/bold cyan]")
    console.print(f"找到 {len(fund_products)} 个基金产品")
    filter_desc = []
    if min_stock_ratio > 0:
        filter_desc.append(f"股票仓位 >= {min_stock_ratio}%")
    if exclude_bond:
        filter_desc.append("排除债券类型基金")
    if filter_desc:
        console.print(f"[yellow]筛选条件: {', '.join(filter_desc)}[/yellow]\n")
    else:
        console.print("")

    console.print("[cyan]正在获取基金持仓数据...[/cyan]")

    all_fund_holdings = []
    stock_summary: dict[str, dict] = {}
    fund_stock_ratios: list[dict[str, Any]] = []
    high_ratio_funds: list[dict[str, Any]] = []

    commodity_funds = []

    for fund in fund_products:
        fund_code = fund.get("code", "")
        fund_name = fund.get("name", "")
        fund_type = fund.get("type", "")

        if not fund_code:
            continue

        # 债券/固收类: type 含"债" 或名称含"债券/债"（覆盖"债券基金（美元）"等新类型）
        if exclude_bond and ("债" in fund_type or "债券" in fund_name or "债基" in fund_type):
            console.print(f"  [dim]⏭️ {fund_name} ({fund_code}) - 债券类型，跳过[/dim]")
            continue

        # 货币/现金类（含美元货币基金）
        if any(k in fund_name for k in ["货币", "现金"]):
            console.print(f"  [dim]⏭️ {fund_name} ({fund_code}) - 货币/现金，跳过[/dim]")
            continue

        fund_name.lower()
        is_commodity = any(k in fund_name for k in ["黄金", "油气", "原油", "商品"])

        if is_commodity:
            commodity_funds.append({"code": fund_code, "name": fund_name})
            console.print(f"  [dim]⏭️ {fund_name} ({fund_code}) - 商品基金(投资商品而非股票)，跳过[/dim]")
            continue

        console.print(f"  [cyan]获取 {fund_name} ({fund_code})...[/cyan]")

        holdings_data = fetch_fund_holdings_eastmoney(fund_code)

        if holdings_data and holdings_data.get("holdings"):
            # 加 name 供 merge_duplicates 使用（同基金多账户去重靠 code）
            all_fund_holdings.append({**holdings_data, "name": fund_name})
            total_stock_ratio = holdings_data.get("total_stock_ratio", 0)
            fund_stock_ratios.append(
                {
                    "name": fund_name,
                    "code": fund_code,
                    "stock_ratio": total_stock_ratio,
                    "stock_count": len(holdings_data["holdings"]),
                    "type": fund_type,
                }
            )

            if total_stock_ratio >= min_stock_ratio:
                high_ratio_funds.append(
                    {
                        "name": fund_name,
                        "code": fund_code,
                        "stock_ratio": total_stock_ratio,
                        "stock_count": len(holdings_data["holdings"]),
                        "type": fund.get("type", ""),
                        "holdings": holdings_data["holdings"],
                    }
                )
                console.print(
                    f"    [green]✅ 获取到 {len(holdings_data['holdings'])} 只持仓股票，股票仓位: {total_stock_ratio:.2f}%[/green]"
                )
            else:
                console.print(f"    [dim]⏭️ 股票仓位 {total_stock_ratio:.2f}% < {min_stock_ratio}%，跳过[/dim]")

            if total_stock_ratio >= min_stock_ratio:
                for stock in holdings_data["holdings"]:
                    stock_code = normalize_stock_code(stock["code"])
                    stock_name = stock["name"]
                    ratio = stock["ratio"]

                    if stock_code not in stock_summary:
                        stock_summary[stock_code] = {
                            "name": stock_name,
                            "total_ratio": ratio,
                            "fund_ratios": [(fund_name, ratio)],
                        }
                    else:
                        stock_summary[stock_code]["total_ratio"] += ratio
                        stock_summary[stock_code]["fund_ratios"].append((fund_name, ratio))
        else:
            pass

    # ---- 重复持仓报告（同一股票被 ≥2 只基金持有; 同基金多账户已去重）----
    duplicate_stocks = merge_duplicates(all_fund_holdings)
    dup = [d for d in duplicate_stocks if len(d["funds"]) >= 2]
    if dup:
        console.print("\n[bold cyan]🔁 重复持仓股票（被 ≥2 只基金持有）[/bold cyan]")
        dup_table = Table(title=f"重复持仓（{len(dup)} 只, 同基金多账户已去重）", show_lines=False)
        dup_table.add_column("代码", style="cyan", width=8)
        dup_table.add_column("名称", style="white", width=10)
        dup_table.add_column("市场", style="magenta", width=8)
        dup_table.add_column("基金数", justify="center", style="yellow", width=6)
        dup_table.add_column("最大权重", justify="right", style="green", width=8)
        dup_table.add_column("基金明细", style="white", width=60)
        for d in dup[:30]:
            fund_str = " | ".join(f"{x['fund'][:10]} {x['ratio']}%" for x in d["funds"])
            dup_table.add_row(str(d["code"]), d["name"][:8], d.get("market", ""),
                              str(len(d["funds"])), f"{d['max_ratio']:.2f}%", fund_str[:60])
        console.print(dup_table)

    if not high_ratio_funds:
        console.print(f"[red]❌ 没有找到股票仓位 >= {min_stock_ratio}% 的基金[/red]")
        console.print("[yellow]💡 提示: 使用 --all 参数查看所有基金，或使用 --min-ratio 调整筛选条件[/yellow]")
        return

    console.print(f"\n[green]✅ 找到 {len(high_ratio_funds)} 只高仓位基金（股票仓位 >= {min_stock_ratio}%）[/green]")

    high_ratio_funds.sort(key=lambda x: x["stock_ratio"], reverse=True)

    table = Table(title=f"📊 高仓位基金汇总（股票仓位 >= {min_stock_ratio}%）", show_lines=False)
    table.add_column("序号", style="cyan", width=6)
    table.add_column("代码", style="cyan", width=10)
    table.add_column("名称", style="white", width=25)
    table.add_column("股票仓位", justify="right", style="yellow", width=10)
    table.add_column("持股数", justify="center", style="green", width=8)
    table.add_column("类型", style="magenta", width=8)

    for i, fund in enumerate(high_ratio_funds, 1):
        stock_ratio = fund["stock_ratio"]
        if stock_ratio > 80:
            ratio_style = "[red]"
        elif stock_ratio > 50:
            ratio_style = "[yellow]"
        else:
            ratio_style = "[green]"

        table.add_row(
            str(i),
            fund["code"],
            fund["name"][:22],
            f"{ratio_style}{stock_ratio:.2f}%[/]",
            str(fund["stock_count"]),
            fund.get("type", ""),
        )

    console.print(table)

    sorted_stocks = sorted(stock_summary.items(), key=lambda x: x[1]["total_ratio"], reverse=True)

    console.print("\n[cyan]正在获取股票实时价格和行业信息...[/cyan]")

    top_stock_codes = [code for code, _ in sorted_stocks[:50]]
    price_data = fetch_stock_realtime_price(top_stock_codes)

    console.print("[cyan]正在获取行业信息（可能需要一些时间）...[/cyan]")
    industry_data = fetch_stock_industry_batch(top_stock_codes[:30])

    industry_summary: dict[str, float] = {}
    for stock_code, stock_data in sorted_stocks[:50]:
        industry = industry_data.get(stock_code, "其他")
        stock_data["industry"] = industry
        if industry not in industry_summary:
            industry_summary[industry] = 0.0
        industry_summary[industry] += stock_data["total_ratio"]

    sorted_industries = sorted(industry_summary.items(), key=lambda x: x[1], reverse=True)

    table = Table(title="📈 我的基金重仓股票汇总 (持仓比例=各基金持仓比例之和)", show_lines=False)
    table.add_column("排名", style="cyan", width=6)
    table.add_column("代码", style="cyan", width=10)
    table.add_column("名称", style="white", width=10)
    table.add_column("现价", justify="right", style="yellow", width=10)
    table.add_column("涨跌", justify="right", width=10)
    table.add_column("持仓比例", justify="right", style="green", width=10)
    table.add_column("基金数", justify="center", style="blue", width=8)
    table.add_column("行业", style="magenta", width=10)

    for i, (stock_code, stock_data) in enumerate(sorted_stocks[:30], 1):
        price_info = price_data.get(stock_code, {})
        price = price_info.get("price", "-")
        change = price_info.get("change", "-")

        price_str = f"{price:.2f}" if isinstance(price, (int, float)) and price > 0 else "-"

        if isinstance(change, (int, float)):
            if change > 0:
                change_str = f"[red]+{change:.2f}%[/red]"
            elif change < 0:
                change_str = f"[green]{change:.2f}%[/green]"
            else:
                change_str = f"{change:.2f}%"
        else:
            change_str = "-"

        industry = stock_data.get("industry", "其他")
        fund_count = len(stock_data.get("fund_ratios", []))

        table.add_row(
            str(i),
            stock_code,
            stock_data["name"][:8],
            price_str,
            change_str,
            f"{stock_data['total_ratio']:.2f}%",
            str(fund_count),
            industry[:8] if len(industry) > 8 else industry,
        )

    console.print(table)

    if sorted_industries:
        table = Table(title="🏭 行业分布统计", show_lines=False)
        table.add_column("排名", style="cyan", width=6)
        table.add_column("行业", style="white", width=20)
        table.add_column("持仓比例", justify="right", style="yellow", width=12)
        table.add_column("占比", justify="right", style="green", width=10)

        total_ratio = sum(industry_summary.values())
        for i, (industry, ratio) in enumerate(sorted_industries[:15], 1):
            percent = (ratio / total_ratio * 100) if total_ratio > 0 else 0
            table.add_row(str(i), industry, f"{ratio:.2f}%", f"{percent:.1f}%")

        console.print(table)

    output_dir = "output/fund_analysis"
    os.makedirs(output_dir, exist_ok=True)

    result = {
        "analyze_time": datetime.now().isoformat(),
        "fund_count": len(all_fund_holdings),
        "stock_count": len(stock_summary),
        "industry_distribution": dict(sorted_industries),
        "top_stocks": [
            {
                "code": k,
                "name": v["name"],
                "total_ratio": v["total_ratio"],
                "industry": v.get("industry", "其他"),
                "fund_ratios": v.get("fund_ratios", []),
                "price": price_data.get(k, {}).get("price", 0),
                "change": price_data.get(k, {}).get("change", 0),
            }
            for k, v in sorted_stocks[:50]
        ],
        "fund_holdings": all_fund_holdings,
        "fund_stock_ratios": fund_stock_ratios,
        # 重复持仓: 同一股票被 ≥2 只基金持有（同基金多账户已去重; 权重=占各基金净值%, 不可跨基金加总）
        "duplicate_stocks": [d for d in duplicate_stocks if len(d["funds"]) >= 2],
        "disclaimer": (
            "重仓股为季度披露(滞后1-3个月); 主动基金重仓=基金经理选择非指数成分; "
            "权重=占各自基金净值%, 跨基金不可直接加总; 不构成投资建议"
        ),
    }

    with open(f"{output_dir}/my_fund_holding_analysis.json", "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    console.print(f"\n[green]✅ 分析结果已保存到 {output_dir}/my_fund_holding_analysis.json[/green]")

    with open(f"{output_dir}/my_stock_watchlist.txt", "w", encoding="utf-8") as f:
        f.write("# 我的基金重仓股票观察列表\n")
        f.write(f"# 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n")
        for i, (code, data) in enumerate(sorted_stocks[:50], 1):
            industry = data.get("industry", "其他")
            price_info = price_data.get(code, {})
            price = price_info.get("price", 0)
            change = price_info.get("change", 0)
            f.write(
                f"{i:2d}. {data['name']}({code}): 持仓比例 {data['total_ratio']:.2f}%, 行业: {industry}, 现价: {price}, 涨跌: {change}%\n"
            )

    console.print(f"[green]✅ 股票观察列表已保存到 {output_dir}/my_stock_watchlist.txt[/green]")


def show_fund_detail(fund_code: str):
    """显示单只基金的持仓明细"""
    console = Console()

    fund_products = get_fund_products()
    fund_name = ""
    for fund in fund_products:
        if fund.get("code", "") == fund_code:
            fund_name = fund.get("name", "")
            break

    if not fund_name:
        console.print(f"[red]❌ 未找到基金代码: {fund_code}[/red]")
        return

    console.print(f"\n[bold cyan]📊 基金持仓明细: {fund_name} ({fund_code})[/bold cyan]\n")

    holdings_data = fetch_fund_holdings_eastmoney(fund_code)

    if not holdings_data or not holdings_data.get("holdings"):
        console.print("[yellow]⚠️ 未获取到持仓数据（可能是债券基金或货币基金）[/yellow]")
        return

    holdings = holdings_data["holdings"]
    stock_codes = [h["code"] for h in holdings]
    price_data = fetch_stock_realtime_price(stock_codes)

    console.print("[cyan]正在获取行业信息...[/cyan]")

    table = Table(title=f"📋 {fund_name} 持仓明细", show_lines=False)
    table.add_column("排名", style="cyan", width=6)
    table.add_column("代码", style="cyan", width=10)
    table.add_column("名称", style="white", width=12)
    table.add_column("现价", justify="right", style="yellow", width=10)
    table.add_column("涨跌", justify="right", width=10)
    table.add_column("持仓比例", justify="right", style="green", width=10)
    table.add_column("行业", style="magenta", width=12)

    for i, stock in enumerate(holdings, 1):
        stock_code = stock["code"]
        stock_name = stock["name"]
        ratio = stock["ratio"]

        price_info = price_data.get(stock_code, {})
        price = price_info.get("price", "-")
        change = price_info.get("change", "-")

        price_str = f"{price:.2f}" if isinstance(price, (int, float)) and price > 0 else "-"

        if isinstance(change, (int, float)):
            if change > 0:
                change_str = f"[red]+{change:.2f}%[/red]"
            elif change < 0:
                change_str = f"[green]{change:.2f}%[/green]"
            else:
                change_str = f"{change:.2f}%"
        else:
            change_str = "-"

        industry = fetch_stock_industry(stock_code)
        time.sleep(0.05)

        table.add_row(
            str(i),
            stock_code,
            stock_name[:8],
            price_str,
            change_str,
            f"{ratio:.2f}%",
            industry[:10] if len(industry) > 10 else industry,
        )

    console.print(table)


def list_funds():
    """列出所有基金"""
    console = Console()

    fund_products = get_fund_products()

    if not fund_products:
        console.print("[red]❌ 没有找到基金产品[/red]")
        return

    console.print("\n[bold cyan]📋 我投资的基金列表[/bold cyan]")
    console.print(f"共 {len(fund_products)} 个基金产品\n")

    table = Table(show_lines=False)
    table.add_column("序号", style="cyan", width=6)
    table.add_column("代码", style="cyan", width=10)
    table.add_column("名称", style="white", width=30)
    table.add_column("类型", style="yellow", width=8)
    table.add_column("平台", style="green", width=10)

    for i, fund in enumerate(fund_products, 1):
        table.add_row(
            str(i), fund.get("code", ""), fund.get("name", ""), fund.get("type", ""), fund.get("platform", "")
        )

    console.print(table)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="基金持仓分析工具")
    parser.add_argument("--detail", "-d", type=str, help="查看单只基金持仓明细，指定基金代码")
    parser.add_argument("--list", "-l", action="store_true", help="列出所有基金")
    parser.add_argument("--analyze", "-a", action="store_true", help="分析基金持仓汇总")
    parser.add_argument("--min-ratio", "-m", type=float, default=20.0, help="最小股票仓位比例筛选（默认20%%）")
    parser.add_argument("--include-bond", action="store_true", help="包含债券类型基金（默认排除）")
    parser.add_argument("--all", action="store_true", help="分析所有基金（包括低仓位和债券基金）")

    args = parser.parse_args()

    if args.detail:
        show_fund_detail(args.detail)
    elif args.list:
        list_funds()
    elif args.analyze:
        analyze_my_fund_holdings(
            min_stock_ratio=args.min_ratio if not args.all else 0, exclude_bond=not args.include_bond and not args.all
        )
    else:
        analyze_my_fund_holdings(
            min_stock_ratio=args.min_ratio if not args.all else 0, exclude_bond=not args.include_bond and not args.all
        )
