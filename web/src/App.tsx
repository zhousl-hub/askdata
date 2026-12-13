import { useCallback, useEffect, useRef, useState } from 'react'
import { AnswerView, EvidencePanel } from './AnswerView'
import OpsConsole from './ops/OpsConsole'
import {
  ApiFailure,
  type Catalog,
  type DemoUser,
  type Final,
  getJson,
  postJson,
  type Stage,
  streamTurn,
} from './api'

type Rating = 'correct' | 'wrong' | 'unclear'

interface Turn {
  id: number
  question: string
  stages: Stage[]
  final: Final | null
  pending: boolean
  failure: string | null
  rating: Rating | null
}

const RATING_TEXT: Record<Rating, string> = { correct: '回答正确', wrong: '回答有误', unclear: '没看懂' }

function StageLine({ stages }: { stages: Stage[] }) {
  const mapped = stages.find((s) => s.event === 'mapped')
  const compiled = stages.find((s) => s.event === 'compiled')
  return (
    <div className="stages" data-testid="stages">
      <div className={mapped ? 'done' : 'active'}>
        {mapped
          ? `已理解：${[mapped.line, ...(mapped.metrics ?? []).slice(0, 2), ...(mapped.dimensions ?? []).slice(0, 2)].filter(Boolean).join(' · ') || '未识别到明确指标'}`
          : '正在理解问题…'}
      </div>
      {mapped && (
        <div className={compiled ? 'done' : 'active'}>{compiled ? '查询已生成并通过校验' : '正在生成查询…'}</div>
      )}
      {compiled && <div className="active">正在取数…</div>}
    </div>
  )
}

function Feedback({ turn, onRate }: { turn: Turn; onRate: (r: Rating) => void }) {
  if (turn.rating) return <div className="feedback done" data-testid="feedback-done">已反馈：{RATING_TEXT[turn.rating]}</div>
  return (
    <div className="feedback" data-testid="feedback">
      <span className="muted">这个回答对吗？</span>
      {(Object.keys(RATING_TEXT) as Rating[]).map((r) => (
        <button key={r} className="ghost" onClick={() => onRate(r)} data-testid={`rate-${r}`}>
          {RATING_TEXT[r]}
        </button>
      ))}
    </div>
  )
}

function TurnView({
  turn,
  onClarify,
  onRate,
}: {
  turn: Turn
  onClarify: (turn: Turn, member: string) => void
  onRate: (turn: Turn, r: Rating) => void
}) {
  const f = turn.final
  return (
    <div className="turn" data-testid="turn">
      <div className="bubble user" data-testid="question">
        {turn.question}
      </div>
      <div className="bubble bot">
        {turn.pending && <StageLine stages={turn.stages} />}
        {turn.failure && <div className="error" data-testid="failure">{turn.failure}</div>}
        {!turn.pending && f?.event === 'answered' && f.answer && f.evidence && (
          <>
            <AnswerView answer={f.answer} />
            <EvidencePanel e={f.evidence} />
            <Feedback turn={turn} onRate={(r) => onRate(turn, r)} />
          </>
        )}
        {!turn.pending && f?.event === 'clarify' && f.clarification && (
          <div className="clarify" data-testid="clarify">
            <p>{f.clarification.question}</p>
            <div className="options">
              {f.clarification.options.map((o) => (
                <button key={o.member} onClick={() => onClarify(turn, o.member)} data-testid="clarify-option">
                  {o.label}
                </button>
              ))}
            </div>
          </div>
        )}
        {!turn.pending && f?.event === 'refused' && f.refusal && (
          <div className="refusal" data-testid="refusal">
            <div className="refusal-title">{f.refusal.title}</div>
            <p>{f.refusal.message}</p>
            <Feedback turn={turn} onRate={(r) => onRate(turn, r)} />
          </div>
        )}
        {!turn.pending && f?.event === 'error' && f.error && (
          <div className="error" data-testid="error">{f.error.message}</div>
        )}
      </div>
    </div>
  )
}

export default function App() {
  const [users, setUsers] = useState<DemoUser[]>([])
  const [user, setUser] = useState('')
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [turns, setTurns] = useState<Turn[]>([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [view, setView] = useState<'ask' | 'ops'>('ask')
  const conversation = useRef<string | undefined>(undefined)
  const nextId = useRef(1)
  const bottom = useRef<HTMLDivElement>(null)

  useEffect(() => {
    getJson<{ users: DemoUser[] }>('/v1/demo/users')
      .then((r) => {
        setUsers(r.users)
        setUser(r.users[0]?.user_id ?? '')
      })
      .catch((e: ApiFailure) => setLoadError(e.message))
  }, [])

  useEffect(() => {
    if (!user) return
    getJson<Catalog>('/v1/catalog', user)
      .then(setCatalog)
      .catch((e: ApiFailure) => setLoadError(e.message))
  }, [user])

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: 'smooth' })
  }, [turns])

  const patch = useCallback((id: number, change: Partial<Turn> | ((t: Turn) => Partial<Turn>)) => {
    setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...(typeof change === 'function' ? change(t) : change) } : t)))
  }, [])

  const run = useCallback(
    async (turn: Turn, path: string, body: unknown) => {
      setBusy(true)
      patch(turn.id, { pending: true, stages: [], failure: null })
      try {
        const final = await streamTurn(path, user, body, (s) =>
          patch(turn.id, (t) => ({ stages: [...t.stages, s] })),
        )
        conversation.current = final.conversation_id
        patch(turn.id, { final, pending: false })
      } catch (e) {
        patch(turn.id, { pending: false, failure: e instanceof ApiFailure ? e.message : '网络出错，请重试' })
      } finally {
        setBusy(false)
      }
    },
    [patch, user],
  )

  const ask = useCallback(
    (question: string) => {
      const q = question.trim()
      if (!q || busy) return
      const turn: Turn = { id: nextId.current++, question: q, stages: [], final: null, pending: true, failure: null, rating: null }
      setTurns((all) => [...all, turn])
      setInput('')
      void run(turn, '/v1/ask', { conversation_id: conversation.current, question: q })
    },
    [busy, run],
  )

  const clarify = useCallback(
    (turn: Turn, member: string) => {
      if (busy || !turn.final) return
      void run(turn, `/v1/ask/${turn.final.ticket}/clarify`, { option_member: member })
    },
    [busy, run],
  )

  const rate = useCallback(
    async (turn: Turn, rating: Rating) => {
      if (!turn.final) return
      try {
        await postJson('/v1/feedback', user, { turn_id: turn.final.turn_id, rating })
        patch(turn.id, { rating })
      } catch (e) {
        patch(turn.id, { failure: e instanceof ApiFailure ? e.message : '反馈提交失败' })
      }
    },
    [patch, user],
  )

  const isOps = users.find((u) => u.user_id === user)?.roles.includes('ops') ?? false
  const examples = (catalog?.lines ?? []).flatMap((l) => l.measures.slice(0, 2).map((m) => `上个月${m.title}`)).slice(0, 4)

  return (
    <div className="app">
      <header>
        <h1>智能问数</h1>
        {isOps && (
          <nav className="tabs">
            <button className={view === 'ask' ? '' : 'ghost'} onClick={() => setView('ask')} data-testid="view-ask">
              问数
            </button>
            <button className={view === 'ops' ? '' : 'ghost'} onClick={() => setView('ops')} data-testid="view-ops">
              运营台
            </button>
          </nav>
        )}
        <label className="who">
          当前身份
          <select value={user} onChange={(e) => {
              // 换身份等于换一个人，会话从头开始
              conversation.current = undefined
              setTurns([])
              setView('ask')
              setUser(e.target.value)
            }} data-testid="user-select">
            {users.map((u) => (
              <option key={u.user_id} value={u.user_id}>
                {u.user_id}（{u.group}）
              </option>
            ))}
          </select>
        </label>
      </header>
      {isOps && view === 'ops' ? (
        <main>
          <OpsConsole user={user} />
        </main>
      ) : (
        <>
      <main>
        {loadError && <div className="error">{loadError}</div>}
        {turns.length === 0 && !loadError && (
          <div className="empty">
            <p>用中文问风控指标，例如：</p>
            <div className="options">
              {examples.map((q) => (
                <button key={q} className="ghost" onClick={() => ask(q)} data-testid="example">
                  {q}
                </button>
              ))}
            </div>
          </div>
        )}
        {turns.map((t) => (
          <TurnView key={t.id} turn={t} onClarify={clarify} onRate={(turn, r) => void rate(turn, r)} />
        ))}
        <div ref={bottom} />
      </main>
      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault()
          ask(input)
        }}
      >
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder="输入问题，例如：上个月各渠道的放款金额"
          maxLength={500}
          data-testid="question-input"
        />
        <button type="submit" disabled={busy || !input.trim()} data-testid="send">
          发送
        </button>
      </form>
        </>
      )}
    </div>
  )
}
