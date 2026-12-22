import itertools
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()

STATE_FILE = Path("state.json")
PAUSE_FILE = Path("PAUSE")

PRIMARY_PROVIDER = "groq"   # "groq" or "gemini"
QUIZZES_ONLY = os.getenv("QUIZZES_ONLY", "false").strip().lower() == "true"  # False = quizzes + theory pages
MIN_PASS_RATIO = float(os.getenv("MIN_PASS_RATIO", "0.50"))  # 0.50 accepts 5.00/10.00+; use 1.0 for full marks only
MIN_PASS_PCT = MIN_PASS_RATIO * 100

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip().removeprefix("models/")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b").strip()
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
LMS_HOST = os.getenv("LMS_HOST", "your-moodle-site.example.com").strip()

MAX_ATTEMPTS = 8          # Safety cap per quiz when review is disabled
WAIT_TIMEOUT_S = 60       # # Max wait for slow LMS server loads
FALLBACK_AFTER_S = 20     # Single retry for server-nav buttons if still idle after 20s
MODAL_WAIT_S = 15         # Max wait for the confirmation modal after fast retries
POLL_INTERVAL_S = 0.08    # Fast 80ms DOM polling so visible buttons are clicked almost immediately
START_QUIZ_ID = sys.argv[1] if len(sys.argv) > 1 else ""

MARK_BTN_SEL = (
    "button:has-text('Mark as done'), input[value*='Mark as done'], "
    "button:has-text('Mark as read'), input[value*='Mark as read']"
)


def _unique(items: list[str]) -> list[str]:
    out = []
    for x in items:
        x = x.strip()
        if x and x not in out:
            out.append(x)
    return out


GROQ_CANDIDATES = _unique(
    [
        "openai/gpt-oss-120b",
        "qwen/qwen3.8-27b",
        GROQ_MODEL,
        "openai/gpt-oss-20b",
    ]
)
GEMINI_CANDIDATES = _unique(
    [
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        GEMINI_MODEL,
        "gemini-flash-lite-latest",
        "gemini-3.5-flash",
        "gemma-4-31b-it",
        "gemini-flash-latest",
    ]
)

WORKING_GEMINI_MODEL: str | None = None
DEAD_GEMINI_MODELS: set[str] = set()
DEAD_GROQ_MODELS: set[str] = set()
MODEL_COOLDOWNS: dict[str, float] = {}  # "provider:model" -> unix timestamp

JS_HELPERS = r"""
  const inDialog = (el) => Boolean(
    el.closest('[role="dialog"], .modal, .modal-dialog, .modal-content, .modal-footer, .moodle-dialogue, .moodle-dialogue-confirm, .confirmation-buttons')
  );
  const vis = (el) => {
    if (!el) return false;
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
    const dlg = el.closest('.modal');
    if (dlg && !dlg.classList.contains('show') && window.getComputedStyle(dlg).opacity === '0') return false;
    const s = window.getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    if (s.opacity === '0' && !inDialog(el)) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const label = (el) => ((el.value || el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim());
  const controls = Array.from(
    document.querySelectorAll('button, input[type="submit"], input[type="button"], a[role="button"]')
  ).filter(vis);
  const byText = (re) => controls.filter(el => re.test(label(el)));
  const submitBtns = byText(/submit\s+all\s+and\s+finish/i);
  const modalConfirm = submitBtns.find(inDialog) || (submitBtns.length >= 2 ? submitBtns[submitBtns.length - 1] : null);
  const pageSubmit = submitBtns.find(el => !inDialog(el)) || submitBtns[0] || null;
"""

PROBE_JS = (
    r"""() => {"""
    + JS_HELPERS
    + r"""
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const summaryEl = document.querySelector('.quizsummaryofattempt, table.quizsummaryofattempt, [role="main"] table.generaltable');
  const summaryText = summaryEl ? (summaryEl.innerText || summaryEl.textContent || '') : '';
  const href = window.location.href || '';
  return {
    href,
    hasQue: Array.from(document.querySelectorAll('.que')).some(vis),
    qHeader: (document.querySelector('.que .no')?.innerText || '').trim(),
    hasFinish: byText(/finish attempt/i).length > 0,
    hasNext: byText(/next page/i).length > 0,
    hasReturn: byText(/return to attempt/i).length > 0,
    hasSubmit: Boolean(pageSubmit),
    hasModalConfirm: Boolean(modalConfirm),
    hasStartModal: byText(/^start attempt$/i).length > 0,
    hasContinue: byText(/continue\b.*attempt/i).length > 0,
    hasReattempt: byText(/re-?attempt quiz/i).length > 0,
    hasAttempt: byText(/^attempt quiz/i).length > 0,
    hasScore: !/summary\.php/i.test(href) && /highest\s+grade|your\s+attempts|review\s+not\s+permitted|final\s+grade\s+for\s+this\s+quiz/i.test(bodyText),
    summaryHasUnanswered: Boolean(summaryEl) && /not yet answered|incomplete/i.test(summaryText),
    isLogin: /login/i.test(href) || Boolean(document.querySelector('input[type="password"]')),
  };
}"""
)

CLICK_JS = (
    r"""(args) => {"""
    + JS_HELPERS
    + r"""
  const pick = () => {
    switch (args.action) {
      case 'continue': return byText(/continue\b.*attempt/i)[0] || null;
      case 'reattempt': return byText(/re-?attempt quiz/i)[0] || null;
      case 'attempt': return byText(/^attempt quiz/i)[0] || null;
      case 'start_modal': return byText(/^start attempt$/i)[0] || null;
      case 'next': return byText(/next page/i)[0] || null;
      case 'finish': return byText(/finish attempt/i)[0] || null;
      case 'return': return byText(/return to attempt/i)[0] || null;
      case 'submit_page': return pageSubmit;
      case 'submit_modal': return modalConfirm;
      default: return null;
    }
  };
  const el = pick();
  if (!el) return false;
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  if (args.requestSubmit && el.form && typeof el.form.requestSubmit === 'function') {
    el.form.requestSubmit(el);
  } else if (args.dispatchMouse) {
    ['mousedown', 'mouseup', 'click'].forEach((ev) => {
      el.dispatchEvent(new MouseEvent(ev, {bubbles: true, cancelable: true, view: window}));
    });
  } else {
    if (typeof el.focus === 'function') el.focus();
    el.click();
  }
  return true;
}"""
)


def _safe_float(raw: str) -> float:
    return float(raw.strip().rstrip("."))


def norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def norm_option(text: str) -> str:
    cleaned = re.sub(r"^[a-z]\s*[.)]\s+", "", (text or "").strip(), flags=re.I)
    return norm_text(cleaned)


def get_quiz_id(url: str) -> str:
    return parse_qs(urlparse(url).query).get("id", [""])[0]


def load_state() -> set:
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text(encoding="utf-8")))
    return set()


def save_state(completed: set):
    STATE_FILE.write_text(json.dumps(sorted(completed), indent=2), encoding="utf-8")


def check_pause():
    if PAUSE_FILE.exists():
        print("[PAUSED] Delete the PAUSE file to resume...", flush=True)
        while PAUSE_FILE.exists():
            time.sleep(2)
        print("[RESUMED]", flush=True)


def brief_delay(min_s=0.08, max_s=0.18):
    time.sleep(random.uniform(min_s, max_s))


def probe_page(page) -> dict | None:
    try:
        return page.evaluate(PROBE_JS)
    except Exception:
        return None


def click_control(
    page, action: str, request_submit: bool = False, dispatch_mouse: bool = False
) -> bool:
    try:
        return bool(
            page.evaluate(
                CLICK_JS,
                {
                    "action": action,
                    "requestSubmit": request_submit,
                    "dispatchMouse": dispatch_mouse,
                },
            )
        )
    except Exception as e:
        msg = str(e).lower()
        if "destroyed" in msg or "navigation" in msg:
            return True
        return False


def is_result_state(s: dict) -> bool:
    href = s["href"]
    if "/mod/quiz/review.php" in href:
        return True
    if "/mod/quiz/summary.php" in href or "/mod/quiz/attempt.php" in href:
        return False
    return bool(s["hasReattempt"] or s["hasAttempt"] or s["hasScore"])


def wait_for_condition(
    page,
    predicate,
    label: str,
    timeout_s: float = WAIT_TIMEOUT_S,
    retry_action: str | None = None,
    retry_after_s: float = FALLBACK_AFTER_S,
    same_page_check=None,
) -> dict | None:
    """Poll the live DOM every 80ms and return the instant predicate(state) is True."""
    start = time.time()
    deadline = start + timeout_s
    next_log = 10
    retried = False

    while time.time() < deadline:
        st = probe_page(page)
        if st is not None:
            if predicate(st):
                elapsed = time.time() - start
                if elapsed >= 0.4:
                    print(f"  -> [READY] {label} ({elapsed:.2f}s)", flush=True)
                return st

            elapsed = time.time() - start
            if (
                retry_action
                and not retried
                and elapsed >= retry_after_s
                and same_page_check is not None
                and same_page_check(st)
            ):
                retried = True
                print(
                    f"  -> [RETRY] Still on same button after {elapsed:.1f}s; trying fallback submit...",
                    flush=True,
                )
                click_control(page, retry_action, request_submit=True)

        elapsed_int = int(time.time() - start)
        if elapsed_int >= next_log:
            print(f"  -> [WAIT] Waiting for {label} ({elapsed_int}s)...", flush=True)
            next_log = ((elapsed_int // 10) + 1) * 10

        time.sleep(POLL_INTERVAL_S)

    print(f"  -> [WARN] Timed out after {timeout_s}s waiting for {label}.", flush=True)
    return None


def extract_json_object(raw: str) -> dict:
    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if not match:
            raise ValueError(f"Could not find JSON in response: {cleaned[:300]}")
        return json.loads(match.group(0))


def parse_answers_mapping(parsed: dict) -> dict[str, int]:
    answers = parsed.get("answers")
    if not isinstance(answers, list):
        raise ValueError(f"Unexpected JSON schema (missing 'answers' list): {str(parsed)[:200]}")
    mapping = {}
    for item in answers:
        mapping[str(item["id"])] = int(item["index"])
    return mapping


def build_mcq_prompt(
    questions: list[dict],
    eliminated_opts: dict[str, set[str]],
    attempt_history: list[dict],
) -> str:
    prompt_items = []
    for q in questions:
        q_key = q["q_key"]
        bad_set = eliminated_opts.get(q_key, set())
        avoid_indices = [
            i for i, opt_norm in enumerate(q["opt_norms"]) if opt_norm in bad_set
        ]
        entry = {
            "id": q["id"],
            "question": q["question"],
            "options": [{"index": i, "text": txt} for i, txt in enumerate(q["options"])],
        }
        if avoid_indices:
            entry["proven_wrong_indices"] = avoid_indices
        prompt_items.append(entry)

    history_block = ""
    if attempt_history:
        lines = []
        for idx, hist in enumerate(attempt_history, start=1):
            pair_desc = []
            for q in questions:
                chosen_norm = hist["choices_by_qkey"].get(q["q_key"])
                if chosen_norm is not None:
                    matched_idx = next(
                        (i for i, n in enumerate(q["opt_norms"]) if n == chosen_norm),
                        None,
                    )
                    if matched_idx is not None:
                        clean_opt = re.sub(r"\s+", " ", q["options"][matched_idx]).strip()
                        pair_desc.append(f"Q{q['id']}=index {matched_idx} ({clean_opt})")
            if pair_desc:
                lines.append(
                    f"Attempt {idx} scored {hist['score_label']}: " + "; ".join(pair_desc)
                )
        if lines:
            history_block = (
                "\nPREVIOUS FAILED ATTEMPTS (do NOT repeat any exact combination; "
                "rethink which option was wrong):\n" + "\n".join(lines) + "\n"
            )

    return (
        "You answer multiple-choice academic questions accurately.\n"
        "Select the single best option index (0-based integer) for each MCQ below.\n"
        "Avoid every index listed in `proven_wrong_indices`.\n"
        f"{history_block}"
        "Respond ONLY with valid JSON matching exactly:\n"
        '{"answers": [{"id": "<id>", "reason": "<brief 1-sentence reason>", "index": <int>}]}\n\n'
        f"Questions:\n{json.dumps(prompt_items, ensure_ascii=False, indent=2)}"
    )


def _cooldown_seconds(resp, default_s: int = 20) -> int:
    txt = (resp.text or "").lower()
    if "per day" in txt or "rpd" in txt or "tpd" in txt or "daily" in txt:
        return 3600
    ra = resp.headers.get("Retry-After", "").strip()
    if ra.isdigit():
        return max(5, min(int(ra), 120))
    return default_s


def _call_groq(prompt: str, retry_num: int) -> dict[str, int]:
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is missing in .env")

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    errors = []
    now = time.time()

    for model in GROQ_CANDIDATES:
        if model in DEAD_GROQ_MODELS:
            continue
        ck = f"groq:{model}"
        if now < MODEL_COOLDOWNS.get(ck, 0):
            continue

        payload = {
            "model": model,
            "temperature": 0.1 if retry_num == 0 else 0.4,
            "messages": [
                {
                    "role": "system",
                    "content": "You answer multiple-choice academic questions accurately. Output JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
        }

        t0 = time.time()
        try:
            resp = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )
        except Exception as e:
            errors.append(f"{model}: {e}")
            continue

        if resp.status_code == 429:
            cd = _cooldown_seconds(resp, default_s=20)
            MODEL_COOLDOWNS[ck] = time.time() + cd
            snippet = resp.text[:160].replace("\n", " ")
            print(f"  -> [RATE LIMIT] Groq {model} 429 (cooldown {cd}s): {snippet}", flush=True)
            errors.append(f"{model}: HTTP 429 ({snippet})")
            continue

        if resp.status_code == 401:
            snippet = resp.text[:200].replace("\n", " ")
            raise RuntimeError(f"Groq auth error HTTP 401: {snippet}")

        if resp.status_code in (400, 404):
            snippet = resp.text[:180].replace("\n", " ")
            low = snippet.lower()
            if "api key" in low or "invalid_api_key" in low:
                raise RuntimeError(f"Groq key error HTTP {resp.status_code}: {snippet}")
            if resp.status_code == 404 or "model" in low:
                DEAD_GROQ_MODELS.add(model)
                print(f"  -> [SKIP MODEL] Groq {model} HTTP {resp.status_code}: {snippet}", flush=True)
            errors.append(f"{model}: HTTP {resp.status_code} ({snippet})")
            continue

        if not resp.ok:
            snippet = resp.text[:180].replace("\n", " ")
            errors.append(f"{model}: HTTP {resp.status_code} ({snippet})")
            continue

        try:
            content = resp.json()["choices"][0]["message"]["content"]
            mapping = parse_answers_mapping(extract_json_object(content))
        except Exception as e:
            errors.append(f"{model}: parse error ({e})")
            continue

        rem_req = resp.headers.get("x-ratelimit-remaining-requests", "?")
        print(
            f"  -> [GROQ] Answered in {time.time() - t0:.1f}s ({model}, {rem_req} req left)",
            flush=True,
        )
        return mapping

    raise RuntimeError("Groq failed -> " + (" | ".join(errors) if errors else "all models cooling down"))


def _call_gemini(prompt: str, retry_num: int) -> dict[str, int]:
    global WORKING_GEMINI_MODEL
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is missing in .env")

    candidates = _unique(
        ([WORKING_GEMINI_MODEL] if WORKING_GEMINI_MODEL else []) + GEMINI_CANDIDATES
    )
    errors = []
    now = time.time()

    for model in candidates:
        if model in DEAD_GEMINI_MODELS:
            continue
        ck = f"gemini:{model}"
        if now < MODEL_COOLDOWNS.get(ck, 0):
            continue

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {
            "x-goog-api-key": GEMINI_API_KEY,
            "Content-Type": "application/json",
        }
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1 if retry_num == 0 else 0.4},
        }

        t0 = time.time()
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
        except Exception as e:
            errors.append(f"{model}: {e}")
            continue

        if resp.status_code == 429:
            cd = _cooldown_seconds(resp, default_s=25)
            MODEL_COOLDOWNS[ck] = time.time() + cd
            snippet = resp.text[:160].replace("\n", " ")
            print(f"  -> [RATE LIMIT] Gemini {model} 429 (cooldown {cd}s): {snippet}", flush=True)
            errors.append(f"{model}: HTTP 429 ({snippet})")
            continue

        if resp.status_code == 503:
            MODEL_COOLDOWNS[ck] = time.time() + 15
            snippet = resp.text[:160].replace("\n", " ")
            print(f"  -> [BUSY] Gemini {model} 503 (cooldown 15s): {snippet}", flush=True)
            errors.append(f"{model}: HTTP 503")
            continue

        if resp.status_code in (401, 403):
            snippet = resp.text[:200].replace("\n", " ")
            raise RuntimeError(f"Gemini auth error HTTP {resp.status_code}: {snippet}")

        if resp.status_code in (400, 404):
            snippet = resp.text[:180].replace("\n", " ")
            low = snippet.lower()
            if "api key" in low or "api_key" in low:
                raise RuntimeError(f"Gemini key error HTTP {resp.status_code}: {snippet}")
            DEAD_GEMINI_MODELS.add(model)
            print(f"  -> [SKIP MODEL] Gemini {model} HTTP {resp.status_code}: {snippet}", flush=True)
            errors.append(f"{model}: HTTP {resp.status_code}")
            continue

        if not resp.ok:
            snippet = resp.text[:180].replace("\n", " ")
            errors.append(f"{model}: HTTP {resp.status_code} ({snippet})")
            continue

        try:
            data = resp.json()
            cands = data.get("candidates") or []
            if not cands:
                raise ValueError(f"no candidates returned: {str(data)[:180]}")
            parts = cands[0].get("content", {}).get("parts") or []
            texts = [
                p["text"]
                for p in parts
                if isinstance(p, dict) and "text" in p and not p.get("thought")
            ]
            if not texts:
                texts = [p["text"] for p in parts if isinstance(p, dict) and "text" in p]
            raw = "\n".join(texts)
            mapping = parse_answers_mapping(extract_json_object(raw))
        except Exception as e:
            errors.append(f"{model}: parse error ({e})")
            continue

        if WORKING_GEMINI_MODEL != model:
            WORKING_GEMINI_MODEL = model
            print(f"  -> [LOCKED] Using Gemini model: {model}", flush=True)
        print(f"  -> [GEMINI] Answered in {time.time() - t0:.1f}s ({model})", flush=True)
        return mapping

    raise RuntimeError("Gemini failed -> " + (" | ".join(errors) if errors else "all models cooling down"))


def ask_llm(
    questions: list[dict],
    eliminated_opts: dict[str, set[str]],
    attempt_history: list[dict],
    retry_num: int,
) -> dict[str, int]:
    prompt = build_mcq_prompt(questions, eliminated_opts, attempt_history)
    order = ["gemini", "groq"] if PRIMARY_PROVIDER == "gemini" else ["groq", "gemini"]
    runners = {"gemini": _call_gemini, "groq": _call_groq}

    for cycle in range(2):
        errs = []
        for prov in order:
            try:
                return runners[prov](prompt, retry_num)
            except Exception as e:
                errs.append(f"{prov}: {e}")
                print(f"  -> [FALLBACK] {e}", flush=True)

        if cycle == 0 and MODEL_COOLDOWNS:
            soonest = min(MODEL_COOLDOWNS.values()) - time.time()
            if 0 < soonest <= 60:
                wait_s = int(soonest) + 1
                print(
                    f"  -> [COOLDOWN] All models limited; waiting {wait_s}s and retrying once...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue

        raise RuntimeError("All LLM providers failed:\n- " + "\n- ".join(errs))

    raise RuntimeError("All LLM providers failed.")


def enforce_novel_choices(
    questions: list[dict],
    proposed: dict[str, int],
    eliminated_opts: dict[str, set[str]],
    failed_combos: set[frozenset],
) -> list[int]:
    """Avoid proven-wrong options and avoid repeating an already-failed combo."""
    allowed_lists = []
    chosen = []
    for q in questions:
        n_opts = len(q["options"])
        bad_set = eliminated_opts.get(q["q_key"], set())
        allowed = [i for i, opt_n in enumerate(q["opt_norms"]) if opt_n not in bad_set]
        if not allowed:
            allowed = list(range(n_opts))
        allowed_lists.append(allowed)

        idx = proposed.get(q["id"], allowed[0])
        if idx not in allowed:
            idx = allowed[0]
        chosen.append(idx)

    def combo_of(indices: list[int] | tuple[int, ...]) -> frozenset:
        return frozenset(
            (questions[i]["q_key"], questions[i]["opt_norms"][idx])
            for i, idx in enumerate(indices)
        )

    if not failed_combos or combo_of(chosen) not in failed_combos:
        return chosen

    space = 1
    for al in allowed_lists:
        space *= len(al)
        if space > 256:
            break

    if space <= 256:
        candidates = list(itertools.product(*allowed_lists))
        candidates.sort(key=lambda c: sum(1 for i, v in enumerate(c) if v != chosen[i]))
        for cand in candidates:
            if combo_of(cand) not in failed_combos:
                print("  -> [ADJUST] Shifted choice to avoid repeating a failed combo.", flush=True)
                return list(cand)

    for q_pos in range(len(questions)):
        for alt in allowed_lists[q_pos]:
            if alt == chosen[q_pos]:
                continue
            cand = list(chosen)
            cand[q_pos] = alt
            if combo_of(cand) not in failed_combos:
                print("  -> [ADJUST] Flipped one option to avoid repeating a failed combo.", flush=True)
                return cand

    return chosen


def parse_latest_attempt_section(body_text: str) -> str:
    matches = list(re.finditer(r"(?im)^\s*attempt\s+(\d+)\s*$", body_text))
    if not matches:
        matches = list(re.finditer(r"\battempt\s+(\d+)\b", body_text, re.I))
    if not matches:
        return body_text
    best_i = max(range(len(matches)), key=lambda i: int(matches[i].group(1)))
    start = matches[best_i].start()
    end = matches[best_i + 1].start() if best_i + 1 < len(matches) else len(body_text)
    return body_text[start:end]


def parse_quiz_scores(page) -> dict:
    body_text = page.locator("body").inner_text() or ""

    highest = None
    m_hi = re.search(
        r"(?:highest\s+grade|final\s+grade\s+for\s+this\s+quiz\s+is)[:\s]+(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)",
        body_text,
        re.I,
    )
    if m_hi:
        highest = (_safe_float(m_hi.group(1)), _safe_float(m_hi.group(2)))

    latest_section = parse_latest_attempt_section(body_text)

    latest_marks = None
    m_mk = re.findall(r"marks[:\s]+(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", latest_section, re.I)
    if m_mk:
        latest_marks = (_safe_float(m_mk[-1][0]), _safe_float(m_mk[-1][1]))

    latest_grade = None
    m_gr = re.findall(r"grade[:\s]+(\d+(?:\.\d+)?)\s+out\s+of\s+(\d+(?:\.\d+)?)", latest_section, re.I)
    if m_gr:
        latest_grade = (_safe_float(m_gr[-1][0]), _safe_float(m_gr[-1][1]))

    latest_pct = None
    m_pct = re.findall(r"\((\d+(?:\.\d+)?)%\)", latest_section)
    if m_pct:
        latest_pct = _safe_float(m_pct[-1])

    def _meets_min(pair):
        return (
            pair is not None
            and pair[1] > 0
            and (pair[0] / pair[1]) >= MIN_PASS_RATIO - 1e-6
        )

    def _zero(pair):
        return pair is not None and pair[1] > 0 and pair[0] <= 0.001

    highest_meets_min = _meets_min(highest)
    latest_meets_min = (
        _meets_min(latest_marks)
        or _meets_min(latest_grade)
        or (latest_pct is not None and latest_pct >= MIN_PASS_PCT - 0.01)
    )
    latest_is_zero = (
        _zero(latest_marks)
        if latest_marks is not None
        else (
            _zero(latest_grade)
            if latest_grade is not None
            else (latest_pct is not None and latest_pct <= 0.001)
        )
    )

    if highest:
        score_label = f"highest {highest[0]:.2f}/{highest[1]:.2f}"
        if latest_marks:
            score_label += f" (latest {latest_marks[0]:g}/{latest_marks[1]:g})"
    elif latest_marks:
        score_label = f"{latest_marks[0]:g}/{latest_marks[1]:g}"
        if latest_pct is not None:
            score_label += f" ({latest_pct:g}%)"
    elif latest_grade:
        score_label = f"{latest_grade[0]:.2f}/{latest_grade[1]:.2f}"
    else:
        score_label = "unknown"

    return {
        "highest": highest,
        "latest_marks": latest_marks,
        "latest_grade": latest_grade,
        "latest_pct": latest_pct,
        "highest_meets_min": highest_meets_min,
        "latest_meets_min": latest_meets_min,
        "latest_is_zero": latest_is_zero,
        "score_label": score_label,
    }


def get_links(page) -> list[str]:
    """Queue quizzes first, then theory pages (unless QUIZZES_ONLY=True)."""
    links = []
    selector_groups = [
        [".activity-item a[href*='/mod/quiz/view.php']"]
        + ([] if QUIZZES_ONLY else [".activity-item a[href*='/mod/page/view.php']"]),
        ["a[href*='/mod/quiz/view.php']"]
        + ([] if QUIZZES_ONLY else ["a[href*='/mod/page/view.php']"]),
    ]
    for selectors in selector_groups:
        for sel in selectors:
            for el in page.locator(sel).all():
                href = el.get_attribute("href")
                if not href:
                    continue
                full_url = urljoin(page.url, href).split("#")[0]
                if full_url not in links:
                    links.append(full_url)
        if links:
            break
    return links


def handle_lesson_page(page) -> bool:
    """View page, click 'Mark as done'/'Mark as read' if present, and wait briefly to confirm."""
    if "login" in page.url.lower():
        print("  -> [WARN] Redirected to login page! Re-login in Brave and re-run.", flush=True)
        return False

    time.sleep(0.4)
    mark_btn = page.locator(MARK_BTN_SEL).first
    try:
        if mark_btn.is_visible():
            mark_btn.evaluate(
                "el => { el.scrollIntoView({block: 'center', behavior: 'instant'}); el.click(); }"
            )
            print("  -> Clicked 'Mark as done/read'", flush=True)
            for _ in range(15):
                time.sleep(0.2)
                try:
                    if not page.locator(MARK_BTN_SEL).first.is_visible():
                        break
                except Exception:
                    break
        else:
            print("  -> Viewed (auto-completed or already done)", flush=True)
        return True
    except Exception as e:
        print(f"  -> [WARN] Lesson page issue (will retry): {e}", flush=True)
        return False


def solve_attempt_pages(
    page,
    is_single_attempt: bool,
    eliminated_opts: dict[str, set[str]],
    failed_combos: set[frozenset],
    attempt_history: list[dict],
    retry_num: int,
) -> tuple[bool, dict[str, str]]:
    """Solve pages, click Finish attempt, fast-click both Submit buttons, confirm redirect."""
    chosen_by_qkey: dict[str, str] = {}
    returned_from_summary = False

    for page_num in range(1, 26):
        st = wait_for_condition(
            page,
            lambda s: s["hasQue"] or s["hasSubmit"] or s["hasReturn"],
            label="quiz questions or summary buttons",
            timeout_s=WAIT_TIMEOUT_S,
        )
        if st is None:
            return False, chosen_by_qkey

        if st["hasQue"]:
            q_blocks = page.locator(".que").all()
            questions = []
            radio_map = {}

            for idx, qb in enumerate(q_blocks, start=1):
                q_text_loc = qb.locator(".qtext")
                if q_text_loc.count() == 0:
                    continue
                q_text = q_text_loc.inner_text().strip()
                rows = [
                    row
                    for row in qb.locator(".answer > div").all()
                    if row.locator("input[type='radio']:not([value='-1'])").count() > 0
                ]
                if not rows:
                    print(f"  -> Q{idx}: [SKIP] Non-MCQ question.", flush=True)
                    continue

                options = [row.inner_text().strip() for row in rows]
                radios = [
                    row.locator("input[type='radio']:not([value='-1'])").first
                    for row in rows
                ]
                q_id = str(idx)
                questions.append(
                    {
                        "id": q_id,
                        "question": q_text,
                        "q_key": norm_text(q_text),
                        "options": options,
                        "opt_norms": [norm_option(opt) for opt in options],
                    }
                )
                radio_map[q_id] = radios

            if questions:
                print(
                    f"  -> [SCRAPED] Page {page_num}: {len(questions)} MCQ(s). Calling {PRIMARY_PROVIDER}...",
                    flush=True,
                )
                proposed = ask_llm(questions, eliminated_opts, attempt_history, retry_num)
                final_indices = enforce_novel_choices(
                    questions, proposed, eliminated_opts, failed_combos
                )

                for q, opt_idx in zip(questions, final_indices):
                    radio = radio_map[q["id"]][opt_idx]
                    radio.evaluate(
                        """el => {
                            el.scrollIntoView({block: 'center', behavior: 'instant'});
                            el.click();
                            if (!el.checked) {
                                el.checked = true;
                                el.dispatchEvent(new Event('input', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                            }
                        }"""
                    )
                    checked = radio.is_checked()
                    letter = chr(ord("a") + opt_idx)
                    clean_opt = re.sub(r"\s+", " ", q["options"][opt_idx]).strip()[:45]
                    chosen_by_qkey[q["q_key"]] = q["opt_norms"][opt_idx]
                    print(
                        f"  -> [SELECTED] Q{q['id']}: '{letter}' ({clean_opt}) checked={checked}",
                        flush=True,
                    )
                    brief_delay()

            st = probe_page(page) or st
            if st["hasNext"]:
                old_href = st["href"]
                old_qheader = st["qHeader"]
                print("  -> [CLICKING] Next page", flush=True)
                click_control(page, "next")
                nxt = wait_for_condition(
                    page,
                    lambda s: (
                        s["href"] != old_href
                        or (s["qHeader"] and s["qHeader"] != old_qheader)
                        or s["hasSubmit"]
                        or s["hasReturn"]
                    ),
                    label="next quiz page",
                    timeout_s=WAIT_TIMEOUT_S,
                    retry_action="next",
                    same_page_check=lambda s: s["href"] == old_href and s["hasNext"],
                )
                if nxt is None:
                    return False, chosen_by_qkey
                continue

            if st["hasFinish"]:
                old_href = st["href"]
                print("  -> [CLICKING] Finish attempt ...", flush=True)
                click_control(page, "finish")
                summary_st = wait_for_condition(
                    page,
                    lambda s: s["hasSubmit"] or s["hasReturn"],
                    label="'Submit all and finish'",
                    timeout_s=WAIT_TIMEOUT_S,
                    retry_action="finish",
                    same_page_check=lambda s: s["href"] == old_href and s["hasFinish"],
                )
                if summary_st is None:
                    return False, chosen_by_qkey
                st = summary_st

        if st["hasSubmit"] or st["hasReturn"]:
            if st["summaryHasUnanswered"] and not returned_from_summary:
                if st["hasReturn"]:
                    print("  -> [RETURN] Unanswered item(s) on summary; clicking 'Return to attempt'...", flush=True)
                    returned_from_summary = True
                    old_href = st["href"]
                    click_control(page, "return")
                    ret = wait_for_condition(
                        page,
                        lambda s: s["hasQue"],
                        label="quiz questions",
                        timeout_s=WAIT_TIMEOUT_S,
                        retry_action="return",
                        same_page_check=lambda s: s["href"] == old_href and s["hasReturn"],
                    )
                    if ret is None:
                        return False, chosen_by_qkey
                    continue
                print("  -> [WARN] Unanswered item(s) on summary and no Return button; stopping.", flush=True)
                return False, chosen_by_qkey
            break
    else:
        print("  -> [WARN] Hit 25-page safety limit.", flush=True)
        return False, chosen_by_qkey

    if is_single_attempt:
        input("\n[ALERT] Single-attempt assignment! Review in Brave, then press Enter to continue...")
        return True, chosen_by_qkey

    if not st["hasSubmit"]:
        st = wait_for_condition(
            page,
            lambda s: s["hasSubmit"],
            label="'Submit all and finish' (1st)",
            timeout_s=WAIT_TIMEOUT_S,
        )
        if st is None:
            return False, chosen_by_qkey

    old_href = st["href"]
    print("  -> [CLICKING] Submit all and finish (1st - page)", flush=True)
    click_control(page, "submit_page")

    t_submit = time.time()
    retried_js = False
    retried_mouse = False
    outcome = None
    modal_st = None

    while time.time() - t_submit < MODAL_WAIT_S:
        cur = probe_page(page)
        if cur is not None:
            if cur["hasModalConfirm"]:
                modal_st = cur
                outcome = "modal"
                print(
                    f"  -> [READY] 2nd 'Submit all and finish' modal ({time.time() - t_submit:.2f}s)",
                    flush=True,
                )
                break
            if is_result_state(cur):
                outcome = "submitted"
                print(
                    f"  -> [SUBMITTED] Direct redirect ({time.time() - t_submit:.2f}s): {cur['href']}",
                    flush=True,
                )
                break

            elapsed = time.time() - t_submit
            if cur["href"] == old_href and cur["hasSubmit"]:
                if not retried_js and elapsed >= 1.5:
                    retried_js = True
                    print(
                        f"  -> [RETRY] Modal not open after {elapsed:.1f}s; clicking 1st 'Submit all and finish' again...",
                        flush=True,
                    )
                    click_control(page, "submit_page")
                elif not retried_mouse and elapsed >= 3.5:
                    retried_mouse = True
                    print(
                        f"  -> [RETRY] Dispatching mouse events on 1st 'Submit all and finish' ({elapsed:.1f}s)...",
                        flush=True,
                    )
                    click_control(page, "submit_page", dispatch_mouse=True)
        time.sleep(POLL_INTERVAL_S)

    if outcome == "submitted":
        return True, chosen_by_qkey

    if outcome != "modal" or modal_st is None:
        print(f"  -> [WARN] Confirmation modal did not appear within {MODAL_WAIT_S}s on {page.url}", flush=True)
        return False, chosen_by_qkey

    old_href = modal_st["href"]
    t_modal = time.time()
    print("  -> [CLICKING] Submit all and finish (2nd - modal confirm)", flush=True)
    click_control(page, "submit_modal")

    after_st = wait_for_condition(
        page,
        is_result_state,
        label="quiz result page",
        timeout_s=WAIT_TIMEOUT_S,
        retry_action="submit_modal",
        retry_after_s=10.0,
        same_page_check=lambda s: s["href"] == old_href and s["hasModalConfirm"],
    )
    if after_st is None:
        return False, chosen_by_qkey

    print(
        f"  -> [SUBMITTED] ({time.time() - t_modal:.2f}s) Now on: {after_st['href']}",
        flush=True,
    )
    return True, chosen_by_qkey


def handle_quiz(page, url: str) -> bool:
    eliminated_opts: dict[str, set[str]] = {}
    failed_combos: set[frozenset] = set()
    attempt_history: list[dict] = []

    for retry_num in range(MAX_ATTEMPTS):
        check_pause()

        st = probe_page(page)
        if st is None or "view.php" not in st["href"]:
            page.goto(url, wait_until="domcontentloaded", timeout=90000)

        st = wait_for_condition(
            page,
            lambda s: (
                s["hasContinue"]
                or s["hasReattempt"]
                or s["hasAttempt"]
                or s["hasScore"]
                or s["isLogin"]
            ),
            label="quiz view page",
            timeout_s=WAIT_TIMEOUT_S,
        )
        if st is None:
            return False
        if st["isLogin"]:
            print("  -> [WARN] Redirected to login page! Re-login in Brave and re-run.", flush=True)
            return False

        scores_before = parse_quiz_scores(page)

        if st["hasContinue"]:
            action = "continue"
        elif st["hasReattempt"]:
            is_passing = scores_before["highest_meets_min"] or (
                scores_before["highest"] is None and scores_before["latest_meets_min"]
            )
            if is_passing:
                print(
                    f"  -> [DONE/SKIP] Score meets target ({scores_before['score_label']} >= {MIN_PASS_PCT:g}%); moving to next item.",
                    flush=True,
                )
                return True
            print(
                f"  -> [RE-ATTEMPT] Score is {scores_before['score_label']} (< {MIN_PASS_PCT:g}% target); re-attempting...",
                flush=True,
            )
            action = "reattempt"
        elif st["hasAttempt"]:
            action = "attempt"
        else:
            print(
                f"  -> [SKIP] No attempt/re-attempt button found ({scores_before['score_label']}).",
                flush=True,
            )
            return True

        page_text = (page.locator("body").inner_text() or "").lower()
        is_single_attempt = "attempts allowed: 1" in page_text

        old_href = st["href"]
        print(f"  -> [ATTEMPT {retry_num + 1}/{MAX_ATTEMPTS}] Clicking '{action}'", flush=True)
        click_control(page, action)

        entered = wait_for_condition(
            page,
            lambda s: s["hasStartModal"] or s["hasQue"] or s["hasSubmit"] or s["hasReturn"],
            label="quiz attempt / Start modal",
            timeout_s=WAIT_TIMEOUT_S,
            retry_action=action,
            same_page_check=lambda s: (
                s["href"] == old_href
                and (s["hasContinue"] or s["hasReattempt"] or s["hasAttempt"])
            ),
        )
        if entered is None:
            return False

        if entered["hasStartModal"]:
            print("  -> [CLICKING] Start attempt (modal)", flush=True)
            click_control(page, "start_modal")
            entered = wait_for_condition(
                page,
                lambda s: s["hasQue"] or s["hasSubmit"] or s["hasReturn"],
                label="quiz questions",
                timeout_s=WAIT_TIMEOUT_S,
                retry_action="start_modal",
                retry_after_s=10.0,
                same_page_check=lambda s: s["hasStartModal"],
            )
            if entered is None:
                return False

        print(f"  -> [ENTERED] {entered['href']}", flush=True)

        ok, chosen_by_qkey = solve_attempt_pages(
            page,
            is_single_attempt,
            eliminated_opts,
            failed_combos,
            attempt_history,
            retry_num,
        )
        if not ok or is_single_attempt:
            return ok

        st_after = probe_page(page)
        scores = parse_quiz_scores(page)
        if st_after is None or "view.php" not in st_after["href"]:
            if scores["latest_meets_min"]:
                print(
                    f"  -> [PASS] ({scores['score_label']} >= {MIN_PASS_PCT:g}%) Moving on.",
                    flush=True,
                )
                return True
            page.goto(url, wait_until="domcontentloaded", timeout=90000)
            st_after = wait_for_condition(
                page,
                lambda s: s["hasReattempt"] or s["hasAttempt"] or s["hasScore"],
                label="quiz score page",
                timeout_s=WAIT_TIMEOUT_S,
            )
            if st_after is None:
                return False
            scores = parse_quiz_scores(page)

        print(f"  -> [SCORE] {scores['score_label']}", flush=True)

        if scores["highest_meets_min"] or scores["latest_meets_min"]:
            print(
                f"  -> [PASS] Reached {MIN_PASS_PCT:g}%+ target! Moving on.",
                flush=True,
            )
            return True

        if chosen_by_qkey:
            combo = frozenset(chosen_by_qkey.items())
            failed_combos.add(combo)
            attempt_history.append(
                {
                    "choices_by_qkey": chosen_by_qkey,
                    "score_label": scores["score_label"],
                }
            )
            if scores["latest_is_zero"]:
                for q_key, opt_n in chosen_by_qkey.items():
                    eliminated_opts.setdefault(q_key, set()).add(opt_n)
                print("  -> [ELIMINATED] Score was 0; ruled out all options picked this attempt.", flush=True)

        print(
            f"  -> [BELOW {MIN_PASS_PCT:g}%] Re-attempting with updated constraints...",
            flush=True,
        )

    print(
        f"  -> [MAX ATTEMPTS] Reached {MAX_ATTEMPTS} attempts without reaching {MIN_PASS_PCT:g}%. Leaving unsaved in state.json and moving on.",
        flush=True,
    )
    return False


def main():
    if not GROQ_API_KEY and not GEMINI_API_KEY:
        raise RuntimeError("Missing GROQ_API_KEY and GEMINI_API_KEY in .env")

    completed = load_state()

    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp("http://localhost:9222")
        except Exception:
            raise RuntimeError(
                "Could not connect to Brave on port 9222. "
                "Launch Brave with --remote-debugging-port=9222 first."
            )

        context = browser.contexts[0]
        page = next(
            (pg for pg in context.pages if LMS_HOST in pg.url),
            None,
        )
        if not page:
            raise RuntimeError(
                f"No {LMS_HOST} tab found! Open your subject page in Brave first."
            )

        print(f"[CONNECTED] {page.url}", flush=True)
        links = get_links(page)

        if START_QUIZ_ID:
            if not any("/mod/quiz/" in u and get_quiz_id(u) == START_QUIZ_ID for u in links):
                page.goto(
                    f"https://{LMS_HOST}/mod/quiz/view.php?id={START_QUIZ_ID}",
                    wait_until="domcontentloaded",
                    timeout=90000,
                )
                brief_delay()
                links = get_links(page)

            start_idx = next(
                (i for i, u in enumerate(links) if "/mod/quiz/" in u and get_quiz_id(u) == START_QUIZ_ID),
                None,
            )
            if start_idx is not None:
                print(
                    f"[START] Skipping {start_idx} earlier item(s); starting at id={START_QUIZ_ID}.",
                    flush=True,
                )
                links = links[start_idx:]

        n_quiz = sum(1 for u in links if "/mod/quiz/" in u)
        n_page = sum(1 for u in links if "/mod/page/" in u)
        print(
            f"[FOUND] {len(links)} activity link(s) ({n_quiz} quiz, {n_page} theory page; "
            f"QUIZZES_ONLY={QUIZZES_ONLY}, PRIMARY={PRIMARY_PROVIDER}, MIN_PASS={MIN_PASS_PCT:g}%).",
            flush=True,
        )

        try:
            for idx, url in enumerate(links, start=1):
                check_pause()
                if url in completed:
                    continue

                print(f"\n[{idx}/{len(links)}] Processing: {url}", flush=True)
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=90000)
                except Exception as e:
                    print(f"  -> [SKIPPED] Load failed: {e}", flush=True)
                    continue

                if "/mod/page/" in url:
                    if handle_lesson_page(page):
                        completed.add(url)
                        save_state(completed)
                elif "/mod/quiz/" in url:
                    if handle_quiz(page, url):
                        completed.add(url)
                        save_state(completed)

            print("\n[DONE] Finished all queued activities!", flush=True)
        except KeyboardInterrupt:
            print("\n[STOPPED] Progress saved to state.json.", flush=True)
            save_state(completed)


if __name__ == "__main__":
    main()