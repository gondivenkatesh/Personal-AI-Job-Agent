# Personal AI Job Agent

A private, single-user FastAPI dashboard for reviewing job listings, comparing them with a locally stored profile, preparing application forms, and tracking each task in SQLite. There is no registration or multi-user feature. By default the server binds only to `127.0.0.1`.

## What it does

- Accepts up to 100 HTTP(S) job URLs per batch, removes duplicate URLs, and creates independent SQLite tasks.
- Processes tasks with configurable concurrency and retries. A job page that cannot be read is marked `NEEDS_MANUAL_ACTION`.
- Reads pages using a persistent Playwright Chromium profile. Sign in manually in the opened browser when a portal requires authentication.
- Uses Groq structured JSON analysis and answer drafting when configured. Without a key, it runs in demo mode with conservative visible-text extraction and does not invent requirements or profile details.
- Ranks jobs deterministically using only skills explicitly saved in structured profile fields; arbitrary resume-text words are not treated as candidate skills. Unknown education or experience data stays unknown.
- Accepts PDF and DOCX resumes up to 15 MB, extracts text locally, and lets you review/edit structured profile fields before saving. Groq extraction is opt-in per upload.
- Prepares supported form fields and a resume upload for review. It does not answer sensitive eligibility/assessment fields, solve CAPTCHA/OTP, or click Submit while preparing.
- Requires **Approve details** and then a separate **Submit application** action. The prepared browser page must remain open to submit.
- Keeps application history, screenshots, and browser session data locally.

## Setup

Requires Python 3.11 or newer. From the project directory:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m playwright install chromium
Copy-Item .env.example .env
python run.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) and the API docs at [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs). The SQLite database is initialized automatically on startup.

Optional AI configuration in `.env`:

```dotenv
GROQ_API_KEY=your-key
GROQ_MODEL=openai/gpt-oss-120b
```

When AI is enabled, job text and relevant profile/resume facts are sent to the Groq API (`https://api.groq.com/openai/v1`) to analyze jobs and draft answers. Resume parsing sends extracted resume text to Groq only when you select the explicit opt-in in the Resume panel; otherwise local extraction is used. Job match scoring is deterministic and local; Groq classifies skills as mandatory or preferred, but does not calculate the numeric score. Keep `.env` private. Without a Groq key, the app still starts and explains that it is using demo mode.

### Job match scores

The local matcher assigns 65% weight to mandatory skills, 15% to preferred skills, 10% to education, and 10% to explicit years of experience. Exact skill matches receive full component credit; a phrase-level partial match receives half credit. Education and experience receive credit only when the job states a comparable requirement and the profile explicitly provides the corresponding fact. Unknown components are excluded and the remaining weights are rescaled. Categories are Excellent (85–100), Good (70–84), Partial (40–69), and Poor (0–39). Jobs are listed by score, highest first; each result includes its component breakdown and explanation. The matcher uses structured profile skill fields rather than treating arbitrary words in extracted resume text as skills.

Other settings: `MAX_CONCURRENCY` (default `2`, capped at `8`), `MAX_RETRIES` (default `2`), `HEADLESS` (default `false`), and `PORT` (default `8000`). `HOST` is accepted only when it is a loopback address; other values are forced to `127.0.0.1`. Do not expose this personal instance to a public network.

## Safe browser workflow

1. Add job links and let each task analyze independently.
2. Check the match details and choose **Prepare form for review**.
3. Inspect the browser, screenshot, filled fields, unsupported fields, and generated answers. Edit answers in the dashboard and provide missing facts yourself.
4. Choose **Approve details**. This only records your approval; it does not submit.
5. Choose **Submit application** separately if you want to send the application.

The browser uses `browser-profile/` for its persistent sign-in session. Do not share that folder. Browser navigation is limited to public HTTP(S) destinations. For portal-specific behavior, register a `SiteAdapter` in `backend/browser/site_adapters.py`; do not implement security or assessment bypasses.

## API overview

- `GET /api/health`
- `GET` / `PUT /api/profile`
- `POST /api/profile/resume` or `POST /api/profile/resume/parse` (multipart `file`; optional `use_ai=true`): validate, extract, stage, and return a review draft without changing the saved profile
- `POST /api/profile/resume/save` (`{"staged_id":"…","profile":{…}}`): save the reviewed profile fields and replace the active resume
- `DELETE /api/profile/resume/stage/{staged_id}`: discard a pending review upload
- `POST /api/jobs/bulk` (`{"urls": ["https://…"]}`)
- `GET /api/applications?status=WAITING_FOR_APPROVAL`
- `POST /api/applications/{id}/reprocess`: recompute the match for the existing saved job record without a browser or external API call
- `POST /api/applications/{id}/retry`: retry analysis for failed or manual-action tasks by revisiting the URL
- `POST /api/applications/{id}/prepare`
- `POST /api/applications/{id}/approval` (`{"decision":"approve"}` or `reject`)
- `POST /api/applications/{id}/submit` (requires recorded approval)
- `POST /api/answers/generate`
- `PUT /api/answers/reusable` (`{"question":"…","answer":"…"}`)

Endpoints reject non-loopback clients and cross-origin requests. No API key is exposed to frontend JavaScript. The profile endpoint serves extracted resume text to the local dashboard for your review. Resume uploads are limited to 15 MB; corrupted or password-protected PDFs and invalid DOCX files are rejected. Staged review files cannot be saved after one hour and are cleaned up on the next upload or save attempt. Extracted facts are checked against the source text before being proposed; verify model-extracted values before saving. Structured skills saved from the resume feed the local job matcher. Education entries and work experience are stored locally as structured profile data.

Profile updates are merged: omitted, blank, null, and empty-list values do not erase saved fields. To explicitly clear a field through `PUT /api/profile`, include its name in `clear_fields`; the dashboard creates that list only when you blank a previously populated field and save. JSON list fields accept `[]` and object entries with optional keys.

## Tests

```powershell
python -m pytest -q
```

Form filling and live job-site behavior depend on the target site's markup, login state, and accessibility to Playwright. A real external application should be reviewed manually; use a permitted test form for browser validation.

Groq authentication, quota, connection, and service errors are reported without including the API key. AI-enabled requests send job-page text and selected profile/resume facts to Groq; do not enable AI mode if that data transfer is not acceptable.

## Local data

- `data/applications.db`: profile, tasks, answers, and task history
- `data/resumes/`: uploaded PDF/DOCX resumes and temporary staged review files
- `browser-profile/`: persistent Chrome cookies/session
- `screenshots/`: prepared-form screenshots
- `logs/application.log`: operational errors (never logs API keys or passwords)

These are ignored by Git. Back up or delete them yourself when needed.
