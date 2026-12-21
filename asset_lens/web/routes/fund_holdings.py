"""
Fund Holdings Routes - 基金持仓分析（重仓股 / 重复持仓）API

读 `scripts/fund_holding_analysis.py` 生成的
`output/fund_analysis/my_fund_holding_analysis.json`（gitignored, 本地生成）。
若未生成, 返回 404 + 提示先跑 `make fund-analysis`。

诚实口径: 数据由前端展示时带 disclaimer; 重仓股为季度披露, 不构成投资建议。
"""
import json
import os

from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/fund-holdings", tags=["fund-holdings"])

# asset_lens/web/routes/fund_holdings.py -> up3 = asset-lens 根
_ANALYSIS_PATH = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "..",
    "output", "fund_analysis", "my_fund_holding_analysis.json",
))


@router.get("")
async def fund_holdings_analysis():
    """返回基金持仓分析（重仓股 + 重复持仓 + 诚实披露）。"""
    if not os.path.isfile(_ANALYSIS_PATH):
        return JSONResponse(
            {"ok": False, "error": "尚未生成基金持仓分析", "hint": "先跑 make fund-analysis"},
            status_code=404,
        )
    try:
        with open(_ANALYSIS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:  # pragma: no cover - 文件损坏兜底
        return JSONResponse({"ok": False, "error": f"分析文件读取失败: {exc}"}, status_code=500)
    return {"ok": True, **data}


@router.get("/funds")
async def fund_holdings_funds():
    """仅返回各基金重仓股（前端表格用）。"""
    if not os.path.isfile(_ANALYSIS_PATH):
        return JSONResponse({"ok": False, "error": "尚未生成基金持仓分析"}, status_code=404)
    with open(_ANALYSIS_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return {"ok": True, "funds": data.get("fund_holdings", [])}
