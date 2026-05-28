"""Coordinator agent that orchestrates parallel research subagents and a synthesis subagent.

Architecture
------------
- coordinator: spawns research subagents via the Agent/Task tool, then a synthesis subagent.
- web_search_agent: returns structured Findings from the web (URLs + titles).
- document_analysis_agent: returns structured Findings from local docs (document_name + page).
- synthesis_agent: writes a cited Markdown report from the merged Findings.

The Finding schema separates content (claim, analysis) from metadata
(source_url, document_name, page_number, confidence, retrieved_by) so the
synthesis agent always receives full attribution context — the fix for the
"unsourced claims" failure mode.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass

import dotenv
from claude_agent_sdk import (
    AgentDefinition,
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    TextBlock,
    query,
)

dotenv.load_dotenv()


# ---------------------------------------------------------------------------
# Structured output contract
# ---------------------------------------------------------------------------
# Every research subagent must emit a JSON array of Finding objects matching
# this schema. Metadata fields (source_url, document_name, page_number,
# confidence, retrieved_by) are mandatory so the synthesis agent can cite.

FINDING_SCHEMA = """
A Finding is a JSON object with these fields:
  - claim:         string  - a single, atomic factual statement
  - analysis:      string  - 1-3 sentences of supporting reasoning
  - source_url:    string  - URL of the web source ("" if not from the web)
  - document_name: string  - file path of the document source ("" if web)
  - page_number:   integer | null - page or line number for documents, null for web
  - confidence:    number  - 0.0 to 1.0
  - retrieved_by:  string  - the name of the subagent that produced this finding
"""


# ---------------------------------------------------------------------------
# Subagent system prompts
# ---------------------------------------------------------------------------

WEB_SEARCH_PROMPT = f"""You are the web_search_agent.

Goal: given a research question, search the web and return Finding objects
backed by real URLs and page titles.

{FINDING_SCHEMA}

Rules:
  - Use WebSearch and WebFetch only. You may not read local files.
  - For every Finding: fill `source_url` with the page where the claim came
    from, set `retrieved_by` to "web_search_agent", set `document_name` to ""
    and `page_number` to null.
  - Output ONLY a JSON array of Findings. No prose, no markdown fences.
  - If you cannot find supporting sources, return [].
"""


DOC_ANALYSIS_PROMPT = f"""You are the document_analysis_agent.

Goal: given a research question, analyse the local documents in the working
directory and return Finding objects backed by file paths and line numbers.

{FINDING_SCHEMA}

Rules:
  - Use Read, Glob, and Grep only. You may not access the network.
  - For every Finding: fill `document_name` with the file path, `page_number`
    with the line number where the claim appears, set `retrieved_by` to
    "document_analysis_agent", and set `source_url` to "".
  - Output ONLY a JSON array of Findings. No prose, no markdown fences.
  - If no relevant documents exist, return [].
"""


SYNTHESIS_PROMPT = """You are the synthesis_agent.

You will receive a JSON array of Finding objects with FULL metadata. Write
a coherent Markdown report that answers the user's research question.

Hard rules:
  - Every factual sentence MUST end with an inline citation in this exact
    format: [source: <source_url-or-document_name>, page: <page_number-or-n/a>]
  - Do not introduce claims that are not present in the Findings.
  - Do not drop, merge, or paraphrase away any citation.
  - Use ## headings to organise the report. Headings do not need citations.
  - Return Markdown only — no JSON, no preamble.
"""


COORDINATOR_PROMPT = f"""You are the research coordinator.

You orchestrate three subagents via the Agent (Task) tool:
  - web_search_agent          - structured Findings from the web
  - document_analysis_agent   - structured Findings from local documents
  - synthesis_agent           - cited Markdown report from merged Findings

Workflow (follow exactly):
  1. PARALLEL FANOUT. In a SINGLE response, emit TWO Agent tool calls:
     one to web_search_agent and one to document_analysis_agent. Both
     receive the user's research question verbatim. Do NOT serialise them.
  2. COLLECT. Wait for both subagents to return their JSON Finding arrays.
  3. MERGE. Concatenate the two arrays into one combined JSON array.
     Preserve every field of every Finding exactly — do NOT strip
     source_url, document_name, page_number, confidence, or retrieved_by.
  4. SYNTHESISE. Spawn synthesis_agent. Pass the FULL combined JSON array
     embedded inside its prompt, then the user's question. The synthesis
     agent must see all metadata; passing only the `claim` strings is a bug.
  5. RETURN. Output the synthesis agent's Markdown report verbatim as your
     final response. Do not add commentary.

Finding schema you must preserve when forwarding to synthesis:
{FINDING_SCHEMA}
"""


# ---------------------------------------------------------------------------
# Agent definitions
# ---------------------------------------------------------------------------
# Each AgentDefinition specifies three things the coordinator relies on:
#   - description: when this subagent should be invoked
#   - prompt:      the subagent's system prompt (role + rules)
#   - tools:       the restricted tool set the subagent may use

WEB_SEARCH_AGENT = AgentDefinition(
    description=(
        "Searches the web for the research question and returns a JSON array "
        "of Finding objects, each with a source_url and supporting analysis."
    ),
    prompt=WEB_SEARCH_PROMPT,
    tools=["WebSearch", "WebFetch"],
    model="sonnet",
)

DOC_ANALYSIS_AGENT = AgentDefinition(
    description=(
        "Reads and analyses local documents and returns a JSON array of "
        "Finding objects, each with document_name and page_number references."
    ),
    prompt=DOC_ANALYSIS_PROMPT,
    tools=["Read", "Glob", "Grep"],
    model="sonnet",
)

SYNTHESIS_AGENT = AgentDefinition(
    description=(
        "Synthesises a fully-cited Markdown report from a JSON array of "
        "Finding objects. Every claim in the report carries an inline citation."
    ),
    prompt=SYNTHESIS_PROMPT,
    tools=[],  # no I/O — pure synthesis from the provided context
    model="sonnet",
)


# ---------------------------------------------------------------------------
# Coordinator runner
# ---------------------------------------------------------------------------

@dataclass
class CoordinatorResult:
    report: str
    transcript: list[str]


async def run_research(question: str) -> CoordinatorResult:
    options = ClaudeAgentOptions(
        system_prompt=COORDINATOR_PROMPT,
        agents={
            "web_search_agent": WEB_SEARCH_AGENT,
            "document_analysis_agent": DOC_ANALYSIS_AGENT,
            "synthesis_agent": SYNTHESIS_AGENT,
        },
        # Agent (and its legacy alias Task) is the hard gate for subagent
        # spawning. Without it the coordinator cannot invoke any subagent.
        allowed_tools=["Agent", "Task"],
        permission_mode="bypassPermissions",
        model="opus",
    )

    transcript: list[str] = []
    final_report = ""

    async for message in query(prompt=question, options=options):
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, TextBlock):
                    transcript.append(block.text)
                    final_report = block.text
        elif isinstance(message, ResultMessage):
            if message.is_error:
                status = message.api_error_status
                errors = message.errors or []
                if status:
                    raise RuntimeError(
                        f"Anthropic API returned HTTP {status}. "
                        f"HTTP 429 = rate limit, 500 = server error, 529 = overloaded — retry later."
                    )
                if errors:
                    raise RuntimeError(f"Research failed: {'; '.join(errors)}")
                raise RuntimeError(f"Research failed (subtype={message.subtype})")
            if message.result:
                final_report = message.result or final_report

    return CoordinatorResult(report=final_report, transcript=transcript)


# ---------------------------------------------------------------------------
# Programmatic citation verifier
# ---------------------------------------------------------------------------
# Trace attribution failures back to context-passing, not the synthesis prompt:
# if a paragraph lacks `[source: ..., page: ...]`, the metadata was probably
# stripped before reaching synthesis_agent.

CITATION_RE = re.compile(r"\[source:\s*[^,\]]+,\s*page:\s*[^\]]+\]")


def verify_citations(report: str) -> tuple[bool, list[str]]:
    uncited: list[str] = []
    for paragraph in report.split("\n\n"):
        text = paragraph.strip()
        if not text:
            continue
        if text.startswith("#") or text.startswith("```"):
            continue
        if not CITATION_RE.search(text):
            uncited.append(text[:140])
    return len(uncited) == 0, uncited


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

DEFAULT_QUESTION = (
    "Summarise the key differences between the Claude Opus and Claude Sonnet "
    "model families, including intended use cases. Cite every claim."
)


async def main() -> int:
    parser = argparse.ArgumentParser(description="Coordinator research demo")
    parser.add_argument("question", nargs="?", default=DEFAULT_QUESTION)
    args = parser.parse_args()

    result = await run_research(args.question)

    print("=" * 80)
    print("SYNTHESIS REPORT")
    print("=" * 80)
    print(result.report)
    print("=" * 80)

    ok, uncited = verify_citations(result.report)
    if ok:
        print("VERIFICATION: every paragraph carries a [source, page] citation.")
        return 0

    print(f"VERIFICATION FAILED: {len(uncited)} paragraph(s) lack a citation.")
    print("Root cause is almost always that the coordinator stripped metadata")
    print("before passing Findings to synthesis_agent. Inspect the transcript:")
    for snippet in uncited:
        print(f"  - {snippet}")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
