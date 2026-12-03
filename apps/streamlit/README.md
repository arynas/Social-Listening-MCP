# Streamlit demo

A small web page for the same tools that Open WebUI uses. It talks to the running MCP server and to an
OpenAI-compatible model. For Social Listening, the model selects the tools and arguments, and Streamlit
formats the factual answer from their results. Each tool call shows its arguments and raw result.

One chat, like Open WebUI. Tools are off by default, so the model first answers as a plain chatbot.
Switch tools on inside the chat with **➕ Tools**:

| Tool group | Tools | What you get |
|---|---|---|
| Social Listening | `news_recap`, `compare_keywords`, `entity_trend`, `detect_spikes`, `social_recap` | Answers with numbers from the data |
| Krakatau reports | `build_report`, `report_status` | A 4-slide outline with an approval link; after you approve on the server's page, "Cek status laporan" and PPTX/PDF download buttons |
| Final review | `get_analyst_final_review` (read-only) | Status, version and simulated delivery of an Open Analyst final review, with the review page link. Decisions are made only on the review page |

Shortcut buttons switch on the matching group and send a ready question at once: **Tanya data** (banjir,
1–14 Oct 2026), **Laporan** (Krakatau, 1–14 Sep 2026) and **Status final review** (review `e4753a09…`).
Every answer shows the tool panel next to it: tool name, the arguments and the raw data.

## Requirements

- The MCP server with reports enabled, on Streamable HTTP (see "Serve checked reports over MCP" in the main
  README). Default `http://127.0.0.1:8769/mcp`.
- For the Final review tab: `python -m slmcp.final_review serve --db ...` (default `http://127.0.0.1:8771/mcp`).
- An OpenAI-compatible chat endpoint that supports tool calls, for example llama.cpp `llama-server --jinja`.

## Run

```bash
.venv/bin/pip install -e ".[streamlit]"
.venv/bin/streamlit run apps/streamlit/app.py --server.address 127.0.0.1 --server.port 8501 \
  --server.headless true --client.toolbarMode minimal
```

Open http://127.0.0.1:8501. Keep `--server.address 127.0.0.1`: the page has no login.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `SLMCP_MCP_URL` | `http://127.0.0.1:8769/mcp` | Data and report tools |
| `SLMCP_REVIEW_MCP_URL` | `http://127.0.0.1:8771/mcp` | Final review service |
| `SLMCP_SOURCES_CONFIG` | (none) | Path to the optional data source picker YAML |
| `SLMCP_QWEN_BASE_URL` | `http://127.0.0.1:8000/v1` | Default model endpoint |
| `SLMCP_QWEN_MODEL` | `Qwen3.6-27B-Q4_K_M.gguf` | Default model ID |
| `SLMCP_QWEN_KEY_ENV` | (none) | Name of the variable that holds the endpoint key, if it needs one |
| `TORCONS_BASE_URL` | (none) | Adds a second, hosted model to the menu when set |
| `TORCONS_MODEL` or `MODEL_NAME` | `Torcons-Pax` | Hosted model ID |
| `TORCONS_API_KEY` | (none) | Hosted model key |

The app reads keys from the environment by name and never shows or stores them. Keep key files such as
`.env.torcons` out of git (`.env.*` is ignored). Requests use temperature 0. The default model gets
`chat_template_kwargs.enable_thinking = false` so answers are not hidden in reasoning blocks.

## Data source picker (optional)

Set `SLMCP_SOURCES_CONFIG` to an operator-managed YAML file. The `default` entry uses
`SLMCP_MCP_URL` and has access to the configured report and final review services. Give each
additional source its own loopback MCP URL and set the named access-code variable in the Streamlit
process environment. Keep the code out of YAML.

```yaml
default:
  label: Public snapshot
  today: 2026-10-15
example_live:
  label: Example live
  mcp_url: http://127.0.0.1:8779/mcp
  access_code_env: EXAMPLE_SOURCE_ACCESS_CODE
  today: null
```

Match each `today` value to the date used by its backend. An empty value uses the current date in
Asia/Jakarta. Additional sources appear after a valid code and expose Social Listening tools. A new
chat or tab requires the code again. Switching sources clears the conversation and any download
buttons. The app sends tool results to the selected model, so configure model endpoints approved for
all data sources enabled in that deployment. Keep the app and MCP services on loopback.

### Protected reports

Set `report_access_env` for an additional source to the name of a separate server-side key. Run its
MCP service with `--report-access-env` set to the same name and a report directory dedicated to that
source. Use a randomly generated URL-safe key of at least 32 characters. Keep both services on loopback.

```yaml
example_live:
  label: Example live
  mcp_url: http://127.0.0.1:8779/mcp
  access_code_env: EXAMPLE_SOURCE_ACCESS_CODE
  report_access_env: EXAMPLE_REPORT_SERVICE_KEY
```

Create a report in the unlocked chat and use **Buka halaman persetujuan** in its tool panel. The approval
page stays in the same chat session. Both exports become available after the checker passes. Keep that
chat open until the two files are saved. Starting a new chat or switching sources ends access to its
report page and exports. Report controls on the default source keep their existing URLs.

The protected **Laporan** shortcut prepares a Krakatau news outline for the previous Monday to Sunday
in WIB directly through the report tool. Type a request in chat for other topics, dates or report types.

Once the checker passes, select **Jalankan review final** in the same approval page. The selected model
uses the report's frozen evidence for the brief and its review. The final approval shows the findings and
the digest of the exact version. **Status final review** on the chat toolbar opens the latest report in
that chat. Use an earlier report's own approval button to revisit it. **Setujui final** records one local
simulated delivery. **Tolak final** closes the review. Create a new report to submit a replacement.

Use `scripts/render_frozen_report.py` as `--report-renderer` with the checked `llm-report-kit` installed
in `--report-python`. The private job freezes the selected news rows, comparison, coverage and source
credit before approval. The renderer works from those saved inputs. Give the service a private report
directory and protect it with the account's filesystem permissions.

For social data on a protected source, ask for a social media report. The tool selects
`template="social-pilot"`. The outline freezes daily counts, sentiment and engagement by platform.
Only aggregates and the source credit appear in the deck. If the request period lacks verified coverage,
the report contains a coverage notice. Use the same approval, downloads and final review controls.

## Theme (optional)

Set `SLMCP_THEME_DIR` to a folder with `theme.json` (texts: page title, title, accent word, subtitle,
greeting, intro, logo file, sidebar state), `style.css` and the logo. Without it the page uses neutral
defaults. Keep brand assets in that folder, outside this repository. Colours that Streamlit draws itself
(toggles, focus rings) come from Streamlit's own theme flags, for example
`--theme.base light --theme.primaryColor '#336699'`. See `theme.py` for the keys. Do not hide
Streamlit's header toolbar in `style.css`: it holds the button that opens the sidebar (model menu).

## Example questions

- `Berapa jumlah berita tentang banjir dari 1 sampai 14 Oktober 2026, dan bagaimana sentimennya?`
- `Berapa jumlah berita tentang gempa minggu lalu?` (the snapshot config freezes today at 15 Oct 2026)
- `Bagaimana sentimen berita tentang pendidikan bulan Desember 2026?` (outside the data: no numbers)
- Laporan: `Buatkan laporan berita tentang Krakatau dari 1 sampai 14 September 2026.`

## Tests

The tool loop lives in `agent.py` without Streamlit imports and is tested with a fake model and fake tools:
`.venv/bin/pytest tests/test_streamlit_agent.py`.

## Screenshots

Qwen3.6-27B on the public snapshot, 28 Nov 2026, running on a server and opened through an SSH tunnel.

| What | Screenshot |
|---|---|
| Tanya data shortcut: banjir 1–14 Oct, 248 headlines, tool panel next to the answer | ![Tanya data](screenshots/chat-tanya-data.jpg) |
| Laporan shortcut: Krakatau outline (1,976 headlines, peak 733) with approval and status buttons | ![Laporan](screenshots/chat-laporan.jpg) |
| Status final review shortcut: approved version 2, simulated delivery, review page link | ![Final review](screenshots/chat-final-review.jpg) |
