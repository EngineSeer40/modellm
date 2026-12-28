"""The points, in run order, where one stage's output is handed to the next."""
from typing import Any, Callable

INTAKE, PLAN, MODELS, RESULTS, CHARTS, PAGE = POINTS = ("intake", "plan", "models", "results", "charts", "page")

PointFunction = Callable[[str, Any], Any]
