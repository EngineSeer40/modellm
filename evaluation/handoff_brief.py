"""What the judges of one agent's work share: how their briefs end, their list of files and their total."""

# How every brief's instructions end.
HOW_TO_READ = """- index.md: the names of all the files here. Read every one of them before answering.

Answer each question from these files. Where they don't hold enough to tell, answer "can't tell". Quote what shows it."""

ANSWERS = ("yes", "no")
YES_IS_GOOD = {"yes": "good", "no": "bad"}


def index(files: dict[str, str]) -> str:
    """index.md for a brief of these files, in the order they are to be read."""
    return "\n".join(["# The files here", "", "instructions.md", *files]) + "\n"


def total(answers: list[dict]):
    """The share of yes among answers of yes or no, as a judge's totals() yields it."""
    given = [answer["answer"] for answer in answers]
    yes, no = given.count("yes"), given.count("no")
    reason = f"Answers: yes {yes}, no {no}, can't tell {given.count("can't tell")}."
    yield None, "score", round(yes / (yes + no), 4) if yes + no else "can't tell", reason
