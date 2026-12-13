import * as echarts from 'echarts'
import { useEffect, useRef } from 'react'
import type { AnswerBody, ChartSpec } from './api'

// 比率在结果里是小数，图上按百分数画
function scaleOf(chart: ChartSpec, values: number[]): { div: number; suffix: string } {
  if (chart.unit === 'percent') return { div: 0.01, suffix: '%' }
  if (chart.unit === 'yuan') {
    const max = Math.max(0, ...values.map(Math.abs))
    if (max >= 1e8) return { div: 1e8, suffix: ' 亿元' }
    if (max >= 1e4) return { div: 1e4, suffix: ' 万元' }
    return { div: 1, suffix: ' 元' }
  }
  if (chart.unit === 'multiple') return { div: 1, suffix: ' 倍' }
  if (chart.unit === 'days') return { div: 1, suffix: ' 天' }
  return { div: 1, suffix: chart.unit_label ? ` ${chart.unit_label}` : '' }
}

function buildOption(answer: AnswerBody): echarts.EChartsOption | null {
  const chart = answer.chart
  const col = (key: string | null) => answer.columns.findIndex((c) => c.key === key)
  const xi = col(chart.x)
  const vi = col(chart.value)
  const pi = col(chart.previous)
  const si = col(chart.series)
  if (chart.kind === 'none' || vi < 0) return null
  const num = (v: string | null) => (v === null ? null : Number(v))
  const allValues = answer.rows.flatMap((r) =>
    [num(r[vi].value), pi >= 0 ? num(r[pi].value) : null].filter((v): v is number => v !== null),
  )
  const { div, suffix } = scaleOf(chart, allValues)
  const scaled = (v: number | null) => (v === null ? null : v / div)
  const axis = { axisLabel: { formatter: `{value}${suffix.trim() === '%' ? '%' : ''}` } }
  const base = {
    grid: { left: 70, right: 24, top: 36, bottom: 56 },
    tooltip: { trigger: 'axis' as const },
    yAxis: { type: 'value' as const, name: suffix.trim() === '%' ? '' : suffix.trim(), ...axis },
  }

  if (chart.kind === 'heatmap') {
    const yi = col(chart.y)
    const xs = [...new Set(answer.rows.map((r) => r[xi].text))]
    const ys = [...new Set(answer.rows.map((r) => r[yi].text))]
    const data = answer.rows
      .filter((r) => r[vi].value !== null)
      .map((r) => [xs.indexOf(r[xi].text), ys.indexOf(r[yi].text), scaled(num(r[vi].value))])
    const vals = data.map((d) => d[2] as number)
    return {
      grid: { left: 90, right: 24, top: 24, bottom: 70 },
      tooltip: {
        formatter: (p: unknown) => {
          const d = (p as { data: [number, number, number] }).data
          return `${xs[d[0]]} / ${ys[d[1]]}：${d[2].toFixed(2)}${suffix}`
        },
      },
      xAxis: { type: 'category', data: xs, splitArea: { show: true } },
      yAxis: { type: 'category', data: ys, splitArea: { show: true } },
      visualMap: {
        min: Math.min(...vals),
        max: Math.max(...vals),
        calculable: true,
        orient: 'horizontal',
        left: 'center',
        bottom: 0,
        inRange: { color: ['#e8f1fb', '#2563eb'] },
      },
      series: [{ type: 'heatmap', data, label: { show: xs.length * ys.length <= 40, formatter: (p: unknown) => (p as { data: number[] }).data[2].toFixed(2) } }],
    }
  }

  if (chart.kind === 'line') {
    const buckets = [...new Set(answer.rows.map((r) => r[xi].text))].sort()
    const names = si >= 0 ? [...new Set(answer.rows.map((r) => r[si].text))] : [chart.title ?? '']
    const series: echarts.SeriesOption[] = names.map((name) => ({
      name,
      type: 'line',
      smooth: false,
      data: buckets.map((b) => {
        const row = answer.rows.find((r) => r[xi].text === b && (si < 0 || r[si].text === name))
        return row ? scaled(num(row[vi].value)) : null
      }),
    }))
    if (pi >= 0) {
      series.push({
        name: '对比期',
        type: 'line',
        lineStyle: { type: 'dashed' },
        data: buckets.map((b) => {
          const row = answer.rows.find((r) => r[xi].text === b)
          return row ? scaled(num(row[pi].value)) : null
        }),
      })
    }
    return { ...base, legend: { top: 0 }, xAxis: { type: 'category', data: buckets }, series }
  }

  const cats = answer.rows.map((r) => r[xi].text)
  const series: echarts.SeriesOption[] = [
    { name: chart.title ?? '', type: 'bar', data: answer.rows.map((r) => scaled(num(r[vi].value))) },
  ]
  if (chart.kind === 'grouped_bar' && pi >= 0) {
    series.push({ name: '对比期', type: 'bar', data: answer.rows.map((r) => scaled(num(r[pi].value))) })
  }
  return {
    ...base,
    legend: series.length > 1 ? { top: 0 } : undefined,
    xAxis: { type: 'category', data: cats, axisLabel: { interval: 0, rotate: cats.length > 6 ? 30 : 0 } },
    series,
  }
}

export function ChartView({ answer }: { answer: AnswerBody }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const option = buildOption(answer)
    if (!option || !ref.current) return
    const inst = echarts.init(ref.current)
    inst.setOption(option)
    const onResize = () => inst.resize()
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      inst.dispose()
    }
  }, [answer])
  if (answer.chart.kind === 'none') return null
  return <div className="chart" ref={ref} data-testid="chart" data-kind={answer.chart.kind} />
}
