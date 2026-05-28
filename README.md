# Agentic Research Orchestrator

A multi-agent research pipeline built with the [Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk). A coordinator agent spawns parallel research subagents, merges their structured findings, and drives a synthesis agent to produce a fully-cited Markdown report.

---

## How It Works

### Architecture

```
User question
      │
      ▼
┌─────────────────────┐
│   coordinator       │  (Claude Opus)
│   (main.py)         │
└──────┬──────────────┘
       │ parallel fan-out
  ┌────┴─────────────────┐
  │                      │
  ▼                      ▼
┌──────────────┐  ┌────────────────────┐
│ web_search   │  │ document_analysis  │  (Claude Sonnet)
│ _agent       │  │ _agent             │
│ WebSearch,   │  │ Read, Glob, Grep   │
│ WebFetch     │  │ (local files only) │
└──────┬───────┘  └────────┬───────────┘
       │                   │
       └─────────┬─────────┘
                 │ merged Finding[] JSON
                 ▼
         ┌───────────────┐
         │ synthesis     │  (Claude Sonnet)
         │ _agent        │
         │ (no I/O tools)│
         └───────┬───────┘
                 │
                 ▼
         Cited Markdown report
```

### Agent Roles

| Agent | Model | Tools | Responsibility |
|---|---|---|---|
| `coordinator` | Opus | `Agent`, `Task` | Orchestrates the pipeline; merges findings; returns final report |
| `web_search_agent` | Sonnet | `WebSearch`, `WebFetch` | Searches the web and returns structured `Finding` objects with source URLs |
| `document_analysis_agent` | Sonnet | `Read`, `Glob`, `Grep` | Reads local files and returns structured `Finding` objects with file paths and line numbers |
| `synthesis_agent` | Sonnet | _(none)_ | Receives the full merged `Finding[]` array and writes a cited Markdown report |

### The Finding Schema

Every research subagent must return a JSON array of `Finding` objects. The schema enforces full attribution so the synthesis agent always has the context it needs to cite every claim:

```json
{
  "claim":         "A single atomic factual statement",
  "analysis":      "1-3 sentences of supporting reasoning",
  "source_url":    "https://... (empty string for document findings)",
  "document_name": "path/to/file.md (empty string for web findings)",
  "page_number":   42,
  "confidence":    0.9,
  "retrieved_by":  "web_search_agent | document_analysis_agent"
}
```

### Execution Flow

1. **Parallel fan-out** — the coordinator emits two `Agent` tool calls in a single response: one to `web_search_agent` and one to `document_analysis_agent`. Both receive the user's question verbatim and run concurrently.
2. **Collect** — the coordinator waits for both JSON `Finding[]` arrays to be returned.
3. **Merge** — the two arrays are concatenated into one combined array. All metadata fields are preserved exactly.
4. **Synthesise** — `synthesis_agent` receives the full combined JSON array plus the original question and writes a Markdown report where every factual sentence ends with an inline citation: `[source: <url-or-file>, page: <n-or-n/a>]`.
5. **Verify** — after the report is printed, a regex-based citation verifier checks that every non-heading paragraph contains at least one `[source: ..., page: ...]` citation. A non-zero exit code signals a verification failure.

### Citation Verification

`verify_citations()` in `main.py` splits the report on blank lines and checks each paragraph. Paragraphs that start with `#` (headings) or ` ``` ` (code fences) are skipped. Any paragraph that lacks a citation is printed and the process exits with code `1`.

This makes attribution failures immediately visible: if the coordinator strips metadata before forwarding findings to `synthesis_agent`, the verifier catches it.

---

## Requirements

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) (recommended) or pip
- An Anthropic API key with access to Claude Opus and Claude Sonnet

---

## Setup

### 1. Clone the repository

```bash
git clone <repo-url>
cd exercise_3_python
```

### 2. Install dependencies

With **uv** (recommended):

```bash
uv sync
```

With **pip**:

```bash
pip install -e .
```

### 3. Configure the API key

Create a `.env` file in the project root:

```bash
echo "ANTHROPIC_API_KEY=sk-ant-..." > .env
```

The application loads it automatically via `python-dotenv`.

---

## Usage

### Run with the default question

```bash
uv run python main.py
```

The default question asks for a comparison of Claude Opus and Claude Sonnet model families.

### Run with a custom question

```bash
uv run python main.py "What are the main differences between RAG and fine-tuning for LLMs?"
```

You can place local documents (`.txt`, `.md`, `.pdf`, source files, etc.) in the project directory. The `document_analysis_agent` will read and analyse them alongside the web search results.

### Example output

```
================================================================================
SYNTHESIS REPORT
================================================================================
## Overview

Claude Opus is designed for complex, long-horizon tasks requiring deep reasoning...
[source: https://anthropic.com/..., page: n/a]

...

================================================================================
VERIFICATION: every paragraph carries a [source, page] citation.
```

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Report generated and all paragraphs are cited |
| `1` | One or more paragraphs are missing citations |

---

## Project Structure

```
exercise_3_python/
├── main.py            # All agent definitions, coordinator logic, and CLI entry point
├── pyproject.toml     # Project metadata and dependencies
├── uv.lock            # Locked dependency versions
├── .python-version    # Pins Python 3.12
├── .env               # API key (not committed)
└── README.md
```

---

## Dependencies

| Package | Purpose |
|---|---|
| `anthropic` | Anthropic Python SDK (underlying transport) |
| `claude-agent-sdk` | High-level SDK for defining and running Claude agents |
| `python-dotenv` | Loads `ANTHROPIC_API_KEY` from `.env` |
