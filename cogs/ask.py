# cogs/ask.py
"""
!ask: a football question answered by the LLM, with tools.

The model gets the bot's own data first (standings, team records and scorers kept
in football memory; next and recent matches from ESPN; today's tracked matches) and
the web as a fallback. Each search result has an id; the model ends its answer with
the ids it relied on and only those are shown as sources.
"""

import asyncio
import json
import logging
import re
from collections import deque
from urllib.parse import urlparse

import aiohttp
from discord.ext import commands
from ddgs import DDGS

from config import (
    LEAGUE_NAME_MAP,
    LLM_API_KEY,
    LLM_BASE_URL,
    LLM_MODEL,
    LLM_SYSTEM_PROMPT,
    TRUSTED_SPORT_DOMAINS,
)
from modules import api_provider
from modules.admin import owner_only
from modules.discord_poster import post_new_message_to_context
from modules.football_memory import load_memory
from modules.tennis_display import sets_inline
from utils.tennis_lifecycle import tennis_final_result_reason
from utils.team_aliases import best_name_match, mentioned_names, norm
from utils.time_utils import bot_now, to_bot_tz

logger = logging.getLogger(__name__)

_HISTORY_MAXLEN = 10
_MAX_TOOL_ROUNDS = 5
_MAX_SEARCHES = 3
_MAX_WEB_RESULTS = 6
_MAX_CONTEXT_TEAMS = 3
_TEMPERATURE = 0.3
# Competitions whose table is a meaningful season position: the leagues and the UEFA league phases.
_POSITION_COMPETITIONS = {135, 39, 140, 2, 3, 848}

LEAGUE_ALIASES = {
    "serie a": 135, "seria a": 135, "italian league": 135, "scudetto": 135,
    "premier league": 39, "epl": 39, "premier": 39,
    "la liga": 140, "liga": 140, "laliga": 140,
    "champions league": 2, "ucl": 2, "champions": 2,
    "europa league": 3, "uel": 3, "europa": 3,
    "conference league": 848, "uecl": 848, "conference": 848,
}

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_standings",
            "description": "Current league table for a competition (Serie A, Premier League, La Liga, Champions League, Europa League, Conference League...). Use for positions, points and 'who is top/bottom'.",
            "parameters": {
                "type": "object",
                "properties": {"competition": {"type": "string", "description": "Competition name, e.g. 'Serie A'"}},
                "required": ["competition"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_team_info",
            "description": "A club's league position, season record and top scorers this season (all competitions), from the bot's data.",
            "parameters": {
                "type": "object",
                "properties": {"team": {"type": "string", "description": "Club name or nickname, e.g. 'Milan', 'Inter'"}},
                "required": ["team"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_team_matches",
            "description": "A team's next fixtures or most recent results with scores, in every competition. Use for 'when do X play', 'how did X do', 'last result'.",
            "parameters": {
                "type": "object",
                "properties": {
                    "team": {"type": "string", "description": "Club or national team name"},
                    "when": {"type": "string", "enum": ["next", "recent"]},
                    "count": {"type": "integer", "description": "How many matches (1-5)"},
                },
                "required": ["team", "when"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_todays_matches",
            "description": "Today's tracked matches with kick-off times and live or final scores.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tennis_player",
            "description": "A tennis player's ranking, age, live and upcoming matches, recent results with scores, and latest ESPN headlines (injuries, withdrawals). Any ranked ATP or WTA player.",
            "parameters": {
                "type": "object",
                "properties": {"player": {"type": "string", "description": "Player name or surname, e.g. 'Sinner'"}},
                "required": ["player"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tennis_rankings",
            "description": "Current ATP or WTA singles ranking (top players with points).",
            "parameters": {
                "type": "object",
                "properties": {
                    "tour": {"type": "string", "enum": ["ATP", "WTA"]},
                    "top": {"type": "integer", "description": "How many players (1-20)"},
                },
                "required": ["tour"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web. Use for news, injuries, transfers, coaches, player facts and anything the other tools do not cover. One focused query in plain words (no dates, no site: operators); do not repeat similar queries.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "Search query"}},
                "required": ["query"],
            },
        },
    },
]

RULES = """
How to answer:
- Use the bot's data tools first: get_standings, get_team_info, get_team_matches and get_todays_matches for football; get_tennis_player and get_tennis_rankings for tennis. Use web_search only for what they do not cover (news, injuries, transfers, coaches, player details), or when they return nothing.
- Never state a current fact (score, standing, age, coach, injury, transfer) from your own memory; get it from a tool. Timeless history (e.g. a past final) may come from memory.
- Search once with a focused query. Only search again, with different words, if the first results were clearly about something else.
- Do not put dates or years in search queries; the search already includes recent news.
- Web results may be old. Dated results come from the past month; undated ones can be years old. For anything "current" (injuries, coach, form) trust dated results first, and say so when you only found older information.
- Answer the question asked, briefly, in the user's language. Do not paste whole tables unless asked.
- Points belong to one competition. Never add points from different competitions together.
- Report only matches and dates that a tool returned. If a tool says nothing is scheduled, say so; do not work out fixtures from headlines.
- For a tennis player's injury, form or news, call get_tennis_player first: its ESPN headlines are dated. Search the web only for more detail.
- Read results the way a fan would: several recent articles quoting someone as a club's coach mean he is the coach. Say you are not sure only when the results really do not say, and never invent facts that are not in them.
- End with one last line in exactly this form: SOURCES: followed by the ids of the web results you relied on (e.g. SOURCES: S2, S4), or "SOURCES: bot data" if you used only the bot's data, or "SOURCES: none". Write no other source lines.
""".strip()


def _league_id_for(name: str) -> int | None:
    key = norm(name)
    if key in LEAGUE_ALIASES:
        return LEAGUE_ALIASES[key]
    by_name = {norm(v): k for k, v in LEAGUE_NAME_MAP.items()}
    if key in by_name:
        return by_name[key]
    match = best_name_match(name, list(LEAGUE_NAME_MAP.values()))
    return next((k for k, v in LEAGUE_NAME_MAP.items() if v == match), None) if match else None


def _standings_text(memory: dict, league_id: int, *, top: int | None = None) -> str | None:
    league = memory.get("leagues", {}).get(str(league_id)) or {}
    standings = league.get("standings") or []
    if not standings:
        return None
    updated = (league.get("last_updated") or "")[:10]
    lines = [f"{LEAGUE_NAME_MAP.get(league_id, league.get('name', 'League'))} table (updated {updated or 'unknown'}):"]
    for row in standings[:top] if top else standings:
        lines.append(
            f"{row['position']}. {row['name']} {row['points']} pts "
            f"(P{row['played']} W{row['won']} D{row['drawn']} L{row['lost']}, GF{row['goals_for']} GA{row['goals_against']})"
        )
    return "\n".join(lines)


def _memory_team(memory: dict, name: str) -> dict | None:
    teams = memory.get("teams", {})
    names = [t.get("name", "") for t in teams.values()]
    found = best_name_match(name, names)
    return next((t for t in teams.values() if t.get("name") == found), None) if found else None


def _team_text(memory: dict, team: dict) -> str:
    name = team.get("name", "?")
    lines = [f"{name} (bot data, updated {(team.get('last_updated') or '')[:10] or 'unknown'}):"]
    for league_id, league in memory.get("leagues", {}).items():
        if int(league_id) not in _POSITION_COMPETITIONS:
            continue  # cup and tournament tables (often from a past edition) are not a "position"
        row = next((r for r in league.get("standings") or [] if r.get("name") == name), None)
        if row:
            lines.append(
                f"- {LEAGUE_NAME_MAP.get(int(league_id), league.get('name'))}: position {row['position']}, "
                f"{row['points']} pts after {row['played']} games (W{row['won']} D{row['drawn']} L{row['lost']})"
            )
    stats = team.get("stats")
    if stats:
        lines.append(
            f"- Season record, all competitions: W{stats.get('wins', 0)} D{stats.get('draws', 0)} L{stats.get('losses', 0)}, "
            f"goals {stats.get('goals_for', 0)}-{stats.get('goals_against', 0)}"
        )
    coach = team.get("coach")
    if coach and coach != "Unknown":
        lines.append(f"- Coach: {coach}")
    scorers = sorted(team.get("players", {}).items(), key=lambda item: item[1].get("goals", 0), reverse=True)
    scorers = [(n, p) for n, p in scorers if p.get("goals")][:5]
    if scorers:
        lines.append("- Top scorers, all competitions: " + ", ".join(f"{n} {p['goals']}" for n, p in scorers))
    return "\n".join(lines)


def _match_text(match: dict) -> str:
    teams, goals = match.get("teams", {}), match.get("goals", {})
    home, away = teams.get("home", {}).get("name", "?"), teams.get("away", {}).get("name", "?")
    league = LEAGUE_NAME_MAP.get(match.get("league", {}).get("id")) or match.get("league", {}).get("name") or "Football"
    when = to_bot_tz(match["fixture"]["date"]).strftime("%a %d %b %Y %H:%M") if match.get("fixture", {}).get("date") else "TBD"
    if goals.get("home") is None:
        return f"{when} · {home} v {away} · {league}"
    return f"{when} · {home} {goals['home']}-{goals['away']} {away} · {league}"


def _tennis_match_text(match: dict) -> str:
    when = to_bot_tz(match["start_time"]).strftime("%a %d %b %Y %H:%M") if match.get("start_time") else "TBD"
    context = " · ".join(p for p in (match.get("event_name"), match.get("round")) if p)
    a, b, winner = match.get("player_a"), match.get("player_b"), match.get("winner")
    if (match.get("status") or {}).get("state") != "post":
        score = sets_inline(match)
        return f"{when} · {a} v {b}{' · ' + score if score else ''} · {context}"
    if winner:
        loser = b if winner == a else a
        head = f"{winner} beat {loser}"
    else:
        head = f"{a} v {b}, no winner recorded"
    extra = " · ".join(p for p in (sets_inline(match, winner_first=bool(winner)), tennis_final_result_reason(match)) if p)
    return f"{when} · {head}{' · ' + extra if extra else ''} · {context}"


def _tennis_player_text(player: dict) -> str:
    facts = [f"{player['tour']} no. {player['rank']} ({player['points']} pts)"]
    if player.get("age"):
        facts.append(f"age {player['age']}")
    if player.get("hand"):
        facts.append(f"{player['hand'].lower()}-handed")
    lines = [f"{player['name']}: " + ", ".join(facts)]
    if player.get("live"):
        lines.append("Live now:")
        lines += [f"- {_tennis_match_text(m)}" for m in player["live"]]
    if player.get("upcoming"):
        lines.append("Upcoming:")
        lines += [f"- {_tennis_match_text(m)}" for m in player["upcoming"]]
    else:
        lines.append("Upcoming: no match scheduled in the next 14 days (team events like the Davis Cup are not covered).")
    if player.get("recent"):
        lines.append("Recent results, newest first (scores from the winner's side):")
        lines += [f"- {_tennis_match_text(m)}" for m in player["recent"]]
    if not player.get("recent"):
        note = "" if player.get("complete", True) else " (the results service did not answer for older dates)"
        lines.append(f"No singles results since {player['searched_back_to']}{note}.")
    if player.get("news"):
        lines.append("Latest ESPN headlines:")
        lines += [f"- {n['date']}: {n['headline']}" for n in player["news"]]
    return "\n".join(lines)


def _similar(a: str, b: str) -> bool:
    ta, tb = set(norm(a).split()), set(norm(b).split())
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= 0.75


class Ask(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._history: dict[int, deque] = {}

    @commands.command(
        name="ask",
        help="Ask the bot a football question. It uses the bot's own data first, then the web, and cites its sources.",
    )
    @commands.cooldown(3, 60, commands.BucketType.user)
    async def ask(self, ctx: commands.Context, *, question: str):
        history = self._history.setdefault(ctx.channel.id, deque(maxlen=_HISTORY_MAXLEN))
        async with ctx.typing():
            answer, sources_line = await self._run_llm(question, history)
        history.append({"role": "user", "content": question})
        history.append({"role": "assistant", "content": answer})
        reply = self._suppress_preview_links(answer)
        if sources_line:
            reply = f"{reply}\n{sources_line}"
        await post_new_message_to_context(ctx, content=reply)

    @commands.command(
        name="refresh_memory",
        help="Admin: Force update all football memory (standings, teams, players).",
    )
    @owner_only()
    async def refresh_memory(self, ctx: commands.Context):
        from modules.football_memory import update_all_memory
        async with ctx.typing():
            await update_all_memory(self.bot.http_session)
        await post_new_message_to_context(ctx, content="OK: Football memory refreshed.")

    @commands.command(
        name="dump_memory",
        help="Admin: Export football memory to a file and post it.",
    )
    @owner_only()
    async def dump_memory(self, ctx: commands.Context):
        import discord
        from pathlib import Path
        memory = load_memory()
        dump_path = Path("bot_memory/football_memory_dump.json")
        dump_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(dump_path, "w", encoding="utf-8") as f:
                import json
                json.dump(memory, f, indent=2, ensure_ascii=False)
            await post_new_message_to_context(
                ctx,
                attachments=[discord.File(dump_path, filename="football_memory.json")],
            )
        finally:
            dump_path.unlink(missing_ok=True)  # Clean up

    async def cog_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandOnCooldown):
            await post_new_message_to_context(
                ctx,
                content=f"`!ask` is on cooldown. Try again in {error.retry_after:.0f}s.",
            )
            return
        raise error

    # ── The model loop ────────────────────────────────────────────────────────

    def _system_prompt(self, question: str) -> str:
        today = bot_now()
        season = today.year if today.month >= 7 else today.year - 1
        parts = [
            LLM_SYSTEM_PROMPT,
            f"Today is {today:%A %d %B %Y}. The current club season is {season}-{str(season + 1)[-2:]}.",
            RULES,
        ]
        context = self._memory_context(question, load_memory())
        if context:
            parts.append("Bot data that may answer the question already:\n" + context)
        return "\n\n".join(parts)

    def _memory_context(self, question: str, memory: dict) -> str:
        blocks = []
        for team_name in mentioned_names(question, [t.get("name", "") for t in memory.get("teams", {}).values()])[:_MAX_CONTEXT_TEAMS]:
            team = _memory_team(memory, team_name)
            if team:
                blocks.append(_team_text(memory, team))
        question_norm = f" {norm(question)} "
        league_ids = {lid for alias, lid in LEAGUE_ALIASES.items() if f" {alias} " in question_norm}
        for league_id in league_ids:
            table = _standings_text(memory, league_id, top=6)
            if table:
                blocks.append(table + "\n(top 6 only; call get_standings for the full table)")
        return "\n\n".join(blocks)

    async def _post_llm(self, session, messages: list, *, tools: bool) -> dict | str:
        payload = {"model": LLM_MODEL, "messages": messages, "temperature": _TEMPERATURE}
        if tools:
            payload.update(tools=TOOLS, tool_choice="auto")
        headers = {"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"}
        async with session.post(
            f"{LLM_BASE_URL}/chat/completions", json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=60),
        ) as resp:
            if resp.status == 401:
                return "The LLM API key is invalid. Check LLM_API_KEY in .env."
            if resp.status == 429:
                return "I'm being rate limited by the LLM. Try again in a minute."
            if resp.status != 200:
                logger.warning("ask: LLM API HTTP %s: %s", resp.status, (await resp.text())[:300])
                return "The LLM service returned an error. Try again later."
            return await resp.json()

    async def _run_llm(self, question: str, history: deque) -> tuple[str, str | None]:
        """Returns (answer text, sources line or None)."""
        if not LLM_API_KEY:
            return "LLM_API_KEY is not set. Add it to the .env file.", None

        messages = [
            {"role": "system", "content": self._system_prompt(question)},
            *list(history),
            {"role": "user", "content": question},
        ]
        run = {"results": {}, "queries": [], "used_bot_data": False}
        session = self.bot.http_session
        try:
            for round_num in range(_MAX_TOOL_ROUNDS + 1):
                last_round = round_num == _MAX_TOOL_ROUNDS
                data = await self._post_llm(session, messages, tools=not last_round)
                if isinstance(data, str):
                    return data, None
                msg = data["choices"][0]["message"]
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls or last_round:
                    return self._finish(msg.get("content"), run)

                messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tool_calls})
                for tc in tool_calls:
                    name = tc["function"]["name"]
                    try:
                        args = tc["function"].get("arguments") or "{}"
                        args = json.loads(args) if isinstance(args, str) else args
                    except json.JSONDecodeError:
                        args = {}
                    content = await self._execute_tool(session, name, args, run)
                    messages.append({"role": "tool", "name": name, "content": content, "tool_call_id": tc["id"]})
            return "I couldn't put an answer together. Try rephrasing the question.", None
        except asyncio.TimeoutError:
            logger.warning("ask: LLM API timed out")
            return "The LLM took too long to answer. Try again.", None
        except Exception:
            logger.exception("ask: unexpected error")
            return "Something went wrong while answering. Check the logs.", None

    # ── Answer and sources ────────────────────────────────────────────────────

    def _finish(self, content, run: dict) -> tuple[str, str | None]:
        if isinstance(content, list):
            content = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
        text = (content or "").strip()
        # Strip tool-call JSON that some models leak into the text.
        text = re.sub(r'\{\s*"(?:name|arguments|query)"[^{}]*\}', "", text).strip()

        cited: list[str] = []
        bot_data = False
        # The SOURCES marker is meant for its own line, but models sometimes append it inline.
        inline = re.search(r"\s*\**\s*(?:SOURCES?|FONTI|FONTE)\s*:\s*\**(.*)$", text, flags=re.IGNORECASE | re.DOTALL)
        if inline and len(inline.group(1)) <= 80 and "\n\n" not in inline.group(1):
            cited += re.findall(r"S\d+", inline.group(1))
            bot_data = "bot data" in inline.group(1).lower()
            text = text[: inline.start()].rstrip()
        kept = []
        in_source_list = False
        for line in text.splitlines():
            stripped = line.strip().strip("*_ ").lower()
            if stripped.startswith(("sources:", "source:", "fonti:", "fonte:")):
                cited += re.findall(r"S\d+", line)
                bot_data = bot_data or "bot data" in line.lower()
                in_source_list = True
                continue
            if in_source_list and re.fullmatch(r"\s*(?:[-*•]\s*)?.*(?:https?://|\bS\d+\b).*", line):
                cited += re.findall(r"\bS\d+\b", line)
                continue  # an item of a sources list the model wrote itself
            in_source_list = False
            kept.append(line)
        kept = [line for line in kept if not re.fullmatch(r"\s*[.,;:!?]\s*", line)]
        answer = "\n".join(kept).strip() or "I don't know."

        results = run["results"]
        if len(answer) < 80 and re.search(r"not sure|don't know|non (?:lo )?so|non sono sicuro", answer, re.IGNORECASE):
            return answer, None  # no answer, so nothing to cite
        chosen = [results[i] for i in dict.fromkeys(cited) if i in results]
        if not chosen and not cited and not bot_data and results:
            # The model searched but forgot to cite: fall back to the first trusted results.
            chosen = [r for r in results.values() if r["trusted"]][:2]
        links = [f"[{r['domain']}](<{r['href']}>)" for r in chosen[:3]]
        if links:
            return answer, "-# Sources: " + " · ".join(links)
        if bot_data or (run["used_bot_data"] and not results):
            return answer, "-# Source: bot data"
        return answer, None

    def _suppress_preview_links(self, text: str) -> str:
        """Wrap raw http(s) links as <...> so Discord does not generate embeds."""
        if not text:
            return text
        pattern = re.compile(r'(?<![<(])(https?://[^\s<>()]+)')

        def repl(match):
            url = match.group(1)
            trailing = ""
            while url and url[-1] in ".,);!?":
                trailing = url[-1] + trailing
                url = url[:-1]
            return f"<{url}>{trailing}"

        return pattern.sub(repl, text)

    # ── Tools ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _trusted(domain: str) -> bool:
        return any(domain == d or domain.endswith("." + d) for d in TRUSTED_SPORT_DOMAINS)

    def _search(self, query: str) -> list[dict]:
        """
        One web search: news from the past month (dated, so the model can judge how
        fresh a claim is) plus ordinary web results. Only results with a real link are
        kept; trusted sports sites first, then the newest.
        """
        raw: list[tuple[dict, str]] = []
        with DDGS() as ddgs:
            try:
                raw += [(r, (r.get("date") or "")[:10]) for r in ddgs.news(query, max_results=5, timelimit="m")]
            except Exception as e:
                logger.debug("ask: news search failed for %r: %s", query, e)
            try:
                raw += [(r, "") for r in ddgs.text(query, max_results=_MAX_WEB_RESULTS)]
            except Exception as e:
                logger.debug("ask: web search failed for %r: %s", query, e)
        results, seen = [], set()
        for r, date in raw:
            href = (r.get("href") or r.get("url") or "").strip()
            if not href.startswith(("http://", "https://")) or href in seen:
                continue
            seen.add(href)
            domain = (urlparse(href).netloc or "").lower().removeprefix("www.")
            results.append({
                "title": (r.get("title") or "").strip(),
                "body": (r.get("body") or "").strip()[:300],
                "href": href,
                "domain": domain,
                "date": date,
                "trusted": self._trusted(domain),
            })
        results.sort(key=lambda r: r["date"], reverse=True)  # newest news first
        results.sort(key=lambda r: (not r["trusted"], not r["date"]))  # stable: trusted, then dated
        return results[:_MAX_WEB_RESULTS + 2]

    async def _web_search(self, query: str, run: dict) -> str:
        if not query.strip():
            return "No query given."
        for earlier, ids in run["queries"]:
            had_trusted = any(run["results"][i]["trusted"] for i in ids)
            if _similar(query, earlier) and had_trusted:
                return (f"You already searched for '{earlier}'. Its results were {', '.join(ids) or 'empty'}. "
                        "Answer from those results instead of searching again.")
        if len(run["queries"]) >= _MAX_SEARCHES:
            return "Search limit reached. Answer now with what you have, or say you are not sure."
        try:
            results = await asyncio.to_thread(self._search, query)
        except Exception as e:
            logger.warning("ask: web search failed for %r: %s", query, e)
            try:
                results = await asyncio.to_thread(self._search, query)
            except Exception:
                results = []
        ids = []
        lines = [f"Web results for '{query}':"]
        for r in results:
            rid = f"S{len(run['results']) + 1}"
            run["results"][rid] = r
            ids.append(rid)
            details = ", ".join(part for part in (r["domain"], r.get("date"), "trusted" if r["trusted"] else "") if part)
            lines.append(f"[{rid}] {r['title']} ({details}): {r['body']}")
        run["queries"].append((query, ids))
        return "\n".join(lines) if ids else "No results found."

    async def _execute_tool(self, session: aiohttp.ClientSession, name: str, args: dict, run: dict) -> str:
        try:
            if name == "web_search":
                return await self._web_search(str(args.get("query", "")), run)

            run["used_bot_data"] = True
            if name == "get_standings":
                competition = str(args.get("competition", ""))
                league_id = _league_id_for(competition)
                if league_id is None:
                    return f"Unknown competition '{competition}'. Known: {', '.join(sorted(set(LEAGUE_NAME_MAP.values())))}."
                return _standings_text(load_memory(), league_id) or f"No table stored for {LEAGUE_NAME_MAP.get(league_id)}."

            if name == "get_team_info":
                memory = load_memory()
                team = _memory_team(memory, str(args.get("team", "")))
                if not team:
                    return f"No stored data for '{args.get('team')}'. Try get_team_matches or web_search."
                return _team_text(memory, team)

            if name == "get_team_matches":
                upcoming = args.get("when", "next") != "recent"
                count = max(1, min(5, int(args.get("count") or 3)))
                found = await api_provider.fetch_team_matches(session, str(args.get("team", "")), upcoming=upcoming, limit=count)
                if found is None:
                    return f"Could not find the team '{args.get('team')}' or reach the fixtures service."
                team_name, matches = found
                label = "Next fixtures" if upcoming else "Most recent results (newest first)"
                if not matches:
                    return f"{team_name}: no {'upcoming fixtures' if upcoming else 'recent results'} found."
                return f"{label} for {team_name}:\n" + "\n".join(_match_text(m) for m in matches)

            if name == "get_tennis_player":
                player = await api_provider.fetch_tennis_player(session, str(args.get("player", "")))
                if not player:
                    return f"No ranked ATP or WTA player matches '{args.get('player')}'."
                return _tennis_player_text(player)

            if name == "get_tennis_rankings":
                tour = str(args.get("tour") or "ATP").upper()
                top = max(1, min(20, int(args.get("top") or 10)))
                rows = await api_provider.fetch_tennis_rankings(session, "wta" if tour == "WTA" else "atp")
                if not rows:
                    return f"Could not load the {tour} ranking."
                return f"{tour} singles ranking:\n" + "\n".join(f"{r['rank']}. {r['name']} {r['points']} pts" for r in rows[:top])

            if name == "get_todays_matches":
                matches = await api_provider.fetch_day(session)
                if not matches:
                    return "No tracked matches today."
                lines = []
                for m in matches[:20]:
                    status = m["fixture"]["status"]
                    state = status.get("short")
                    elapsed = f" {status.get('elapsed')}'" if state in ("1H", "2H", "ET") and status.get("elapsed") else ""
                    lines.append(f"{_match_text(m)} [{state}{elapsed}]")
                return "Today's tracked matches:\n" + "\n".join(lines)
        except Exception as e:
            logger.warning("ask: tool %s failed: %s", name, e)
            return f"The {name} tool failed. Try another way or say you are not sure."
        return f"Unknown tool: {name}"


async def setup(bot: commands.Bot):
    await bot.add_cog(Ask(bot))
    logger.info("cogs.ask loaded")
