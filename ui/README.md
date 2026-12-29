# QA Harness UI

A small web app in front of the harness. Give it a site URL or a user story; it walks
the fourteen stages of `qa-run` and shows every stage, its status and what it wrote,
then hands you the final report.

```
python3 ui/server.py            # http://127.0.0.1:8765
python3 ui/server.py --port 9000
```

## Run it locally

Written for a clean clone on macOS. You need Python 3.10 or newer (tested on 3.10.12
and 3.12), Node 18 or newer with npm, and Google Chrome installed. Playwright drives your installed Chrome, so it
downloads no browsers.

```bash
# 1. get the code
git clone https://github.com/Amromoussa2211/harness.git
cd harness
git checkout feat/qa-harness-ui

# 2. Python: the harness needs PyYAML, the UI needs nothing else
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip pyyaml

# 3. the Playwright target project the harness runs specs in
cd ui/workspace && npm install && cd ../..

# 4. the model key — any one of these
export OPENROUTER_API_KEY=sk-or-v1-...      # this shell only
# or:  printf '%s' 'sk-or-v1-...' > ui/openrouter.key     (git-ignored, mode 600)
# or:  paste it in Settings → API key                      (kept in ui/settings.json)

# 5. start it
python3 ui/server.py
```

Open <http://127.0.0.1:8765>, put a site in **Site to test** and press **Run the
harness**. A run takes a few minutes with a free model, because eight of the fourteen
stages ask a model for something.

Without a key the UI still works: every AI stage says it used the noop model and the
report says so. Add the key when you want real output.

Everything the app writes is created on first use and git-ignored:
`ui/settings.json` (provider settings, optional key), `ui/integrations.json` (tracker
tokens), `runs/<run-id>/run.json` (run state and log), `projects/ui-<run>/` (the
project.yaml and story a run is driven from) and `shared-state/<story>/` (the
harness's own artifacts). Delete any of them and the app recreates it.

If something is missing the UI says so in the top bar: `playwright not installed`
means step 3 was skipped, `no OpenRouter key yet` means step 4 was skipped, and
`chrome` means the browser was not found on `PATH`.

### Mobile web

**Target** in the new-run form switches the same Playwright engine to a phone: iPhone
13 (390×844), Pixel 5 (393×851) or a plain Android phone (360×800). The run gets the
device viewport and user agent, the intake fetches the page with the phone user agent,
and the story records whether the page declares a viewport meta tag, uses responsive
media queries or has a mobile nav pattern. The choice is stored with the run, so a
report always says which device it was for. `QA_DEVICE` is the environment variable
behind it if you drive the harness without the UI.

### Native Android (adb + Appium)

Native is a local-device path, not a hosted one: it drives a phone that `adb` can see
on the machine running the harness. On a hosted URL it will always show as
unavailable, which is expected; mobile web still works there.

```bash
brew install --cask android-platform-tools   # gives you adb
npm install -g appium
appium driver install uiautomator2
adb devices                                  # unlock the phone, enable USB debugging,
                                             # then accept the prompt on the phone
```

`adb devices` must list your phone with the word `device` next to it. Then pick
**Android (native)** under **Target**. The button stays disabled, with the reason on
it, until adb sees a device *and* Appium with the uiautomator2 driver is installed —
the UI never falls back to web silently.

What is wired in this build: the adb/Appium detection, the per-run platform setting,
the device recorded in the project file, and the refusal path with its reason. The
Appium execution itself is **not** implemented yet, so a native run is refused with
that message rather than quietly executed as a web run. Mobile web is complete.

Standard library only. PyYAML is the one dependency and `qa-run` already needs it.

## What a run does

1. **Site intake** (URL runs). The server fetches the page the way a visitor would and
   records what is actually there: HTTP status, final URL, title, meta description,
   headings, links, forms. Those facts go into the story file as notes, so the stages
   reason about the real page instead of an invented one. An unreachable site stops
   here and waits for you to continue or fix the URL.
2. **Story + project files.** It writes `projects/ui-<run>/project.yaml` and
   `projects/ui-<run>/stories/STORY-<run>.md` — the two files `qa-run` expects — with
   the URL as `app_url` and the Playwright workspace as the target repository.
3. **The fourteen stages**, one `qa-run` invocation per stage, so the page updates as
   each one lands. A stage that blocks (for example, no Playwright installed) is shown
   with its reason and the run carries on to the final report instead of dying there.
4. **The result.** Every artifact is readable in place, the final report is rendered
   with a copy button, and the whole run downloads as a zip.

## Execution against the real site

`ui/workspace/` is a tiny Playwright project that the harness treats as the target
repository. The generated spec is copied there, run, and deleted again. One-time setup:

```
cd ui/workspace && npm install
```

If a Google Chrome / Chromium is installed, it is used (`PW_CHANNEL=chrome`), so no
browser download is needed. Otherwise run `npx playwright install chromium` once.
Without either, the execution stage reports blocked and says why.

Runs are serialised: the workspace holds one spec at a time, so a second run waits its
turn and shows "queued".

## Models

One setting, three ways to fill it (Settings, top right):

- **OpenRouter free models** (default). At run time the server reads OpenRouter's
  catalogue (`GET /api/v1/models`), keeps the free chat models, and builds a chain:
  `openrouter/free` first, then the free models by context window, then the local
  model if one is configured. Every model call walks that chain: a rate limit, a
  timeout, an error or a reply that is not JSON moves to the next model. The run view
  shows the chain and, per stage, the model that actually answered — so a fallback is
  visible rather than silent.
- **OpenAI-compatible endpoint.** Ollama, LM Studio, vLLM, or any hosted
  OpenAI-compatible API.
- **No model.** The built-in noop provider: the stages still run, with canned
  reasoning. Useful to see the pipeline without a model.

The OpenRouter key is read server-side from `OPENROUTER_API_KEY`, then
`ui/openrouter.key`, then the settings form. It is never sent back to the page and
`ui/settings.json` is git-ignored. With no key the run says so and uses noop instead
of failing at the last stage.

## Integrations (ClickUp, Jira)

A run can start from a ticket instead of a pasted story. Connect the tracker in
**Settings → Integrations**, and the new-run form grows a **Ticket** tab.

- **ClickUp** needs only an API token (Settings → Apps → API token in ClickUp). It is
  sent as a plain `Authorization` header to `api.clickup.com/api/v2`.
- **Jira** needs the site URL, the account email and an API token, sent as HTTP Basic
  auth to `<site>/rest/api/3`, falling back to `/rest/api/2` for older servers.
- Both are checked against the vendor's own `/myself` endpoint before anything is
  stored, so a wrong token fails on the Connect button instead of mid-run.
- With both connected, the panel has a switch for which one runs use; the ticket form
  also lets you pick per run.
- **Revoke** deletes the stored token from disk. It is not just hidden.

The ticket's title, description and acceptance criteria become the story. Acceptance
criteria come from the ticket body (an "Acceptance Criteria" block) and from a custom
field named like it when the ticket has one. Jira Cloud descriptions arrive in
Atlassian Document Format and are flattened to plain text.

**Where tokens live.** `ui/integrations.json`, which is git-ignored, written mode 600
where the filesystem allows it, and never returned to the page: the page only learns
"connected", the account name and the last four characters. There is no route from the
API back to the token, because the server makes the vendor call itself. Deleting the
file disconnects both trackers.

Two environment variables exist only as test seams, so the flow can be walked against a
local stub: `CLICKUP_API_BASE` and `JIRA_API_BASE`.

## Projects and test credentials

A **project** is one site under test: a name, a base URL and, when the site sits behind a
login, the test account the run should sign in with. Create one in **Settings → Projects**,
then pick it in the new-run form; the base URL fills itself in and the run signs in before
the generated tests execute.

- Credentials are encrypted before they touch the disk. The key lives in
  `ui/.credential-key` (32 random bytes, created on first use, git-ignored). With the
  `cryptography` package installed the stored value is a Fernet token; without it the same
  value is sealed with an HMAC-SHA256 keystream and an HMAC tag, so it is still
  confidential and tamper-evident but hand-rolled. The panel says which one is in use.
- The page never gets the secret back: it learns only that credentials are saved and a
  shortened username hint.
- Deleting a project deletes its credentials with it.
- The sign-in itself is a real Playwright session (`ui/workspace/login.js`): it opens the
  base URL, finds the password field, fills the account, submits, and saves the session as
  a storage state that the test run reuses. The run view says whether the sign-in worked,
  and if the site shows a login form while the project has no credentials, the run says so
  instead of stalling at the login screen.

`ui/projects.json` holds the projects, git-ignored; `ui/workspace/.auth/` holds the saved
sessions, also git-ignored. Both are recreated as needed.

## Files

```
ui/
  server.py                 the app: intake, run driver, API, static server
  static/index.html         one page
  static/app.js             polling, rendering, markdown
  static/styles.css         two themes
  workspace/                Playwright target project (npm install once)
  settings.json             written by the app, git-ignored
  integrations.json         tracker tokens, git-ignored, never sent to the page
  projects.json             sites under test, credentials encrypted, git-ignored
  .credential-key           the key those credentials are sealed with, git-ignored
runs/<run-id>/run.json      run state and log, git-ignored
projects/ui-<run>/          project.yaml + story for the run, git-ignored
shared-state/<story>/       the harness's own artifacts
```

## API

| Method | Path | |
|---|---|---|
| GET | `/api/health` | harness, node, Playwright, browser, provider |
| GET | `/api/settings` | provider settings, key state, resolved chain |
| POST | `/api/settings` | save provider settings |
| GET | `/api/models` | refresh the free-model chain from OpenRouter |
| GET | `/api/runs` | recent runs |
| POST | `/api/runs` | `{kind:"url"\|"story"\|"ticket", url, title, story, acceptance, provider, ticket_id, mode}` |
| GET | `/api/runs/<id>` | run state: intake, stages, artifacts, report |
| GET | `/api/runs/<id>/artifact?path=` | one artifact's text |
| GET | `/api/runs/<id>/download` | zip of every artifact |
| POST | `/api/runs/<id>/continue` | continue past a failed site intake |
| POST | `/api/runs/<id>/stop` | stop a run |
| GET | `/api/projects` | projects, which one is in use, which encryption is in play |
| POST | `/api/projects/create` | `{name, base_url, username, secret, auth}` — secrets are encrypted |
| POST | `/api/projects/delete` | `{id}` — deletes the project and its credentials |
| POST | `/api/projects/active` | `{id}` — which project a run uses |
| GET | `/api/integrations` | which trackers are connected, which one runs use |
| POST | `/api/integrations/clickup` | `{token}` — check it, then store it |
| POST | `/api/integrations/jira` | `{site, email, token}` — check, then store |
| POST | `/api/integrations/revoke` | `{provider}` — delete the stored token |
| POST | `/api/integrations/active` | `{provider}` — which tracker a run uses |
| GET | `/api/ticket?provider=&id=` | fetch one ticket as story input |

## Deep links

`#/run/<run-id>` opens a run, `#/run/<run-id>/<stage>` opens it with that stage expanded.

## Notes on the harness itself

Four small fixes in the harness were needed for this to be truthful, all in the same
branch:

- `ai/provider.py`: the local provider never imported `urllib` and rejected the
  `timeout_s` the engine passes; the OpenAI provider ignored `base_url`. The
  OpenRouter chain and fallback provider are new here.
- `qa-run`: generated specs called `test.step()` at file scope, which Playwright
  rejects, and non-login stories produced a spec with no tests at all.
- `adapters/specialists.py`: a scenario with no matching test record was reported as
  passed, so a run with no tests ran green. The suite's own exit code now decides.

Everything else is additive: the `ui/` package does not change harness behaviour.
