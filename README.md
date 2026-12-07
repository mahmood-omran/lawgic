# Lawgic — AI Smart Contract Assistant

Upload a legal contract, check what the AI extracted, and turn the deal terms into a Solidity escrow contract you can simulate before anything is deployed.

![Lawgic overview dashboard](overview.png)

## What it does

**Contract intake.** Upload a PDF, DOCX or TXT file (up to 12 MB) or paste the contract text. The backend extracts the plain text with `pypdf` / `python-docx` and stores the document, its text and its extracted terms in SQLite.

**Term extraction.** Lawgic pulls the deal terms out of the text: the two parties, amount, currency, deadline, and the late-delivery penalty in basis points per day. It also reports which fields it found and which are missing, short quotes from the clause each value came from, and any ambiguities.

- With an AI key configured, extraction runs through OpenAI or Google Gemini with a strict JSON schema.
- Without a key, or if the model call fails, it falls back to a deterministic regex extractor, so the demo still works offline. The response says which provider produced the result.

**Human review.** Extracted terms start as `pending`. A reviewer approves them (with an optional note), which moves the contract to `reviewed`. Generation is refused until that approval exists.

**Smart contract generation.** `POST /contracts/{id}/generate` builds a Solidity escrow contract (`^0.8.20`) from the reviewed terms: an ERC-20 escrow (6-decimal token, USDC-style), the client and provider addresses, the escrow amount, the deadline as a timestamp, and a per-day late penalty capped at 100% of the amount. If the source contract mentions arbitration, or the reviewer selects it, the generated contract also gets an arbiter, a 14-day dispute window, `dispute()` and `resolve()`. The response is a draft that is not audited and not deployed.

**Simulation.** `POST /contracts/{id}/simulate` compares an on-time delivery with a 10-day-late delivery and returns the penalty and how the escrow splits between provider and client. It is a local rule calculation, not a blockchain transaction.

**Report.** `GET /contracts/{id}/report` returns the stored terms, status and timestamps with an explicit list of limitations.

**Ask, research and draft.**

- `POST /ask` answers questions about electronic contracts, e-signatures and escrow. It searches a local bilingual (Arabic/English) knowledge base first and uses the AI provider when a key is set; otherwise it answers from the local library and says so.
- `POST /research` returns a structured brief: summary, key points, considerations, things to verify in official sources, and suggested source types. No invented URLs or citations.
- `POST /draft` produces a first-draft contract (service agreement, NDA, employment, consultancy, sale, lease, or a generic letter) with `[placeholders]` for facts that were not supplied.

**Library.** `GET /library` returns the templates, the ready-made contracts and the number of knowledge-base topics.

**Accounts.** Email/username plus password registration and sign-in, with PBKDF2-SHA256 (200,000 iterations, per-user salt) and server-side session tokens. Google and GitHub OAuth are wired in behind `PUBLIC_URL`. The sign-in screen also shows an Apple button, but Apple sign-in is not configured (it needs an Apple Developer account), and the app says so if you click it.

`GET /health` reports database, AI provider and knowledge-base status, and `GET /ai/ping` sends one tiny request to check that the configured key actually works.

## Tech stack

- **Backend:** FastAPI, SQLite (`sqlite3`), Pydantic models, `python-dotenv`.
- **Text extraction:** `pypdf` for PDF, `python-docx` for DOCX, plain read for TXT.
- **AI (optional):** OpenAI Python SDK, or Google Gemini / Vertex via plain HTTP.
- **Frontend:** one self-contained `lawgic.html` with React bundled inline and JSX already compiled, served by the same FastAPI app. No build step and no CDN.
- **Contracts:** Solidity source generated as text; nothing is compiled or deployed.

## Run it locally

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env             # optional: add AI or OAuth keys
uvicorn main:app --reload
```

Then open <http://127.0.0.1:8000>. The root redirects to `/app`, which serves `lawgic.html`, so `lawgic.html` must stay in the same folder as `main.py`. Interactive API docs are at `/docs`.

Screenshots of the sign-in screen and the dashboard are [`sign-in.png`](sign-in.png) and [`overview.png`](overview.png).

## Configuration

Everything in `.env` is optional. With an empty `.env` the app runs on the rule-based extractor and the local knowledge base, and OAuth buttons report that they are not configured.

| Variable | What it does |
| --- | --- |
| `AI_PROVIDER` | `openai` or `gemini`. Leave empty to auto-detect from whichever key is present. |
| `OPENAI_API_KEY` | Enables the OpenAI provider. `openai` is only needed as a package if you use this provider. |
| `OPENAI_MODEL` | Default `gpt-4.1-mini`. |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | Enables the Gemini provider. |
| `GEMINI_MODEL` | Default `gemini-2.5-flash`. |
| `GEMINI_BASE_URL` | Optional custom base URL for a proxy or Vertex-compatible endpoint. |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth sign-in. |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | GitHub OAuth sign-in. |
| `PUBLIC_URL` | Public base URL used to build OAuth redirect URIs, e.g. `https://lawgic.example.com`. Defaults to `http://127.0.0.1:8000`. |

The OAuth redirect URIs to register are `{PUBLIC_URL}/auth/google/callback` and `{PUBLIC_URL}/auth/github/callback`.

The knowledge base and contract templates load from `kb_data.json` next to `main.py`. That file is not part of this repository; without it the library starts empty and Ask falls back to the AI provider (or to a "no match in the local library" message when no key is set).

## Project structure

```
main.py            FastAPI backend: contracts, extraction, Solidity generation,
                   simulation, knowledge base, Ask/research/draft, accounts, OAuth.
                   It also serves the frontend.
lawgic.html        Single-file React frontend (sign-in, dashboard, Smart Contract
                   Studio, Lawyer Sandbox, Library, Analytics).
requirements.txt   Python dependencies.
.env.example       Every supported environment variable.
overview.png       Dashboard screenshot used at the top of this README.
sign-in.png        Sign-in screen screenshot.
lawgic.db          Created on first run. Not committed.
uploads/           Uploaded contract files. Created on first run. Not committed.
```

## Credits

Created by **Mahmoud Omran**, with **Mohamed Medhat** and **Yousef Shahin**, and legal engineer **Abdelrahman Saeed**. Built for the Huawei ICT Competition.

## Not legal advice

Lawgic is a technical demo. Extraction is a language-model or pattern-matching guess and can be wrong; generated Solidity is an unaudited draft; simulations are arithmetic, not on-chain behaviour. Nothing here is legal advice, and a qualified lawyer should review both the document and any generated code before it is used or deployed.

## License

MIT — see [LICENSE](LICENSE).
