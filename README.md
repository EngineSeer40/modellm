# FactFlow

FactFlow is two parts

- A multi agent pipeline that turns related data files and a analytical question into a dimensional data model, built with DBT and a dashboard of plotly charts.

- A testbed for evaluation methods reproduced or adapted from academic research papers.

Both leverage [Langfuse](https://langfuse.com/) for agent observability and evaluation respectively.

Four AI agents work in sequence, and each one's output is checked before the next starts:

1. **Modeller** designs the facts, dimensions and joins from the question and the files, which are loaded and profiled by ordinary code first.
2. **dbt engineer** writes the dbt models, then builds and tests them in DuckDB.
3. **Analyst** writes the SQL that answers the question from the tested models.
4. **Plotter** chooses a chart for each result and draws it.

At each stage, the app UI reports on what assumptions were made what each agent did, what it assumed and what it couldn't settle, alongside the data model and the charts.


## Built with

Python, Streamlit, Strands Agents, Amazon Bedrock (Claude), dbt, DuckDB, Plotly and Langfuse. The public demo at [factflow.blaym.io](https://factflow.blaym.io) is a saved run, served as static files by Cloudflare. The repository also holds the CloudFormation templates and GitHub Actions workflow for running the app on AWS ECS Fargate.

## Run it locally

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/) and AWS credentials with Bedrock access to Claude Sonnet 4.6 and Haiku 4.5 in `ap-southeast-2`.

```sh
uv sync --frozen
uv run --frozen streamlit run app.py
```

Open http://localhost:8501, add one of the demo datasets and select **Start Modelling**.
