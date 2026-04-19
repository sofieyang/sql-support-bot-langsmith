# SQL Support Bot

Customer support chatbot built with DeepAgents that interacts with a SQL database (Chinook music store) to answer questions about music and customer accounts.

## What This Bot Does

This bot can help customers:
1. **Find music** - search for songs, albums, and artists in the catalog
2. **Access account info** - look up customer account details

The bot uses DeepAgents to autonomously decide which tools to use based on the customer's query.

## Setup

Install dependencies:
```bash
uv sync
```

Set your OpenAI API key:
```bash
export OPENAI_API_KEY="your-key-here"
```

## Usage

### Python Script
```bash
uv run python agent.py
```

Type your questions and the agent will respond. Type `quit` to exit.

### Jupyter Notebook
```bash
uv run jupyter notebook
```

Then open `agent.ipynb` and run cells sequentially to interact with the agent.

## Example Queries

- "Can you help me find songs by The Beatles?"
- "What albums does Pink Floyd have?"
- "What's the email for customer ID 5?"

## How It Works

- **Database**: Uses the Chinook database (downloads automatically on first run)
- **Tools**: Agent has access to 4 tools for searching music and looking up customer info
- **Routing**: DeepAgents automatically decides which tool(s) to use based on the query

## Evaluating the Agent

Prompts, datasets, and evaluators all live in **LangSmith Cloud** (source of
truth). Experiment specs live in this repo as YAML, so the matrix of
variants × datasets is reviewable in a PR and reproducible from a git SHA.

```bash
# run a matrix (variant × dataset) defined in YAML
uv run python -m evals.run_experiment experiments/example-prompt-ab.yaml

# mirror LangSmith datasets into datasets/*.jsonl (happens nightly via GH Action)
uv run python -m scripts.sync_datasets_from_langsmith
```

Server-side evaluators configured on each dataset in LangSmith fire
automatically — the runner does not send local evaluator code.

See [`experiments/README.md`](experiments/README.md) for the YAML schema,
branch-based code experiments, and the compare workflow. The files in
[`evals/`](evals/) — `evaluators.py`, `run_evals.py`, `upload_datasets.py` —
are the **legacy local-first flow** and are kept for reference; new work
should use `run_experiment.py` + LangSmith-native datasets and evaluators.
