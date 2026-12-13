import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiFailure, getJson, postJson } from '../api'

// 运营台：候选示例审核、错题归类与闭环、单轮留痕回放。接口见 src/askdata/api/ops.py

interface Candidate {
  id: number
  turn_id: string | null
  question: string
  intent: Record<string, unknown>
  state: string
}

interface ErrorRow {
  turn_id: string
  asked_at: string
  user_id: string
  question: string
  status: string
  contract_version: string
  comment: string | null
  category: string | null
  note: string | null
  state: 'open' | 'classified' | 'fix_submitted' | 'closed'
  change_ref: string | null
  eval_case_id: string | null
  closed_version: string | null
}

interface Category {
  id: string
  title: string
}

type Replay = Record<string, unknown>

type Step = {
  id: string
  seq: number
  kind: string
  name: string
  duration_ms: number
  ok: boolean
  error: string | null
  data: Record<string, unknown>
}

type TicketTurn = { turn_id: string; asked_at: string; status: string; error_code: string | null }

const STATE_TITLE: Record<string, string> = {
  open: '待归类',
  classified: '已归类',
  fix_submitted: '已关联变更',
  closed: '已关闭',
}

function message(e: unknown): string {
  return e instanceof ApiFailure ? e.message : '请求失败'
}

function Candidates({ user }: { user: string }) {
  const [rows, setRows] = useState<Candidate[]>([])
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    getJson<{ candidates: Candidate[] }>('/v1/ops/candidates?state=pending', user)
      .then((r) => setRows(r.candidates))
      .catch((e) => setError(message(e)))
  }, [user])
  useEffect(load, [load])

  const review = async (id: number, decision: 'accept' | 'reject') => {
    setError(null)
    try {
      await postJson(`/v1/ops/candidates/${id}/review`, user, { decision })
      load()
    } catch (e) {
      setError(message(e))
    }
  }

  return (
    <section data-testid="ops-candidates">
      {error && <div className="error" data-testid="ops-error">{error}</div>}
      {rows.length === 0 && <p className="muted">没有待审核的候选示例</p>}
      {rows.map((c) => (
        <div className="ops-card" key={c.id} data-testid="candidate">
          <div className="ops-title">{c.question}</div>
          <pre>{JSON.stringify(c.intent, null, 1)}</pre>
          <div className="ops-actions">
            <button onClick={() => void review(c.id, 'accept')} data-testid="candidate-accept">
              采纳
            </button>
            <button className="ghost" onClick={() => void review(c.id, 'reject')}>
              驳回
            </button>
          </div>
        </div>
      ))}
    </section>
  )
}

function ErrorCard({
  row,
  categories,
  user,
  onChanged,
  onReplay,
  onError,
}: {
  row: ErrorRow
  categories: Category[]
  user: string
  onChanged: () => void
  onReplay: (turnId: string) => void
  onError: (m: string | null) => void
}) {
  const [category, setCategory] = useState(categories[0]?.id ?? '')
  const [note, setNote] = useState('')
  const [changeRef, setChangeRef] = useState('')
  const [caseId, setCaseId] = useState('')

  const act = async (path: string, body?: unknown) => {
    onError(null)
    try {
      await postJson(`/v1/ops/errors/${row.turn_id}/${path}`, user, body ?? {})
      onChanged()
    } catch (e) {
      onError(message(e))
    }
  }

  return (
    <div className="ops-card" data-testid="error-row">
      <div className="ops-title">{row.question}</div>
      <div className="muted">
        {row.user_id} · {row.asked_at.slice(0, 16).replace('T', ' ')} · 合同 {row.contract_version} · {STATE_TITLE[row.state]}
        {row.comment ? ` · 用户备注：${row.comment}` : ''}
      </div>
      {row.category && (
        <div>
          类别：{categories.find((c) => c.id === row.category)?.title ?? row.category}
          {row.note ? `（${row.note}）` : ''}
          {row.change_ref ? ` · 变更 ${row.change_ref} · 评测题 ${row.eval_case_id}` : ''}
          {row.closed_version ? ` · 关闭于合同 ${row.closed_version}` : ''}
        </div>
      )}
      <div className="ops-actions">
        <button className="ghost" onClick={() => onReplay(row.turn_id)} data-testid="replay-open">
          回放
        </button>
        {row.state === 'open' && (
          <>
            <select value={category} onChange={(e) => setCategory(e.target.value)} data-testid="category-select">
              {categories.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.title}
                </option>
              ))}
            </select>
            <input placeholder="备注（可空）" value={note} onChange={(e) => setNote(e.target.value)} />
            <button onClick={() => void act('classify', { category, note: note || null })} data-testid="classify">
              归类
            </button>
          </>
        )}
        {row.state === 'classified' && (
          <>
            <input placeholder="变更引用（提交或 PR）" value={changeRef} onChange={(e) => setChangeRef(e.target.value)} data-testid="change-ref" />
            <input placeholder="评测题编号" value={caseId} onChange={(e) => setCaseId(e.target.value)} data-testid="eval-case" />
            <button onClick={() => void act('fix', { change_ref: changeRef, eval_case_id: caseId })} disabled={!changeRef || !caseId} data-testid="submit-fix">
              关联变更
            </button>
          </>
        )}
        {row.state === 'fix_submitted' && (
          <button onClick={() => void act('close')} data-testid="close-error">
            关闭（需评测通过）
          </button>
        )}
      </div>
    </div>
  )
}

function Errors({ user, onReplay }: { user: string; onReplay: (turnId: string) => void }) {
  const [state, setState] = useState<ErrorRow['state']>('open')
  const [rows, setRows] = useState<ErrorRow[]>([])
  const [categories, setCategories] = useState<Category[]>([])
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    getJson<{ categories: Category[] }>('/v1/ops/categories', user)
      .then((r) => setCategories(r.categories))
      .catch((e) => setError(message(e)))
  }, [user])

  // 切换状态标签时，先发出的请求可能后返回：只采用最后一次请求的结果
  const latest = useRef(0)
  const load = useCallback(() => {
    const seq = ++latest.current
    getJson<{ errors: ErrorRow[] }>(`/v1/ops/errors?state=${state}`, user)
      .then((r) => {
        if (seq === latest.current) setRows(r.errors)
      })
      .catch((e) => {
        if (seq === latest.current) setError(message(e))
      })
  }, [state, user])
  useEffect(load, [load])

  return (
    <section data-testid="ops-errors">
      <div className="ops-actions">
        {(Object.keys(STATE_TITLE) as ErrorRow['state'][]).map((s) => (
          <button key={s} className={s === state ? '' : 'ghost'} onClick={() => {
              setRows([])
              setState(s)
            }}
            data-testid={`errors-${s}`}>
            {STATE_TITLE[s]}
          </button>
        ))}
      </div>
      {error && <div className="error" data-testid="ops-error">{error}</div>}
      {rows.length === 0 && <p className="muted">这个状态下没有错题</p>}
      {categories.length > 0 &&
        rows.map((r) => (
          <ErrorCard
            key={`${r.turn_id}-${r.state}`}
            row={r}
            categories={categories}
            user={user}
            onChanged={load}
            onReplay={onReplay}
            onError={setError}
          />
        ))}
    </section>
  )
}

function ReplayView({ user, turnId, setTurnId }: { user: string; turnId: string; setTurnId: (t: string) => void }) {
  const [input, setInput] = useState(turnId)
  const [data, setData] = useState<Replay | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!turnId) return
    getJson<Replay>(`/v1/ops/turns/${turnId}`, user)
      .then((r) => {
        setData(r)
        setError(null)
      })
      .catch((e) => {
        setData(null)
        setError(message(e))
      })
  }, [turnId, user])

  const sections: [string, string][] = [
    ['决定', 'decision'],
    ['时间解析', 'resolved_time'],
    ['候选成员', 'candidates'],
    ['口径依据', 'evidence'],
    ['反馈', 'feedback'],
    ['归类', 'triage'],
    ['耗时 ms', 'latency_ms'],
  ]

  return (
    <section data-testid="ops-replay">
      <form
        className="ops-actions"
        onSubmit={(e) => {
          e.preventDefault()
          setTurnId(input.trim())
        }}
      >
        <input placeholder="turn_id" value={input} onChange={(e) => setInput(e.target.value)} style={{ width: 340 }} data-testid="replay-input" />
        <button type="submit">回放</button>
      </form>
      {error && <div className="error" data-testid="ops-error">{error}</div>}
      {data && (
        <div className="ops-card" data-testid="replay-body">
          <div className="ops-title">{String(data.question)}</div>
          <div className="muted">
            {String(data.user_id)} · {String(data.asked_at)} · 合同 {String(data.contract_version)} · 提示词 {String(data.prompt_version)} ·
            解析 {String(data.parser)} · 状态 {String(data.status)}
            {data.refuse_reason ? ` · 拒答原因 ${String(data.refuse_reason)}` : ''}
            {data.error_code ? ` · 错误 ${String(data.error_code)}` : ''}
          </div>
          {data.detail != null && (
            <div className="error" data-testid="replay-detail">
              {String(data.detail)}
            </div>
          )}
          {(data.ticket_turns as TicketTurn[]).length > 1 && (
            <div className="muted" data-testid="replay-ticket">
              同一次提问的轮次：
              {(data.ticket_turns as TicketTurn[]).map((t) => (
                <button key={t.turn_id} className="ghost" onClick={() => setTurnId(t.turn_id)}>
                  {t.turn_id === turnId ? '当前' : t.turn_id.slice(0, 8)} {t.status}
                </button>
              ))}
            </div>
          )}
          {(data.steps as Step[]).length > 0 && (
            <>
              <h4>过程步骤</h4>
              <ol data-testid="replay-steps">
                {(data.steps as Step[]).map((st) => (
                  <li key={st.id}>
                    <details>
                      <summary>
                        {st.kind} · {st.name} · {st.duration_ms} ms · {st.ok ? '成功' : `失败：${st.error}`}
                      </summary>
                      <pre>{JSON.stringify(st.data, null, 1)}</pre>
                    </details>
                  </li>
                ))}
              </ol>
            </>
          )}
          {data.expanded_sql != null && (
            <>
              <h4>展开 SQL</h4>
              <pre>{String(data.expanded_sql)}</pre>
              <div className="muted">
                行数 {String(data.row_count)} · 抑制 {String(data.suppressed_rows)} · 结果指纹 {String(data.result_fingerprint)}
              </div>
            </>
          )}
          {sections.map(([title, key]) =>
            data[key] == null ? null : (
              <details key={key}>
                <summary>{title}</summary>
                <pre>{JSON.stringify(data[key], null, 1)}</pre>
              </details>
            ),
          )}
        </div>
      )}
    </section>
  )
}

export default function OpsConsole({ user }: { user: string }) {
  const [tab, setTab] = useState<'candidates' | 'errors' | 'replay'>('errors')
  const [turnId, setTurnId] = useState('')

  return (
    <div className="ops" data-testid="ops-console">
      <div className="ops-actions">
        <button className={tab === 'errors' ? '' : 'ghost'} onClick={() => setTab('errors')} data-testid="tab-errors">
          错题队列
        </button>
        <button className={tab === 'candidates' ? '' : 'ghost'} onClick={() => setTab('candidates')} data-testid="tab-candidates">
          候选示例
        </button>
        <button className={tab === 'replay' ? '' : 'ghost'} onClick={() => setTab('replay')} data-testid="tab-replay">
          留痕回放
        </button>
      </div>
      {tab === 'errors' && (
        <Errors
          user={user}
          onReplay={(t) => {
            setTurnId(t)
            setTab('replay')
          }}
        />
      )}
      {tab === 'candidates' && <Candidates user={user} />}
      {tab === 'replay' && <ReplayView key={turnId} user={user} turnId={turnId} setTurnId={setTurnId} />}
    </div>
  )
}
