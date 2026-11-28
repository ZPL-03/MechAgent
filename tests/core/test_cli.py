"""CLI 行为测试。"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

from pytest import MonkeyPatch
from typer.testing import CliRunner

from mechagent import MechAgent
from mechagent.cli import app
from mechagent.config import MechAgentConfig
from mechagent.core.validation import BenchmarkResult
from mechagent.examples import showcase_example


def test_cli_main_module_import_has_no_side_effect() -> None:
    module = importlib.import_module("mechagent.cli.__main__")

    assert callable(module.main)


def test_cli_run_returns_nonzero_for_failed_request(tmp_path: Path) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        f"""
output:
  output_dir: {tmp_path.as_posix()}/runs
""".strip(),
        encoding="utf-8",
    )
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "run",
            "分析一个完全未知的任务",
            "--config",
            str(config_path),
        ],
    )

    assert result.exit_code == 1
    assert "错误诊断" in result.output
    assert "unsupported_request" in result.output
    assert "无法识别" in result.output


def test_cli_run_json_returns_structured_failed_summary(tmp_path: Path) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        f"""
output:
  output_dir: {tmp_path.as_posix()}/runs
""".strip(),
        encoding="utf-8",
    )
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "run",
            "分析一个完全未知的任务",
            "--config",
            str(config_path),
            "--json",
        ],
    )

    summary = json.loads(result.output)
    assert result.exit_code == 1
    assert summary["success"] is False
    assert summary["errors"][0]["code"] == "unsupported_request"
    assert summary["tasks"][0]["error"]["node"] == "planner"


def test_cli_run_json_returns_structured_empty_request_summary(tmp_path: Path) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        f"""
output:
  output_dir: {tmp_path.as_posix()}/runs
""".strip(),
        encoding="utf-8",
    )
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "run",
            "   ",
            "--config",
            str(config_path),
            "--json",
        ],
    )

    summary = json.loads(result.output)
    assert result.exit_code == 1
    assert summary["success"] is False
    assert summary["errors"][0]["code"] == "empty_request"
    assert summary["tasks"][0]["error"]["node"] == "planner"


def test_cli_run_llm_agents_enables_runtime_trace(monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, bool | None] = {}

    class FakeAgent:
        def run(
            self,
            request: str,
            use_llm_agents: bool | None = None,
        ) -> SimpleNamespace:
            captured["use_llm_agents"] = use_llm_agents
            captured["request_seen"] = bool(request.strip())
            return SimpleNamespace(summary={"success": True}, report="", report_path=None)

    monkeypatch.setattr("mechagent.cli.MechAgent.from_config", lambda _path: FakeAgent())
    runner = CliRunner()

    result = runner.invoke(app, ["run", "solve a beam", "--llm-agents", "--json"])

    assert result.exit_code == 0
    assert captured == {"use_llm_agents": True, "request_seen": True}


def test_cli_capabilities_json_lists_registered_examples() -> None:
    runner = CliRunner()

    result = runner.invoke(app, ["capabilities", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    structural = payload["capabilities"][0]
    assert structural["capability_id"] == "structural_static"
    assert structural["solver"] == "calculix"
    assert structural["mesher"] == "calculix-inp"
    assert "STATIC-PERFORATED-PLATE" in structural["model_case_ids"]
    assert any("偏心圆孔" in item for item in structural["examples"])


def test_cli_capabilities_table_can_show_examples() -> None:
    runner = CliRunner()

    result = runner.invoke(app, ["capabilities", "--examples"])

    assert result.exit_code == 0
    assert "MechAgent 已注册仿真能力" in result.output
    assert "structural_static" in result.output
    assert "STATIC-PERFORATED-PLATE" in result.output
    assert "孔中心x=180mm" in result.output


def test_cli_examples_json_supports_model_and_geometry_filters() -> None:
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "examples",
            "--json",
            "--geometry",
            "plate",
            "--model-case",
            "STATIC-PERFORATED-PLATE",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    examples = payload["examples"]
    assert len(examples) == 8
    assert {item["model_case_id"] for item in examples} == {"STATIC-PERFORATED-PLATE"}
    assert {item["geometry_type"] for item in examples} == {"plate"}
    assert any("孔中心x=180mm" in item["request"] for item in examples)
    assert any("孔1中心x=130mm" in item["request"] for item in examples)
    assert any("槽孔中心x=240mm" in item["request"] for item in examples)


def test_cli_examples_table_can_limit_rows() -> None:
    runner = CliRunner()

    result = runner.invoke(app, ["examples", "--limit", "2"])

    assert result.exit_code == 0
    assert "MechAgent 自然语言仿真示例" in result.output
    assert "SC-01" in result.output
    assert "SC-02" in result.output
    assert "SC-03" not in result.output
    assert "共 2 条示例" in result.output


def test_cli_demo_launches_showcase_example(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_run_studio(
        *,
        host: str,
        port: int,
        config: Path,
        open_browser: bool,
        request: str | None,
        use_llm_agents: bool,
        view: str,
        auto_run: bool,
    ) -> None:
        captured.update(
            {
                "host": host,
                "port": port,
                "config": config,
                "open_browser": open_browser,
                "request": request,
                "use_llm_agents": use_llm_agents,
                "view": view,
                "auto_run": auto_run,
            }
        )

    monkeypatch.setattr("mechagent.cli.run_studio", fake_run_studio)
    config_path = tmp_path / "mechagent.yaml"
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "demo",
            "--config",
            str(config_path),
            "--host",
            "0.0.0.0",
            "--port",
            "9876",
            "--example",
            "SC-25",
            "--no-open-browser",
            "--llm-agents",
            "--view",
            "result",
            "--no-auto-run",
        ],
    )

    example = showcase_example("SC-25")
    assert result.exit_code == 0
    assert "演示工况: SC-25 多孔安装薄板 · 均布压力" in result.output
    assert captured == {
        "host": "0.0.0.0",
        "port": 9876,
        "config": config_path,
        "open_browser": False,
        "request": example.request,
        "use_llm_agents": True,
        "view": "result",
        "auto_run": False,
    }


def test_cli_doctor_json_reports_runtime(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def fake_diagnostics(config: Path, *, check_llm: bool) -> dict[str, object]:
        captured["config"] = config
        captured["check_llm"] = check_llm
        return {
            "ok": True,
            "checks": [{"key": "python", "label": "Python 运行时", "ok": True, "required": True}],
            "summary": {
                "required_passed": 1,
                "required_total": 1,
                "optional_passed": 0,
                "optional_total": 0,
            },
        }

    monkeypatch.setattr("mechagent.cli.run_environment_diagnostics", fake_diagnostics)
    runner = CliRunner()

    result = runner.invoke(app, ["doctor", "--config", str(tmp_path / "mechagent.yaml"), "--json"])

    payload = json.loads(result.output)
    assert result.exit_code == 0
    assert payload["ok"] is True
    assert captured == {"config": tmp_path / "mechagent.yaml", "check_llm": False}


def test_cli_doctor_llm_flag_enables_remote_check(monkeypatch: MonkeyPatch) -> None:
    captured: dict[str, bool] = {}

    def fake_diagnostics(_config: Path, *, check_llm: bool) -> dict[str, object]:
        captured["check_llm"] = check_llm
        return {
            "ok": True,
            "checks": [{"key": "llm", "label": "LLM 配置", "ok": True, "required": True}],
            "summary": {
                "required_passed": 1,
                "required_total": 1,
                "optional_passed": 0,
                "optional_total": 0,
            },
        }

    monkeypatch.setattr("mechagent.cli.run_environment_diagnostics", fake_diagnostics)
    runner = CliRunner()

    result = runner.invoke(app, ["doctor", "--llm", "--json"])

    assert result.exit_code == 0
    assert captured == {"check_llm": True}


def test_cli_doctor_returns_nonzero_when_required_check_fails(
    monkeypatch: MonkeyPatch,
) -> None:
    def fake_diagnostics(_config: Path, *, check_llm: bool) -> dict[str, object]:
        assert check_llm is False
        return {
            "ok": False,
            "checks": [
                {
                    "key": "solver",
                    "label": "求解器",
                    "ok": False,
                    "required": True,
                    "details": {"reason": "求解器路径不存在。"},
                }
            ],
            "summary": {
                "required_passed": 0,
                "required_total": 1,
                "optional_passed": 0,
                "optional_total": 0,
            },
        }

    monkeypatch.setattr("mechagent.cli.run_environment_diagnostics", fake_diagnostics)
    runner = CliRunner()

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert "MechAgent 环境诊断" in result.output
    assert "求解器" in result.output
    assert "失败" in result.output


def test_cli_demo_rejects_unknown_example() -> None:
    runner = CliRunner()

    result = runner.invoke(app, ["demo", "--example", "SC-999", "--no-open-browser"])

    assert result.exit_code != 0
    assert "SC-999" in result.output
    assert "可用编号" in result.output


def test_cli_run_non_json_prints_engineering_summary(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    report_path = tmp_path / "report.md"
    output_dir = tmp_path / "run"

    class FakeAgent:
        def run(
            self,
            _request: str,
            use_llm_agents: bool | None = None,
        ) -> SimpleNamespace:
            assert use_llm_agents is None
            return SimpleNamespace(
                summary={
                    "success": True,
                    "tasks": [
                        {
                            "task_id": "TASK_1",
                            "case_id": "STATIC-BEAM",
                            "solver_result": {
                                "success": True,
                                "model_case_id": "STATIC-BEAM",
                                "quantity": "tip_deflection",
                                "unit": "mm",
                                "predicted": 5.58805,
                                "relative_error": 0.00137856,
                                "verification_status": "passed",
                                "solver": "calculix",
                            },
                        }
                    ],
                },
                report="# 报告",
                report_path=report_path,
                output_dir=output_dir,
            )

    monkeypatch.setattr("mechagent.cli.MechAgent.from_config", lambda _path: FakeAgent())
    runner = CliRunner()

    result = runner.invoke(app, ["run", "solve a beam"])

    assert result.exit_code == 0
    assert "任务摘要" in result.output
    assert "TASK_1" in result.output
    assert "STATIC-BEAM" in result.output
    assert "5.58805 mm" in result.output
    assert "0.1379%" in result.output
    assert "报告已写入" in result.output
    assert "输出目录" in result.output


def test_cli_structured_case_reads_public_example_and_rejects_unknown_solver(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    example = Path(__file__).resolve().parents[2] / "docs/assets/axial-solid-multistep.json"
    result = runner.invoke(app, ["case", "inspect", str(example)])
    assert result.exit_code == 0, result.output
    inspected = json.loads(result.output)
    assert inspected["mesh"] == {
        "element_type": "C3D8R",
        "node_count": 1025,
        "element_count": 640,
        "quality": {"min_edge_ratio": 1.0, "threshold": 0.3},
    }
    assert [step["load_scale"] for step in inspected["steps"]] == [1, 0.5, 0, 0.75]

    submission = json.loads(example.read_text(encoding="utf-8"))
    candidate = tmp_path / "case.json"
    candidate.write_text(json.dumps(submission["case"]), encoding="utf-8")
    bare = runner.invoke(app, ["case", "inspect", str(candidate)])
    assert bare.exit_code == 0 and json.loads(bare.output) == inspected
    config = tmp_path / "config.yaml"
    config.write_text("output: {static_node_frame_limit: 4099}", encoding="utf-8")
    args = ["case", "inspect", str(example), "--config", str(config)]
    assert runner.invoke(app, args).exit_code == 2
    config.write_text("output: {static_node_frame_limit: 4100}", encoding="utf-8")
    at_limit = runner.invoke(app, args)
    assert at_limit.exit_code == 0, at_limit.output
    assert json.loads(at_limit.output)["output_budget"] == {
        "estimated_frames": 4,
        "node_frame_limit": 4100,
        "estimated_node_frames": 4100,
    }
    candidate.write_text(json.dumps({**submission, "solver": "unknown"}), encoding="utf-8")
    blocked = runner.invoke(app, ["case", "run", str(candidate), "--json"])
    assert blocked.exit_code == 2
    assert json.loads(blocked.output)["errors"][0]["field"] == "solver"


def test_cli_inspect_json_returns_preflight(monkeypatch: MonkeyPatch) -> None:
    class FakeInspection:
        ready = True

        def model_dump(self, *, mode: str) -> dict[str, object]:
            assert mode == "json"
            return {
                "success": True,
                "ready": True,
                "tasks": [
                    {
                        "task_id": "TASK_1",
                        "capability_id": "structural_static",
                        "geometry_type": "beam",
                        "complete": True,
                        "missing_fields": [],
                    }
                ],
                "errors": [],
            }

    class FakeAgent:
        def inspect(
            self,
            request: str,
            use_llm_agents: bool | None = None,
        ) -> FakeInspection:
            assert request == "solve a beam"
            assert use_llm_agents is True
            return FakeInspection()

    monkeypatch.setattr("mechagent.cli.MechAgent.from_config", lambda _path: FakeAgent())
    runner = CliRunner()

    result = runner.invoke(app, ["inspect", "solve a beam", "--llm-agents", "--json"])

    payload = json.loads(result.output)
    assert result.exit_code == 0
    assert payload["ready"] is True
    assert payload["tasks"][0]["geometry_type"] == "beam"


def test_cli_inspect_exits_nonzero_when_request_is_not_ready(
    monkeypatch: MonkeyPatch,
) -> None:
    # 数值齐全的请求仍可能包含错误单位，CLI 状态应与 SDK 的就绪结论一致。
    monkeypatch.setattr(
        "mechagent.cli.MechAgent.from_config", lambda _path: MechAgent(MechAgentConfig())
    )
    runner = CliRunner()
    result = runner.invoke(
        app,
        ["inspect", "梁长1000mm²、截面20mmx40mm、材料钢，一端固支，端部向下1000N"],
    )

    assert result.exit_code == 1
    assert "请求预检" in result.output
    assert "待修正" in result.output
    assert "输入诊断" in result.output
    assert "梁长的单位无效" in result.output


def test_cli_config_show_masks_api_key(tmp_path: Path) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        """
llm:
  api_key: secret-token
output:
  output_dir: runs
""".strip(),
        encoding="utf-8",
    )
    runner = CliRunner()

    result = runner.invoke(app, ["config", "show", "--config", str(config_path)])

    public_config = json.loads(result.output)
    assert result.exit_code == 0
    assert public_config["llm"]["api_key"] == "***"
    assert "secret-token" not in result.output


def test_cli_benchmark_uses_configured_solver_path(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        """
solver:
  calculix:
    path: custom-ccx
    num_cpus: 7
    timeout: 123
""".strip(),
        encoding="utf-8",
    )
    captured: dict[str, int | str] = {}

    def fake_run_core_benchmarks(
        solver_path: str,
        num_cpus: int,
        timeout: int,
    ) -> list[BenchmarkResult]:
        captured["solver_path"] = solver_path
        captured["num_cpus"] = num_cpus
        captured["timeout"] = timeout
        return [
            BenchmarkResult(
                case_id="TC-XX",
                description="unit",
                predicted=1.0,
                reference=1.0,
                relative_error=0.0,
                tolerance=0.01,
                quantity="u",
                unit="mm",
                solver="unit",
            )
        ]

    monkeypatch.setattr("mechagent.cli.run_core_benchmarks", fake_run_core_benchmarks)
    runner = CliRunner()

    result = runner.invoke(app, ["benchmark", "--config", str(config_path), "--json"])

    assert result.exit_code == 0
    assert captured["solver_path"] == "custom-ccx"
    assert captured["num_cpus"] == 7
    assert captured["timeout"] == 123


def test_cli_knowledge_build_standardizes_raw_documents(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    (raw_dir / "beam.txt").write_text("悬臂梁 挠度 解析解", encoding="utf-8")
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        f"""
knowledge:
  raw_dir: {raw_dir.as_posix()}
  external_dir: {(tmp_path / "external").as_posix()}
  index_path: {(tmp_path / "index.jsonl").as_posix()}
""".strip(),
        encoding="utf-8",
    )
    runner = CliRunner()

    result = runner.invoke(app, ["knowledge", "build", "--config", str(config_path)])

    assert result.exit_code == 0
    assert "1 个文档" in result.output
    assert (tmp_path / "external" / "beam.md").exists()
    assert (tmp_path / "index.jsonl").exists()


def test_cli_knowledge_query_reports_missing_index(tmp_path: Path) -> None:
    config_path = tmp_path / "mechagent.yaml"
    config_path.write_text(
        f"""
knowledge:
  raw_dir: {(tmp_path / "raw").as_posix()}
  external_dir: {(tmp_path / "external").as_posix()}
  index_path: {(tmp_path / "missing.jsonl").as_posix()}
""".strip(),
        encoding="utf-8",
    )
    runner = CliRunner()

    result = runner.invoke(
        app,
        ["knowledge", "query", "悬臂梁", "--config", str(config_path)],
    )

    assert result.exit_code == 1
    assert "知识库索引不存在" in result.output
    assert "Traceback" not in result.output
