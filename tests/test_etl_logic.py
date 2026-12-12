"""Offline tests for the weather ETL task functions.

The callables are nested inside the DAG definition, so these tests pull them
off the loaded operators. HTTP and PostgresHook are mocked: nothing here
contacts the OpenWeather API, PostgreSQL, or the Airflow metadata database.
"""

import csv
import json
import os
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from airflow.models import DagBag

DAGS_FOLDER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "dags",
)

TARGET_FIELDS = [
    "city",
    "date",
    "temperature",
    "humidity",
    "wind_speed",
    "weather_condition",
]

API_HOST = "https://weather.test/current"


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=DAGS_FOLDER, include_examples=False)


@pytest.fixture(scope="module")
def pipeline(dagbag):
    assert not dagbag.import_errors, f"DAG import errors: {dagbag.import_errors}"
    return dagbag.dags["weather_data_pipeline"]


def _callable(pipeline, task_id):
    return pipeline.get_task(task_id).python_callable


def _patch(fn, target, **kwargs):
    """Patch a name in the module global the nested task function closes over."""
    return patch(f"{fn.__globals__['__name__']}.{target}", **kwargs)


def _api_connection():
    connection = MagicMock()
    connection.host = API_HOST
    connection.extra_dejson = {"api_key": "test-key"}
    return connection


def _payload(temp, humidity, speed, description):
    return {
        "main": {"temp": temp, "humidity": humidity},
        "wind": {"speed": speed},
        "weather": [{"description": description}],
    }


def _response(status=200, payload=None, json_error=None, text=""):
    response = MagicMock()
    response.status_code = status
    response.text = text
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = {} if payload is None else payload
    return response


def test_load_locations_returns_csv_records(pipeline):
    """extract: locations.csv becomes the JSON string the next task parses."""
    load_locations = _callable(pipeline, "load_locations")
    records = json.loads(load_locations())

    csv_path = os.path.join(DAGS_FOLDER, "data", "locations.csv")
    with open(csv_path, newline="") as handle:
        expected = [
            {
                "city": row["city"],
                "lat": float(row["lat"]),
                "lon": float(row["lon"]),
            }
            for row in csv.DictReader(handle)
        ]

    assert records == expected


def test_fetch_weather_data_happy_path(pipeline):
    """extract/transform: a 200 response becomes one flat record per city."""
    fetch = _callable(pipeline, "fetch_weather_data")
    locations = json.dumps(
        [
            {"city": "Seattle", "lat": 47.6062, "lon": -122.3321},
            {"city": "Miami", "lat": 25.7617, "lon": -80.1918},
        ]
    )
    fixed_now = datetime(2026, 12, 12, 23, 0, tzinfo=timezone.utc)

    with (
        _patch(
            fetch,
            "BaseHook.get_connection",
            return_value=_api_connection(),
        ) as get_connection,
        _patch(
            fetch,
            "requests.get",
            side_effect=[
                _response(payload=_payload(12.5, 80, 3.4, "light rain")),
                _response(payload=_payload(26.0, 70, 5.1, "clear sky")),
            ],
        ) as requests_get,
        _patch(fetch, "datetime") as clock,
    ):
        clock.now.return_value = fixed_now
        records = json.loads(fetch(locations))

    get_connection.assert_called_once_with("openweather_api_key")

    assert records == [
        {
            "city": "Seattle",
            "date": "2026-12-12",
            "temperature": 12.5,
            "humidity": 80,
            "wind_speed": 3.4,
            "weather_condition": "light rain",
        },
        {
            "city": "Miami",
            "date": "2026-12-12",
            "temperature": 26.0,
            "humidity": 70,
            "wind_speed": 5.1,
            "weather_condition": "clear sky",
        },
    ]
    assert requests_get.call_count == 2
    first = requests_get.call_args_list[0]
    assert first.args == (API_HOST,)
    assert first.kwargs["timeout"] == 10
    assert first.kwargs["params"] == {
        "lat": 47.6062,
        "lon": -122.3321,
        "appid": "test-key",
        "units": "metric",
    }


def test_fetch_weather_data_skips_empty_and_malformed_responses(pipeline):
    """A bad body or status is skipped; later cities are still kept."""
    fetch = _callable(pipeline, "fetch_weather_data")
    cases = [
        ("EmptyObject", _response(payload={})),
        ("EmptyList", _response(payload=[])),
        ("NotJson", _response(json_error=ValueError("Expecting value"))),
        ("ServerError", _response(status=503, text="unavailable")),
        ("MissingMain", _response(payload={"weather": []})),
        ("Seattle", _response(payload=_payload(11.0, 64, 2.2, "mist"))),
    ]
    locations = json.dumps(
        [
            {"city": city, "lat": index, "lon": index + 1}
            for index, (city, _) in enumerate(cases)
        ]
    )
    fixed_now = datetime(2026, 12, 12, 23, 0, tzinfo=timezone.utc)

    with (
        _patch(fetch, "BaseHook.get_connection", return_value=_api_connection()),
        _patch(
            fetch,
            "requests.get",
            side_effect=[response for _, response in cases],
        ) as requests_get,
        _patch(fetch, "datetime") as clock,
    ):
        clock.now.return_value = fixed_now
        records = json.loads(fetch(locations))

    assert records == [
        {
            "city": "Seattle",
            "date": "2026-12-12",
            "temperature": 11.0,
            "humidity": 64,
            "wind_speed": 2.2,
            "weather_condition": "mist",
        }
    ]
    assert requests_get.call_count == len(cases)
    for call in requests_get.call_args_list:
        assert call.args == (API_HOST,)
        assert call.kwargs["timeout"] == 10
        assert call.kwargs["params"]["appid"] == "test-key"


def test_insert_weather_data_calls_insert_rows(pipeline):
    """load: every record is one batched insert_rows call, dates as date objects."""
    insert = _callable(pipeline, "insert_weather_data")
    payload = json.dumps(
        [
            {
                "city": "Seattle",
                "date": "2026-12-12",
                "temperature": 12.5,
                "humidity": 80,
                "wind_speed": 3.4,
                "weather_condition": "light rain",
            },
            {
                "city": "Miami",
                "date": "2026-12-11",
                "temperature": 26.0,
                "humidity": 70,
                "wind_speed": 5.1,
                "weather_condition": "clear sky",
            },
        ]
    )

    with _patch(insert, "PostgresHook") as postgres_hook:
        insert(payload)

    postgres_hook.assert_called_once_with(postgres_conn_id="postgres_weather_db")
    postgres_hook.return_value.insert_rows.assert_called_once_with(
        table="weather",
        rows=[
            ("Seattle", date(2026, 12, 12), 12.5, 80, 3.4, "light rain"),
            ("Miami", date(2026, 12, 11), 26.0, 70, 5.1, "clear sky"),
        ],
        target_fields=TARGET_FIELDS,
        commit_every=100,
    )


def test_insert_weather_data_batches_empty_payload(pipeline):
    """An empty extract still goes through one insert_rows call, not a per-row loop."""
    insert = _callable(pipeline, "insert_weather_data")

    with _patch(insert, "PostgresHook") as postgres_hook:
        insert("[]")

    postgres_hook.return_value.insert_rows.assert_called_once_with(
        table="weather",
        rows=[],
        target_fields=TARGET_FIELDS,
        commit_every=100,
    )


def test_insert_weather_data_rejects_invalid_payload(pipeline):
    """A JSON object or a list of non-dicts raises ValueError before any insert."""
    insert = _callable(pipeline, "insert_weather_data")

    with _patch(insert, "PostgresHook") as postgres_hook:
        with pytest.raises(ValueError, match="list of dictionaries"):
            insert("{}")
        with pytest.raises(ValueError, match="list of dictionaries"):
            insert("[1]")
        postgres_hook.assert_not_called()
