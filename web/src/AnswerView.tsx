import type { AnswerBody, Evidence } from './api'
import { ChartView } from './ChartView'

export function Conclusion({ answer }: { answer: AnswerBody }) {
  return (
    <p className="conclusion" data-testid="conclusion">
      {answer.conclusion.map((s, i) =>
        s.kind === 'figure' ? (
          <strong key={i} className="figure">
            {s.text}
          </strong>
        ) : s.kind === 'label' ? (
          <span key={i} className="label">
            {s.text}
          </span>
        ) : (
          <span key={i}>{s.text}</span>
        ),
      )}
    </p>
  )
}

function DataTable({ answer }: { answer: AnswerBody }) {
  if (answer.rows.length === 0) return null
  return (
    <div className="table-wrap">
      <table data-testid="result-table">
        <thead>
          <tr>
            {answer.columns.map((c) => (
              <th key={c.key} className={c.role === 'dimension' || c.role === 'time' ? '' : 'num'}>
                {c.title}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {answer.rows.map((row, i) => (
            <tr key={i}>
              {row.map((cell, j) => (
                <td key={j} className={answer.columns[j].role === 'dimension' || answer.columns[j].role === 'time' ? '' : 'num'}>
                  {cell.text}
                </td>
              ))}
            </tr>
          ))}
          {answer.total && (
            <tr className="total">
              {answer.total.map((cell, j) => (
                <td key={j} className={j === 0 ? '' : 'num'}>
                  {cell.text}
                </td>
              ))}
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}

export function EvidencePanel({ e }: { e: Evidence }) {
  return (
    <details className="evidence" data-testid="evidence">
      <summary>查询依据</summary>
      <dl>
        <dt>业务线</dt>
        <dd>{e.line_title}</dd>
        <dt>合同版本</dt>
        <dd>
          {e.contract_version}（内容摘要 {e.contract_hash}）
        </dd>
        <dt>指标口径</dt>
        <dd>
          {e.measures.map((m) => (
            <div key={m.name} className="basis">
              <b>{m.title}</b>（{m.code}）：{m.description}
              <br />
              <span className="muted">
                口径负责人：{m.owner}；时间语义：{m.time_semantics_title}
              </span>
            </div>
          ))}
        </dd>
        {e.dimensions.length > 0 && (
          <>
            <dt>用到的维度</dt>
            <dd>
              {e.dimensions.map((d) => (
                <div key={d.name}>
                  <b>{d.title}</b>：{d.description}
                </div>
              ))}
            </dd>
          </>
        )}
        <dt>时间范围</dt>
        <dd>
          {e.time.text}（{e.time.start} 至 {e.time.end}）
          {e.time.source === 'contract_default' && <span className="tag">按指标默认口径</span>}
          {e.compare && (
            <div className="muted">
              对比期（{e.compare.label}）：{e.compare.start} 至 {e.compare.end}
            </div>
          )}
        </dd>
        <dt>生效的过滤</dt>
        <dd>
          {e.user_filters.length === 0 && e.security_filters.length === 0 && '无'}
          {e.user_filters.map((f) => (
            <div key={f}>
              <code>{f}</code>
            </div>
          ))}
          {e.security_filters.map((f) => (
            <div key={f}>
              <code>{f}</code> <span className="tag">权限范围{e.permission_group ? `：${e.permission_group}` : ''}</span>
            </div>
          ))}
        </dd>
        <dt>数据截至</dt>
        <dd>{e.data_as_of ?? '无数据'}</dd>
        <dt>展开 SQL</dt>
        <dd>
          <pre data-testid="sql">{e.sql}</pre>
          {e.compare_sql && <pre>{e.compare_sql}</pre>}
        </dd>
      </dl>
    </details>
  )
}

export function AnswerView({ answer }: { answer: AnswerBody }) {
  return (
    <div className="answer">
      <Conclusion answer={answer} />
      <ChartView answer={answer} />
      <DataTable answer={answer} />
      {answer.notes.length > 0 && (
        <ul className="notes" data-testid="notes">
          {answer.notes.map((n) => (
            <li key={n}>{n}</li>
          ))}
        </ul>
      )}
    </div>
  )
}
