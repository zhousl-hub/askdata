"""回答组装：选图与结论句，依据 spec/01-requirements.md R04 与 spec/03-contracts.md 第六章。

模型不产出数字。结论句由模板与「片段」拼成，片段分三种：

- text：模板里的固定文字，不含任何数字；
- label：来自合同或数据的名称（维度取值、时间范围），原样引用；
- figure：数字。每个 figure 都带来源，要么是结果表的某个单元格，要么是代码从单元格算出的
  派生值（行数、相对变化、差值），派生值记录它的输入单元格，可以逐个复核。

结果形状先由数据判定，再由形状决定图与句式：

| 形状 | 判定 | 图 |
|---|---|---|
| single | 无分组 | 无，指标卡 |
| category | 一个维度、无时间分组 | 柱状图 |
| trend | 时间分组（可带一个维度作为系列），至少两个时间点 | 折线图 |
| compare | 做了同比、环比或环期 | 有分组时为对比柱状图，无分组时只有指标卡 |
| matrix | 两个维度、无时间分组 | 热力图 |
| table | 其余组合（两个维度加时间分组） | 无，只有表 |
| empty | 没有可展示的行 | 无 |

图只画第一个指标：不同单位的指标不能共用一根轴，其余指标在表里。
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from askdata.answer.checks import Finding, QueryResult
from askdata.compile.models import CompiledQuery
from askdata.compile.post import to_decimal
from askdata.contract.index import ContractIndex
from askdata.contract.models import CompareKind, Measure, Unit
from askdata.intent.models import QueryIntent, ResolvedTime

Row = dict[str, Any]
Shape = Literal["single", "category", "trend", "compare", "matrix", "table", "empty"]
ChartKind = Literal["none", "bar", "line", "grouped_bar", "heatmap"]

# 合计行在单元格引用里的行号
TOTAL_ROW = -1

COMPARE_LABEL: dict[str, str] = {"yoy": "去年同期", "mom": "上月", "pop": "上一期"}
COMPARE_NAME: dict[str, str] = {"yoy": "同比", "mom": "环比", "pop": "环期"}

_EMPTY = "—"


# ---------------------------------------------------------------------------
# 数据对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CellRef:
    """结果表中的一个单元格。row 为 TOTAL_ROW 时指合计行。"""

    row: int
    column: str


@dataclass(frozen=True)
class Figure:
    """结论里的一个数字。"""

    # cell：单元格原值；count_rows：结果行数；count_distinct：某一列的不同取值个数（inputs
    # 里只有该列的引用，行号无意义）；relative_change：(b-a)/a，inputs 为 [a, b]；
    # difference：a-b，inputs 为 [a, b]
    kind: Literal["cell", "count_rows", "count_distinct", "relative_change", "difference"]
    value: Decimal | None
    inputs: tuple[CellRef, ...] = ()


@dataclass(frozen=True)
class Segment:
    kind: Literal["text", "label", "figure"]
    text: str
    figure: Figure | None = None


@dataclass(frozen=True)
class Column:
    """表的一列。key 是行字典里的键。"""

    key: str
    title: str
    role: Literal["dimension", "time", "measure", "previous", "growth", "subjects"]
    unit: Unit | None = None
    unit_label: str | None = None


@dataclass(frozen=True)
class Cell:
    """表格单元格：text 是展示文字；value 是供作图的原值（数值为 Decimal 字符串，维度为标签）。"""

    text: str
    value: str | None


@dataclass(frozen=True)
class Chart:
    kind: ChartKind
    # 横轴（柱状、折线）或行（热力）的列键
    x: str | None = None
    # 热力图的列
    y: str | None = None
    # 数值列。对比柱状图另有 previous
    value: str | None = None
    previous: str | None = None
    # 系列列：折线图按维度拆线
    series: str | None = None
    title: str | None = None
    unit: Unit | None = None
    unit_label: str | None = None


@dataclass(frozen=True)
class Answer:
    shape: Shape
    conclusion: tuple[Segment, ...]
    chart: Chart
    columns: tuple[Column, ...]
    # 与 columns 对齐的数据行与合计行
    rows: tuple[tuple[Cell, ...], ...]
    total: tuple[Cell, ...] | None
    # 给用户的提示：时间默认口径、截断、抑制、空结果等
    notes: tuple[str, ...]

    @property
    def conclusion_text(self) -> str:
        return "".join(s.text for s in self.conclusion)


# ---------------------------------------------------------------------------
# 数值格式
# ---------------------------------------------------------------------------


def _q(value: Decimal, places: int) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


def _grouped(value: Decimal, places: int) -> str:
    return f"{_q(value, places):,.{places}f}"


def format_value(
    unit: Unit, unit_label: str | None, value: Decimal | None, *, short: bool = False
) -> str:
    """按单位格式化。short 用于结论句：金额折成万元、亿元。"""
    if value is None:
        return _EMPTY
    if unit == "yuan":
        if short and abs(value) >= Decimal(10) ** 8:
            return f"{_grouped(value / Decimal(10) ** 8, 2)} 亿元"
        if short and abs(value) >= Decimal(10) ** 4:
            return f"{_grouped(value / Decimal(10) ** 4, 2)} 万元"
        return f"{_grouped(value, 2)} 元"
    if unit == "count":
        places = 0 if value == value.to_integral_value() else 2
        return f"{_grouped(value, places)} {unit_label}"
    if unit == "percent":
        return f"{_grouped(value * 100, 2)}%"
    if unit == "multiple":
        return f"{_grouped(value, 2)} 倍"
    return f"{_grouped(value, 1)} 天"


def format_growth(value: Decimal | None) -> str:
    if value is None:
        return _EMPTY
    return f"{'+' if value >= 0 else '-'}{_grouped(abs(value) * 100, 2)}%"


def describe_time(resolved: ResolvedTime) -> str:
    """时间范围的中文说法。整月单独说成「2026年11月」，时点类说成「月末」。"""
    start, end = resolved.start, resolved.end
    whole_month = (
        start.day == 1 and (start.year, start.month) == (end.year, end.month) and _is_month_end(end)
    )
    if whole_month:
        suffix = "末" if resolved.semantics == "point_in_time" else ""
        return f"{start.year}年{start.month}月{suffix}"
    if start == end:
        return start.isoformat()
    return f"{start.isoformat()} 至 {end.isoformat()}"


def _is_month_end(d: date) -> bool:
    return (d + timedelta(days=1)).day == 1


# ---------------------------------------------------------------------------
# 取值与标签
# ---------------------------------------------------------------------------


class _Labeler:
    """把行里的维度值与时间桶翻译成用户看得懂的文字。"""

    def __init__(self, index: ContractIndex, query: CompiledQuery) -> None:
        self._index = index
        self._query = query
        self.dim_cols = [(c.alias, c.member) for c in query.select if c.role == "dimension"]
        self.time_alias = query.time_bucket

    def dim_title(self, member: str) -> str:
        return self._index.dimensions[(self._query.line, member)].title

    def value(self, member: str, raw: Any) -> str:
        dim = self._index.dimensions[(self._query.line, member)]
        if raw is None:
            return "（空）"
        if dim.role == "cohort" and isinstance(raw, date):
            return f"{raw.year}-{raw.month:02d}"
        text = raw.isoformat() if isinstance(raw, date) else str(raw)
        return dim.value_labels.get(text, text)

    def bucket(self, raw: Any) -> str:
        granularity = self._query.resolved.granularity
        if isinstance(raw, date) and granularity in ("month", "quarter", "year", None):
            if granularity == "year":
                return f"{raw.year}"
            if granularity == "quarter":
                return f"{raw.year}Q{(raw.month - 1) // 3 + 1}"
            return f"{raw.year}-{raw.month:02d}"
        return raw.isoformat() if isinstance(raw, date) else str(raw)

    def row_label(self, row: Row) -> str:
        parts = [self.value(member, row[alias]) for alias, member in self.dim_cols]
        if self.time_alias is not None:
            parts.append(self.bucket(row[self.time_alias]))
        return " / ".join(parts)


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------


def _text(s: str) -> Segment:
    return Segment("text", s)


def _label(s: str) -> Segment:
    return Segment("label", s)


class _Builder:
    def __init__(
        self,
        index: ContractIndex,
        intent: QueryIntent,
        query: CompiledQuery,
        result: QueryResult,
        findings: list[Finding],
    ) -> None:
        self.index = index
        self.intent = intent
        self.query = query
        self.result = result
        self.findings = findings
        self.labeler = _Labeler(index, query)
        self.measures: list[Measure] = [index.measures[m] for m in intent.metrics]
        self.first = self.measures[0]
        self.rows = result.rows

    # -- 数字片段

    def _row(self, row_idx: int) -> Row:
        row = self.result.total_row if row_idx == TOTAL_ROW else self.rows[row_idx]
        if row is None:
            raise ValueError("引用了不存在的合计行")
        return row

    def cell(
        self, measure: Measure, row_idx: int, key: str | None = None, *, short: bool = True
    ) -> Segment:
        key = key or measure.name
        row = self._row(row_idx)
        value = to_decimal(row.get(key))
        text = format_value(measure.unit, measure.unit_label, value, short=short)
        return Segment("figure", text, Figure("cell", value, (CellRef(row_idx, key),)))

    def growth_cell(self, measure: Measure, row_idx: int) -> Segment:
        key = f"{measure.name}__growth"
        row = self._row(row_idx)
        value = to_decimal(row.get(key))
        return Segment(
            "figure", format_growth(value), Figure("cell", value, (CellRef(row_idx, key),))
        )

    def count(self, n: int) -> Segment:
        return Segment("figure", str(n), Figure("count_rows", Decimal(n)))

    def count_distinct(self, column: str) -> Segment:
        n = len({r[column] for r in self.rows})
        return Segment(
            "figure", str(n), Figure("count_distinct", Decimal(n), (CellRef(0, column),))
        )

    # -- 范围

    def scope(self) -> str:
        return describe_time(self.query.resolved)

    def notes(self) -> tuple[str, ...]:
        out: list[str] = []
        if self.query.resolved.source == "contract_default":
            out.append(f"未指定时间，按「{self.first.title}」登记的默认口径取 {self.scope()}")
        out += [f.message for f in self.findings]
        return tuple(out)

    # -- 表与图

    def columns(self) -> tuple[Column, ...]:
        cols: list[Column] = []
        for alias, member in self.labeler.dim_cols:
            cols.append(Column(alias, self.labeler.dim_title(member), "dimension"))
        if self.query.time_bucket is not None:
            cols.append(Column(self.query.time_bucket, "时间", "time"))
        for m in self.measures:
            cols.append(Column(m.name, m.title, "measure", m.unit, m.unit_label))
            if self.query.compare_query is not None:
                label = COMPARE_LABEL[self.query.compare_kind or "yoy"]
                cols.append(
                    Column(
                        f"{m.name}__prev", f"{m.title}（{label}）", "previous", m.unit, m.unit_label
                    )
                )
                cols.append(
                    Column(
                        f"{m.name}__growth",
                        f"{COMPARE_NAME[self.query.compare_kind or 'yoy']}变化",
                        "growth",
                    )
                )
        cols.append(Column("subject_count", "主体数", "subjects"))
        return tuple(cols)

    def _cells(self, columns: tuple[Column, ...], row: Row) -> tuple[Cell, ...]:
        dim_member = dict(self.labeler.dim_cols)
        measure_by_key = {m.name: m for m in self.measures}
        out: list[Cell] = []
        for col in columns:
            raw = row.get(col.key)
            if col.role == "dimension":
                label = self.labeler.value(dim_member[col.key], raw)
                out.append(Cell(label, label))
            elif col.role == "time":
                label = self.labeler.bucket(raw)
                out.append(Cell(label, label))
            elif col.role in ("measure", "previous"):
                value = to_decimal(raw)
                m = measure_by_key[col.key.removesuffix("__prev")]
                text = format_value(m.unit, m.unit_label, value)
                out.append(Cell(text, None if value is None else str(value)))
            elif col.role == "growth":
                value = to_decimal(raw)
                out.append(Cell(format_growth(value), None if value is None else str(value)))
            else:
                out.append(Cell(str(raw), str(raw)))
        return tuple(out)

    def _total_cells(self, columns: tuple[Column, ...]) -> tuple[Cell, ...] | None:
        total = self.result.total_row
        if total is None:
            return None
        # 合计行没有维度值与主体数：第一列写「合计」，其余留空
        padded = {**{c.key: None for c in columns}, **total}
        cells = list(self._cells(columns, padded))
        for i, col in enumerate(columns):
            if col.role in ("dimension", "time", "subjects"):
                cells[i] = Cell("合计" if i == 0 else "", None)
        return tuple(cells)

    def chart_base(self) -> dict[str, Any]:
        m = self.first
        return {"value": m.name, "title": m.title, "unit": m.unit, "unit_label": m.unit_label}

    # -- 形状判定

    def shape(self) -> Shape:
        if not self.rows:
            return "empty"
        # 聚合在零行上仍返回一行，主体数为 0 说明范围内没有业务
        if len(self.rows) == 1 and to_decimal(self.rows[0].get("subject_count")) == 0:
            return "empty"
        dims = len(self.labeler.dim_cols)
        has_time = self.query.time_bucket is not None
        if self.query.compare_query is not None:
            return "compare"
        if has_time:
            alias = self.query.time_bucket
            if alias is None:
                raise ValueError("时间分组列缺失")
            buckets = {r[alias] for r in self.rows}
            if dims <= 1 and len(buckets) >= 2:
                return "trend"
            if dims == 0:
                return "single"
            if dims == 1:
                return "category"
            return "table"
        if dims == 0:
            return "single"
        return "category" if dims == 1 else "matrix"

    # -- 各形状

    def build(self) -> Answer:
        shape = self.shape()
        handler = {
            "empty": self._empty,
            "single": self._single,
            "category": self._category,
            "trend": self._trend,
            "compare": self._compare,
            "matrix": self._matrix,
            "table": self._table,
        }[shape]
        conclusion, chart = handler()
        columns = self.columns()
        return Answer(
            shape,
            tuple(conclusion),
            chart,
            columns,
            tuple(self._cells(columns, r) for r in self.rows),
            self._total_cells(columns),
            self.notes(),
        )

    def _empty(self) -> tuple[list[Segment], Chart]:
        m = self.first
        if self.result.suppressed_rows:
            segs = [
                _text("所有分组的主体数都低于最小聚合粒度，结果已全部隐藏，无法给出"),
                _label(m.title),
                _text("。"),
            ]
        else:
            segs = [
                _text("在 "),
                _label(self.scope()),
                _text(" 内没有符合条件的业务记录，无法给出"),
                _label(m.title),
                _text("。"),
            ]
        return segs, Chart("none")

    def _single(self) -> tuple[list[Segment], Chart]:
        row = self.rows[0]
        segs: list[Segment] = [_label(self.scope()), _text("，")]
        for i, m in enumerate(self.measures):
            if i:
                segs.append(_text("；"))
            segs.append(_label(m.title))
            if row.get(m.name) is None:
                segs.append(_text("无法计算（分母为 0 或没有数据）"))
            else:
                segs += [_text("为 "), self.cell(m, 0)]
        segs.append(_text("。"))
        return segs, Chart("none")

    def _extremes(self) -> tuple[int, int] | None:
        key = self.first.name
        present = [
            (i, to_decimal(r[key])) for i, r in enumerate(self.rows) if r.get(key) is not None
        ]
        if len(present) < 2:
            return None
        hi = max(present, key=lambda p: p[1] if p[1] is not None else Decimal(0))
        lo = min(present, key=lambda p: p[1] if p[1] is not None else Decimal(0))
        return hi[0], lo[0]

    def _category(self) -> tuple[list[Segment], Chart]:
        m = self.first
        x, member = self.labeler.dim_cols[0]
        dim_title = self.labeler.dim_title(member)
        segs: list[Segment] = [_label(self.scope()), _text("，共 "), self.count(len(self.rows))]
        segs += [_text(f" 个{dim_title}。")]
        ext = self._extremes()
        if ext is not None:
            hi, lo = ext
            segs += [
                _label(m.title),
                _text("最高的是 "),
                _label(self.labeler.row_label(self.rows[hi])),
                _text("（"),
                self.cell(m, hi),
                _text("），最低的是 "),
                _label(self.labeler.row_label(self.rows[lo])),
                _text("（"),
                self.cell(m, lo),
                _text("）。"),
            ]
        elif len(self.rows) == 1:
            segs += [
                _label(self.labeler.row_label(self.rows[0])),
                _text("的"),
                _label(m.title),
                _text("为 "),
                self.cell(m, 0),
                _text("。"),
            ]
        if (
            len(self.rows) > 1
            and self.result.total_row is not None
            and self.result.total_row.get(m.name) is not None
        ):
            segs += [_text("合计 "), self.cell(m, TOTAL_ROW), _text("。")]
        return segs, Chart("bar", x=x, **self.chart_base())

    def _trend(self) -> tuple[list[Segment], Chart]:
        m = self.first
        alias = self.query.time_bucket
        if alias is None:
            raise ValueError("趋势形状必须有时间分组列")
        series = self.labeler.dim_cols[0][0] if self.labeler.dim_cols else None
        chart = Chart("line", x=alias, series=series, **self.chart_base())
        ordered = sorted(range(len(self.rows)), key=lambda i: self.rows[i][alias])
        if series is None:
            first, last = ordered[0], ordered[-1]
            a, b = to_decimal(self.rows[first][m.name]), to_decimal(self.rows[last][m.name])
            segs: list[Segment] = [
                _label(m.title),
                _text("从 "),
                _label(self.labeler.bucket(self.rows[first][alias])),
                _text(" 的 "),
                self.cell(m, first),
                _text(" 变为 "),
                _label(self.labeler.bucket(self.rows[last][alias])),
                _text(" 的 "),
                self.cell(m, last),
            ]
            if a is not None and b is not None and a != 0:
                change = (b - a) / a
                refs = (CellRef(first, m.name), CellRef(last, m.name))
                segs += [
                    _text("，"),
                    _text("上升" if change >= 0 else "下降"),
                    _text(" "),
                    Segment(
                        "figure",
                        format_growth(abs(change)).lstrip("+"),
                        Figure("relative_change", change, refs),
                    ),
                ]
            segs.append(_text("。"))
            ext = self._extremes()
            if ext is not None:
                hi, _ = ext
                segs += [
                    _text("最高在 "),
                    _label(self.labeler.bucket(self.rows[hi][alias])),
                    _text("（"),
                    self.cell(m, hi),
                    _text("）。"),
                ]
            return segs, chart
        ext = self._extremes()
        segs = [
            _text("按"),
            _label(self.labeler.dim_title(self.labeler.dim_cols[0][1])),
            _text("拆分，共 "),
            self.count_distinct(series),
            _text(" 条走势。"),
        ]
        if ext is not None:
            hi, _ = ext
            segs += [
                _label(m.title),
                _text("最高的是 "),
                _label(self.labeler.row_label(self.rows[hi])),
                _text("（"),
                self.cell(m, hi),
                _text("）。"),
            ]
        return segs, chart

    def _compare(self) -> tuple[list[Segment], Chart]:
        m = self.first
        kind: CompareKind = self.query.compare_kind or "yoy"
        label = COMPARE_LABEL[kind]
        name = COMPARE_NAME[kind]
        prev_key = f"{m.name}__prev"
        dims = len(self.labeler.dim_cols)
        has_time = self.query.time_bucket is not None
        if dims == 0 and not has_time and len(self.rows) == 1:
            return self._compare_single(m, label, name, prev_key)
        noun = (
            f" 个{self.labeler.dim_title(self.labeler.dim_cols[0][1])}，"
            if dims == 1 and not has_time
            else " 行，"
        )
        segs: list[Segment] = [
            _label(self.scope()),
            _text("，共 "),
            self.count(len(self.rows)),
            _text(noun),
        ]
        scored: list[tuple[int, Decimal]] = []
        for i, r in enumerate(self.rows):
            cur, prev = to_decimal(r.get(m.name)), to_decimal(r.get(prev_key))
            growth = to_decimal(r.get(f"{m.name}__growth"))
            # 比率的相对变化容易误读，按百分点的差值排序
            if m.unit == "percent" and cur is not None and prev is not None:
                scored.append((i, cur - prev))
            elif m.unit != "percent" and growth is not None:
                scored.append((i, growth))
        if scored:
            hi = max(scored, key=lambda p: p[1])
            lo = min(scored, key=lambda p: p[1])
            segs += [
                _label(m.title),
                _label(name),
                _text("变化最高的是 "),
                _label(self.labeler.row_label(self.rows[hi[0]])),
                _text("（"),
                *self._change(m, hi[0], prev_key),
                _text("），最低的是 "),
                _label(self.labeler.row_label(self.rows[lo[0]])),
                _text("（"),
                *self._change(m, lo[0], prev_key),
                _text("）。"),
            ]
        else:
            segs += [_label(m.title), _text(f"与{label}的对比见图表。")]
        x = self.labeler.dim_cols[0][0] if dims else self.query.time_bucket
        chart = Chart("grouped_bar", x=x, previous=prev_key, **self.chart_base())
        if has_time and dims == 0:
            chart = Chart("line", x=self.query.time_bucket, previous=prev_key, **self.chart_base())
        return segs, chart

    def _change(self, m: Measure, row_idx: int, prev_key: str) -> list[Segment]:
        """一行的变化：比率给百分点差值，其余给相对变化。"""
        if m.unit != "percent":
            return [self.growth_cell(m, row_idx)]
        row = self.rows[row_idx]
        cur, prev = to_decimal(row[m.name]), to_decimal(row[prev_key])
        if cur is None or prev is None:
            raise ValueError("变化最大的行必须两期都有值")
        diff = cur - prev
        refs = (CellRef(row_idx, m.name), CellRef(row_idx, prev_key))
        return [
            _text("上升 " if diff >= 0 else "下降 "),
            Segment(
                "figure",
                f"{_grouped(abs(diff) * 100, 2)} 个百分点",
                Figure("difference", diff, refs),
            ),
        ]

    def _compare_single(
        self, m: Measure, label: str, name: str, prev_key: str
    ) -> tuple[list[Segment], Chart]:
        row = self.rows[0]
        cur, prev = to_decimal(row.get(m.name)), to_decimal(row.get(prev_key))
        segs: list[Segment] = [_label(self.scope()), _text("，"), _label(m.title)]
        if cur is None:
            return [*segs, _text("无法计算（分母为 0 或没有数据）。")], Chart("none")
        segs += [_text("为 "), self.cell(m, 0)]
        if prev is None:
            segs.append(_text(f"，{label}没有数据，无法计算{name}。"))
            return segs, Chart("none")
        segs += [_text(f"，{label}为 "), self.cell(m, 0, prev_key)]
        if m.unit == "percent":
            diff = cur - prev
            refs = (CellRef(0, m.name), CellRef(0, prev_key))
            segs += [
                _text(f"，较{label}"),
                _text("上升" if diff >= 0 else "下降"),
                _text(" "),
                Segment(
                    "figure",
                    f"{_grouped(abs(diff) * 100, 2)} 个百分点",
                    Figure("difference", diff, refs),
                ),
                _text("。"),
            ]
        else:
            growth = to_decimal(row.get(f"{m.name}__growth"))
            if growth is None:
                segs.append(_text(f"，{label}为 0，无法计算{name}。"))
            else:
                segs += [
                    _text(f"，{name}"),
                    _text("增长" if growth >= 0 else "下降"),
                    _text(" "),
                    Segment(
                        "figure",
                        format_growth(abs(growth)).lstrip("+"),
                        Figure("cell", growth, (CellRef(0, f"{m.name}__growth"),)),
                    ),
                    _text("。"),
                ]
        return segs, Chart("none")

    def _matrix(self) -> tuple[list[Segment], Chart]:
        m = self.first
        (xa, xm), (ya, ym) = self.labeler.dim_cols[0], self.labeler.dim_cols[1]

        segs: list[Segment] = [
            _label(self.scope()),
            _text("，"),
            self.count_distinct(xa),
            _text(f" 个{self.labeler.dim_title(xm)}与 "),
            self.count_distinct(ya),
            _text(f" 个{self.labeler.dim_title(ym)}的组合。"),
        ]
        ext = self._extremes()
        if ext is not None:
            hi, lo = ext
            segs += [
                _label(m.title),
                _text("最高的是 "),
                _label(self.labeler.row_label(self.rows[hi])),
                _text("（"),
                self.cell(m, hi),
                _text("），最低的是 "),
                _label(self.labeler.row_label(self.rows[lo])),
                _text("（"),
                self.cell(m, lo),
                _text("）。"),
            ]
        return segs, Chart("heatmap", x=xa, y=ya, **self.chart_base())

    def _table(self) -> tuple[list[Segment], Chart]:
        segs = [
            _label(self.scope()),
            _text("，共 "),
            self.count(len(self.rows)),
            _text(" 行，见下表。"),
        ]
        return segs, Chart("none")


def build_answer(
    index: ContractIndex,
    intent: QueryIntent,
    query: CompiledQuery,
    result: QueryResult,
    findings: list[Finding],
) -> Answer:
    return _Builder(index, intent, query, result, findings).build()
