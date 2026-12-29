## Summary

<!-- What does this PR change, and why? Link the issue (e.g. Closes #123). -->

## Type of change

<!-- Label the PR: adapter / feature / fix / docs (used for CONTRIBUTORS.md ranking) -->
- [ ] Adapter (new `VenueAdapter` market-data adapter)
- [ ] Feature (new behaviour or capability)
- [ ] Fix (bug fix that changes behaviour)
- [ ] Docs (documentation only)

## AI / bot assistance disclosure

<!-- Were any AI tools or bots used? The PR author is responsible for every line. -->
- AI/bot used: yes / no (details: )

## Safety checklist (required — read CONTRIBUTING.md)

- [ ] **Paper/testnet only:** this PR adds **no Hyperliquid mainnet order code** and no mainnet order URLs (only read-only `https://api.hyperliquid.xyz/info` public market data). Venue adapters only touch public market-data endpoints.
- [ ] **No secrets or local state committed:** no private keys, API keys, seed phrases, `.env`, `config.json`, or `data/` files (gitleaks runs on every PR).
- [ ] **Guards intact:** `assert_testnet_url` (Hyperliquid testnet) and `assert_paper_only` (perp paper engine) are **not** removed, weakened, or bypassed.
- [ ] **Venue contract:** any new venue subclasses `VenueAdapter` and runs through the shared paper engine with `assert_paper_only` (`execution_mode: "paper"`); adapters contain no signing or key handling.

## Behaviour & testing checklist

- [ ] This PR **changes behaviour** (or adds a substantive adapter/feature/test/docs page) — not pure reformatting, whitespace churn, or trivial comment edits.
- [ ] Added/updated **offline** `unittest` tests (mock HTTP / exchange calls; no live network in unit tests).
- [ ] Ran locally and passing:
  - `PYTHONPATH=src python -m unittest discover -s tests -v`
  - `ruff check --select E9,F63,F7,F82,F811 src tests scripts` (or CI lint step)
- [ ] Updated `config.example.json` (sanitized defaults only) and docs if behaviour changed.

> **Review & merge:** every PR requires **human maintainer review**. Nothing is auto-merged, and fork PRs never receive repository secrets.
