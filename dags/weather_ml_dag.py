"""Downstream baseline on rows stored by ``weather_data_pipeline``.

Reads temperature, humidity, and wind_speed from the weather table and fits
an ordinary least squares line. Reported MAE and RMSE are in-sample (the
same rows used to fit). This is not a production forecast.
"""

import logging
import math
from datetime import datetime, timedelta

# Same Airflow 3 import path as ML_Data_ETL_dag.py, with an Airflow 2 fallback.
# The DAG below uses schedule=None and does not pass removed Airflow 2 arguments.
try:
    from airflow.sdk import DAG
except ImportError:  # Airflow 2.x
    from airflow import DAG

try:
    from airflow.providers.standard.operators.python import PythonOperator
except ImportError:  # Airflow 2.x without the standard provider
    from airflow.operators.python import PythonOperator

from airflow.providers.postgres.hooks.postgres import PostgresHook

logger = logging.getLogger(__name__)

POSTGRES_CONN_ID = "postgres_weather_db"
# Column order is the sequence PostgresHook.get_records returns.
WEATHER_FEATURES_SQL = "SELECT temperature, humidity, wind_speed FROM weather"
# Intercept plus two slopes is three coefficients, so three rows is the minimum.
MIN_USABLE_ROWS = 3
_SINGULAR_TOLERANCE = 1e-10

# ---------------------------------------------------------------------
# Feature, fit, and metric functions. No Airflow, database, or network.
# ---------------------------------------------------------------------


def _as_float(value):
    """Return a finite float, or None when the value cannot be used."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def select_usable_rows(rows):
    """Keep rows with numeric temperature, humidity, and wind_speed.

    Each row is a mapping with those keys, or a sequence of
    ``(temperature, humidity, wind_speed)``. Other rows are dropped.
    Returns ``(samples, rows_seen)`` where each sample is that triple
    as floats.
    """
    samples = []
    rows_seen = 0
    for row in rows:
        rows_seen += 1
        if isinstance(row, dict):
            raw = (
                row.get("temperature"),
                row.get("humidity"),
                row.get("wind_speed"),
            )
        elif isinstance(row, (list, tuple)) and len(row) == 3:
            raw = (row[0], row[1], row[2])
        else:
            continue
        values = tuple(_as_float(value) for value in raw)
        if any(value is None for value in values):
            continue
        samples.append(values)
    return samples, rows_seen


def _normal_equations(samples):
    """Design matrix columns are 1, humidity, and wind_speed."""
    width = 3
    xtx = [[0.0] * width for _ in range(width)]
    xty = [0.0] * width
    for temperature, humidity, wind_speed in samples:
        features = (1.0, humidity, wind_speed)
        for i, left in enumerate(features):
            xty[i] += left * temperature
            for j, right in enumerate(features):
                xtx[i][j] += left * right
    return xtx, xty


def _solve_linear_system(matrix, vector):
    """Solve a square system. Return None when a pivot is effectively zero."""
    size = len(vector)
    augmented = [list(row) + [vector[index]] for index, row in enumerate(matrix)]
    for col in range(size):
        pivot_row = max(range(col, size), key=lambda row: abs(augmented[row][col]))
        if abs(augmented[pivot_row][col]) <= _SINGULAR_TOLERANCE:
            return None
        if pivot_row != col:
            augmented[col], augmented[pivot_row] = (
                augmented[pivot_row],
                augmented[col],
            )
        pivot = augmented[col][col]
        for row in range(col + 1, size):
            factor = augmented[row][col] / pivot
            if factor == 0.0:
                continue
            for k in range(col, size + 1):
                augmented[row][k] -= factor * augmented[col][k]
    solution = [0.0] * size
    for row in range(size - 1, -1, -1):
        pivot = augmented[row][row]
        if abs(pivot) <= _SINGULAR_TOLERANCE:
            return None
        value = augmented[row][size]
        for col in range(row + 1, size):
            value -= augmented[row][col] * solution[col]
        solution[row] = value / pivot
    return tuple(solution)


def fit_ols(samples):
    """OLS coefficients for temperature ~ 1 + humidity + wind_speed.

    ``samples`` are ``(temperature, humidity, wind_speed)`` floats.
    Returns ``(intercept, humidity, wind_speed)``, or None when the
    rows do not identify a unique line.
    """
    if len(samples) < MIN_USABLE_ROWS:
        return None
    xtx, xty = _normal_equations(samples)
    return _solve_linear_system(xtx, xty)


def in_sample_errors(samples, coefficients):
    """MAE and RMSE on the same rows passed to the fit.

    These scores are in-sample. They are not a holdout error and not a
    forecast of unseen days.
    """
    intercept, humidity_coef, wind_coef = coefficients
    abs_total = 0.0
    sq_total = 0.0
    count = len(samples)
    for temperature, humidity, wind_speed in samples:
        predicted = intercept + humidity_coef * humidity + wind_coef * wind_speed
        error = predicted - temperature
        abs_total += abs(error)
        sq_total += error * error
    return abs_total / count, math.sqrt(sq_total / count)


def fit_temperature_baseline(rows):
    """Fit the baseline or skip. Too few rows and a singular design do not raise.

    The returned dict is what the task logs and pushes to XCom.
    """
    samples, rows_seen = select_usable_rows(rows)
    rows_used = len(samples)
    summary = {
        "rows_seen": rows_seen,
        "rows_used": rows_used,
        "rows_dropped": rows_seen - rows_used,
    }
    if rows_used < MIN_USABLE_ROWS:
        return {
            "status": "skipped",
            **summary,
            "reason": (
                f"Need at least {MIN_USABLE_ROWS} rows with non-null "
                "temperature, humidity, and wind_speed; "
                f"found {rows_used}."
            ),
        }
    coefficients = fit_ols(samples)
    if coefficients is None:
        return {
            "status": "skipped",
            **summary,
            "reason": (
                "Humidity and wind_speed do not identify a unique ordinary "
                "least squares fit, so training was skipped."
            ),
        }
    intercept, humidity_coef, wind_coef = coefficients
    mae, rmse = in_sample_errors(samples, coefficients)
    return {
        "status": "trained",
        **summary,
        "intercept": intercept,
        "coefficients": {
            "humidity": humidity_coef,
            "wind_speed": wind_coef,
        },
        "in_sample_mae": mae,
        "in_sample_rmse": rmse,
    }


# ---------------------------------------------------------------------
# Task: read stored weather rows and fit the baseline
# ---------------------------------------------------------------------


def train_temperature_baseline():
    """Read the weather table and return an in-sample baseline summary.

    PythonOperator pushes the returned dict to XCom. Fewer than three
    usable rows logs a skip and still succeeds.
    """
    postgres_hook = PostgresHook(postgres_conn_id=POSTGRES_CONN_ID)
    records = postgres_hook.get_records(WEATHER_FEATURES_SQL) or []
    result = fit_temperature_baseline(records)
    if result["status"] == "skipped":
        logger.info("Skipped in-sample temperature baseline: %s", result["reason"])
    else:
        logger.info(
            "Trained in-sample temperature baseline on %s rows. "
            "intercept=%s, coefficients=%s, in-sample MAE=%s, "
            "in-sample RMSE=%s. Not a forecast.",
            result["rows_used"],
            result["intercept"],
            result["coefficients"],
            result["in_sample_mae"],
            result["in_sample_rmse"],
        )
    return result


default_args = {
    "owner": "airflow",
    "depends_on_past": False,
    "email_on_failure": False,
    "email_on_retry": False,
    "retries": 1,
    "retry_delay": timedelta(minutes=5),
}

with DAG(
    dag_id="weather_downstream_ml",
    default_args=default_args,
    description=(
        "In-sample linear baseline of temperature from stored weather rows. "
        "Not a forecast."
    ),
    schedule=None,
    start_date=datetime(2025, 1, 4),
    catchup=False,
    doc_md=__doc__,
) as dag:
    train_temperature_baseline_task = PythonOperator(
        task_id="train_temperature_baseline",
        python_callable=train_temperature_baseline,
    )
