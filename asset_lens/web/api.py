"""
Web API for asset-lens.
Web API 服务 - 提供 REST API 接口

功能:
1. 投资组合分析 API
2. 股票查询 API
3. 策略管理 API
4. 报告生成 API
5. WebSocket 实时数据推送

使用方法:
    uvicorn asset_lens.web.api:app --reload --port 8000

可选鉴权（默认关闭，对外暴露时开启）:
    设置环境变量 ASSET_LENS_WEB_AUTH=1 和 ASSET_LENS_WEB_API_KEYS
    （JSON 对象或逗号分隔的 key 列表，未设时回退到 API_KEYS）。
    开启后所有 /api/* 数据路由需携带 Authorization: Bearer <key>；
    /、/health、/api/v1 不受影响。
"""

import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logger = logging.getLogger(__name__)

# Demo 模式检测
DEMO_MODE = os.getenv("ASSET_LENS_DEMO_MODE", "").lower() in ("true", "1", "yes")


@asynccontextmanager
async def lifespan(app: FastAPI):
    from .aiohttp_session import close_session

    # Demo 模式下自动生成模拟数据
    if DEMO_MODE:
        logger.info("🎭 Demo 模式已启用，正在生成模拟数据...")
        try:
            import sys

            project_root = Path(__file__).parent.parent.parent
            scripts_dir = project_root / "scripts"
            if str(scripts_dir) not in sys.path:
                sys.path.insert(0, str(scripts_dir))

            from seed_demo import generate_demo_csv

            data_dir = project_root / "data" / "sample_data"
            generate_demo_csv(data_dir)
            logger.info("✅ Demo 模拟数据生成完成")
        except Exception as e:
            logger.warning(f"⚠️ Demo 模拟数据生成失败: {e}，将使用已有数据")

    yield
    await close_session()


app = FastAPI(
    title="Asset Lens API",
    description="Personal Asset Operating System API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

CORS_ORIGINS = os.getenv(
    "CORS_ORIGINS", "http://localhost:3000,http://localhost:5173,http://localhost:3002,http://localhost:8080"
).split(",")
# Demo 模式下允许所有来源
if DEMO_MODE or CORS_ORIGINS == ["*"]:
    CORS_ORIGINS = ["*"]
CORS_METHODS = os.getenv("CORS_METHODS", "GET,POST,PUT,DELETE,OPTIONS").split(",")
CORS_HEADERS = os.getenv("CORS_HEADERS", "Content-Type,Authorization,Accept").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=CORS_METHODS,
    allow_headers=CORS_HEADERS,
)

# ---------------------------------------------------------------------------
# 可选 Web 数据路由鉴权（合规加固）
# 默认关闭：本地仪表盘（/、/dashboard、/static、/assets、/health、/api/v1）零影响。
# 对外暴露时开启：export ASSET_LENS_WEB_AUTH=1 ASSET_LENS_WEB_API_KEYS='{"k":"u"}'
#   或复用现有 API_KEYS。开启后所有 /api/* 数据路由需携带 Authorization: Bearer <key>。
# 注意：仅绑定 127.0.0.1 时可不开启；若改绑 0.0.0.0 或走公网，必须开启。
# ---------------------------------------------------------------------------
WEB_AUTH_ENABLED = os.getenv("ASSET_LENS_WEB_AUTH", "").lower() in ("true", "1", "yes")


def _load_web_api_keys() -> set[str]:
    """从 ASSET_LENS_WEB_API_KEYS（JSON 或逗号分隔）读取，回退到 API_KEYS。"""
    raw = os.getenv("ASSET_LENS_WEB_API_KEYS", "")
    if not raw:
        raw = os.getenv("API_KEYS", "")
    if not raw:
        return set()
    try:
        import json as _json

        parsed = _json.loads(raw)
        if isinstance(parsed, dict):
            return set(parsed.keys())
        if isinstance(parsed, list):
            return set(str(k) for k in parsed)
    except (ValueError, TypeError):
        pass
    return {k.strip() for k in raw.split(",") if k.strip()}


WEB_API_KEYS = _load_web_api_keys()


@app.middleware("http")
async def web_auth_middleware(request: Request, call_next):
    """数据路由鉴权：默认放行；开启后校验 Bearer token。"""
    if not WEB_AUTH_ENABLED:
        return await call_next(request)

    path = request.url.path
    # 放行非数据路由：/、/health、/dashboard、/static、/assets 及已自鉴权的 /api/v1。
    if not path.startswith("/api/") or path.startswith("/api/v1"):
        return await call_next(request)

    auth = request.headers.get("authorization", "")
    token = auth.removeprefix("Bearer ").strip() if auth.lower().startswith("bearer ") else ""
    if token and token in WEB_API_KEYS:
        return await call_next(request)

    return JSONResponse(status_code=401, content={"detail": "Unauthorized", "path": path})

from .dashboard_enhanced import router as dashboard_router
from .routes import (
    backup_router,
    chat_router,
    compare_router,
    equity_router,
    fixed_income_router,
    fund_holdings_router,
    market_router,
    ml_router,
    portfolio_router,
    quant_router,
    recommendation_router,
    remaining_router,
    report_router,
    risk_router,
    stock_pool_router,
    stock_router,
    strategy_router,
    system_router,
    trend_router,
    wealth_router,
)

app.include_router(stock_router)
app.include_router(portfolio_router)
app.include_router(quant_router)
app.include_router(strategy_router)
app.include_router(market_router)
app.include_router(compare_router)
app.include_router(risk_router)
app.include_router(system_router)
app.include_router(backup_router)
app.include_router(recommendation_router)
app.include_router(stock_pool_router)
app.include_router(report_router)
app.include_router(dashboard_router)
app.include_router(fund_holdings_router)
app.include_router(ml_router)
app.include_router(chat_router)
app.include_router(wealth_router)
app.include_router(equity_router)
app.include_router(fixed_income_router)
app.include_router(remaining_router)
app.include_router(trend_router)

from asset_lens.api.main import register_exception_handlers
from asset_lens.api.main import router as api_v1_router

app.include_router(api_v1_router)
register_exception_handlers(app)


@app.get("/")
async def root():
    """Dashboard 页面"""
    static_path = Path(__file__).parent / "static" / "index.html"
    if static_path.exists():
        return FileResponse(str(static_path))
    return {
        "name": "Asset Lens API",
        "version": "1.0.0",
        "docs": "/docs",
        "health": "/health",
    }


@app.get("/api/demo/status")
async def demo_status():
    """Demo 模式状态"""
    return {
        "demo_mode": DEMO_MODE,
        "data_mode": "sample" if DEMO_MODE else "normal",
        "message": "Demo 模式 — 数据为模拟展示，不代表真实投资建议" if DEMO_MODE else "正常模式",
    }


@app.get("/health")
async def health_check():
    """健康检查"""
    return {
        "status": "healthy",
        "version": "1.0.0",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/dashboard")
async def dashboard():
    """Dashboard 页面"""
    static_path = Path(__file__).parent / "static" / "index.html"
    if static_path.exists():
        return FileResponse(str(static_path))
    return {"error": "Dashboard not found"}


static_path = Path(__file__).parent / "static"
if static_path.exists():
    app.mount("/static", StaticFiles(directory=str(static_path)), name="static")

    # Vite 构建产物以绝对路径 /assets/ 引用 JS/CSS（见 static/index.html），
    # 需单独挂载，否则浏览器请求 /assets/index-*.js 会 404。
    assets_path = static_path / "assets"
    if assets_path.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_path)), name="assets")

    # Vite 模板把 /vite.svg 作为图标的绝对路径引用。
    vite_icon = static_path / "vite.svg"
    if vite_icon.exists():

        @app.get("/vite.svg", include_in_schema=False)
        async def vite_svg():
            return FileResponse(str(vite_icon))


from .websocket import manager


@app.websocket("/ws/market")
async def websocket_market(websocket: WebSocket):
    """
    WebSocket 实时市场数据推送

    推送内容:
    - 市场指数实时数据
    - 股票池实时行情
    """
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()

            try:
                message = json.loads(data)
                action = message.get("action", "")

                if action == "subscribe":
                    codes = message.get("codes", [])
                    await websocket.send_json(
                        {
                            "type": "subscribed",
                            "codes": codes,
                            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )

                elif action == "ping":
                    await websocket.send_json({"type": "pong"})

                elif action == "get_market_indexes":
                    indexes = await _get_market_indexes()
                    await websocket.send_json(
                        {
                            "type": "market_indexes",
                            "data": indexes,
                            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )

                elif action == "get_stock_quotes":
                    codes = message.get("codes", [])
                    quotes = await _get_stock_quotes(codes)
                    await websocket.send_json(
                        {
                            "type": "stock_quotes",
                            "data": quotes,
                            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )

            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "Invalid JSON"})

    except WebSocketDisconnect:
        manager.disconnect(websocket)


async def _get_market_indexes():
    """获取市场指数数据"""
    # Demo 模式下返回模拟数据
    if DEMO_MODE:
        from .demo_data import get_demo_market_indexes

        return get_demo_market_indexes()

    from .aiohttp_session import async_get

    indexes = []
    index_codes = [
        ("sh000001", "上证指数"),
        ("sz399001", "深证成指"),
        ("sz399006", "创业板指"),
        ("sh000300", "沪深300"),
        ("sh000016", "上证50"),
    ]

    headers = {
        "Referer": "http://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }

    for code, name in index_codes:
        try:
            url = f"http://hq.sinajs.cn/list={code}"
            async with await async_get(url, headers=headers, timeout=3) as response:
                if response.status == 200:
                    content = await response.text()
                    pattern = f'var hq_str_{code}="'
                    start = content.find(pattern)

                    if start != -1:
                        start += len(pattern)
                        end = content.find('";', start)
                        data_str = content[start:end]
                        parts = data_str.split(",")

                        if len(parts) >= 32:
                            indexes.append(
                                {
                                    "code": code,
                                    "name": name,
                                    "price": float(parts[3]) if parts[3] else 0,
                                    "change": float(parts[3]) - float(parts[2]) if parts[3] and parts[2] else 0,
                                    "changePercent": ((float(parts[3]) - float(parts[2])) / float(parts[2]) * 100)
                                    if parts[2] and parts[3]
                                    else 0,
                                }
                            )
        except (ValueError, TypeError) as e:
            logger.debug("参数解析失败: %s", e)

    return indexes


async def _get_stock_quotes(codes: list[str]):
    """获取股票行情数据"""
    # Demo 模式下返回模拟数据
    if DEMO_MODE:
        from .demo_data import get_demo_stock_quote

        return [get_demo_stock_quote(code) for code in codes[:10]]

    from .aiohttp_session import async_get

    quotes = []
    headers = {
        "Referer": "http://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }

    for code in codes[:10]:
        try:
            url = f"http://hq.sinajs.cn/list={code}"
            async with await async_get(url, headers=headers, timeout=3) as response:
                if response.status == 200:
                    content = await response.text()
                    pattern = f'var hq_str_{code}="'
                    start = content.find(pattern)

                    if start != -1:
                        start += len(pattern)
                        end = content.find('";', start)
                        data_str = content[start:end]
                        parts = data_str.split(",")

                        if len(parts) >= 32:
                            current_price = float(parts[3]) if parts[3] else 0
                            prev_close = float(parts[2]) if parts[2] else 0
                            change_percent = ((current_price - prev_close) / prev_close * 100) if prev_close > 0 else 0

                            quotes.append(
                                {
                                    "code": code,
                                    "name": parts[0],
                                    "current_price": current_price,
                                    "change_percent": change_percent,
                                    "volume": float(parts[8]) if parts[8] else 0,
                                    "amount": float(parts[9]) if parts[9] else 0,
                                }
                            )
        except (ValueError, TypeError) as e:
            logger.debug("参数解析失败: %s", e)

    return quotes


@app.get("/api/realtime/status")
async def get_realtime_status():
    """获取实时推送服务状态"""
    return {
        "websocket_connections": len(manager.active_connections),
        "status": "running",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
