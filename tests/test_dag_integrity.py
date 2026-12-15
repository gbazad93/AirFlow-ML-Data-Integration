"""Integrity checks for the weather_data_pipeline DAG.

These tests never call the OpenWeather API or PostgreSQL. They only assert that
the DAG file parses, that the expected tasks exist and that the dependency order
matches the one documented in the README.
"""

import ast
import importlib.util
import os

DAGS_FOLDER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "dags",
)

EXPECTED_TASKS = {"load_locations", "fetch_weather_data", "insert_weather_data"}


def _module_installed(module_name):
    """True when the module can be imported. A missing parent package is absence."""
    try:
        return importlib.util.find_spec(module_name) is not None
    except ModuleNotFoundError:
        return False


def test_no_import_errors(dagbag):
    """A syntax or import error in any DAG file should fail the build."""
    assert not dagbag.import_errors, f"DAG import errors: {dagbag.import_errors}"


def test_pipeline_dag_is_loaded(dagbag):
    assert "weather_data_pipeline" in dagbag.dags


def test_expected_tasks_exist(dagbag):
    dag = dagbag.dags["weather_data_pipeline"]
    assert set(dag.task_ids) == EXPECTED_TASKS


def test_task_dependencies(dagbag):
    dag = dagbag.dags["weather_data_pipeline"]
    load = dag.get_task("load_locations")
    fetch = dag.get_task("fetch_weather_data")
    insert = dag.get_task("insert_weather_data")

    assert load.downstream_task_ids == {"fetch_weather_data"}
    assert fetch.downstream_task_ids == {"insert_weather_data"}
    assert insert.downstream_task_ids == set()


def test_locations_csv_is_present():
    """load_locations() reads dags/data/locations.csv at runtime."""
    csv_path = os.path.join(DAGS_FOLDER, "data", "locations.csv")
    assert os.path.isfile(csv_path)


def test_dag_source_prefers_airflow3_imports():
    """The file names the Airflow 3 modules, and still has an Airflow 2 fallback.

    Parsing the source does not start a scheduler or open a metadata database.
    """
    source_path = os.path.join(DAGS_FOLDER, "ML_Data_ETL_dag.py")
    with open(source_path, encoding="utf-8") as handle:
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
    assert "airflow.sdk.BaseHook" in imported
    assert "airflow.providers.standard.operators.python.PythonOperator" in imported
    # Airflow 2.10 does not provide airflow.sdk or the standard provider.
    assert "airflow.DAG" in imported
    assert "airflow.hooks.base.BaseHook" in imported
    assert "airflow.operators.python.PythonOperator" in imported
    assert "execution_date" not in source


def test_loaded_types_follow_installed_airflow(dagbag):
    """Whichever import succeeds is the one the loaded tasks actually use."""
    dag = dagbag.dags["weather_data_pipeline"]
    if _module_installed("airflow.sdk"):
        assert dag.__class__.__module__.startswith("airflow.sdk")
    else:
        assert dag.__class__.__module__.startswith("airflow.models")

    operator_module = "airflow.operators.python"
    if _module_installed("airflow.providers.standard.operators.python"):
        operator_module = "airflow.providers.standard.operators.python"

    for task_id in EXPECTED_TASKS:
        task = dag.get_task(task_id)
        assert task.__class__.__name__ == "PythonOperator"
        assert task.__class__.__module__ == operator_module


def _cron_expression(dag):
    """Cron string on either timetable. Airflow 2 exposes summary; Airflow 3 expression."""
    timetable = dag.timetable
    for attr in ("summary", "expression"):
        value = getattr(timetable, attr, None)
        if isinstance(value, str) and value:
            return value
    for attr in ("schedule_interval", "schedule"):
        value = getattr(dag, attr, None)
        if isinstance(value, str) and value:
            return value
    return None


def test_schedule_and_catchup(dagbag):
    """Daily 23:00 schedule, no backfill. schedule= replaced schedule_interval."""
    dag = dagbag.dags["weather_data_pipeline"]
    assert dag.catchup is False
    assert _cron_expression(dag) == "0 23 * * *"
