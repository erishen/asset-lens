import { useState, useEffect } from 'react';
import { fundHoldingsApi } from '../services/api';
import type { FundHoldingsAnalysis, DuplicateStock } from '../types';

function pct(n: number, digits = 1): string {
  return `${n.toFixed(digits)}%`;
}

function marketBadge(market?: string): string {
  if (market === 'A股') return 'A股';
  if (market === '港股') return '港股';
  if (market === '美股/海外') return '美股';
  return market || '';
}

export function FundHoldingsPage() {
  const [data, setData] = useState<FundHoldingsAnalysis | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    let cancelled = false;
    fundHoldingsApi
      .getAnalysis()
      .then((d) => {
        if (cancelled) return;
        if (!d.ok) {
          setError(d.hint || d.error || '未生成基金持仓分析');
          return;
        }
        setData(d);
        setError(null);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setError(e instanceof Error ? e.message : '加载失败');
      });
    return () => {
      cancelled = true;
    };
  }, [nonce]);

  const retry = () => setNonce((n) => n + 1);

  if (!data && !error) return <div className="loading">加载基金持仓分析…</div>;

  if (error || !data) {
    return (
      <div className="error">
        <div>{error || '加载失败'}</div>
        <button className="refresh-btn" onClick={retry}>
          重试
        </button>
        <p style={{ marginTop: 8, fontSize: 13, opacity: 0.7 }}>
          提示：先运行 <code>make fund-analysis</code> 生成分析（读最新本地快照 → 东方财富 F10 重仓股）。
        </p>
      </div>
    );
  }

  const dup = data.duplicate_stocks ?? [];
  const funds = data.fund_holdings ?? [];

  return (
    <div>
      <div className="cards">
        <div className="card">
          <div className="card-title">股票基金</div>
          <div className="card-value">{data.fund_count ?? 0}</div>
          <div className="card-change">拉到重仓股（东方财富 Q 季报）</div>
        </div>
        <div className="card">
          <div className="card-title">重复持仓股票</div>
          <div className="card-value">{dup.length}</div>
          <div className="card-change">被 ≥2 只基金持有</div>
        </div>
        <div className="card">
          <div className="card-title">重仓股票去重后</div>
          <div className="card-value">{data.stock_count ?? 0}</div>
          <div className="card-change">覆盖不同个股</div>
        </div>
      </div>

      <div style={{ margin: '12px 0', fontSize: 12, opacity: 0.7 }}>
        分析时间：{data.analyze_time ? new Date(data.analyze_time).toLocaleString('zh-CN') : '—'}
        {data.disclaimer ? ` ｜ ${data.disclaimer}` : ''}
      </div>

      {/* 重复持仓表 */}
      <div className="table-container">
        <table>
          <thead>
            <tr>
              <th>代码</th>
              <th>名称</th>
              <th>市场</th>
              <th>被持基金数</th>
              <th>最大权重</th>
              <th>持有基金明细</th>
            </tr>
          </thead>
          <tbody>
            {dup.length === 0 && (
              <tr>
                <td colSpan={6} style={{ textAlign: 'center', opacity: 0.6 }}>
                  暂无重复持仓（被 ≥2 只基金持有的股票）
                </td>
              </tr>
            )}
            {dup.map((s: DuplicateStock) => (
              <tr key={`${s.code}-${s.name}`}>
                <td>{s.code}</td>
                <td>{s.name}</td>
                <td>{marketBadge(s.market)}</td>
                <td style={{ textAlign: 'center' }}>
                  <strong>{s.funds.length}</strong>
                </td>
                <td>{pct(s.max_ratio)}</td>
                <td style={{ fontSize: 12, opacity: 0.85 }}>
                  {s.funds.map((f) => `${f.fund} ${f.ratio}%`).join(' ｜ ')}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* 各基金重仓股 */}
      <h3 style={{ marginTop: 20 }}>各基金重仓股（最新季度 top10）</h3>
      <div className="table-container">
        <table>
          <thead>
            <tr>
              <th>基金</th>
              <th>重仓股（占基金净值%）</th>
              <th>只数</th>
            </tr>
          </thead>
          <tbody>
            {funds.map((f) => (
              <tr key={`${f.code}-${f.name}`}>
                <td style={{ whiteSpace: 'nowrap' }}>
                  <strong>{f.name}</strong>
                  <span style={{ opacity: 0.6, marginLeft: 6 }}>{f.code}</span>
                </td>
                <td style={{ fontSize: 12 }}>
                  {f.holdings.map((h) => `${h.name} ${h.ratio}%`).join(' ｜ ')}
                </td>
                <td>{f.holdings.length}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
