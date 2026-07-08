#!/usr/bin/env python3
"""Daily current-events bulletin pipeline (QuizHard PRD §3.8).

Fully automated (PRD decision 29 — no human review gate):

  1. Fetch the Wikipedia Current Events portal for the target day.
  2. Draft 0-8 pub-quiz-worthy items with the Claude API against the
     quiz-relevance taxonomy.
  3. Gate publication with automated checks: schema, taxonomy, duplicate
     detection against the existing bulletin, and a dead-link check.
  4. Merge into content/bulletins.json, prune items older than ~3 months,
     and publish a new content-pack version (manifest.json + version dir)
     served to the app over GitHub Pages.

Usage:
  daily_bulletin.py                 # draft yesterday (UTC) and publish
  daily_bulletin.py --date 2026-07-07
  daily_bulletin.py --republish     # no AI call: rebuild manifest from
                                    # content/bulletins.json (manual edits)
"""

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BULLETINS = os.path.join(ROOT, "content", "bulletins.json")
MANIFEST = os.path.join(ROOT, "manifest.json")

USER_AGENT = "QuizHardContentBot/1.0 (https://github.com/contractorr/quizhard-content)"
TAXONOMY = [
    "deaths", "elections", "sport", "awards", "royals", "charts",
    "world", "culture", "science",
]
RETENTION_DAYS = 92     # ~3 months: the window pub quizzes actually ask about
MAX_ITEMS_PER_DAY = 8   # PRD §3.8
KEEP_VERSION_DIRS = 3   # stragglers may fetch an old manifest from CDN cache

ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "slug": {
                        "type": "string",
                        "description": "Short kebab-case identifier, e.g. 'wimbledon-final'",
                    },
                    "category": {"type": "string", "enum": TAXONOMY},
                    "headline": {"type": "string"},
                    "question": {"type": "string"},
                    "answer": {"type": "string"},
                    "fact": {"type": "string"},
                    "source": {
                        "type": "string",
                        "description": "One source URL copied verbatim from the portal text",
                    },
                },
                "required": ["slug", "category", "headline", "question", "answer", "fact", "source"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["items"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You draft the daily current-events bulletin for QuizHard, a UK pub-quiz \
training app. From the Wikipedia Current Events portal text for one day, select the items a \
pub quizmaster would plausibly ask about within the next three months, and phrase each as a \
quiz question.

Quiz-relevance taxonomy — only these categories qualify:
- deaths: notable deaths (household names, major figures)
- elections: election results and government changes
- sport: winners, records, firsts, major upsets
- awards: award winners (Oscars, Brits, Booker, Nobel, Eurovision...)
- royals: royal news
- charts: chart number ones, box-office and streaming records
- world: major world events a general-knowledge round would reference
- culture: arts and entertainment milestones
- science: discoveries, space missions, notable firsts

Rules:
- 0 to 8 items. Most days have 2-5 genuinely quiz-worthy stories; an empty list is a valid \
answer. Never pad with routine war updates, incremental death tolls, local accidents, or \
process stories.
- Prefer facts with a single crisp answer (a name, a country, a number). The question must be \
answerable by the answer alone.
- Write original prose. Do not copy sentences from the portal text.
- headline: one short news line. fact: one or two sentences of context.
- source: copy one supporting URL verbatim from the bracketed external links in the text.
- British English; a UK audience lens (but include major global stories)."""


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch_portal(date: dt.date) -> str:
    page = f"Portal:Current_events/{date.year}_{date.strftime('%B')}_{date.day}"
    url = (
        "https://en.wikipedia.org/w/api.php?action=parse&format=json"
        f"&prop=wikitext&formatversion=2&page={urllib.parse.quote(page)}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    if "error" in data:
        raise SystemExit(f"portal page not found: {page}: {data['error'].get('info')}")
    return data["parse"]["wikitext"]


def draft_items(date: dt.date, wikitext: str) -> list[dict]:
    import anthropic

    client = anthropic.Anthropic()
    response = client.messages.create(
        model="claude-opus-4-8",
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=SYSTEM_PROMPT,
        output_config={"format": {"type": "json_schema", "schema": ITEM_SCHEMA}},
        messages=[
            {
                "role": "user",
                "content": (
                    f"Wikipedia Current Events portal wikitext for {date.isoformat()}:\n\n"
                    f"{wikitext}"
                ),
            },
        ],
    )
    if response.stop_reason == "refusal":
        log("model declined the request; publishing nothing for this day")
        return []
    text = next(b.text for b in response.content if b.type == "text")
    return json.loads(text)["items"]


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def link_alive(url: str) -> bool:
    """Best-effort dead-link gate: drop hard 404/410s, keep bot-blocked hosts."""
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status < 400:
                    return True
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return False
            return True  # 403/405/429: site dislikes bots, not a dead link
        except Exception:
            return True  # network flake in CI must not drop good content
    return True


def validate(date: dt.date, drafted: list[dict], existing: list[dict]) -> list[dict]:
    recent = [i for i in existing if i["date"] >= (date - dt.timedelta(days=7)).isoformat()]
    seen_questions = {normalize(i["question"]) for i in existing}
    seen_answers = {(normalize(i["answer"]), i["category"]) for i in recent}
    existing_ids = {i["id"] for i in existing}

    accepted = []
    for raw in drafted[:MAX_ITEMS_PER_DAY]:
        slug = re.sub(r"[^a-z0-9-]+", "-", raw["slug"].lower()).strip("-")[:40] or "item"
        item = {
            "id": f"{date.isoformat()}-{slug}",
            "date": date.isoformat(),
            "category": raw["category"],
            "headline": raw["headline"].strip(),
            "question": raw["question"].strip(),
            "answer": raw["answer"].strip(),
            "fact": raw["fact"].strip(),
            "source": raw["source"].strip(),
        }
        problems = []
        if item["category"] not in TAXONOMY:
            problems.append(f"category {item['category']}")
        if not all(item[k] for k in ("headline", "question", "answer")):
            problems.append("blank field")
        if not item["source"].startswith("https://"):
            problems.append("source not https")
        if item["id"] in existing_ids:
            problems.append("duplicate id")
        if normalize(item["question"]) in seen_questions:
            problems.append("duplicate question")
        if (normalize(item["answer"]), item["category"]) in seen_answers:
            problems.append("duplicate answer+category this week")
        if not problems and not link_alive(item["source"]):
            problems.append("dead source link")
        if problems:
            log(f"  dropped {item['id']}: {', '.join(problems)}")
            continue
        accepted.append(item)
        existing_ids.add(item["id"])
        seen_questions.add(normalize(item["question"]))
        seen_answers.add((normalize(item["answer"]), item["category"]))
    return accepted


def sha256(path: str) -> str:
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def publish() -> int:
    """Write a new manifest version pointing at content/bulletins.json."""
    previous = 1  # the app's bundled content version
    if os.path.exists(MANIFEST):
        previous = json.load(open(MANIFEST))["version"]
    version = previous + 1

    version_dir = os.path.join(ROOT, str(version), "content")
    os.makedirs(version_dir, exist_ok=True)
    shutil.copy(BULLETINS, os.path.join(version_dir, "bulletins.json"))

    manifest = {
        "version": version,
        "files": [
            {
                "path": "content/bulletins.json",
                "sha256": sha256(os.path.join(version_dir, "bulletins.json")),
            },
        ],
    }
    json.dump(manifest, open(MANIFEST, "w"), indent=1)

    # Prune old version dirs; keep a few for clients mid-download on a
    # CDN-cached older manifest.
    version_dirs = sorted(
        (int(d) for d in os.listdir(ROOT) if d.isdigit()), reverse=True,
    )
    for stale in version_dirs[KEEP_VERSION_DIRS:]:
        shutil.rmtree(os.path.join(ROOT, str(stale)))
    return version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="target day (YYYY-MM-DD); default yesterday UTC")
    parser.add_argument(
        "--republish", action="store_true",
        help="skip drafting; rebuild the manifest from content/bulletins.json",
    )
    args = parser.parse_args()

    bulletin = {"version": 1, "items": []}
    if os.path.exists(BULLETINS):
        bulletin = json.load(open(BULLETINS))

    if not args.republish:
        date = (
            dt.date.fromisoformat(args.date)
            if args.date
            else dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)
        )
        if any(i["date"] == date.isoformat() for i in bulletin["items"]):
            log(f"{date}: already covered; nothing to do")
            return
        log(f"fetching portal for {date}")
        wikitext = fetch_portal(date)
        log("drafting items")
        drafted = draft_items(date, wikitext)
        log(f"drafted {len(drafted)} items; validating")
        accepted = validate(date, drafted, bulletin["items"])
        log(f"accepted {len(accepted)} items")
        if not accepted:
            log("no publishable items; leaving bulletin unchanged")
            return
        bulletin["items"].extend(accepted)

    cutoff = (
        dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=RETENTION_DAYS)
    ).isoformat()
    before = len(bulletin["items"])
    bulletin["items"] = [i for i in bulletin["items"] if i["date"] >= cutoff]
    if before != len(bulletin["items"]):
        log(f"retired {before - len(bulletin['items'])} items older than {cutoff}")
    bulletin["items"].sort(key=lambda i: (i["date"], i["id"]), reverse=True)

    json.dump(bulletin, open(BULLETINS, "w"), indent=1, ensure_ascii=False)
    version = publish()
    log(f"published manifest version {version} with {len(bulletin['items'])} items")


if __name__ == "__main__":
    sys.exit(main())
