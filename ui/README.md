# QA Harness UI

A small web app in front of the harness. Give it a site URL or a user story; it walks
the fourteen stages of `qa-run` and shows every stage, its status and what it wrote,
then hands you the final report.

```
python3 ui/server.py            # http://127.0.0.1:8765
python3 ui/server.py --port 9000
```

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
