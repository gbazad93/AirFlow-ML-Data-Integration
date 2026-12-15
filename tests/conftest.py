"""Shared DagBag loader for the offline suite.

Airflow 2.10 accepts ``include_examples``. Airflow 3 removed that argument
because example DAGs no longer ship in core. Pass it only when the installed
DagBag still declares it, so these tests load this repo's dags folder on either
version without starting a scheduler.
"""

import inspect
import os

import pytest
from airflow.models import DagBag

DAGS_FOLDER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "dags",
)


def _load_dagbag():
    kwargs = {"dag_folder": DAGS_FOLDER}
    parameters = inspect.signature(DagBag.__init__).parameters
    if "include_examples" in parameters:
        kwargs["include_examples"] = False
    return DagBag(**kwargs)


@pytest.fixture(scope="module")
def dagbag():
    return _load_dagbag()
