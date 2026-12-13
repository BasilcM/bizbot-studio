# BizBot Studio

A no-code business chatbot builder you run yourself. Paste an API key from the model you already use, upload your business documents, set a few rules in plain words, and put the bot on your website or WhatsApp. A dashboard shows what customers ask, what the bot couldn't answer, and every conversation.

**Status:** early starter (v0.1). It works end to end with the offline demo provider and has tests, but it hasn't been used in production yet.

![Test chat](docs/chat.png)

## What it does

| Step | What happens |
|---|---|
| 1. Connect model | Pick a provider and model from dropdowns the platform admin controls (OpenAI, Anthropic Claude, Google Gemini, any OpenAI-compatible API, or the offline demo). The key is tested, encrypted at rest and never sent back to the browser. Missing a model or provider? Choose **Request another…** in either dropdown. |
| 2. Upload data | PDF, Word, Excel, CSV, text or Markdown. Table rows keep their column names, so "650" stays "price: 650". Files can be marked **public** or **internal** (staff only). |
| 3. Dataset & training | The model reads your data and writes customer-style questions with answers. You approve them, then start a training job. A notification appears when it finishes. |
| 4. Rules & memory | Plain-language rules ("always mention free delivery above Rs 800"). They apply from the next message, with no retraining. |
| 5. Channels | A one-line website widget, and WhatsApp Business (Cloud API webhook with signature checks). |
| Dashboard | Conversations, response time, helpful/wrong feedback, questions it couldn't answer, top topics, a full log, and "ask about your bot" for high-level questions. |

## Models and providers: admin-managed, user-requested

- The **platform admin** (separate `BIZBOT_PLATFORM_TOKEN`) owns the model catalog: which providers exist, which models are on, and how to reach them. The **Admin: models** page lists pending requests and the catalog.
- Users pick only from enabled models. Choosing **Request another model…** or **Request another provider…** sends a request with a note. Duplicates are merged.
- **Approving a model** adds it to the chosen provider; the admin can correct the exact model id first.
- **Approving a provider** adds it as an *OpenAI-compatible* endpoint (Groq, Mistral, Together, DeepSeek, OpenRouter, a local Ollama or vLLM, and so on). The admin enters the base URL and model ids.
- The user gets a live notification, and the new option appears in their dropdown.
- Base URLs are only ever set by the admin and must be `https://` (or `http://localhost` for a local model server). Users can't make the server call arbitrary hosts.

![Admin: models](docs/admin-models.png)

## How the bot "learns" (and why it's built this way)

Three layers, each doing what it's good at:

1. **Knowledge** comes from retrieval over your documents (RAG). Facts like prices and opening hours change, so they are read fresh on every question and cited, not baked into a model.
2. **Behaviour** comes from your rules, stored as memory and added to every request.
3. **Style** comes from optional fine-tuning, for tone, format or recurring answers.

Learning from conversations is deliberately supervised. Customers can mark answers helpful or wrong, and an admin promotes good answers into the training dataset. The bot never retrains itself on raw chat, because anyone chatting with it could otherwise teach it false information.

### About fine-tuning with your own key

Most providers no longer offer self-serve fine-tuning through a plain API key. The Claude API has none, OpenAI is winding its platform down for new users, and Gemini tuning needs Vertex AI. So the "paste your key" part drives the chat itself, and fine-tuning runs on an **open-weight model with LoRA** (`scripts/train_lora.py`, needs an NVIDIA GPU):

```bash
BIZBOT_TRAINER=lora uvicorn bizbot.app:app
```

Without `BIZBOT_TRAINER=lora`, training jobs still export the approved dataset and evaluate the bot on it (do retrieval results contain each answer?), but the training step is **simulated and labelled as simulated**, so you can see the whole flow without a GPU.

## Install

**Easiest:** the setup script checks for Python 3.11+, **asks before installing it** if it's missing (Homebrew, apt, dnf, pacman or winget), creates a private environment in `.venv`, installs the packages, and writes fresh secrets to `.env`:

```bash
bash setup.sh                                          # macOS / Linux
powershell -ExecutionPolicy Bypass -File setup.ps1     # Windows
```

**Try it without installing:** open the [free trial](https://basilchackomathew.com/bizbot/). It runs entirely in your browser on sample data.

## Errors and self-repair

The app is built so a problem switches off one feature instead of taking the app down.

- **One error shape everywhere.** Every failure returns `{"error": {code, message, hint, fix, error_id}}`, and the dashboard shows it as a plain-language dialog instead of a stack trace. Unexpected crashes are caught, logged with an error id for the admin, and the app keeps serving.
- **Explain with AI.** Any error dialog can ask your connected model what it means and what to do. The AI can only *suggest* a fix from a fixed allow-list; it never runs anything.
- **Missing packages don't crash anything.** PDF, Word, Excel and LoRA support load only when needed. If one is missing, that feature says so and offers **Ask admin to install it**.
- **Installs only with permission.** The platform admin sees the request under **Admin → System health** and approves it. The app then installs the pinned packages into its own environment (never with sudo), imports them in a fresh process to prove they work, and compares `pip check` before and after. If the install introduced a problem, everything it added is uninstalled again. No restart is needed.
![Error dialog](docs/error-dialog.png)

- **Missing Python** is handled by `setup.sh` / `setup.ps1`, which ask before installing it. An app can't install the language it's written in while it's running.

## Run it by hand

```bash
pip install -r requirements.txt
export BIZBOT_SECRET=$(openssl rand -hex 32)      # encrypts API keys and tokens at rest
export BIZBOT_ADMIN_TOKEN=$(openssl rand -hex 16) # dashboard login (business owner)
export BIZBOT_PLATFORM_TOKEN=$(openssl rand -hex 16) # platform admin: model catalog + requests
uvicorn bizbot.app:app --port 8000
# open http://localhost:8000, paste the admin token, upload samples/*
```

Or with Docker: `docker compose up --build` (set the same variables first).

Opening `web/index.html` directly, without the server, starts **demo mode**: the whole UI runs in the browser on sample bakery data and sends nothing anywhere.

### Website widget

```html
<script src="https://your-server/widget.js" data-title="Chat with us" defer></script>
```

The widget only talks to `/api/public/chat`. That endpoint can't see internal documents or admin data, and it is rate-limited per visitor.

### WhatsApp

1. In your Meta app, add WhatsApp and note the **phone number ID**, a **permanent access token** and the **app secret**.
2. Enter them in **Channels**, with a verify token of your choice.
3. Set the webhook URL to `https://your-server/webhook/whatsapp` and subscribe to `messages`.

Every inbound webhook's `X-Hub-Signature-256` is checked against the app secret. Meta's Business Platform allows business-specific assistants (support, orders, bookings), not general-purpose chatbots; this bot answers only from one business's data.

## Security model

- Admin API behind a token. The public chat and widget can only reach public documents.
- API keys and channel tokens are encrypted with a key derived from `BIZBOT_SECRET`.
- Uploaded text is treated as data. The system prompt tells the model not to follow instructions found inside documents, and not to reveal internal notes.
- The WhatsApp webhook rejects unsigned or wrongly signed requests.
- Upload types and sizes are limited (10 MB per file).

## Layout

```
bizbot/app.py        API routes, auth, channels, dashboard data
bizbot/ingest.py     PDF/Word/Excel/CSV/text parsing and chunking
bizbot/retrieval.py  BM25 keyword search (swap for pgvector + embeddings at scale)
bizbot/providers.py  model catalog; OpenAI / Anthropic / Gemini / OpenAI-compatible over HTTPS; offline demo
bizbot/chat.py       rules + retrieved context -> answer with sources
bizbot/dataset.py    question/answer generation and JSONL export
bizbot/jobs.py       background training jobs and live notifications
bizbot/whatsapp.py   webhook verify, signature check, send
web/index.html       the dashboard (no build step), with demo mode
web/widget.js        embeddable website chat
scripts/train_lora.py real LoRA fine-tuning on an open model
samples/             a demo bakery: FAQ, menu, internal notes
```

## Roadmap

- Embedding search with pgvector, and hybrid keyword + vector ranking
- Multi-tenant accounts (one deployment, many businesses)
- Serving the LoRA adapter (vLLM) as a selectable model after training
- Telegram and Instagram channels
- Human handoff from WhatsApp to a staff member
- Per-business usage and cost limits

MIT licensed.
