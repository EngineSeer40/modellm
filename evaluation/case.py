"""Load and check an evaluation case: one folder under cases/ with a case.yaml.

Only `files` and `request` may go to the app. Everything else would give an agent a hint.
"""

from dataclasses import dataclass
from pathlib import Path

import yaml

CASES = Path(__file__).parent / "cases"
REQUIRED = ("name", "files", "request", "data_level", "request_level", "strains", "set", "why")
OPTIONAL = ("facts",)
ALLOWED = {
    "data_level": ("D1", "D2", "D3", "D4"),
    "request_level": ("R1", "R2", "R3", "R4"),
    "set": ("open", "sealed"),
}


@dataclass(frozen=True)
class Case:
    name: str
    files: tuple[Path, ...]
    request: str
    data_level: str
    request_level: str
    strains: tuple[str, ...]
    set: str
    why: str
    facts: dict | None = None


def load_case(name: str, root: Path = CASES) -> Case:
    folder = root / name

    def refuse(problem: str):
        raise ValueError(f"Case '{name}': {problem}")

    def read(path: Path, label: str) -> dict:
        if not path.is_file():
            refuse(f"{label}: no file {path}")
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            refuse(f"{label}: not valid YAML ({error})")
        if not isinstance(value, dict):
            refuse(f"{label}: expected named fields")
        return value

    def data_file(filename, field: str) -> Path:
        if not isinstance(filename, str) or Path(filename).name != filename:
            refuse(f"field '{field}' must name files in the case folder, not {filename!r}")
        path = folder / filename
        if not path.is_file():
            refuse(f"field '{field}' names a missing file: {filename}")
        return path

    data = read(folder / "case.yaml", "case.yaml")
    for field in data:
        if field not in REQUIRED + OPTIONAL:
            refuse(f"unknown field '{field}'")
    for field in REQUIRED:
        if field not in data:
            refuse(f"missing field '{field}'")
    for field in ("name", "request", "why"):
        if not isinstance(data[field], str) or not data[field].strip():
            refuse(f"field '{field}' must be text")
    if data["name"] != name:
        refuse(f"field 'name' is '{data['name']}', which is not the folder's name")
    for field, values in ALLOWED.items():
        if data[field] not in values:
            refuse(f"field '{field}' is {data[field]!r}; expected one of {', '.join(values)}")
    if not isinstance(data["files"], list) or not data["files"]:
        refuse("field 'files' must be a list of file names")
    if not isinstance(data["strains"], list) or not all(isinstance(s, str) for s in data["strains"]):
        refuse("field 'strains' must be a list of names")

    facts = data.get("facts")
    if facts is not None:
        facts = read(data_file(facts, "facts"), "field 'facts'")
    return Case(
        name=name,
        files=tuple(data_file(f, "files") for f in data["files"]),
        request=data["request"],
        data_level=data["data_level"],
        request_level=data["request_level"],
        strains=tuple(data["strains"]),
        set=data["set"],
        why=data["why"],
        facts=facts,
    )
