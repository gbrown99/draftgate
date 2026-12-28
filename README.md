# DraftGate

DraftGate plans code changes with AI models that run on your own computers, and it won't let anything get written until a person has approved the plan.

You upload a ZIP of a repository and describe what you want changed. One model writes a plan. A second model reads the code separately and lists what the change would touch, and the first one revises its plan to match. Then it's up to you. Once you have a patch, DraftGate checks that too before it can be downloaded.

The models run through [Ollama](https://ollama.com), so no code leaves your network.

![A planning job waiting for approval. The code analysis lists two references that don't exist.](docs/screenshots/planning-job.png)

The job in the screenshot uses sample data.

## How a job works

1. **Upload.** DraftGate unpacks the ZIP, refuses it if it finds a `.env` file, a private key or a common kind of access token, and picks the files that matter for the request.
2. **First plan.** The planning model gets the file list, the README, the dependencies and those files, with line numbers.
3. **Code analysis.** The coding model gets the same files and answers in a fixed JSON format. Every file and line it cites is looked up in the repository.
4. **Revised plan.** The planning model gets the analysis, plus a list of any citations that turned out to be made up.
5. **Approval.** You approve the plan or send it back with notes.
6. **Patch and tests.** You hand in a Git patch and the test results. Failing tests, secrets, paths outside the repository and patches that Git couldn't apply all stop it here.
7. **Final review.** DraftGate numbers every change in the patch. For each one, the planning model has to say whether you asked for it, or which other change it belongs to. Something that nobody asked for blocks the patch, even if all the tests pass. You can fix it and try again. If extras like that are the only problem, you can also read them and keep them, and the audit log shows who did.

Steps 2 to 4 run in the background and the page updates by itself.

## Details worth a look

- Models cite files and lines that don't exist. [`evidence.py`](app/services/evidence.py) checks each citation against the uploaded code and shows the bad ones to you and to the planner.
- Ollama reads about 4,000 tokens by default on most graphics cards and drops the rest of a longer prompt without an error. [`ollama_service.py`](app/services/ollama_service.py) works out how much room each prompt needs and asks for it, and refuses a prompt that can't fit.
- Tests don't show what else a patch does. In a trial, the planning model approved a patch that also wrote access tokens to a log, and its review didn't mention that line at all. So now DraftGate finds the changes itself, the answer has a place for each one, and an extra only counts if it leads back to something you asked for. [`patch_changes.py`](app/services/patch_changes.py) reads the patch.
- A model's thinking counts toward the length of its reply, and it's often longer than the answer. DraftGate leaves room for both, reviews a long patch in parts, and tells you when an answer was cut off.
- Uploaded code is never run. [`repository_intake.py`](app/services/repository_intake.py) also turns away path traversal, symbolic links, nested archives and zip bombs.
- A sign-in attempt is counted before the password is checked, in one database transaction. A burst of guesses sent at the same moment can't get past the limit of five.
- If the server stops while a model is working, the job isn't stuck. It goes back to a state with a "Try again" button.
- Only a hash of each session token is stored, passwords use Argon2id, and every form needs a CSRF token.

## Built with

Python, FastAPI, SQLite, Jinja2 and HTMX. There's no build step and the browser never talks to a model directly.

## Run it

You need Python 3.11 or newer, and Ollama with a planning model. The default is `gpt-oss:20b`, which wants about 16 GB of memory:

```
ollama pull gpt-oss:20b
```

For something smaller, pull another model and put its name in `DRAFTGATE_PLANNER_MODEL`. Run `ollama show` on it too. If its context length is below 65,536, put that number in `DRAFTGATE_CONTEXT_TOKENS`, because Ollama cuts anything longer without an error.

On Windows, in PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

On macOS or Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Then create the first administrator and start the server. It asks for a password of at least 15 characters.

```
python -m app.cli create-admin
uvicorn app.main:app
```

Open http://127.0.0.1:8000. Administrators can add accounts for other people. There's no public sign-up.

### Connect the coding model

Without a coding model, step 3 is done by hand. DraftGate gives you the prompt and you paste the answer back.

To have it run by itself, get a coding model and tell DraftGate where to find it. The default one is a 19 GB download and needs up to 25 GB of memory. What doesn't fit on the graphics card goes into normal memory.

```
ollama pull qwen3-coder:30b-a3b-q4_K_M
```

On one computer, that's the Ollama you already have:

```
DRAFTGATE_CODER_URL=http://127.0.0.1:11434
```

Two models this big rarely fit on one graphics card, so Ollama swaps them during a job. On a laptop with a 16 GB graphics card, the plan for a tiny project takes about a minute and a half, and the plan for a real one three to six minutes.

With a second computer, they don't have to take turns. I wrote [ModelTurnstile](../../../modelturnstile) for that. It's a small gateway that runs next to the coding model:

```
DRAFTGATE_CODER_URL=http://192.0.2.20:8081
DRAFTGATE_CODER_TOKEN=the-token-you-gave-modelturnstile
```

If that computer goes to sleep or drops off the network in the middle of an answer, DraftGate notices after about a minute and lets you try again.

The Status page shows whether both models can be reached.

## Settings

All of these are environment variables, and all of them are optional.

| Setting | Default | What it does |
|---|---|---|
| `DRAFTGATE_OLLAMA_URL` | `http://127.0.0.1:11434` | Where Ollama is |
| `DRAFTGATE_PLANNER_MODEL` | `gpt-oss:20b` | Writes plans and reviews patches |
| `DRAFTGATE_CODER_URL` | not set | Where the coding model is |
| `DRAFTGATE_CODER_TOKEN` | not set | Sent to the coding model's server as a bearer token |
| `DRAFTGATE_CODER_MODEL` | `qwen3-coder:30b-a3b-q4_K_M` | Reads the code |
| `DRAFTGATE_CONTEXT_TOKENS` | `65536` | The biggest context window to ask for. Lower it if a model runs out of memory or can't read that much, and DraftGate will show it less code. |
| `DRAFTGATE_DATABASE_PATH` | `data/draftgate.db` | The SQLite database |
| `DRAFTGATE_JOB_ROOT` | next to the database | Uploaded repositories and plans, kept until you delete the job |
| `DRAFTGATE_SECURE_COOKIES` | `false` | Set to `true` behind HTTPS |

The server only listens on its own computer. To share it on a network, put a reverse proxy with HTTPS in front of it.

## Tests

```
pip install -r requirements-dev.txt
pytest
```

The tests use a stand-in model server, so they don't need Ollama.

## Where things are

```
app/routers       pages and forms
app/services      models, repository uploads and the planning steps
app/templates     HTML
app/database.py   accounts, sessions and the audit log
app/security.py   passwords and signing in
tests
```

## What it doesn't do

DraftGate doesn't write the patch or run your tests. You can use any tool for that and hand in the result. It also expects one server process, because model requests run inside it.

The final review isn't proof that a patch is safe. In a small trial with the default model, it blocked patches with a planted problem 20 out of 20 times, but good ones 3 out of 12 times too. Those false alarms were mostly about small extras such as a renamed test, and long patches get more of them. Read the patch yourself as well.

## Licence

[MIT](LICENSE). The copy of HTMX in `app/static/vendor` has its own licence, 0BSD.
