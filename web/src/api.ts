// 与 Agent 服务的接口。类型对应 spec/03-contracts.md 4.1 与 src/askdata/api/payload.py

export interface Segment {
  kind: 'text' | 'label' | 'figure'
  text: string
}

export interface Cell {
  text: string
  value: string | null
}

export interface Column {
  key: string
  title: string
  role: 'dimension' | 'time' | 'measure' | 'previous' | 'growth' | 'subjects'
  unit: string | null
  unit_label: string | null
}

export interface ChartSpec {
  kind: 'none' | 'bar' | 'line' | 'grouped_bar' | 'heatmap'
  x: string | null
  y: string | null
  value: string | null
  previous: string | null
  series: string | null
  title: string | null
  unit: 'yuan' | 'count' | 'percent' | 'multiple' | 'days' | null
  unit_label: string | null
}

export interface AnswerBody {
  shape: string
  conclusion: Segment[]
  chart: ChartSpec
  columns: Column[]
  rows: Cell[][]
  total: Cell[] | null
  notes: string[]
  truncated: boolean
  suppressed_rows: number
  data_as_of: string | null
}

export interface Evidence {
  line: string
  line_title: string
  contract_version: string
  contract_hash: string
  parser: string
  measures: {
    name: string
    code: string
    title: string
    description: string
    owner: string
    time_semantics_title: string
  }[]
  dimensions: { name: string; title: string; description: string }[]
  time: { text: string; start: string; end: string; semantics_title: string; source: string }
  compare: { kind: string; label: string; start: string; end: string } | null
  user_filters: string[]
  security_filters: string[]
  permission_group: string | null
  sql: string
  compare_sql: string | null
  data_as_of: string | null
}

export interface Clarification {
  target: string
  question: string
  options: { label: string; member: string }[]
}

export interface Final {
  event: 'answered' | 'clarify' | 'refused' | 'error'
  conversation_id: string
  ticket: string
  turn_id: string
  answer?: AnswerBody
  evidence?: Evidence
  clarification?: Clarification
  refusal?: { reason: string; title: string; message: string }
  error?: { code: string; message: string }
}

export interface Stage {
  event: 'mapped' | 'compiled'
  line?: string | null
  metrics?: string[]
  dimensions?: string[]
  ambiguous?: boolean
  sql?: string
}

export interface DemoUser {
  user_id: string
  group: string | null
  roles: string[]
}

export interface Catalog {
  lines: { line: string; title: string; measures: { name: string; title: string }[] }[]
}

export class ApiFailure extends Error {
  code: string
  constructor(code: string, message: string) {
    super(message)
    this.code = code
  }
}

const USER_HEADER = 'X-Askdata-User'

async function failure(res: Response): Promise<ApiFailure> {
  try {
    const body = await res.json()
    return new ApiFailure(body.code ?? 'http_error', body.message ?? '请求失败')
  } catch {
    return new ApiFailure('http_error', '请求失败')
  }
}

export async function getJson<T>(path: string, user?: string): Promise<T> {
  const res = await fetch(path, { headers: user ? { [USER_HEADER]: user } : {} })
  if (!res.ok) throw await failure(res)
  return (await res.json()) as T
}

export async function postJson(path: string, user: string, body: unknown): Promise<void> {
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', [USER_HEADER]: user },
    body: JSON.stringify(body),
  })
  if (!res.ok) throw await failure(res)
}

// 读取 SSE：阶段事件交给 onStage，终态事件作为返回值
export async function streamTurn(
  path: string,
  user: string,
  body: unknown,
  onStage: (s: Stage) => void,
): Promise<Final> {
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', [USER_HEADER]: user },
    body: JSON.stringify(body),
  })
  if (!res.ok || !res.body) throw await failure(res)
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader()
  let buffer = ''
  for (;;) {
    const { value, done } = await reader.read()
    if (done) break
    buffer += value
    let cut: number
    while ((cut = buffer.indexOf('\n\n')) >= 0) {
      const block = buffer.slice(0, cut)
      buffer = buffer.slice(cut + 2)
      const event = /^event: (.+)$/m.exec(block)?.[1]
      const data = /^data: (.+)$/m.exec(block)?.[1]
      if (!event || !data) continue
      const payload = JSON.parse(data)
      if (event === 'mapped' || event === 'compiled') {
        onStage({ event, ...payload })
      } else {
        return { event: event as Final['event'], ...payload }
      }
    }
  }
  throw new ApiFailure('stream_ended', '连接中断，没有收到结果')
}
