"""fund_holding_analysis.py 修复回归测试（解析/合并/名称匹配）。

不依赖网络: 解析用内联 HTML 样本, 合并/匹配是纯逻辑。
scripts/ 不是包, 用 importlib 直接加载脚本模块。
"""
import importlib.util
import os

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPT = os.path.join(HERE, "..", "scripts", "fund_holding_analysis.py")

_spec = importlib.util.spec_from_file_location("fund_holding_analysis", _SCRIPT)
fha = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(fha)


def _table(rows_html: str) -> str:
    return f"<div class='box'><table>{rows_html}</table></div>"


def _row(*cells: str) -> str:
    tds = "".join(f"<td>{c}</td>" for c in cells)
    return f"<tr>{tds}</tr>"


# ---- parse_holdings_table ----

def test_parse_a_share():
    html = _table(_row("1", "300308", "中际旭创", "", "", "x", "3.78%", "3.36", "2716"))
    h = fha.parse_holdings_table(html)
    assert h == [{"code": "300308", "name": "中际旭创", "ratio": 3.78, "market": "A股"}]


def test_parse_qdii_mixed_markets():
    # QDII: 美股字母代码 / 港股5位 / 韩股6位（海外）
    html = _table(
        _row("1", "FUTU", "富途控股", "", "", "x", "7.46%", "37", "27548")
        + _row("2", "00883", "中国海洋石油", "", "", "x", "9.59%", "1720", "35376")
        + _row("3", "000660", "SK海力士", "", "", "x", "9.89%", "4.13", "36498"),
    )
    h = fha.parse_holdings_table(html)
    assert len(h) == 3
    assert h[0]["market"] == "美股/海外"
    assert h[1]["market"] == "港股"
    assert h[2]["market"] == "A股"  # 6位数字默认标 A股（QDII 海外股由调用方知悉）


def test_parse_only_latest_quarter():
    # 多个季度表（新→旧）, 只取第一个
    q3 = _table(_row("1", "300308", "中际旭创", "", "", "x", "3.78%", "3", "1"))
    q2 = _table(_row("1", "600519", "贵州茅台", "", "", "x", "2.50%", "3", "1"))
    html = q3 + q2
    h = fha.parse_holdings_table(html)
    assert len(h) == 1 and h[0]["code"] == "300308"


def test_parse_skips_non_stock_rows():
    html = _table(_row("序号", "代码", "名称", "最新价", "涨跌", "资讯", "占净值", "持股", "市值"))
    assert fha.parse_holdings_table(html) == []


def test_parse_empty():
    assert fha.parse_holdings_table("暂无数据") == []


# ---- merge_duplicates ----

def test_merge_dedup_same_fund_multi_account():
    # 同一基金代码两个账户(支付宝+招商) → 只算 1 只基金
    funds = [
        {"name": "国联安沪深300增强A", "code": "020220",
         "holdings": [{"code": "601318", "name": "中国平安", "ratio": 2.54, "market": "A股"}]},
        {"name": "国联安沪深300增强A", "code": "020220",  # 另一账户, 同一基金
         "holdings": [{"code": "601318", "name": "中国平安", "ratio": 2.54, "market": "A股"}]},
        {"name": "南方沪深300增强", "code": "009059",
         "holdings": [{"code": "601318", "name": "中国平安", "ratio": 2.98, "market": "A股"}]},
    ]
    dup = fha.merge_duplicates(funds)
    entry = next(d for d in dup if d["code"] == "601318")
    assert len(entry["funds"]) == 2  # 020220 + 009059, 不是 3


def test_merge_ranking_by_fund_count():
    funds = [
        {"name": "A", "code": "1", "holdings": [{"code": "X", "name": "股X", "ratio": 1.0, "market": "A股"}]},
        {"name": "B", "code": "2", "holdings": [{"code": "X", "name": "股X", "ratio": 2.0, "market": "A股"}]},
        {"name": "C", "code": "3", "holdings": [{"code": "Y", "name": "股Y", "ratio": 9.0, "market": "A股"}]},
    ]
    dup = fha.merge_duplicates(funds)
    assert dup[0]["code"] == "X" and len(dup[0]["funds"]) == 2  # 重复优先
    assert dup[1]["code"] == "Y"


# ---- match_fund_code ----

def test_match_fund_code_override():
    assert fha.match_fund_code("摩根港股红利指数A") == "005051"


def test_match_fund_code_config_keyword(monkeypatch):
    """名称关键词命中 config 映射。

    映射来源是 config/fund_stock_codes.json，属个人数据、不入库，CI 上没有
    这个文件（_fund_config 会退化成空表）。这里注入固定映射，别让测试依赖
    本机有没有那份私有配置——那正是它之前在 CI 上红的原因。
    """
    monkeypatch.setattr(fha, "_FUND_CONFIG_CACHE", {
        "funds": [
            {"code": "018044", "keywords": ["天弘纳斯达克100", "纳斯达克100指数"]},
            {"code": "020220", "keywords": ["国联安沪深300指数增强"]},
        ],
        "stocks": [],
    })
    assert fha.match_fund_code("天弘纳斯达克100指数（QDII）C") == "018044"
    assert fha.match_fund_code("国联安沪深300指数增强A") == "020220"


def test_match_fund_code_real_config_is_readable(monkeypatch):
    """有真实配置文件时应能被 _fund_config 读成 {code, keywords} 结构。

    只在本机存在该文件时验证读取路径本身；CI 上跳过，不制造假红。
    """
    cfg = os.path.join(HERE, "..", "config", "fund_stock_codes.json")
    if not os.path.exists(cfg):
        pytest.skip("本机无 config/fund_stock_codes.json（不入库）")
    monkeypatch.setattr(fha, "_FUND_CONFIG_CACHE", None)
    loaded = fha._fund_config()
    assert isinstance(loaded, dict) and "funds" in loaded
    for fund in loaded["funds"]:
        assert "code" in fund and isinstance(fund.get("keywords"), list)


def test_match_fund_code_unknown():
    assert fha.match_fund_code("完全不存在的基金") == ""


# ---- _guess_market ----

@pytest.mark.parametrize("code,market", [
    ("300308", "A股"), ("00883", "港股"), ("FUTU", "美股/海外"),
    ("00700", "港股"), ("600519", "A股"),
])
def test_guess_market(code, market):
    assert fha._guess_market(code) == market
