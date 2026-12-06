"""内置适配器测试。"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest
from pytest import MonkeyPatch

import mechagent.core.adapters.calculix_mesh as calculix_mesh
from mechagent.core.adapters import (
    AbaqusAdapter,
    AbaqusExecutionPolicy,
    CalculiXAdapter,
    CalculiXInpMesher,
)
from mechagent.core.adapters.calculix import (
    _element_volumes,
    _parse_element_blocks,
    _parse_frd_data_line,
)
from mechagent.core.adapters.calculix_forces import read_cload_steps
from mechagent.core.adapters.static_inp import case_cload_steps, iter_inp_cards
from mechagent.core.exceptions import SolverError
from mechagent.core.executor import (
    AbstractJobExecutor,
    ExecutorConfig,
    JobResult,
    JobSpec,
    JobStatus,
)
from mechagent.core.license_queue import FileLicenseQueue, LicenseQueueError
from mechagent.core.mesher import MeshConfig
from mechagent.core.models import (
    AnalysisSpec,
    AnalysisType,
    BCSpec,
    BCType,
    ElementType,
    GeometrySpec,
    GeometryType,
    LoadSpec,
    LoadStepSpec,
    LoadType,
    MaterialType,
    MeshSizeFieldSpec,
    ResultFieldSpec,
    SimulationCase,
)
from mechagent.core.solver import SolverConfig, SolverResult
from mechagent.core.validation import tc01_model_params, tc02_model_params, tc03_model_params
from mechagent.orchestrator.static_parser import parse_static_model_params


def test_calculix_adapter_reports_missing_executable(tmp_path: Path) -> None:
    adapter = CalculiXAdapter(SolverConfig(solver_path="missing-ccx", work_dir=tmp_path))
    input_file = adapter.generate_input(tc01_model_params())

    result = adapter.solve(input_file)

    assert result.success is False
    assert result.error_message is not None
    assert "未找到 CalculiX" in result.error_message


def test_calculix_adapter_converts_timeout_to_solver_result(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    input_file = tmp_path / "timeout_case.inp"
    input_file.write_text("*HEADING\n", encoding="utf-8")
    adapter = CalculiXAdapter(
        SolverConfig(solver_path=sys.executable, work_dir=tmp_path, timeout=1)
    )

    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="ccx", timeout=1)

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = adapter.solve(input_file)

    assert result.success is False
    assert result.error_message is not None
    assert "超时" in result.error_message


def test_calculix_adapter_sets_openmp_thread_count(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    input_file = tmp_path / "thread_case.inp"
    input_file.write_text("*HEADING\n", encoding="utf-8")
    adapter = CalculiXAdapter(
        SolverConfig(solver_path=sys.executable, work_dir=tmp_path, num_cpus=7)
    )
    captured: dict[str, str] = {}

    def fake_run(*_args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        assert isinstance(env, dict)
        captured["OMP_NUM_THREADS"] = str(env["OMP_NUM_THREADS"])
        return subprocess.CompletedProcess(args=["ccx"], returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = adapter.solve(input_file)

    assert result.success is True
    assert captured["OMP_NUM_THREADS"] == "7"


def test_calculix_adapter_runs_through_injected_executor(tmp_path: Path) -> None:
    input_file = tmp_path / "exec_case.inp"
    input_file.write_text("*HEADING\n", encoding="utf-8")

    class _RecordingExecutor(AbstractJobExecutor):
        def __init__(self, config: ExecutorConfig) -> None:
            super().__init__(config)
            self.received: JobSpec | None = None

        def submit(self, spec: JobSpec) -> str:
            self.received = spec
            return "job"

        def status(self, job_id: str) -> JobStatus:
            _ = job_id
            return JobStatus.SUCCEEDED

        def result(self, job_id: str) -> JobResult:
            return JobResult(
                job_id=job_id, status=JobStatus.SUCCEEDED, return_code=0, wall_time=0.0
            )

        def cancel(self, job_id: str) -> None:
            _ = job_id

    executor = _RecordingExecutor(ExecutorConfig(work_dir=tmp_path))
    adapter = CalculiXAdapter(
        SolverConfig(solver_path=sys.executable, work_dir=tmp_path, num_cpus=3),
        executor=executor,
    )

    result = adapter.solve(input_file)

    assert result.success is True
    assert executor.received is not None
    assert executor.received.command[-1] == "exec_case"
    assert executor.received.env["OMP_NUM_THREADS"] == "3"
    assert executor.received.work_dir == input_file.parent


def test_calculix_result_aliases_use_input_node_coordinates(tmp_path: Path) -> None:
    input_file = tmp_path / "result_alias.inp"
    input_file.write_text(
        "\n".join(
            [
                "*NODE",
                "1, 0, 0, 0",
                "2, 100, 0, 0",
                "3, 50, 50, 0",
                "4, 20, 20, 0",
                "*ELEMENT, TYPE=B31, ELSET=EALL",
                "1, 1, 2",
            ]
        ),
        encoding="utf-8",
    )
    frd_file = tmp_path / "result_alias.frd"
    frd_file.write_text(
        "\n".join(
            [
                " -4  DISP        4    1",
                _frd_disp_line(1, 0.0, 0.0, 0.0),
                _frd_disp_line(2, 0.25, -2.0, 0.2),
                _frd_disp_line(3, 0.1, -1.0, -0.5),
                _frd_disp_line(4, 0.4, -10.0, -9.0),
                " -3",
            ]
        ),
        encoding="utf-8",
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    extracted = adapter.extract_results(
        SolverResult(success=True, wall_time=0.0, output_files=[input_file, frd_file])
    )

    assert extracted["max_abs_u2_mm"] == pytest.approx(10.0)
    assert extracted["max_abs_u3_mm"] == pytest.approx(9.0)
    assert extracted["tip_deflection_mm"] == pytest.approx(2.0)
    assert extracted["center_deflection_mm"] == pytest.approx(0.5)
    assert extracted["axial_displacement_mm"] == pytest.approx(0.25)
    assert extracted["fields"]["displacement"]["values"]["2"] == [0.25, -2.0, 0.2]
    assert extracted["nodes"]["2"] == [100.0, 0.0, 0.0]


def test_calculix_extracts_external_force_and_energy_fields(tmp_path: Path) -> None:
    input_file = tmp_path / "fields.inp"
    input_file.write_text("*NODE\n1, 0, 0, 0\n*ELEMENT, TYPE=B31\n1, 1, 1\n", encoding="utf-8")
    frd_file = tmp_path / "fields.frd"
    frd_file.write_text(
        "\n".join(
            [
                " -4  FORC        4    1",
                _frd_disp_line(1, 0.0, 0.0, 12.5),
                " -3",
                " -4  ENER        1    1",
                _frd_disp_line(1, 2.5, 0.0, 0.0),
                " -3",
                " -4  TOSTRAIN    6    1",
                _frd_disp_line(1, 1.0, 2.0, 3.0),
                " -3",
                " -4  VOLUME      1    1",
                _frd_disp_line(1, 4.0, 0.0, 0.0),
                " -3",
            ]
        ),
        encoding="utf-8",
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    extracted = adapter.extract_results(
        SolverResult(success=True, wall_time=0.0, output_files=[input_file, frd_file])
    )

    external = extracted["fields"]["external_force"]
    assert external["values"]["1"] == [0.0, 0.0, 12.5]
    assert external["source"] == "FORC"
    assert "reaction_force" not in extracted["fields"]
    assert "energy" not in extracted["fields"]
    assert extracted["fields"]["strain_energy_density"] == {
        "location": "node",
        "unit": "N/mm^2",
        "values": {"1": 2.5},
    }
    assert extracted["fields"]["strain"]["values"]["1"] == [1.0, 2.0, 3.0]
    assert extracted["fields"]["volume"]["values"]["1"] == 4.0


def test_calculix_unload_clears_loads_only_with_explicit_replacement(tmp_path: Path) -> None:
    input_file = tmp_path / "solid.inp"
    load = "*STEP\n*STATIC\n1., 1.\n*CLOAD, OP=NEW\n2, 1, 4000.\n*END STEP\n"
    unload = "*STEP\n*STATIC\n1., 1.\n*CLOAD, OP=NEW\n*END STEP\n"
    input_file.write_text(load + unload + load, encoding="utf-8")

    assert read_cload_steps(input_file) == [{2: (4000.0, 0.0, 0.0)}, {}, {2: (4000.0, 0.0, 0.0)}]

    input_file.write_text(load + unload.replace("*CLOAD, OP=NEW\n", ""), encoding="utf-8")
    with pytest.raises(ValueError, match="OP=NEW"):
        read_cload_steps(input_file)


@pytest.mark.parametrize("fault", [None, "topology", "force_coverage", "intermediate"])
def test_calculix_separates_supported_shell_forces_from_native_forc(
    tmp_path: Path, fault: str | None
) -> None:
    input_file = tmp_path / "shell.inp"
    input_file.write_text(
        "*HEADING\nMechAgent static plate\n"
        "*NODE\n1, 0, 0, 0\n2, 27.123456, 0, 0\n3, 0, 8, 0\n"
        "*ELEMENT, TYPE=S3, ELSET=EALL\n1, 1, 2, 3\n"
        "*NSET, NSET=EDGE\n1, 2\n*BOUNDARY\nEDGE, 3, 3, 0.\n"
        "*STEP\n*STATIC\n1., 1.\n*CLOAD, OP=NEW\n1, 3, -2.\n2, 3, -2.\n3, 3, -6.\n"
        "*NODE FILE\nU, RF\n*END STEP\n",
        encoding="utf-8",
    )
    expansion = input_file.with_suffix(".12d")
    expansion.write_text(
        ' ELEMENT 1 with label "S3      " and with nodes:\n'
        f" {'2' if fault == 'topology' else '1'} 2 3\n"
        '  is expanded into a "C3D6  L " element with topology:\n  4 7 10 6 9 12\n',
        encoding="utf-8",
    )
    # 节点 2 的 FRD 坐标经过舍入；节点 3 只有外力，不参与支撑合力。
    coordinates = ((4, 0, 0), (6, 0, 0), (7, 27.1235, 0), (9, 27.1235, 0), (10, 0, 8), (12, 0, 8))
    time = 0.5 if fault == "intermediate" else 1.0
    frd_file = input_file.with_suffix(".frd")
    frd_file.write_text(
        "\n".join(
            [
                "    2C",
                *(
                    _frd_disp_line(label, x, y, -1.0 if index % 2 == 0 else 1.0)
                    for index, (label, x, y) in enumerate(coordinates)
                ),
                " -3",
                "    1PSTEP 1 1 1",
                f"  100CL  101{time:12.9f}",
                " -4  FORC        4    1",
                *(
                    _frd_disp_line(label, 0.0, 0.0, value)
                    for label, value in zip(
                        (4, 6, 7, 9, 10, 12), (1.5, 1.5, 1.5, 1.5, -3, -3), strict=True
                    )
                    if fault != "force_coverage" or label != 9
                ),
                " -3",
            ]
        ),
        encoding="utf-8",
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    extracted = adapter.extract_results(
        SolverResult(success=True, wall_time=0.0, output_files=[input_file, frd_file, expansion])
    )

    fields = extracted["fields"]
    assert fields["external_force"]["values"]["10"] == [0.0, 0.0, -3.0]
    if fault is not None:
        assert "reaction_force" not in fields
        assert fields["external_force"]["reaction_unavailable"]
    else:
        assert fields["reaction_force"]["values"]["7"] == [0.0, 0.0, 2.5]
        assert fields["reaction_force"]["values"]["10"] == [0.0, 0.0, 0.0]
        assert fields["reaction_force"]["balance_basis"] == {
            "applied_resultant": [0.0, 0.0, -10.0],
            "reaction_resultant": [0.0, 0.0, 10.0],
            "reference_force_n": 10.0,
        }


def test_calculix_reconstructs_hex_element_volume_when_frd_has_no_evol(tmp_path: Path) -> None:
    input_file = tmp_path / "solid.inp"
    input_file.write_text(
        "\n".join(
            [
                "*NODE",
                "1, 0, 0, 0",
                "2, 1, 0, 0",
                "3, 1, 1, 0",
                "4, 0, 1, 0",
                "5, 0, 0, 1",
                "6, 1, 0, 1",
                "7, 1, 1, 1",
                "8, 0, 1, 1",
                "*ELEMENT, TYPE=C3D8, ELSET=EALL",
                "1, 1, 2, 3, 4, 5, 6, 7, 8",
            ]
        ),
        encoding="utf-8",
    )
    frd_file = tmp_path / "solid.frd"
    frd_file.write_text("", encoding="utf-8")
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    extracted = adapter.extract_results(
        SolverResult(success=True, wall_time=0.0, output_files=[input_file, frd_file])
    )

    assert extracted["fields"]["volume"]["location"] == "element"
    assert extracted["fields"]["volume"]["values"] == {"1": pytest.approx(1.0)}


def test_abaqus_adapter_reports_unavailable_launcher(tmp_path: Path) -> None:
    adapter = AbaqusAdapter(SolverConfig(solver_path="missing-abaqus", work_dir=tmp_path))
    input_file = adapter.generate_input(tc03_model_params())

    result = adapter.solve(input_file)

    assert result.success is False
    assert result.error_message is not None
    assert "未找到 Abaqus" in result.error_message


def test_abaqus_execution_policy_rejects_invalid_queue_size() -> None:
    with pytest.raises(ValueError, match="max_concurrent"):
        AbaqusExecutionPolicy(max_concurrent=0)


def test_abaqus_adapter_reads_license_policy_from_solver_config(tmp_path: Path) -> None:
    adapter = AbaqusAdapter(
        SolverConfig(
            work_dir=tmp_path,
            max_concurrent=2,
            license_probe=("{launcher}", "--version"),
        )
    )

    assert adapter.policy.max_concurrent == 2
    assert adapter.policy.license_probe == ("{launcher}", "--version")


def test_abaqus_license_probe_failure_is_reported_without_solver_start(
    tmp_path: Path,
) -> None:
    class ProbeExecutor:
        def __init__(self) -> None:
            self.calls: list[JobSpec] = []

        def run(self, spec: JobSpec) -> JobResult:
            self.calls.append(spec)
            return JobResult(
                job_id="probe",
                status=JobStatus.FAILED,
                wall_time=0.0,
                stderr="license denied",
                error_message="license denied",
            )

    input_file = tmp_path / "case.inp"
    input_file.write_text("*HEADING\n", encoding="utf-8")
    executor = ProbeExecutor()
    adapter = AbaqusAdapter(
        SolverConfig(solver_path=sys.executable, work_dir=tmp_path),
        executor=executor,  # type: ignore[arg-type]
        policy=AbaqusExecutionPolicy(license_probe=("{launcher}", "--version")),
    )

    result = adapter.solve(input_file)

    assert result.success is False
    assert result.error_message == "Abaqus 许可证探针失败: license denied"
    assert len(executor.calls) == 1
    assert executor.calls[0].labels["operation"] == "license_probe"


def test_abaqus_queue_timeout_reports_license_slot_exhaustion(tmp_path: Path) -> None:
    policy = AbaqusExecutionPolicy(max_concurrent=1)
    config = SolverConfig(solver_path=sys.executable, work_dir=tmp_path, timeout=1)
    holder = AbaqusAdapter(config, policy=policy)
    waiting = AbaqusAdapter(config, policy=policy)
    entered = threading.Event()
    release = threading.Event()

    def occupy_slot() -> None:
        with holder._execution_slot(sys.executable):
            entered.set()
            release.wait(timeout=5)

    thread = threading.Thread(target=occupy_slot)
    thread.start()
    assert entered.wait(timeout=2)
    try:
        input_file = tmp_path / "queued.inp"
        input_file.write_text("*HEADING\n", encoding="utf-8")
        result = waiting.solve(input_file)
    finally:
        release.set()
        thread.join(timeout=5)

    assert result.success is False
    assert result.error_message == "Abaqus 本地执行队列已满，等待许可证槽位超时。"
    assert not thread.is_alive()


def test_shared_license_queue_enforces_capacity_across_processes(tmp_path: Path) -> None:
    queue_path = tmp_path / "abaqus-license.sqlite3"
    ready_path = tmp_path / "holder.ready"
    release_path = tmp_path / "holder.release"
    holder_script = """
import sys
import time
from pathlib import Path
from mechagent.core.license_queue import FileLicenseQueue

queue = FileLicenseQueue(
    Path(sys.argv[1]), sys.argv[4], 1, lease_seconds=5, poll_interval_seconds=0.01
)
with queue.acquire(3):
    Path(sys.argv[2]).write_text("ready", encoding="utf-8")
    while not Path(sys.argv[3]).exists():
        time.sleep(0.01)
"""
    env = os.environ.copy()
    source_roots = [
        str(Path(__file__).resolve().parents[2] / "packages/mechagent-core/src"),
        str(Path(__file__).resolve().parents[2] / "packages/mechagent/src"),
    ]
    env["PYTHONPATH"] = os.pathsep.join(source_roots + [env.get("PYTHONPATH", "")])
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            holder_script,
            str(queue_path),
            str(ready_path),
            str(release_path),
            "abaqus-test",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 3
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready_path.exists(), "许可证队列持有进程未在限定时间内取得槽位。"
        queue = FileLicenseQueue(
            queue_path,
            "abaqus-test",
            1,
            lease_seconds=5,
            poll_interval_seconds=0.01,
        )
        with pytest.raises(LicenseQueueError, match="共享槽位超时"), queue.acquire(0.15):
            pass
    finally:
        release_path.write_text("release", encoding="utf-8")
        stdout, stderr = holder.communicate(timeout=5)
        assert holder.returncode == 0, stderr or stdout


def test_shared_license_queue_rejects_capacity_drift(tmp_path: Path) -> None:
    queue_path = tmp_path / "abaqus-license.sqlite3"
    first = FileLicenseQueue(queue_path, "abaqus-test", 1)
    assert first.path == queue_path.resolve()
    with pytest.raises(LicenseQueueError, match="容量已登记"):
        FileLicenseQueue(queue_path, "abaqus-test", 2)


def test_abaqus_input_requests_full_field_and_energy_output(tmp_path: Path) -> None:
    adapter = AbaqusAdapter(SolverConfig(work_dir=tmp_path))

    input_file = adapter.generate_input(tc01_model_params())
    content = input_file.read_text(encoding="utf-8")

    assert "S, E, EVOL, SENER" in content
    assert "*OUTPUT, HISTORY, FREQUENCY=1" in content
    assert "ALLIE, ALLSE, ALLWK, ALLPD" in content


def test_abaqus_extracts_complete_field_labels_and_history(tmp_path: Path) -> None:
    field_file = tmp_path / "case.fields.json"
    field_file.write_text(
        json.dumps(
            {
                "solver": "Abaqus/Standard",
                "nodes": {"1": [0.0, 0.0, 0.0]},
                "steps": [
                    {
                        "name": "step-1",
                        "frame": 1,
                        "history": {"ALLIE": [[0.0, 0.0], [1.0, 2.5]]},
                        "fields": {
                            "U": {"location": "node", "values": {"1": [1.0, 2.0, 0.0]}},
                            "S": {
                                "location": "integration_point",
                                "values": {"1@ip1": [3.0, 0.0, 0.0]},
                            },
                            "E": {
                                "location": "integration_point",
                                "values": {"1@ip1": [0.01, 0.0, 0.0]},
                            },
                            "EVOL": {
                                "location": "element",
                                "unit": "mm^3",
                                "values": {"1": 8000.0},
                            },
                            "SENER": {
                                "location": "integration_point",
                                "unit": "N/mm^2",
                                "values": {"1@ip1": 0.5},
                            },
                            "ENER": {
                                "location": "global",
                                "unit": "N*mm",
                                "values": {"ALLIE": 2.5},
                            },
                        },
                        "frames": [
                            {
                                "frame_index": 0,
                                "fields": {
                                    "U": {
                                        "location": "node",
                                        "values": {"1": [0.0, 0.0, 0.0]},
                                    },
                                    "ENER": {
                                        "location": "global",
                                        "unit": "N*mm",
                                        "values": {"ALLIE": 0.0},
                                    },
                                },
                            },
                            {
                                "frame_index": 1,
                                "fields": {
                                    "U": {"location": "node", "values": {"1": [1.0, 2.0, 0.0]}},
                                    "ENER": {
                                        "location": "global",
                                        "unit": "N*mm",
                                        "values": {"ALLIE": 2.5},
                                    },
                                },
                            },
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    adapter = AbaqusAdapter(SolverConfig(work_dir=tmp_path))

    extracted = adapter.extract_results(
        SolverResult(
            success=True,
            wall_time=0.0,
            output_files=[field_file],
            summary={"field_json": str(field_file)},
        )
    )

    assert extracted["nodes"] == {"1": [0.0, 0.0, 0.0]}
    assert set(extracted["fields"]) == {
        "displacement",
        "stress",
        "strain",
        "volume",
        "strain_energy_density",
        "energy",
    }
    assert len(extracted["fields"]["stress"]["values"]) == 1
    assert extracted["fields"]["stress"]["values"]["1@ip1"] == [3.0, 0.0, 0.0]
    assert extracted["fields"]["energy"]["values"] == {"ALLIE": 2.5}
    assert len(extracted["field_history"]) == 2


def test_calculix_frd_data_line_parser_accepts_common_numeric_formats() -> None:
    assert _parse_frd_data_line("         7 1.00000E+00-2.50000E-03 3.0E+01") == (
        7,
        [7.0, 1.0, -0.0025, 30.0],
    )
    assert _parse_frd_data_line("  8+1E+00-2.0e-03+.5E+00") == (
        8,
        [8.0, 1.0, -0.002, 0.5],
    )
    assert _parse_frd_data_line("       6951.46199E-001-3.66143E+0009.06021E-005") == (
        695,
        [695.0, 0.146199, -3.66143, 9.06021e-5],
    )
    assert _parse_frd_data_line("        12 0.0 -4 5.") == (12, [12.0, 0.0, -4.0, 5.0])
    assert _parse_frd_data_line(" no node") is None


def test_calculix_frd_history_keeps_missing_frames_and_final_field_gaps(tmp_path: Path) -> None:
    frd = tmp_path / "case.frd"
    frd.write_text(
        "\n".join(
            [
                "    1PSTEP 1 1 1",
                " -4  DISP        4    1",
                _frd_disp_line(1, 1.0, 0.0, 0.0),
                " -3",
                "    1PSTEP 2 3 1",
                " -4  DISP        4    1",
                _frd_disp_line(1, 3.0, 0.0, 0.0),
                " -3",
                "    1PSTEP 3 3 1",
                " -4  STRESS      6    1",
                " -1         1 2.00000E+01 0.00000E+00 0.00000E+00"
                " 0.00000E+00 0.00000E+00 0.00000E+00",
                " -3",
                "    1PSTEP 4 1 2",
                " -4  DISP        4    1",
                _frd_disp_line(1, 4.0, 0.0, 0.0),
                " -3",
            ]
        ),
        encoding="utf-8",
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))
    result = adapter.extract_results(SolverResult(success=True, wall_time=0.0, output_files=[frd]))
    history = result["field_history"]
    assert [(item["step_index"], item["frame_index"]) for item in history] == [
        (1, 1),
        (1, 3),
        (2, 1),
    ]
    assert "stress" not in history[0]
    assert history[1]["stress"]["values"] == {"1": [20.0, 0.0, 0.0, 0.0, 0.0, 0.0]}
    assert [frame["frame_index"] for frame in result["steps"][0]["frames"]] == [1, 3]
    assert "stress" not in result["fields"]


def test_calculix_dat_total_energy_matches_explicit_increment(tmp_path: Path) -> None:
    frd = tmp_path / "case.frd"
    frd.write_text(
        "\n".join(
            line
            for increment in (1, 2)
            for line in (
                f"    1PSTEP {increment} {increment} 1",
                " -4  ENER        1    1",
                " -1         1 2.50000E+00",
                " -3",
            )
        ),
        encoding="utf-8",
    )
    dat = tmp_path / "case.dat"
    dat.write_text(
        "       S T E P       1\n       INCREMENT     2\n"
        " total internal energy for set EALL and time  0.1000000E+01\n\n  5.000000E+02\n",
        encoding="utf-8",
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))
    result = adapter.extract_results(
        SolverResult(success=True, wall_time=0.0, output_files=[frd, dat])
    )
    assert "energy" not in result["field_history"][0]
    assert result["field_history"][1]["energy"] == {
        "location": "global",
        "unit": "N*mm",
        "source": "DAT ELSE EALL TOTALS=ONLY",
        "values": {"internal_energy": 500.0},
    }
    assert result["fields"]["energy"] == result["field_history"][1]["energy"]


@pytest.mark.parametrize(
    ("adapter_type", "increments", "reason"),
    [(CalculiXAdapter, 2, "单个求解增量"), (AbaqusAdapter, 101, "最多支持 100")],
)
def test_linear_static_adapter_rejects_unsupported_increment_count(
    tmp_path: Path,
    adapter_type: type[AbaqusAdapter] | type[CalculiXAdapter],
    increments: int,
    reason: str,
) -> None:
    case = SimulationCase.from_model_params(tc01_model_params(), provenance_confidence=1.0)
    case.load_steps = [LoadStepSpec(increments=increments)]
    with pytest.raises(SolverError, match=reason):
        adapter_type(SolverConfig(work_dir=tmp_path)).run_case(case)
    assert not list(tmp_path.glob("*.inp"))


def test_calculix_reconstructs_beam_element_volume_from_section(tmp_path: Path) -> None:
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))
    input_file = adapter.generate_input(tc01_model_params())
    nodes = {
        1: (0.0, 0.0, 0.0),
        2: (10.0, 0.0, 0.0),
    }
    input_file.write_text(
        "\n".join(
            [
                "*NODE",
                "1, 0., 0., 0.",
                "2, 10., 0., 0.",
                "*ELEMENT, TYPE=B31, ELSET=EALL",
                "1, 1, 2",
                "*BEAM SECTION, ELSET=EALL, MATERIAL=MAT, SECTION=RECT",
                "2., 3.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    lines = input_file.read_text(encoding="utf-8").splitlines()
    volumes = _element_volumes(lines, nodes, _parse_element_blocks(lines))

    assert volumes == {1: pytest.approx(60.0)}


def test_calculix_reconstructs_quadratic_shell_volume_from_corner_nodes(tmp_path: Path) -> None:
    input_file = tmp_path / "shell.inp"
    input_file.write_text(
        "\n".join(
            [
                "*NODE",
                "1, 0., 0., 0.",
                "2, 2., 0., 0.",
                "3, 2., 3., 0.",
                "4, 0., 3., 0.",
                "5, 1., 0., 0.",
                "6, 2., 1.5, 0.",
                "7, 1., 3., 0.",
                "8, 0., 1.5, 0.",
                "*ELEMENT, TYPE=S8, ELSET=EALL",
                "1, 1, 2, 3, 4, 5, 6, 7, 8",
                "*SHELL SECTION, ELSET=EALL, MATERIAL=MAT",
                "0.5",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    lines = input_file.read_text(encoding="utf-8").splitlines()
    volumes = _element_volumes(
        lines,
        {
            1: (0.0, 0.0, 0.0),
            2: (2.0, 0.0, 0.0),
            3: (2.0, 3.0, 0.0),
            4: (0.0, 3.0, 0.0),
            5: (1.0, 0.0, 0.0),
            6: (2.0, 1.5, 0.0),
            7: (1.0, 3.0, 0.0),
            8: (0.0, 1.5, 0.0),
        },
        _parse_element_blocks(lines),
    )

    assert volumes == {1: pytest.approx(3.0)}


def test_calculix_run_case_preserves_all_requested_fields_and_steps(tmp_path: Path) -> None:
    params = tc01_model_params()
    fields = [
        ResultFieldSpec(
            name="displacement",
            quantity="U",
            location="node",
            invariant="magnitude",
            unit="mm",
        ),
        ResultFieldSpec(
            name="stress_sxx", quantity="S", location="node", component="sxx", unit="MPa"
        ),
        ResultFieldSpec(name="strain", quantity="E", location="node"),
        ResultFieldSpec(name="volume", quantity="EVOL", location="element", unit="mm^3"),
        ResultFieldSpec(name="energy", quantity="ENER", location="global", unit="N*mm"),
    ]
    case = SimulationCase.from_model_params(
        params, raw_request="CalculiX multi-step field contract", provenance_confidence=1.0
    ).model_copy(
        update={
            "result_fields": fields,
            "load_steps": [
                LoadStepSpec(
                    step_id="step-1",
                    sequence=1,
                    analysis=params.analysis.type,
                    result_fields=[field.name for field in fields],
                ),
                LoadStepSpec(
                    step_id="step-2",
                    sequence=2,
                    analysis=params.analysis.type,
                    load_scale=0.5,
                    result_fields=[field.name for field in fields],
                ),
            ],
        }
    )

    if not Path(r"D:/Calculix/CalculiX-2.23.0-win-x64/bin/ccx_MT.exe").is_file():
        pytest.skip("本机未配置 CalculiX。")
    result = CalculiXAdapter(
        SolverConfig(
            solver_path=r"D:/Calculix/CalculiX-2.23.0-win-x64/bin/ccx_MT.exe",
            work_dir=tmp_path,
            timeout=120,
        )
    ).run_case(case)

    assert result["success"] is True
    assert result["step_count"] == 2
    assert len(result["step_results"]) == 2
    assert set(result["requested_fields"]) == {
        "displacement",
        "stress_sxx",
        "strain",
        "volume",
        "energy",
    }
    assert result["fields"]["volume"]["values"]
    first_energy, second_energy = (
        frame["energy"]["values"]["internal_energy"] for frame in result["field_history"]
    )
    assert second_energy == pytest.approx(first_energy * 0.25, rel=1.0e-4)
    assert all(
        set(step["fields"])
        == {
            "displacement",
            "stress_sxx",
            "strain",
            "volume",
            "energy",
        }
        for step in result["step_results"]
    )


def test_calculix_inp_mesher_generates_beam_inp_without_external_process(
    tmp_path: Path,
) -> None:
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=100.0))

    result = mesher.generate(tc01_model_params())

    assert result.success is True
    assert result.mesh_file is not None
    assert result.mesh_file.exists()
    assert result.metadata["format"] == "calculix_mesh_inp"
    assert result.metadata["source"] == "structured_line"
    assert result.metadata["seed_size_mm"] == 100.0


def test_calculix_inp_mesher_sanitizes_case_id_for_mesh_file(tmp_path: Path) -> None:
    params = tc01_model_params().model_copy(update={"case_id": "../unsafe case"})
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=100.0))

    result = mesher.generate(params)

    assert result.success is True
    assert result.mesh_file is not None
    assert result.mesh_file.parent == tmp_path
    assert result.mesh_file.name == "unsafe_case_mesh.inp"


def test_calculix_inp_mesher_generates_plate_calculix_mesh(tmp_path: Path) -> None:
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=20.0))

    result = mesher.generate(tc02_model_params())

    assert result.success is True
    assert result.mesh_file is not None
    assert result.mesh_file.suffix == ".inp"
    assert result.metadata["seed_size_mm"] == 20.0
    text = result.mesh_file.read_text(encoding="utf-8")
    assert "*NODE" in text
    assert "*ELEMENT, TYPE=S4, ELSET=EALL" in text


def test_static_parser_extracts_perforated_plate_params() -> None:
    params = parse_static_model_params(
        "求解长400mm、宽240mm、厚6mm、中心圆孔孔径60mm、材料钢的开孔薄板，四边简支，承受0.004MPa向下均布压力的静力响应"
    )

    assert params.geometry.type is GeometryType.PLATE
    assert params.case_id == "STATIC-PERFORATED-PLATE"
    assert params.load_case == "perforated_plate_pressure"
    assert params.geometry.dimensions["hole_radius"] == pytest.approx(30.0)
    assert params.geometry.dimensions["hole_center_x"] == pytest.approx(200.0)
    assert params.geometry.dimensions["hole_center_y"] == pytest.approx(120.0)
    assert params.mesh.seed_size == pytest.approx(6.0)


def test_static_parser_extracts_eccentric_perforated_plate_params() -> None:
    params = parse_static_model_params(
        "求解长420mm、宽260mm、厚6mm、孔中心x=180mm、孔中心y=105mm、孔径50mm、材料钢的偏心圆孔薄板，四边简支，承受0.003MPa向下均布压力的静力响应"
    )

    assert params.geometry.type is GeometryType.PLATE
    assert params.case_id == "STATIC-PERFORATED-PLATE"
    assert params.load_case == "perforated_plate_pressure"
    assert params.geometry.dimensions["hole_radius"] == pytest.approx(25.0)
    assert params.geometry.dimensions["hole_center_x"] == pytest.approx(180.0)
    assert params.geometry.dimensions["hole_center_y"] == pytest.approx(105.0)
    assert params.mesh.seed_size == pytest.approx(6.5)


def test_calculix_inp_mesher_generates_perforated_plate_mesh(tmp_path: Path) -> None:
    params = parse_static_model_params(
        "求解长400mm、宽240mm、厚6mm、中心圆孔孔径60mm、材料钢的开孔薄板，四边简支，承受0.004MPa向下均布压力的静力响应"
    )
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=params.mesh.seed_size))

    result = mesher.generate(params)

    assert result.success is True
    assert result.mesh_file is not None
    assert result.metadata["source"] == "gmsh_perforated_plate"
    assert result.metadata["element_type"] == "S3/S4"
    assert result.metadata["hole_radius_mm"] == pytest.approx(30.0)
    assert result.metadata["node_count"] > 0
    assert result.metadata["element_count"] > 0
    text = result.mesh_file.read_text(encoding="utf-8")
    assert "*NODE" in text
    assert "*ELEMENT, TYPE=S4, ELSET=EALL" in text


def test_calculix_inp_mesher_generates_eccentric_perforated_plate_mesh(
    tmp_path: Path,
) -> None:
    params = parse_static_model_params(
        "求解长420mm、宽260mm、厚6mm、孔中心x=180mm、孔中心y=105mm、孔径50mm、材料钢的偏心圆孔薄板，四边简支，承受0.003MPa向下均布压力的静力响应"
    )
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=params.mesh.seed_size))

    result = mesher.generate(params)

    assert result.success is True
    assert result.mesh_file is not None
    assert result.metadata["source"] == "gmsh_perforated_plate"
    assert result.metadata["element_type"] == "S3/S4"
    assert result.metadata["hole_radius_mm"] == pytest.approx(25.0)
    assert result.metadata["hole_center_x_mm"] == pytest.approx(180.0)
    assert result.metadata["hole_center_y_mm"] == pytest.approx(105.0)
    assert result.metadata["node_count"] > 0
    assert result.metadata["element_count"] > 0


def test_static_parser_extracts_slotted_plate_params() -> None:
    params = parse_static_model_params(
        "求解长480mm、宽280mm、厚6mm、材料钢的长圆槽孔薄板，"
        "槽孔中心x=240mm、槽孔中心y=140mm、槽长160mm、槽宽40mm，"
        "四边简支，承受0.003MPa向下均布压力的静力响应"
    )

    assert params.geometry.type is GeometryType.PLATE
    assert params.case_id == "STATIC-PERFORATED-PLATE"
    assert params.load_case == "perforated_plate_pressure"
    assert params.geometry.dimensions["slot_count"] == pytest.approx(1.0)
    assert params.geometry.dimensions["slot_length"] == pytest.approx(160.0)
    assert params.geometry.dimensions["slot_width"] == pytest.approx(40.0)
    assert params.geometry.dimensions["slot_center_x"] == pytest.approx(240.0)
    assert params.geometry.dimensions["slot_center_y"] == pytest.approx(140.0)
    assert params.mesh.seed_size == pytest.approx(20.0 / 3.0)


def test_static_parser_extracts_natural_slotted_plate_size_phrase() -> None:
    params = parse_static_model_params(
        "求解长420mm、宽260mm、厚6mm、中心长圆槽孔长160mm、宽40mm、"
        "槽孔中心x=210mm、槽孔中心y=130mm、材料钢的薄板，四边简支，"
        "承受0.003MPa向下均布压力的静力响应"
    )

    assert params.case_id == "STATIC-PERFORATED-PLATE"
    assert params.geometry.dimensions["slot_length"] == pytest.approx(160.0)
    assert params.geometry.dimensions["slot_width"] == pytest.approx(40.0)
    assert params.geometry.dimensions["slot_center_x"] == pytest.approx(210.0)
    assert params.geometry.dimensions["slot_center_y"] == pytest.approx(130.0)


def test_static_parser_reports_missing_slotted_plate_dimensions() -> None:
    with pytest.raises(ValueError, match="槽孔长度和宽度"):
        parse_static_model_params(
            "求解长480mm、宽280mm、厚6mm、材料钢的长圆槽孔薄板，"
            "槽孔中心x=240mm、槽孔中心y=140mm，四边简支，"
            "承受0.003MPa向下均布压力的静力响应"
        )


def test_calculix_inp_mesher_generates_slotted_plate_mesh(tmp_path: Path) -> None:
    params = parse_static_model_params(
        "求解长480mm、宽280mm、厚6mm、材料钢的长圆槽孔薄板，"
        "槽孔中心x=240mm、槽孔中心y=140mm、槽长160mm、槽宽40mm，"
        "四边简支，承受0.003MPa向下均布压力的静力响应"
    )
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=params.mesh.seed_size))

    result = mesher.generate(params)

    assert result.success is True
    assert result.mesh_file is not None
    assert result.metadata["source"] == "gmsh_perforated_plate"
    assert result.metadata["opening_count"] == 1
    assert result.metadata["slot_count"] == 1
    assert result.metadata["slot_length_mm"] == pytest.approx(160.0)
    assert result.metadata["slot_width_mm"] == pytest.approx(40.0)
    assert result.metadata["slot_center_x_mm"] == pytest.approx(240.0)
    assert result.metadata["slot_center_y_mm"] == pytest.approx(140.0)
    assert result.metadata["node_count"] > 0
    assert result.metadata["element_count"] > 0
    assert "*ELEMENT, TYPE=S4, ELSET=EALL" in result.mesh_file.read_text(encoding="utf-8")


def test_static_parser_extracts_multi_hole_plate_params() -> None:
    params = parse_static_model_params(
        "求解长520mm、宽320mm、厚8mm、材料钢的多孔薄板，孔1中心x=130mm、中心y=110mm、孔径44mm，孔2中心x=260mm、中心y=210mm、孔径54mm，孔3中心x=410mm、中心y=120mm、孔径40mm，四边简支，承受0.0025MPa向下均布压力的静力响应"
    )

    assert params.geometry.type is GeometryType.PLATE
    assert params.case_id == "STATIC-PERFORATED-PLATE"
    assert params.load_case == "perforated_plate_pressure"
    assert params.geometry.dimensions["hole_count"] == pytest.approx(3.0)
    assert params.geometry.dimensions["hole_1_radius"] == pytest.approx(22.0)
    assert params.geometry.dimensions["hole_2_radius"] == pytest.approx(27.0)
    assert params.geometry.dimensions["hole_3_radius"] == pytest.approx(20.0)
    assert params.geometry.dimensions["hole_radius"] == pytest.approx(22.0)
    assert params.geometry.dimensions["hole_center_x"] == pytest.approx(130.0)
    assert params.geometry.dimensions["hole_center_y"] == pytest.approx(110.0)
    assert params.mesh.seed_size == pytest.approx(20.0 / 3.0)


def test_static_parser_rejects_incomplete_indexed_plate_hole() -> None:
    with pytest.raises(ValueError, match="圆孔直径或半径"):
        parse_static_model_params(
            "求解长520mm、宽320mm、厚8mm、材料钢的多孔薄板，孔1中心x=130mm、中心y=110mm、孔径44mm，孔2中心x=260mm、中心y=210mm，四边简支，承受0.0025MPa向下均布压力的静力响应"
        )


def test_calculix_inp_mesher_generates_multi_hole_plate_mesh(tmp_path: Path) -> None:
    params = parse_static_model_params(
        "求解长520mm、宽320mm、厚8mm、材料钢的多孔薄板，孔1中心x=130mm、中心y=110mm、孔径44mm，孔2中心x=260mm、中心y=210mm、孔径54mm，孔3中心x=410mm、中心y=120mm、孔径40mm，四边简支，承受0.0025MPa向下均布压力的静力响应"
    )
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=params.mesh.seed_size))

    result = mesher.generate(params)

    assert result.success is True
    assert result.mesh_file is not None
    assert result.metadata["source"] == "gmsh_perforated_plate"
    assert result.metadata["hole_count"] == 3
    assert result.metadata["hole_1_radius_mm"] == pytest.approx(22.0)
    assert result.metadata["hole_2_center_x_mm"] == pytest.approx(260.0)
    assert result.metadata["hole_3_center_y_mm"] == pytest.approx(120.0)
    assert result.metadata["element_count"] > 0
    assert "*ELEMENT, TYPE=S4, ELSET=EALL" in result.mesh_file.read_text(encoding="utf-8")


def test_calculix_plate_mesher_disables_gmsh_signal_handlers(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    gmsh_module = cast(Any, vars(calculix_mesh)["gmsh"])
    captured: dict[str, object] = {}
    next_id = {"value": 0}

    def fake_initialize(*_args: object, **kwargs: object) -> None:
        captured.update(kwargs)

    def fake_id(*_args: object, **_kwargs: object) -> int:
        next_id["value"] += 1
        return next_id["value"]

    monkeypatch.setattr(gmsh_module, "initialize", fake_initialize)
    monkeypatch.setattr(gmsh_module, "finalize", lambda: captured.setdefault("finalized", True))
    monkeypatch.setattr(gmsh_module.option, "setNumber", lambda *_args: None)
    monkeypatch.setattr(gmsh_module.model, "add", lambda *_args: None)
    monkeypatch.setattr(gmsh_module.model.geo, "addPoint", fake_id)
    monkeypatch.setattr(gmsh_module.model.geo, "addLine", fake_id)
    monkeypatch.setattr(gmsh_module.model.geo, "addCurveLoop", fake_id)
    monkeypatch.setattr(gmsh_module.model.geo, "addPlaneSurface", fake_id)
    monkeypatch.setattr(gmsh_module.model.geo.mesh, "setTransfiniteCurve", lambda *_args: None)
    monkeypatch.setattr(gmsh_module.model.geo.mesh, "setTransfiniteSurface", lambda *_args: None)
    monkeypatch.setattr(gmsh_module.model.geo.mesh, "setRecombine", lambda *_args: None)
    monkeypatch.setattr(gmsh_module.model.geo, "synchronize", lambda: None)
    monkeypatch.setattr(gmsh_module.model.mesh, "generate", lambda *_args: None)
    monkeypatch.setattr(
        gmsh_module.model.mesh,
        "getNodes",
        lambda: (
            [1, 2, 3, 4],
            [0.0, 0.0, 0.0, 300.0, 0.0, 0.0, 300.0, 200.0, 0.0, 0.0, 200.0, 0.0],
            [],
        ),
    )
    monkeypatch.setattr(
        gmsh_module.model.mesh,
        "getElements",
        lambda _dim: ([3], [[1]], [[1, 2, 3, 4]]),
    )
    monkeypatch.setattr(
        gmsh_module.model.mesh,
        "getElementQualities",
        lambda _tags, _name: [0.95],
    )
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=20.0))

    result = mesher.generate(tc02_model_params())

    assert result.success is True
    assert captured["interruptible"] is False
    assert captured["finalized"] is True


def test_calculix_inp_mesher_generates_solid_calculix_mesh(tmp_path: Path) -> None:
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=10.0))

    result = mesher.generate(tc03_model_params())
    missing_height = tc03_model_params().model_copy(
        update={
            "geometry": GeometrySpec(
                type=GeometryType.SOLID,
                dimensions={"length": 200.0, "width": 20.0},
            )
        }
    )
    failed = mesher.generate(missing_height)

    assert result.success is True
    assert result.mesh_file is not None
    assert result.mesh_file.suffix == ".inp"
    assert result.metadata["seed_size_mm"] == 10.0
    assert result.quality["min_edge_ratio"] == pytest.approx(1.0)
    assert result.quality["mean_edge_ratio"] == pytest.approx(1.0)
    assert result.quality["max_aspect_ratio"] == pytest.approx(1.0)
    assert result.metadata["quality_metric"] == "min_edge_ratio"
    text = result.mesh_file.read_text(encoding="utf-8")
    assert "*NODE" in text
    assert "*ELEMENT, TYPE=C3D8R, ELSET=EALL" in text
    assert failed.success is False
    assert failed.error_message is not None
    assert "缺少几何尺寸字段: height" in failed.error_message


@pytest.mark.parametrize("adapter_type", [CalculiXAdapter, AbaqusAdapter])
def test_solid_solver_compiles_the_declared_hexahedral_formulation(
    tmp_path: Path, adapter_type: type[CalculiXAdapter] | type[AbaqusAdapter]
) -> None:
    params = tc03_model_params()
    params.mesh.element_type = ElementType.C3D8
    solver = adapter_type(SolverConfig(work_dir=tmp_path))
    generated = solver.generate_input(params).read_text(encoding="utf-8").splitlines()
    assert {kind for kind, _ in _parse_element_blocks(generated)} == {"C3D8"}

    meshed = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=10.0)).generate(params)
    assert meshed.success and meshed.mesh_file is not None
    assert meshed.metadata["element_type"] == "C3D8"
    params.mesh_file = meshed.mesh_file
    native = solver.generate_input(params).read_text(encoding="utf-8").splitlines()
    assert _parse_element_blocks(generated) == _parse_element_blocks(native)

    params.mesh.element_type = ElementType.C3D8R
    with pytest.raises(SolverError, match="单元类型与案例声明 C3D8R 不一致"):
        solver.generate_input(params)


def test_calculix_inp_mesher_rejects_unimplemented_local_size_fields(tmp_path: Path) -> None:
    params = tc01_model_params().model_copy(
        update={
            "mesh": tc01_model_params().mesh.model_copy(
                update={
                    "local_size_fields": [MeshSizeFieldSpec(region="root", size=2.0, distance=8.0)]
                }
            )
        }
    )

    result = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=10.0)).generate(params)

    assert result.success is False
    assert "不支持 CAD 局部尺寸场" in (result.error_message or "")


def test_calculix_beam_input_distributes_line_load(tmp_path: Path) -> None:
    params = parse_static_model_params(
        "长1000mm、截面20mmx40mm、材料钢的悬臂梁，一端固支，向下1kN/m均布线载荷静力分析"
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    input_file = adapter.generate_input(params)
    text = input_file.read_text(encoding="utf-8")

    assert "MechAgent static beam" in text
    assert _sum_cload_values(text, dof=2) == pytest.approx(-1000.0)


def test_calculix_adapter_sanitizes_case_id_for_input_file(tmp_path: Path) -> None:
    params = tc01_model_params().model_copy(update={"case_id": "../unsafe case"})
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    input_file = adapter.generate_input(params)

    assert input_file.parent == tmp_path
    assert input_file.name == "unsafe_case.inp"


def test_calculix_rejects_oblique_beam_load_for_bending_path(tmp_path: Path) -> None:
    params = tc01_model_params().model_copy(
        update={
            "loads": [
                LoadSpec(
                    type=LoadType.FORCE,
                    magnitude=1000.0,
                    region="tip",
                    direction=(0.0, -1.0, 0.05),
                )
            ]
        }
    )
    missing_dimensions = tc01_model_params().model_copy(
        update={
            "geometry": GeometrySpec(
                type=GeometryType.BEAM,
                dimensions={"length": 1000.0},
            )
        }
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    with pytest.raises(SolverError, match="缺少几何尺寸字段: width, height"):
        adapter.generate_input(missing_dimensions)
    with pytest.raises(SolverError, match="纯全局 Y 向横向载荷"):
        adapter.generate_input(params)


def test_calculix_rejects_unsupported_beam_boundary(tmp_path: Path) -> None:
    params = tc01_model_params().model_copy(
        update={
            "bcs": [
                BCSpec(
                    type=BCType.PINNED,
                    region="root",
                    dofs=["ux", "uy", "uz"],
                    values=[0.0, 0.0, 0.0],
                )
            ]
        }
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    with pytest.raises(SolverError, match="root 固支边界"):
        adapter.generate_input(params)


def test_calculix_rejects_non_isotropic_material_path(tmp_path: Path) -> None:
    base = tc01_model_params()
    params = base.model_copy(
        update={"material": base.material.model_copy(update={"type": MaterialType.ORTHOTROPIC})}
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    with pytest.raises(SolverError, match="各向同性线弹性材料"):
        adapter.generate_input(params)


def test_calculix_rejects_nonlinear_geometry_flag(tmp_path: Path) -> None:
    params = tc01_model_params().model_copy(
        update={"analysis": AnalysisSpec(type=AnalysisType.STATIC, nlgeom=True)}
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    with pytest.raises(SolverError, match="线性静力分析"):
        adapter.generate_input(params)


def test_calculix_plate_pressure_direction_controls_cload_sign(tmp_path: Path) -> None:
    pressure = LoadSpec(
        type=LoadType.PRESSURE,
        magnitude=0.01,
        region="top_surface",
        direction=(0.0, 0.0, 1.0),
    )
    params = tc02_model_params().model_copy(update={"loads": [pressure]})
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    input_file = adapter.generate_input(params)
    text = input_file.read_text(encoding="utf-8")

    assert _sum_cload_values(text, dof=3) == pytest.approx(600.0)


def test_calculix_perforated_plate_input_distributes_pressure_over_net_area(
    tmp_path: Path,
) -> None:
    params = parse_static_model_params(
        "求解长400mm、宽240mm、厚6mm、中心圆孔孔径60mm、材料钢的开孔薄板，四边简支，承受0.004MPa向下均布压力的静力响应"
    )
    mesher = CalculiXInpMesher(MeshConfig(work_dir=tmp_path, seed_size=params.mesh.seed_size))
    mesh_result = mesher.generate(params)
    assert mesh_result.mesh_file is not None
    assert mesh_result.quality["min_sicn"] > 0.3
    assert mesh_result.quality["mean_sicn"] >= mesh_result.quality["min_sicn"]
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    input_file = adapter.generate_input(
        params.model_copy(update={"mesh_file": mesh_result.mesh_file})
    )
    text = input_file.read_text(encoding="utf-8")

    net_area = 400.0 * 240.0 - math.pi * 30.0**2
    assert _sum_cload_values(text, dof=3) == pytest.approx(-0.004 * net_area, rel=0.02)
    assert abs(_sum_cload_values(text, dof=3)) < 0.004 * 400.0 * 240.0
    assert "EDGE, 3, 3, 0." in text
    assert "MechAgent static plate" in text


def test_calculix_solid_input_distributes_end_face_pressure(tmp_path: Path) -> None:
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    input_file = adapter.generate_input(tc03_model_params())
    text = input_file.read_text(encoding="utf-8")

    assert "MechAgent static solid" in text
    assert "*SOLID SECTION, ELSET=EALL, MATERIAL=MAT" in text
    assert _sum_cload_values(text, dof=1) == pytest.approx(4000.0)


def test_calculix_rejects_oblique_solid_end_face_load(tmp_path: Path) -> None:
    params = tc03_model_params().model_copy(
        update={
            "loads": [
                LoadSpec(
                    type=LoadType.FORCE,
                    magnitude=1000.0,
                    region="end_face",
                    direction=(1.0, 0.05, 0.0),
                )
            ]
        }
    )
    adapter = CalculiXAdapter(SolverConfig(work_dir=tmp_path))

    with pytest.raises(SolverError, match="纯全局 X 向端面轴向载荷"):
        adapter.generate_input(params)


def _sum_cload_values(text: str, dof: int) -> float:
    active = False
    total = 0.0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.upper().startswith("*CLOAD"):
            active = True
            continue
        if active and line.startswith("*"):
            break
        if not active or not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) == 3 and int(parts[1]) == dof:
            total += float(parts[2])
    return total


def _frd_disp_line(node_id: int, u1: float, u2: float, u3: float) -> str:
    return f" -1{node_id:10d}{u1:12.5E}{u2:12.5E}{u3:12.5E}"


@pytest.mark.parametrize(
    "defect", [None, "name", "increment", "duration", "operation", "duplicate"]
)
def test_abaqus_case_loads_match_the_fixed_increment_deck(defect: str | None) -> None:
    deck = """*STEP, NAME=hold, INC=4, AMPLITUDE=RAMP
*STATIC, DIRECT
0.25, 1.
*CLOAD, OP=NEW
3, 2, -17.
*END STEP
*STEP, NAME=unload, INC=1, AMPLITUDE=RAMP
*STATIC, DIRECT
1., 1.
*CLOAD, OP=NEW
*END STEP"""
    steps = [LoadStepSpec(step_id="hold", increments=4), LoadStepSpec(step_id="unload", sequence=2)]
    if defect:
        old, new = {
            "name": ("NAME=hold", "NAME=other"),
            "increment": ("0.25, 1.", "0.5, 1."),
            "duration": ("0.25, 1.", "0.25, 2."),
            "operation": ("OP=NEW", "OP=MOD"),
            "duplicate": ("3, 2, -17.", "3, 2, -17.\n3, 2, 4."),
        }[defect]
        with pytest.raises(ValueError):
            case_cload_steps(
                list(iter_inp_cards(deck.replace(old, new).splitlines())), steps, "abaqus"
            )
    else:
        assert case_cload_steps(list(iter_inp_cards(deck.splitlines())), steps, "abaqus") == [
            {3: (0.0, -17.0, 0.0)},
            {},
        ]
