# quizhard-content

Published content packs for the [QuizHard](https://github.com/contractorr/quizhard) Android
app, served as static files over GitHub Pages. The app polls `manifest.json` at most twice a
day and downloads any newer content files into its override directory (no app release needed).

## Layout

```
manifest.json              # {version, files: [{path, sha256}]} — the app's entry point
<version>/content/*.json   # the files a given manifest version points at
content/bulletins.json     # canonical working copy (edit this, then republish)
pipeline/daily_bulletin.py # the daily drafting pipeline
```

## Daily current-events bulletin (PRD §3.8)

A scheduled GitHub Action (`.github/workflows/daily-bulletin.yml`, 05:30 UTC) drafts
pub-quiz-worthy items from the previous day's
[Wikipedia Current Events portal](https://en.wikipedia.org/wiki/Portal:Current_events)
using the Claude API, gates them with automated checks (schema, quiz-relevance taxonomy,
duplicate detection, dead-link check — no human review, PRD decision 29), appends them to
`content/bulletins.json`, retires items older than ~3 months, and publishes a new manifest
version.

### Setup

The workflow needs one repository secret:

```
gh secret set ANTHROPIC_API_KEY -R contractorr/quizhard-content
```

### Manual operations

```
# Draft a specific day (e.g. after a missed run)
python pipeline/daily_bulletin.py --date 2026-07-07

# Hand-edit content/bulletins.json, then republish without drafting
python pipeline/daily_bulletin.py --republish
```

Both are also available from the Actions tab via *Run workflow*.
