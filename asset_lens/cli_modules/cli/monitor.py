"""
Monitor CLI commands for asset-lens.
监控命令模块 - 包含 run-daily-tasks, task-status, market-environment, personal-data
"""

import json
import time

import click


class _StageTimings:
    """每日任务的分阶段计时，每步结束就落盘，用来定位卡住的是哪个数据源。

    写入 logs/daily-timings.json（覆盖式，只保留最近一次运行）。
    任务被排程的 timeout 强杀时，文件里 status=in_progress、current_stage 就是
    最后开始的那一步，不会因为没跑到结尾而什么都没有。
    """

    def __init__(self, path, started) -> None:
        self.path = path
        self.started = started
        self.stages: list[dict] = []
        self.current_stage: str | None = None
        self._run_started = time.monotonic()
        self._stage_started = 0.0
        self._write_failed = False

    def begin(self, stage: str) -> None:
        """标记某一步开始（含网络拉取，卡在这里就会留在文件里）"""
        self.current_stage = stage
        self._stage_started = time.monotonic()
        self._flush("in_progress")

    def end(self, status: str = "ok") -> None:
        """标记当前这一步结束，记录耗时；没有进行中的步骤时什么也不做"""
        if self.current_stage is None:
            return

        seconds = time.monotonic() - self._stage_started
        self.stages.append(
            {"stage": self.current_stage, "status": status, "seconds": round(seconds, 1)}
        )
        click.echo(f"   ⏱️ {self.current_stage} 耗时 {seconds:.1f}s（{status}）")
        self.current_stage = None
        self._flush("in_progress")

    def finish(self, status: str) -> None:
        """标记整次运行结束并落盘最终状态"""
        self.current_stage = None
        self._flush(status)

    def _flush(self, status: str) -> None:
        payload = {
            "date": self.started.strftime("%Y-%m-%d"),
            "started_at": self.started.strftime("%Y-%m-%d %H:%M:%S"),
            "status": status,
            "current_stage": self.current_stage,
            "elapsed_seconds": round(time.monotonic() - self._run_started, 1),
            "stages": self.stages,
        }

        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            # 写不了状态不能影响任务本身；只提示一次，避免每步都刷屏
            if not self._write_failed:
                self._write_failed = True
                click.echo(f"   ⚠️ 阶段计时状态写入失败（不影响任务）: {e}", err=True)


def register_monitor_commands(cli: click.Group) -> None:
    """注册监控命令到 CLI 组"""

    @cli.command()
    @click.option("--data-mode", type=click.Choice(["sample", "real"]), help="数据模式")
    @click.option("--skip-report", is_flag=True, help="跳过报告生成")
    def run_daily_tasks(data_mode: str | None, skip_report: bool):
        """运行每日任务（更新数据 + 生成报告）"""
        from datetime import datetime

        from asset_lens.cli_modules.cli.helpers import setup_data_mode
        from asset_lens.config import config

        setup_data_mode(data_mode)

        start_time = datetime.now()
        click.echo("\n📊 运行每日任务")
        click.echo("=" * 60)
        click.echo(f"开始时间: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")

        timings = _StageTimings(config.project_root / "logs" / "daily-timings.json", start_time)
        timings_path_display = "logs/daily-timings.json"

        results = {"success": 0, "failed": 0, "skipped": 0}

        click.echo("\n1️⃣ 更新市场指数数据...")
        try:
            from asset_lens.data.enhanced_market_data_fetcher import enhanced_market_data_fetcher

            timings.begin("国内指数")
            domestic = enhanced_market_data_fetcher.fetch_all_domestic_indexes()
            domestic_data = (domestic or {}).get("指数数据", {})
            domestic_ok = bool(domestic_data)
            timings.end("ok" if domestic_ok else "failed")

            timings.begin("海外指数")
            foreign = enhanced_market_data_fetcher.fetch_all_foreign_indexes()
            foreign_data = (foreign or {}).get("指数数据", {})
            foreign_ok = bool(foreign_data)
            timings.end("ok" if foreign_ok else "failed")

            if domestic_ok or foreign_ok:
                # 国内指数部分成功时会把缺失的用上一份数据补上，这里把缺哪几个直接说出来，
                # 不然日志里只有「国内: 7个」，看不出当天有抓取失败。
                missing_codes = (domestic or {}).get("缺失指数") or []
                missing_names = (domestic or {}).get("缺失指数名称") or {}
                missing_note = ""
                if missing_codes:
                    missing_note = "，国内缺 {} 个: {}".format(
                        len(missing_codes),
                        "、".join(f"{missing_names.get(c, c)}({c})" for c in missing_codes),
                    )
                # 海外指数同理：部分成功时缺失的已沿用上一份数据，缺哪几个直接报出来。
                foreign_missing = (foreign or {}).get("缺失指数") or []
                foreign_missing_names = (foreign or {}).get("缺失指数名称") or {}
                if foreign_missing:
                    missing_note += "，海外缺 {} 个: {}".format(
                        len(foreign_missing),
                        "、".join(f"{foreign_missing_names.get(c, c)}({c})" for c in foreign_missing),
                    )
                click.echo(
                    f"   ✅ 市场指数数据更新成功 (国内: {len(domestic_data)}个, 海外: {len(foreign_data)}个){missing_note}"
                )
                results["success"] += 1
            else:
                click.echo("   ⚠️ 市场指数数据更新失败")
                results["failed"] += 1
        except Exception as e:
            timings.end("error")
            click.echo(f"   ❌ 市场指数数据更新失败: {e}")
            results["failed"] += 1

        click.echo("\n2️⃣ 更新基金净值数据...")
        try:
            from asset_lens.data.fund_fetcher import fetch_portfolio_fund_quotes

            timings.begin("基金净值")
            result = fetch_portfolio_fund_quotes()
            timings.end("error" if result is None else ("ok" if result.get("data") else "空"))
            if result and result.get("data"):
                click.echo(f"   ✅ 成功更新 {len(result['data'])} 只基金净值")
                results["success"] += 1
            else:
                click.echo("   ⚠️ 未获取到基金净值数据")
                results["skipped"] += 1
        except Exception as e:
            timings.end("error")
            click.echo(f"   ❌ 基金净值更新失败: {e}")
            results["failed"] += 1

        click.echo("\n3️⃣ 更新股票行情数据...")
        try:
            from asset_lens.data.stock_fetcher import stock_fetcher

            stock_codes_map = stock_fetcher._load_stock_codes_config()
            stock_codes = list(set(stock_codes_map.values()))
            if stock_codes:
                timings.begin("股票行情")
                result = stock_fetcher.fetch_multiple_stocks(stock_codes)
                timings.end("ok" if result and result.get("data") else "空")
                if result and result.get("data"):
                    click.echo(f"   ✅ 成功更新 {len(result['data'])} 只股票行情")
                    results["success"] += 1
                else:
                    click.echo("   ⚠️ 未获取到股票行情数据")
                    results["skipped"] += 1
            else:
                click.echo("   ℹ️ 没有配置股票代码，跳过")
                results["skipped"] += 1
        except Exception as e:
            timings.end("error")
            click.echo(f"   ❌ 股票行情更新失败: {e}")
            results["failed"] += 1

        if not skip_report:
            click.echo("\n4️⃣ 生成投资报告...")
            try:
                from asset_lens.cli_modules.cli.helpers import get_hkd_rate, get_usd_rate, load_products
                from asset_lens.data.models import Portfolio
                from asset_lens.report.analyzer import report_generator

                timings.begin("投资报告")
                products = load_products()
                usd_rate = get_usd_rate()
                hkd_rate = get_hkd_rate()
                portfolio = Portfolio(products=products, usd_rate=usd_rate, hkd_rate=hkd_rate)
                report = report_generator.generate_analysis_report(portfolio)
                report_generator.print_console_report(report)
                report_generator.save_json_report(report, config.output_path)
                timings.end("ok")
                click.echo("   ✅ 投资报告生成成功")
                results["success"] += 1
            except Exception as e:
                timings.end("error")
                click.echo(f"   ❌ 报告生成失败: {e}")
                results["failed"] += 1
        else:
            click.echo("\n4️⃣ 生成投资报告... (已跳过)")
            results["skipped"] += 1

        end_time = datetime.now()
        duration = (end_time - start_time).total_seconds()

        click.echo("\n" + "=" * 60)
        click.echo("📊 任务执行汇总:")
        click.echo(f"   ✅ 成功: {results['success']}")
        click.echo(f"   ❌ 失败: {results['failed']}")
        click.echo(f"   ⏭️ 跳过: {results['skipped']}")
        click.echo(f"   ⏱️ 耗时: {duration:.1f} 秒")
        click.echo(f"   🕐 结束时间: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")

        timings.finish("ok" if results["failed"] == 0 else "failed")
        click.echo(f"   📝 分阶段耗时已写入: {timings_path_display}")

        if results["failed"] == 0:
            click.echo("\n✅ 每日任务完成！")
        else:
            # 有任务失败就以非零码退出：排程脚本靠 rc 判断当天算不算完成，
            # 以前这里恒退 0，导致 `daily update finished rc=0` 这行日志毫无意义。
            click.echo(
                f"\n❌ 每日任务失败 {results['failed']} 项（成功 {results['success']} / 跳过 {results['skipped']}）"
            )
            click.echo("   退出码 1；排程容器不会写当天完成标记，会按上限重试")
            raise SystemExit(1)

    @cli.command("update-foreign-indexes")
    @click.option("--data-mode", type=click.Choice(["sample", "real"]), help="数据模式")
    def update_foreign_indexes(data_mode: str | None):
        """只刷新海外指数缓存（美股收盘后补抓一次，不必等每日任务那一轮）

        每日任务 22:30（北京时间）= 美东 09:30，正好是美股开盘那一刻，所以那一轮能拿到的
        最新收盘永远是「前一交易日」。这个命令单独放在美股收盘（美东 16:00 ≈ 北京 04:00–05:00）
        之后跑，当天早上就能把上一个美东交易日的收盘落盘。
        """
        from asset_lens.cli_modules.cli.helpers import setup_data_mode
        from asset_lens.data.enhanced_market_data_fetcher import enhanced_market_data_fetcher

        setup_data_mode(data_mode)

        click.echo("\n🌍 更新海外指数")
        click.echo("=" * 60)

        result = enhanced_market_data_fetcher.fetch_all_foreign_indexes()
        data = (result or {}).get("指数数据", {})

        if not data:
            # 一个都没抓到：fetcher 不会覆盖盘上原有缓存，这里只负责让排程看到失败码。
            click.echo("   ❌ 海外指数全部抓取失败，保留原有缓存未覆盖", err=True)
            raise SystemExit(1)

        for name, record in data.items():
            click.echo(
                "   {} {} 数据日期 {}（{}）".format(
                    name,
                    record.get("最新价"),
                    record.get("数据日期"),
                    record.get("数据来源"),
                )
            )

        missing = (result or {}).get("缺失指数") or []
        if missing:
            names = (result or {}).get("缺失指数名称") or {}
            click.echo(
                "   ⚠️ 抓取状态: {}，缺失 {} 个: {}（已沿用上次数据）".format(
                    (result or {}).get("抓取状态"),
                    len(missing),
                    "、".join(f"{names.get(c, c)}({c})" for c in missing),
                )
            )
        else:
            click.echo(f"   ✅ 抓取状态: {(result or {}).get('抓取状态')}")

    @cli.command()
    def task_status():
        """显示任务状态（缓存数据时效性）"""
        import json
        from datetime import date, datetime

        from asset_lens.config import config

        click.echo("\n📊 任务状态（数据时效性）")
        click.echo("=" * 60)

        cache_dir = config.cache_path

        # 文件名必须和各 fetcher 真正写入的一致：
        #   指数 —— enhanced_market_data_fetcher.domestic_cache_file / foreign_cache_file
        #           （分别落盘在 domestic_index_fetcher / foreign_index_fetcher 的
        #            fetch_all_*_indexes 末尾）；
        #   其余 —— providers/cache.py 的 save_file(filename, ...)。
        # 以前这里查的是 market_index_domestic.json / market_index_foreign.json，
        # 那是早期遗留的文件名，早已无人写入，所以状态永远显示「过期」，
        # 和当天数据到底更新没更新无关。
        date_keys = ("数据日期", "nav_date", "update_time", "date", "日期")
        sources = [
            ("国内指数", "domestic_indexes.json", "更新时间"),
            ("海外指数", "foreign_indexes.json", "更新时间"),
            ("基金净值", "fund_quotes.json", "update_time"),
            ("股票行情", "stock_quotes.json", "update_time"),
            ("市场股票", "market_stocks.json", "update_time"),
        ]

        def _parse_date(raw) -> date | None:
            """接受 'YYYY-MM-DD[ HH:MM[:SS]]'，解析不出返回 None。"""
            if not isinstance(raw, str):
                return None
            text = raw.strip()[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    return datetime.strptime(text, fmt).date()
                except ValueError:
                    continue
            return None

        def _collect(node, key: str, found: list, depth: int = 0) -> None:
            """递归收集 key 字段的日期：各家 JSON 层级不同，不硬编码路径。"""
            if depth > 4:
                return
            if isinstance(node, dict):
                for k, v in node.items():
                    if k == key:
                        parsed = _parse_date(v)
                        if parsed:
                            found.append(parsed)
                    elif isinstance(v, dict | list):
                        _collect(v, key, found, depth + 1)
            elif isinstance(node, list):
                for item in node:
                    _collect(item, key, found, depth + 1)

        click.echo("\n📁 缓存文件状态（按数据自带日期判断）:")
        all_fresh = True
        today = date.today()

        for name, filename, stamp_key in sources:
            filepath = cache_dir / filename
            if not filepath.exists():
                click.echo(f"  {name}: ❌ 文件不存在 cache/{filename}")
                all_fresh = False
                continue

            written = datetime.fromtimestamp(filepath.stat().st_mtime)
            try:
                with open(filepath, encoding="utf-8") as f:
                    payload = json.load(f)
            except (OSError, json.JSONDecodeError) as exc:
                click.echo(f"  {name}: ❌ 无法读取 cache/{filename}: {exc}")
                all_fresh = False
                continue

            # 业务日期优先用记录自带字段；都没有时退回顶层写入时间，再退回文件时间。
            found: list = []
            for key in date_keys:
                _collect(payload, key, found)
            note = "数据日期"
            if not found:
                fallback = payload.get(stamp_key) if isinstance(payload, dict) else None
                parsed = _parse_date(fallback)
                if parsed is None:
                    parsed = written.date()
                    note = "文件时间（无数据日期）"
                found = [parsed]

            newest, oldest = max(found), min(found)
            age_days = (today - newest).days
            span = f"{oldest}~{newest}" if oldest != newest else str(newest)

            if age_days <= 0:
                status = "✅ 新鲜"
            elif age_days == 1:
                # 正常滞后一天：净值本身就是 T-1，周末看到的是上一个交易日
                status = "🕐 滞后 1 天"
            else:
                status = f"❌ 过期 {age_days} 天"
                all_fresh = False

            # 国内指数部分抓取时，缺失的指数已用上一份数据补上，但内容是旧的：
            # 这里直接把缺哪几个列出来，避免「新鲜」掩盖掉某几个指数没更新。
            missing_codes = payload.get("缺失指数") if isinstance(payload, dict) else None
            missing_note = ""
            if isinstance(missing_codes, list) and missing_codes:
                missing_names = payload.get("缺失指数名称") or {}
                missing_note = "，缺 {} 个: {}".format(
                    len(missing_codes),
                    "、".join(f"{missing_names.get(c, c)}({c})" for c in missing_codes),
                )
                all_fresh = False

            click.echo(f"  {name}: {status}（{note} {span}，文件写入 {written:%m-%d %H:%M}）{missing_note}")

        click.echo("\n📈 建议操作:")
        if all_fresh:
            click.echo("  ✅ 数据状态良好，无需更新")
        else:
            click.echo("  💡 运行 'asset-lens run-daily-tasks' 更新数据")
            click.echo("  💡 或运行 'make update-all-data' 一键更新")

    @cli.command()
    @click.option("--report-type", type=click.Choice(["daily", "weekly"]), default="daily", help="报告类型")
    def market_environment(report_type: str):
        """显示市场环境"""
        from asset_lens.data.enhanced_market_data_fetcher import enhanced_market_data_fetcher

        click.echo("\n📊 市场环境分析")
        click.echo("=" * 60)
        click.echo(f"报告类型: {report_type}")

        try:
            domestic = enhanced_market_data_fetcher.fetch_all_domestic_indexes()
            foreign = enhanced_market_data_fetcher.fetch_all_foreign_indexes()

            click.echo("\n📈 国内指数:")
            domestic_data = (domestic or {}).get("指数数据", {})
            if domestic_data:
                for name, data in list(domestic_data.items())[:10]:
                    change = data.get("涨跌幅", 0)
                    if isinstance(change, str):
                        change = float(change.replace("%", ""))
                    change_str = f"{change:+.2f}%"
                    if change > 0:
                        click.echo(f"  📈 {name}: {change_str}")
                    elif change < 0:
                        click.echo(f"  📉 {name}: {change_str}")
                    else:
                        click.echo(f"  ➡️ {name}: {change_str}")
            else:
                click.echo("  ⚠️ 无国内指数数据")

            click.echo("\n🌍 海外指数:")
            foreign_data = (foreign or {}).get("指数数据", {})
            if foreign_data:
                for name, data in list(foreign_data.items())[:5]:
                    change = data.get("涨跌幅", 0)
                    if isinstance(change, str):
                        change = float(change.replace("%", ""))
                    change_str = f"{change:+.2f}%"
                    click.echo(f"  {name}: {change_str}")
            else:
                click.echo("  ⚠️ 无海外指数数据")

            click.echo("\n✅ 分析完成！")

        except Exception as e:
            click.echo(f"❌ 分析失败: {e}", err=True)

    @cli.command()
    @click.option("--data-mode", type=click.Choice(["sample", "real"]), help="数据模式")
    def personal_data(data_mode: str | None):
        """管理个人数据"""
        from asset_lens.cli_modules.cli.helpers import setup_data_mode
        from asset_lens.config import config
        from asset_lens.data.csv_parser import CSVParser

        setup_data_mode(data_mode)

        click.echo("\n📊 个人数据管理")
        click.echo("=" * 60)

        try:
            products = CSVParser.load_data()

            click.echo("\n📈 数据概览:")
            click.echo(f"  数据目录: {config.data_path}")
            click.echo(f"  产品数量: {len(products)}")
            click.echo(f"  缓存路径: {config.cache_path}")

            if products:
                total_value = sum(p.current_amount or 0 for p in products)
                click.echo(f"  总资产: ¥{total_value:,.2f}")

                platforms: dict[str, int] = {}
                for p in products:
                    platform = p.platform or "未知"
                    platforms[platform] = platforms.get(platform, 0) + 1

                click.echo("\n📊 平台分布:")
                for platform, count in sorted(platforms.items(), key=lambda x: -x[1]):
                    click.echo(f"  {platform}: {count} 个产品")

            click.echo("\n✅ 数据状态正常！")

        except Exception as e:
            click.echo(f"❌ 获取数据失败: {e}", err=True)
