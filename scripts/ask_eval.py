"""
Run a fixed set of questions through the !ask pipeline and print each tool call,
the answer and its sources, so changes to !ask can be compared run by run.

    .venv/bin/python scripts/ask_eval.py                 # the default question set
    .venv/bin/python scripts/ask_eval.py "Who is top of Serie A?"

It uses the real LLM, web search and ESPN, and reads (never writes) bot memory.
"""

import asyncio
import json
import sys
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cogs import ask as ask_module  # noqa: E402

DEFAULT_QUESTIONS = [
    "Who is top of Serie A?",
    "How many points does Milan have?",
    "Who is Milan's top scorer this season?",
    "Who is the coach of Juventus?",
    "Who coaches AC Milan?",
    "What was the score of Milan's last match?",
    "When do Inter play next?",
    "How is Inter doing this season?",
    "How old is Luka Modric?",
    "Is Pulisic injured?",
    "Chi ha vinto la Champions League nel 2007?",
    "Who will win the Europa League?",
]


async def main(questions: list[str]) -> None:
    async with aiohttp.ClientSession() as session:
        cog = ask_module.Ask(SimpleNamespace(http_session=session))
        original = cog._execute_tool
        calls: list[tuple] = []

        async def traced(session_, name, args, run):
            result = await original(session_, name, args, run)
            calls.append((name, args, result))
            return result

        cog._execute_tool = traced
        for question in questions:
            calls.clear()
            started = time.monotonic()
            answer, sources = await cog._run_llm(question, deque())
            print(f"\n### {question}   ({time.monotonic() - started:.1f}s, {len(calls)} tool call(s))")
            for name, args, result in calls:
                first = result.splitlines()[0] if result else ""
                print(f"  -> {name} {json.dumps(args, ensure_ascii=False)}: {first[:110]}")
            print("  " + answer.replace("\n", "\n  "))
            if sources:
                print("  " + sources)
            await asyncio.sleep(2)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or DEFAULT_QUESTIONS))
