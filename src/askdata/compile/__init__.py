"""编译与执行：意图到 SQL 的纯函数编译、越界检查、只读执行与派生数值计算。"""

from askdata.compile.compiler import compile_query
from askdata.compile.models import CompiledQuery, CompileError, CompileErrorKind

__all__ = ["CompileError", "CompileErrorKind", "CompiledQuery", "compile_query"]
