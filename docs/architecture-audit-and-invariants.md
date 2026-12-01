# QD Architecture Audit & Formal Invariants

> Audit Baseline: `https://github.com/s-silt/qd` (`main` @ `3e2f871`)
> Baseline Test Suite: `363 passed, 4 skipped` (`pytest tests/`)
> Baseline Size: `397` tracked files (`~6.73 MB` Git blobs / `~6.82 MB` working tree), `67,460` non-test code lines (`21,249` non-test Python lines), `3,880,493` bytes in `web/static/` (`135` files).

---

## 1. Duplicate Wheels & Structural Bloat

### 1.1 Dual/Triple-Stack Playwright Sidecar & Capture Code
- `services/playwright/` (Python Playwright HTTP sidecar, 13 files) completely duplicates `services/playwright-go/` (lightweight Go sidecar) while QD's primary runtime already performs in-process capture via `libs/playwright_capture.py` and `libs/button_finder.py`.
- Helper functions for button scoring and URL/egress checks exist across three layers (`libs/`, `services/playwright/`, `services/playwright-go/`). Retaining `services/playwright-go/` as the sidecar reference and `libs/playwright_capture.py` + `libs/button_finder.py` for in-process Python tests/capture while deleting `services/playwright/` eliminates dead sidecar maintenance.

### 1.2 Utility, Crypto, and Handler Duplication
- **Crypto overlap**: `libs/mcrypto.py` implements PBKDF2, AES-CBC, msgpack, and `password_hash`, while `libs/_utils/crypto.py` re-wraps crypto helpers and `db/user.py` calls `crypto.aes_decrypt` repeatedly without per-worker caching of derived keys/userkeys.
- **General helpers**: Functionality is fragmented across `libs/funcs.py`, `libs/utils.py`, `libs/convert.py`, and `libs/_utils/*` (`network.py`, `jinja_filters.py`, `datetime_fmt.py`), plus `web/handlers/util.py` (~50KB).
- **CRUD & Migration boilerplate**: `db/{task,tpl,pubtpl,notepad,site,push_request,tasklog,user}.py` repeat identical `get`/`list`/`mod`/`delete` patterns; `db/db_converter.py` (~38KB) contains monolithic imperative migration code.
- **AI & Workbench glue**: `libs/signin_workbench.py`, `libs/signin_authoring.py`, and `libs/ai/har_pipeline.py` duplicate request validation, HAR normalization, and DTO formatting branches.
- **Build & Packaging fossils**: Legacy `backup.py`, `update.sh`, `Dockerfile.ja3`, `Dockerfile.lite`, `Pipfile`, `Pipfile.lock` (~151KB) alongside `requirements.txt` / `pyproject.toml`.

### 1.3 Legacy Frontend Stack & Static Asset Bloat (~3.88 MB)
- `web/static/components/` vendors heavy legacy bundles inside Git: Bootstrap 3 (~550KB), Font-Awesome CSS + multi-format fonts (~1MB), `lunar-javascript/lunar.js` (~454KB), `node_components.js` (~270KB), AngularJS 1.x (~177KB), jQuery, Select2, SeaJS, 19 `jquery.tablesorter` CSS themes, and CryptoJS/MD5 scripts.
- `web/static/coffee/` + `web/static/har/` duplicate uncompiled/compiled legacy CoffeeScript assets and refer to deprecated build tools (Bower/Grunt/pnpm lockfiles).
- `web/tpl/base.html` emits ~30 `static_url(...)` references plus external HTTP/HTTPS scripts (`html5shim.googlecode.com`, `code.jquery.com/jquery-migrate-3.4.1.min.js`) despite strict `Content-Security-Policy: default-src 'self'` headers in HAR Editor and AI Workbench handlers.

---

## 2. Synchronous Blocking, Hot-Path & I/O Bottlenecks

1. **`QueueWorker` Fixed Sleep & Fixed Capacity (`worker.py`)**:
   - `QueueWorker.runner` unconditionally executes `await asyncio.sleep(config.check_task_loop / 1000.0)` (500ms default) at the end of **every** task loop even when the queue still has ready tasks, capping 50 runners at ~100 tasks/sec even against a 0ms HTTP endpoint.
   - `QueueWorker.producer` polls `self.db.task.scan()` across all rows every 500ms instead of waking immediately on schedule/heap readiness or task triggers.
   - `QueueWorker.queue` has `maxsize=config.queue_num` (50), serializing producer backpressure and redundant lock lookups.
2. **N+1 Per-Task Database Transactions & Key Decryption (`worker.py`, `db/user.py`)**:
   - A single execution of `BaseWorker._do` issues separate queries/transactions across `user.get`, `user.decrypt` → `User.__getuserkey` (`user.get(fields=('userkey',))` + AES decryption on every call!), `tpl.get`, `task.mod`, `tasklog.add`, and `tpl.incr_success`/`incr_failed`.
   - Default SQLite lacks `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA temp_store=MEMORY`, and write coalescing, forcing sequential fsync locks under concurrent workers.
3. **Cold Jinja2, `safe_eval`, Regex, and Crypto Hot Paths (`libs/fetcher.py`, `libs/safe_eval.py`, `libs/mcrypto.py`, `libs/ai/har_redaction.py`)**:
   - `unsafe_eval` spawns a new OS thread (`TerminableThread`) on every evaluation in `libs/safe_eval.py` instead of caching compiled bytecode/ASTs and using bounded fast evaluation for pure expressions without loops/huge powers.
   - `Fetcher.render` re-parses and compiles Jinja2 templates on repeated requests instead of checking literal fast-paths (`"{{" not in s and "{%" not in s and "{#" not in s`) or utilizing a compiled template LRU cache.
   - `mcrypto.aes_encrypt`/`aes_decrypt` re-hash raw key inputs and use byte-by-byte msgpack suffix truncation instead of PKCS7 `pad`/`unpad` + cached cipher keys.
   - `har_redaction.known_credentials` and regex checks repeat pattern work across HAR entries.
4. **`Fetcher` Client Pool Limits (`libs/fetcher.py`)**:
   - Default Tornado `AsyncHTTPClient()` caps `max_clients=10` unless configured higher, starving concurrency under asyncio task bursts.

---

## 3. Security Boundaries & Five-Domain Formal Invariants

### Domain A: `libs/safe_eval.py` Sandbox Completeness
- **Invariant**: Arbitrary expression AST/bytecode evaluation must never access `__` dunder attributes (including Unicode NFKC confusables), must never escape restricted globals/names (`co_names`, `co_varnames`, `co_freevars`, `co_cellvars`), must only run Python 3.12 whitelisted opcodes, and must bound exponential CPU/memory bombs.
- **Verified Gaps**:
  - `check_for_pow(expr)` is defined in `libs/safe_eval.py` but never invoked during `safe_eval` / `unsafe_eval`, permitting `2 ** (10 ** 9)` / massive power DoS.
  - `assert_no_dunder_name` only scans `code_obj.co_names` (missing `co_varnames`, `co_freevars`, `co_cellvars`, AST-level `ast.Name`/`ast.Attribute` NFKC normalization).
  - `WrapModule(__import__('time'), ['time', 'strptime', 'strftime', 'sleep'])` needlessly exposes `time.sleep` inside expressions.
  - Python 3.12 compiler emits new opcodes (`RETURN_CONST`, `BINARY_SLICE`, `CALL_INTRINSIC_1`, etc.) missing from `_SAFE_OPCODES`.

### Domain B: `libs/security.py` & `libs/parse_url.py` SSRF Parsing Equivalence
- **Invariant**: Normalized `(scheme, host, port)` used for SSRF validation must strictly match the HTTP client's connection target across octal/hex/decimal IPv4, trailing FQDN dots (`127.0.0.1.`), NAT64 (`64:ff9b::/96`), Teredo (`2001::/32`), IPv4-mapped IPv6, `@` userinfo confusion, backslashes `\`, and out-of-range/malformed ports; private/loopback/embedded targets must be rejected consistently.
- **Verified Gaps**:
  - `_ip_is_blocked(ip, public_only=False)` only extracts `ip.teredo` and `64:ff9b::/96` embedded IPv4 addresses inside `if public_only:`; when `public_only=False`, NAT64 and Teredo addresses encoding `127.0.0.1` bypass embedded IP checks.
  - `_parse_ip_literal(host)` does not strip trailing dots (`.rstrip(".")`), causing `"127.0.0.1."` to fall through to DNS and fail-open as empty string on resolution failure when `public_only=False`.
  - `resolve_url_blocked_reason(url)` calls `urlparse(url).hostname` directly without rejecting or normalizing `\` confusion (e.g. `http://127.0.0.1\@example.com/`).
  - `parse_url(url)` accesses `result.port` without catching `ValueError` on malformed/out-of-range ports (`99999` or non-numeric strings).

### Domain C: `libs/mcrypto.py` & `libs/ai/har_redaction.py` Encryption & Redaction
- **Invariant**: ∀ structured data `x`, `aes_decrypt(aes_encrypt(x, k), k) == x`; decryption with a wrong key must raise/reject rather than returning forged primitives; redaction must leave zero raw credential/cookie/Authorization substrings above entropy/sensitivity thresholds while preserving valid `{{var}}` placeholder syntax.
- **Verified Gaps**:
  - `mcrypto.aes_decrypt` (`no_packb=False`) pops bytes one by one (`word = word[:-1]`) until `umsgpack.unpackb(word)` stops raising `ExtraData` instead of validating PKCS7 padding first — wrong-key decryption silently returns forged integers when byte `0` falls in `0x00..0x7f`.
  - `mcrypto.aes_decrypt` (`no_packb=True, padding=False`) falls off the end and returns `None`.
  - `har_redaction.redact_text` substitutes secrets into `{{placeholder}}` templates first, and then runs `without_raw_values` (`value.replace(raw, "[REDACTED]")`), corrupting valid `{{token}}` / `{{cookie}}` placeholders when placeholder identifiers overlap credential/field names or values.

### Domain D: `worker.py` & `db/task.py` Scheduler State Machine
- **Invariant**: Across arbitrary clock values, retries, negative/corrupted intervals, and DST offsets: `next` strictly advances past `now` on rescheduled tasks (no infinite hot-loop), failure backoff is strictly bounded `[0, max_backoff]`, `Task.scan()` excludes disabled tasks (`disabled == 1`), no task executes concurrently twice in one cycle, and `QueueWorker`/`BatchWorker` remain idempotent.
- **Verified Gaps**:
  - `BaseWorker.failed_count_to_time` treats negative `retry_interval` (e.g. `-10`) as truthy, yielding negative retry delays that set `next < now` and cause tight-loop re-execution.
  - `BaseWorker.fix_next_time` unconditionally subtracts `3 * 3600` seconds when `local_date.hour > 21`, which can push `next <= now` backward into the past.
  - `BaseWorker._cal_success_next` does not guard `next > now` when malformed `newontime` (`tz1 < 0` or `cron_sec <= 0`) yields a non-future timestamp.
  - `Task.scan` filters `Task.next <= scan_time` and `Task.browser_state != self.BROWSER_VERIFY` without filtering `Task.disabled == 0`, feeding disabled tasks into the scan queue.
  - `BatchWorker.__call__` attaches `done_callback` outside the `if not self.running:` guard, stacking callbacks when triggered while active.
  - Ordinary HAR `BaseWorker.do` skips re-verifying fresh `disabled`/`next <= now` state from DB before execution when popped from a stale queue snapshot.

### Domain E: `db/` Migration & CRUD Conservation
- **Invariant**: Migrations preserve all declared schema indexes/constraints; password updates maintain consistent auth hash columns; serialization/encryption preserves fields losslessly.
- **Verified Gaps**:
  - `db/db_converter.py` creates unique indexes (`ix_user_email`, `ix_user_nickname`) and later unconditionally runs `_convert_user()`, rebuilding `user` and dropping those indexes on migration.
  - `db/user.py` `User.mod(..., password=...)` updates `password` without recalculating `password_md5`.

---

## 4. Dead Code & Retention Safety Checklist

- **Must Delete**: `services/playwright/` (Wave 2); `backup.py`, `update.sh`, `Dockerfile.ja3`, `Dockerfile.lite`, `Pipfile`, `Pipfile.lock` (Wave 2); Bower/Grunt/pnpm fossils, `web/static/components/`, `web/static/coffee/`, legacy `web/static/har/` & unused templates (Wave 3).
- **Must Preserve**:
  - `services/playwright-go/` (reference lightweight Go sidecar).
  - `libs/playwright_capture.py`, `libs/button_finder.py`, `libs/signin_*`, `libs/ai/*` (core in-process capture & workbench).
  - `web/static/get-cookies-extension/`, `web/static/img/push_pic.png`, core favicons/PWA & captcha images.
  - Existing monkeypatch targets are exercised in `tests/test_ddddocr_lazy.py`, `tests/test_ocr_hardening.py`, `tests/test_handlers_security.py`, `tests/test_worker_do.py`, `tests/test_worker_schedule.py`, `tests/test_fetcher_signin.py` and `tests/test_signin_workbench.py`.
