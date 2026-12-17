"""Offline tests for the downstream temperature baseline.

Modeling functions are called directly. The task test mocks PostgresHook, so
nothing here opens a database connection or the network.
"""

import ast
import importlib.util
import math
import os
from decimal import Decimal
from unittest.mock import patch

import pytest

DAGS_FOLDER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "dags",
)
DAG_PATH = os.path.join(DAGS_FOLDER, "weather_ml_dag.py")

# temperature = 10 + 0.5 * humidity + 2 * wind_speed
EXACT_LINE = [
    (Decimal("10"), Decimal("0"), Decimal("0")),
    (Decimal("11"), Decimal("2"), Decimal("0")),
    (Decimal("16"), Decimal("0"), Decimal("3")),
    (Decimal("20"), Decimal("4"), Decimal("4")),
]


def _load_ml_module():
    """Load the DAG file under a name DagBag does not use."""
    spec = importlib.util.spec_from_file_location(
        "weather_ml_dag_under_test",
        DAG_PATH,
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ml():
    return _load_ml_module()


@pytest.fixture(scope="module")
def ml_dag(dagbag):
    assert not dagbag.import_errors, f"DAG import errors: {dagbag.import_errors}"
    return dagbag.dags["weather_downstream_ml"]


def _patch(fn, target, **kwargs):
    """Patch a name in the module global the task function closes over."""
    return patch(f"{fn.__globals__['__name__']}.{target}", **kwargs)


def test_fit_recovers_known_line(ml):
    """Four points on one line recover the intercept, slopes, and zero error."""
    result = ml.fit_temperature_baseline(EXACT_LINE)

    assert result["status"] == "trained"
    assert result["rows_seen"] == 4
    assert result["rows_used"] == 4
    assert result["rows_dropped"] == 0
    assert result["intercept"] == pytest.approx(10.0)
    assert result["coefficients"] == {
        "humidity": pytest.approx(0.5),
        "wind_speed": pytest.approx(2.0),
    }
    assert result["in_sample_mae"] == pytest.approx(0.0, abs=1e-9)
    assert result["in_sample_rmse"] == pytest.approx(0.0, abs=1e-9)
    assert "reason" not in result


def test_in_sample_errors_match_known_residuals(ml):
    """MAE and RMSE are the training-row residuals, not a holdout score."""
    samples = [
        (10.0, 0.0, 0.0),  # prediction 10, residual 0
        (12.0, 2.0, 0.0),  # prediction 11, residual -1
        (14.0, 0.0, 3.0),  # prediction 16, residual +2
    ]
    mae, rmse = ml.in_sample_errors(samples, (10.0, 0.5, 2.0))

    assert mae == pytest.approx(1.0)
    assert rmse == pytest.approx(math.sqrt(5 / 3))


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [(10, 0, 0)],
        [(10, 0, 0), (11, 2, 0)],
        [(10, 0, None), (11, None, 0), (None, 0, 3)],
    ],
)
def test_fit_skips_when_too_few_usable_rows(ml, rows):
    """Fewer than three complete rows skips instead of raising."""
    result = ml.fit_temperature_baseline(rows)

    assert result["status"] == "skipped"
    assert result["rows_used"] < 3
    assert "non-null" in result["reason"]
    assert "intercept" not in result
    assert "in_sample_mae" not in result


def test_fit_drops_rows_with_missing_values(ml):
    """Nulls, non-numeric values, and short rows are dropped; the line still fits."""
    rows = [
        *EXACT_LINE,
        (None, 1, 1),
        (5, None, 1),
        (5, 1, None),
        {"temperature": 5, "humidity": 1},
        {"temperature": 5, "humidity": "n/a", "wind_speed": 1},
        (float("nan"), 1, 1),
        (1, 1, float("inf")),
        (True, 1, 1),
        (5, "", 1),
        "not-a-row",
        (1, 2),
        {"city": "Seattle", "temperature": None, "humidity": 1, "wind_speed": 1},
    ]
    result = ml.fit_temperature_baseline(rows)

    assert result["status"] == "trained"
    assert result["rows_seen"] == 16
    assert result["rows_used"] == 4
    assert result["rows_dropped"] == 12
    assert result["intercept"] == pytest.approx(10.0)
    assert result["coefficients"]["humidity"] == pytest.approx(0.5)
    assert result["coefficients"]["wind_speed"] == pytest.approx(2.0)
    assert result["in_sample_mae"] == pytest.approx(0.0, abs=1e-9)


def test_fit_skips_singular_design(ml):
    """Collinear humidity and wind_speed skip instead of crashing."""
    rows = [(10, 1, 1), (12, 2, 2), (14, 3, 3), (16, 4, 4)]
    result = ml.fit_temperature_baseline(rows)

    assert result["status"] == "skipped"
    assert result["rows_used"] == 4
    assert "unique" in result["reason"]
    assert "in_sample_mae" not in result


def test_task_skips_empty_table(ml_dag):
    """An empty weather table is a logged skip, not a failed task."""
    train = ml_dag.get_task("train_temperature_baseline").python_callable

    with _patch(train, "PostgresHook") as postgres_hook:
        postgres_hook.return_value.get_records.return_value = []
        result = train()

    postgres_hook.assert_called_once_with(postgres_conn_id="postgres_weather_db")
    postgres_hook.return_value.get_records.assert_called_once_with(
        "SELECT temperature, humidity, wind_speed FROM weather"
    )
    assert result["status"] == "skipped"
    assert result["rows_used"] == 0


def test_task_returns_insample_fit(ml_dag):
    """The task passes the hook's rows through and returns the in-sample fit."""
    train = ml_dag.get_task("train_temperature_baseline").python_callable

    with _patch(train, "PostgresHook") as postgres_hook:
        postgres_hook.return_value.get_records.return_value = [
            (10, 0, 0),
            (11, 2, 0),
            (16, 0, 3),
        ]
        result = train()

    assert result["status"] == "trained"
    assert result["rows_used"] == 3
    assert result["intercept"] == pytest.approx(10.0)
    assert result["coefficients"]["humidity"] == pytest.approx(0.5)
    assert result["coefficients"]["wind_speed"] == pytest.approx(2.0)
    assert result["in_sample_mae"] == pytest.approx(0.0, abs=1e-9)
    assert result["in_sample_rmse"] == pytest.approx(0.0, abs=1e-9)


def _module_installed(module_name):
    """True when the module can be imported. A missing parent package is absence."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except ModuleNotFoundError:
        return False


def test_loaded_types_follow_installed_airflow(ml_dag):
    """Whichever import succeeds is the one the loaded task actually uses."""
    if _module_installed("airflow.sdk"):
        assert ml_dag.__class__.__module__.startswith("airflow.sdk")
    else:
        assert ml_dag.__class__.__module__.startswith("airflow.models")

    operator_module = "airflow.operators.python"
    if _module_installed("airflow.providers.standard.operators.python"):
        operator_module = "airflow.providers.standard.operators.python"

    task = ml_dag.get_task("train_temperature_baseline")
    assert task.__class__.__name__ == "PythonOperator"
    assert task.__class__.__module__ == operator_module


def test_downstream_dag_shape(ml_dag):
    """One manual task. It does not alter weather_data_pipeline."""
    assert set(ml_dag.task_ids) == {"train_temperature_baseline"}
    task = ml_dag.get_task("train_temperature_baseline")
    assert task.downstream_task_ids == set()
    assert task.upstream_task_ids == set()
    assert ml_dag.catchup is False
    # schedule=None. Airflow 2 reports summary "None"; Airflow 3's SDK timetable
    # has no summary, and both refuse to schedule on their own.
    assert type(ml_dag.timetable).__name__ == "NullTimetable"
    assert ml_dag.timetable.can_be_scheduled is False


def test_downstream_source_prefers_airflow3_imports():
    """The file names the Airflow 3 modules and still has an Airflow 2 fallback."""
    with open(DAG_PATH, encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source)

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                imported.add(f"{node.module}.{alias.name}")
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                assert keyword.arg not in {"schedule_interval", "provide_context"}

    assert "airflow.sdk.DAG" in imported
    assert "airflow.providers.standard.operators.python.PythonOperator" in imported
    assert "airflow.DAG" in imported
    assert "airflow.operators.python.PythonOperator" in imported
    assert "schedule_interval" not in source
    assert "provide_context" not in source
    assert "execution_date" not in source
