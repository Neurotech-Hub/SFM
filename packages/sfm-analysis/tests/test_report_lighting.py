"""The lighting chart is drawn from Lux rows and omitted when a run has none."""

from report_fixtures import row, write_session

from sfm_analysis.report.loader import load_rows
from sfm_analysis.report.metrics import compute_run_metrics
from sfm_analysis.report.schema import SectionContext
from sfm_analysis.report.sections.generic import lighting_section
from sfm_analysis.report.session import split_runs


def _ctx(tmp_path, rows):
    path = write_session(tmp_path, rows, session="LIGHT")
    loaded, _, _ = load_rows(path)
    runs = split_runs(loaded, [], path)
    metrics = [compute_run_metrics(r) for r in runs]
    return SectionContext(runs=runs, metrics=metrics, combined=False, align="relative")


def test_two_lux_samples_draw_a_lighting_chart(tmp_path) -> None:
    t0 = 1_700_000_000_000
    rows = [
        row(ts_ms=t0, session="LIGHT", frame_type="SENSOR", event_name="Lux",
            source="SYS", direction="LOCAL", fields={"lux": 120.5, "raw": 261, "gain": "1/8", "it_ms": 100}),
        row(ts_ms=t0 + 60_000, session="LIGHT", frame_type="SENSOR", event_name="Lux",
            source="SYS", direction="LOCAL", fields={"lux": 340, "raw": 738, "gain": "1/8", "it_ms": 100}),
    ]
    result = lighting_section(_ctx(tmp_path, rows))
    assert result is not None
    assert result.empty is False
    assert result.title == "Lighting"
    assert "lux" in result.html
    assert result.uses_time_axis is True


def test_a_run_without_lux_rows_omits_the_section(tmp_path) -> None:
    t0 = 1_700_000_000_000
    rows = [
        row(ts_ms=t0, session="LIGHT", event_name="Loaded", node_id=1),
        row(ts_ms=t0, session="LIGHT", frame_type="SENSOR", event_name="Lux",
            source="SYS", direction="LOCAL", fields={"lux": "not a number"}),
    ]
    result = lighting_section(_ctx(tmp_path, rows))
    assert result is not None
    assert result.empty is True
    assert result.html == ""
