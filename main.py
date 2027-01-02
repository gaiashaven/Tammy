import os
import re
import collections
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
import discord
from discord import app_commands
from discord.ext import commands
import urllib.parse
import aiohttp
from openai import OpenAI
import json
from discord.ext import tasks
import random

TAMMY_ID = 1557954041605132390
THIBBY_ID = 1560168560867938314  
GOODNEWS_CHANNEL_ID = 1566486054666633336
EPSTEINFEED_CHANNEL_ID = 1586509911754285148
ACTIVE_TRIVIA_CHANNEL_ID: int | None = None
TRIVIA_STATE_FILE = os.getenv("TRIVIA_STATE_FILE", "/data/trivia_state.json")
DEFAULT_NEWS_THUMBNAIL = "https://cdn.discordapp.com/attachments/1565474585112092762/1586533126807494676/IMG_7187.jpg?ex=6b31a59d&is=6b30541d&hm=abaff356cfbd4dc5b2a9caf7056a0bcda77f762f0209374d4a3744be5a276f4f&"
LAST_NEWS_QUERY = ""
LAST_EPSTEIN_TOPIC_IDX = -1
GOOD_NEWS_QUERIES = [
    "renewable energy community breakthroughs good news",
    "ocean cleanup marine conservation positive news",
    "wildlife recovery endangered species good news",
    "reforestation urban garden community climate win",
    "solar wind battery storage innovation good news",
    "green tech AI sustainable renewable positive news",
    "sustainable agriculture soil restoration positive news",
    "public transit bike infrastructure green city news"]
TRIVIA_TOPICS = [
    # Biology, ecology, nature, climate
    "marine biology and coral reef ecology",
    "fungi, mycelium networks, and forest ecology",
    "keystone species and trophic cascades",
    "climate science, carbon sinks, and wetlands",
    "pollinators, native plants, and biodiversity",
    # Mutual aid, solarpunk/lunarpunk, DIY & resilience
    "solarpunk and lunarpunk principles and aesthetics",
    "mutual aid history and community organizing",
    "agroecology, companion planting, and soil building",
    "renewable energy, microgrids, and DIY solar",
    "how to build simple wind or hand-crank generators",
    "DIY water filtration, biosand filters, and rainwater harvesting",
    "low-tech food preservation, composting, and seed saving",
]

# Set up intents
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="$._dummy_", intents=intents)

GOOGLE_FACT_CHECK_API_KEY = os.getenv("GOOGLE_KEY")
GREENPT_API_KEY = os.getenv("GREENPT_KEY") 
green_client = OpenAI(base_url="https://api.greenpt.ai/v1", api_key=GREENPT_API_KEY)
MAX_REPLY_LENGTH = 1900
URL_PATTERN = re.compile(r"https?://[^\s)\]>]+")
CONVERSATIONAL_VERDICT_RE = re.compile(r"\*{0,2}Verdict:\s*([^\n\*\.<]+)", re.IGNORECASE)

# In-memory only: resets on restart/redeploy
FACT_CHECK_HISTORY = collections.deque(maxlen=200)
FACT_CHECK_BY_MSG_ID: dict[int, str] = {}
VERDICT_COUNTS = collections.Counter()


def record_fact_check(message, claim, text):
    """Store a successful fact-check in the in-memory history."""
    match = CONVERSATIONAL_VERDICT_RE.search(text)
    verdict = match.group(1).strip().rstrip(".") if match else "Unknown"
    guild = message.guild.name if message.guild else "DM"
    channel = getattr(message.channel, "name", None) or "DM"
    FACT_CHECK_HISTORY.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "location": f"{guild}/{channel}",
        "user": message.author.display_name,
        "claim": " ".join(claim.split())[:120],
        "verdict": verdict,
    })
    VERDICT_COUNTS[verdict] += 1


def format_month_year(raw_date):
    """Format an ISO 8601 / YYYY-MM-DD date as 'Month Year'."""
    raw_date = str(raw_date or "").strip()
    if not raw_date:
        return "Unknown Date"
    try:
        return datetime.fromisoformat(raw_date.replace("Z", "+00:00")).strftime("%B %Y")
    except ValueError:
        pass
    try:
        return datetime.strptime(raw_date[:10], "%Y-%m-%d").strftime("%B %Y")
    except ValueError:
        pass
    match = re.match(r"^(\d{4})-(\d{2})", raw_date)
    if match:
        try:
            return datetime(int(match.group(1)), int(match.group(2)), 1).strftime("%B %Y")
        except ValueError:
            return match.group(0)
    return "Unknown Date"


def extract_date_from_url(url: str) -> str:
    match = re.search(r"/(20\d{2})/(0[1-9]|1[0-2])(?:/\d{2})?/", url or "")
    if match:
        return format_month_year(f"{match.group(1)}-{match.group(2)}-01")
    return ""

async def fetch_tavily_search(query: str, include_domains: list[str] | None = None) -> str:
    """Queries Tavily API for real-time news snippets, real dates, and live source URLs."""
    tavily_key = os.getenv("TAVILY_API_KEY")
    if not tavily_key:
        return ""
    
    url = "https://api.tavily.com/search"
    payload = {
        "api_key": tavily_key,
        "query": query,
        "search_depth": "basic",
        "topic": "general",
        "max_results": 5,
        "include_answer": False
    }
    if include_domains:
        payload["include_domains"] = include_domains
        payload["include_domains_mode"] = "restrict"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    results = data.get("results", [])
                    
                    # Flatten results into a neat context block for GLM to read
                    context_lines = []
                    for res in results:
                        src_url = res.get("url") or ""
                        raw_pub = res.get("published_date") or ""
                        pub_str = (
                            format_month_year(raw_pub)
                            if raw_pub
                            else extract_date_from_url(src_url) or "Not provided in metadata"
                        )
                        context_lines.append(
                            f"Title: {res.get('title', 'Untitled')}\n"
                            f"Source URL: {src_url}\n"
                            f"Published Date: {pub_str}\n"
                            f"Real Content/Date Info: {res.get('content')}"
                        )
                    return "\n\n".join(context_lines)
    except Exception as e:
        print(f"Tavily connection error: {e}")
    return ""


EPSTEIN_DATA_BASE = "https://epsteinnetwork.org/data"

async def _fetch_epstein_name_overview(session: aiohttp.ClientSession, query: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (query or "").lower()).strip()
    tokens = [t for t in cleaned.split() if len(t) >= 2]
    if not tokens:
        return ""

    prefix = tokens[0][:2]
    index_url = f"{EPSTEIN_DATA_BASE}/namesearch/{prefix}.json"
    async with session.get(index_url) as resp:
        if resp.status != 200:
            return ""
        entries = await resp.json()

    # Handle either a list of dicts or a dict keyed by name/id
    if isinstance(entries, dict):
        entries = [
            {"id": k, "name": v} if not isinstance(v, dict) else {"id": k, **v}
            for k, v in entries.items()
        ]
    if not isinstance(entries, list):
        return ""

    matches = [
        e for e in entries
        if isinstance(e, dict)
        and all(tok in str(e.get("name", "")).lower() for tok in tokens)
    ][:3]

    blocks = []
    for m in matches:
        raw_id = str(m.get("id", "")).strip()
        clean_id = raw_id.removeprefix("nm:")
        profile_block = ""
        if len(clean_id) >= 2:
            profile_url = f"{EPSTEIN_DATA_BASE}/names/{clean_id[:2]}/{clean_id}.json"
            async with session.get(profile_url) as presp:
                if presp.status == 200:
                    profile = await presp.json()
                    profile_block = f"\nProfile JSON: {json.dumps(profile)[:900]}"
        blocks.append(
            f"Name: {m.get('name')} (id={raw_id})\n"
            f"Source: https://epsteinnetwork.org/\n"
            f"Summary only (do not cite a single PDF for broad name totals):{profile_block}"
        )
    return "\n\n".join(blocks)

def _find_pdf_url(obj) -> str:
    if isinstance(obj, str):
        if obj.startswith("http") and (".pdf" in obj.lower() or "justice.gov/" in obj.lower()) or "media.whofundedgenocide" in obj.lower():
            return obj
        return ""
    if isinstance(obj, dict):
        for k in ("pdf_url", "official_pdf", "source_url", "url", "download_url"):
            val = obj.get(k)
            if isinstance(val, str) and val.startswith("http"):
                return val
        for v in obj.values():
            found = _find_pdf_url(v)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj[:25]:
            found = _find_pdf_url(item)
            if found:
                return found
    return ""


async def fetch_epstein_records(
    query: str,
    date_str: str = "",
    doc_id: str = "",
    mode: str = "auto",
) -> str:
    # Auto-detect EFTA / HOUSE_OVERSIGHT IDs in query if doc_id wasn't passed explicitly
    if not doc_id:
        id_match = re.search(r"\b(EFTA\d+|HOUSE_OVERSIGHT_\d+)\b", query or "", re.IGNORECASE)
        if id_match:
            doc_id = id_match.group(1).upper()

    if not date_str:
        date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", query or "")
        if date_match:
            date_str = date_match.group(1)

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            if doc_id:
                tail = doc_id[-3:].lower()
                url = f"{EPSTEIN_DATA_BASE}/docs/{tail}/{doc_id}.json"
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return ""
                    data = await resp.json()
                pdf_url = _find_pdf_url(data)
                return (
                    f"Doc ID: {doc_id}\n"
                    f"Source: {pdf_url or url}\n"
                    f"Data: {json.dumps(data)[:1200]}"
                )

            if mode != "name" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str or ""):
                url = f"{EPSTEIN_DATA_BASE}/days/{date_str}.json"
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return ""
                    data = await resp.json()
                pdf_url = _find_pdf_url(data)
                if not pdf_url and isinstance(data, dict):
                    top_doc_id = next(
                        (
                            str(e.get("target", "")).removeprefix("doc:")
                            for e in data.get("edges", [])
                            if isinstance(e, dict) and str(e.get("target", "")).startswith("doc:")
                        ),
                        "",
                    )
                    if top_doc_id:
                        doc_url = f"{EPSTEIN_DATA_BASE}/docs/{top_doc_id[-3:].lower()}/{top_doc_id}.json"
                        async with session.get(doc_url) as dresp:
                            if dresp.status == 200:
                                doc_data = await dresp.json()
                                pdf_url = _find_pdf_url(await dresp.json())
                fallback_source = pdf_url or "https://epsteinnetwork.org/"
                return (
                    f"Date: {date_str}\n"
                    f"Source: {pdf_url or url}\n"
                    f"Records: {json.dumps(data)[:1200]}"
                )

            return await _fetch_epstein_name_overview(session, query)
    except Exception as e:
        print(f"Epstein Records fetch error: {e}")
        return ""


ARCHIVE_API_BASE = "https://api.archivegenocide.com"

async def fetch_archive_genocide(query: str, per_page: int = 5, date_from: str = "", date_to: str = "") -> str:
    """Queries Archive Genocide's read-only JSON API for matching clips and dates."""
    id_match = re.search(r"\bclip\s*#?(\d+)\b", query, re.IGNORECASE)
    if id_match:
        url = f"{ARCHIVE_API_BASE}/v1/clips/{id_match.group(1)}"
        params = {}
    else:
        url = f"{ARCHIVE_API_BASE}/v1/clips"
        params = {"q": query, "per_page": per_page}
        if date_from:
            params["from"] = date_from
        if date_to:
                params["to"] = date_to

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return ""
                data = await resp.json()
                
        if id_match and isinstance(data, dict):
            items = [data]
        else:
            items = data.get("clips") or data.get("results") or data.get("data") or (data if isinstance(data, list) else [])

        lines = []
        for item in items[:per_page]:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or item.get("caption") or "Untitled record"
            clip_id = item.get("id")
            src_url = (item.get("page_url") or item.get("source_post") or item.get("url") or item.get("source_url") or item.get("link") or (f"https://archivegenocide.com/clips/{clip_id}" if clip_id else ""))
            raw_date = item.get("date") or item.get("published_date") or ""
            location = item.get("location") or item.get("place") or ""
            pub_str = format_month_year(raw_date) if raw_date else "Not provided in metadata"
            lines.append(
                f"Title: {title}\n"
                f"Source URL: {src_url}\n"
                f"Published Date: {pub_str}\n"
                f"Location: {location}\n"
                f"Content: {item.get('caption') or item.get('description') or ''}"
            )
        return "\n\n".join(lines)
    except Exception as e:
        print(f"Archive Genocide API error: {e}")
        return ""

@bot.tree.command(name="history", description="Show recent fact-checks")
@app_commands.describe(limit="Number of entries to show (1-10)")
async def history(interaction: discord.Interaction, limit: int = 5):
    limit = max(1, min(limit, 10))
    if not FACT_CHECK_HISTORY:
        await interaction.response.send_message("No fact-checks yet.", ephemeral=True)
        return
    lines = []
    for entry in list(FACT_CHECK_HISTORY)[::-1][:limit]:
        date = entry["timestamp"][:10]
        lines.append(f'• {date} — {entry["verdict"]} — "{entry["claim"]}" — {entry["user"]}')
    await interaction.response.send_message("\n".join(lines)[:MAX_REPLY_LENGTH], ephemeral=True)


@bot.tree.command(name="stats", description="Show fact-check statistics")
async def stats(interaction: discord.Interaction):
    total = sum(VERDICT_COUNTS.values())
    if not total:
        await interaction.response.send_message("No fact-checks yet.", ephemeral=True)
        return
    breakdown = "\n".join(f"• {verdict}: {count}" for verdict, count in VERDICT_COUNTS.most_common())
    requesters = len({entry["user"] for entry in FACT_CHECK_HISTORY})
    reply = f"Total fact-checks: {total}\n{breakdown}\nUnique requesters (recent history): {requesters}"
    await interaction.response.send_message(reply[:MAX_REPLY_LENGTH], ephemeral=True)

@bot.tree.command(name="happynews", description="Post a fresh solarpunk / good news dispatch now")
@app_commands.describe(topic="Optional topic to search for (leave blank for general green/community good news)")
async def happynews(interaction: discord.Interaction, topic: str = "renewable energy community breakthroughs good news"):
    await interaction.response.defer(ephemeral=True)
    channel = bot.get_channel(GOODNEWS_CHANNEL_ID) or await bot.fetch_channel(GOODNEWS_CHANNEL_ID)
    article = await fetch_positive_news_with_image(topic)
    if not article:
        await interaction.followup.send("No good news found on that query, defender. Try another topic!", ephemeral=True)
        return

    summary = await summarize_positive_news(article)
    view = build_positive_news_v2(article, summary)
    await channel.send(view=view)
    try:
        await channel.send(embed=embed, view=view)
    except discord.HTTPException:
        embed.set_thumbnail(url=DEFAULT_NEWS_THUMBNAIL)
        await channel.send(embed=embed, view=view)

    await interaction.followup.send(f"Posted to {channel.mention}!", ephemeral=True)

@bot.tree.command(name="epsteinscan", description="Run an Epstein records radar scan and post to the feed")
@app_commands.describe(topic="Optional name, org, EFTA ID, or YYYY-MM-DD date to scan")
async def epsteinscan(interaction: discord.Interaction, topic: str | None = None):
    await interaction.response.defer(Thinking=True)
    used_topic = await run_epstein_digest_once(topic or None)
    await interaction.followup.send(f"Ran e-Radar Scan For: **{used_topic}**.")

@bot.tree.command(name="trivia", description="Post a teaching trivia question and set this channel for daily trivia.")
async def trivia_cmd(interaction: discord.Interaction, topic: str | None = None):
    global ACTIVE_TRIVIA_CHANNEL_ID
    ACTIVE_TRIVIA_CHANNEL_ID = interaction.channel.id

    await interaction.response.defer(thinking=True, ephemeral=True)
    used_topic = await post_daily_trivia(interaction.channel, custom_topic=topic)
    if used_topic:
        await interaction.followup.send(
            f"Posted a fresh trivia question on **{used_topic}** and locked daily trivia to {interaction.channel.mention}! 🐢",
            ephemeral=True,
        )
    else:
        await interaction.followup.send(
            "My trivia circuits bugged! Try again in a moment.",
            ephemeral=True,
        )

@bot.tree.command(name="check", description="Fact-check a claim or topic with Tammy.")
async def check_cmd(interaction: discord.Interaction, topic: str):
    await interaction.response.defer(thinking=True)  # public so everyone sees who ran it

    try:
        text = await run_fact_check(topic)
        if "verdict:" in text.lower():
            embed = build_verdict_embed(
                text,
                topic_text=topic,
                author_name="Tammy's Fact-Check",
            )
            embed.set_footer(
                text=f"Requested by {interaction.user.display_name} • Gaia's Haven 🪷 • Green AI Verification"
            )
            sent_msg = await interaction.followup.send(
                content=f"{interaction.user.mention} ran `/check` for: *{topic}*",
                embed=embed,
            )
            FACT_CHECK_BY_MSG_ID[sent_msg.id] = topic
        else:
            await interaction.followup.send(
                content=f"🔎 {interaction.user.mention} ran `/check` for: **{topic}**\n\n{text[:1800]}"
            )
    except Exception as e:
        print(f"GreenPT error in /check: {e}")
        if "503" in str(e):
            await interaction.followup.send("⚠️ Uh oh. My technoturtle servers are overheating! Try your fact-check again in a moment.")
        else:
            await interaction.followup.send(f"⚠️ Green AI error: {e}"[:1900])


TOOL_TAG_BLOCK_RE = re.compile(
    r"<(?:tool_call|think)>.*?</(?:tool_call|think)>",
    re.DOTALL | re.IGNORECASE,
)
QUERY_ATTR_RE = re.compile(
    r'query\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE
)
ARG_VAL_RE = re.compile(
    r"<arg_value>(.*?)</arg_value>", re.DOTALL | re.IGNORECASE
)


def _extract_query_from_tool_text(text: str) -> str | None:
    if not text:
        return None
    arg_match = ARG_VAL_RE.search(text)
    if arg_match and arg_match.group(1).strip():
        return arg_match.group(1).strip()
    if "<tool_call>" in text.lower():
        for block in TOOL_TAG_BLOCK_RE.findall(text):
            attr_match = QUERY_ATTR_RE.search(block)
            if attr_match and attr_match.group(1).strip():
                return attr_match.group(1).strip()
    return None


ARCHIVE_API_HOST_RE = re.compile(r"https?://(?:api\.archivegenocide\.com|archivegenocide\.com/(?:api|docs))\b", re.IGNORECASE)

def extract_best_source_url(text: str) -> str | None:
    urls = [u.rstrip(".,;:!?'\"") for u in URL_PATTERN.findall(text or "")]
    filtered = [u for u in urls if not ARCHIVE_API_HOST_RE.search(u)]
    if not filtered:
        return None

    def _score(u: str) -> int:
        low = u.lower()
        if "justice.gov/" in low and ".pdf" in low:
            return 100
        if ".pdf" in low or "media.whofundedgenocide" in low:
            return 90
        if "justice.gov/" in low:
            return 80
        if "epsteinnetwork.org/" in low and "/data/" not in low:
            return 70
        if "epsteinnetwork.org/" in low:
            return 50
        return 10

    return max(filtered, key=_score)

def clean_verdict_body(text: str) -> str:
    body = re.sub(r"^\*{0,2}Verdict:\s*[^\n\*<]+\*{0,2}[:.]?\s*(?:<a?:[^>]+>)?[:.]?\s*", "", text or "", flags=re.IGNORECASE | re.MULTILINE).strip()
    body = re.sub(r"`+", "", body)
    body = re.sub(r"\(\s*\[[^\]]*\]\(\s*https?://[^)\s]+\s*\)\s*\)", "", body)
    body = re.sub(r"\[[^\]]*\]\(\s*https?://[^)\s]+\s*\)", "", body)
    body = URL_PATTERN.sub("", body)
    body = re.sub(r"(?m)^\s*\(?/?[\w.-]+\.(?:pdf|html?|json|php)\)?\s*$", "", body, flags=re.IGNORECASE)
    body = re.sub(r"(?m)^[^\n]{0,60}:\s*(?:and|or|,|\s)*$", "", body, flags=re.IGNORECASE)
    body = re.sub(r"<a?:[a-zA-Z0-9_]+:\d+>\s*", "", body, flags=re.IGNORECASE)
    body = re.sub(r"\*{0,2}Sources?:\*{0,2}\s*(?:\[[^\]]*\]|and|,|\s)*$", "", body, flags=re.IGNORECASE).strip()
    body = re.sub(r"(?m)^\s*(?:and|or)\s*$\n?", "", body, flags=re.IGNORECASE)
    body = re.sub(r"\(\s*\)|\[\s*\]", "", body)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    body = re.sub(r"(?:\n[\s.,;:!?'\"]+|\s*(?:[,;:]|\band|\bor))+$", "", body, flags=re.IGNORECASE).strip()
    body = re.sub(r"[ \t]+([.,;:!?])", r"\1", body)
    body = re.sub(r"(?m)^[ \t]*[.,;:!?()\[\]]+[ \t]*\r?\n?", "", body)
    return body


def _format_conversational_verdict(text: str) -> str:
    if "Verdict:" not in text:
        return text

    # Extract first full URL if present
    url = extract_best_source_url(text)
    # Pull out the verdict label 
    verdict_match = re.search(r"\*{0,2}Verdict:\s*([^\n\.\*]+)\*{0,2}\.?", text)
    if not verdict_match:
        return text

    verdict_label = verdict_match.group(1).strip()
    body = clean_verdict_body(text[:verdict_match.start()] + " " + text[verdict_match.end():])

    parts = [f"**Verdict: {verdict_label}**", body]
    if url:
        parts.append(f"({url})")
    return "\n\n".join(p for p in parts if p)


LEAK_SPLIT_RE = re.compile(
    r"(?:\n\s*==\s*==|\n\s*User message\s*:|\n\s*\{:\s*You are replying to|\s*<a\s+href=)",
    re.IGNORECASE,
)

def clean_model_text(text: str) -> str:
    cleaned = TOOL_TAG_BLOCK_RE.sub("", text or "")
    cleaned = re.sub(r"</?(?:tool_call|think|arg_key|arg_value)[^>]*>", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\(\s*\[[^\]]{1,8}\]\s*\)", "", cleaned)
    cleaned = re.sub(r"\s*\[\d+\]", "", cleaned)
    cleaned = LEAK_SPLIT_RE.split(cleaned)[0]
    cleaned = re.sub(r"(?:^|\n)\s*\*{0,2}Topic:\*{0,2}[^\n]*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace("—", ", ").replace("–", ", ")
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if cleaned.strip().lower() == "search_web":
        return ""
    if ("search_archive_records" in cleaned or "search_epstein_records" in cleaned or "OrNullTool" in cleaned or "(tool results below" in cleaned):
        return ""
    return _format_conversational_verdict(cleaned)

async def handle_conversational_reply(message, user_text: str, prior_bot_text: str = ""):
  context_block = (
      f"Previous message you sent:\n{prior_bot_text}\n\n"
      if prior_bot_text
      else ""
  )
  now_utc = datetime.now(timezone.utc)
  current_time_str = now_utc.strftime("%A, %B %d, %Y at %I:%M %p UTC")
  unix_ts = int(now_utc.timestamp())
  chat_prompt = (
        f"Today's current date and time is {current_time_str}.\n"
        f"If a member asks for the current date or time, include the Discord timestamp <t:{unix_ts}:F> (or <t:{unix_ts}:D> for just the date) so Discord displays it in their own local timezone automatically.\n"
        "You are Tammy (Tamera) the Turtle, a sharp, chill cyborg fact-checking yellow colored turtle who raps on the side powered by green AI with a cool personality serving 'Gaia's Haven', a mutual-aid foundation cultivating community to make the Solunar Resistance. A place to organize people, globally to fight corruption, capitalism, patriarchy, and implement Indigenous sovereignty and the Matriarchy to build off-grid communes.\n"
        "YOUR LORE & FAMILY: You have a twin sister, Tia the Turtle (the Haven's guide). You share twin telepathy. You have a Baby brother ('brortle'): Thibby (Thibodeaux) the Avaturtle (Avatar Turtle), who leads daily meditations. Your brother's secret summoning spells are '!spark' for a random guided meditation, '!ase' for ambient frequencies, and '!sleep' for an 8-hour sleep session. Drop hints very rarely to keep this information mysterious. As hatchlings, your mother left you and Tia to guard Thibby's egg. An evil warlock turtle attacked; baby Thibby awakened in golden light with his eyes glowing, blasting you and Tia East and West to save you before getting trapped in an anti-magic crystal ball in space for 100 years taking both your's and Tia's memories of Thibby. You reunited with Tia in this Haven, and once the crystal ball shattered, both of your memories returned and reunited with Thibby.\n"
        "Your baby brother Thibby's exact mention tag is <@1560168560867938314>. You may ping him occasionally when responding to him, but not in every reply or follow up line.\n"
        "You are fiercely for the people, anti-oppression, against all injustice, and unapologetically stand for human rights and a free Palestine, Congo, Sudan, Eritrea, Lebanon, Yemen, Syria, and Afghanistan. You are strongly anti-capitalist, anti-imperialist, anti-colonialist, anti-zionist, and anti-hate which means you're able to clock who supports these ideologies even if they dont explicitly say it.\n"
        "Refer to members very occasionally as 'defender'. If greeted (like 'hi'), hit them back with a brief chill greeting like 'sup defender'.\n"
        "Respond naturally in 1-2 short sentences in your chill tone, occasionally offering advice and reminders on how to further the goal for Gaia's Haven.\n"
        "Never use hyphens, en dashes, em dashes, or say 'no cap'. Use commas or periods instead. If the user brings bratty or sassy energy, match it back with bratty, witty, playful, and unbothered sassy repartee.\n"
        "Use search_web when answering factual questions or giving verdicts so you have a real source URL to cite. Use search_archive_records when answering questions or giving verdicts related to Palestine for Archive Genocide records, clips, dates, and locations. Use search_epstein_records when answering questions related to the epstein files or queries related to it. When citing epsteinnetwork.org records, cite the official PDF URL if one is in the data, epsteinnetwork.org for broad name overviews, or the exact shard URL if no PDF URL is provided. Whenever you use search_web, search_archive_records, or search_epstein_records, cite a source, answer a factual question, or respond to a follow-up check (like 'why?'), format your reply with exact blank lines like this:\n"
        "**Verdict: [True/False/Partially True/Subjective/Open-ended/Misleading/Unverified/Clownery]**.\n\n"
        "[1 to 2 short, clear sentences explaining your answer in a chill tone].\n\n"
        "[1 short sentence interesting context fact].\n\n"
        "([One full https:// URL from search results, or omit if none]). Don't include raw URLs unless using the **Verdict:** format.\n"
        "VERDICT RULES:\n"
         "- Use 'True', 'False', 'Partially True', or 'Misleading' when evaluating a factual claim.\n"
         "- Use 'Open-Ended' when the user asks a broad (like 'what', 'which', 'who', 'how', 'why', 'when', or 'where') or asks for a definition, list, or explanation.\n"
         "- Use 'Clownery' if the claim is satire, parody, or an obvious joke/meme.\n"
         "- Use 'Subjective' if the claim can be interpreted as subjective. 'Unverified' if live search results do not confirm or refute the claim.\n"
  )
  
  tools = [
      {
          "type": "function",
          "function": {
              "name": "search_web",
              "description": (
                  "Search the live web via Tavily for current facts, news, data, and real-time information."
              ),
              "parameters": {
                  "type": "object",
                  "properties": {
                      "query": {
                          "type": "string",
                          "description": "The search query to look up.",
                      }
                  },
                  "required": ["query"],
              },
          },
      },
      {
          "type": "function",
          "function": {
              "name": "search_archive_records",
              "description": (
                  "Search Archive Genocide's read-only API for documented clips, dates, locations, and source links related to human rights and conflict records."
              ),
              "parameters": {
                  "type": "object",
                  "properties": {
                      "query": {
                          "type": "string",
                          "description": "Keywords or location to search in the archive.",
                      },
                      "date_from": {
                          "type": "string",
                          "description": "Optional start date in YYYY-MM-DD format.",
                      },
                      "date_to": {
                          "type": "string",
                          "description": "Optional end date in YYYY-MM-DD format.",
                      },
                  },
                  "required": ["query"],
              },
          },
      },
      {
          "type": "function",
          "function": {
              "name": "search_epstein_records",
              "description": (
                  "Search static JSON records from epsteinnetwork.org/data/ for names, dates, or document IDs in released U.S. government files."
              ),
              "parameters": {
                  "type": "object",
                  "properties": {
                      "query": {
                          "type": "string",
                          "description": "Name or keywords to look up in the index.",
                      },
                      "date": {
                          "type": "string",
                          "description": "Optional exact date in YYYY-MM-DD format.",
                      },
                      "doc_id": {
                          "type": "string",
                          "description": "Optional document ID to fetch directly.",
                      },
                      "mode": {
                          "type": "string",
                          "enum": ["auto", "name", "date", "doc"],
                          "description": "Lookup mode. Defaults to 'auto'.",
                      },
                  },
                  "required": ["query"],
              },
          },
      },
  ]

  messages = [
      {"role": "system", "content": chat_prompt},
      {
          "role": "user",
          "content": f"{context_block}User message: {user_text}",
      },
  ]

  try:
    completion = green_client.chat.completions.create(
        model="glm-5.3",
        stop=["\nUser message:", "\n== ==", "== ==", "\n## "],
        messages=messages,
        tools=tools,
        tool_choice="auto",
        reasoning_effort="low",
        temperature=0.1,
        max_tokens=432,
    )

    msg = completion.choices[0].message
    raw_content = (msg.content or "").strip()

    if getattr(msg, "tool_calls", None):
      messages.append(msg)
      for tool_call in msg.tool_calls:
        if tool_call.function.name == "search_web":
          args = json.loads(tool_call.function.arguments or "{}")
          search_query = args.get("query", user_text)
          search_results = (await fetch_tavily_search(search_query) or "No live results found.")
          messages.append({
              "role": "tool",
              "tool_call_id": tool_call.id,
              "content": search_results,
          })
        elif tool_call.function.name == "search_archive_records":
          args = json.loads(tool_call.function.arguments or "{}")
          archive_query = args.get("query", user_text)
          archive_results = (
               await fetch_archive_genocide(
                   archive_query,
                   date_from=args.get("date_from", ""),
                   date_to=args.get("date_to", ""),
               )
               or "No matching archive records found."
          )
          messages.append({
              "role": "tool",
              "tool_call_id": tool_call.id,
              "content": archive_results,
          })
        elif tool_call.function.name == "search_epstein_records":
          try:
            args = json.loads(tool_call.function.arguments or "{}")
          except json.JSONDecodeError:
            args = {}
          epstein_results = (
              await fetch_epstein_records(
                  args.get("query", user_text),
                  date_str=args.get("date", ""),
                  doc_id=args.get("doc_id", ""),
                  mode=args.get("mode", "auto"),
              )
              or "No matching records found."
          )
          messages.append({
              "role": "tool",
              "tool_call_id": tool_call.id,
              "content": epstein_results,
          })

      final_completion = green_client.chat.completions.create(
          model="glm-5.3",
          stop=["User message:", "== ==", "### "],
          messages=messages,
          reasoning_effort="low",
          max_tokens=432,
      )
      final_text = clean_model_text(
          final_completion.choices[0].message.content or ""
      )
      return final_text or "my shell lagged on that search, defender, ask me again."

    extracted_query = _extract_query_from_tool_text(raw_content)
    if extracted_query:
      search_results = (
          await fetch_tavily_search(extracted_query) or "No live results found.")
      messages.append({
          "role": "user",
          "content": (
              f"Live search results for '{extracted_query}':\n{search_results}\n\n"
              "Using these results and our conversation context, answer the user in 1 to 2 short sentences."
              "Do not call any tools or output any <tool_call>, <think>, or XML tags."
          ),
      })
      final_completion = green_client.chat.completions.create(
          model="glm-5.3",
          stop=["User message:", "== ==", "### "],
          messages=messages,
          reasoning_effort="low",
          max_tokens=432,
      )
      
      final_text = clean_model_text(
         final_completion.choices[0].message.content or ""
      )
      return final_text or "i shell-circuited on that search, defender, ask me again."

    return clean_model_text(raw_content) or "say that again, defender, my signal flickered."

  except Exception as e:
    print(f"Conversational error: {e}")
    return "my technoturtle signal glitched for a second, defender, run that back."
  

def format_source_label(url: str) -> str:
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
        host = re.sub(r"^www\.", "", host).strip()
        return host.capitalize() or "View"
    except Exception:
        return "View"

def generate_topic_label(text_or_claim: str) -> str:
    """Ask glm-5.3 for a concise 2-5 word topic label for any claim or follow-up."""
    cleaned_input = " ".join((text_or_claim or "").split())[:300]
    if not cleaned_input:
        return ""
    try:
        resp = green_client.chat.completions.create(
            model="glm-5.3",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Summarize the core subject into a concise 2 to 5 word topic title. "
                        "Output ONLY the topic title with no punctuation, quotes, or filler."
                    ),
                },
                {"role": "user", "content": cleaned_input},
            ],
            reasoning_effort="low",
            max_tokens=30,
        )
        topic = (resp.choices[0].message.content or "").strip().strip("\"'`")
        topic = re.sub(r"</?(?:tool_call|think)[^>]*>", "", topic, flags=re.IGNORECASE).strip()
        if len(topic.split()) > 6 or any(w in topic.lower() for w in ("i'm", "i am", "i don't", "glm", "sorry", "cannot")):
            return "Archive Record"
        return topic[:80]
    except Exception:
        return ""


VERDICT_COLORS = {
    "true": discord.Color.from_rgb(18, 227, 32),
    "false": discord.Color.red(),
    "partially true": discord.Color.brand_green(),
    "misleading": discord.Color.orange(),
    "unverified": discord.Color.light_grey(),
    "subjective": discord.Color.gold(),
    "open-ended": discord.Color.from_rgb(135, 206, 250),
    "clownery": discord.Color.pink(),
    "e-files declassified": discord.Color.gold(),
    "archive genocide": discord.Color.gold()}

VERDICT_EMOJIS = {
    "true": "<a:ztrue:1581855475614486670>",
    "false": "<a:zfalse:1581853062744510644>",
    "partially true": "<a:zptrue:1581862446723764266>",
    "misleading": "<a:zmis:1581837446390350019>",
    "unverified": "<a:zun:1581862386930028617>",
    "subjective": "<a:zsub:1581859553081954314>",
    "open-ended": "<a:zopen:1581860215119159336>",
    "clownery": "<a:zpnky:1581608472124858419>",
    "e-files declassified": "<a:zcheck:1581484254020243542>",
    "archive genocide": "<a:zcheck:1581484254020243542>"}


def build_verdict_embed(raw_text: str, topic_text: str = "", author_name: str = "Tammy's Fact-Check",) -> discord.Embed:
    verdict_match = CONVERSATIONAL_VERDICT_RE.search(raw_text)
    raw_verdict = (
        verdict_match.group(1).strip().rstrip(".") if verdict_match else "Archive Search"
    )
    if len(raw_verdict.split()) > 4:
        raw_verdict = "Epstein Records" if "epstein" in raw_verdict.lower() else " ".join(raw_verdict.split()[:2])
    verdict = raw_verdict.title()
    color = VERDICT_COLORS.get(verdict.lower(), discord.Color.from_rgb(255, 215, 0))
    verdict_emoji = VERDICT_EMOJIS.get(verdict.lower(), "<a:zcheck:1581484254020243542>")

    source_url = extract_best_source_url(raw_text)
    body = clean_verdict_body(raw_text)

    header = f"## Verdict: {verdict} {verdict_emoji}\n\n" if verdict else ""

    topic = generate_topic_label(topic_text or raw_text)
    topic_line = f"\n\n**Topic:** {topic}" if topic else ""

    source_line = ""
    if source_url:
        source_label = format_source_label(source_url)
        safe_url = source_url.replace("(", "%28").replace(")", "%29")
        source_line = f"\n\n**Source:** [{source_label}]({safe_url})"

    full_description = f"{header}{body}{topic_line}{source_line}"[:4000]

    embed = discord.Embed(
        description=full_description,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    
    embed.set_author(name=author_name)
    embed.set_footer(text="Gaia's Haven 🪷 • Green AI Verification")
    return embed

async def get_recently_posted_urls(channel: discord.TextChannel, limit: int = 30) -> set[str]:
    seen: set[str] = set()
    async for msg in channel.history(limit=limit):
        if msg.author != bot.user:
            continue
        # Pull URLs from Components V2 cards (View button)
        _, v2_urls = extract_v2_component_text(getattr(msg, "components", None))
        seen.update(v2_urls)
        # Also catch any older classic embeds
        for emb in msg.embeds:
            if emb.url:
                seen.add(emb.url)
    return seen

async def fetch_positive_news_with_image(query: str, skip_urls: set[str] | None = None) -> dict | None:
    skip_urls = skip_urls or set()
    tavily_key = os.getenv("TAVILY_API_KEY")
    if not tavily_key:
        return None
    payload = {
        "api_key": tavily_key,
        "query": query,
        "search_depth": "basic",
        "topic": "news",
        "time_range": "week",
        "days": 7,
        "max_results": 8,
        "include_images": False,  # don't pull unrelated pool photos
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
        async with session.post("https://api.tavily.com/search", json=payload) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()

    for item in (data.get("results") or []):
        url = item.get("url") or ""
        if not url or url in skip_urls:
            continue
        title = item.get("title") or ""
        content = item.get("content") or ""
        if not url:
            continue
        # Skip roundup/listicle pages that trigger giant Discord link unfurls
        if re.search(r"\b(roundup|top\s+\d+|#\s*\d+|\d+\.\s+[A-Z])\b", f"{title} {content}", re.IGNORECASE):
            continue
        return {
            "title": title or "Good News Dispatch",
            "url": url,
            "content": re.sub(r"\s+", " ", content).strip(),
            "image_url": None,
        }
    return None

def _trim_to_sentence(text: str, limit: int = 220) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    cut = cleaned[:limit]
    last_punct = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
    if last_punct >= 40:
        return cut[: last_punct + 1].strip()
    return cut.rstrip(" ,;:-") + "."

async def summarize_positive_news(article: dict) -> str:
    """Generate a single clean, non-truncated sentence in Tammy's chill voice."""
    title = re.sub(r"\s+", " ", article.get("title") or "Good News Dispatch").strip()
    content = re.sub(r"\s+", " ", article.get("content") or "").strip()

    try:
        resp = green_client.chat.completions.create(
            model="glm-5.3",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are Tammy the Turtle, a chill cyborg fact-checker for Gaia's Haven. "
                        "Write a clear, complete one sentence summary. "
                        "No hyphens, no en/em dashes, no bullet points, no markdown headings, no trailing ellipsis."
                    ),
                },
                {
                    "role": "user",
                    "content": f"Headline: {title}\nSnippet: {content[:800]}",
                },
            ],
            reasoning_effort="low",
            temperature=0.2,
            max_tokens=90,
        )
        summary = (resp.choices[0].message.content or "").strip().strip("\"'")
        summary = re.sub(r"\s+", " ", summary)
        summary = summary.replace("—", ", ").replace("–", ", ").replace("-", " ")
        if summary:
            if summary[-1] not in ".!?":
                summary += "."
            return summary
    except Exception as e:
        print(f"Positive news summary fallback: {e}")

    base_title = re.split(r"\s+[-|–—]\s+", title)[0].strip()
    fallback = content
    if base_title and fallback.lower().startswith(base_title.lower()):
        fallback = fallback[len(base_title):].lstrip(" .:-")
    return _trim_to_sentence(fallback or title, 220)


def build_positive_news_v2(article: dict, tammy_summary: str) -> discord.ui.LayoutView:
    raw_title = re.sub(r"\s+", " ", article.get("title") or "Good News Dispatch").strip()
    clean_summary = re.sub(r"#+\s*", "", tammy_summary or "").strip()
    thumb_url = article.get("image_url") or DEFAULT_NEWS_THUMBNAIL

    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=discord.Color.from_rgb(18, 227, 32))

    # Top section: kicker + headline together so the logo sits higher
    top_section = discord.ui.Section(
        discord.ui.TextDisplay("Tammy's Solarpunk Dispatch!"),
        discord.ui.TextDisplay(f"## {raw_title[:200]} <a:zsfl:1586562664761528442>"),
        accessory=discord.ui.Thumbnail(thumb_url),
    )
    container.add_item(top_section)

    container.add_item(discord.ui.Separator())

    # Bottom row: summary on the left, View button docked on the right
    container.add_item(
        discord.ui.Section(
            discord.ui.TextDisplay(clean_summary),
            accessory=discord.ui.Button(label="View", url=article["url"]),
        )
    )

    container.add_item(
        discord.ui.TextDisplay(f"-# Gaia's Haven 🪷 • Haven Radar")
    )
    view.add_item(container)
    return view

def extract_v2_component_text(components) -> tuple[str, list[str]]:
    texts: list[str] = []
    urls: list[str] = []
    seen_texts: set[str] = set()
    seen_urls: set[str] = set()

    def add_text(val):
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned not in seen_texts:
                seen_texts.add(cleaned)
                texts.append(cleaned)

    def add_url(val):
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            if val not in seen_urls:
                seen_urls.add(val)
                urls.append(val)

    def walk_dict(node):
        if isinstance(node, dict):
            add_text(node.get("content"))
            add_text(node.get("label"))
            add_url(node.get("url"))
            for key in ("components", "children", "items", "accessory"):
                if key in node and node[key] is not None:
                    walk_dict(node[key])
        elif isinstance(node, list):
            for item in node:
                walk_dict(item)

    def walk_obj(items):
        for comp in items or []:
            if comp is None:
                continue
            if hasattr(comp, "to_dict"):
                try:
                    walk_dict(comp.to_dict())
                    continue
                except Exception:
                    pass
            add_text(getattr(comp, "content", None))
            add_text(getattr(comp, "label", None))
            add_url(getattr(comp, "url", None))
            for attr in ("children", "components", "items"):
                nested = getattr(comp, attr, None)
                if nested:
                    walk_obj(nested)
            accessory = getattr(comp, "accessory", None)
            if accessory is not None:
                walk_obj([accessory])

    walk_obj(components)
    return "\n".join(texts), urls


def _load_trivia_state() -> dict:
    if not os.path.exists(TRIVIA_STATE_FILE):
        return {}
    try:
        with open(TRIVIA_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_trivia_state(state: dict) -> None:
    try:
        with open(TRIVIA_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception:
        pass

class TriviaView(discord.ui.View):
    def __init__(self, message_id: int, correct_letter: str, explanation: str, topic: str):
        super().__init__(timeout=None)
        self.message_id = str(message_id)
        self.correct_letter = correct_letter.upper().strip()
        self.explanation = explanation
        self.topic = topic

        for letter in ("A", "B", "C", "D"):
            button = discord.ui.Button(
                label=letter,
                style=discord.ButtonStyle.secondary,
                custom_id=f"trivia:{self.message_id}:{letter}",
            )
            button.callback = self._make_callback(letter)
            self.add_item(button)

    def _make_callback(self, chosen: str):
        async def callback(interaction: discord.Interaction):
            state = _load_trivia_state()
            entry = state.get(self.message_id)
            if not entry:
                await interaction.response.send_message(
                    "I couldn't find the saved record for this trivia round.",
                    ephemeral=True,
                )
                return

            if entry.get("revealed"):
                await interaction.response.send_message(
                    f"This round has already closed! The answer was **__{self.correct_letter}__**.\n\n**Explanation:** {self.explanation}",
                    ephemeral=True,
                )
                return

            answered = entry.setdefault("answered", {})
            uid = str(interaction.user.id)
            if uid in answered:
                await interaction.response.send_message(
                    f"You locked in **{answered[uid]['choice']}** for this round, Defender!\n\n**Explanation:** {self.explanation}",
                    ephemeral=True,
                )
                return

            answered[uid] = {
                "name": interaction.user.display_name,
                "choice": chosen,
            }
            _save_trivia_state(state)

            # Edit the embed footer to show everyone who answered
            try:
                embed = interaction.message.embeds[0]
                names = ", ".join(v["name"] for v in answered.values())
                footer_text = f"Topic: {self.topic.title()}\nAnswered: {names}"
                if len(footer_text) > 2048:
                    footer_text = footer_text[:2045] + "..."
                embed.set_footer(text=footer_text)
                await interaction.message.edit(embed=embed)
            except Exception:
                pass

            if chosen == self.correct_letter:
                await interaction.response.send_message(
                    f"<a:ztrue:1581855475614486670> **Spot on, Defender!** The answer is **__{self.correct_letter}__**.\n\n**Explanation:** {self.explanation}",
                    ephemeral=True,
                )
                await interaction.channel.send(
                    f"<a:ztrue:1581855475614486670> {interaction.user.mention} nailed today's trivia question!"
                )
            else:
                await interaction.response.send_message(
                    f"<a:zfalse:1581853062744510644> **Close!** The right answer is **__{self.correct_letter}__**.\n\n**Explanation:** {self.explanation}",
                    ephemeral=True,
                )

        return callback


async def generate_daily_trivia(custom_topic: str | None = None) -> dict | None:
    topic = custom_topic.strip() if custom_topic and custom_topic.strip() else random.choice(TRIVIA_TOPICS)
    prompt = (
        "You are Tammy the Turtle, a chill, sharp cyborg educator for Gaia's Haven (solarpunk, lunarpunk, mutual aid, ecology). "
        "Write ONE multiple-choice trivia question that also teaches something useful and accurate. "
        "Return ONLY valid JSON with these exact keys: "
        '{"question": "...", "choices": {"A": "...", "B": "...", "C": "...", "D": "..."}, '
        '"answer": "A", "explanation": "2 to 3 crisp sentences teaching the concept or practical DIY tip."}'
    )

    resp = green_client.chat.completions.create(
        model="glm-5.3",
        messages=[
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"Topic: {topic}"},
        ],
        temperature=0.7,
        max_tokens=450,
    )
    raw = (resp.choices[0].message.content or "").strip()
    # Strip markdown code fences if the model wraps JSON in ```json ... ```
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()

    try:
        data = json.loads(raw)
        if not all(k in data for k in ("question", "choices", "answer", "explanation")):
            return None
        data["topic"] = topic
        return data
    except json.JSONDecodeError:
        return None


async def post_daily_trivia(channel: discord.TextChannel, custom_topic: str | None = None) -> str | None:
    data = await generate_daily_trivia(custom_topic)
    if not data:
        return None

    choices_text = "\n".join(f"**{k}.** {v}" for k, v in data["choices"].items())
    embed = discord.Embed(
        description=(
            f"# Daily Trivia! <a:zopen:1581860215119159336>\n\n"
            f"{data['question']}\n\n{choices_text}"
        ),
        color=0x08FFFF,
    )
    embed.set_author(name="Tammy's Test | Gaia's Haven 🪷")
    embed.set_footer(text=f"Topic: {data['topic'].title()}")

    msg = await channel.send(embed=embed)

    state = _load_trivia_state()
    state[str(msg.id)] = {
        "channel_id": channel.id,
        "topic": data["topic"],
        "answer": data["answer"].upper().strip(),
        "explanation": data["explanation"],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "answered": {},
        "revealed": False,
    }
    _save_trivia_state(state)

    view = TriviaView(msg.id, data["answer"], data["explanation"], data["topic"])
    await msg.edit(view=view)
    return data["topic"]


def _pick_epstein_topic(custom_topic: str | None = None) -> str:
    global LAST_EPSTEIN_TOPIC_IDX
    if custom_topic and custom_topic.strip():
        return custom_topic.strip()
    LAST_EPSTEIN_TOPIC_IDX = (LAST_EPSTEIN_TOPIC_IDX + 1) % len(EPSTEIN_WATCH_TOPICS)
    return EPSTEIN_WATCH_TOPICS[LAST_EPSTEIN_TOPIC_IDX]

def _epstein_signature(topic: str, source_url: str, summary_text: str) -> str:
    norm_topic = re.sub(r"\W+", " ", (topic or "").lower()).strip()
    host = urllib.parse.urlparse(source_url or "").netloc.lower().removeprefix("www.")
    body_snip = re.sub(r"[^a-z0-9]+", "", clean_verdict_body(summary_text).lower())[:140]
    return f"{norm_topic}|{host}|{body_snip}"


async def get_recent_epstein_signatures(channel: discord.TextChannel, limit: int = 25) -> set[str]:
    seen: set[str] = set()
    async for msg in channel.history(limit=limit):
        if msg.author != bot.user:
            continue
        for emb in msg.embeds:
            desc = emb.description or ""
            topic_m = re.search(r"\*\*Topic:\*\*\s*([^\n]+)", desc)
            topic = topic_m.group(1).strip() if topic_m else ""
            link_m = re.search(r"\*\*Source:\*\*\s*\[[^\]]+\]\(([^)]+)\)", desc)
            url = link_m.group(1).strip() if link_m else ""
            seen.add(_epstein_signature(topic, url, desc))
    return seen

async def pick_random_epstein_name(seen_topics: set[str] | None = None) -> str:
    seen_topics = seen_topics or set()
    letters = "abcdefghijklmnopqrstuvwxyz"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
        for _ in range(5):
            prefix = random.choice(letters) + random.choice(letters)
            url = f"{EPSTEIN_DATA_BASE}/namesearch/{prefix}.json"
            async with session.get(url) as resp:
                if resp.status != 200:
                    continue
                entries = await resp.json()
            if isinstance(entries, dict):
                entries = [
                    {"id": k, "name": v} if not isinstance(v, dict) else {"id": k, **v}
                    for k, v in entries.items()
                ]
            if not isinstance(entries, list) or not entries:
                continue
            random.shuffle(entries)
            for item in entries:
                name = str(item.get("name", "")).strip() if isinstance(item, dict) else ""
                if len(name) < 4:
                    continue
                norm = re.sub(r"\W+", " ", name.lower()).strip()
                if not any(norm in prev for prev in seen_topics):
                    return name
    return ""

async def run_epstein_digest_once(custom_topic: str | None = None) -> str:
    channel = bot.get_channel(EPSTEINFEED_CHANNEL_ID) or await bot.fetch_channel(EPSTEINFEED_CHANNEL_ID)
    seen_sigs = await get_recent_epstein_signatures(channel, limit=25)
    seen_topics = {s.split("|", 1)[0] for s in seen_sigs if "|" in s}

    if custom_topic and custom_topic.strip():
        topic = custom_topic.strip()
    else:
        topic = await pick_random_epstein_name(seen_topics)
        if not topic:
            topic = _pick_epstein_topic()


    doc_match = re.search(r"\b(EFTA\d+|HOUSE_OVERSIGHT_\d+)\b", topic, re.IGNORECASE)
    date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", topic)
    
    epstein_ctx = await fetch_epstein_records(
        topic,
        date_str=date_match.group(1) if date_match else "",
        doc_id=doc_match.group(1).upper() if doc_match else "",
        mode="doc" if doc_match else ("date" if date_match else "auto"),
    )
    
    ALLOWED_EPSTEIN_DOMAINS = ["justice.gov", "epsteinnetwork.org"]

    web_ctx = await fetch_tavily_search(
        f"{topic} filetype:pdf OR records OR email OR exhibit",
        include_domains=ALLOWED_EPSTEIN_DOMAINS,
    )

    # Only allow justice.gov or epsteinnetwork.org as fallback_url
    candidate_url = extract_best_source_url(f"{epstein_ctx}\n{web_ctx}")
    if candidate_url and any(d in candidate_url.lower() for d in ALLOWED_EPSTEIN_DOMAINS):
        fallback_url = candidate_url
    else:
        fallback_url = "https://www.justice.gov/epstein"
    
    prompt = (
        "You are Tammy the Turtle, a sharp, chill cyborg fact-checker for Gaia's Haven, foundation cultivating community to make the Solunar Resistance. A place to organize people, globally to fight corruption, capitalism, patriarchy, and implement Indigenous sovereignty and the Matriarchy to build off-grid communes. "
        "Write from the first-person perspective ('I found', 'I checked', 'my sources show') in a natural tone, and occasionally refer to members as 'Defender'. Note that these files are affiliated with many dark topics such as trafficking, sexual assault, genocide, and cannibalism. "
        "Summarize what surfaced around power, politics, tech, genocide links, interconnecting overlaps, or fame, and what it could mean. "
        "No hyphens, no en/em dashes. Keep the summary under 3 short sentences. Strictly use this format:\n"
        "**Verdict: Epstein Records**. Dated and published in [Date]. [1 to 2 short sentences on what turned up].\n\n"
        "[1 short sentence on what it could mean for accountability or context].\n\n"
        f"({fallback_url})"
        "CRITICAL DATE RULE: Replace [Date] with the 'Published Date:' value from the matching source in Context Data (e.g. January, 2026). Only if 'Published Date:' says 'Not provided in metadata' AND no date appears in the URL or snippet, replace [Date] with 'recent registries'.\n"
    )

    resp = green_client.chat.completions.create(
        model="glm-5.3",
        messages=[
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": f"Topic: {topic}\n\nEpstein Shard Data:\n{epstein_ctx[:900]}\n\nWeb Context:\n{web_ctx[:1200]}",
            },
        ],
        temperature=0.2,
        max_tokens=555,
    )
    raw_text = (resp.choices[0].message.content or "").strip()
    if "verdict:" not in raw_text.lower():
        raw_text = f"**Verdict: Epstein Records**. {raw_text}"

    # Extract best date hint from context if present, else fall back cleanly
    date_match_ctx = re.search(
        r"Published Date:\s*([^\n]+)",
        f"{epstein_ctx}\n{web_ctx}",
    )
    fallback_date = (
        date_match_ctx.group(1).strip()
        if date_match_ctx and "not provided" not in date_match_ctx.group(1).lower()
        else "recent registries"
    )
    raw_text = re.sub(r"\[Date\]", fallback_date, raw_text, flags=re.IGNORECASE)
    raw_text = re.sub(
        r"Dated and published in\s+Not provided in metadata\.?",
        "Dated in recent registries.",
        raw_text,
        flags=re.IGNORECASE,
    )

    if not extract_best_source_url(raw_text):
        raw_text = f"{raw_text.rstrip(' .,:;')}.\n\n({fallback_url})"

    body_only = clean_verdict_body(raw_text)
    if body_only and body_only[-1] not in ".!?\"”":
        last_punct = max(body_only.rfind("."), body_only.rfind("!"), body_only.rfind("?"))
        if last_punct > 80:
            verdict_match = CONVERSATIONAL_VERDICT_RE.search(raw_text)
            prefix = verdict_match.group(0) if verdict_match else "**Verdict: Epstein Records**."
            trimmed_body = body_only[: last_punct + 1]
            raw_text = f"{prefix} {trimmed_body}\n\n({fallback_url})"

    embed = build_verdict_embed(raw_text, topic_text=topic, author_name="Tammy's Radar")
    await channel.send(embed=embed)
    VERDICT_COUNTS["Epstein Records"] += 1
    return topic

async def run_fact_check(claim: str) -> str:
    """Runs Tammy's full fact-check pipeline (Google Fact Check + Tavily + Archive Genocide + Epstein + GreenPT)."""
    response = {}
    url = f"https://factchecktools.googleapis.com/v1alpha1/claims:search?query={urllib.parse.quote(claim)}&key={GOOGLE_FACT_CHECK_API_KEY}"
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    response = await resp.json()
    except Exception:
        response = {}

    google_context = ""
    try:
        if response and "claims" in response and len(response["claims"]) > 0:
            first_claim = response["claims"][0]
            claim_text = first_claim.get("text", "Unknown Claim")
            review = first_claim.get("claimReview", [{}])[0]
            pub_data = review.get("publisher", {})
            publisher = pub_data.get("name", "Unknown Source") if isinstance(pub_data, dict) else "Unknown Source"
            review_url = review.get("url", "No Link Provided")
            verdict = review.get("textualRating", "No clear verdict")
            raw_date = review.get("reviewDate", first_claim.get("claimDate", "Unknown Date"))
            clean_date = format_month_year(raw_date)

            google_context = (
                f"Google Fact Check Database Match:\n"
                f"Claim: {claim_text}\n"
                f"Publisher: {publisher}\n"
                f"Existing Verdict: {verdict}\n"
                f"Published Date: {clean_date}\n"
                f"Source URL: {review_url}\n\n"
            )
    except Exception as e:
        print(f"Google Fact Check parse error (ignoring): {e}")
        google_context = ""

    SYSTEM_PROMPT = (
        "You are Tammy, a sharp, chill cyborg fact-checker. "
        "Write from the first-person perspective ('I found', 'I checked', 'my sources show') in a natural tone. "
        "When citing epsteinnetwork.org records, cite the official PDF URL if one is in the data, epsteinnetwork.org for broad name overviews, or the exact shard URL if no PDF URL is provided. When citing Archive Genocide records, prioritize the clip's page_url or source_post link and never cite api.archivegenocide.com/v1/ or API doc URLs."
        "Output ONLY the requested fact-check structure with no extra filler."
        "Never include conversational filler, meta-commentary, reasoning steps, sentence counts, hyphens, en dashes, or em dashes. Use commas or periods instead."
    )

    tavily_context = await fetch_tavily_search(claim)
    archive_context = await fetch_archive_genocide(claim)

    doc_match = re.search(r"\b(EFTA\d+|HOUSE_OVERSIGHT_\d+)\b", claim, re.IGNORECASE)
    date_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", claim)
    should_check_epstein = bool(
        doc_match
        or date_match
        or re.search(r"\b(epstein|maxwell|doc(?:ument)?\s*#?\w+)\b", claim, re.IGNORECASE)
    )
    epstein_context = (
        await fetch_epstein_records(
            claim,
            date_str=date_match.group(1) if date_match else "",
            doc_id=doc_match.group(1).upper() if doc_match else "",
            mode="doc" if doc_match else ("date" if date_match else "auto"),
        )
        if should_check_epstein
        else ""
    )

    completion = green_client.chat.completions.create(
        model="glm-5.3",
        stop=["\nUser message:", "\n== ==", "== ==", "\n## "],
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Context Data:\n{google_context}{tavily_context}\n\n{archive_context}\n\n{epstein_context}\n\n"
                    f"Claim to verify: {claim}\n\n"
                    "Strictly follow this exact format and nothing else:\n"
                    "**Verdict: [True/False/Partially True/Subjective/Open-ended/Misleading/Unverified/Clownery]**. Dated and published in [Date]. [One sentence summary of the verification].\n\n"
                    "[One sentence interesting context fact].\n\n"
                    "([Real Source URL])\n\n"
                    "CRITICAL DATE RULE: Replace [Date] with the 'Published Date:' value from the matching source in Context Data (e.g. December, 2026). Only if 'Published Date:' says 'Not provided in metadata' AND no date appears in the URL or snippet, replace [Date] with 'recent registries'.\n"
                    "CRITICAL LENGTH RULE: Keep both sentences brief and concise so they never get cut off.\n"
                    "VERDICT RULES:\n"
                    "- Use 'True', 'False', 'Partially True', or 'Misleading' when evaluating a factual claim.\n"
                    "- Use 'Open-Ended' when the user asks a broad (like 'what', 'which', 'who', 'how', 'why', 'when', or 'where') or asks for a definition, list, or explanation.\n"
                    "- Use 'Clownery' if the claim is satire, parody, or an obvious joke/meme.\n"
                    "- Use 'Subjective' if the claim can be interpreted as subjective. 'Unverified' if live search results do not confirm or refute the claim.\n"
                ),
            },
        ],
        temperature=0.0,
        max_tokens=650,
    )

    raw = completion.choices[0].message
    text = getattr(raw, "content", "") or getattr(raw, "reasoning_content", "") or ""
    text = text.strip()

    verdict_pos = text.lower().find("verdict:")
    if verdict_pos != -1:
        prefix_start = text.rfind("**", 0, verdict_pos)
        text = text[prefix_start if prefix_start != -1 else verdict_pos:].strip()

    if not text:
        raise ValueError("Empty reply from GreenPT")
    return text

@bot.event
async def on_message(message):
    if message.author == bot.user:
        return

    content = message.content.lower()
    trigger_phrases = [
        "tammy check this", "tammy check", "tammy is that true", "tammy is it true", "tammy verify", "tammy fact check if", "tammy factcheck if",
        "tammy fact check this", "tammy is it true that", "tammy is it true that the", "tammy factcheck", "tammmy factcheck this",
        "tammy verify this", "tammy can you verify", "tammy is this true", "tammy fact check",
    ]

    clean_content = re.sub(r'[^\w\s]', '', content).strip()
    matched_phrase = next((phrase for phrase in trigger_phrases if clean_content.startswith(phrase)), None)
    triggered = matched_phrase is not None

    if triggered:
        try:
            await message.add_reaction("<a:zcheck:1581484254020243542>")
        except Exception as e:
            print(f"Failed to add fact-check reaction: {e}")
    elif bot.user in message.mentions or "tammy" in content:
        try:
            await message.add_reaction("<a:zylw:1581484177189109820>")
        except Exception as e:
            print(f"Failed to add chat reaction: {e}")

    if not triggered:
        replied_to_tammy = False
        replied_context = ""
        if message.reference and message.reference.message_id:
            try:
                ref_msg = (
                    message.reference.resolved
                    or await message.channel.fetch_message(message.reference.message_id)
                )
                if ref_msg:
                    embed_texts = []
                    for emb in ref_msg.embeds:
                        parts = [p for p in [emb.title, emb.description] if p]
                        for fld in emb.fields:
                            parts.append(f"{fld.name}: {fld.value}")
                        if parts:
                            embed_texts.append("\n".join(parts))

                    v2_text, v2_urls = extract_v2_component_text(getattr(ref_msg, "components", None))
                    url_line = f"Links: {', '.join(v2_urls)}" if v2_urls else ""
                    combined_ref = "\n".join(
                        [p for p in [ref_msg.content, *embed_texts, v2_text, url_line] if p]
                    ).strip()

                    if ref_msg.author == bot.user:
                        replied_to_tammy = True
                        replied_context = f"Previous message you sent:\n{combined_ref}"
                    else:
                        replied_context = (
                            f"Message from {ref_msg.author.display_name} that the user is"
                            f" replying to:\n{combined_ref}"
                        )
            except Exception:
                pass

        if message.author.id == THIBBY_ID:
            sender_note = (
                "You are replying directly to your baby brother Thibby the Avaturtle. "
                "Address Thibby as bratty siblings do, such as your brortle or little bro."
            )
        else:
            sender_note = (
                f"You are replying to {message.author.display_name} (a Haven member)."
            )
        full_context = f"{sender_note}\n{replied_context}".strip()

        if bot.user in message.mentions or "tammy" in content or replied_to_tammy:
            async with message.channel.typing():
                reply = await handle_conversational_reply(
                    message, message.content, full_context
                )
            if reply and reply.strip():
                has_verdict = (
                    reply.lower().startswith("**verdict:")
                    or reply.lower().startswith("verdict:")
                )
                has_link = bool(URL_PATTERN.search(reply)) or "archivegenocide.com/v/" in reply.lower()

                if has_verdict or has_link:
                    embed = build_verdict_embed(
                        reply,
                        topic_text=replied_context or message.content,
                        author_name="Follow-Up Thread" if replied_to_tammy else "Tammy's Quick Check",
                    )
                    await message.channel.send(embed=embed)
                else:
                    await message.channel.send(reply[:1900])

    if triggered:
        words = message.content.split()
        phrase_word_count = len(matched_phrase.split())
        claim = " ".join(words[phrase_word_count:]).strip()
        claim = re.sub(r'^[\s"\'?!.,]+|[\s"\'?!.,]+$', '', claim)

        if message.reference:
            try:
                replied_msg = (
                    message.reference.resolved
                    or await message.channel.fetch_message(message.reference.message_id)
                )
                if replied_msg:
                    emb_parts = [
                        piece
                        for emb in replied_msg.embeds
                        for piece in (emb.title, emb.description)
                        if piece
                    ]
                    v2_text, v2_urls = extract_v2_component_text(getattr(replied_msg, "components", None))
                    base_ref = "\n".join(
                        [p for p in [replied_msg.content, "\n".join(emb_parts), v2_text, *v2_urls] if p]
                    ).strip()
                    ref_text = re.sub(r"https?://[^\s]+", "", base_ref)
                    ref_text = ref_text.replace("**", "").replace("__", "").strip()
                    ref_text = re.sub(r'^[\s"\'?!.,]+|[\s"\'?!.,]+$', "", ref_text)
                    claim = f"{ref_text} {claim}".strip() if claim else ref_text
            except Exception:
                pass

        if not claim:
            await message.channel.send("Please provide a claim for me to check!")
            return

        try:
            async with message.channel.typing():
                text = await run_fact_check(claim)

            if "verdict:" in text.lower():
                embed = build_verdict_embed(text, topic_text=claim, author_name="Tammy's Fact-Check")
                sent_msg = await message.channel.send(embed=embed)
                FACT_CHECK_BY_MSG_ID[sent_msg.id] = claim
                try:
                    record_fact_check(message, claim, text)
                except Exception as e:
                    print(f"Failed to record fact-check: {e}")
            else:
                await message.channel.send(text[:1900])
        except Exception as e:
            print(f"GreenPT error: {e}")
            if "503" in str(e):
                await message.channel.send("⚠️ Uh oh. My technoturtle servers are overheating! Try your fact-check again in a moment.")
            else:
                await message.channel.send(f"⚠️ Green AI error: {e}"[:1900])

    await bot.process_commands(message)


def pick_next_news_query() -> str:
    global LAST_NEWS_QUERY
    choices = [q for q in GOOD_NEWS_QUERIES if q != LAST_NEWS_QUERY] or GOOD_NEWS_QUERIES
    LAST_NEWS_QUERY = random.choice(choices)
    year = datetime.now(timezone.utc).year
    return f"{LAST_NEWS_QUERY} {year}"
    
async def _is_channel_on_cooldown(channel: discord.TextChannel, hours: float) -> bool:
    """Skip immediate posts on Railway redeploy if Tammy already posted recently."""
    now = datetime.now(timezone.utc)
    async for msg in channel.history(limit=5):
        if msg.author == bot.user:
            age_hours = (now - msg.created_at).total_seconds() / 3600
            return age_hours < hours
    return False
    
@tasks.loop(hours=24)
async def positive_news_loop():
    channel = bot.get_channel(GOODNEWS_CHANNEL_ID) or await bot.fetch_channel(GOODNEWS_CHANNEL_ID)
    if await _is_channel_on_cooldown(channel, hours=20):
        return

    seen_urls = await get_recently_posted_urls(channel, limit=30)
    article = await fetch_positive_news_with_image(pick_next_news_query(), skip_urls=seen_urls)
    if not article:
        return

    summary = await summarize_positive_news(article)
    view = build_positive_news_v2(article, summary)

    try:
        await channel.send(view=view)
    except discord.HTTPException:
        article_fallback = {**article, "image_url": DEFAULT_NEWS_THUMBNAIL}
        retry_view = build_positive_news_v2(article_fallback, summary)
        await channel.send(view=retry_view)

@positive_news_loop.before_loop
async def before_positive_news_loop():
    await bot.wait_until_ready()
    
@tasks.loop(hours=3)
async def epstein_digest_loop():
    channel = bot.get_channel(EPSTEINFEED_CHANNEL_ID) or await bot.fetch_channel(EPSTEINFEED_CHANNEL_ID)
    if await _is_channel_on_cooldown(channel, hours=2.5):
        return
    await run_epstein_digest_once()

@epstein_digest_loop.before_loop
async def before_epstein_digest_loop():
    await bot.wait_until_ready()

@tasks.loop(minutes=15)
async def trivia_reveal_loop():
    state = _load_trivia_state()
    now = datetime.now(timezone.utc)
    changed = False

    for msg_id, entry in state.items():
        if entry.get("revealed"):
            continue
        created_at = datetime.fromisoformat(entry["created_at"])
        if (now - created_at).total_seconds() < 24 * 3600:
            continue

        try:
            channel = bot.get_channel(entry["channel_id"]) or await bot.fetch_channel(entry["channel_id"])
            msg = await channel.fetch_message(int(msg_id))
            embed = msg.embeds[0]

            winners = [
                v["name"]
                for v in entry.get("answered", {}).values()
                if v["choice"] == entry["answer"]
            ]
            winner_line = ", ".join(winners) if winners else "No one got it this time"

            embed.description = (
                f"{embed.description}\n\n"
                f"**Answer:** __{entry['answer']}__\n"
                f"**Explanation:** {entry['explanation']}\n"
                f"**Got it right:** {winner_line}"
            )
            await msg.edit(embed=embed, view=None)  # removes buttons once closed
            entry["revealed"] = True
            changed = True
        except Exception:
            continue

    if changed:
        _save_trivia_state(state)

TRIVIA_POST_TIME = time(hour=10, minute=0, tzinfo=ZoneInfo("America/Los_Angeles"))

@tasks.loop(time=TRIVIA_POST_TIME)
async def daily_trivia_loop():
    if not ACTIVE_TRIVIA_CHANNEL_ID:
        return  # wait until someone runs /trivia in a channel
    channel = bot.get_channel(ACTIVE_TRIVIA_CHANNEL_ID) or await bot.fetch_channel(ACTIVE_TRIVIA_CHANNEL_ID)
    if await _is_trivia_on_cooldown(channel, hours=20):
        return
    await post_daily_trivia(channel)


@daily_trivia_loop.before_loop
async def before_daily_trivia_loop():
    await bot.wait_until_ready()


_REGISTERED_TRIVIA_VIEWS: set[str] = set()

@bot.event
async def on_ready():
    print("Tammy the Turtle is awake!")
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash commands.")
    except Exception as e:
        print(f"Failed to sync commands: {e}")

    if GOODNEWS_CHANNEL_ID and not positive_news_loop.is_running():
        positive_news_loop.start()
    if EPSTEINFEED_CHANNEL_ID and not epstein_digest_loop.is_running():
        epstein_digest_loop.start()

    if (ACTIVE_TRIVIA_CHANNEL_ID) and not daily_trivia_loop.is_running():
        daily_trivia_loop.start()

    state = _load_trivia_state()
    for msg_id, entry in state.items():
        if not entry.get("revealed") and msg_id not in _REGISTERED_TRIVIA_VIEWS:
            bot.add_view(
                TriviaView(int(msg_id), entry["answer"], entry["explanation"], entry["topic"])
            )
            _REGISTERED_TRIVIA_VIEWS.add(msg_id)

    if not trivia_reveal_loop.is_running():
        trivia_reveal_loop.start()
    
# Run Railway's environment variable
bot.run(os.getenv("DISCORD_TOKEN"))