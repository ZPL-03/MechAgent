"""求解器抽象接口。"""

from __future__ import annotations

import math
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

from mechagent.core.defaults import DEFAULT_CALCULIX_PATH
from mechagent.core.exceptions import SolverError
from mechagent.core.models import AnalysisType, LoadStepSpec, ModelParams, SimulationCase
from mechagent.core.paths import file_sha256

MAX_FIXED_STATIC_INCREMENTS = 100


def validate_linear_static_schedule(
    steps: Sequence[LoadStepSpec], *, supports_fixed_increments: bool
) -> None:
    """输入模型、作业预检和适配器共用的线弹性静力时间边界。"""

    if not steps:
        raise ValueError("案例至少需要一个分析步。")
    if any(step.analysis is not AnalysisType.STATIC or step.nlgeom for step in steps):
        raise ValueError("分析步必须使用线弹性静力。")
    if not supports_fixed_increments and any(step.increments != 1 for step in steps):
        raise ValueError("CalculiX 线弹性静力每步只支持单个求解增量。")
    total = 0.0
    for step in steps:
        if step.increments > MAX_FIXED_STATIC_INCREMENTS:
            raise ValueError(f"每步最多支持 {MAX_FIXED_STATIC_INCREMENTS} 个固定增量。")
        end = total + step.duration
        if (
            not math.isfinite(end)
            or end <= total
            or total + step.duration / step.increments <= total
        ):
            raise ValueError("累计分析时间必须有限且严格递增。")
        total = end


def compile_case_steps(
    case: SimulationCase,
    steps: Sequence[LoadStepSpec],
    render: Callable[[ModelParams], str],
) -> tuple[str, list[str], str | None]:
    """编译各步并固定共同的网格、材料及边界定义。"""

    mesh_file = case.model.mesh_file
    try:
        mesh_sha256 = file_sha256(mesh_file) if mesh_file is not None else None
        decks = [render(case.to_step_model_params(step.step_id)) for step in steps]
        if mesh_file is not None and file_sha256(mesh_file) != mesh_sha256:
            raise SolverError("编译期间输入网格内容发生变化。")
    except OSError as exc:
        raise SolverError(f"无法读取求解输入：{exc}") from exc
    # 步间只允许载荷等步内卡片变化；前导定义变化时不能用首步数据代替。
    parts = [deck.partition("*STEP") for deck in decks]
    prefix = parts[0][0]
    if any(header != prefix or not marker for header, marker, _ in parts):
        raise SolverError("分析步缺少 *STEP，或各步的网格、材料及边界定义不一致。")
    return prefix, [marker + section for _, marker, section in parts], mesh_sha256


class SolverConfig(BaseModel):
    """求解器运行配置。

    Args:
        solver_path: 求解器可执行文件路径。
        work_dir: 求解工作目录。
        num_cpus: 并行 CPU 核数。
        timeout: 最大允许求解时间，单位为 s。
        max_concurrent: 适配器并发槽位上限；配置共享许可证队列时由多个进程共同遵守。
        license_probe: 可选的许可证探针命令片段；仅由支持该契约的适配器执行。
        license_queue_path: 可选的共享 SQLite 许可证队列路径；仅由支持该契约的适配器执行。
        license_lease_seconds: 跨进程许可证租约时长，必须大于 0。

    Returns:
        SolverConfig: 经过校验的求解器配置。

    Raises:
        pydantic.ValidationError: 当配置字段不满足类型或范围约束时抛出。

    Example:
        >>> SolverConfig(work_dir="mechagent_output/RUN_demo")
        SolverConfig(...)
    """

    model_config = ConfigDict(extra="forbid")

    solver_path: Union[Path, str] = Field(default=DEFAULT_CALCULIX_PATH)
    work_dir: Path = Field(default=Path("mechagent_output"))
    num_cpus: int = Field(default=1, ge=1)
    timeout: int = Field(default=3600, ge=1)
    max_concurrent: int = Field(default=1, ge=1)
    license_probe: tuple[str, ...] | None = None
    license_queue_path: Path | None = None
    license_lease_seconds: float = Field(default=900.0, gt=0)

    @field_validator("license_probe")
    @classmethod
    def _license_probe_must_not_contain_blank_entries(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if value is not None and any(not item.strip() for item in value):
            raise ValueError("solver.license_probe 不能包含空命令片段。")
        return value

    @field_validator("license_lease_seconds")
    @classmethod
    def _license_lease_seconds_must_be_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("solver.license_lease_seconds 必须是有限数值。")
        return value


class SolverArtifact(BaseModel):
    """求解输入或输出文件的可迁移完整性记录。"""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1)
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def collect_solver_artifacts(root: Path, paths: list[Path]) -> list[SolverArtifact]:
    """为求解目录内的文件生成相对路径、大小和 SHA-256 记录。

    求解器产物必须位于同一个工作目录内；符号链接和目录外文件不进入
    结果契约，避免证据引用不可迁移的本机路径。
    """

    resolved_root = root.resolve()
    records: list[SolverArtifact] = []
    seen: set[str] = set()
    normalized_paths: set[Path] = set()
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_absolute() and (root / path).is_file():
            path = root / path
        normalized_paths.add(path)
    for path in sorted(normalized_paths, key=lambda item: str(item)):
        if path.is_symlink():
            raise SolverError(f"求解产物不能是符号链接: {path}")
        if not path.is_file():
            continue
        resolved = path.resolve()
        try:
            relative = resolved.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise SolverError(f"求解产物超出工作目录: {path}") from exc
        if relative in seen:
            continue
        records.append(
            SolverArtifact(
                path=relative,
                size=resolved.stat().st_size,
                sha256=file_sha256(resolved),
            )
        )
        seen.add(relative)
    return records


def enrich_solver_result(result: SolverResult, input_file: Path) -> SolverResult:
    """补齐输入摘要和工作目录内的产物记录。"""

    if result.input_sha256 is not None and result.artifacts:
        return result
    return result.model_copy(
        update={
            "input_sha256": file_sha256(input_file) if input_file.is_file() else None,
            "artifacts": collect_solver_artifacts(
                input_file.parent, [input_file, *result.output_files]
            ),
        }
    )


def solver_result_provenance(result: SolverResult) -> dict[str, Any]:
    """将求解结果的输入摘要和产物记录转换为公开结果字段。"""

    return {
        "input_sha256": result.input_sha256,
        "artifacts": [item.model_dump(mode="json") for item in result.artifacts],
    }


class SolverResult(BaseModel):
    """求解器执行结果。

    Args:
        success: 求解是否成功。
        wall_time: 实际耗时，单位为 s。
        output_files: 物理输出文件路径列表。
        summary: 关键标量结果。
        error_message: 失败诊断信息。
        input_sha256: 求解输入文件的 SHA-256；未生成输入文件时为空。
        artifacts: 工作目录内输入和输出文件的相对路径、大小和 SHA-256。

    Returns:
        SolverResult: 统一求解器结果对象。

    Raises:
        pydantic.ValidationError: 当结果字段不满足 schema 时抛出。

    Example:
        >>> SolverResult(success=True, wall_time=0.1, output_files=[], summary={"u_max": 1.0})
        SolverResult(success=True, wall_time=0.1, output_files=[], summary={'u_max': 1.0}, ...)
    """

    model_config = ConfigDict(extra="forbid")

    success: bool
    wall_time: float = Field(ge=0)
    output_files: list[Path] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    error_message: Optional[str] = None
    input_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    artifacts: list["SolverArtifact"] = Field(default_factory=list)

    @field_validator("wall_time")
    @classmethod
    def _wall_time_must_be_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            msg = "solver.wall_time 必须是有限数值。"
            raise ValueError(msg)
        return value


class AbstractSolver(ABC):
    """所有 FEM 求解器适配器必须实现的抽象基类。

    Args:
        config: 求解器配置。

    Returns:
        AbstractSolver: 具体求解器实例。

    Raises:
        TypeError: 当子类定义与模板方法冲突的 run 时抛出。

    Example:
        >>> class MySolver(AbstractSolver):
        ...     def generate_input(self, model_params): return Path("model.inp")
        ...     def solve(self, input_file):
        ...         return SolverResult(success=True, wall_time=0, summary={})
        ...     def extract_results(self, result): return result.summary
    """

    config: SolverConfig

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if "run" in cls.__dict__:
            msg = "AbstractSolver.run() 是固定模板方法，子类只实现输入生成、执行和结果提取。"
            raise TypeError(msg)

    def __init__(self, config: SolverConfig) -> None:
        self.config = config
        self.config.work_dir.mkdir(parents=True, exist_ok=True)

    @abstractmethod
    def generate_input(self, model_params: ModelParams) -> Path:
        """生成求解器输入文件。

        Args:
            model_params: 结构化仿真参数。

        Returns:
            Path: 生成的输入文件路径。

        Raises:
            SolverError: 当输入文件生成失败时抛出。

        Example:
            >>> solver.generate_input(model_params)
            WindowsPath('mechagent_output/model.inp')
        """

    @abstractmethod
    def solve(self, input_file: Path) -> SolverResult:
        """执行求解器。

        Args:
            input_file: 求解器输入文件路径。

        Returns:
            SolverResult: 求解器执行结果。

        Raises:
            SolverError: 当求解器进程异常失败时抛出。

        Example:
            >>> solver.solve(Path("model.inp"))
            SolverResult(success=True, ...)
        """

    @abstractmethod
    def extract_results(self, result: SolverResult) -> dict[str, Any]:
        """提取统一结果。

        Args:
            result: 求解器执行结果。

        Returns:
            dict[str, Any]: 面向上层 Agent 的结果字典。

        Raises:
            SolverError: 当结果文件缺失或解析失败时抛出。

        Example:
            >>> solver.extract_results(result)
            {'max_displacement_mm': 1.0}
        """

    def run(self, model_params: ModelParams) -> dict[str, Any]:
        """按固定模板执行完整求解流程。

        Args:
            model_params: 结构化仿真参数。

        Returns:
            dict[str, Any]: 统一结果字典。

        Raises:
            SolverError: 当输入生成、求解或结果提取任一阶段失败时抛出。

        Example:
            >>> solver.run(model_params)
            {'success': True, 'max_displacement_mm': 1.0}
        """

        start = time.perf_counter()
        input_file = self.generate_input(model_params)
        result = self.solve(input_file)
        result = enrich_solver_result(result, input_file)
        if not result.success:
            raise SolverError(result.error_message or "求解器返回失败状态。")
        extracted = self.extract_results(result)
        for key, value in solver_result_provenance(result).items():
            extracted.setdefault(key, value)
        extracted.setdefault("wall_time_s", time.perf_counter() - start)
        return extracted

    def run_case(self, case: SimulationCase) -> dict[str, Any]:
        """执行版本化案例。

        适配器可覆盖此方法以实现真实的多分析步和结果字段输出。默认实现只
        接受可无损投影到旧 `ModelParams` 接口的单步案例，遇到未表达的契约
        字段时显式失败，避免静默丢失分析步或场量请求。
        """

        case.ensure_execution_ready()
        return self.run(case.to_model_params())
