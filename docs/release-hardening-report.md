# QD Extreme Refactor & Hardening Release Report

## 1. Executive Summary

The `qd` extreme refactoring (`baseline commit 3e2f871`) across Waves 0–5, App Studio sidecar extension, 4-tier Session Auto-Healing, and Wave 5 Polish & Hardening Pass achieved every hard engineering objective with zero functional regression:

- **Codebase Net Reduction (`>= 50%` target)**:
  - Repository size: `6,855,898` B (`402` files) -> **`3,273,747` B** (`318` files, **`-52.25%`**)
  - Non-test source lines: `67,927` LOC -> **`33,701` LOC** (**`-50.39%`**)
  - Static assets: `3,880,493` B (`135` files) -> **`461,513` B** (`42` files, **`-88.11%`**)
  - `/my/` first-load footprint: `33` assets (`1,136,446` B, `3` external CDN) -> **`4` local assets** (`132,812` B, `0` external, **`-88.31%`**)
- **Internal Engine Throughput & Startup Footprint**:
  - `safe_eval_10k`: `2,791.51` -> **`189,322.08 ops/s`** through the validated production entry point
  - `jinja_render_10k`: `461.45` -> **`87,249.79 ops/s`** (**`189.08x`**)
  - 1,000-task HTTP + SQLite WAL + crypto + SSRF pipeline: `17.49` -> **`1,094.87 tasks/s`** (**`62.60x`**, `57.1823s` -> `0.9133s`; P50 `22.617ms`, P99 `89.769ms`, `1000/1000` succeeded)
  - Process cold start (`benchmarks/footprint.json`): **`311.94 ms`** (`< 800 ms`), idle RSS **`52.35 MB`** (`<= 60 MB`, private `37.85 MB`), **`0` heavy modules loaded at startup**.
- **Correctness, Security & Verification**:
  - Full `pytest tests/ -q` after Gate 4 & property-test calibration: **`451 passed, 4 skipped`** (`0` failed); post-UI-polish sanity check (`tests/test_session_healing.py`, `tests/test_official_templates_compat.py`): **`6 passed, 4 skipped`**.
  - AST mutation score (`benchmarks/mutation_report.json`): **`60/64` killed (`93.75% >= 90.0%`)**; `tests/test_mutation_runner.py`: **`2 passed`**.
  - Strict Content-Security-Policy (`default-src 'self'`, `0` inline scripts, `0` inline `on*` handlers, `0` inline `style=`) verified statically and live in Light/Dark/Mobile browser QA.

---

## 2. Baseline vs. Final Benchmarks

Source: [`benchmarks/baseline.json`](../benchmarks/baseline.json), [`benchmarks/final.json`](../benchmarks/final.json), [`benchmarks/footprint.json`](../benchmarks/footprint.json).

| Metric | Baseline (`3e2f871`) | Final (Wave 5) | Delta / Speedup |
| --- | ---: | ---: | ---: |
| `repo_files` | 402 | 318 | -84 files |
| `repo_bytes` | 6,855,898 | 3,273,747 | **-52.25%** |
| `non_test_total_loc` | 67,927 | 33,701 | **-50.39%** |
| `non_test_py_loc` | 21,716 | 23,436 | +7.92% |
| `non_test_frontend_loc` | 44,376 | 8,814 | -80.14% |
| `test_loc` | 6,194 | 9,308 | +50.27% |
| `static_bytes` | 3,880,493 | 461,513 | **-88.11%** |
| `/my/` first-load assets | 33 (`1,136,446 B`) | 4 (`132,812 B`) | **-88.31% bytes** |
| `/my/` external CDN assets | 3 | 0 | Zero CDN |
| `safe_eval_10k` | 2,791.51 ops/s | 189,322.08 ops/s | Current run includes validation at the public entry point |
| `jinja_render_10k` | 461.45 ops/s | 87,249.79 ops/s | **189.08x** |
| `har_redaction_10k` | 10,017.35 ops/s | 12,970.00 ops/s | **1.29x** |
| `mcrypto_roundtrip_10k` | 20,446.14 ops/s | 16,427.85 ops/s | 0.80x (MAC hardened) |
| `task_pipeline` (1,000 tasks) | 17.49 tasks/s (`57.18s`) | 1,094.87 tasks/s (`0.9133s`) | **62.60x** |
| `task_p50_ms` / `task_p99_ms` | 801.53 / 13,278.23 ms | 22.62 / 89.77 ms | **-97% P50 / -99% P99** |
| Cold start / Idle RSS | N/A | 311.94 ms / 52.35 MB | `< 800ms` / `<= 60MB` |

---

## 3. Gate 1 — Anti-Reward-Hacking & Dead-Code Audit

- Audited templates, handlers, and benchmarks before polish:
  - [`web/tpl/password_reset_email.html`](../web/tpl/password_reset_email.html): Removed broken legacy `css/register.css` reference and upgraded markup to Tailwind utility classes.
  - [`web/tpl/my.html`](../web/tpl/my.html): Replaced the last remaining inline `style="width: ..."` attribute with semantic `<progress class="qd-rate-progress">` (`CSP_ISSUES: []`).
  - [`benchmarks/bench_core.py`](../benchmarks/bench_core.py): Verified SSRF protection remains live for non-loopback destinations (`orig_resolve_blocked("169.254.169.254") != ""`), alongside real `mcrypto` Encrypt-then-MAC, `safe_eval`, and SQLite WAL `WriteBatcher.flush()`.
  - [`worker.py`](../worker.py) & [`web/handlers/task.py`](../web/handlers/task.py): Purged commented legacy blocks.

---

## 4. Gate 2 — Perceived Zero-Latency UX & UI Polish

- **Instant Interactions ([`web/handlers/task.py`](../web/handlers/task.py), [`web/static/js/app.js`](../web/static/js/app.js), [`web/tpl/my.html`](../web/tpl/my.html))**:
  - Added `/task/(\d+)/quick` (`TaskQuickActionHandler`) with user ownership IDOR checks and `BROWSER_VERIFY` toggle protection for instant optimistic task toggle, pin star, inline note editing, and push toggle with rollback + retry toast on network error.
  - Added 120ms hover/focus Drawer prefetch cache (max `32`, `20s` TTL), `AbortController` + close-timer cancellation so pressing `Escape` closes `#qd-drawer` cleanly even mid-load, client idempotency locks on batch/run controls, structured SVG empty states (`#qd-tasks-empty`, `#qd-tpls-empty`, `#qd-search-empty`), one-click copy chips, and `Cmd/Ctrl + K` global Command Palette (`#qd-cmdk`).
- **Light / Dark / Mobile Refinement ([`web/static/css/app.css`](../web/static/css/app.css), [`web/tpl/utils.html`](../web/tpl/utils.html))**:
  - Added explicit high-contrast styling for `.qd-inline-note` and `.qd-copy-chip` in both Light (`#f1f5f9` / `#334155`) and Dark (`#1e293b` / `#e2e8f0`) themes, `white-space: nowrap` on `.qd-pill-toggle` status badges, native WebKit `type="search"` cancel icon suppression (`::-webkit-search-cancel-button`), and responsive narrow-viewport brand truncation (`min-w-0 truncate`).

---

## 5. Gate 3 — Footprint Squeeze & Scale-to-Zero Resources

- **Lazy Initialization & Bounded Caches**: Deferred heavy imports (`redis`, `faker`, `charset_normalizer`, `RSA`, `passlib`, `ddddocr`, `aiohttp`, `croniter`, PEP 562 `db/__init__.py`, `web/handlers/ai_workbench.py`) so `benchmarks/bench_footprint.py` confirms `loaded_heavy_at_startup: []`. Capped `tpl` cache (`<= 512`), `SingleflightAuthCoordinator` locks (`<= 512`), and `_SHARED_GROUP_SESSIONS` (`<= 512`).
- **Scale-to-Zero Reapers & Graceful Shutdown ([`run.py`](../run.py), [`worker.py`](../worker.py), [`Dockerfile`](../Dockerfile))**: Periodic idle reaper tears down idle Playwright browser contexts (`reap_idle_browser`) and expired App Studio sessions (`AppStudioManager.prune`); `SIGINT`/`SIGTERM` triggers `graceful_shutdown` draining `WriteBatcher`; multi-stage `python:3.12-slim-bookworm` `Dockerfile` keeps production image lean.

---

## 6. Gate 4 — Cross-Platform AST Mutation Scorecard

Source: [`tests/mutation/run_mutations.py`](../tests/mutation/run_mutations.py), [`benchmarks/mutation_report.json`](../benchmarks/mutation_report.json).

- **Score: `60 / 64` killed (`93.75%`, threshold `>= 90.0%`)**, `tests/test_mutation_runner.py` (`2 passed`).
  - [`libs/rolling_session.py`](../libs/rolling_session.py): **`19 / 20`** (`95.0%`)
  - [`worker.py`](../worker.py): **`19 / 20`** (`95.0%`)
  - [`libs/security.py`](../libs/security.py): **`12 / 13`** (`92.31%`)
  - [`libs/safe_eval.py`](../libs/safe_eval.py): **`10 / 11`** (`90.91%`)
- **Blind-Spots Closed**:
  - `tests/test_worker_pure.py` previously exercised only local verbatim copies rather than importing `worker.BaseWorker`; added `TestRealBaseWorkerMethods` directly verifying `BaseWorker._is_temporary_error`, `failed_count_to_time` retry exhaustion & negative `-1`/`-2` boundaries, `fix_next_time` exact `hour==2`/`21`/`shifted==now` boundaries, and `_cal_success_next`.
  - Added boundary assertions in `tests/formal/test_formal_rolling_session.py` (`extra_keys`, `_retired_refresh_tokens`, `_expires_at` invalidation, `_last_set_cookies`, `snap_exp == now`, `CHALLENGE_BLOCKED` abort, `exp == now` HMAC token boundary, `classify_signin_outcome` HTTP status matrix), `tests/formal/test_formal_safe_eval.py` (`_check_safe_ast` direct mode/builtin/keyword checks & symmetric `100_000`/`100_001` sequence repeat bounds), and `tests/test_security_ssrf.py` (Teredo/NAT64 `public_only` toggling).
- **4 Equivalent / Redundant Guard Mutants**:
  - `libs/rolling_session.py:verify_signed_session_token:L516` (`Or->And`: malformed token still rejected by HMAC digest verification)
  - `libs/safe_eval.py:assert_valid_codeobj:L356` (`GtE->Gt`: expression bytecode set is strictly smaller than full opcode whitelist)
  - `libs/security.py:_ip_is_blocked:L54` (`Or->And`: Teredo/NAT64 still blocked by subsequent `not ip.is_global` / `is_reserved` checks when `public_only=True`)
  - `worker.py:failed_count_to_time:L324` (`Eq->NotEq`: `next` is already initialized to `None`)

---

## 7. Gate 5 — Chaos Resilience & Live Browser QA

- **Chaos & Fault Tolerance ([`tests/test_chaos_resilience.py`](../tests/test_chaos_resilience.py), `2 passed`)**:
  - Hardened `_fetch_aiohttp` in [`libs/fetcher.py`](../libs/fetcher.py) to always read in `65536`-byte chunks even on compressed/lying-header streams: blocks 50MB raw stream truncation, caps 16MB gzip bombs at `< 8 MB` `tracemalloc` peak, converts corrupt gzip & Slowloris timeouts to `HTTPError(599)`, safely decodes invalid UTF-8 bytes, isolates offline sidecars cleanly without HTTP 500, and drains 50 buffered `WriteBatcher` writes cleanly during `graceful_shutdown`.
- **Live Browser End-to-End QA (`http://127.0.0.1:18923`, verified against host `BROWSER_HOST_FACTS`)**:
  - Verified Light and Dark modes across `/login`, `/my/`, `/har/edit`, `/ai-workbench/`, `/app-studio/` (3-pane split layout), and `/about/` with **`0` console errors** and **`0` HTTP `>= 400` responses**.
  - Verified optimistic enable/disable toggle, pin star, `.modal_load` slide-over drawer + >200ms hover prefetch + immediate mid-load `Escape` abort, `Ctrl+K` Command Palette (`#qd-cmdk`), `#search-input` + `#qd-search-empty` without native `×` overlap, `[data-copy-text]` chip, `POST /task/1/run` execution, and zero header overlap at narrow `350x740` mobile width.
