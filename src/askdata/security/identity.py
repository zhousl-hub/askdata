"""身份目录：用户 ID 到权限组与数据属性的映射。

真实环境里这是企业身份系统，这里只定义接口（`IdentityDirectory`）和一个读 YAML 的演示实现。
目录里查不到的用户一律拒绝，没有「默认放行」的游客身份。
"""

from pathlib import Path
from typing import Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class IdentityError(Exception):
    """身份目录文件不合法，或用户不存在。上游应当拒绝该请求。"""


class UserEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    group: str
    # 平台功能角色（如 ops 运营台），与数据权限组无关：角色不放大也不缩小可见数据
    roles: tuple[str, ...] = ()
    # 数据属性：属性名 -> 取值列表，如 channels、regions
    attributes: dict[str, tuple[str, ...]] = Field(default_factory=dict)


class IdentityDirectory(Protocol):
    def lookup(self, user_id: str) -> UserEntry:
        """用户不存在时抛 IdentityError。"""
        ...


class FileDirectory:
    """演示用的文件目录，启动时整体加载并校验。"""

    def __init__(self, users: dict[str, UserEntry]) -> None:
        self._users = users

    @classmethod
    def load(cls, path: Path) -> "FileDirectory":
        data = yaml.safe_load(path.read_bytes())
        if (
            not isinstance(data, dict)
            or set(data) != {"users"}
            or not isinstance(data["users"], dict)
        ):
            raise IdentityError(f"{path.name}: 顶层只能有 users 映射")
        try:
            users = {
                str(uid): UserEntry.model_validate(body) for uid, body in data["users"].items()
            }
        except ValidationError as exc:
            raise IdentityError(f"{path.name}: {exc}") from exc
        return cls(users)

    def user_ids(self) -> list[str]:
        return list(self._users)

    def lookup(self, user_id: str) -> UserEntry:
        entry = self._users.get(user_id)
        if entry is None:
            raise IdentityError(f"用户 {user_id} 不在身份目录中")
        return entry
