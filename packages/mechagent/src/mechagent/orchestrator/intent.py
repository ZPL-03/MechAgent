"""仿真意图标准化模型。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

RequestInputCode = Literal[
    "missing_required_inputs", "invalid_required_inputs", "ambiguous_request"
]


class RequestInputError(ValueError):
    """未通过自然语言执行校验的输入及其诊断类别。"""

    def __init__(
        self, code: RequestInputCode, message: str, missing_fields: Sequence[str] = ()
    ) -> None:
        super().__init__(message)
        self.code = code
        self.missing_fields = tuple(missing_fields)

    @classmethod
    def missing(cls, title: str, fields: Sequence[str]) -> RequestInputError:
        return cls("missing_required_inputs", f"{title}缺少必要参数: {'、'.join(fields)}。", fields)


def missing_fields_from_message(message: str) -> list[str]:
    """读取能力扩展以 ValueError 文本提供的缺参字段。"""

    _, _, tail = message.partition("缺少必要参数:")
    return [field for field in tail.strip().rstrip("。").split("、") if field]


class SimulationIntent(BaseModel):
    """用户自然语言请求的标准化意图。

    Args:
        raw_request: 用户原始请求。
        capability_id: 能力注册表编号。
        analysis_type: 分析类型。
        physics_domain: 物理领域。
        geometry_type: 几何类型。
        missing_fields: 缺失字段列表。
        confidence: 意图识别置信度。
        source: 意图来源。

    Returns:
        SimulationIntent: 标准化仿真意图。

    Raises:
        pydantic.ValidationError: 当字段不满足 schema 时抛出。

    Example:
        >>> SimulationIntent(raw_request="梁静力", capability_id="structural_static")
        SimulationIntent(...)
    """

    model_config = ConfigDict(extra="forbid")

    raw_request: str
    capability_id: str
    analysis_type: str = "static"
    physics_domain: str = "structural"
    geometry_type: Optional[str] = None
    missing_fields: list[str] = Field(default_factory=list)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    source: str = "deterministic"

    @property
    def complete(self) -> bool:
        """判断意图是否具备执行所需字段。

        Args:
            无。

        Returns:
            bool: 无缺失字段时返回 True。

        Raises:
            无。

        Example:
            >>> SimulationIntent(raw_request="x", capability_id="c").complete
            True
        """

        return not self.missing_fields
