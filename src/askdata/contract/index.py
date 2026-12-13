"""合同的只读索引。校验、编译、召回都按名字查成员，统一从这里取。"""

from dataclasses import dataclass

from askdata.contract.models import (
    BusinessLine,
    Contract,
    Dimension,
    Measure,
    SubjectCount,
    Table,
)


@dataclass(frozen=True)
class ContractIndex:
    contract: Contract
    # 度量名全局唯一
    measures: dict[str, Measure]
    # 维度名只在业务线内唯一
    dimensions: dict[tuple[BusinessLine, str], Dimension]
    tables: dict[str, Table]
    subject_counts: dict[str, SubjectCount]

    @classmethod
    def build(cls, contract: Contract) -> "ContractIndex":
        return cls(
            contract=contract,
            measures={m.name: m for m in contract.measures},
            dimensions={(d.line, d.name): d for d in contract.dimensions},
            tables={t.name: t for t in contract.tables},
            subject_counts={s.name: s for s in contract.subject_counts},
        )
