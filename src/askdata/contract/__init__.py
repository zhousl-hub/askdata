"""语义合同：类型化的度量与维度定义，以及加载与一致性检查。"""

from askdata.contract.loader import ContractLoadError, load_contract
from askdata.contract.models import Contract

__all__ = ["Contract", "ContractLoadError", "load_contract"]
