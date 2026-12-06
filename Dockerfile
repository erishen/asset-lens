# syntax=docker/dockerfile:1
# asset-lens 运行镜像：CLI + 量化模块（quant）+ 可选 FastAPI Web
# 构建示例：docker build -t asset-lens:latest .
# 国内加速：docker build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple -t asset-lens:latest .
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    # uv 默认 HTTP 超时仅 30s，下载 xgboost(125MB)/scipy(31MB) 等大包会超时 ⇒ 调大。
    UV_HTTP_TIMEOUT=600 \
    UV_HTTP_RETRIES=3

# git: investkit-utils 是 git 源；tzdata: TZ 生效；libgomp1: LightGBM/XGBoost 的 OpenMP 依赖。
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tzdata libgomp1 \
 && ln -snf /usr/share/zoneinfo/${TZ} /etc/localtime \
 && echo ${TZ} > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*

# 默认走官方源；国内网络可用 --build-arg PIP_INDEX_URL=镜像地址 覆盖。
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PIP_INDEX_URL=${PIP_INDEX_URL} \
    UV_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

# pyproject.toml 声明了 readme = "README.md"，所以 README 必须进构建上下文。
COPY pyproject.toml uv.lock README.md ./

# 阶段1：只安装依赖（--no-install-project 不装项目本身）。
# --mount=type=cache 让 uv 下载缓存存进 BuildKit 缓存（不进镜像层），
# 既避免镜像被缓存撑大，又让 pyproject/uv.lock 变更时复用已下载的 wheel。
# 依赖层单独缓存 ⇒ 后续只改源码时此层命中缓存，无需重下 85 个包。
# investkit-utils 由 [tool.uv.sources] 映射为 git 源，pip 不读该配置 ⇒ 必须用 uv + uv.lock。
# xgboost 在 Linux 下强拉 nvidia-nccl-cu12（326MB，仅 CUDA 分布式训练用，CPU 推理用不到），
# 用 --no-install-package 直接从源头跳过，省下载量+镜像体积（否则会卡在慢速大包下载上）。
RUN --mount=type=cache,target=/root/.cache/uv \
    python -m pip install --no-cache-dir uv \
 && uv sync --frozen --no-dev --no-install-project --no-install-package nvidia-nccl-cu12

# 阶段2：COPY 源码后仅安装项目本身（依赖已就绪，秒级），并清理 nvidia/缓存。
COPY asset_lens ./asset_lens
RUN uv sync --frozen --no-dev --no-install-package nvidia-nccl-cu12 \
 && uv pip uninstall --quiet nvidia-nccl-cu12 \
 && rm -rf /app/.venv/lib/python*/site-packages/nvidia \
 && rm -rf /root/.cache/uv

# akshare 的 fund_open_fund_info_em 用 py_mini_racer 跑 JS 解码东方财富页面（基金净值、
# 债券、可转债等接口都走这条路）。py_mini_racer 0.6.0 在 aarch64 上装出来的库名是
# armlibmini_racer.glibc.so，而它的加载器只按 "libmini_racer.<libc>.so" 找 ⇒ 缺这个别名时
# 每晚的基金净值步骤都报 "Native library not available"，每日任务恒为 rc=1。
# 这里按平台补一个同架构副本；x86_64 上 sdist 本来就给对的文件名，条件不成立即跳过。
RUN d="$(ls -d /app/.venv/lib/python*/site-packages/py_mini_racer)" \
 && if [ ! -e "$d/libmini_racer.glibc.so" ] && [ -e "$d/armlibmini_racer.glibc.so" ]; then \
        cp "$d/armlibmini_racer.glibc.so" "$d/libmini_racer.glibc.so"; \
    fi

ENV PATH="/app/.venv/bin:$PATH"

# 与 docker-compose.yml 的卷挂载一一对应，避免挂载时以 root 自动创建目录。
RUN mkdir -p cache data logs reports config

EXPOSE 8000

# 镜像里刻意不声明 HEALTHCHECK：各服务该用什么探针差异太大，写死在镜像里只会变成陷阱。
# 这里曾经是 `python -m asset_lens check`（10s 超时），但该命令实测要 11–100 秒
# （要 import 18 个 CLI 命令模块并抓行情），任何没自己覆盖的服务都会被判 unhealthy ——
# asset-lens-scheduler 就这样一直显示 unhealthy，而它日志里检查其实是全部通过的。
# 现在由 compose 按服务声明：
#   - asset-lens（Web API）：请求 http://127.0.0.1:8000/health
#   - scheduler（排程守护）：`sh /app/scripts/scheduler_health.sh`（读心跳文件判断循环是否推进），
#     任务成败看日志
# 新增服务时请自己补 healthcheck，或明确接受没有探针。

# 默认保活并启动 Web API；跑 CLI 请用：
#   docker compose run --rm asset-lens python -m asset_lens --help
CMD ["uvicorn", "asset_lens.web.api:app", "--host", "0.0.0.0", "--port", "8000"]
