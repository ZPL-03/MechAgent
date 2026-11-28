"""结构静力自然语言解析器。"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from typing import Optional

from mechagent.core.cad import GeometryCandidate
from mechagent.core.materials import AmbiguousMaterialError, match_builtin_material
from mechagent.core.models import (
    AnalysisSpec,
    AnalysisType,
    BCSpec,
    BCType,
    ElementType,
    GeometrySpec,
    GeometryType,
    LoadSpec,
    LoadType,
    MaterialSpec,
    MeshSpec,
    ModelParams,
)
from mechagent.orchestrator.intent import RequestInputError

_NUMBER = r"[-+]?(?:(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?)|(?:\.\d+))(?:e[-+]?\d+)?"
_NUMBER_TOKEN = rf"(?<![\d.])(?<!\d,)({_NUMBER})(?![\d.]|e[-+]?\d)"
_ASSIGN = r"\s*(?:为|是|=|:|：)?\s*"
_UNIT_END = r"(?![a-z0-9_²³^/%·µμ]|\s*[/^²³·]|每|平方|立方)"
_LENGTH_UNITS = "毫米|厘米|米|mm|cm|m"
_FORCE_UNITS = "千牛|牛|kn|n"
_DIMENSION_SEPARATOR = r"[xX×*]"
_PLATE_KEYWORDS = "矩形薄板|矩形板|薄板|板|plate"
_SOLID_KEYWORDS = "长方体|矩形体|实体|块体|solid|block|prism"
_SLOT_KEYWORDS = r"长圆槽孔|长圆孔|槽孔|腰型孔|slotted\s+hole|slot|obround"
# 尺寸省略单位时按同一组尺寸的单位解释；显式单位必须完整匹配。
_OTHER_LENGTH_UNITS = "英寸|英尺|微米|纳米|分米|公里|千米|平方|立方"
_COMPACT_UNIT = rf"[a-z0-9²³^/%·µμ]{{1,16}}?|{_LENGTH_UNITS}|{_OTHER_LENGTH_UNITS}"
_DIMENSION_PART = rf"{_NUMBER_TOKEN}\s*({_COMPACT_UNIT})?\s*{_DIMENSION_SEPARATOR}\s*"
_PRESSURE_UNITS = (
    r"n\s*/\s*mm(?:\^?2|²)|n\s*/\s*cm(?:\^?2|²)|n\s*/\s*m(?:\^?2|²)|"
    r"kn\s*/\s*m(?:\^?2|²)|n\s*/\s*平方毫米|n\s*/\s*平方厘米|"
    r"n\s*/\s*平方米|kn\s*/\s*平方米|mpa|kpa|pa|兆帕|千帕|帕"
)

_MODULUS_LITERAL = re.compile(
    rf"(?:弹性模量|杨氏模量|young'?s modulus|\bE\b){_ASSIGN}{_NUMBER_TOKEN}", re.IGNORECASE
)
_MODULUS_UNITS = r"gpa|mpa|n\s*/\s*mm(?:\^?2|²)|n\s*/\s*平方毫米|吉帕|兆帕"
_LOAD_PREFIX = re.compile(
    rf"{_NUMBER_TOKEN}(?P<space>\s*)"
    rf"(?P<unit>{_PRESSURE_UNITS}|{_FORCE_UNITS}|psi|lbf|bar|gpa|吉帕|磅力)",
    re.IGNORECASE,
)
_LOAD_UNIT = re.compile(
    rf"(?:(?P<pressure>{_PRESSURE_UNITS})|"
    rf"(?P<force>{_FORCE_UNITS})(?:\s*/\s*(?P<length>{_LENGTH_UNITS}))?){_UNIT_END}",
    re.IGNORECASE,
)
_DEFAULT_UNIT_FOLLOWERS = re.compile(
    r"(?:of|with|and|for|thick|wide|long|steel|aluminum|aluminium|plate|solid|block|prism|"
    r"beam|cantilever|static)\b",
    re.IGNORECASE,
)
_SLOT_NAMED_PAIR = re.compile(
    rf"(?:{_SLOT_KEYWORDS})\s*(?:的)?\s*(?:长|长度|槽长|length){_ASSIGN}{_NUMBER_TOKEN}"
    rf"\s*({_COMPACT_UNIT})?\s*[,，、]\s*(?:宽|宽度|槽宽|width){_ASSIGN}{_NUMBER_TOKEN}",
    re.IGNORECASE,
)


def looks_like_static_request(request: str) -> bool:
    """判断请求是否属于结构静力分析。

    Args:
        request: 用户自然语言请求。

    Returns:
        bool: 属于结构静力分析时返回 True。

    Raises:
        无。

    Example:
        >>> looks_like_static_request("长1000mm 的悬臂梁静力分析")
        True
    """

    text = _normalized(request)
    has_static = any(
        keyword in request
        for keyword in (
            "静力",
            "受力",
            "载荷",
            "荷载",
            "受压",
            "受拉",
            "均布",
            "压力",
            "固支",
            "简支",
            "固定",
            "挠度",
            "位移",
            "应力",
            "应变",
            "变形",
        )
    )
    has_static = has_static or any(
        keyword in text
        for keyword in (
            "static",
            "load",
            "force",
            "deflection",
            "displacement",
            "stress",
            "strain",
            "deformation",
        )
    )
    has_static = has_static or _LOAD_PREFIX.search(request) is not None
    has_geometry = bool(_detect_geometry_types(request))
    has_action = any(
        keyword in request
        for keyword in (
            "求",
            "求解",
            "分析",
            "计算",
            "仿真",
            "输出",
            "给出",
            "报告",
            "评估",
            "校核",
        )
    )
    has_action = has_action or any(
        keyword in text
        for keyword in (
            "solve",
            "analyze",
            "simulate",
            "compute",
            "calculate",
            "report",
            "evaluate",
        )
    )
    return has_static and (has_geometry or has_action)


def parse_static_model_params(request: str) -> ModelParams:
    """将结构静力自然语言请求转换为结构化仿真参数。

    Args:
        request: 用户自然语言请求。

    Returns:
        ModelParams: 可传递给网格器和求解器的结构化参数。

    Raises:
        ValueError: 当请求不属于结构静力分析或缺少必要参数时抛出。

    Example:
        >>> params = parse_static_model_params(
        ...     "长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，向下1000N"
        ... )
        >>> params.geometry.type.value
        'beam'
    """

    geometry_types = _detect_geometry_types(request)
    if len(geometry_types) > 1:
        msg = (
            "结构静力分析请求包含多个几何类型: "
            f"{'、'.join(_geometry_type_label(item) for item in geometry_types)}。"
            "请拆分为单个仿真任务，或用分号、句号、换行分隔多个完整任务。"
        )
        raise RequestInputError("ambiguous_request", msg, ("单一几何类型",))

    geometry_type = geometry_types[0] if geometry_types else None
    if geometry_type is GeometryType.BEAM:
        return parse_static_beam_model_params(request)
    if geometry_type is GeometryType.PLATE:
        return parse_static_plate_model_params(request)
    if geometry_type is GeometryType.SOLID:
        return parse_static_solid_model_params(request)

    raise RequestInputError.missing("结构静力分析", ("几何类型",))


def build_static_request_from_geometry(candidate: GeometryCandidate, completion: str) -> str:
    """由 CAD 几何候选与自然语言补全合成结构静力请求。

    把几何候选的包围盒尺寸按几何类型重新解释（梁取最长边为长度、其余两边为截面；板取最薄边为厚度；
    实体取长宽高），与用户补全的材料、载荷与边界文本拼接为完整自然语言请求，复用既有结构静力解析器。

    Args:
        candidate: 由 CAD 几何摘要派生的几何候选。
        completion: 描述材料、载荷与边界的自然语言补全。

    Returns:
        str: 可由 `parse_static_model_params` 解析的结构静力请求。

    Raises:
        ValueError: 当几何类型不支持 CAD 到求解链路或补全为空时抛出。

    Example:
        >>> request = build_static_request_from_geometry(candidate, "材料钢，一端固支，端部1000N")
        >>> "悬臂梁" in request
        True
    """

    ordered = sorted(candidate.dimensions.values(), reverse=True)
    if len(ordered) < 3:
        msg = "几何候选尺寸不足以合成求解请求。"
        raise ValueError(msg)
    large = _format_length(ordered[0])
    mid = _format_length(ordered[1])
    small = _format_length(ordered[2])
    completion_text = completion.strip().rstrip("。.，,")
    if not completion_text:
        msg = "缺少材料、载荷与边界的自然语言补全。"
        raise ValueError(msg)

    if candidate.geometry_type is GeometryType.BEAM:
        phrase = f"长{large}mm、截面{mid}mmx{small}mm的悬臂梁"
    elif candidate.geometry_type is GeometryType.PLATE:
        phrase = f"长{large}mm、宽{mid}mm、厚{small}mm的矩形板"
    elif candidate.geometry_type is GeometryType.SOLID:
        phrase = f"长方体实体{large}mmx{mid}mmx{small}mm"
    else:
        msg = f"几何类型 {candidate.geometry_type.value} 暂不支持 CAD 到求解链路。"
        raise ValueError(msg)

    request = f"{phrase}，{completion_text}"
    if not any(keyword in request for keyword in ("分析", "求解", "求")):
        request = f"{request}静力分析"
    return request


def parse_static_model_params_from_geometry(
    candidate: GeometryCandidate, completion: str
) -> ModelParams:
    """将 CAD 几何候选与自然语言补全合并解析为结构化仿真参数。

    Args:
        candidate: 由 CAD 几何摘要派生的几何候选。
        completion: 描述材料、载荷与边界的自然语言补全。

    Returns:
        ModelParams: 可传递给网格器和求解器的结构化参数，`metadata.geometry_source` 标记为 ``cad``。

    Raises:
        ValueError: 当合成请求缺少必要仿真参数或几何类型不支持时抛出。
    """

    request = build_static_request_from_geometry(candidate, completion)
    params = parse_static_model_params(request)
    return params.model_copy(
        update={"metadata": {**params.metadata, **candidate.to_model_metadata()}}
    )


def _format_length(value: float) -> str:
    return f"{value:g}"


def detect_static_geometry_type(request: str) -> Optional[str]:
    """识别结构静力请求中的几何类型。

    Args:
        request: 用户自然语言请求。

    Returns:
        Optional[str]: 识别到的几何类型，未识别时返回 None。

    Raises:
        无。

    Example:
        >>> detect_static_geometry_type("矩形板静力分析")
        'plate'
    """

    geometry_type = _detect_geometry_type(request)
    return geometry_type.value if geometry_type is not None else None


def split_static_simulation_requests(request: str) -> tuple[str, ...]:
    """将复合结构静力请求拆分为多个单一仿真请求。

    Args:
        request: 用户自然语言请求。

    Returns:
        tuple[str, ...]: 每个元素对应一个可独立解析的结构静力请求。

    Raises:
        无。

    Example:
        >>> split_static_simulation_requests("梁长1000mm，端部1000N；矩形板300mmx200mmx5mm")
        ('梁长1000mm，端部1000N', '矩形板300mmx200mmx5mm')
    """

    segments = _split_request_clauses(request)
    executable_segments = tuple(
        segment
        for segment in segments
        if _detect_geometry_type(segment) is not None and looks_like_static_request(segment)
    )
    # 无法分配的子句可能描述载荷或约束，不能在拆分时省略。
    if len(executable_segments) >= 2 and len(executable_segments) == len(segments):
        return executable_segments
    return (request.strip(),)


def detect_static_missing_fields(request: str) -> list[str]:
    """识别结构静力请求缺少的必要字段。

    Args:
        request: 用户自然语言请求。

    Returns:
        list[str]: 缺少字段名称。

    Raises:
        无。

    Example:
        >>> detect_static_missing_fields("悬臂梁一端固支，端部向下1000N")
        ['梁长', '矩形截面尺寸', '材料']
    """

    try:
        parse_static_model_params(request)
    except RequestInputError as exc:
        return list(exc.missing_fields)
    except ValueError:
        # 无效值和模型约束由统一执行校验报告，不能归入缺参。
        return []
    return []


def parse_static_beam_model_params(request: str) -> ModelParams:
    """将静力梁自然语言请求转换为结构化仿真参数。

    Args:
        request: 用户自然语言请求，需包含梁长、矩形截面、材料、固支边界和载荷。

    Returns:
        ModelParams: 可传递给网格器和求解器的结构化参数。

    Raises:
        ValueError: 当请求缺少必要仿真参数或能力不支持时抛出。

    Example:
        >>> params = parse_static_beam_model_params(
        ...     "长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，向下50kN/m"
        ... )
        >>> params.loads[0].type.value
        'line_load'
    """

    if _detect_geometry_type(request) is not GeometryType.BEAM:
        msg = "自然语言解析器支持结构静力梁分析请求。"
        raise ValueError(msg)

    _ensure_text_scope(request, GeometryType.BEAM)
    length = _extract_named_length(request, ("梁长", "长度", "长", "length", "l"))
    section = _extract_rectangular_section(request)
    material = _extract_material(request)
    amount = _extract_magnitude(request, (LoadType.FORCE, LoadType.LINE_LOAD))
    direction = _extract_load_direction(request, GeometryType.BEAM) if amount else None
    _require_inputs(
        "静力梁分析",
        (length is not None, "梁长"),
        (section is not None, "矩形截面尺寸"),
        (material is not None, "材料"),
        (_has_fixed_root(request), "固支边界"),
        (amount is not None, "载荷"),
        (amount is None or direction is not None, "载荷方向"),
    )

    assert length is not None
    assert section is not None
    assert material is not None
    assert amount is not None and direction is not None

    load_kind, magnitude = amount
    load = LoadSpec(
        type=load_kind,
        magnitude=magnitude,
        region="span" if load_kind is LoadType.LINE_LOAD else "tip",
        direction=direction,
    )
    width, height = section
    load_case = (
        "cantilever_uniform_line_load"
        if load.type is LoadType.LINE_LOAD
        else "cantilever_tip_force"
    )
    return ModelParams(
        geometry=GeometrySpec(
            type=GeometryType.BEAM,
            dimensions={"length": length, "width": width, "height": height},
        ),
        material=material,
        loads=[load],
        bcs=[
            BCSpec(
                type=BCType.FIXED,
                region="root",
                dofs=["ux", "uy", "uz", "rx", "ry", "rz"],
                values=[0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            )
        ],
        mesh=MeshSpec(element_type=ElementType.B31, seed_size=max(length / 100.0, 1.0)),
        analysis=AnalysisSpec(type=AnalysisType.STATIC, nlgeom=False),
        case_id="STATIC-BEAM",
        load_case=load_case,
        metadata={
            "source": "natural_language",
            "raw_request": request,
        },
    )


def parse_static_plate_model_params(request: str) -> ModelParams:
    """将静力板自然语言请求转换为结构化仿真参数。

    Args:
        request: 用户自然语言请求，需包含板长、板宽、板厚、材料、支承和面载荷。

    Returns:
        ModelParams: 可传递给网格器和求解器的结构化参数。

    Raises:
        ValueError: 当请求缺少必要仿真参数或能力不支持时抛出。

    Example:
        >>> params = parse_static_plate_model_params(
        ...     "长300mm、宽200mm、厚5mm、材料铝的矩形板，四边简支，承受0.01MPa均布压力"
        ... )
        >>> params.geometry.type.value
        'plate'
    """

    if _detect_geometry_type(request) is not GeometryType.PLATE:
        msg = "自然语言解析器支持结构静力板分析请求。"
        raise ValueError(msg)

    _ensure_text_scope(request, GeometryType.PLATE)
    dimensions = _extract_plate_dimensions(request)
    material = _extract_material(request)
    pressure = _extract_magnitude(request, (LoadType.PRESSURE,))
    direction = _extract_load_direction(request, GeometryType.PLATE) if pressure else None
    _require_inputs(
        "静力板分析",
        (dimensions is not None, "板长、板宽和板厚"),
        (
            dimensions is None
            or not _has_circular_hole(request)
            or bool(_dimension_hole_radii(dimensions)),
            "圆孔直径或半径",
        ),
        (
            dimensions is None
            or not _has_plate_slot(request)
            or _is_slotted_plate_dimensions(dimensions),
            "槽孔长度和宽度",
        ),
        (material is not None, "材料"),
        (_has_simple_support(request), "支承边界"),
        (pressure is not None, "面载荷"),
    )

    assert dimensions is not None
    assert material is not None
    assert pressure is not None and direction is not None

    length = dimensions["length"]
    width = dimensions["width"]
    load_case = (
        "perforated_plate_pressure"
        if _is_perforated_plate_dimensions(dimensions)
        else "simply_supported_pressure"
    )
    seed_size = _plate_seed_size(length, width, dimensions)
    return ModelParams(
        geometry=GeometrySpec(type=GeometryType.PLATE, dimensions=dimensions),
        material=material,
        loads=[
            LoadSpec(
                type=LoadType.PRESSURE,
                magnitude=pressure[1],
                region="top_surface",
                direction=direction,
            )
        ],
        bcs=[
            BCSpec(
                type=BCType.SIMPLE_SUPPORT,
                region="all_edges",
                dofs=["uz"],
                values=[0.0],
            )
        ],
        mesh=MeshSpec(element_type=ElementType.S4, seed_size=seed_size),
        analysis=AnalysisSpec(type=AnalysisType.STATIC, nlgeom=False),
        case_id="STATIC-PERFORATED-PLATE"
        if load_case == "perforated_plate_pressure"
        else "STATIC-PLATE",
        load_case=load_case,
        metadata={
            "source": "natural_language",
            "raw_request": request,
        },
    )


def parse_static_solid_model_params(request: str) -> ModelParams:
    """将静力实体块自然语言请求转换为结构化仿真参数。

    Args:
        request: 用户自然语言请求，需包含长宽高、材料、固定端和端面载荷。

    Returns:
        ModelParams: 可传递给网格器和求解器的结构化参数。

    Raises:
        ValueError: 当请求缺少必要仿真参数或能力不支持时抛出。

    Example:
        >>> params = parse_static_solid_model_params(
        ...     "长方体实体100mmx20mmx20mm，材料钢，左端固定，右端承受10MPa轴向拉伸静力分析"
        ... )
        >>> params.geometry.type.value
        'solid'
    """

    if _detect_geometry_type(request) is not GeometryType.SOLID:
        msg = "自然语言解析器支持结构静力实体块分析请求。"
        raise ValueError(msg)

    _ensure_text_scope(request, GeometryType.SOLID)
    dimensions = _extract_solid_dimensions(request)
    material = _extract_material(request)
    amount = _extract_magnitude(request, (LoadType.PRESSURE, LoadType.FORCE))
    direction = _extract_load_direction(request, GeometryType.SOLID) if amount else None
    _require_inputs(
        "静力实体分析",
        (dimensions is not None, "实体长、宽和高"),
        (material is not None, "材料"),
        (_has_fixed_root(request), "固定边界"),
        (amount is not None, "端面载荷"),
        (amount is None or direction is not None, "端面载荷方向"),
    )

    assert dimensions is not None
    assert material is not None
    assert amount is not None and direction is not None

    load_kind, magnitude = amount
    load = LoadSpec(type=load_kind, magnitude=magnitude, region="end_face", direction=direction)
    length = dimensions["length"]
    width = dimensions["width"]
    height = dimensions["height"]
    seed_size = max(min(length, width, height) / 2.0, 1.0)
    load_case = (
        "fixed_solid_axial_pressure"
        if load.type is LoadType.PRESSURE
        else "fixed_solid_axial_force"
    )
    return ModelParams(
        geometry=GeometrySpec(type=GeometryType.SOLID, dimensions=dimensions),
        material=material,
        loads=[load],
        bcs=[
            BCSpec(
                type=BCType.FIXED,
                region="root",
                dofs=["ux", "uy", "uz"],
                values=[0.0, 0.0, 0.0],
            )
        ],
        mesh=MeshSpec(element_type=ElementType.C3D8R, seed_size=seed_size),
        analysis=AnalysisSpec(type=AnalysisType.STATIC, nlgeom=False),
        case_id="STATIC-SOLID",
        load_case=load_case,
        metadata={
            "source": "natural_language",
            "raw_request": request,
        },
    )


def _detect_geometry_type(request: str) -> Optional[GeometryType]:
    geometry_types = _detect_geometry_types(request)
    if len(geometry_types) == 1:
        return geometry_types[0]
    return None


def _detect_geometry_types(request: str) -> tuple[GeometryType, ...]:
    text = _normalized(request)
    geometry_types: list[GeometryType] = []
    if any(keyword in request for keyword in ("实体", "块体", "长方体", "矩形体")) or any(
        keyword in text for keyword in ("solid", "block", "prism")
    ):
        geometry_types.append(GeometryType.SOLID)
    if any(keyword in request for keyword in ("板", "薄板", "矩形板")) or "plate" in text:
        geometry_types.append(GeometryType.PLATE)
    if any(keyword in request for keyword in ("梁", "悬臂梁")) or "beam" in text:
        geometry_types.append(GeometryType.BEAM)
    return tuple(geometry_types)


def _geometry_type_label(geometry_type: GeometryType) -> str:
    labels = {
        GeometryType.BEAM: "梁",
        GeometryType.PLATE: "板",
        GeometryType.SOLID: "实体",
    }
    return labels.get(geometry_type, geometry_type.value)


def _split_request_clauses(request: str) -> tuple[str, ...]:
    return tuple(
        segment.strip(" \t\r\n:：,，")
        for segment in re.split(r"[；;\n。]+", request)
        if segment.strip(" \t\r\n:：,，")
    )


def _require_inputs(title: str, *requirements: tuple[bool, str]) -> None:
    missing = [field for present, field in requirements if not present]
    if missing:
        raise RequestInputError.missing(title, missing)


def _normalized(text: str) -> str:
    return text.strip().lower().replace("×", "x").replace("，", ",")


def _number(value: str) -> float:
    return float(value.replace(",", ""))


def _consistent_value(field: str, values: Iterable[float | None]) -> float | None:
    # 同一尺寸可用不同单位重述；归一后不一致时由用户决定取值。
    resolved = None
    for value in values:
        if value is None:
            continue
        if resolved is not None and not math.isclose(resolved, value, rel_tol=1e-12):
            raise RequestInputError("ambiguous_request", f"{field}存在冲突的数值。")
        resolved = value
    return resolved


def _unit_after(text: str, units: str, field: str, *, optional: bool = False) -> str | None:
    match = re.match(rf"\s*({units}){_UNIT_END}", text, re.IGNORECASE)
    if match is not None:
        return match.group(1)
    suffix = text.lstrip()
    if optional and (
        not re.match(rf"[a-zA-Z0-9²³^/%·µμ]|{_OTHER_LENGTH_UNITS}|英里|每", suffix)
        or (suffix != text and _DEFAULT_UNIT_FOLLOWERS.match(suffix))
    ):
        return None
    raise RequestInputError("invalid_required_inputs", f"{field}的单位无效或缺失。")


def _extract_named_length(text: str, names: tuple[str, ...]) -> Optional[float]:
    aliases = []
    for name in names:
        prefix = r"(?<![a-z0-9_])" if name.isascii() else ""
        if name in {"长", "长度", "宽", "宽度", "高", "高度", "厚", "厚度"}:
            prefix = r"(?<!孔)(?<!槽)"
        aliases.append(prefix + re.escape(name))
    pattern = re.compile(rf"(?:{'|'.join(aliases)}){_ASSIGN}{_NUMBER_TOKEN}", re.IGNORECASE)
    values = (
        _length_to_mm(
            _number(match.group(1)),
            _unit_after(text[match.end() :], _LENGTH_UNITS, names[0]) or "mm",
        )
        for match in pattern.finditer(text)
    )
    return _consistent_value(names[0], values)


def _compact_values(text: str, match: re.Match[str], fields: tuple[str, ...]) -> tuple[float, ...]:
    amounts = [_number(match.group(2 * index + 1)) for index in range(len(fields))]
    units = [match.group(2 * index + 2) for index in range(len(fields) - 1)]
    units.append(_unit_after(text[match.end() :], _LENGTH_UNITS, fields[-1], optional=True))
    factors = []
    for field, unit in zip(fields, units, strict=True):
        try:
            factors.append(_length_to_mm(1.0, unit) if unit else None)
        except ValueError as exc:
            raise RequestInputError("invalid_required_inputs", f"{field}的单位无效。") from exc
    present = {factor for factor in factors if factor is not None}
    if len(present) > 1 and None in factors:
        raise RequestInputError(
            "ambiguous_request", f"{'、'.join(fields)}使用不同单位时须逐项标明单位。"
        )
    default = next(iter(present), 1.0)
    return tuple(
        amount * (factor or default) for amount, factor in zip(amounts, factors, strict=True)
    )


def _compact_dimensions(
    text: str, keywords: str, fields: tuple[str, ...], *, allow_prefix: bool = False
) -> list[tuple[float, ...]]:
    body = _DIMENSION_PART * (len(fields) - 1) + _NUMBER_TOKEN
    # 成组尺寸绑定相邻的几何名称，避免把孔和槽的局部尺寸归到板或实体。
    suffix_pattern = re.compile(
        rf"(?:{keywords})[^0-9+.,，、;；。\n-]{{0,20}}?{body}", re.IGNORECASE
    )
    matches = [*suffix_pattern.finditer(text)]
    if allow_prefix:
        next_geometry = rf"(?=\s*(?:(?:{_COMPACT_UNIT})\s*)?(?:的\s*|de\s+)?(?:{keywords}))"
        matches.extend(re.finditer(body + next_geometry, text, re.IGNORECASE))
    return [_compact_values(text, match, fields) for match in matches]


def _resolve_dimensions(
    text: str,
    named_fields: tuple[tuple[str, ...], ...],
    compact: Iterable[tuple[float, ...]],
) -> tuple[float, ...] | None:
    grouped = list(compact)
    values = [
        _consistent_value(
            names[0], (_extract_named_length(text, names), *(group[index] for group in grouped))
        )
        for index, names in enumerate(named_fields)
    ]
    if any(value is None for value in values):
        return None
    return tuple(value for value in values if value is not None)


def _extract_rectangular_section(text: str) -> Optional[tuple[float, float]]:
    dimensions = _resolve_dimensions(
        text,
        (
            ("截面宽度", "截面宽", "宽度", "宽", "section width", "width", "w"),
            ("截面高度", "截面高", "高度", "高", "section height", "height", "h"),
        ),
        _compact_dimensions(text, r"截面(?:尺寸)?|section", ("截面宽度", "截面高度")),
    )
    if dimensions is None:
        return None
    width, height = dimensions
    return width, height


def _extract_plate_dimensions(text: str) -> Optional[dict[str, float]]:
    # “槽孔长…、宽…”的第二项沿用槽孔范围，不是板宽。
    plate_text = _SLOT_NAMED_PAIR.sub(" ", text)
    plate_text = re.sub(
        r"\b(slot|obround)\s+(length|width)\b", r"\1_\2", plate_text, flags=re.IGNORECASE
    )
    dimensions = _resolve_dimensions(
        plate_text,
        (
            ("板长", "长度", "长", "length", "l"),
            ("板宽", "宽度", "宽", "width", "b"),
            ("板厚", "厚度", "厚", "thickness", "t"),
        ),
        _compact_dimensions(
            plate_text, _PLATE_KEYWORDS, ("板长", "板宽", "板厚"), allow_prefix=True
        ),
    )
    if dimensions is None:
        return None
    values = dict(zip(("length", "width", "thickness"), dimensions, strict=True))
    return _with_plate_features(text, values)


def _with_plate_features(text: str, dimensions: dict[str, float]) -> dict[str, float]:
    enriched = dict(dimensions)
    holes = _extract_plate_holes(text, dimensions["length"], dimensions["width"])
    if holes:
        first_radius, first_center_x, first_center_y = holes[0]
        enriched.update(
            {
                "hole_count": float(len(holes)),
                "hole_radius": first_radius,
                "hole_center_x": first_center_x,
                "hole_center_y": first_center_y,
            }
        )
        for index, (radius, center_x, center_y) in enumerate(holes, start=1):
            enriched[f"hole_{index}_radius"] = radius
            enriched[f"hole_{index}_center_x"] = center_x
            enriched[f"hole_{index}_center_y"] = center_y
    slot = _extract_plate_slot(text, dimensions["length"], dimensions["width"])
    if slot is not None:
        slot_length, slot_width, slot_center_x, slot_center_y = slot
        enriched.update(
            {
                "slot_count": 1.0,
                "slot_length": slot_length,
                "slot_width": slot_width,
                "slot_center_x": slot_center_x,
                "slot_center_y": slot_center_y,
                "slot_1_length": slot_length,
                "slot_1_width": slot_width,
                "slot_1_center_x": slot_center_x,
                "slot_1_center_y": slot_center_y,
            }
        )
    return enriched


def _has_circular_hole(text: str) -> bool:
    has_slot = _has_plate_slot(text)
    text = re.sub(_SLOT_KEYWORDS, " ", text, flags=re.IGNORECASE)
    normalized = _normalized(text)
    return (
        any(keyword in text for keyword in ("圆孔", "孔径", "孔半径", "中心孔", "带孔", "多孔"))
        or any(keyword in normalized for keyword in ("hole", "perforated", "circular opening"))
        or ("开孔" in text and not has_slot)
    )


def _has_plate_slot(text: str) -> bool:
    normalized = _normalized(text)
    return any(
        keyword in text for keyword in ("槽孔", "长圆孔", "长圆槽孔", "腰型孔", "槽长", "槽宽")
    ) or any(
        keyword in normalized for keyword in ("slot", "slotted hole", "obround", "rounded slot")
    )


def _extract_plate_holes(
    text: str,
    length: float,
    width: float,
) -> tuple[tuple[float, float, float], ...]:
    if re.search(r"(?:孔|hole)\s*\d+", text, flags=re.IGNORECASE):
        return _extract_indexed_holes(text)

    hole_radius = _extract_hole_radius(text)
    if hole_radius is None:
        return ()
    center_x, center_y = _extract_hole_center(text, length, width)
    return ((hole_radius, center_x, center_y),)


def _extract_indexed_holes(text: str) -> tuple[tuple[float, float, float], ...]:
    markers = tuple(re.finditer(r"(?:孔|hole)\s*\d+", text, flags=re.IGNORECASE))
    holes: list[tuple[float, float, float]] = []
    for marker_index, marker in enumerate(markers):
        next_start = (
            markers[marker_index + 1].start() if marker_index + 1 < len(markers) else len(text)
        )
        segment = text[marker.start() : next_start]
        radius = _extract_hole_radius(segment)
        center_x = _extract_named_length(
            segment,
            ("孔中心x", "孔心x", "中心x", "hole center x", "center x", "hole_center_x", "x"),
        )
        center_y = _extract_named_length(
            segment,
            ("孔中心y", "孔心y", "中心y", "hole center y", "center y", "hole_center_y", "y"),
        )
        if radius is None or center_x is None or center_y is None:
            return ()
        holes.append((radius, center_x, center_y))
    return tuple(holes)


def _extract_hole_radius(text: str) -> Optional[float]:
    diameter = _extract_named_length(
        text, ("孔径", "孔直径", "圆孔直径", "hole diameter", "diameter")
    )
    radius = _extract_named_length(text, ("孔半径", "圆孔半径", "hole radius", "radius"))
    return _consistent_value("圆孔半径", (radius, diameter / 2.0 if diameter is not None else None))


def _extract_hole_center(text: str, length: float, width: float) -> tuple[float, float]:
    x_value = _extract_named_length(text, ("孔中心x", "孔心x", "hole center x", "hole_center_x"))
    y_value = _extract_named_length(text, ("孔中心y", "孔心y", "hole center y", "hole_center_y"))
    return _resolve_center(
        "孔心",
        x_value,
        y_value,
        length,
        width,
        explicit=bool(re.search(r"偏心|\boff[- ]cent(?:er|re)\b", text, re.IGNORECASE)),
    )


def _extract_plate_slot(
    text: str,
    length: float,
    width: float,
) -> Optional[tuple[float, float, float, float]]:
    if not _has_plate_slot(text):
        return None

    slot_length = _extract_named_length(
        text,
        (
            "槽孔长度",
            "槽孔长",
            "槽长",
            "长圆孔长度",
            "长圆孔长",
            "长圆槽孔长度",
            "长圆槽孔长",
            "腰型孔长度",
            "腰型孔长",
            "slot length",
            "slot_length",
            "obround length",
        ),
    )
    slot_width = _extract_named_length(
        text,
        (
            "槽孔宽度",
            "槽孔宽",
            "槽宽",
            "长圆孔宽度",
            "长圆孔宽",
            "长圆槽孔宽度",
            "长圆槽孔宽",
            "腰型孔宽度",
            "腰型孔宽",
            "slot width",
            "slot_width",
            "obround width",
        ),
    )
    compact = _compact_dimensions(text, _SLOT_KEYWORDS, ("槽孔长度", "槽孔宽度"))
    compact.extend(
        _compact_values(text, match, ("槽孔长度", "槽孔宽度"))
        for match in _SLOT_NAMED_PAIR.finditer(text)
    )
    slot_length = _consistent_value("槽孔长度", (slot_length, *(pair[0] for pair in compact)))
    slot_width = _consistent_value("槽孔宽度", (slot_width, *(pair[1] for pair in compact)))
    if slot_length is None or slot_width is None:
        return None

    center_x, center_y = _extract_slot_center(text, length, width)
    return (slot_length, slot_width, center_x, center_y)


def _extract_slot_center(text: str, length: float, width: float) -> tuple[float, float]:
    x_value = _extract_named_length(
        text,
        (
            "槽孔中心x",
            "槽中心x",
            "长圆孔中心x",
            "长圆槽孔中心x",
            "slot center x",
            "slot_center_x",
        ),
    )
    y_value = _extract_named_length(
        text,
        (
            "槽孔中心y",
            "槽中心y",
            "长圆孔中心y",
            "长圆槽孔中心y",
            "slot center y",
            "slot_center_y",
        ),
    )
    return _resolve_center("槽孔中心", x_value, y_value, length, width)


def _resolve_center(
    field: str,
    x: float | None,
    y: float | None,
    length: float,
    width: float,
    *,
    explicit: bool = False,
) -> tuple[float, float]:
    if x is None and y is None and not explicit:
        return length / 2.0, width / 2.0
    _require_inputs(field, (x is not None, field + " X"), (y is not None, field + " Y"))
    assert x is not None and y is not None
    return x, y


def _is_perforated_plate_dimensions(dimensions: dict[str, float]) -> bool:
    return (
        "hole_radius" in dimensions
        or dimensions.get("hole_count", 0.0) >= 1.0
        or _is_slotted_plate_dimensions(dimensions)
    )


def _is_slotted_plate_dimensions(dimensions: dict[str, float]) -> bool:
    return "slot_length" in dimensions or dimensions.get("slot_count", 0.0) >= 1.0


def _plate_seed_size(length: float, width: float, dimensions: dict[str, float]) -> float:
    base = max(min(length, width) / 40.0, 1.0)
    hole_radii = _dimension_hole_radii(dimensions)
    if not hole_radii:
        return base
    return max(min(base, min(hole_radii) / 3.0), 0.75)


def _dimension_hole_radii(dimensions: dict[str, float]) -> tuple[float, ...]:
    hole_count = int(dimensions.get("hole_count", 0.0))
    radii = [
        radius
        for index in range(1, hole_count + 1)
        if (radius := dimensions.get(f"hole_{index}_radius")) is not None
    ]
    if (radius := dimensions.get("hole_radius")) is not None:
        radii.append(radius)
    slot_count = int(dimensions.get("slot_count", 0.0))
    for index in range(1, slot_count + 1):
        if (slot_width := dimensions.get(f"slot_{index}_width")) is not None:
            radii.append(slot_width / 2.0)
    if (slot_width := dimensions.get("slot_width")) is not None:
        radii.append(slot_width / 2.0)
    return tuple(radii)


def _extract_solid_dimensions(text: str) -> Optional[dict[str, float]]:
    dimensions = _resolve_dimensions(
        text,
        (
            ("实体长", "块体长", "长度", "长", "length", "l"),
            ("实体宽", "块体宽", "宽度", "宽", "width", "b"),
            ("实体高", "块体高", "高度", "高", "height", "h"),
        ),
        _compact_dimensions(
            text, _SOLID_KEYWORDS, ("实体长", "实体宽", "实体高"), allow_prefix=True
        ),
    )
    return dict(zip(("length", "width", "height"), dimensions, strict=True)) if dimensions else None


def _extract_material(text: str) -> Optional[MaterialSpec]:
    elastic_modulus = _extract_elastic_modulus(text)
    poisson_ratio = _extract_poisson_ratio(text)
    try:
        material = None if _has_unsupported_material_phrase(text) else match_builtin_material(text)
    except AmbiguousMaterialError as exc:
        raise RequestInputError("ambiguous_request", str(exc)) from exc

    if elastic_modulus is None and poisson_ratio is None:
        return material
    if material is None and (elastic_modulus is None or poisson_ratio is None):
        return None

    resolved_elastic_modulus = elastic_modulus
    resolved_poisson_ratio = poisson_ratio
    resolved_density = 1.0e-12
    if material is not None:
        if resolved_elastic_modulus is None:
            resolved_elastic_modulus = material.E
        if resolved_poisson_ratio is None:
            resolved_poisson_ratio = material.nu
        resolved_density = material.rho
    assert resolved_elastic_modulus is not None
    assert resolved_poisson_ratio is not None
    return MaterialSpec(
        E=resolved_elastic_modulus,
        nu=resolved_poisson_ratio,
        rho=resolved_density,
    )


def _has_unsupported_material_phrase(text: str) -> bool:
    normalized = _normalized(text)
    return any(
        phrase in text
        for phrase in (
            "钢筋混凝土",
            "混凝土",
            "复合材料",
            "碳纤维",
        )
    ) or any(
        phrase in normalized
        for phrase in (
            "reinforced concrete",
            "concrete",
            "composite",
            "carbon fiber",
            "carbon fibre",
        )
    )


def _extract_elastic_modulus(text: str) -> Optional[float]:
    values = []
    for match in _MODULUS_LITERAL.finditer(text):
        unit = _unit_after(text[match.end() :], _MODULUS_UNITS, "弹性模量", optional=True) or "mpa"
        factor = 1000.0 if unit.lower() in {"gpa", "吉帕"} else 1.0
        values.append(_number(match.group(1)) * factor)
    return _consistent_value("弹性模量", values)


def _extract_poisson_ratio(text: str) -> Optional[float]:
    pattern = re.compile(
        rf"(?:泊松比|poisson'?s ratio|\bnu\b|ν){_ASSIGN}{_NUMBER_TOKEN}", re.IGNORECASE
    )
    values = []
    for match in pattern.finditer(text):
        _unit_after(text[match.end() :], r"(?!)", "泊松比", optional=True)
        values.append(_number(match.group(1)))
    return _consistent_value("泊松比", values)


def _ensure_text_scope(text: str, geometry: GeometryType) -> None:
    # 标准静力模板只表达指定的分析和支承；不能把明确不同的条件映射成模板条件。
    if re.search(
        r"非线性|弹塑性|大变形|屈曲|模态|动力学|瞬态|接触分析|热结构|"
        r"\b(?:non[- ]?linear|elastoplastic|buckling|modal|transient|"
        r"contact analysis|dynamic analysis)\b",
        text,
        re.IGNORECASE,
    ):
        raise RequestInputError("invalid_required_inputs", "分析类型超出线弹性静力模型范围。")

    if geometry is GeometryType.PLATE:
        if re.search(
            r"(?:单|一|两|二|三)(?:条)?边\s*(?:均|都)?简支|四边固支|"
            r"\b(?:one|two|three) edges? (?:are )?simply supported\b|"
            r"\b(?:fully clamped|clamped on all edges)\b",
            text,
            re.IGNORECASE,
        ):
            raise RequestInputError("invalid_required_inputs", "支承边界须为外边界四边简支。")
        return

    if re.search(
        r"(?:两端|双端|两端面|两侧端面|左右端)\s*(?:均|都|分别)?\s*(?:固支|固定|夹持)|"
        r"\b(?:both|two) ends (?:are )?(?:fixed|clamped|encastre)\b|"
        r"\b(?:fixed|clamped|encastre) at (?:both|two) ends\b",
        text,
        re.IGNORECASE,
    ):
        raise RequestInputError("invalid_required_inputs", "固定边界须位于单个端部。")


def _has_fixed_root(text: str) -> bool:
    normalized = _normalized(text)
    return any(keyword in text for keyword in ("固支", "固定", "夹持")) or any(
        keyword in normalized for keyword in ("fixed", "encastre", "cantilever")
    )


def _has_simple_support(text: str) -> bool:
    normalized = _normalized(text)
    return any(keyword in text for keyword in ("简支", "四边简支", "边界支承")) or any(
        keyword in normalized for keyword in ("simply supported", "simple support")
    )


def _extract_load_direction(text: str, geometry: GeometryType) -> tuple[float, float, float] | None:
    axis = {GeometryType.BEAM: "y", GeometryType.PLATE: "z", GeometryType.SOLID: "x"}[geometry]
    directions: set[tuple[str, int]] = set()
    for component in "xyz":
        for sign, chinese, english in ((1, "正", "positive"), (-1, "负", "negative")):
            if re.search(
                rf"{chinese}\s*{component}|{component}\s*{chinese}向|\b{english}\s+{component}\b",
                text,
                re.IGNORECASE,
            ):
                directions.add((component, sign))
    if geometry is GeometryType.SOLID:
        words = (r"受拉|拉伸|向右|\btension\b", r"受压|压缩|向左|\bcompression\b")
    else:
        words = (r"向上|\bupward\b", r"向下|\bdownward\b")
    for sign, pattern in zip((1, -1), words, strict=True):
        if re.search(pattern, text, re.IGNORECASE):
            directions.add((axis, sign))
    if len(directions) > 1:
        raise RequestInputError("ambiguous_request", "载荷方向存在冲突。")
    if not directions:
        # 单位压力按板上表面法向施加；梁与实体需要明确载荷方向。
        return (0.0, 0.0, -1.0) if geometry is GeometryType.PLATE else None
    component, sign = directions.pop()
    if component != axis:
        raise RequestInputError("invalid_required_inputs", f"载荷方向须沿全局 {axis.upper()} 轴。")
    return (
        float(sign) if axis == "x" else 0.0,
        float(sign) if axis == "y" else 0.0,
        float(sign) if axis == "z" else 0.0,
    )


def _extract_magnitude(text: str, allowed: tuple[LoadType, ...]) -> tuple[LoadType, float] | None:
    # E 的量纲与面压力相同；只排除弹性模量字段实际占用的数值。
    modulus_ends = {match.end() for match in _MODULUS_LITERAL.finditer(text)}
    quantities: dict[LoadType, list[float]] = {}
    for prefix in _LOAD_PREFIX.finditer(text):
        if prefix.end(1) in modulus_ends:
            continue
        unit = _LOAD_UNIT.match(text, prefix.start("unit"))
        value = abs(_number(prefix.group(1)))
        if unit is None:
            # 有空格的单字母前缀可能是后续单词，如 “1 new” 中的 n。
            if (
                prefix.group("space")
                and prefix.group("unit").lower() == "n"
                and re.match(r"[a-z]", text[prefix.end() :], re.IGNORECASE)
            ):
                continue
            raise RequestInputError("invalid_required_inputs", "载荷单位无效或不受支持。")
        if pressure := unit.group("pressure"):
            kind = LoadType.PRESSURE
            value = _pressure_to_mpa(value, pressure)
        else:
            value = _force_to_n(value, unit.group("force"))
            length = unit.group("length")
            kind = LoadType.LINE_LOAD if length else LoadType.FORCE
            if length:
                value /= _length_to_mm(1.0, length)
        quantities.setdefault(kind, []).append(value)
    if not quantities:
        return None
    if len(quantities) != 1:
        raise RequestInputError("ambiguous_request", "载荷存在多个类型；标准模型需要单一载荷。")
    kind, magnitudes = next(iter(quantities.items()))
    if kind not in allowed:
        raise RequestInputError("invalid_required_inputs", "载荷类型与标准模型的执行范围不符。")
    magnitude = _consistent_value("载荷", magnitudes)
    assert magnitude is not None
    return kind, magnitude


def _length_to_mm(value: float, unit: str) -> float:
    normalized = unit.lower()
    if normalized in {"mm", "毫米"}:
        return value
    if normalized in {"cm", "厘米"}:
        return value * 10.0
    if normalized in {"m", "米"}:
        return value * 1000.0
    msg = f"不支持的长度单位: {unit}"
    raise ValueError(msg)


def _force_to_n(value: float, unit: str) -> float:
    normalized = unit.lower()
    if normalized in {"n", "牛"}:
        return value
    if normalized in {"kn", "千牛"}:
        return value * 1000.0
    msg = f"不支持的力单位: {unit}"
    raise ValueError(msg)


def _pressure_to_mpa(value: float, unit: str) -> float:
    normalized = unit.lower().replace(" ", "").replace("²", "2").replace("^2", "2")
    if normalized in {"n/mm2", "n/mm^2", "n/mm²", "n/平方毫米", "mpa", "兆帕"}:
        return value
    if normalized in {"n/cm2", "n/平方厘米"}:
        return value * 0.01
    if normalized in {"n/m2", "n/平方米"}:
        return value * 1.0e-6
    if normalized in {"kn/m2", "kn/平方米"}:
        return value * 0.001
    if normalized in {"kpa", "千帕"}:
        return value * 0.001
    if normalized in {"pa", "帕"}:
        return value * 1.0e-6
    msg = f"不支持的压力单位: {unit}"
    raise ValueError(msg)
