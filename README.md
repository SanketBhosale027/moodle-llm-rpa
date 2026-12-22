# moodle-llm-rpa

LLM-assisted robotic process automation (RPA) built with Python and Playwright over Chrome DevTools Protocol (CDP) for Moodle-based courses. It attaches to an already-open Chromium/Brave tab, processes practice quizzes and reading pages, and routes MCQ classification across Groq (primary) and Gemini (backup) with rate-limit cooldown tracking.

> **Architecture note:** This is a deterministic browser automation workflow with an LLM router inside (`Python/Playwright -> LLM`), not an autonomous tool-calling AI agent.

> **Intended use:** Built for practice quizzes, self-testing sandboxes, and authorized Moodle courses only. Do not use it on graded academic assessments or exams.

## Features

- Attaches to an existing Chromium/Brave debugging session via CDP (`localhost:9222`)
- Fast 80ms DOM polling for responsive navigation and confirmation modals
- Multi-provider LLM router: Groq primary (`openai/gpt-oss-120b`, `qwen/qwen3.8-27b`, `openai/gpt-oss-20b`) with Gemini fallback (`gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`)
- Logs remaining Groq request quota (`x-ratelimit-remaining-requests`) and tracks `429`/`503` cooldowns automatically
- Constraint-based retry tracking (`eliminated_opts` and failed combination tracking) when quiz review is disabled
- Stores completed URLs locally in `state.json` and supports pausing via a `PAUSE` file
- Handles reading/theory pages (`Mark as done` / `Mark as read`) without spending LLM tokens

## Prerequisites

- Python 3.11+
- Brave or Chrome (launched with remote debugging enabled)
- At least one API key of your own (Groq Console or Google AI Studio)

## Setup

1. Clone the repository and enter the folder:

   ```powershell
   git clone [https://github.com/SuLfer027/moodle-llm-rpa.git](https://github.com/SuLfer027/moodle-llm-rpa.git)
   cd moodle-llm-rpa
   ```

2. Create a virtual environment and install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   ```

3. Copy `.env.example` to `.env` (do not commit `.env`):

   ```powershell
   Copy-Item .env.example .env
   ```

4. Open `.env` and fill in your own API keys and `LMS_HOST` (domain only, no `https://`).

## Usage

1. Close existing Brave windows, then launch Brave with remote debugging enabled:

   ```powershell
   & "C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe" --remote-debugging-port=9222
   ```

2. Log in to your Moodle course, open the subject page with the activity sidebar expanded, and keep one tab open for that host.

3. Run the script:

   ```powershell
   # Both quizzes and theory pages (default)
   .\.venv\Scripts\python.exe -u bot.py

   # Start from a specific quiz ID
   .\.venv\Scripts\python.exe -u bot.py 123456

   # Quizzes only
   $env:QUIZZES_ONLY="true"; .\.venv\Scripts\python.exe -u bot.py

   # Require 100% score on practice retries instead of 50%
   $env:MIN_PASS_RATIO="1.0"; .\.venv\Scripts\python.exe -u bot.py
   ```

4. To pause mid-run, create an empty file named `PAUSE` in the project folder; delete it to resume.

5. Close the debugging browser window and reopen your browser normally when finished so port `9222` is not left open.

## Troubleshooting

- **Could not connect on port 9222:** Fully close Brave (including from the Windows system tray) and relaunch it with `--remote-debugging-port=9222`.
- **No matching tab found:** Confirm `LMS_HOST` in `.env` matches the domain in your open browser tab (no `https://`).
- **HTTP 429 rate limits:** The router puts limited models on cooldown and rotates to the next model or backup provider.
- **Re-running completed items:** Remove specific URLs from local `state.json` to re-process them.
