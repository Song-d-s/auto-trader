# Contributing to AutoTrader

Thanks for considering a contribution. AutoTrader is a real-order-capable trading project (Polymarket opt-in live, Hyperliquid **testnet** only), so contributions are held to a strict safety bar.

## Setup and running tests

Requirements: **Python 3.11+** (CI runs Python 3.12 on `macos-15`) and **macOS 14+** with Xcode Command Line Tools if you also build the SwiftUI widget (`xcode-select --install`). The Python unit suite runs on macOS and Linux.

From the repo root, using the same commands as `.github/workflows/ci.yml`:

```bash
# 1. Create and activate a virtualenv (example with python3.12)
python3.12 -m venv .venv
source .venv/bin/activate

# 2. Install package + dependencies (matches CI Install step)
python -m pip install --upgrade pip
pip install -e .

# 3. Run unit tests (matches CI Unit tests step — unittest, not pytest)
PYTHONPATH=src python -m unittest discover -s tests -v

# 4. Optional: build the SwiftUI widget (matches CI Build widget step, macOS only)
./scripts/build_widget.sh
```

Notes on tests:

- **Use `unittest`, not `pytest`** — the suite is written and run with `python -m unittest discover`.
- Unit tests must be **offline**: mock `_get_json`, HTTP sessions, and exchange clients. Never hit live REST endpoints, real wallets, or real Keychain items in tests.
- CI and unit tests do **not** require `config.json` or `data/` (both are gitignored). Tests fall back to `config.example.json`.
- Lint and safety checks run on every PR via `.github/workflows/pr-review.yml`. Locally you can run the same checks with `ruff check --select E9,F63,F7,F82,F811 src tests scripts` and `python scripts/pr_safety_check.py --base origin/main`.

## Hard rules (non-negotiable)

1. **Paper/testnet only. No mainnet order code.**
   - Polymarket real-money order routing already exists behind explicit `--confirm LIVE` and session-key custody; do not expand it or add new live order venues.
   - Hyperliquid order placement must stay on **testnet** (`https://api.hyperliquid-testnet.xyz`) and guarded by `assert_testnet_url` (`src/autotrader/live_hl_testnet.py`). Hyperliquid mainnet `https://api.hyperliquid.xyz/info` is allowed **read-only** for public market data (candles, mids, funding); never point an order-placing `Exchange` client at mainnet or add `api.hyperliquid.xyz/exchange`.
2. **No keys, no `.env`, no `data/` in PRs.**
   - Never commit `.env`, `config.json` (only sanitized `config.example.json`), anything under `data/` (SQLite DBs, logs, caches, keys, agent JSON), private keys, seed phrases, API secrets, or real Keychain exports.
   - Do not paste secrets into issues or PR descriptions. Every PR is scanned with gitleaks; a leak finding blocks review until rewritten out of history.
3. **Every new venue goes through `VenueAdapter` with `assert_paper_only`.**
   - Subclass `VenueAdapter` in `src/autotrader/venues/<venue>.py` (`src/autotrader/venues/base.py`) and implement the read-only market-data contract (`mids()`, `candles()`, etc.).
   - Follow [`docs/ADDING_A_DEX.md`](docs/ADDING_A_DEX.md). New venues plug into the shared paper engine (`src/autotrader/venue_paper.py`), which calls `assert_paper_only(cfg)` so any `execution_mode != "paper"` raises `PermissionError`.
   - Venue adapters must be **read-only public REST clients**: no private keys, no signing, no order submission inside `src/autotrader/venues/`.
4. **Do not weaken or remove safety guards.**
   - The PR safety check fails diffs that remove `assert_testnet_url` or `assert_paper_only`, introduce Hyperliquid mainnet order URLs, or add signing code to paper venue paths.

## AI and bot-assisted PRs

- **AI-assisted and bot-assisted PRs are welcome.** Use whatever tools help you write good code.
- **The author is responsible.** The person who opens the PR owns every line in it: read it, understand it, run the tests yourself, and verify that the behaviour described in the PR actually happens. Disclose AI assistance in the PR body (a short note is enough).
- **PRs that don't change behaviour are closed.** Pure reformatting, whitespace churn, comment/docstring-only edits that restate code, speculative refactors without behaviour change, drive-by typo-only PRs across unrelated files, and unverified LLM output will be closed without review. Trivial diffs also earn **zero** ranking points in `CONTRIBUTORS.md`.

## Review and merge policy

- **Every PR requires human maintainer review. Nothing is auto-merged.** There are no auto-merge bots and no self-approval. A maintainer reads the diff, checks the safety rules above, and merges manually only after required checks pass.
- Keep PRs small and focused on one issue or behaviour change. Fill in `.github/PULL_REQUEST_TEMPLATE.md`, including the safety checklist, and link the issue you are closing.
- Fork PRs run with a read-only `GITHUB_TOKEN` and no repository secrets. The `pr-review` workflow posts a summary comment when the token permits; if a fork token cannot comment, the check result itself still reflects pass/fail.
- Do not merge or rebase over review feedback destructively without explaining why; never force-push to `main`.

## Recognition (no money on offer)

There is **no paid bounty or cash reward** for contributions. Contributors get public credit in the README contributor table and a ranking in [`CONTRIBUTORS.md`](CONTRIBUTORS.md) (weighted toward adapters/features over fixes over docs, excluding trivial diffs), plus code review from the maintainers. See the README section on contributor recognition.

## Good places to start

Browse issues labelled [`good first issue`](https://github.com/eggy-e4e/auto-trader/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22). Comment on an issue before starting so work isn't duplicated.
