# Backend API Contract

Base path: `/api/`. JSON is used for request and response bodies. The router, domain views, serializers and pagination live in `botcore/api/`.

The Vben client keeps the backoffice session endpoint same-origin at `/api/backoffice/session/`. Business requests use the configured gateway when one is present. If the production configuration script is missing, empty or unavailable, the client treats it as an empty configuration and uses the same-origin `/api` base path. A missing configuration script must not cause a page-level destructuring failure. This is a frontend transport fallback and does not bypass authentication, CSRF, module checks or recipient consent.

Telegram IDs in bot, account, user, group, and member responses use JSON integers within the JavaScript safe integer range. IDs outside `[-9007199254740991, 9007199254740991]` are formatted as decimal strings. This also applies to `group_telegram_id` and `telegram_user_id`. Database record IDs and foreign-key IDs are unaffected. The bot write API accepts an integer or a decimal string for `telegram_id` and stores a signed 64-bit integer. Clients sending an ID outside the safe integer range should send it as a string. Null values remain null. The bot editor compares decimal IDs as text after normalizing the sign and leading zeros. An ID such as `00123` matches a response of `123`.

## Backoffice session and permissions

本机开发启动器的 Web 进程在 `DEBUG=1` 且前后端都监听回环 IP 时，可为本机开发库提供专用员工超管。仅无会话 Cookie、未登录、直连回环的 `/api/` 请求适用。正式部署、强制登录和非本机数据库均不适用。启动器仅认可[项目默认 SQLite 文件和已登记的回环 MySQL 实例及库名](../README.md#本地启动)。开发库校验失败时不创建或借用员工，也不返回受限本机权限。调试身份返回 `authenticated=true`、`local_access=false`、`local_debug_admin=true` 和具名员工资料，不发放该身份的 Django 登录会话。最后一项为可选显示标记，不参与授权。登录、注销沿用标准接口，注销后下次无会话的 GET 再判定调试身份。带有失效或已注销会话 Cookie 的请求不获得调试或免登录权限。会话查询返回空权限集，需后台身份的业务接口返回 401。浏览器清除该 Cookie 后，新请求才可以按本机规则重新判定。

若初始化专用员工时数据库报错，本进程停用调试及免登录身份，保持正常员工登录入口。排除数据库故障并重启后才会重新尝试绑定。

本机 SQLite 调试进程在启动时记录项目文件的设备号和 inode。查询员工前后都要核对文件身份。相同文件重连仍可使用，文件被替换后拒绝调试和免登录身份，不自动绑定新文件。原地写入不改变文件身份。切换或恢复开发库须先停止启动器，核对后重新启动。

本机 MySQL 调试进程还会用独立连接持有随机命名锁。每次提供调试身份前，请求连接须核对实例、库名和原锁持有者，再由持锁连接串行核对会话和锁，刷新其空闲计时。请求间隔过长导致会话超时、锁消失或持有者不匹配时，该请求只能使用员工登录。进程不会自动重连持锁会话或重建锁。此检查不改变正式部署或 SQLite 的身份规则。

调试员工行附带 `is_debug_operator=true`，在员工 API 中只读，不计入 `has_active_superuser` 或最后一个可登录超管的保护计数。其余员工省略此字段。服务端仍在原操作边界执行 CSRF、角色、模块、版本和事务校验。

开发 Web 进程只在启动时绑定调试员工。遇到同名普通员工、身份标记异常、停用或撤权时，启动器不会重写账号或自动授予权限。仅在隔离开发库核实并妥善处理冲突后，重启开发 Web 进程以重新校验。启动时没有绑定身份的进程不会因后续数据库变更自动取得权限。已认证请求即使没有会话 Cookie，也始终保留原身份。

`GET /api/backoffice/session/` returns `authenticated`, `local_access`, `user`, `can_manage_network_options`, `capabilities`, `disabled_modules`, and `csrf_token` with caching disabled. The authenticated profile contains `id`, `username`, and `name`. `POST` accepts JSON with `username` and `password` and returns the refreshed status. `DELETE` signs out and rotates the CSRF token. Send the same-origin session cookie and `X-CSRFToken` on writes, including login and logout.

`POST` password login shares its rate limits with Django Admin, private support, and managed deployment. In formal mode the server returns `429` with `Retry-After` when a limit is exceeded, or `503` when the rate-limit store is unavailable. The application rejects these requests before checking credentials. Session lookup, existing sessions, and logout remain available. [Limits and storage](managed-deployment.md#后台登录限流)

`DJANGO_ENV=production` enables the session gate and secure cookies. `BOT_BACKOFFICE_REQUIRE_AUTH=1` enables the same permission checks on loopback HTTP for acceptance testing. Eligible loopback development requests can bootstrap a local identity. Forwarded requests must authenticate. Business APIs return `401` without an effective session, `403` for forbidden roles, fields or CSRF, and retain endpoint validation statuses after authorization. The server derives capabilities from the current account and its role groups. Each role group must have its exact name and its own role permission marker. A legacy group name or a direct user permission conveys no role. [Role matrix](access-control-matrix.md)

Operators can patch the documented bot display and lifecycle fields, but edits containing credential or identity fields are rejected as a whole. Operator bot responses and search omit the credential environment variable name. Operators can create TRON monitor addresses, update their label or enabled state, and run a manual read-only check. Settings, credentials, account login, runtime connections and version switching remain superuser operations. Staff commerce reviewers can inspect recharge orders and mark their handling progress. Only historical claims allow manual review, directly on the Vben recharges page. Django Admin no longer registers receiving addresses or recharge requests.

具名员工超级管理员可管理订阅服务、上架套餐和配置管理群。[订阅资金处理权限](#员工与权限管理)允许获授权员工跨机器人查看和处理[转人工的外部订阅订单](#订阅资金待办)，不附带钱包、商品或普通商城订单权限。客户端以会话的 `capabilities` 和 `disabled_modules` 判断可用操作，服务端在写入时重新检查授权。

## Module switches

`PATCH /api/modules/{key}/` accepts at most 16,384 bytes of JSON. Duplicate fields and oversized bodies return 400 before any module write.

On MySQL, first-time business locks and module saves use an atomic insert with a no-op update on duplicate keys. Competing transactions preserve the current switch and version. Only one save can advance the same version and write its operator audit entry.

MySQL can reserve a previously unconfigured module at version 0 while serializing a business operation. The first explicit operator save, including a confirmation of the current value, advances it to version 1 and records one addition. A later save records a change. Replaying a stale version returns 409 without a second audit entry. Before a manual downgrade to 2.7.8, stop writes and follow the [module compatibility check](managed-deployment.md#独立-mysql-从-279-回退到-278).

`GET /api/modules/` returns `{modules: [{key, label, group, description, enabled, effective, requires, version, switchable, state, blocking_reason, legacy_enabled}]}`. `PATCH /api/modules/{key}/` accepts exactly `enabled` (boolean) and `version` (integer in `[0, 2^53 - 1)`). A missing row starts at version 0. A MySQL transaction may reserve a row at the module default and version 0 for an in-flight submission. The first successful settings write promotes it to version 1 and records an addition. A repeated write at version 0 returns 409. Successful writes increment the version even for a repeated value and return the full list. Unknown keys return 404. An invalid body or a write to a core key returns 400 (`module_not_switchable` for the latter). A stale version returns 409 `module_conflict`. A storage error returns 503 `module_unavailable`. Reload before acting on any uncertain outcome. Both endpoints require `modules.manage` (staff superuser or eligible direct loopback developer). Session and CSRF rules apply. Authenticated changes recheck staff superuser status and record the module key, old and new choices and versions in the Django admin log in the same transaction as the write and response snapshot. Local development requests without a user have no named audit entry.

`enabled` records the saved choice or inherited default. `effective` evaluates the module and its `requires` graph only. Use the runtime report and bot status to verify credentials and observed operation. `state` is `core`, `disabled`, `waiting_dependency` or `enabled`. `blocking_reason` is null for effective rows. Otherwise it contains a `code` (`operator_disabled`, `legacy_directory_disabled` or `dependency_disabled`) and a `message`. Dependency failures also include the unmet direct keys in `requires`. Closing a parent preserves child choices and versions. `lightsail` defaults off. [Account login](#telegram-client-accounts) follows the `accounts` module.

`buttons`, `directory`, `settings`, `logs` and `releases` are core entries with `switchable=false`, `requires=[]`, `enabled=true` and `effective=true`. Their historical rows and versions remain unchanged. `legacy_enabled` exposes a stored core choice for review and is null for an absent row or an optional module. Module management, session endpoints, health checks and account administration remain reachable under their own access rules. Operation and scan logging have separate settings. The shared `/api/private-support/session/` endpoint remains available for login and logout when `support` is disabled.

A session with capabilities receives ineffective keys in `disabled_modules`. Anonymous sessions without capabilities receive an empty list. Vben uses the list for menus and direct navigation. The backend checks business requests independently. The module middleware returns 403 `module_disabled` with the affected `module`, unmet direct dependencies in `requires` and a recovery message. A required snapshot read failure returns 503 `module_unavailable`, including on the session endpoint. A password login checks snapshot availability before changing the session. Formal logout remains available during a module storage outage. If the logout preflight GET returns 503 `module_unavailable`, Vben clears local access and may try one same-origin DELETE with the CSRF token held by the authenticated session at the start of logout. Concurrent refreshes wait for that result. A rejected DELETE is reported as a failure.

| Keys | Effect of disabling |
| --- | --- |
| `telegram` | Pauses Bot API polling and delivery while retaining local bot editing, start and stop choices. Also suspends `broadcasts`, `support`, `clone`, `welcome` and `id_query`. A saved pause of this business module stays in effect. The retired network permission has no effect from 2.7.9 onward. |
| `broadcasts`, `private_messages` | The former pauses both batch broadcasts and single-recipient sends. The latter pauses only single-recipient sends. It also depends on `private_notices` and inherits an old directory pause until [explicitly saved](#sending-a-private-message). |
| `support`, `clone`, `welcome`, `id_query` | Independently pause support relays, cloning, welcomes or ID queries. Bot writes must omit disabled clone and welcome fields. Keyboard and inline button settings remain editable. |
| `accounts` | Pauses personal account management, login and listening. This switch is independent of the `telegram` bot polling module. Historical user and group data remain available. |
| `private_notices`, `bark`, `notifications` | Pause Business message handling and third-party delivery, Bark binding and delivery, or the user preference editor respectively. Existing preferences and revocations are respected. |
| `tron`, `price_888`, `usdt_price` | Pause TRON scans, lookups, resource checks and monitoring notifications, +888 quotes and alerts, or C2C queries respectively. |
| `commerce`, `recharge`, `products`, `subscriptions`, `orders`, `order_center`, `profile` | Commerce gates all these features except profile. On-chain orders additionally require TRON scanning and receipt verification. Redeeming a recharge code uses the internal ledger and does not require TRON. The profile can still show non-commerce details. Disabling order queries does not cancel existing purchases. |
| `dashboard`, `lightsail` | Gate summary statistics and Lightsail respectively. |

`GET /api/bots/?directory=1` and `GET /api/bots/{id}/?directory=1` require `bots.read` and `directory.read`. They return only `id, name, telegram_name, username, telegram_id` for directory selection, even when polling is disabled. The shared commerce bot selector follows `commerce`. Order center rows and totals are restricted to enabled and authorized sources. Excluded totals are null. With neither source available the center returns 403.

Workers recheck switches at work boundaries. A Telegram update uses one snapshot across dispatch. New operations stop after detection, in-flight requests may finish, and previously committed replies or pending notices may resume subject to their original expiry and deduplication rules. Disabling TRON, commerce or recharge pauses receipt matching. With commerce or recharge disabled ordinary TRON monitoring continues without collecting dedicated recharge evidence. [Review missed transactions after a pause](../README.md#模块管理).

## AWS Lightsail

All paths below start at `/api/lightsail/accounts/`. Access requires the `lightsail` module, a signed-in staff superuser with `lightsail.manage`, and CSRF on mutations. Local bootstrap identities cannot access credentials or instances. Cloud requests additionally require a currently enabled account, its current `version` and an SDK-supported commercial `region`. No default host credentials are used.

| Method and suffix | Request and result |
| --- | --- |
| GET collection | `{accounts, regions, network_enabled}`. Each account contains `id, name, region, enabled, access_key_hint, version, updated_at`. Only the last four access ID characters are visible. |
| POST collection | `{name, region, enabled, access_key_id, secret_access_key}`. Unique local name, long-lived IAM keys only. Both keys are encrypted. Returns 201 and the account. |
| PATCH `{id}/` | Send `version` and changed fields. Omit both credential fields to keep them or replace both together. Returns the new account version. |
| DELETE `{id}/?version=N` | Removes local credentials only, returns 204. No cloud call or IAM revocation. |
| GET `{id}/instances/?region=REGION&version=N` | `{instances: [{name, state, zone, blueprint_id, bundle_id, public_ip, private_ip, created_at, identity}]}`. Retrieves all pages or returns an error. Identity hashes the instance ARN and creation timestamp. |
| GET `{id}/catalog/?region=REGION&version=N` | `{zones, blueprints: [{id, name, platform, version, min_power}], bundles: [{id, price, ram_gb, cpu, disk_gb, transfer_gb, platforms, power}]}`. Prices are monthly USD. |
| POST `{id}/instances/` | Send `{version, region, request_id, name, zone, blueprint_id, bundle_id, price, confirm: true}`. Revalidates the zone, active blueprint, compatible dual-stack plan, power and displayed price. Creates one instance using the regional default key pair. |
| POST `{id}/actions/` | Send `{version, region, request_id, name, identity, action, confirm: true}`. Start requires stopped, stop and reboot require running. Delete accepts either state and additionally requires `confirm_name` to match exactly. The backend rereads the instance before submitting. |

Cloud mutations return 202 with `{operation_id, status}`. Verify completion by refreshing. The UUID `request_id` is permanently bound to the validated payload and local account after preflight. A successful replay returns the same receipt. A different payload or an unconfirmed result returns 409. Across distinct IDs the database reserves each local account, region and instance name for two minutes when an operation is pending or uncertain, shortened to ten seconds after acknowledgement. A second operation needs a preflight started after the reservation expired. The SDK makes one attempt. Check AWS before any new attempt, especially after a timeout. Neither a switch nor a credential change cancels a submitted request. AWS actions address instances by name. External changes between the final read and the AWS operation cannot be locked by this server.

A validation failure returns 400. Stale account versions, incompatible states or a changed quote return 409. Rate limits may return 429. A disabled Lightsail module returns 403. An unavailable module store can prevent an operation. AWS access or response failures return a sanitized 502 and a timeout returns 504. See [IAM permissions and billing](../README.md#aws-光帆).

## Managed Docker deployment

- `GET /deployment-health/` checks that the running release can query the shared SQLite database. It returns `200` with `{version, status: "ok"}` or `503` when unavailable. Responses disable caching. During an image handoff the temporary Web instance adds the header `X-Bot-Handoff` to this response for route verification. The application supplies the status and body.
- `GET /api/deployment/` returns `authenticated`, `csrf_token`, `current_version`, `upgrade_version`, `rollback_versions`, `upgrade_error`, `rollback_error`, and `job`. Requests without a Django superuser session receive `authenticated=false`, a fresh CSRF token, and empty deployment fields. Authenticated callers receive the installed version, Fuwu targets, and the most recent job. Fuwu errors are independent for the two target lists.
- `POST /api/deployment/session/` accepts JSON `{username, password}` and returns `200` with a rotated `csrf_token` after establishing a Django superuser session. Invalid credentials or insufficient privileges return `403`. `DELETE /api/deployment/session/` ends the session and returns `204`.
- `GET /api/deployment/jobs/` returns `{current_version, job}` for authenticated polling without calling Fuwu. `POST /api/deployment/jobs/` accepts JSON `{action, source_version, target_version, confirm: true}` and returns `202` with `{job}` after queueing. Invalid input returns `400`, an absent session returns `401`, insufficient privileges or invalid CSRF returns `403`, and a stale source version, invalid target direction, an active job, or a reserved image handoff returns `409`. Reads and ordinary business writes remain available during an image handoff.
- On a managed image with seamless handoff, a compatible upgrade or rollback keeps the HTTP listener open. Both target workers probe the application and database before taking traffic. In-flight requests can finish on the old release. No HTTP request is replayed by the switch. While `switching`, `current_version` can already show the new version. Wait for a terminal job status. A failed handoff keeps the live database. On updated managed images, explicitly approved SQLite expansions run in a short transaction while requests queue. Static files continue to be served. An unsuccessful online attempt resumes the source workers and retains committed writes. Other forward migrations fail the job by default. Only an explicitly enabled maintenance window may interrupt service and return `503` with `Retry-After` or a proxy error. After a connection error, read the current job before taking any further action.

Send the returned `csrf_token` as `X-CSRFToken` with the same-origin session cookie on mutations, including login and logout. Job records contain `id`, `action`, `source_version`, `target_version`, `status`, and `message`. Statuses are `queued`, `preparing`, `switching`, `succeeded`, and `failed`. The Docker control process owns artifact verification, migration checks and recovery. See [managed deployment](managed-deployment.md) for setup and data boundaries.

## Dashboard

`GET /api/dashboard/summary/`

Returns `telegram_users`, `telegram_groups`, `telegram_bots`, `active_tron_addresses`, `total_balance_sun`, `tron_errors`, `bot_enabled`, `tron_monitor_enabled`, and `generated_at`. `bot_enabled` is true when at least one bot is enabled.

With `REDIS_URL` configured, the Telegram user and group counts and TRON statistics are cached for 10 seconds. `generated_at` is the timestamp of that statistics snapshot. `bot_enabled`, `telegram_bots`, and `tron_monitor_enabled` are read from the database on every request. With caching disabled or unavailable, statistics are computed directly from the database. Response fields and types are identical in both modes.

## Settings

- `GET /api/settings/`
- `PATCH /api/settings/`

Writable fields include `telegram_api_id`, `telegram_api_hash`, `tron_monitor_enabled`, `tron_api_url`, `tron_api_key_env_var`, `tron_api_key`, `tron_api_key_append`, `tron_poll_interval`, `tron_default_energy_threshold` and `tron_default_bandwidth_threshold`. Telegram API ID and Hash use database values first and `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` as fallbacks. Telegram Hash is write-only and is encrypted with the project Fernet helper. Telegram account login also requires the [manual login switch](#telegram-client-accounts).

`tron_default_energy_threshold` and `tron_default_bandwidth_threshold` are global defaults. Each starts at `"1"`. Responses use decimal strings. PATCH accepts canonical decimal strings from `"0"` through `"9223372036854775807"` or JSON integers from 0 through 9007199254740991. Invalid values return 400 without saving either change. Omitted settings retain their values. New subscriptions across all bots copy both defaults on creation, including transfer-only subscriptions. Adding another monitoring mode, pausing or resuming preserves the stored thresholds. The absolute change must be nonzero and meet or exceed the corresponding threshold.

`tron_poll_interval` controls the `monitor_tron` address checks. The continuous block scanner follows the node's latest height independently by default.

Vben uses separate forms for Telegram API and TRON monitoring. Each PATCH sends only that section’s changes and merges only that section of the response, preserving unsaved edits on other cards. Database and Redis settings retain the independent runtime connections endpoint. Vben omits `tron_api_key_env_var` from the settings form and PATCH payload. Existing environment variable names remain readable by the provider as a fallback for deployments without stored keys. Both TRON credential fields are write-only. `tron_api_key` replaces the stored value and an empty string clears it. `tron_api_key_append` adds keys to the current database list. Separate entries by whitespace, commas, or semicolons, including Chinese commas and semicolons. Appending preserves the existing order and skips duplicates, including on retry. Omit both fields to keep the stored value. Sending both returns `400` and saves no changes. Concurrent settings writes apply in database write order, and each append uses the latest committed list. The TRON keys remain plain text in the database by explicit project policy.

The response returns `tron_api_key_configured` and `tron_api_key_previews`, an ordered array with one masked value per effective key. The legacy `tron_api_key_preview` returns the first masked value or an empty string. `tron_api_key_source` is `stored`, `environment`, or `null` when no effective key is configured. The environment variable is a fallback until a database value takes precedence. Appending the first database key does not copy any environment keys to the database. Django requires `CONFIG_ENCRYPTION_KEY` at startup with `DEBUG=0` for encrypted Telegram credentials. The TRON provider reads its configured API key directly from the database or the designated environment variable.

The TRON provider sends `TRON-PRO-API-KEY` on the initial request to the configured endpoint. Redirected requests omit this header. Set `tron_api_url` to the final API base URL when the destination requires an API key.

The environment variable defaults to `TRONGRID_API_KEY` and accepts the same separators as the stored list. Concurrent workers share a key rotation that advances when the client issues a request. HTTP 401 temporarily excludes the rejected key from that rotation and can trigger a new request to the configured endpoint with the next available key. HTTP 429 or HTTP 403 with a valid `Retry-After` sets a shared deadline for new requests. A JSON response with `success: false` and `statusCode: 429` follows the same backoff as HTTP 429. Requests already in flight may still finish. `Retry-After` accepts a delay in seconds or an HTTP date. A 429 without a valid delay uses bounded exponential backoff with jitter. Once the deadline passes, the next request prefers the next available key in the rotation. Keys on the same TronGrid account share its rate limits.

## Runtime Connections

`GET /api/runtime-connections/` returns `database`, `redis`, `restart_required`, `revision`, `lifecycle` and a masked `csrf_token`. Each connection object describes both the configuration for the next startup and the connection currently used by the Web process. Responses disable caching and omit hosts, database names, usernames, passwords, full URIs and raw driver errors.

| Field | Meaning |
| --- | --- |
| `configured` | A selected connection URI exists for the next startup. The default SQLite database can be connected with `configured: false`. |
| `source`, `editable` | The configuration source (`environment`, `settings` or `default`) and whether the caller can edit this connection. |
| `engine` | The current Django database engine, `sqlite` or `mysql`. This describes the running process and is present even when a saved change still needs a restart. |
| `options` | Available for connections that support field edits. Contains `port`, `username_configured` and `password_configured`, plus `db` and `tls` for Redis. Omitted for read-only connections and unrecognized URI options. |
| `status` | `connected` for a successful check, `disconnected` for a failed check, or `not_configured` when the process has no TRON Redis URL. Clients show an unknown state when an older server omits the result. |
| `checked_at` | Time of the check in ISO 8601 format. |

The checks run independently against the active Django default connection (`SELECT 1`) and the active TRON Redis connection (`PING`). They do not write any data, initialize the TRON namespace or test proposed addresses. A successful check establishes connectivity only. A database outage may prevent session authentication before either probe runs.

`restart_required` is true when either selected URI differs from the corresponding URI loaded at process startup. Repeating GET refreshes the checks without saving any changes.

Each of `lifecycle.database` and `lifecycle.redis` contains the following fields.

| Field | Meaning |
| --- | --- |
| `saved_version` | Version of the local override, including an explicit empty override. Null when the override is absent. |
| `effective_version`, `effective_at` | Selected URI version and ISO 8601 load time of the responding Web process. Other processes may still use a different configuration. |
| `next_start_version`, `pending_restart` | Selected URI version on the next start given unchanged startup inputs, and whether this differs from the active version. |
| `fallback_used`, `fallback_source` | Whether the next start selects `REDIS_URL` and its source (`environment`, `settings` or null when unused). |
| `check_reason` | Null on success, otherwise `database_check_failed`, `redis_check_failed` or `redis_not_configured` for the active process. |

Versions are opaque, keyed 32-character lowercase hexadecimal identifiers. Compare versions only within the same connection and signing key. Rotating the Django signing key changes them. They identify configuration inputs and give no assurance of data migration, schema compatibility, namespace ownership or worker readiness. The top-level `revision` binds both saved overrides, the process startup snapshot and the environment and fallback inputs.

`PATCH /api/runtime-connections/` accepts a nonempty JSON object up to 16 KiB. Send only the changed fields in `database` or `redis` when `options` is present. Send usernames and passwords as plain strings. The server encodes credentials for URI storage.

| Object | Accepted fields |
| --- | --- |
| `database` | MySQL requires `host`, `username` and `name` on first setup. Optional `port` (default 3306) and `password`. |
| `redis` | Requires `host` on first setup. Optional `username`, `password`, `port` (default 6379), integer `db` (0–2147483647, default 0) and boolean `tls` (default false). |

Ports are integers from 1 through 65535. Omitted fields retain their latest values. A missing, empty or whitespace-only password keeps the existing password for the same host, port, username and protocol. If any of these change and a password exists, supply a password explicitly. Changing only the database name or Redis index preserves the password.

The legacy write-only strings `database_url` and `tron_redis_url` remain supported with the same password rules. Use at most one representation per connection. Only the exact empty string clears the entire override, selecting SQLite or the existing `REDIS_URL` fallback. Whitespace-only URIs and duplicate JSON keys at any depth return `400` without a write. A saved URI can contain up to 4096 characters. Legacy Redis scheme names are saved in lowercase for driver compatibility. A legacy address with unsupported host syntax or invalid UTF-8 in its encoded credentials cannot be edited by field. Replace the entire address or explicitly clear the override.

Both operations require a Django superuser session or an eligible loopback request from the local development launcher. For `PATCH`, use the returned token as `X-CSRFToken` and send the same-origin session and CSRF cookies. With local configuration disabled, including Fuwu managed deployments, the endpoint retains `403 runtime_connections_unavailable` by default. Authorized callers can use `GET /api/runtime-connections/?include_managed=1` to read status with `managed: true` and both connections read-only. [Django CSRF protection](https://docs.djangoproject.com/en/5.2/ref/csrf/)

Invalid edits return `400` and attempts to modify an environment override return `409`. Both reject the entire update. The optional `field_errors` object uses the submitted connection field or `non_field_errors` as the key. A file access failure returns a generic `503`.

Send the latest `revision` as `expected_revision` with every edit. The server checks it under the write lock. A mismatch returns `409 runtime_connections_conflict` without writing either connection. Discard stale drafts, reload and review before resubmitting. Legacy clients that omit this condition still merge against the latest values in lock order and cannot detect stale edits.

To undo pending changes before restarting, submit only `expected_revision` and `restore_startup`, a nonempty list of distinct `database` or `redis` keys. Each must be editable and pending restart. This restores the original local overrides for the selected keys, removes overrides originally absent and leaves other keys untouched. It never copies environment credentials into the file. The running process retains its own startup snapshot only.

Writes atomically replace the owner-only `.runtime-connections.json` (0600) under a file lock and verify its contents by reading it back. The file retains the existing two optional URI keys and stores no version metadata. An unchanged edit skips replacement. Success includes the GET fields and `save_result` with `state` (`saved` or `unchanged`), `verified: true` and `before_revision`, even if an active connection check fails. A timeout, failed read-back, missing receipt or `503` can leave the write outcome unknown. Refresh and reconcile versions before retrying. Saving never restarts a process or contacts the proposed address.

Explicit process environment overrides take precedence over saved settings, which take precedence over `.env` defaults. Before switching, preserve a protected, verified backup of the working settings and a matching SQL and Redis recovery point. Pause intake, reconcile in-flight work, stop all Bot processes and check the destination data, drivers and `TRON_REDIS_PREFIX`. Restart Web and workers together, compare the selected versions with the planned target, refresh the probes and verify worker readiness before resuming work. If startup or validation fails, keep intake stopped. Have the deployment owner restore the verified settings and reconcile the paired data before restarting. After restart the previous process snapshot is gone and the UI cannot recover it.

## Operation Logs

- `GET /api/logs/settings/` returns `{"operation_log_enabled": true, "tron_scan_log_enabled": true}` by default.
- `PATCH /api/logs/settings/` accepts one or both fields as explicit JSON booleans and returns both saved settings. Omitted fields retain their values. Repeating the same value is idempotent.
- `GET /api/logs/` returns `{count, next, previous, results}` with the newest log IDs first. Use `page` and `page_size` (maximum 100). Each item has `id`, `created_at` (ISO 8601 with an offset), `resource`, `action`, `status_code`, and `duration_ms`.

| `resource` | Recorded `action` values |
| --- | --- |
| `broadcasts` | `create`, `cancel` |
| `bots` | `create`, `update` (including enable and disable), `delete`, `clone` |
| `bot-buttons` | `create` (including saved presets), `update`, `delete` |
| `telegram-accounts` | `login_start`, `login_code`, `login_password`, `check`, `delete` |
| `tron-addresses` | `create`, `update`, `delete`, `check` |
| `staff` | `create`, `update`, `delete`（含订阅资金授权变更和停用） |
| `shop-balances` | `create`（余额调整），`update`（订阅资金处理） |
| `shop-products` | `create`, `update`（含服务维护、商品上下架和批量上架） |
| `settings` | `update_settings`（含用户通知、冻结线索来源、冻结群和订阅管理群绑定），`check`（订阅管理群试发） |
| `modules` | `update` |
| `aws-accounts` | `create`, `update`, `delete` |
| `lightsail` | `create`, `instance_action` |

`operation_log_enabled` is checked when an allowlisted request finishes. When enabled, an HTTP result (including errors) creates one record and one `operation.completed` console line. Each HTTP retry is a separate attempt. Reads, the log settings endpoint, and unregistered operations are excluded. Records contain only the fields above. Request content, original URLs, credentials, and operator and target identifiers are omitted. Disabling preserves history. The most recent 1,000 rows are retained, and insertion and pruning commit together. On a log storage error, the operation keeps its original response and the server emits a rate-limited warning with the error type.

`tron_scan_log_enabled` controls the start, progress, completion and stop console events from `scan_tron_blocks`. Progress is reported at the first successful commit and then at most once every ten seconds while processing blocks in continuous mode. Both `tron.scan_progress` and `tron.scan_finished` report the chain tip sampled for that pass in `latest` and the most recent committed Redis cursor height in `last_scanned_block`. The Chinese console labels them 「最新区块」 and 「当前区块」. An unknown committed height is `null` in structured output and 「无」 in the Chinese console. Progress output also includes the scan target as `confirmed_height` in structured mode. The running command reads the switch before each eligible event. Startup configuration and scan failures always retain their error output.

A committed skip emits `tron.scan_backlog_skipped` even when routine scan logging is off. It records the sampled chain tip as `latest`, the committed height as `last_scanned_block`, and the skipped range and count as `first_skipped_block`, `last_skipped_block`, and `skipped`. The default console uses Chinese labels. The independent [solidified sweep](#automatic-recharge-checks) logs `tron.recharge_backlog_skipped` with its own skipped range and latest solidified height.

## Runtime status

All environments use the business modules directly. The retired `/api/network-controls/` collection, its detail routes and the `telegram_account_network` module alias return 404. No legacy network flag can block or authorize a request. Old rows are retained for rollback. Upgrade Vben and Django together. A cached client must reload before it can display task status or edit node settings.

`GET /api/runtime-status/` requires `settings.manage` and returns a non-cacheable report with `services`, `workers`, `pending_messages`, `active_recharges`, `broadcast_ready` and `recharge_ready`. Reading this report does not call an external provider. An unavailable store returns 503. Writes are unsupported.

`pending_messages` counts individual `pending` and `sending` deliveries for both broadcasts and single private messages across all bots. Cancelling a batch removes its deliveries from this count immediately. Independent batches remain in the count, and an in-flight send from the cancelled batch may still reach its recipient.

Service rows contain `key`, `label`, `state`, `detail`, `workers`, `last_success_at`, and `last_error_at`. Keys are `telegram`, `telegram_account`, `tron`, `bark`, `private_notice`, `aws_lightsail`, `usdt_price` and `price_888`. States are `waiting`, `ready`, `running`, `partial` or `error`. A ready on-demand service may have no actual call history. Check worker timestamps and recipient evidence separately.

For every valid service state, including `ready`, the client checks the operation's readiness flag and required workers separately. A false flag stays false. A true flag requires the matching service row and one valid running heartbeat for each required task. Otherwise the client displays the result as unknown.

- Each worker exposes `{key, label, state, detail, heartbeat_at, required?}`. When a business dependency is disabled or all private queues are disabled, the affected task returns `required=false`, `state=stopped`, `heartbeat_at=null` and a recovery hint. It contributes neither failures nor result times to the aggregate. This means the task is no longer required. Check for process exit and outstanding work separately. Missing `required` does not exempt a worker. A closed network alone can also stop work.
- Telegram polling can run alone when every private queue is explicitly disabled. Customer support, TRON lookup, recharge notices, price alerts and broadcasts share a process. When broadcasts are enabled, only the broadcast loop may signal readiness for new broadcasts. Single sends also require their own switch and private notices. A missing, duplicate or malformed worker or a contradictory positive readiness flag must not enable submission in the UI. Reopening requires progress under the current revision.
- `process_private_messages` 独立跟踪 `reminder`、`subscription_external` 和 `subscription_group` 三项订阅任务。执行需要生效的 `telegram`、`subscriptions`、`commerce` 模块。订阅任务心跳不能开启群发。监督进程在离线时仍可清除过期提醒草稿正文、将超时冻结转人工。订阅状态、冻结、库存预留和投递记录保存在 SQL 数据库，不新增 Redis 键。
- Freeze collection requires the TRON module and at least one eligible source. The account source requires the accounts module and an eligible logged-in account. The pending pool requires a configured endpoint. Without either source the collector waits. Bark chain alerts require the Bark and TRON modules and an authorized recipient. The scanner and resource sampler can run with commerce or recharge disabled. When TRON, commerce or recharge is disabled the recharge readiness check exits before accessing Redis. Other features may still use Redis.
- Worker states are `unknown`, `stale`, `stopped`, `waiting`, `running`, and `error`. Before launch the supervisor invalidates the previous worker and its subtask statuses together. While waiting for the first work-loop heartbeat, the worker reports `waiting` with `heartbeat_at=null` and cannot authorize new work. A status is stale after 60 seconds or when its business module or relevant connection configuration has changed. The report describes observed process work and does not issue a network probe. `broadcast_ready` is true only when Telegram is allowed, the broadcasts module is effective, and the private-message worker has a current running heartbeat. `recharge_ready` requires the TRON, commerce, and recharge modules, configured TRON credentials and persistent Redis, plus current running scanner and recharge-verification heartbeats. A failed receipt lookup or solidified sweep immediately revokes readiness. Normal receipt lookups do not block while in flight. Each lookup owns a unique claim token, an active claim cannot be duplicated, and a new consumer may take over only after 30 seconds. The previous consumer cannot clear, retry, complete or release a newer claim. A lookup that remains in flight for more than 30 seconds blocks readiness. Receipt failures remain blocking through retry backoff. An active consumer clears the failure atomically with task completion or with scheduling a normal unconfirmed receipt retry. Stopping the worker or losing the Redis completion write releases only the current claim and preserves an existing failure marker for the next consumer. Corrupt or legacy failure state remains fail-closed. A normal `pending_attempts` task whose provider lookup returned successfully does not make readiness false.
- The private-message worker serializes heartbeat writes with its stop transition. After the supervisor records `stopped`, late `running` or progress heartbeats are rejected. A broadcast pass that has not entered delivery because of a temporary network read reports `waiting` with reason `starting`; it becomes `running` only after delivery work has actually started. A malformed TRONSentinel retry record is treated as Redis unavailable and follows the existing retry path instead of terminating the monitor thread.
- For TRON resource monitoring, `heartbeat_at` continues to advance between samples. Only completed samples update `last_success_at` or `last_error_at`. A keepalive during a freeze-source retry delay also leaves the last result time unchanged.

The session flag `can_manage_network_options` controls the editor in 运行设置. It defaults to false in a client connected to an older server. Encrypted connection groups are managed separately at `GET /api/network-options/` and `PATCH /api/network-options/{key}/`. Both require a named staff superuser session and `settings.manage`. Writes require CSRF validation. A historical `settings=false` row cannot block access. PATCH accepts at most 1,200,000 bytes and rejects duplicate JSON fields, including nested target binding codes, with 400.

The settings editor checks the user and permissions from the same session. Leaving a cached settings page cancels any pending parameter read and clears the draft. Switching users or regaining access in another view does not start a request. Returning to the page or changing to another authorized operator on that page triggers one fresh read.

GET returns `{options}` with exactly the `pending`, `smtp`, `email`, and `webhook` groups. Each item exposes `key`, `version`, `source`, `configured`, and `invalid`, plus only safe status fields: `pending` exposes allowed host names and URL/API-key presence; `smtp` exposes host, port and credential-presence booleans; `email` and `webhook` expose target counts. No API key, password, email address, webhook URL or target alias is returned.

PATCH sends the current `version` and fields for that group. `pending` accepts `url`, `allowed_hosts`, and `api_key`; `smtp` accepts `host`, `port`, `user`, `password`, and `sender`; `email` and `webhook` accept a complete `targets` mapping. `{version, clear: true}` explicitly clears a group and prevents fallback to its environment value. A successful update returns the masked group status and applies to later work without restarting the process. Invalid input returns `400`, stale versions return `409`, unauthorized requests return `401` or `403`, and database or encryption configuration failures return `503`. Sensitive request values are excluded from audit text and responses.

`GET /api/bark/runtime-status/` returns `{network_enabled, account_network_enabled, worker_running, listener_running}`. This read requires `settings.manage` and the `bark` module. These fields reflect business-module availability and fresh worker heartbeats. They distinguish personal Bark delivery from the separately authorized Telegram personal-account listener.

## Telegram Client Accounts

- `GET /api/telegram-accounts/`
- `GET /api/telegram-accounts/runtime-status/`
- `GET /api/telegram-accounts/{id}/`
- `DELETE /api/telegram-accounts/{id}/`
- `POST /api/telegram-accounts/login/start/`
- `POST /api/telegram-accounts/login/code/`
- `POST /api/telegram-accounts/login/password/`
- `POST /api/telegram-accounts/{id}/check/`

以上接口要求 `accounts.manage` 和已启用的 `accounts` 模块。`runtime-status/` 只检查本地状态，不连接 Telegram，不返回凭据。响应仅含以下字段。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `network_enabled` | boolean | 兼容旧客户端，反映账号模块是否生效 |
| `credentials_configured` | boolean | API ID 为正整数且 API Hash 非空，未验证 Telegram 是否接受 |
| `ready` | boolean | 前两项均为真，可尝试手动登录或检查会话 |
| `network_version` | integer | 账号模块的版本，仅用于读取 |

「Telegram 账号」显示 API 凭据和登录就绪状态。页面重新可见或切换员工时重新读取，旧请求的结果不能覆盖新身份。未启用 `accounts` 时账号接口返回 403。缺少有效凭据时可维护本地记录，不能发码或检查会话。自动监听仍受本人授权及业务配置约束。
The account collection rejects generic `POST`, `PUT`, and `PATCH` with `405`. List queries use standard `page`, `page_size`, and `search`. Search covers `phone`, `telegram_id`, `username`, `first_name`, `last_name`, and `label`. Login states are `pending`, `code_sent`, `password_required`, `logged_in`, `session_expired`, and `error`. Temporary `code_sent` and `password_required` accounts can be resumed, but only `logged_in` sessions can be checked. Login requests accept an international phone number and never return API Hash, phone-code hash, password, or StringSession. Tests use fake Telethon clients.

Login steps return `account`, `account_id`, and `next_step` (`code`, `password`, or `complete`). A session check requires a `logged_in` account with a usable stored session. Other states return `400` before calling Telegram or changing the account. An authorized check refreshes the public profile and check time. Telegram reporting an expired or unauthorized session returns `200` with the updated `session_expired` account. A login or session result superseded by a concurrent change returns `409`. Refresh the account before retrying or resuming.

## Telegram broadcasts

All endpoints require `broadcasts.manage` (authenticated, active staff superusers only). The `broadcasts` module and its `telegram` dependency default on. While either module is paused, an authorized operator can still list cancellable bulk batches and cancel them before restarting delivery. Full history, preview, submission and all single-recipient operations remain gated. The worker must report fresh progress before new messages can be submitted. Session and CSRF checks apply. POST accepts only the listed JSON fields. Responses are never cached.

| Request | Contract |
| --- | --- |
| `POST /api/broadcasts/preview/` | Send `bot` (positive local integer) and `text` (nonblank plain text whose Telegram UTF-16 length is at most 4096 code units). Returns `bot`, `bot_name`, decimal string `telegram_bot_id`, original `text`, `total` and a signed `confirmation` or null for an empty audience. No writes or Telegram calls. |
| `POST /api/broadcasts/` | Send the original `bot`, `text` and `confirmation`. Returns a summary, 201 on enqueue or 200 for the same submitted preview, including after cancellation. With Telegram enabled and the delivery worker offline, an exact replay still returns the original batch without adding deliveries. A new confirmation returns 409 until the worker is ready. |
| `GET /api/broadcasts/?bot=1` | One required local bot ID. Returns standard pagination with the newest batches first, including prior identities with their original Telegram bot IDs. |
| `GET /api/broadcasts/pending/?bot=1` | Same bot scope and pagination. Only uncancelled bulk batches with pending or sending deliveries are included. Available during a pause. No recipient list or private batch is returned. |
| `POST /api/broadcasts/{request_id}/cancel/` | Send only `bot`. Available for bulk cancellation during a pause. Returns 200 with the current summary. Cancels pending rows only. Repetition and cancellation after completion have no further effect. In-flight calls may finish. |

A summary includes `request_id` (UUID), `bot`, `bot_name`, `telegram_bot_id` (string), `text`, `created_at`, nullable `cancelled_at` and `retry_at`, and counts `total`, `pending`, `sending`, `sent`, `failed`, `unknown`, `cancelled`. Recipients are never returned. The SQL batch stores the text and each delivery stores a chat ID. Deleting a bot deletes its batches and deliveries. Operation logs record submit and cancel attempts without content or identifiers.

The server binds the preview to the operator, local bot, public bot identity, exact text, ordered recipient digest and versions of the relevant modules and their parents. New submissions expire after ten minutes. Invalid input returns 400, missing resources or mismatched cancellation targets 404, and stale previews, changed audiences or unavailable bot configuration 409. One transaction snapshots all recipients with a unique batch and chat pair. No new contacts join an existing batch.

Both bulk and single-recipient submissions check module versions before and after writing the recipient snapshot. A detected change rolls back the new batch and requires another preview, including after a quick disable and re-enable. A pre-upgrade confirmation without module versions also requires a new preview. If the original request was already committed, an authorized caller can replay the original confirmation once the relevant modules are enabled to retrieve the existing batch without resending.

On MySQL a new submission locks the `telegram` and then the `broadcasts` module rows through commit. Both switches can use a version 0 row before their first explicit save. If a pause commits first, submission must recheck the switch. If submission commits first, the batch is visible when the pause succeeds. SQLite serializes writers before the first read. A failed or timed-out pause requires a fresh state check.

A batch with only `sending` deliveries stays in the pause queue so the operator can stop retries. Cancellation sets `cancelled_at` immediately and leaves the current send in flight. If Telegram accepts it, the delivery becomes `sent`. A definite rejection eligible for retry, such as HTTP 429, becomes `cancelled` instead of returning to `pending`. Unknown outcomes remain `unknown`. A mixed batch also cancels all remaining pending deliveries.

The `text` limit is measured in Telegram UTF-16 code units for both preview and enqueue requests. A BMP character uses one unit and a non-BMP character such as `😀` uses two. `2048 * "😀"` is within the limit, while `4096 * "😀"` returns `400`; the front-end counter uses the same rule.

Only active human users with a positive ID and confirmed private interaction with this bot identity qualify. The directory is always available to authorized staff. New Telegram activity reaches it only while the bot can receive updates. Migration `0051` retains first-welcome flags and only backfills private links with matching identity evidence from delivered keyboard layouts, private support actors, shop accounts, TRON subscriptions, Bark bindings or +888 watches. An unverified old link needs a fresh private message.

The broadcast lane in `process_private_messages` checks up to 30 pending rows per pass. It verifies the token and getMe identity and rechecks eligibility, cancellation, bot state and module switches before sending. A conditional update reserves each recipient once. Disabling the bot or module pauses delivery. A replacement identity or ineligible user cancels the affected pending delivery. In-flight calls may finish. Telegram 429 defers the bot for retry_after (default 30 seconds). Credential errors and failed identity probes defer the batch for five minutes. A definitive 400 or 403 fails that recipient. Timeouts, ambiguous send failures and sending reservations older than 90 seconds become unknown and are never automatically resent. Successful delivery means Telegram accepted the message. For both single-recipient and bulk jobs, a database error during the final checks before the send call stops the pass. Under the batch lock, the worker may release only that recipient's matching, unexpired reservation to pending or mark it cancelled if cancellation won. A failed release leaves recovery to the normal lease expiry rule. The worker never requeues an ambiguous send.

### Sending a private message

These routes use local IDs and require the same staff superuser and session checks as broadcasts. The `private_messages` module requires both `broadcasts` and `private_notices`. Secretary Mode delivery still requires consent for the selected channel.

The first read of `private_messages` inherits the historical `directory` choice, defaulting to enabled when both rows are absent. Reading creates no rows. An old `directory=false` keeps single-recipient messages paused at version 0 with reason `legacy_directory_disabled`. Directory access and ordinary broadcasts remain independent. Review the backlog before enabling this switch. An explicit versioned save overrides the inherited choice without changing the old row. Eligible pending messages can then resume when all dependencies and network checks pass.

The worker filters paused single-recipient jobs before taking the next page of deliveries. A module version change before sending releases an unsent reservation to pending or honors a concurrent cancellation. A later worker pass makes a fresh decision. Before resuming delivery, reconcile pending jobs and cancel obsolete ones during maintenance with the worker and supervisor stopped.

Before rolling back to a build that ignores `private_messages`, stop submissions and delivery, account for outstanding sends and keep the shared `broadcasts` switch disabled if the legacy `directory` setting would permit paused single-recipient deliveries. Keep both rows and their versions. Resume only after verifying the old gates and reviewing pending or uncertain deliveries.

| Endpoint | Contract |
| --- | --- |
| `GET /api/broadcasts/private-recipients/?bot=1` | Paginated active human contacts of the current bot identity with confirmed private history. Returns local `id`, string `telegram_id`, `username`, `first_name` and `last_name`. Optional `search` accepts numeric Telegram ID, username or name. |
| `POST /api/broadcasts/private-preview/` | Positive local integer `bot` and `user`, and nonblank plain `text` whose Telegram UTF-16 length is at most 4096 code units. Returns the preview with `user` and `total=1`. No network call. |
| `POST /api/broadcasts/private-send/` | Same fields plus the signed private `confirmation`. Returns the summary with `user`, 201 on enqueue and 200 on exact replay. A missing user cannot trigger a broadcast. Stale, changed or wrong-purpose confirmations return 409. |
| `GET /api/broadcasts/private-history/?bot=1&user=2` | Paginated single-recipient summaries scoped to both IDs and current Telegram bot identity. The regular broadcast list excludes these records. |
| `POST /api/broadcasts/{request_id}/cancel/` | Supply both `bot` and `user` for a private batch. Only pending deliveries can be cancelled. |

Private and broadcast previews are purpose-specific. The delivery queue verifies the target and current permissions before dispatch. A managed version switch can temporarily reject new private submissions with 409. The log stores operation metadata only. The sender history stores the submitted text and target, never incoming Telegram private conversations.

## Telegram Bots and Buttons

- `GET /api/bots/`
- `POST /api/bots/`
- `GET /api/bots/{id}/`
- `PATCH /api/bots/{id}/`
- `PUT /api/bots/{id}/`
- `DELETE /api/bots/{id}/`
- `POST /api/bots/{id}/clone/`
- `GET /api/button-presets/?bot={id}`
- `POST /api/button-presets/`
- `GET /api/bot-buttons/`
- `GET /api/bot-buttons/submenu-presets/`
- `POST /api/bot-buttons/`
- `GET /api/bot-buttons/{id}/`
- `PATCH /api/bot-buttons/{id}/`
- `DELETE /api/bot-buttons/{id}/`

Bot routes accept and return JSON. Writable bot fields are `name`, `username`, `telegram_id`, `token`, `token_env_var`, `enabled`, `welcome_enabled`, `welcome_message`, `clone_enabled`, `reply_keyboard_visible`, and `inline_buttons_visible`. The optional `token` string is write-only. A nonempty token sets or replaces the stored credential, omitting `token` retains it, and an explicit empty string clears it. The database stores it encrypted with Fernet using `CONFIG_ENCRYPTION_KEY`. `SECRET_KEY` is required in all environments and governs Django signing. Explicit `DEBUG=1` permits legacy key derivation from `SECRET_KEY` when the encryption key is absent. For an existing database that used the fallback, set `CONFIG_ENCRYPTION_KEY` to the original signing key before rotating `SECRET_KEY`. API responses exclude both plaintext and ciphertext.

`reply_keyboard_visible` and `inline_buttons_visible` are independent booleans. Existing bots and new bots with omitted fields default to `true` for both. On update, each omitted field keeps its saved value. The button settings page sends the single changed field in `PATCH /api/bots/{id}/`. Repeating the same value has the same effect, and writes to one flag leave the other flag and individual button configuration intact.

`name` is the local label. Responses include the read-only `telegram_name`, which is `null` until the first successful profile sync. For enabled bots with usable credentials, the continuous worker saves the Telegram display name, username, and bot ID from `getMe`. Telegram may report no username, which is stored as an empty string. Existing clients can still supply `username` and `telegram_id`; the next successful sync verifies these fields against Telegram. Omitting them on a partial update preserves the current values. List search covers the local label, Telegram display name, username, Telegram ID, and token environment variable name. List and detail requests read the saved profile from the database.

`token_env_var` is an optional uppercase environment variable name for legacy configurations. New bots can leave it `null`. The stored token takes precedence. The environment variable supplies a fallback when there is no stored token, including after clearing it. An encrypted token that cannot be decrypted prevents use of that credential and its fallback.

Responses include a boolean `credential_configured` indicating whether a token is available for polling, and `credential_source` with `stored`, `environment`, or `null`. A stored token that cannot be decrypted reports `stored` with `credential_configured=false`. Responses also include read-only `button_count`, `clone_count`, and `cloned_from`.

For `PATCH` or `PUT /api/bots/{id}/` the JSON body accepts a write-only `expected_updated_at`. Pass the exact `updated_at` string from the original response including timezone and fractional seconds. An invalid value or a version supplied on creation returns `400`. An outdated version returns `409` without applying the update. The database checks the version in the write itself. After a conflict or a lost response, reload and compare the saved configuration before deciding to retry. Older clients can omit the version and keep their previous update semantics. Omitted `enabled` preserves the saved intent. The management page sends `enabled=false` when creating a bot or replacing or clearing its stored token. The operator starts it separately, including when a legacy environment fallback becomes available.

**Polling status.** Full bot responses report the saved intent in `enabled` and the observed state in `runtime_state`. The read-only `runtime_blocking_reason` is a stable code or `null`. The read-only `runtime_checked_at` is the timestamp of the relevant observation or `null`. Directory selectors omit these fields. Reading or saving a bot does not contact Telegram.

| `runtime_state` | `runtime_blocking_reason` | Operator action or interpretation |
| --- | --- | --- |
| `stopped` | `operator_stopped`, `worker_stopped` | Stop is saved with no observed active worker, or the poller stopped despite enabled intent. Check the supervisor for the latter. |
| `stopping` | `stopping` | Wait for the previous poller to exit before reusing its Telegram identity. |
| `blocked` | `credential_unavailable`, `identity_conflict` | An administrator must check the credential or duplicate identity in the bot editor. |
| `blocked` | `module_disabled` | Check the current Telegram polling and delivery module in 模块管理. A retired network switch cannot block polling. |
| `waiting` | `awaiting_heartbeat`, `starting`, `configuration_changed` | Wait for the current configuration to produce a result. Check the supervisor if none arrives. |
| `running` | `null` | The bot passed the initial identity request and completed a polling batch, possibly empty, under the matching configuration. |
| `error` | `credential_rejected`, `identity_failed`, `poll_failed`, `update_failed` | Check credentials for a 401, then connectivity, request progress or update processing logs. |
| `unknown` | `heartbeat_stale`, `status_unavailable` | Refresh and check the worker and storage. Future timestamps, expired activity and invalid observations cannot establish readiness. |

The diagram shows the common transitions for one bot. `enabled` remains the operator’s intent during a block, failure or lost observation. Refreshing the list reads current evidence without starting another worker.

```mermaid
stateDiagram-v2
    [*] --> stopped
    stopped --> blocked : Start saved with unmet prerequisites
    stopped --> waiting : Start saved with prerequisites met
    blocked --> waiting : Credentials and permissions restored
    waiting --> running : Identity verified and matching poll completed
    waiting --> error : Startup or first poll failed
    running --> waiting : Configuration changed
    running --> blocked : Permission revoked or credential unavailable
    running --> error : Poll or update failed
    error --> running : Retry completed under current settings
    running --> unknown : Evidence expired or unreadable
    unknown --> running : Fresh matching success observed
    running --> stopping : Stop saved while old worker is active
    stopping --> stopped : Worker exited and Stop remains saved
    stopping --> waiting : Worker exited after a rapid restart
```

Continuous polling samples each bot about every two seconds. Unchanged observations are written at most once per five seconds. State changes bypass this limit. A running observation expires after 60 seconds without a refresh, and an active thread without polling progress for 65 seconds reports an error. The SQL `NetworkHeartbeat` row `bot_poll:<local id>` uses the local ID, configuration timestamp, stop generation and polling module versions to identify the configuration. The revision contains no token material. The supervisor clears earlier success on restart. Shared worker health, delivery results and a `--once` run cannot establish individual readiness. A successful API deletion also removes that bot's observation.

Migration [0062](managed-deployment.md#单机轮询升级与回退) adds a nullable internal `polling_generation` column to each bot. Saving Stop replaces its value in the same SQL statement. A rapid Stop and Start invalidates requests from the earlier generation even if the supervisor missed the stopped state. Other bots keep polling. Repeating Start or editing an enabled bot's welcome settings preserves the current generation. A failed or rolled back stop leaves the previous generation in force.

Polling rechecks the bot's saved enablement and credential binding after receiving a batch, before each update and before each network request. If revoked, an unprocessed update stays unacknowledged. Both continuous and single-batch polling read the latest committed bot settings at the start of each update, including changes to welcome text and button visibility within a batch. An update already in progress may finish using its earlier settings. Existing pending replies keep their saved content.

An already dispatched request can finish after Stop. If the outcome is lost, the receipt can still hold a pending reply. A replay for the same bot identity resumes pending replies and may duplicate a delivery whose acknowledgement was lost. A status storage failure alone never initiates a delivery retry.

The bot replaces these placeholders when it renders `welcome_message`.

| Placeholder | Value |
| --- | --- |
| `{first_name}` | The user's Telegram first name, falling back to their username and then their user ID. |
| `{last_name}` | The user's Telegram last name. Empty when unset. |
| `{username}` | The user's Telegram username without `@`. Empty when unset. |
| `{user_id}` | The user's numeric Telegram ID. |
| `{group_title}` | The current group's name. Empty in private chats. |
| `{group_id}` | The current Telegram chat ID, including the private chat ID when used in a private chat. |

For example, `欢迎{first_name}加入{group_title}！` can render as `欢迎小明加入读书群！`. Only the six exact placeholders above are expanded. Double braces `{{` and `}}` produce literal braces. Unknown names, attribute or index access, conversions, format specifications and malformed braces cause the entire template to be sent as written. Substituted text is never expanded again.

A generated clone name reserves room for the suffix ` 副本` within the 128-character limit. The same rule applies to a confirmed private clone. A caller-supplied name exceeding the limit returns `400`.

The clone endpoint requires `clone_enabled=true` and copies the welcome configuration, both visibility flags, buttons and all saved presets (including unused ones) into a new disabled bot. It remaps both parent and preset IDs and preserves each placed button's own content. The clone starts with no Telegram ID, username, or stored token. A unique legacy token environment variable name is generated unless one is supplied. Use the bot edit endpoint to save a separate token. Enabling a clone or changing its active credentials requires a resolvable token with a distinct Telegram bot ID. A missing or conflicting identity returns `400` with `detail` and rolls back the edit. This local check uses configured IDs and token prefixes. Telegram verifies the credential when polling starts. The continuous manager starts eligible clones on refresh and waits for an old worker with the same identity to stop. Original bots take priority over conflicting clones. The optional `billing_plan` field is reserved for future paid cloning. The response includes `billing.status=reserved` and `billing.provider=billing-not-configured`.

Button writable fields are `bot`, `parent`, `preset`, `text`, `callback_text`, `url`, `module`, `placement`, `row`, `position`, `enabled` and `submenu`. Use a URL with `module=""` for a link button. Use `module="menu"`, `"tron_monitor"`, `"tron_transfer"`, `"tron_resource"`, `"tron_gram"`, `"tron_price_888"`, `"tron_threshold"`, `"tron_addresses"`, `"tron_bark"`, `"price_888_floor"`, `"price_888_rate"`, `"price_888_mine"`, `"notifications"`, `"usdt_price"`, `"user_id"`, `"group_id"`, `"channel_id"`, `"profile"`, `"recharge"`, `"balance"`, `"orders"`, `"shop"`, `"welcome"`, or `"clone"` with `url=""` for a Telegram module button. Custom presets use `module="preset"` and optionally include a URL in the reply. Creating a button with a URL and omitting `module` preserves the legacy contract. On `PATCH`, switching between a link and a module requires setting the new destination and clearing the previous one. Responses include both destination fields. The bot list supports filtering by `enabled`. The button list supports filtering by `bot`, `enabled`, and `placement`. Deleting a bot with protected commerce records returns `409`. It can be disabled through the usual edit endpoint.

`placement` accepts `inline` (消息按钮) and `keyboard` (底部键盘). Responses include the read-only `placement_label`. Existing buttons and create requests that omit `placement` use `inline`. Updates that omit it retain the saved placement, and cloning copies it. Coordinates are unique per bot, direct parent and placement. Enabled keyboard labels must be unique within a bot. Keyboard labels cannot start with `/`. Conflicting positions or enabled labels return a field-level `400`. A concurrent edit to the same configuration during a save returns `409` so the caller can reload before retrying.

`parent` is a nullable local button ID. Null selects `/start`, the default for existing rows and new buttons. PATCH preserves an omitted parent. Read-only `parent_text` gives the direct parent's label or `/start`. A parent can be any module button on the same bot, including a custom preset with a URL. Depth is derived from the parent chain without a fixed limit. Moving an entry within the same bot preserves its descendants. Saving an independent entry from a built-in action creates a regular module button and leaves the source submenu unchanged. Self-references and cycles return `400`. A button with children cannot be transferred to a different bot, deleted or converted to a direct link. These requests return `400` until all children are moved or removed. Cloning remaps all parent IDs to the new bot. Non-root keyboard buttons reserve the text `↩️ 返回上级`.

`menu` opens a custom menu without executing a business action. Configured children appear when entering their parent. Existing built-in actions keep their own callbacks. Mixed layouts use separate messages for inline actions and a bottom keyboard. A nested inline entry binds the parent ID. Disabled ancestors and stale entry points cannot dispatch child actions. Commands such as `/shop_recharge` and `/monitor` skip disabled branches. Recharge and monitoring drafts recheck the originating button's ancestors when the user submits input. An expired branch invalidates the draft without creating an order or subscription. A private keyboard tracks the last confirmed parent in `TelegramBotUser.keyboard_parent_id` alongside the layout digest. Rejected sends and timeouts leave that position unchanged. A saved reply carries the intended parent for retry, stripped before transport. Back navigates one level and restores the parent menu and configured children without repeating input requests or confirmations. A private `/start` restores the root, and group replies only expose group-eligible inline branches.

For `PATCH`, `PUT` and `DELETE /api/bot-buttons/{id}/`, use both query parameters `bot` (the original bot ID) and `expected_updated_at` (the URL-encoded `updated_at` value from the original list or detail response, including its timezone and full fractional precision). Pass the timestamp string directly to the query encoder. Converting through JavaScript Date loses microseconds. For an intentional move the request body contains the destination `bot`. The edit dialog saves the label and the reply separately in the same versioned update.

`callback_text` is the plain text sent on a successful menu entry. An empty string restores default copy. Use at most one `{content}` to insert the original reply. Without it, custom menus, custom presets, monitor and welcome entries replace the default text. Other entries prepend the custom text and preserve balances, URLs, prompts and confirmations. The limit is 4096 UTF-16 units. If expansion is too long, the default reply is sent intact. Commands, errors, subsequent steps, completed transactions and automatic welcomes keep their own messages. Direct inline links (`module=""`) have no callback and reject nonempty copy. Switching to an inline link clears omitted copy.

### Saved button presets

`GET /api/button-presets/?bot={id}` requires `buttons.read` and exactly one positive local bot ID. Missing, repeated or invalid IDs return `400`. The collection uses standard pagination in ascending ID order. Each item contains `id`, `bot`, `text`, `callback_text` and `url`. The collection supports listing and creation only.

`POST /api/button-presets/` requires `buttons.manage`. Send the local `bot` ID and single-line `text` (1–64 characters). Optional `callback_text` (up to 4096 UTF-16 units and at most one `{content}`) and `url` (HTTP or HTTPS, up to 500 characters) default to empty strings. Saving a preset does not place a button or change `button_count`. For example, save `{"bot":1,"text":"帮助","callback_text":"查看{content}","url":"https://example.org/help"}` before choosing its location.

Creation locks the bot and enforces a unique label within that bot. The response returns the saved item with `201` on creation or `200` for an identical retry after trimming whitespace. Different content under the same label returns `400` on `text` without overwriting the saved item. If the response is lost, repeat the same request.

Place a preset via `POST /api/bot-buttons/`, for example `{"bot":1,"module":"preset","preset":7,"placement":"inline","parent":null,"row":1,"position":1}` for preset ID 7. Missing, unknown or cross-bot references return `400`. Other modules have `preset=null`. Switching away from the preset module clears an omitted reference. Selecting a preset on creation or changing its ID copies defaults for omitted `text`, `callback_text` and `url`. Each placement can override these independently, including clearing either optional field. Further edits with the same ID preserve omitted values. Failed placement leaves the saved preset available. Check the button list before repeating a placement after an uncertain result.

Both placements reply with the button label by default. Custom copy replaces the label or inserts it at `{content}`. A URL adds an inline button labeled 打开链接 to the reply alongside any configured children. Built-in submenu overrides remain separate.

### Built-in buttons and shortcuts

`GET /api/bot-buttons/submenu-presets/` requires `buttons.read` and returns defaults by module and action. Each button includes read-only `submenu_presets` for its module. `submenu` contains overrides only, for example `{"transfer":{"text":"转账变动","row":1,"position":1,"enabled":true}}`. Use an empty object to reset. Omitted values on PATCH preserve the current overrides unless the module changes. Actions are fixed for `tron_monitor` (transfer, resource, gram, price_888, threshold, addresses, bark, price_888.floor, price_888.rate, price_888.mine), `tron_price_888` (floor, rate, mine), `profile` (home, deposit, ledger, orders), `shop` (products, orders, home, recharges) and `clone` (confirm). Each override must supply all four fields. Labels are single-line, 1–64 characters. Within each group, rows 1–20 and columns 1–8 are unique as pairs, even for disabled entries. Keep at least one action enabled in each group. The server generates callback data, checks the latest enabled state for old buttons and copies both reply text and overrides on clone.

The seven `tron_monitor` actions are also available as standalone private buttons. Use `module="tron_<action>"` with `url=""`. Only `tron_price_888` accepts a nonempty `submenu` among these seven modules. For example, `module="tron_resource"`, `placement="keyboard"` and `parent=null` start resource address input directly from the main keyboard. Either placement works under any eligible parent. Each shortcut has its own label, enabled flag and callback copy, independent of any monitor menu overrides. It works without a monitor menu. The original `/monitor` command still requires an enabled `tron_monitor` entry.

The initial shortcut reply supports a prefix or one `{content}` placeholder. Follow-up subscription controls and input drafts check the originating bot, user, button, module and active parent path. Changing the button type invalidates those older controls and inputs. Existing menu callbacks keep their `mon` prefix and pre-upgrade drafts default to `tron_monitor`. An active keyboard shortcut replaces the current monitoring input within the same update transaction.

The `usdt_price` module supports inline and reply keyboard buttons. It uses fixed filters without a configurable submenu. Users can also send `/uprice [买入|卖出] [CNY amount]` in a group or private chat, or type `U价` or `实时 U 价` in private. The amount defaults to zero and accepts up to 12 integer digits and two fractional digits. Buying USDT selects the lowest OKX sell ads first. Selling selects the highest buy ads first. All, bank, Alipay and WeChat filters preserve the direction and amount and edit the original message. Up to ten matching public offers appear. Conversion divides the CNY amount by the first visible unit price, rounded half up to two decimals. No orders are created and ad limits are not evaluated.

The polling process fetches each public USDT/CNY book outside the update transaction, after obtaining the send lease. It shares a ten-second in-memory snapshot per direction across bots in that process. A failed read suppresses further reads for three seconds. The client uses a six-second socket timeout. Disabled, unavailable and empty markets have separate responses. The existing receipt saves the rendered message and timestamp before sending, so a delivery retry preserves the quote. The inline selection is revalidated against the source message and any configured source button. An unchanged edit is a successful retry. No new Redis keys or REST endpoints are needed.

Invalid, empty or repeated conditions return `400`. Removal or a change of owner returns `404`. A stale version under the original owner returns `409`. The database compares the owner and version again at write time, including before deletion. Old clients may omit either condition and forgo that check against the original page. Vben sends both, preserves an edit draft on conflict and asks the operator to refresh. After a non-first list page returns `404`, it retries page one once with the same search and bot.

Vben sends changed fields for bot configuration, TRON address labels and enablement, and runtime settings. Omitted credentials keep their existing values. An explicit replacement, append or clear uses the existing credential contract. The bot editor and start/stop actions send a version condition. Updates without a version condition retain last-write semantics for the supplied fields.

Private `/start` and first welcomes attach the active bottom keyboard directly to the welcome. When there are no eligible bottom keys, inline-only configurations retain the inline welcome. Group welcomes use inline buttons. A keyboard key sends its exact label as private message text. Link keys reply with the URL. Module keys use the same actions as inline buttons. [Telegram Bot API reply keyboards](https://core.telegram.org/bots/api#replykeyboardmarkup)

Buttons are read per interaction. The running poller refreshes bot-wide visibility switches about every two seconds. A changed layout is attached to the next eligible private reply without replacing an inline business menu. Hiding the keyboard or deleting the last key removes a previously displayed keyboard. Removal replaces the inline menu for one welcome after a confirmed keyboard delivery. On upgrade, existing private chats of bots with bottom keys (including disabled keys) start with an unknown layout and follow the same removal rule. New chats, group-only users and bots with only inline buttons start without a keyboard. Subsequent welcomes can show the inline menu even while the bottom keyboard is disabled. Only a confirmed delivery updates the per-bot user layout digest. Replays use the original saved payload. Disabling message buttons blocks new entries from old inline buttons. Previously sent messages remain unchanged. [Telegram Bot API keyboard removal](https://core.telegram.org/bots/api#replykeyboardremove)

Module buttons dispatch inside Telegram. The worker checks the current bot, button and module before each operation. Welcome renders the configured template for the clicker when welcomes are enabled. In private chat, the address monitoring module defaults to seven inline entries, ordered as 转账监听, 资源监听, gram地址监听, 888价格监听, 监听阈值设置, 地址管理, and Bark 通知. The first two entries accept a TRON address and enable the chosen mode. Threshold settings and address management list only the requesting user's subscriptions for the current bot identity. They support setting each metric separately, pausing and resuming each mode, and deleting an address subscription after confirmation. The gram entry displays its input prompt. The 888 entry opens [the private +888 menu](#private-888-prices). The existing `/monitor <address>` command returns the saved public balances and timestamp for the exact monitored address. Cloning requires a private chat, an enabled clone button, `clone_enabled=true`, and the clicker's confirmation. It copies the template into a disabled bot without credentials. The database keeps one active clone record per source and requester.

An owner can save at most 10 distinct addresses per bot identity. Paused addresses count toward this limit. A repeated enrollment keeps the other mode and existing thresholds. The resource switch also covers account permissions, contract approvals, revocations and direct TRC10 transfers. These chain events have no amount threshold or incoming-only filter. TRX and USDT each default to 1. Energy and bandwidth use the current settings defaults. TRX and USDT thresholds are positive amounts with at most six fractional digits. Energy and bandwidth thresholds are nonnegative integers, and 0 means any nonzero change. Draft input expires after 10 minutes. A new menu action replaces the draft, and `/cancel` and `/start` clear it. Subscription configuration and pending Telegram notifications are kept server-side.

Address management accepts a private remark of up to 80 characters. Send `-` in its input prompt to clear it. Compact transfer and resource notices omit the remark. Legacy text delivery appends the current remark when present. Address management also sets transfer notices to both directions (default) or incoming only. The scanner applies this filter when creating new notices. A transfer to and from the same monitored address still produces at most one notice per subscription and selected source event. Direction changes leave already queued notices eligible for delivery under their existing state.

The `profile`, `recharge`, `balance`, `orders` and `shop` modules are private-only. They support both configured placements and are excluded from group welcomes. The profile shows the Telegram user ID, public username, saved subscription count including paused subscriptions, both shop balances and order count. User records are scoped to the local bot, the verified Telegram bot identity and the current user.

Dashboard-managed snapshots are available under the existing private `/monitor` command rules. Self-service snapshots are available to an owner of that address subscription on the current Telegram bot identity.

The button and member pages search bot and group options through the paginated collection endpoints. A URL-selected bot or group uses its detail endpoint, so it can resolve beyond the first options page. An invalid or missing record leaves that filter unresolved until the operator changes it. The button editor saves to the bot verified for that form.

The management page's Start and Stop buttons write `enabled` on `PATCH /api/bots/{id}/`. The saved `enabled` value is the polling supervisor's source of truth at startup and during configuration refresh. Omitting `enabled` keeps the saved value on update. Supervisor shutdown stops workers and preserves the saved value for the next launch.

The response confirms the saved configuration. After committing an update that includes `enabled`, Django logs `bot.enabled_saved` at INFO with the local bot ID and saved setting. A running `run_bot` applies the configuration on its next check, confirms token availability, and reports the polling lifecycle separately.

## Private +888 prices

The existing `tron_price_888` button, the `price_888` action of `tron_monitor` and private `/888` open 地板价, 汇率 and 我的监控. The three Chinese labels also work as private messages, with or without their emoji. Configured keyboard keys take priority. There are no new REST fields or Redis keys. Button callbacks check the bot, source module, active parent path and applicable submenu setting. A disabled entry cannot be used to submit a pending price input. Command and keyword access uses the default layout independently of configured buttons. A disabled bot or a different Telegram bot identity cannot manage existing watches.

The three actions use the same flat override format at both levels. In `tron_monitor`, the keys `price_888.floor`, `price_888.rate` and `price_888.mine` form a separate third-level group under `price_888`. In `tron_price_888`, use `floor`, `rate` and `mine` directly. The default first row contains 📊 地板价 and 💱 汇率. The second row contains 📋 我的监控. For example, a partial set of overrides in a monitor button can be represented as `{"submenu":{"price_888.rate":{"text":"美元汇率","row":1,"position":2,"enabled":false}}}`. A supplied `submenu` replaces all overrides for that button. To reset one group, remove its keys while retaining the others.

Disabling the parent keeps its child overrides. Refresh, category selection, watch management and pending threshold input check the current parent and applicable action. A quote displays the configured link to 我的监控 only while that action is enabled. Existing subscriptions keep running when a menu entry is hidden. The third-level back button returns to the current monitor menu. Standalone `price_888_floor`, `price_888_rate` and `price_888_mine` each open only their own action in private chat, with either placement and no submenu overrides. Their follow-up controls bind the source module to the action.

Both lists use the first page of [Fragment's ascending fixed-price listings](https://fragment.com/numbers?sort=price_asc&filter=sale). 普通号码 includes all valid listings and 无4号码 excludes numbers containing the digit 4. Each returns up to three distinct numbers by ascending TON price, preserving source order on ties. Each item carries a Telegram text link to the number. USD values use the same page's unrounded TON/USD rate, rounded half up to the cent after multiplication. A missing rate leaves TON quotes and TON watches available.

Market reads require the `price_888` module. Only the public list request leaves the service. The client uses an eight-second socket timeout, a 1,500,000-byte limit before and after decompression, and a process-local 30-second cache shared by all bots with five seconds of backoff on failure. The poller obtains the send lease before the read, outside the update transaction. It freezes the rendered quote on the receipt before the first send. Replays reuse that quote.

A SQL watch belongs to one local bot, Telegram bot ID, user, number category and currency (`TON` or `USD`). Each of the four combinations accepts a positive decimal with up to 12 integer and two fractional digits. Inputs and delete confirmations use the existing ten-minute subscription draft, mutually exclusive with address, support and recharge inputs. Only an independent +888 draft may omit the source button. A new input supersedes the prior one. The user row serializes configuration changes with the update receipt. Pausing, resuming and deleting require the current watch revision, deletion also requires a live single-use confirmation. Saving an active threshold unchanged preserves the previous alert state.

The `price_888` thread of `process_private_messages` shares one read across at most 30 due watches. It skips the request if none qualify. Each normal check schedules the next check 60 seconds later. Samples older than the scheduled time or at least 60 seconds old cannot trigger or reset a watch. The first observation at or below the threshold qualifies. A successful send suppresses further alerts until an observation above the threshold, a threshold change or a resume. Each watch is independent. No backfill occurs between samples. Missing listings, missing required rates and failed reads preserve trigger state.

A conditional SQL update claims a 90-second send lease. Before sending, the worker rechecks the lease, revision, enabled state, user, bot credentials and Telegram identity. An in-flight request may finish after a change. Expired leases can be reclaimed. Failure retries use the current floor. Telegram 429 shares the bot's private worker backoff, credential failures retry in five minutes, private chat rejection in one hour and other failures in one minute. An interruption after Telegram acceptance and before local confirmation can duplicate a notification.

## Commerce users and balance adjustments

订单系统 → 订单用户 (`/admin/commerce/users`) reuses the [bot-scoped user directory](#telegram-users-and-groups). For callers with `commerce.orders` and `directory.read`, each row for a selected bot includes `telegram_bot_id` (decimal string or null), `trx_balance`, `usdt_balance` and an opaque `balance_version` (string or null). An unbound bot, inactive user, bot user, invalid identity or private chat belonging to a different Telegram bot identity has no editable version. An empty wallet reads as zero without creating an account. The original directory page no longer displays the balance columns. Its API stays compatible.

`trx_balance`、`usdt_balance` 表示账面余额。新增的 `trx_frozen`、`usdt_frozen` 汇总各币种处于 `pending` 和 `manual` 的冻结金额。`trx_available`、`usdt_available` 是对应账面余额减去冻结金额，购买时按可用余额校验。六项金额均为十进制字符串，未建钱包返回 `"0"`，机器人未绑定身份时返回 `null`。调整余额的 `expected_balance` 和 `target_balance` 均按账面余额提交。`balance_version` 也覆盖冻结金额，目标低于该币种冻结金额或版本已变化时返回 `409`。

Both operations below require a signed-in active staff superuser with both `commerce.orders` and `directory.read`, and the `commerce` module enabled. CSRF protection applies to writes. Responses are never cached. Neither an anonymous local development session nor a commerce reviewer can adjust or inspect balances.

- `GET /api/commerce/balance-adjustments/?bot={id}&user={id}&telegram_bot_id={id}` lists that user's adjustment orders under the bot's current Telegram identity, newest first. All three filters are mandatory. A nonmatching identity or unrelated user returns `404`. Standard `page` and `page_size` pagination defaults to 20 entries with a maximum of 100.
- `POST /api/commerce/balance-adjustments/` accepts exactly `bot` and `user` (positive local integer IDs), `telegram_bot_id` and `telegram_user_id` (positive decimal strings), `currency` (`TRX` or `USDT`), `expected_balance`, `target_balance`, `balance_version` from the row, a new UUID string `request_id`, and a single-line `reason` of 1–200 characters after trimming. Both amounts must be decimal strings in whole units, from zero to 9223372036854.775807 with at most six fractional digits. The target specifies the final balance and must differ from the original. Invalid requests return `400`. The bot, user and their relationship must match. A missing target returns `404`, and a changed identity, ineligible recipient, stale balance or stale version returns `409`.

The POST response and each history item contain `public_id` (UUID), `bot`, `user`, `telegram_bot_id`, `telegram_user_id`, `currency`, `balance_before`, `balance_after`, `amount` (signed difference), `operator` (username snapshot), `reason` and `created_at`. Amounts are decimal strings. The first commit returns `201`. On an unknown outcome, retry the identical request with the same operator and UUID. A matching replay returns `200` with the original order, even after further balance changes. Reusing the UUID with different parameters or a different operator returns `409`. Reload the user and inspect history before submitting a new adjustment. The version covers both balances and the latest wallet entry, so an intervening debit and credit cannot be overwritten even if they restore the old amount.

The service rechecks the operator and locks the current bot, recipient, relationship and wallet in one database transaction. Each successful change commits a distinct adjustment order and a single signed `adjust` ledger entry with the selected balance. No shop purchase, recharge, inventory update, chain action or outbound message is generated. Private balance statements display the signed amount and public adjustment number, omitting the operator and reason. The durable order keeps its audit information even if the operator is later removed or optional HTTP operation logs are disabled or pruned. The HTTP log uses resource `shop-balances` and action `create`.

Every replay requires current authorization. If the operator is disabled or loses staff superuser access after a successful adjustment, the old request returns `401` or `403` without disclosing the original order. A currently authorized administrator can look up the order in that user's history. Do not submit another adjustment to verify an uncertain result. When two accounts compete for the same UUID, the losing insert rolls back to the inner savepoint before the conflict lookup. The outer transaction then rolls back its ledger entry and any new account.

Migration `0059_shop_balance_adjustments` requires a maintenance window and preserves existing credit and purchase entries. Its reverse refuses to drop the new schema when any adjustment order or adjustment entry exists. Preserve the audit trail and deploy a forward fix in that case.

## 订阅服务目录

同一机器人可以维护多项独立服务，每项服务可绑定多个[商品套餐](#commerce-products)。服务目录、订阅查询、资金待办和管理群接口均要求 `subscriptions` 及其依赖 `commerce` 生效。模块关闭时返回 `403 module_disabled`。这些接口禁用缓存，写入使用 JSON 和会话 CSRF 令牌。

在「订单系统 → 商品管理 → 订阅服务」维护服务目录。接口要求具名、已启用的员工超级管理员登录并具备 `commerce.products.manage`。本机免登录身份不能操作服务目录。

| 请求 | 约定 |
| --- | --- |
| `GET /api/commerce/services/` | 按本地服务 ID 倒序，返回 `{count, next, previous, results}`。`page_size` 默认 50，最大 100。支持 `page`、`bot`、`kind`、`enabled` 和 `search`，搜索服务编号、名称或说明。 |
| `GET /api/commerce/services/{id}/` | 返回单个服务，沿用列表筛选。 |
| `POST /api/commerce/services/` | 提交本地正整数 `bot`、当前 Telegram 身份的正十进制字符串 `telegram_bot_id`、服务编号 `key`（1 至 64 个英文字母、数字、下划线或连字符）、`kind`、`name`（1 至 128 字符）、布尔值 `enabled`。可选 `description` 最多 500 字符，默认空串。 |
| `PATCH /api/commerce/services/{id}/` | 提交原 `bot`、当前 `revision` 及 `name`、`description`、`enabled` 中至少一项。成功返回 `200` 并更新版本。编号、类型和绑定身份不可修改。 |

列表项、详情和写入结果均包含创建字段及 `id`、`bot_name`、`external_ready`、`revision`（UUID）和 `created_at`。同一机器人及 Telegram 身份下 `key` 唯一。首次创建返回 `201`，与当前内容完全相同的重试返回 `200`。同编号不同内容、身份或版本已变化、并发写入冲突返回 `409`，需刷新核对。字段错误返回 `400`，目标不存在或不属于指定机器人返回 `404`。

`kind=reminder` 对应[私人定时提醒](#私人定时提醒)。`kind=external` 遵循[标准外部服务协议](subscription-provider-api.md)。首版未接入实际供应商，外部服务和套餐仅能保存为 `enabled=false` 的草稿。接口不接受接入地址、密钥或 `external_ready` 写入。停用服务或下架商品停止新购和续费，已交付的期限继续有效。

## Commerce products

商品管理 (`/admin/commerce/products`) requires `commerce.products.manage` for both reads and writes. 商品订阅 (`/admin/commerce/subscriptions`) requires `commerce.subscriptions.read`. Active staff superusers and eligible direct loopback development requests have both capabilities. Commerce reviewers have neither. Existing permissions for order handling, delivery, recharge review, addresses and balances remain unchanged.

Both collections return `{count, next, previous, results}`, accept `page` and `page_size` (default 50, maximum 100) and disable caching. Optional filters include `bot` (positive local bot ID, omitted for all bots) and `search` (up to 128 characters). Invalid or repeated filter values return `400`.

- `GET /api/commerce/products/` orders products by ascending `row` and `position` before pagination. Equal coordinates across bots use descending product ID. The private shop shows up to six nonempty rows per page. Products in the same row share an inline keyboard row, ordered left to right. Filter by `enabled` (`true` or `false`) or `kind` (`ordinary` or `subscription`). Search matches a substring of the name or description.
- `GET /api/commerce/products/next-slot/?bot={id}` returns a suggested `{bot, row, position}` for the selected bot. New products default to the next row in column 1. If the maximum row is already in use, the first available slot is suggested. The suggestion does not reserve the slot.
- `GET /api/commerce/products/{id}/` returns a product under the same filters. A missing or excluded record returns `404`.
- `POST /api/commerce/products/` creates a product. Include a new client-generated UUID string in `request_id` for each intended creation.
- `PATCH /api/commerce/products/{id}/` requires the original `bot`, the opaque `version` string from the selected product and at least one changed field. Omitted values are preserved. Set `enabled` to `false` to delist. Product replacement and deletion (`PUT`, `DELETE`) return `405`.

Use JSON and the session CSRF token for writes. Only the fields below and the operation-specific `request_id` or `version` are accepted. List items, details and successful writes return the applicable fields below plus the local integer `id`, `bot_name` and `version`. Creation request IDs and digests are private.

| Field | Type and meaning | On creation |
| --- | --- | --- |
| `bot` | Positive JSON integer, fixed for the lifetime of the product | Required |
| `name` | Nonblank string of up to 128 characters | Required |
| `description` | String of up to 500 characters | Defaults to `""` |
| `currency` | `TRX` or `USDT` | Required |
| `price` | Decimal string in whole currency units, 1–13 integer digits and up to six fractional digits, from `"0.000001"` through `"9223372036854.775807"` | Required |
| `row` | JSON integer 1–2147483647. Smaller rows appear first. | Send both coordinates or omit both for automatic placement |
| `position` | JSON integer 1–8. Each bot reserves a row and column pair even for delisted products. | Same as row |
| `sort_order` | Deprecated 2.1.0 input, retained for replay. Do not send together with coordinates. | Defaults to `100` |
| `stock` | JSON integer 0–2147483647 or `null`. Zero is sold out and null is unlimited. | Defaults to `null` |
| `subscription_days` | JSON integer. Zero selects an ordinary product. Values 1–3650 set the days per subscription unit. Editing may change the term within the same type. | Defaults to `0` |
| `service` | 本地服务 ID，正整数或 `null`。绑定服务须属于该机器人及当前 Telegram 身份，`subscription_days` 须为 1–3650。 | 默认 `null`，创建后不能绑定、换绑或解绑 |
| `reminder_limit` | JSON 整数，私人提醒套餐为 1–10000，其他商品为 0。 | 默认 `0`，私人提醒套餐必填 |
| `cdk_enabled` | JSON boolean allowing product-specific one-time CDK redemption. This does not enable recharge codes. | Defaults to `false` |
| `enabled` | JSON boolean controlling availability in the shop | Defaults to `true` |

For example, to create a 30-day plan priced at 1.5 USDT, send the following body with a fresh request ID.

```json
{"request_id":"47b27201-876e-4f22-a3f2-ea1ad9b9f900","bot":1,"name":"月卡","currency":"USDT","price":"1.5","subscription_days":30,"row":1,"position":2}
```

Product list, detail and write responses include a read-only `telegram_bot_id` (decimal string or null). Omitting `cdk_enabled` or passing false retains the pre-upgrade creation digest. Enabling it changes the digest. Editors opened before the upgrade need to reload the current version.

Creation returns `201`. After an uncertain result, repeat the original request including its UUID. The server compares the normalized initial content, including defaults and the owning bot. An identical retry returns `200` with the **current** product, preserving later edits and sales. Reuse of the UUID with a different bot or content returns `409`.

An edit returns `200`. The transaction rechecks staff privileges for authenticated writes, locks the bot and product, and compares the product snapshot including stock and both layout coordinates. A PATCH may change either coordinate and preserves the omitted one. A conflict with another product returns `400` on `position`, with no changes applied. A legacy non-default creation priority or changed legacy priority maps to column 1 of row `min(sort_order + 1, 2147483647)`, subject to the same occupancy check. On creation an explicit 100 and an omitted value are equivalent for replay, including requests from before migration 0047. A sale that reduces stock invalidates an open editor. A stale version or SQLite write contention returns `409`. After a conflict or uncertain edit, reload the detail before deciding whether to resubmit. A missing bot or product, or a mismatched owner, returns `404`. Invalid fields, types, ranges and attempts to switch product type return `400`.

### 服务套餐和批量上架

商品列表可按正整数 `service` 筛选。所有商品都返回 `service`、`service_name`、`service_kind`、`service_enabled`、`service_telegram_bot_id`（十进制字符串或 `null`）、`reminder_limit` 和 `reserved_stock`。未绑定服务的普通商品使用 `null` 和 `0` 作为这些扩展字段的默认值。管理服务套餐另需登录具名员工超级管理员且 `subscriptions` 生效，本机免登录仍可维护未绑定服务的商品。Django Admin 不提供服务套餐编辑。

有限库存的可售数量为 `stock - reserved_stock`。未决外部订阅预留库存，解冻时释放，结算时才扣库存。无限库存也统计预留，改成有限库存时不能低于预留数量。版本覆盖套餐配置、机器人身份、服务版本和预留数量。冲突后先重读当前商品。外部服务禁止开启商品码。

启用服务、单独上架或批量上架服务套餐时，事务内复核所属机器人的启用状态和 Telegram 身份。机器人已停用或身份变化时返回 `409`。同一身份下的机器人停用后仍可保存下架草稿或下架在售套餐。

以下示例向 `POST /api/commerce/products/` 提交一张下架的提醒日卡。示例中的编号、金额和额度仅用于演示。实际创建时选取所属机器人和提醒服务，生成新的请求 UUID。

```json
{
  "request_id": "88888888-1111-4222-8333-000000000001",
  "bot": 1,
  "service": 2,
  "name": "提醒日卡示例",
  "currency": "TRX",
  "price": "1",
  "stock": 50,
  "subscription_days": 1,
  "reminder_limit": 3,
  "enabled": false
}
```

`POST /api/commerce/products/batch-publish/` 由具名员工超级管理员在 `products` 和 `subscriptions` 均生效时调用。提交新 UUID `request_id` 和数组 `items`。每项仅含商品 `id`、所属 `bot` 和读取时的 `version`。可跨机器人选择 1–100 个不同的服务套餐。

服务端按主键顺序锁定目标，逐项核对版本、所属机器人及身份。所有套餐都必须处于下架状态，机器人已启用，服务可售且有可售库存。任一项不符合则整批回滚。成功返回 `200`，`published` 为升序商品 ID 数组，`replayed` 为 `false`。同号、同内容（含版本，顺序可变）重放返回原 ID 列表和 `replayed=true`，不会重新上架后来下架的商品。同号不同内容或版本冲突返回 `409`。

## Commerce CDK codes

All operations use the normal console session and CSRF rules. The `commerce` module controls the code directory, revocation and redemption. Listing and detail require `commerce.orders.read`. Eligible local development requests can read codes and generate product codes. Recharge issuance, channel settings and revocation require `commerce.orders` and an authenticated active staff superuser.

- `POST /api/commerce/cdks/generate-product/` requires `commerce.products.manage`. Send integer `bot` and `product`, `count` and `request_id`. The selected product must belong to the bot and allow CDK redemption. Issuance and redemption require `products` and, for a subscription, `subscriptions`. 普通商品、原有订阅商品和内置提醒套餐可使用商品码，外部服务不支持商品码。
- `POST /api/commerce/cdks/generate-recharge/` accepts `bot`, `currency`, `amount`, `count` and `request_id`. Use TRX or USDT and a positive decimal string with up to six fractional digits. Issuance and redemption require the effective `recharge` module and the bot's recharge-code channel. Neither code type requires TRON or triggers a blockchain operation.
- Both generation requests take an integer count of 1–500, a new UUID string `request_id` and optionally `expires_at` (a future ISO timestamp with an offset or Z, null or omitted for no expiry). A `201` response contains `batch`, `kind`, `count`, `expires_at` and `codes`. This is the only response that includes plaintext codes. The last six characters are unique within a batch. If eight extra draws cannot resolve collisions the transaction rolls back, the API returns `503` and the original UUID may be retried. Repeated request IDs return `409`, even after expiration. On a lost response, look up the masked batch by `bot` and `request_id`. Revoke inaccessible unused codes before issuing replacements.
- `GET /api/commerce/cdks/` accepts optional `bot`, `product` (local IDs), `request_id` (UUID), `kind` (`product`, `recharge`) and `status` (`active`, `expired`, `revoked`, `redeemed`). Both the paginated list and `GET /api/commerce/cdks/{uuid}/` return the code ID, batch, target, `telegram_bot_id` as a decimal string, last six characters, timestamps and status. They omit plaintext, digests and request IDs. A single request uses one timestamp for expiration filters, counts and row statuses. A new request reevaluates expiration.
- `POST /api/commerce/cdks/{uuid}/revoke/` takes only the integer local `bot` ID. A missing or mismatched code returns `404`. A redeemed code returns `409`. Success returns the masked row. Listing and revocation remain available when a child module is disabled.
- `GET /api/commerce/cdk-bots/{bot_id}/settings/` returns `bot`, `telegram_bot_id` (decimal string or null) and `recharge_enabled`. Clients must reload their selection on an identity mismatch. PUT takes the boolean `recharge_enabled` and returns the saved values. Settings require the effective `recharge` module.
- Both generation endpoints and the settings PUT accept an optional `telegram_bot_id` as a positive decimal string. Vben sends it. The transaction locks the bot and rejects a changed identity with `409`. A bot without a Telegram identity cannot issue codes or enable the channel. Rebinding starts with recharge codes disabled for the new identity and prevents it from using previous codes.

Vben records the pending UUID in the current tab's `sessionStorage` before issuing a batch. The key scopes it to the operator or local access context, local bot, Telegram identity and product or recharge channel. No plaintext codes or request bodies are stored. If the UUID cannot be written and verified, issuance stops. An uncertain result, conflict or navigation leaves the marker in place. Reopening the same target permits masked lookup, never automatic reissuance. A reload loses the original payload. After reviewing the lookup result the operator can explicitly acknowledge it. Clearing browser data or closing the tab may remove the marker.

Users redeem with `/cdk CODE` in the selected bot's private chat. Group messages do not consume a code. Product codes create a quantity-one shop order using the current product snapshot and reduce finite stock. They do not debit a wallet or create a balance ledger entry. Subscription products activate or extend the same subscription used by normal checkout. Recharge codes credit only their recorded currency and exact amount through the existing balance service. The unique CDK ledger reference and one-to-one redemption row make repeat delivery idempotent. Reusing a code already redeemed by the same Telegram user reports that no second order or credit was created. The transaction checks the issuing bot and its Telegram identity under a write lock. A committed identity change prevents redemption, and an in-progress redemption holds the lock until its transaction ends. Expiry, revocation, disabled product/channel, unavailable stock or a balance-limit error leaves the code unused and commits no order, ledger or redemption.

Only a direct private command redeems a code. Recognizable codes pasted separately, forwarded or included in media captions bypass support relay and draft processing. Retrying the same Telegram update resumes its pending reply. A delivery timeout can duplicate that reply. While the bot and parent commerce module remain enabled, a fresh message from the same owner with a used code reports the previous order or current balance even after expiration, delisting or shutdown of a child module or channel. Another user cannot retrieve the result. Disabling a bot stops polling and blocks new redemptions. An already in-flight replay can still reconcile a prior redemption for the same bot identity and owner. Rebinding to another Telegram identity always rejects the old code.

The database stores only a SHA-256 digest and the display suffix. Generated plaintext must be handled by the operator at creation time. Migration `0058_shop_cdks` adds false-by-default product and channel switches, defaults old orders to `payment_channel="balance"`, and creates batch, code and redemption tables while preserving existing orders, products, balances and ledger entries. This migration requires maintenance. Its reverse refuses to discard issued batches, enabled channels, CDK-enabled products or non-balance orders. Preserve the audit history and fix forward after use.

## Commerce subscriptions

`GET /api/commerce/subscriptions/` 仅供查询，沿用[商品与订阅列表的分页和权限](#commerce-products)。未绑定服务的订阅按账户和商品各一条，服务套餐按账户和服务各一条。同一服务切换套餐沿用原订阅。按 `expires_at`、`id` 降序排列，包含已到期及已下架套餐。可按 `bot`、`service`（本地正整数 ID）和 `status` 筛选。查询时 `expires_at` 严格晚于当前时刻为 `active`，否则为 `expired`。`search` 匹配当前商品名、服务名、最近订单的商品名、完整 Telegram 用户 ID 或最近订单的完整 UUID（可省略连字符）。

| Response fields | Meaning |
| --- | --- |
| `id`, `bot`, `bot_name`, `product` | Local subscription, bot and product IDs are integers. The bot name is its local label. |
| `telegram_bot_id`, `telegram_user_id` | Decimal strings identifying the account's bot identity and user |
| `starts_at`, `expires_at`, `status` | ISO 8601 start and exclusive end of the latest continuous period, and its computed status |
| `latest_order`, `product_name`, `latest_quantity`, `subscription_days` | Public order UUID string, name, integer quantity and integer days per unit from the latest purchase. Later catalog edits preserve these values. |

服务套餐前后两期首尾相接时，`starts_at` 保留连续生效的起点。新一期实际生效时间晚于原到期时间时，从重购生效时刻重新计起。未绑定服务的旧商品沿用原规则，恰好到期时重购也重置起点。每笔订单仍保留自己的起止时间。

服务订阅额外返回 `service`、`service_name`、`service_kind` 和最近一笔已交付订单的 `reminder_limit`。顶层 `product` 和最近订单字段可能指向尚未开始的套餐。前端按以下两组订单快照展示实际生效和下一期的权益。

| 时段 | 套餐名和额度 | 起止时间 |
| --- | --- | --- |
| 当前生效 | `current_product_name`、`current_reminder_limit` | `current_starts_at`、`current_expires_at` |
| 下一期 | `next_product_name`、`next_reminder_limit` | `next_starts_at`、`next_expires_at` |

对应时段不存在时，名称和时间为 `null`，额度为 `0`。未绑定服务的旧订阅省略这些扩展字段。[私聊购买](#private-telegram-shop)或[兑换适用的商品码](#commerce-cdk-codes)可开通或续期，外部订阅须先确认开通。无自动续费或直接修改订阅的后台接口。每笔新增的时段见[商城订单](#commerce-orders)。

## 订阅资金待办

外部订阅以原商城订单 UUID 作为 `operation_id`。首次下单在同一事务创建订单、冻结余额、预留库存并登记外部开通任务。同一账户的同一服务尚有冻结待核实时，不能再下第二笔。自动核实期限从首次冻结起算两小时，查询和重启不延长。到达截止时间仍未确认时转人工，继续冻结，不能自动退款或解冻。

| 冻结状态 `hold_status` | 订单 `status` | 资金与权益 |
| --- | --- | --- |
| `pending` | `pending` | 等待外部确认。占用可用余额和可售库存，尚未扣账。 |
| `manual` | `pending` | 后台待办和[管理群通知](#订阅管理群)。仅获授权员工可决定资金去向。 |
| `settled` | `delivered` | 确认开通后扣款、写入唯一消费流水、扣减有限库存、交付订阅并登记到期停服任务。 |
| `released` | `failed` | 确认未开通后解除冻结和库存预留，不产生扣款或退款流水。 |

后台「订阅异常待办」位于 `/admin/commerce/subscription-cases`。以下请求要求全局权限 `commerce.subscriptions.resolve`，只返回曾转人工的订单。无须另授普通订单和钱包权限，响应不含买家身份或钱包余额。

- `GET /api/commerce/subscription-cases/` 按 `manual_at`、主键升序返回 `{count, next, previous, results}`。支持 `page`、`page_size`（默认 20，最大 100）、`bot`、`status` 和 `search`。默认 `status=manual`，也可选 `settled`、`released`、`all`。搜索匹配商品名或完整操作 UUID（可省略连字符）。
- 列表项包含 `operation_id`、`bot`、`bot_name`、`product_name`、`service_name`、`currency`、`amount`（十进制字符串）、`quantity`、`status`（冻结状态）、`version`、`created_at`（首次冻结）、`deadline`、`manual_at`、`resolved_at`、`effective_at` 和 `late_result`（空串、`success` 或 `failure`）。
- `GET /api/commerce/subscription-cases/{operation_id}/` 另含 `order_created_at`、`operator_id`、`reason`、`evidence` 和按版本升序的 `events`。事件含 `kind`、`version`、`created_at`、`effective_at`、`operator_id`、`reason` 和 `evidence`。`kind` 可取 `reserve`、`manual`、`settle`、`release`、`late_success` 或 `late_failure`。
- `POST /api/commerce/subscription-cases/{operation_id}/resolve/` 仅接受下表中的 JSON 字段，禁止查询参数。操作号指定原订单，不能另外指定扣款金额、账户或商品。

| 字段 | 提交规则 |
| --- | --- |
| `version` | 当前待办版本，JSON 整数 1–2147483647。 |
| `decision` | 已开通提交 `settle`，确认未开通提交 `release`。 |
| `confirmed` | 核对订单、金额和决定后提交布尔值 `true`。 |
| `reason`、`evidence` | 必填处理原因和脱敏依据，分别为 1 至 500 个可打印字符的单行文本。 |
| `effective_at` | 结算必填实际开通时间。使用带时区的 ISO 8601 字符串，秒的小数最多 6 位，不得早于下单或首次冻结，也不得晚于当前时刻。解冻时必须省略。 |

事务内复核员工授权、订单、冻结和库存。成功返回 `200` 和最新详情。字段或时间错误返回 `400`，订单不存在或未转人工返回 `404`。版本过期、相反决定、账目不一致或写入竞争返回 `409`。结果不明时先重读详情。使用原版本、相同决定及相同开通时刻重放不会再次扣款、交付或覆盖首次处理依据。

转人工后到达的外部回执按结果及实际生效时间去重，追加 `late_success` 或 `late_failure` 事件并更新版本。即使与裁决冲突，也不自动更改账目、权益或原裁决。核对时应查看完整事件列表。普通订单的[处理进度](#manual-order-handling)不会触发资金处理。

## 订阅管理群

管理群配置和试发要求具名、已启用的员工超级管理员登录并具备 `commerce.orders`。后台页面 `/admin/commerce/subscription-notifications` 同时检查 `commerce.orders` 和 `commerce.subscriptions.resolve`。每台业务机器人使用自己的 Telegram 身份，向同一个内部管理群发送自己负责的待办通知。

- `GET /api/commerce/subscription-group/` 返回 `version`（64 位小写十六进制字符串）、`chat_id`（负十进制字符串，未绑定为 `null`）、`title`、候选群 `groups` 和机器人 `bots`。每个候选群含 `chat_id`、`title`。机器人含 `id`、`name`、`telegram_bot_id`（十进制字符串或 `null`）、`ready`、`reason`、`last_test` 和 `last_notice`。后两项分别为当前绑定下最近一次试发和业务投递，无记录为 `null`。
- `PATCH /api/commerce/subscription-group/` 仅提交 `version`、`chat_id`。群必须为有效普通群或超级群，且至少与一台已同步身份的机器人有关联。传 `null` 解绑。成功返回更新后的完整配置。新加入或变更身份的机器人须重新确认绑定。失效绑定下的排队任务取消，已发出的请求可能完成。旧待办仍可在后台查询，不会转投新群。
- `POST /api/commerce/subscription-group/test/` 仅提交 `version`、本地正整数 `bot`、正十进制字符串 `telegram_bot_id` 和 UUID `request_id`。试发使用固定内容，有效期 10 分钟。首次排队返回 `202` 和投递记录，同号同绑定重放返回 `200` 和原记录。字段错误返回 `400`。版本或绑定变化、同号不同目标、同一绑定已有其他未完成试发或当前无法发送时返回 `409`，先刷新配置核对。

投递记录含 `request_id`、`kind`（`test`、`initial`、`hour`、`summary`）、`status`、`detail`、`created_at`、`finished_at` 和 `attempts`。`ready` 只表示当前配置满足发送条件。`pending`、`sending` 表示排队和发送中，`sent` 表示 Telegram 已受理，实际收件需在群内核对。明确失败或取消分别记为 `failed`、`cancelled`。结果不明记为 `unknown`，不自动重发。可确认的临时失败最多按 30、120、300 秒退避重试三次，同时遵守限流和各阶段截止时间。

领取前和实际发送前均复核机器人共享限流及管理群限流。若仅因限流无法发出，保留原通知，等两处限流都解除后再按阶段时限和待办状态决定是否发送。这次等待不消耗失败重试次数。

转人工时逐单首次通知，仍未处理则满 1 小时再次提醒，之后每台机器人每 24 小时汇总一次。待办清零即停止，停机多日仅发送最近一期汇总。逐单消息只显示来源机器人编号和订单尾四位，汇总只列来源、待办数和最长等待时长。群消息不包含买家身份、金额或处理依据。

## Commerce filters and totals

The 订单系统 menu keeps 订单中心 (`/admin/commerce/center`), 商城订单 (`/admin/commerce/orders`) and 充值管理 (`/admin/commerce/recharges`). All three order lists default to 50 entries per page and accept `page` and `page_size` (maximum 100). Other lists keep their existing defaults.

`GET /api/commerce/order-center/` returns `count`, `next`, `previous`, `results` and `summary`. Each row has the original list fields plus `kind` (`shop` or `recharge`). Both sources share one descending creation-time order before pagination. Ties place shop orders first and use descending primary key within each source. The server includes shop rows for `commerce.orders.read` and recharge rows for `commerce.recharges`. At least one capability is required. Each of `summary.shop` and `summary.recharge` has its source's full filtered totals, or null when unauthorized. The existing endpoints handle detail and permitted actions.

The center accepts `bot`, `currency`, `created_from`, `created_to` and `search` using the source filters below. Optional `pending=true` selects shop orders in `paid` or `pending` status and effectively pending recharges. This filter and the summary counts use the transaction status regardless of manual handling progress. A row that stops matching during concurrent review or delivery may disappear before serialization. Refresh to recompute counts. For loopback development on an older service missing this endpoint, the UI merges only complete authorized lists of up to 100 rows per source. It refuses partial lists.

The order and recharge lists accept optional `currency` (`TRX` or `USDT`), `created_from` and `created_to` (inclusive calendar dates in Asia/Shanghai, `YYYY-MM-DD`). Repeating a filter, an invalid date or a reversed range returns `400`. Pagination adds `summary` for all matching pages. `summary.status_counts` includes zero counts for every recharge status and for `paid` and `delivered` shop orders. The shop counts for `pending` and `failed` appear only when nonzero. `summary.amounts` maps TRX and USDT to separate decimal strings, counting credited recharges or paid and delivered orders. Shop order amounts include both balance and CDK orders and represent product order value. They do not indicate wallet debits or chain receipts. Recharge expiry uses the same effective status as the list.

Details and order delivery responses add `ledger`, either null or an object with signed decimal `amount`, `currency` and `created_at`. A matching recharge credit is positive. An order debit is negative. Missing or inconsistent links return null. Internal ledger references are omitted.

## Manual order handling

Both order types expose `handling_status` and integer `handling_version` in lists, order center rows and details. Each order starts at `unhandled` (未处理) and version `0`, including existing orders. Operators with the appropriate capability can select `processing` (处理中), `handled` (已处理) or `unhandled` in any order, regardless of transaction status. In either detail dialog, 编辑状态 opens a local draft. Only 保存 sends a PATCH request. 取消 discards the draft. The update changes only those two fields. Delivery, review, crediting, balances, stock, ledger entries and notifications follow their existing workflows.

| Endpoint | Capability | Eligible callers |
| --- | --- | --- |
| `PATCH /api/commerce/orders/{public_id}/handling/` | `commerce.orders.handle` | Active staff superusers and eligible direct loopback development sessions |
| `PATCH /api/commerce/recharges/{order_number}/handling/` | `commerce.recharges.handle` | The same callers and active staff commerce reviewers, for automatic and historical orders |

Send the CSRF token and exactly three JSON fields, for example `{"bot":1,"handling_status":"processing","handling_version":0}`. Use the local bot ID and the handling version from the selected row. Use JSON integers for the positive bot ID and the version (0–2147483647). Success returns `200` with `public_id` or `order_number`, `bot`, `handling_status` and `handling_version`.

The transaction rechecks authenticated staff permissions and locks the order for the given bot. A changed status requires the current version and increments it once. A retry requesting the saved status with a current or older version returns the current record without another increment. Invalid input returns `400`, a missing order or mismatched bot returns `404`, and a version conflict, exhausted version counter or SQLite lock conflict returns `409`. Refresh the detail after a conflict or uncertain result before deciding whether to retry.

## Commerce orders

Shop order list and detail requests require `commerce.orders.read`. Eligible direct loopback development sessions can read both order types and their linked ledger entries, and mark handling progress. Forwarded requests, authenticated accounts and installations requiring login never inherit development access. Active staff superusers also receive `commerce.orders`. Only this capability permits confirming delivery, configuring receiving addresses and reading wallet balances with the required directory permission. The commerce reviewer role grants no shop order access. Session and CSRF rules apply.

- `GET /api/commerce/orders/` lists orders newest first with standard pagination (`page`, `page_size`). Filter by local `bot` ID and `status` (`pending`, `paid`, `delivered` or `failed`). The `search` parameter matches a complete order UUID with or without hyphens, an exact numeric Telegram user ID or a substring of the product name at purchase.
- `GET /api/commerce/orders/{public_id}/` returns a single order. List items and detail responses contain `handling_status`, `handling_version`, `public_id`, `bot`, `bot_name`, `telegram_bot_id`, `telegram_user_id`, `product_name`, `quantity`, `currency`, `unit_price`, `total`, `payment_channel` (`balance` or `cdk`), `status`, `created_at` and nullable `delivered_at`. Both Telegram IDs are always decimal strings on these endpoints. Prices are decimal strings in whole currency units with up to six fractional digits. The local bot ID and quantity are integers. Only `paid` or `delivered` balance orders can have a debit snapshot in `ledger`. CDK, pending and failed orders return `null`.
- `POST /api/commerce/orders/{public_id}/deliver/` accepts only a JSON object with the local bot ID, e.g. `{"bot": 1}`. After actual fulfillment, an administrator confirms delivery. The transaction checks the administrator again and updates only a matching `paid` order. A `pending` or `failed` order returns `409`. The response contains the full order. A retry returns the original delivery timestamp without further changes to stock, balance or ledger. Invalid input returns `400`. A missing order or mismatched bot returns `404`. After an unknown outcome, refresh the detail before repeating the action.

订阅订单在列表、订单中心、详情和交付响应中增加每份天数 `subscription_days` 及本单新增时段的 `subscription_starts_at`、`subscription_expires_at`（ISO 8601 时间，未交付时为 `null`）。普通商品省略这三项。原有订阅和内置提醒套餐在购买或兑换时自动交付，`delivered_at=created_at`。外部服务确认开通后以实际开通时间记录 `delivered_at`。续费时，本单时段可能晚于交付时间开始。变更处理进度或重复确认交付不会改动时段。

服务套餐订单另含 `service`、`reminder_limit`、`hold_status`、`hold_amount`。没有冻结记录时后两项为 `null`。有冻结记录时，`hold_amount` 始终是原冻结金额的十进制字符串，只有 `pending`、`manual` 仍占用余额。资金处理规则见[订阅资金待办](#订阅资金待办)。

## Commerce recharges

The 充值管理 page at `/admin/commerce/recharges` uses `commerce.recharges` for read access. Active, signed-in staff with the commerce reviewer role or superuser status can query all bots. The `bot` filter narrows results within the instance. The page uses the existing console session without an additional login. In local development, direct loopback requests eligible for local console access receive `commerce.recharges` and `commerce.recharges.handle`. This does not grant `commerce.review` or `commerce.orders`. Forwarded requests, account sessions and installations requiring authentication never inherit local permissions. Normal session and CSRF rules apply.

With no `bot` query parameter the page lists recharges for all bots and shows the owning bot on each row. Invalid, repeated or unresolved IDs never silently widen the query. Detail and review requests use the selected row's bot ID. Receiving address settings require selection of one bot.

- `GET /api/commerce/recharge-bots/` lists `id` (local integer), `name` and `telegram_bot_id` (nullable decimal string) with standard pagination. Filter by exact local `id` or use `search` for a name substring or exact local or Telegram bot ID. This endpoint requires no additional `bots.read` grant.
- `GET /api/commerce/recharges/` lists orders newest first with `page` and `page_size`. Optional filters are local `bot` ID, `currency` (`TRX` or `USDT`), `status` (`pending`, `expired`, `credited`, `rejected`) and `search` (complete order number, TXID, receiving address or Telegram user ID). Filter by `mode` (`automatic`, `legacy`) or `notification_status` (`none`, `pending`, `retrying`, `sending`, `sent`). Pending delivery with at least one attempt matches `retrying`, while `pending` selects unattempted delivery. Invalid filter values return `400`.
- `GET /api/commerce/recharges/{order_number}/` returns one order with the same filters. A missing order or bot mismatch returns `404`. Both endpoints are read-only, including for historical claims. They provide no approval, balance adjustment or notification resend actions.

List items and details contain `handling_status`, `handling_version`, `order_number`, `bot` (local integer), `bot_name`, `telegram_bot_id`, `telegram_user_id`, `is_automatic`, `requested_amount`, `expected_amount`, `amount`, `currency`, `status`, `display_status`, `receiving_address`, `tx_id`, `event_index`, `block_number`, `block_timestamp`, `created_at`, `expires_at`, `credited_at`, `reviewed_at` and `notification`. Telegram IDs and block heights use decimal strings. Amounts use decimal strings in whole currency units with up to six fractional digits. `requested_amount` is the user input, `expected_amount` is the exact amount due and `amount` is the actual credit. Unavailable amounts, receipt fields and optional timestamps are null. Historical claims may have an empty currency. Pending automatic orders show 待到账 until expiry, then `expired` even before a worker persists the status. Pending historical claims show 待审核. Reading an order makes no changes. The detail view highlights the transaction status and exact amount due or credited, groups chain evidence and timestamps, and lets the operator copy the full order number, receiving address and available transaction hash.

`notification` is null until a notification exists. It contains `status` (`pending`, `sending`, `sent`), integer `attempts`, `next_attempt_at` (only for pending delivery), nullable `sent_at`, `last_error` (short error category) and `balance` (decimal string at the time of credit).

### Legacy recharge review

Reviewing pending historical claims from recharge details requires `commerce.review` and an active, authenticated staff reviewer or staff superuser. The application verifies the role again in the write transaction. Automatic orders cannot use this endpoint.

- `GET /api/commerce/recharges/{order_number}/review/?bot={id}` accepts an optional nonnegative `event_index` for historical receipt lookup. It returns `order_number`, `bot`, Telegram bot and user IDs as strings, `tx_id`, `receiving_address`, `snapshot`, `historical_lookup` and `receipts`. Each receipt carries `event_index`, `block_number`, `block_timestamp`, `currency`, `amount`, `from_address`, `to_address`, `contract_address` and its own `snapshot`.
- `POST /api/commerce/recharges/{order_number}/review/` requires JSON and CSRF. Send integer `bot`, `verified: true`, `decision: "confirm"`, the selected integer `event_index` and that receipt's `snapshot`. For `decision: "reject"` use the claim's top-level snapshot and omit the index. The server rechecks the stored evidence and computes amounts itself. Successful responses contain `order_number`, `bot`, `status` and `reviewed_at`. An identical retry preserves the original review and any credit. Invalid requests return `400`, unknown or mismatched orders `404`, conflicting decisions, stale evidence or ineligible orders `409`, and unavailable receipt storage `503`. Refresh the detail after an uncertain result.

### Receiving address settings

Only authenticated active staff superusers with `commerce.orders` can access receiving address settings.

- `GET /api/commerce/recharge-bots/{id}/address/` returns the local `bot` ID, current `telegram_bot_id` (nullable decimal string), `address` and `enabled`. An unconfigured identity returns an empty address and `false`.
- `PUT /api/commerce/recharge-bots/{id}/address/` requires exactly `telegram_bot_id` (decimal string), `address` (valid TRON address), `enabled` (boolean), `previous_address` (string) and `previous_enabled` (boolean). Pass the previous values from GET. The transaction rechecks staff superuser access, locks the bot and current configuration, checks identity and previous values, and records changes in the Django admin log. Existing orders retain their receiving address. An identical retry returns the current configuration without a second change record. Invalid input returns `400`, a missing bot `404`, and an identity change, stale configuration or address conflict `409`. Refresh before retrying a conflict or an uncertain result.

## Private Telegram Shop

The shop lists enabled products for the current local bot. The `shop` button's `products` action controls 商品列表, 我的订阅, purchase and renewal. When that action is enabled, the shop home shows 我的订阅 if the bot lists a plan or the requester has a subscription record. The private list shows six subscriptions per page for this account, including expired or delisted plans. Sold-out and delisted plans keep existing periods and cannot be renewed while unavailable.

买家按可售库存选择 1、2、5 或 10 份并确认十分钟内有效的报价。报价绑定入口按钮、Telegram 机器人身份、买家、商品、名称、币种、单价、份数、每份天数、服务和提醒额度。确认时复核可售条件、套餐条款、可售库存和可用余额。SQL 事务依次锁定账户、商品及适用的订阅。普通商品和内置套餐在同一事务提交订单、扣款、流水、有限库存扣减及适用的订阅权益。普通商品仍须人工交付。外部套餐走[先冻结再确认](#订阅资金待办)流程。写入失败或日期超出支持范围时回滚。TRX 和 USDT 均按六位小数的最小单位整数记账。

每笔已交付订单增加 `subscription_days × quantity` 天，每天 24 小时，增加份数不叠加同时启用的提醒额度。首次开通或旧时段已结束时从实际开通时刻起算，有效期内续订则从原到期时刻顺延。起点包含、终点不包含，到期时停止服务。多次确认同一有效报价返回原订单，后续续费不会改写原订单的时段。报价过期后通过「我的订单」核对结果，新购须重新确认。

The profile provides 我的钱包, 充值, 余额明细 and 我的订单. The wallet shows both available balances, any frozen amounts and the number of pending claims. Statements, claims and orders use six rows per page and scope each lookup to the local bot, the current Telegram bot ID and the private sender. Reading an empty wallet leaves the account uncreated. Statements show signed credits and debits, with public order numbers for purchases and matched recharges. Internal ledger references stay private. Historical claims and orders remain visible from enabled personal menus when the shop closes. Old `shop` callbacks still work.

An enabled `recharge` or `shop` entry and an enabled mainnet receiving address for the verified bot identity allow automatic recharge orders. The private recharge menu or `/shop_recharge` opens asset selection. Selecting TRX or USDT starts a ten-minute SQL draft with the currency, owner, source button and address. A positive plain decimal input with at most two fractional digits creates the order. The bot checks the source, locks the account and receiving configuration, and rejects stale addresses or a changed bot identity. Draft consumption, order creation and the pending reply commit with the update receipt. On retry the bot checks the order before repeating instructions. A menu change, administrator reply draft, `/cancel` or `/start` can end amount entry. Older drafts without a currency cannot open orders.

Each order has a unique `RC` number, requested amount and exact expected amount in integer millionths. The increment is between 1 and 9,999 millionths, preferring four decimal places and increasing precision up to six as needed. A database uniqueness constraint reserves the address, asset and expected amount permanently, including after expiry. If the range is exhausted the bot asks for a different base amount. Each wallet may have at most ten active automatic orders. The sender address is independent of the ordering user, allowing standard direct exchange withdrawals. The amount received after fees must match in a single transfer. Internal transfers, proxy or batch calls, splits and approximate amounts are unsupported.

Both the normal block scanner and the [solidified window check](#automatic-recharge-checks) discover payments. The commerce worker follows [TRON confirmation semantics](https://developers.tron.network/docs/confirmation-semantics) and uses the mainnet HTTPS provider's `/walletsolidity/gettransactioninfobyid` and `/walletsolidity/gettransactionbyid` results to verify successful execution and the exact transfer. USDT requires the standard mainnet contract and a matching [Transfer log](https://developers.tron.network/docs/event). The confirmed timestamp must be in `[created_at, expires_at)`, a 30-minute window. A delayed or reorganized transaction uses its solidified block position. A previously expired order can transition to credited for on-time payment. The address and beneficiary are fixed at creation even if a bot or address changes. Discovered payments need no user TXID, staff approval or button press. If neither scanner observes a payment because of skipped blocks, operators must reconcile it manually.

The order, balance, ledger credit keyed by normalized transaction hash and event index, and private notification are committed in one SQL transaction. The notification has one row per order with the post-credit balance. The `recharge` lane of `process_private_messages` checks the original bot, enabled status and private recipient before delivery. It leases a due row and marks it sent after Telegram accepts it. Temporary failures retry after 30, 60, 120 and 240 seconds and then hourly. Rejected destinations retry hourly, invalid credentials are rechecked and rate limits are shared with other private tasks. Disabled or changed identities pause delivery. After an ambiguous network result or lost acknowledgement Telegram may receive the same order notice again. Delivery never re-credits the balance.

Migration `0034` assigns deterministic `RCL<id>` numbers to existing requests. An existing TXID can retrieve the user's matching record. An unknown hash cannot open a claim. Only historical requests with no expected amount can still be reviewed or rejected by staff. Enabled receiving addresses and historical claims retain the existing Redis observation and SQL archive lookup behavior. An event matching an automatic order's payment window cannot be allocated to a historical claim.

### 私人定时提醒

买家在购买所用机器人的私聊中发送 `/reminders` 或从「我的订阅」进入。提醒按账户与服务独立管理，不依赖 TRON 地址监控。支持查看、新增、编辑、暂停、恢复和确认删除。到期后仍可查看和删除。后台接口不提供提醒正文。

选择频率后由本人直接回复机器人提示，在 10 分钟内确认或发送 `/cancel` 取消。时间按北京时间解析，正文为 1–1000 个字符的纯文本。一次性提醒可输入 `2030-12-31 18:30 整理月报`，每日可输入 `08:30 查看日程`，每周可输入 `周一 08:30 整理周报`。转发内容不能提交，过期草稿会清除正文。提醒和草稿正文加密存储，删除提醒时清除正文。确认时复核归属、时段与计划版本，旧确认不能跨期生效。

当前时段的 `reminder_limit` 限制同时启用的条数。下一期额度降低时可预选保留项，生效时优先保留仍启用的已选项。未选满的部分按下次触发时间、计划 ID 升序补足，超额自动暂停。交接时若上一期的触发仍有可能发送，由调度器根据实际轮询窗口确认保留项。提前打开菜单不会让已错过的一次性提醒占用下一期名额。额度回升后须由买家手动恢复。

同一计划和计划触发时刻只记录一次。连续轮询跨过无空档的续订点时，首次正常调度仍可投递，发送前先复核新额度。网络中断或重启错过的触发记为 `missed`，到期拦截记为 `expired`，均不补发。发送结果未知记为 `unknown`，不重发。周期提醒仍按原定星期和时分计算下一次。Telegram 受理时间与买家实际收件时间应分别核对。

多进程同时处理降额交接时，尚未确定能否保留的提醒暂缓发送。只有传输器确认没有发起请求且计划版本未变，才允许在原两秒轮询窗口内重新判定。投递记录分开保存领取时间和请求发起时间。若进程在写回结果前退出，请求发起时间可以为空，不能据此重发。

停机恢复时，周期历史按数据库游标分块推进，并受单轮轮询预算限制。历史积压期间新到期的计划会先按当前轮询窗口扫描，剩余历史在后续轮询继续推进。已错过的触发仍记为 `missed`，不补发。

## Personal Bark notifications

If the Bark module is disabled or its runtime status cannot be read, the device editor discards the device key draft and revokes local edit access. After recovery, it waits for any in-flight read or save to complete and reloads the device permissions. It never resubmits the previous save automatically.

`GET /api/users/{id}/bark-device/?bot={bot}` requires `settings.manage`, the enabled Bark module, an enabled bot with verified identity, and a current private-chat association. The response has local `bot` and `user`, `bound`, `enabled`, `private_enabled`, `can_edit`, opaque `revision` and `masked_key`. The server returns eight mask characters and the last four key characters, or null when unavailable. Only the selected owner and bot identity are considered. Device and notification preference requests are independent.

`PATCH` uses the same URL with precisely `revision` and write-only `device_key` (raw key or official link). It requires an authenticated active staff superuser, CSRF and an active Bark module. An invalid key returns 400 without echoing it. Missing private relationships return 404, conflicting revisions return 409, and a disabled module returns 403. The same key at the current revision preserves authorization. A changed key invalidates the previous version, cancels queued personal tasks, clears previews, resets private consent and leaves the new device paused. The owner reviews the masked key and confirms resume in `/bark`. This does not enable personal listening. Requests already in flight may finish.

The optional `tron_monitor.bark` preset opens the private device menu. Its default position is row 4, column 1. If existing overrides occupy this slot, the server picks the next free row in column 1. The private `/bark` command remains available independently of the menu. Only the dedicated device update accepts a write-only key. No HTTP response returns the full key. Cloning a bot does not copy bindings.

- `/bark` displays status. For an unbound user, opening the menu replaces the signed `设置设备密钥` button and leaves ordinary messages alone. Clicking the latest valid button activates a ten-minute draft. Repeated clicks during that window keep its original deadline. A direct private text from the owner consumes the input. Success clears the draft. Invalid input requires another click. Disabling the Bark module prevents a pending input from binding a device.
- While the draft is active, forwarded keys and keys in media captions prompt the owner to send text directly. They cannot bind a device or enter the support queue. When clearing an expired, previously activated draft, the bot intercepts a valid key or official link and asks the owner to reopen the menu. Other messages continue through normal routing. Neither case consumes an administrator's support reply draft. The reply and draft change share the update receipt transaction.
- Outside the active window, use `/bark <device_key>` or `/bark https://api.day.app/<device_key>` in one private message. The command and recognized official links are excluded from support forwarding and drafts. Keys are encrypted using `CONFIG_ENCRYPTION_KEY`. Never print them or include them in replies, URLs to the provider or Redis.
- The owner tuple is the local bot, public Telegram bot ID and Telegram user. Private buttons for testing, pausing, resuming, private chat opt-in, opt-out and confirmed removal are signed for that owner and binding version. Telegram update receipts prevent replayed writes. A new device, pause or resume invalidates earlier tasks. Unbinding removes the binding and its personal SQL notices. Already started requests may finish.
- The `bark` module enables binding and the independent worker. Tests are queued with a 30-second cooldown. `deliver_bark_notifications --once` only drains one bounded batch of each configured queue. The continuous worker owns a local database-specific process lock on Unix. It sends single-device HTTPS JSON requests to the official Bark `/push` endpoint with a 5-second socket timeout. Both HTTP and response code must be 200. Redirects and permanent rejections are terminal. Transient failures retry after 30, 120 and 300 seconds. Attempts and 60-second leases are reserved before sending. If the worker observes a disabled Bark permission after claiming a task and before sending it, or the personal account listener is paused at that point for a private alert, the worker rechecks the device version, notice lifetime and any applicable account and content consent before releasing the lease. It restores the reserved attempt. Eligible tasks remain pending with their encrypted preview and count as `skipped`. Ineligible tasks count as `cancelled` and lose both the retry schedule and the preview. Only the lease owner can finalize. A timeout or crash after remote acceptance may duplicate a push.
- Incoming Telegram alerts additionally require the `accounts` module, explicit opt-in, a logged-in backend account with the same Telegram user ID and a verified matching connected identity. Only one Bark binding may receive logged-in account alerts per user. The user's `/notifications` category settings also apply. Muting private alerts stops the listener for that user and restoring them excludes previously queued messages. Eligibility is refreshed every 5 seconds and checked again on enqueue and send. The listener ignores historical, outgoing, group, channel, bot, unverified and system messages. No read receipts or message history queries are issued. Matching uses event metadata, with a sender profile lookup if necessary. Existing bindings default to a fixed phrase and local time only.
- The owner opens `/bark` → 推送内容. The `private` mode omits sender and body. The `summary` mode adds a display name and message type without reading the body. The `full` mode also includes up to 1,000 characters of text or caption. No attachments are fetched or sent. Protected, disappearing, forwarded and spoiler content falls back to a time-only notice. Recognized sensitive text such as verification codes is suppressed in full mode. This is a best-effort filter.
- More detailed content requires an explicit owner confirmation bound to the displayed choice, device version and listener state. Changing content does not enable listening. Disabling the listener or replacing or pausing the device invalidates earlier detailed consent. The existing notification preference stores the effective mode, pending request and activation metadata in SQL. Newly eligible messages may carry a short-lived encrypted `private_preview` bound to the device, message and consent revision. Each attempt checks the current authorization. Terminal updates, scope changes and revocations clear obsolete previews. The periodic worker clears expired previews after the 15-minute lifetime. The network supervisor continues periodic cleanup when the delivery worker is stopped. Managed deployment snapshots strip temporary previews and retire the corresponding retries on the copy before publishing it. An already started external request may still complete.
- Private alerts and tests use `BarkPersonalNotice` in SQL. Incoming alerts deduplicate on binding and message ID. The worker ignores private events older than 5 minutes, skips personal notices older than 15 minutes and prunes records after one day. A failed live connection retries with 5–300 second backoff and respects longer Telegram flood waits. Events missed offline or during a failed database write are not replayed. Private alerts and tests work independently of Redis.

## Private notices

The private-only `notifications` module accepts both button placements. It opens the same controls as `/notifications`. Preferences are scoped by local bot, Telegram bot identity and account owner. Each switch stores an explicit state under a signed, versioned callback. Replayed updates reuse the existing receipt. Stale buttons cannot toggle newer settings. Absent rules preserve existing subscriptions. Re-enabling starts at the time of that change. TRON delivery filters each transaction part and embedded resource usage before sending, retaining the existing Redis queue, leases, daily totals and deduplication. The private switch controls external incoming-message alerts, independent of manual tests, ordinary replies and recharge receipts.

`GET /api/private-notices/overview/` requires `settings.manage`, returns a non-cacheable object and accepts no identifiers. Formal access returns 401 without a session, 403 without permission and 405 for unsupported methods after authorization. It exposes no personal identifiers, credentials, chat payloads or recipient addresses.

| Field | Meaning |
| --- | --- |
| `network_enabled` | Compatibility field indicating availability of the private notices module. It does not probe the worker. |
| `bark_network_enabled` | Compatibility field reflecting availability of the private notices and Bark modules. |
| `bark_worker_enabled` | Boolean state of the independent `bark` switch used by personal Bark binding and delivery. |
| `connections` | Active connections matching enabled bot identities. |
| `subscribers` | Distinct active connections with the private switch on and at least one enabled channel. |
| `channels` | One row per `bark`, `pushplus`, `email`, `webhook` with `channel`, `enabled` binding count, `pending` count and `sent_24h`, `failed_24h` counts by finish time. Includes tests in delivery counts. |
| `last_delivery_at` | ISO 8601 timestamp of latest provider acceptance among retained records in the last seven days, or null. |

A Telegram `business_connection` update associates the bot identity and consenting owner with a hashed connection ID. `business_message` updates bypass user capture, command routing, support forwarding and normal message logging. Only new incoming private messages from the other human participant after activation qualify. Messages older than one hour, protected messages and system senders are skipped. Telegram determines eligible chats. No historical sync, automatic reply or read receipt is requested. Revoking clears bindings, filters and deliveries. Changing the connection ID clears the previous settings. Other connection updates pause channels until confirmed again. Bot updates are retained by Telegram for a limited time, so an unobserved connection must be re-established.

Users configure one destination per channel with `/notify bind <channel> <value>`. Enabling requires a second explicit confirmation of that channel's disclosure scope. Privacy sends a fixed notice, summary adds display name, local time and type, and full adds up to 1000 characters of text or caption. No files are sent. `/notify include` and `/notify exclude` accept up to 10 space-separated terms of at most 32 characters each. Case-insensitive exclusions win. `/notify quiet 22-8` uses whole hours in Asia/Shanghai, inclusive start and exclusive end. Use `off` to reset any filter. Pausing or changing rules cancels pending tasks. Unbinding deletes the route and its delivery records. Webhook and email binding codes identify preconfigured destinations and pin the selected destination digest. Webhooks receive HTTPS POST JSON with `event_id`, `title`, `body`, and accept 2xx without redirects.

SQL stores authorization, encrypted targets and filters, preferences, and a delivery per eligible channel and keyed message digest in the receipt transaction. Queued text is encrypted.

`GET /api/runtime-status/` reports Secretary Mode delivery under the service key `private_notice`. Use `PATCH /api/modules/private_notices/` to pause or resume the `private_notices` module. Bark delivery also requires the `bark` module. The `deliver_private_notices` worker takes a 90-second lease and rechecks identity, current consent, target version and bot state before each attempt. Each attempt counts before the outbound request. Webhook and PushPlus recheck permission after preparing the request. Email delivery rechecks before connecting, before login and immediately before sending, after the final bound-target lookup.

After claiming a lease, the worker checks `private_notices` and, for Bark deliveries, `bark`. If a pre-send check finds a required module disabled, the worker releases the lease without sending or consuming an attempt. The event stays pending with its encrypted body and can be retried after the module resumes.

Retryable failures wait 30, 120 and 300 seconds, up to four attempts. Permanent failures finish immediately. An expired lease may be reclaimed. An already started request cannot be recalled and an uncertain result may cause duplicates. The event UUID stays stable on retry. Delivery expires one hour after enqueue. Terminal writes erase content and keep only operational metadata. The running worker prunes expired payloads after lease expiry and terminal records after seven days, once per minute. Administrators can run `deliver_private_notices --prune-only` while offline.

## Private Telegram Support

- `GET /api/private-support/session/` returns `authenticated`, `local_access`, and a `csrf_token`. `authenticated` reflects an active Django superuser session. `local_access` indicates that the Django development server allows support settings over the loopback connection without a session. The launcher enables this mode when both Django and Vite bind to loopback. Django also requires debug mode, a loopback peer and host, and no proxy forwarding headers.
- `POST /api/private-support/session/` accepts a Django `username` and `password` and returns the new session status and CSRF token. `DELETE` signs out. All writes require same-origin CSRF validation, including local development writes.
- The Django session remains active after closing the support dialog. Vben includes the current `csrftoken` cookie value as `X-CSRFToken` on same-origin requests to the existing Bot API, so operations such as starting and editing a bot continue to pass Django's session CSRF check.
- `GET /api/private-support/bots/{id}/settings/` returns `{telegram_bot_id, admin_chat_ids}`. The ID reflects the currently configured token and is a decimal string, or `null` if no valid token identity is configured. The response shows an empty list when the saved recipients belong to a different identity. `PUT` sends the same fields and replaces the list for the `telegram_bot_id` read by the client. It returns `409` if the token identity has since changed. Recipient values are positive Telegram private chat IDs supplied as decimal strings. An empty list disables support forwarding and can be saved with a `null` identity. A nonempty list requires a valid token identity. Both requests require a superuser session or `local_access` on the current request.

Admin lists are scoped to the configured local bot and Telegram bot identity. The sender verifies the identity through Telegram before delivery. A token rotation for the same bot preserves access. Administrators must open a private chat with the bot before it can deliver user messages to them.

ID buttons support both placements. The user button shows the sender's ID. In groups the group button shows the current chat ID and the channel button directs the user to private chat. Private buttons open single-user or chat selectors with `request_users` or `request_chat`. Each signed 32-bit request ID correlates the user, bot, module, button and placement. The bot checks the current button and visibility on selection, restores the latest keyboard and rejects stale or ambiguous requests. Selection service messages leave support reply drafts intact. Shared targets are not enrolled as members.

In private chat a forwarded message or a shared contact triggers ID lookup without a prior click. The bot uses Telegram origin metadata or the direct contact's user ID. It never infers an ID from a hidden name, a phone number or the forwarding account. Shared content cannot execute commands, fill a subscription draft or submit a payment amount. An active recharge input prompts for direct input or cancellation. Copyable forwarded content still goes to the intended recipient when an administrator is replying by quote or draft. A query result uses the normal update receipt and retry path.

Private commands, support administrator replies and shared ID queries keep their existing priority. During a TRON input, an exact match for an enabled monitoring shortcut on the current keyboard switches actions. Other labels remain subject to the input flow. With `reply_keyboard_visible=true`, exact matches for enabled bottom keyboard labels are processed before the address lookup and support fallback. An active recharge draft consumes a direct input before the lookup and forwarding fallback. Outside those input flows a standalone valid TRON address requests real-time public account details. The `/monitor` command reads saved snapshots. Remaining supported text and media enter the support queue. Groups, supergroups and channels retain their existing handlers. Support forwards use Telegram message copies and store the returned message IDs. A configured administrator can quote the header or copy, or open a 10-minute reply draft. Reply links expire after seven days. Neither message copy nor address lookup changes TRON subscriptions or snapshots.

The live lookup returns one Telegram card. It shares paragraph breaks and copyable address lines with TRON notices. The card uses Shanghai time, includes self-staked and outward-delegated TRX, and shows available and maximum Energy, staked Bandwidth and free Bandwidth separately. Normal accounts with multiple Active roles, multiple distinct Owner/Active signers or a threshold above one are labelled 多签账户. Each permission shows its own threshold and signer weights. Long lists are abbreviated to keep the card within 4096 UTF-16 units and 100 entities.

The lookup samples up to 20 confirmed records for the configured USDT contract and 200 confirmed account operations. It counts matching USDT transfers in that window, separates self-transfers and shows up to five recent TRX and USDT transfers in descending time order. Resource operations can displace TRX transfers from this sample. Valid transaction hashes give the amounts TRONSCAN text links. Two inline buttons lead to the account and transfer list. The worker persists the rendered text, optional entities and keyboard before sending and reuses them on retry. Older rendered tasks without entities remain deliverable. Mismatched account data and invalid balances use the existing lookup retry path.

Run `python manage.py process_private_messages` for the separate support, lookup, recharge, +888 price, broadcast and [subscription lanes](#runtime-status). The recharge lane delivers the commerce outbox described under [Private Telegram Shop](#private-telegram-shop). The supervisor requires the `telegram` polling and delivery module. It schedules this worker only while at least one lane is eligible. The support, lookup, recharge, price and broadcast lanes require `support`, `tron`, both `recharge` and `tron`, `price_888` and `broadcasts`, respectively. Each subscription lane requires `subscriptions`. Disabling one lane leaves eligible lanes running. The [local launcher](../README.md#本地启动) uses the same module rules as the other supervisors. Legacy startup flags no longer select which workers run. It requires the `telegram` module, supports a bounded `--once` pass, and uses the `tron` module with the existing TRONGrid configuration for live queries. On Unix the standalone and launcher-managed continuous private workers share a per-database lock. Managed workers and single passes still use the database leases. On MySQL the lease claim and the pre-send reservation each keep their conditions in a single UPDATE. A correlated EXISTS checks the bot and, when applicable, credentials and the support administrator list at write time. For support and lookup tasks, confirmed progress is persisted per inbound receipt and destination. The worker clears the task payload at completion. It prunes completed task records after seven days once the related tasks and reply links no longer need them. The worker rechecks identity and admin authorization when reserving an outbound request, respects rate limits, and bounds retries on transient errors. A request already reserved can finish after a configuration change. Unknown Telegram send outcomes may produce a duplicate on retry for support or lookup. Reminder and subscription group deliveries do not retry unknown send outcomes. Managed Docker uses the same conditions when the image includes the updated supervisor and the selected release provides the command.

## Telegram Users and Groups

- `GET /api/users/`
- `GET /api/users/{id}/`
- `GET /api/groups/`
- `GET /api/groups/{id}/`
- `GET /api/members/`
- `GET /api/members/{id}/`

List responses use `{count, next, previous, results}`. Use `page` and `page_size` (maximum 100) for pagination and `search` for text search.

Lists and details for users, groups and members accept a single `bot` query parameter with the positive local bot ID. Empty, repeated and invalid IDs return `400`. Without it the legacy global directory is preserved. With it, results include `bot` and `bot_name`, preserve existing primary keys and restrict search, counts, ordering and timestamps to that bot. An unrelated detail returns `404`. The admin UI selects a bot and carries its ID from group to member lookup. Migration `0030` seeds existing relationships from known public profiles and attributed group activity. Historical anonymous and service messages without a reliable bot association are counted only in global totals.

Bot-scoped user lists and details include [identity and balance version fields](#commerce-users-and-balance-adjustments) alongside `trx_balance`, `usdt_balance`, `trx_frozen`, `usdt_frozen`, `trx_available` and `usdt_available` for callers with both `directory.read` and `commerce.orders`. They are decimal strings with up to six fractional digits for the local bot, its current Telegram bot ID and the selected user. A missing account returns `"0"` without creating a wallet. Unbound bots return null. Global queries and directory-only callers omit all six amounts. User responses are not cached.

User filters: `is_active`, `is_bot`, `language_code`. User ordering fields: `telegram_id`, `first_seen_at`, `last_seen_at`, `message_count`.

Group filters: `is_active`, `group_type`. Group ordering fields: `telegram_id`, `first_seen_at`, `last_seen_at`, `message_count`.

Group responses include `member_count`, which counts distinct users who have spoken in that group. Member records are scoped to the receiving bot and are created or refreshed only from normal content messages in a group or supergroup. Joining alone, private chats, channel posts, service-only updates, and anonymous `sender_chat` messages do not create membership records. Username and name snapshots update on the member's next qualifying group message.

Member responses include `bot` and `bot_name`. Member filters: `bot`, `group`, `group__telegram_id`, `user`, and `user__telegram_id`. Member ordering fields: `first_spoke_at`, `last_spoke_at`, and `message_count`. Search covers group ID/title, Telegram user ID, username, first name, and last name.

The `new_chat_members` service update creates or refreshes each non-bot member's user profile and bot relationship without incrementing that member's `message_count`. The service-message sender is counted once through the normal update path. A new member's first ordinary group message then increments the user, bot relationship and speaking-member counts once. Replaying the same update does not add another count.

### User notification settings

`GET` and `PATCH /api/users/{id}/notification-settings/?bot={bot}` require `settings.manage` (superuser or eligible direct development session). Both IDs are local primary keys. Supply exactly one positive bot ID. The user must be a human in that bot's directory. The server uses the current Telegram bot identity and the user's Telegram ID to resolve preferences. It never accepts a destination or a Telegram identity in the body. Responses disable caching.

GET does not create a preference or subscription. Both successful methods return the current settings with HTTP 200.

| Field | Meaning |
| --- | --- |
| `revision` | Opaque string bound to the owner, current bot identity, notification rules, available Bark content settings and address settings. |
| `bark_content` | `null` when unavailable, otherwise an object with `mode` (`private`, `summary`, `full`) and `pending` (`null`, `summary`, `full`). Clients hide this control when older servers omit the field. |
| `switches` | Booleans for `transfer`, `trc10`, `resource`, `authorization`, `permission`, `usdt_freeze` and `private`. Absent rules default to true. No switch grants consent or binds a channel. |
| `subscriptions` | Existing rows in ID order, including paused subscriptions. Each contains local subscription `id`, read-only `address` and `address_enabled`, booleans `transfer_enabled`, `resource_enabled`, `incoming_only`, and four decimal strings. No remarks, credentials, filter words or chat data are exposed. |
| `trx_threshold`, `usdt_threshold` | Positive whole-currency amounts up to `9223372036854.775807`, at most six fractional digits. |
| `energy_threshold`, `bandwidth_threshold` | Integers from `"0"` to `"9223372036854775807"`. Zero matches any nonzero change. |

PATCH accepts `bark_content` as a single string from the same three modes. Restricting content takes effect immediately. Increasing detail only records a pending request for confirmation in the owner's private bot chat. Submitting the effective mode cancels a pending request. A disabled Bark or account module rejects this field with 403. No device, listener or delivery target can be activated through this field. Secretary Mode settings remain separate.

PATCH requires the original `revision` and at least one setting. Vben sends only changed fields. Each submitted subscription needs its own unique `id` and at least one writable field. For example, replacing the two placeholders with the GET values changes just one category and one address.

```json
{
  "revision": "<revision>",
  "switches": {"trc10": false},
  "subscriptions": [{"id": 12, "incoming_only": true, "trx_threshold": "2.125", "energy_threshold": "0"}]
}
```

Invalid fields, unknown categories, duplicate IDs, unconfirmed bot identity and attempts to resume a disabled address return 400. Missing directory associations and unrelated subscription IDs return 404. An outdated revision or SQLite write contention returns 409. Reload before retrying. All changes commit together or roll back together. Repeating unchanged values with the current version preserves activation times and pending deliveries. A retry with a superseded version cannot reapply the edit.

Both entry points use the [same category switches](#private-notices) and per-address controls. Telegram rechecks the signed category menu after a change. A changed threshold expires any open private input for that exact metric and subscription. Amounts, resource thresholds and direction affect newly queued events. Category and listening switches are checked again during delivery. Changing the private switch cancels pending incoming-message alerts and retains manual tests, bindings and disclosure choices. Previously started requests can finish. No Redis writes or network calls are needed to save settings.

## TRON Addresses

- `GET /api/tron/addresses/`
- `POST /api/tron/addresses/`
- `GET /api/tron/addresses/{id}/`
- `PATCH /api/tron/addresses/{id}/`
- `DELETE /api/tron/addresses/{id}/`
- `POST /api/tron/addresses/{id}/check/`

Writable fields are `address`, `label`, and `enabled`. `address` must be a valid TRON Base58Check address. Balance, USDT balance, latest transaction, status, error, and check timestamps are monitor-owned read-only fields. `usdt_balance_sun` stores TRC20 USDT in its 6-decimal smallest unit. The `check` action performs one read-only account snapshot and requires the `tron` module, a configured key and initialized persistent Redis.

Django Admin exposes the monitoring fields as read-only. Admin and API edits re-read the locked address before applying management changes. A new address value resets the snapshot and generation scope and deletes old subscriptions. Re-enabling an address restarts each active subscription mode at the time of resumption, so earlier pending notices are cancelled at delivery.

Checks and scheduled polls share a snapshot writer. A completed check whose start time precedes a stored check returns the stored, newer snapshot. The SQL database holds address and balance snapshots. Redis holds the resource baseline used for alerts, and the block scanner records permission changes there. A changed address value or a deleted address during a manual check returns `409`. Provider failures return `502` with a generic response and save a sanitized error type or HTTP status when the check is still current. The TRONGrid provider validates the account, recent transaction and resource responses before saving a snapshot. USDT balances require an exact, case-sensitive match for the configured Base58 contract address. Multiple entries for the configured contract invalidate the snapshot, even if the first balance is zero. A valid empty account and empty transaction history are supported. A resource response may be an empty object. If a top-level `code` is present, only `0`, `200`, their decimal strings and `SUCCESS` are accepted. A failure code alone, such as `SERVER_BUSY`, rejects the response even without an error message. The provider accepts both arrays of unique `{key, value}` entries and legacy objects for `assetNetLimit` and `assetNetUsed`, including empty arrays. Both forms produce the same asset ID to integer mapping. An error payload or invalid snapshot value preserves the previous balances, transaction, permissions, resource sample and Redis baseline. Only the check status, error and check timestamps change. For resource snapshots an initialized persistent Redis store is required before contacting the provider. Missing, uninitialized or unavailable storage and failed Redis writes return `503` for a manual check.

Existing addresses and addresses created through this API are managed by the dashboard. Self-service addresses share the same address record and enter scheduled collection while at least one subscription mode is active. The dashboard's `enabled` field gates collection and notification delivery. Disabling an address preserves subscriptions. The delivery worker cancels stale notices when it next checks them.

Filters: `enabled`, `status`. Search fields: `address`, `label`. Ordering fields: `created_at`, `updated_at`, `last_checked_at`, `balance_sun`.

## TRON Alerts

`GET /api/tron/alerts/` is a read-only paginated alert feed. Generic `POST`, `PUT`, `PATCH`, and `DELETE` are not available. Each result includes `address`, `address_value`, `address_label`, `alert_type`, optional `block_number`/`block_timestamp`/`tx_id`, `event_index`, `previous_value`, `current_value`, and `created_at`.

The read-only list and detail also return nullable `previous_sampled_at`, `sampled_at` and `sample_transaction`. The first two fields are the actual previous and current resource sampling times. `created_at` remains the discovery time. For a resource alert, `sample_transaction` can contain the latest confirmed transaction returned by the same poll, with the original hexadecimal `tx_id`, nullable `block_number` and nullable ISO 8601 `block_timestamp`. This reference does not establish what caused the resource change. The block filter applies to chain events. Pending freeze signals can carry a transaction hash without a block number. Legacy and SQL archive records return null for missing sample data. The API never substitutes the address's current transaction or latest check time.

`address_label` uses the current management label for the same address, falling back to the label saved with that alert when blank or when the address value changed. Private subscription remarks are excluded. Vben displays available sample context separately from chain events, translates the before/after fields into Chinese and keeps token identifiers and raw amounts as strings.

Alert types:

- `resource_changed`: A manual check or `monitor_tron` stores the first Energy/Bandwidth sample as a silent baseline, then records changes with before/after values. Resource subscriptions are read before the Redis callback, and eligibility is evaluated against the current Redis baseline during each attempt. The Redis resource baseline, alert and its pending notices commit together before the SQL account snapshot is refreshed. Reapplying the sample after a SQL write failure preserves the existing alert and notices.
- `authorization_changed` records a successful standard TRC20 `approve(address,uint256)` call by a monitored owner. Both snapshots use `owner_address`, `contract_address`, `spender_address` and `amount_raw`. Amounts are unscaled decimal strings to preserve `uint256` precision. For a cancellation, `current_value.amount_raw` remains `"0"`. The existing `previous_value` field holds the preceding successful approval for the same owner, contract and spender if the scanner can confirm a positive amount. Otherwise it remains `{}`. The admin page uses the existing snapshot display.
- `permission_changed`: `scan_tron_blocks` records a successful `AccountPermissionUpdateContract` for a monitored address and stores normalized owner, witness, active, threshold, key, weight, and operations data.
- `trc10_transfer` records a successful native [TRC10 transfer](https://developers.tron.network/docs/trc10) for each distinct monitored endpoint. The scanner reads the token ID from the hexadecimal ASCII encoding of 7–19 decimal digits or a plain seven-digit ID. The ID and positive amount must fit signed 64-bit integers. `current_value` includes Base58 `from_address`, `to_address`, and decimal strings `token_id` and `amount_raw`. The amount has no inferred scaling. This alert creates no transfer history entry or shop receipt.
- `usdt_freeze_proposed` records a public [USDT freeze proposal](#usdt-freeze-alerts). A proposal may never execute.
- `usdt_frozen` records an observed addition to the TRON mainnet USDT blacklist. The event describes the execution transaction. It does not establish the address's present status.
- `usdt_freeze_pending`, `usdt_freeze_sentinel` and `usdt_frozen_sentinel` are [unconfirmed signals](#冻结线索与余额).

Filters: `alert_type`, numeric `address`, and `block_number`. Search covers transaction ID (including the sample reference), monitored address and the displayed label. Ordering fields: `created_at`, `block_number`.

Alerts are persisted and displayed in the TRON address management page. Enabled private resource subscriptions receive one Telegram notice per snapshot when the absolute change in available Energy or Bandwidth reaches the configured threshold. The first valid sample after enabling a resource subscription establishes its baseline. Transfer subscriptions receive threshold-matched TRX and direct TRC20 USDT transfer notices for events observed by the scanner after enrollment. Detection is read-only and never signs or submits a chain transaction.

Compact transfer and resource notices share the 「🔔账户变化」 heading and omit remarks and daily totals. Addresses appear on separate copyable lines. All times use Asia/Shanghai. Chain notices show the block time and provide a 「查询交易详情」 TRONSCAN button for 64-digit hexadecimal transaction IDs. Other IDs remain plain message content. Rendering uses [Telegram message entities](https://core.telegram.org/bots/api#messageentity) and makes no additional chain requests. Legacy queue entries and notices with missing or inconsistent source details retain their stored text and existing remark behavior.

Single-asset TRX and USDT notices show the currency and direction in the title, both addresses and an unsigned amount with two to six decimal places. Verified balances for the monitored address follow the amount under 「💵TRX可用余额」 and 「💵USDT可用余额」 in that order, including explicit zeroes. Two blank lines separate the last balance from the transaction time. If neither balance is available, one blank line separates the amount from the time. Self-transfers keep this format. Multi-section messages omit repeated single-transfer balance lines. Combined asset sections still show availability only for the items displayed.

A subscription receives one queued notice per valid transaction hash in a scanned block. Different transfer pairs, TRC10 transfers, approval changes and permission updates appear as separate sections with one timestamp and detail button. Delivery rechecks transfer and resource subscription start times independently. It drops inactive sections and cancels an entirely inactive notice. Long notices preserve whole sections and show the number omitted. Standalone samples and unrelated transactions remain separate.

The scanner groups new qualifying transfers by subscription, normalized 64-digit hexadecimal transaction hash, sender and recipient. It applies direction and amount filters to each transfer before summing qualifying amounts per currency. A group needs at least one qualifying transfer and at least two distinct qualifying items across TRX, USDT, Energy and Bandwidth. The combined 「资产收入」 or 「资产支出」 notice shows signed amounts and the block time under 「变化时间」. TRX drops trailing fractional zeros and USDT keeps two to six decimal places.

Only the sender can receive receipt usage, and only when transfer and resource monitoring are both active and every contract in the transaction can be attributed to one sender-recipient pair. Any unaccounted contract, including a separate TRC10 transfer, leaves the receipt usage out of the transfer notice. The scanner checks the receipt against the transaction ID, block height, block timestamp and execution status. It applies the Energy and Bandwidth thresholds separately to positive `energy_usage` and `net_usage` values and shows consumption as negative. Fees, total Energy, contract-side usage and independent resource samples do not contribute. A missing or invalid receipt leaves the qualifying transfers intact. If resource monitoring stops or restarts before delivery, the worker removes receipt usage and falls back to the single-asset format when only one item remains.

Receipt and availability requests run before the Redis transaction and share an eight-second budget per scanned block. Subscriptions on the same address and transaction share the balance read. A balance-only lookup omits the resource request. The scanner checks the monitored address's latest transaction immediately before and after reading balances and available resources. Both checks must match the target transaction hash and block height. The optional 「可用」 lines report values observed at query time and cannot establish exact historical balances. Missing fields are omitted individually. A failed or unverified snapshot omits the availability lines while preserving the transfer notice. Delivery retries reuse the stored data.

Resource monitoring covers resource changes, permissions, approvals and TRC10 transfers. Either monitoring mode also covers USDT freeze alerts. A sample notice freezes its qualifying metrics at enqueue time and leaves a blank line above the monitored address. Each qualifying metric shows its signed change (current minus previous) and current available value on separate lines. When both qualify, one notice shows 「变动带宽」「变动能量」「可用带宽」「可用能量」 in that order. Only the time of the sample that detected the change appears under 「变化时间」. The 「查询地址详情」 button opens the monitored address on TRONSCAN.

The following three chain alerts require a block time strictly later than `resource_started_at` at enqueue and again before delivery. A missing block time suppresses private delivery. Chain notices can arrive before the first resource sample.

- Permission notices show changes relative to the saved snapshot and make signer addresses copyable. The snapshot can already reflect the transaction during catch-up. Invalid permission thresholds and key weights are rejected before updating the snapshot.
- A [TRC20 approval](https://developers.tron.network/docs/trc20-protocol-interface) setting zero is shown as a cancellation. A positive value sets an allowance. Notices include the contract and spender addresses. Amounts use two to six decimal places for standard mainnet USDT and raw integers for other contracts. Cancellation notices leave a blank line between each address label and its value for the owner, contract and spender. A minus sign marks the previous approved amount, e.g. `- 111.00 USDT`. This amount describes the last successful setting only. It implies neither a debit nor a live remaining allowance.
- Direct TRC10 transfers show direction in the title, both addresses, the token ID and the unsigned raw integer amount.

Only a cancellation covered by an active resource subscription triggers a lookup. The scanner checks earlier calls in the current block in transaction order. If no matching call exists, it reads earlier outgoing transactions for that owner from TRONGrid in descending block time order outside the Redis transaction. Each lookup reads at most three pages of 100 transactions. All history requests for one scanned block share a six-second budget. If the preceding approval already set zero, multiple matching calls in a historical block cannot be ordered, the lookup times out, or the history is unavailable or incomplete, the cancellation notice still goes out with 「原额度未知」. Redis transaction retries and delivery attempts reuse the lookup result. Delivery makes no chain requests. No new Redis keys or historical backfill are required.

None of these alerts changes subscription settings or performs a blockchain operation.

### USDT freeze alerts

The normal block scanner inspects successful calls to the Tether administrator multisig on TRON mainnet. It uses the fixed mainnet USDT contract regardless of `TRON_USDT_CONTRACT`. A manual account check does not scan for proposals. The scanner checks the receipt from `POST /wallet/gettransactioninfobyid` against the block and verifies the issuing contract for each log.

- A proposal requires a `Submission` log from the multisig and a matching zero-value `submitTransaction(address,uint256,bytes)` targeting USDT. The embedded call must be exactly `addBlackList(address)` for the monitored target.
- Execution requires both an `AddedBlackList` log from USDT for the target and an `Execution` log from the multisig for the same proposal ID in one successful receipt. A `confirmTransaction` or `executeTransaction` call alone cannot establish execution. Execution can be recorded without a saved proposal. Submission and execution in one transaction produce only `usdt_frozen`.

Both types support the existing `alert_type` filter. The top-level `tx_id`, `event_index` and block fields refer to the transaction for that stage. The `current_value` object contains Base58 `contract_address`, `multisig_address` and `target_address`, the full decimal `uint256` string `proposal_id`, and `submission_tx_id`. The latter is the submission hash when known, including a same-transaction execution, or `null` when the scanner has no matching submission. Keep the proposal ID as a string even when it is `"0"`.

The block time must be strictly later than at least one active `transfer_started_at` or `resource_started_at` for the address subscription. Both modes together produce one notice per stage. The independent `usdt_freeze` preference in `/notifications` defaults to enabled and controls both stages for that owner and bot identity. Amounts, resource thresholds, incoming-only mode and the other notification preferences have no effect. Stopping both modes, removing the subscription, disabling the address or muting this category invalidates pending notices at delivery. Re-enabling starts a new interval. No earlier events are backfilled.

Telegram and an active personal Bark binding receive separate deliveries with the target, proposal ID, block time and a TRONSCAN link for that stage. Only private Telegram deliveries include the current private remark. Each attempt rechecks the source and eligibility. A missing or inconsistent source cancels delivery. Once the matching execution is recorded, workers suppress pending proposal warnings, including retries. Requests already in flight can still arrive. Public submission, scanning and delivery can occur too close to execution to provide advance warning.

### 冻结预警来源及群播配置

Vben 的「TRON 地址 → 冻结预警设置」位于 `/admin/tron-addresses?tab=freeze`。下列接口要求开启 TRON 地址监控模块并具备 `settings.manage` 权限，沿用后台会话和 CSRF 校验。响应禁止缓存。配置及群播绑定保存在 SQL。所有成功请求均返回 `200` 和最新完整配置。

| 方法及路径 | 输入与行为 |
| --- | --- |
| `GET /api/tron/freeze-settings/` | 读取配置、可选账号、机器人群组和现有绑定。尚未配置时返回关闭状态，读取不创建记录。 |
| `PATCH /api/tron/freeze-settings/` | JSON 必须同时包含 `version`、布尔值 `pending_enabled` 和整数或 `null` 的 `sentinel_account`。后者为本地个人账号编号，设为 `null` 关闭群采集。未改动的来源保留生效时间。 |
| `POST /api/tron/freeze-settings/broadcasts/` | JSON 必须同时包含 `version`、已启用地址的整数 `address_id` 和 Base58Check 字符串 `address`、机器人与群组关联记录的整数 `group_id` 和群的负十进制字符串 `chat_id`。群 ID 范围为 `-9223372036854775808` 至 `-1`，不接受前导零或 JSON 数字。同一地址和机器人群组关联只能绑定一次。 |
| `DELETE /api/tron/freeze-settings/broadcasts/{id}/` | 使用绑定编号，无需版本或请求体。对已移除的有效编号重复删除仍返回当前配置，不影响后来重新建立的绑定。 |

返回的 `version` 是 64 个小写十六进制字符，PATCH 和 POST 请求应原样带回。`pending_enabled` 默认 `false`，`sentinel_account` 默认 `null`。`pending_available`、`sentinel_available`、`broadcast_available` 分别反映当前 Web 进程的节点和网络配置，不表示采集进程在线、群可访问或消息已送达。允许先保存设置，再配置部署环境。

- `accounts` 返回 `id`、`name`。候选账号须已登录且有会话。Bark 通知模块启用时排除用于私聊监听的账号。仅保留绑定且已停用 Bark 通知模块时，允许选择该账号。原绑定身份变更时，先关闭原绑定再选择新身份。接口不返回手机号、会话或节点密钥。
- `groups` 返回 `id`、`bot_name`、`title` 和字符串 `chat_id`。`id` 对应写入时的 `group_id`。仅列出已启用且已记录 Telegram 身份的机器人关联的有效群或超级群。创建绑定时另行检查机器人令牌。令牌缺失或令牌对应的机器人 ID 与已保存身份不符时返回 `409`。此检查不会向 Telegram 发送请求。
- `broadcasts` 返回绑定的 `id`、`address_id`、`address`、`group_id`、`bot_name`、`title` 和字符串 `chat_id`。按绑定时的身份和地址投递。变更地址值会删除该地址原有绑定，重新启用地址会更新原绑定的生效时间。

PATCH 和 POST 拒绝缺失、多余或类型错误的字段，返回 `400`。版本过期、目标身份不匹配或不可用时返回 `409`，整次写入回滚。请求结果未知时先重新读取并核对配置，再决定是否提交。使用最新版本重复保存同一状态或新增完全相同的绑定不会重置生效时间。

### 冻结线索与余额

在 [TRON Alerts](#tron-alerts) 的 `alert_type` 筛选中新增三种线索。它们的 `block_number` 和 `block_timestamp` 为 `null`，`current_value` 包含 `target_address`、`observed_at` 和 `expires_at`。两个时间均为带时区的 ISO 8601 字符串。线索过期后不再推送，历史记录保留。原有的 `usdt_freeze_proposed` 和 `usdt_frozen` 仍由扫块器按链上回执判定。

| `alert_type` | 标识与有效期 |
| --- | --- |
| `usdt_freeze_pending` | `tx_id` 为待打包交易哈希，`event_index` 为合约下标，`current_value` 另含 `contract_address` 和 `multisig_address`。最迟在交易到期或发现后 60 秒失效，取较早者。交易可能被丢弃。 |
| `usdt_freeze_sentinel` | 第三方冻结预警。`tx_id` 为空字符串，`current_value.message_id` 为正整数，来源链接指向该条公开群消息。从群消息时间起 5 分钟内有效。 |
| `usdt_frozen_sentinel` | 第三方报告已冻结，标识和有效期同上。该类型不能作为已核实的链上执行结果。 |

待打包线索按交易哈希和合约下标关联链上提交。群消息没有提案号，按同一地址的五分钟窗口过滤重复或晚到的提示。链上执行不受群消息影响。三种线索按 `observed_at` 检查监听和来源的生效时间，沿用个人冻结提醒开关及 Bark 绑定。投递前再次检查来源、身份、到期时间和是否已被后续记录取代。关闭来源或重新启用后，旧线索不能继续投递。个人开关不控制管理员明确绑定的群播。

仅有群播绑定、没有个人订阅的地址也能匹配冻结提醒。新增群播绑定不会开启普通转账监听。

五类提醒可在 `current_value.balances` 中附带独立查询的 `usdt_sun`、`trx_sun`（最小单位十进制字符串）和 `sampled_at`（查询时间）。余额使用固定主网 USDT 合约及原生 TRX，每批共享 1 秒预算。只展示本批实际取得的值，零值与缺失分开处理。群消息原文中的数字不用于补全余额。重试复用保存的快照，无法查询时消息显示「暂不可用」。

### 冻结预警采集与群播进程

`monitor_freeze_sources` 使用已初始化的持久 Redis。常驻模式分线程读取两个来源，`--once` 处理一轮。采集不推进普通扫块游标，也不参与商城入账。保存来源或绑定不会开启网络。停用 TRON 模块会暂停两个来源和冻结设置接口，停用 Telegram 账号模块只暂停 TRONSentinel 采集。查询余额前及每次 Redis 事务执行时复核来源配置和网络版本。相关模块已停用或来源版本改变时，放弃本批数据并保留原游标，包括同一轮内关网又重新开启的情况。空结果及不变的游标也要复核代际。代际已变化时报告 `waiting/configuration`，`--once` 以本轮核验未完成结束。

- 待打包交易池要求启用 `tron` 模块并配置 `pending` 连接组的节点地址。HTTPS 主机名必须与 `allowed_hosts` 中的某一项完全匹配，忽略大小写。名单用逗号分隔，不含协议、端口或路径，留空时禁用 HTTPS 节点。HTTP 仅接受 `localhost` 或私有 IP。拒绝嵌入凭据、查询串或片段。可单独配置 `api_key`。首次核对主网创世块，使用 `/wallet/gettransactionlistfrompending` 和 `/wallet/gettransactionfrompending` 轮转抽查，每轮最多 12 笔，共享 2 秒预算，正常轮间等待 1 秒。仅匹配单合约、零金额、目标为主网 USDT 的管理多签冻结提交调用。核对原文摘要、签名格式、有效期及只读 `isOwner(address)` 查询，最终结果以链上回执为准。
- TRONSentinel 读取要求启用账号模块并选定有效的个人账号。连接后先复核许可，再查询账号身份。首次读取只建立游标，之后每轮最多读取 100 条新消息，正常轮间等待 15 秒，限流时按 Telegram 要求等待。等待期间切换网络不会缩短该线程的等待时间。旧配置的限流状态不会阻止健康交易池更新总任务心跳。核对账号、群身份及指定机器人，只接受符合固定格式的原始纯文本提示。跳过转发、编辑、附件和其他发送者的消息。无关消息也推进游标。不会自动加群、发言或转发原文。
- `deliver_tron_notifications` 「机器人轮询与投递」或「TRON 地址监控」关闭时暂停投递。常驻时两个线程分别领取私聊和群播，`--once` 依次处理两类到期任务各一批。群播只面向事件发生前已明确绑定的地址和目标群，展示目标地址和余额，省略个人备注。发送前复核绑定编号、绑定时间、地址、群、机器人身份及告警来源。解绑或身份不符会取消尚未发送的旧任务。投递沿用 Telegram 的 90 秒租约、机器人限流和有限重试。外部已接收但确认丢失时重试仍可能重复送达。

## TRON Redis Storage

Set `TRON_REDIS_URL` for the durable store. An omitted value uses `REDIS_URL`. Use a private Redis instance with disk persistence and a `noeviction` policy. `TRON_REDIS_PREFIX` is unique per database. Its default is derived from the absolute SQLite path or the MySQL server address, port and schema. Preserve the same explicit prefix when moving the configuration database to another engine or endpoint. [Redis persistence](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/)

Stop legacy TRON workers before running `python manage.py import_tron_redis`. The command copies the saved cursor, event and alert IDs, notice states and leases, and permission history from the configured SQL database into one initialized namespace. It supports a new empty database and repeating the command preserves existing Redis state. The SQL tables remain available as source archives. Recovering a lost Redis namespace requires its backup. Importing the old SQL archive into an empty namespace recovers only the data available at cutover.

Durable keys are under `<TRON_REDIS_PREFIX>:tron:v1`. Record collections use Redis hashes (`records:<collection>`), numeric identities use the `sequences` hash, and notification readiness uses the `notifications:due` sorted set. The scan and legacy import populate `records:events_by_tx` for merchant lookup, keyed by lowercase transaction hash with a list of existing event IDs. That index commits with its source event and uses the same retention as the event history. These keys have no TTL. Each block's ordinary monitored addresses, shop matches and relevant transfer and resource subscriptions are read from SQL before the optimistic Redis transaction begins. Redis retries for that block reuse the snapshot, and the sender checks the current subscription before delivery. The revision check commits the block's records, permission changes, ID allocation, notification index and cursor together. The notification index encodes the numeric subscription ID, kind (`transfer` or `resource`) and numeric source ID as colon-delimited fields. If the Redis connection or readiness check fails, workers leave TRON writes pending, report a sanitized failure, and resume from the saved Redis cursor or notification lease when storage is available. [Redis transactions](https://redis.io/docs/latest/develop/using-commands/transactions/)

For an enabled personal Bark binding, the same Redis transaction creates a reference in `{prefix}:tron:v1:records:bark_notifications` and its `{prefix}:tron:v1:bark_notifications:due` sorted set. Both have no TTL. The notification ID, source deduplication and grouped sections are shared with Telegram. The Bark task stores a binding version and independent attempt, lease and due state. It does not copy keys or message text. Before delivery, the worker rechecks the owner, current bot identity, enabled binding, event time after activation, address and active parts of the subscription. Only events within the last day are eligible. Terminal outcomes remove the Bark task and due entry, leaving the source deduplication index intact. Pruning an old Telegram source also removes any leftover Bark reference. An unavailable store pauses monitoring delivery. No provider request runs in the Redis transaction.

Resource and chain notices use `kind=resource`, `alert_type` and a source ID from the same `records:alerts` sequence. The existing subscription, kind and source ID index deduplicates them. Chain notices commit with their alerts. The resource sampler writes `previous_sampled_at`, `sampled_at` and an optional `sample_transaction` into the same alert record. It reuses the latest confirmed transaction lookup and only retains the hash and available block metadata. The existing Redis transaction commits these fields with the baseline and the matched `resource_fields` on each notice. Retrying a write or replaying the same block does not enqueue another copy. The worker rechecks the current subscription, bot identity and address before sending. A previous resource interval no longer qualifies after a pause or restart. Freeze alerts can still qualify through an active transfer interval. No older alerts are backfilled.

The `records:freeze_proposals` hash is keyed by multisig address and proposal ID. Its value stores the target address and submission or execution alert IDs. It has no TTL and shares the lifetime of the historical alerts. The scanner saves a candidate in `records:freeze_checks` only when it cannot obtain a verified receipt. The `records:freeze_check_index` hash deduplicates each lowercase `<tx_id>:<event_index>` candidate, and the `freeze_checks:due` sorted set indexes its next retry. All three have no TTL. Saving the candidate with the block cursor lets ordinary scanning continue. Initial candidates use a 2-second delay, then retries use 5, 15, 60 and 300 seconds, remaining at 300 seconds afterward. Each candidate block spends up to 3 seconds on inline receipt reads before committing its cursor. At the end of a scan call, up to eight due candidates share another 3-second budget. A completed check removes the candidate, deduplication entry and due entry, then commits any matching alert and notices without rewinding the cursor. A failed Redis commit leaves the work pending. These records belong to the durable namespace and must be backed up with it.

The `records:transfer_daily` hash keeps one field per `<subscription_id>:<currency>` without a TTL. A new Shanghai calendar day, subscription start time or token contract replaces the prior period on the next non-self transfer. The scanner adds each newly recorded transfer once after event deduplication, before applying notice thresholds and the incoming-only filter. Self-transfers and fees contribute nothing. The two integer totals in smallest units commit with the event and cursor. A failed write or malformed accumulator leaves the block pending. Each notice retains `daily_totals` through its primary source event for queue compatibility. The scanner counts only observed events while the subscription is active. No historical backfill runs.

Mixed notices store the normalized hash in `group_tx_id` and additional sections in `tx_parts`. Each section has its own kind and source ID, and shares the subscription, block time, lease, retry state and delivery result. If a source is missing or belongs to a different transaction, the affected section uses its queued text. Paused sections stay hidden even during fallback. All source indexes must match before retention cleanup.

Single-transfer queue entries can include `asset_available` with verified TRX and USDT balances in smallest units. Older entries without it retain their original presentation. Combined transfers keep the original events and per-currency daily totals. They use one `kind=transfer` entry in `records:notifications` with optional fields `asset_event_ids` (ordered source IDs starting with `source_id`), `asset_usage` (positive resource consumption) and `asset_available` (verified currency balances in smallest units and available resources). Each source's `records:notification_index` entry points to the same notice ID. The existing keys and retention rules apply. Legacy notices require no rewrite. Upgrade the scanner and delivery worker together. Before rolling back to v1.0.1, stop the scanner and let the new worker finish all pending combined notices, including retries.

The scanner and SQL import use lowercase keys only for 64-character hexadecimal transaction IDs. The source record keeps the original spelling. The contract index distinguishes individual events. Alert keys additionally include the monitored address ID and alert type. A receipt with conflicting source IDs for the same contract or an inconsistent event pointer cannot be approved.

Before treating an existing `event_index` or `alert_index` key as an idempotent replay, the scanner validates that its pointer is a positive record ID, that the source record has an integer `id` equal to that pointer, and that its transaction ID and event index match. The same integer ID rule applies to historical events read through the transaction index. The source event index and the monitored address ID on alerts must also be integers. Missing values, nulls, booleans and floating-point values are invalid even when numerically equal to the expected integer. Alert pointers must match both the monitored address and alert type. A missing, malformed, dangling, conflicting or mismatched pointer raises `TronRedisUnavailable`; the Redis transaction rolls back and the current block cursor is not advanced. A pointer that matches the same source record remains an idempotent replay and is skipped. Existing conflicting pointers are preserved for review, so `repair_tron_indexes` must be run in preview mode and applied only after backing up SQL and Redis.

Run `python manage.py repair_tron_indexes` on an initialized namespace to preview missing entries, conflicting sources or pointers and pending recharge requests without matching observations. Pause writers and approvals and back up SQL and Redis together before using `--apply`. Complete this check before replaying old mixed-case alerts or reviewing mixed-case events that predate `events_by_tx`. Exact, uppercase and lowercase keys remain readable, and the transaction index can locate other spellings. An arbitrary old mixed-case key cannot always be located by exact lookup alone.

The command scans source hashes with `HSCAN` and retains grouped IDs in memory across pages. It rechecks up to 100 groups per Redis transaction. The command validates event identities and receipt fields even when no recharge request is pending. If any source for a transaction is malformed, preview and apply both report the issue and skip all event index changes for that transaction. If an alert has a mismatched record ID but its index key can be determined, the entire alert key is skipped. Every retry revalidates the sources before writing. Only missing `event_index`, `alert_index` and `events_by_tx` entries are added. Existing aliases and all event IDs are preserved. Ambiguous sources are reported without choosing a unique pointer. Review unresolved IDs manually. Rerun after an interruption to complete remaining batches. This operation never replays blocks, edits source records, moves the cursor, changes a lease, sends notices or credits balances.

Events and alerts retain their existing API fields, numeric IDs, filters, and pagination. With the Redis store configured, both APIs return `503` if it cannot be read. A deployment without a Redis configuration can consult legacy SQL history in read-only mode. Exact filtered totals currently read the full Redis collection, so list cost grows with history size.

Run `python manage.py prune_tron_notifications --days 30` manually against an initialized namespace after taking a Redis backup. The command accepts a positive number of days and defaults to 30. It removes sent, failed, or cancelled notices with no lease, an intact deduplication entry, and a finish time strictly before the cutoff. It removes the corresponding `records:notifications` hash field and any matching `notifications:due` member in the same transaction. The `records:notification_index` field remains a permanent replay guard and may refer to a pruned notice ID. The command also removes `records:notification_bot_retry` fields that expired by the time the run started. Existing SQL backoff values still apply. Pending notices, events, alerts, and shop transaction evidence retain their existing lifetimes.

Cleanup checks current state in each Redis transaction, including when a concurrent write causes a retry. A failed run may leave earlier batches committed and can be rerun safely. Use the matching Redis backup to recover pruned history. Running the command requires no Telegram or TRON network access.

### 冻结线索与群播的 Redis 记录

以下键均位于 `<TRON_REDIS_PREFIX>:tron:v1`，无 TTL。线索的通知有效期由记录中的时间判断。重启或恢复时保留同一命名空间及其配套 SQL 配置。

| 键 | 用途和清理规则 |
| --- | --- |
| `records:freeze_signal_index` | 哈希。按待打包交易哈希和合约下标或 TRONSentinel 消息编号去重，保留历史来源索引。 |
| `records:freeze_activity` | 哈希。按地址记录最近阶段，链上记录使过时线索失效，群消息不能覆盖链上记录。 |
| `records:freeze_source_cursor` | 哈希。记录 TRONSentinel 已处理的群消息进度，和本轮命中结果原子提交。 |
| `records:freeze_source_cursor` 的 `sentinel_retry:<telegram_id>` 字段 | 哈希字段。保存该 Telegram 账号的 FloodWait 截止时间，不设 TTL。监督进程停止并重新启动时仍须等到截止时间，账号更换使用独立字段，过期后在下一次采集前原子清除。字段损坏或 Redis 无法读取时采集失败并保持保守等待。 |
| `records:freeze_group_notices` | 哈希。按独立的通知编号保存绑定、来源、到期时间、尝试次数及租约。发送成功、最终失败或取消时移除。 |
| `freeze_group_notices:due` | 有序集合。按下次尝试与租约到期中的较晚时间调度，和群播任务同时写入、更新和移除。 |
| `records:freeze_group_index` | 哈希。用 `<binding_id>:<alert_id>` 定位群播通知，任务结束后保留，防止重放再次入队。 |

告警、来源去重、阶段变化和适用的通知通过同一 Redis 仓储提交。外部查询和发送均在 Redis 写事务外进行。提交冲突时复核当前状态，Redis 不可用时不能将本轮结果标为已完成。恢复后依持久游标、索引和租约继续处理，仍在投递前检查有效期。

TRONSentinel 收到 FloodWait 后先在 SQL 的 `TronFreezeSettings.sentinel_retry_pending` 暂存按 Telegram 身份区分的期限，再在 SQL 事务外同步到上述 Redis 哈希。此内部字段不进入 API 响应，不更新设置版本。同步时对同一身份取更晚期限，过期项可丢弃。只有原快照未变时才清空待同步记录。同步失败或快照变化时，下一轮重新读取并复核，期间暂停本轮群消息查询。切换账号独立计时，切回原账号仍须等到原期限。

SQL 写入失败时仍尝试写入 Redis。两处都无法写入时，当前进程按上游要求等待并记录脱敏告警，重启后无法保证恢复未写入的期限。恢复采集前应核对存储状态和剩余等待时间。该机制不改变 Redis 对扫描游标、事件、提醒和投递状态的管理。

### Automatic recharge checks

For each successful direct TRX or standard mainnet USDT transfer, the scanner compares the original destination, currency and exact smallest-unit amount against pending and expired automatic orders. The block time must fall in `[created_at, expires_at)`. An in-window payment remains eligible after a restart, an address change or order expiry. A matching transfer with no block time prevents this block from committing. The next pass checks the backlog again. Legacy claims and ordinary monitored transfers continue to produce observations independently.

The main scan commits new candidates together with the ordinary event, its indexes and its cursor. A separate solidified scan can discover payments after a reorganization or while the main scanner is delayed. It uses an independent cursor and applies the 50-block limit against the solidified tip. It never writes ordinary events, subscription notices or their indexes. During regular scan retries, the continuous scanner keeps the existing recharge worker running. It replaces the worker when the provider or store changes and stops it if configuration validation fails. During the standalone scanner's first configuration load, a detected configuration revision change triggers a reload. A single-pass invocation still reports a configuration error immediately. Both paths share the following keys under `<TRON_REDIS_PREFIX>:tron:v1`, without TTL.

| Key | Role and retention |
| --- | --- |
| `records:cursor`, field `shop_solid` | Next solidified height and last processed block timestamp. When a main scan jump raises this cursor, `next_block` and `skipped_to` both hold the target, `block_timestamp` is null and any old search state is discarded. A new search retains `skipped_to` until the sweep commits its first block at or above the target. An optional `seek` holds the opening time and binary search bounds between passes. A probe never marks a height as processed. Each processed block commits its candidates and progress together after rechecking the cursor. |
| `records:recharge_by_transfer` | Lowercase transaction hash and original contract index joined by a colon. The value retains the independent check ID after completion to prevent duplicate tasks even when both scanners see the same transfer. |
| `records:recharge_checks` | Hash keyed by the independent ID from the `recharge_checks` sequence. Each entry holds `id`, `attempts`, optional `pending_attempts`, `next_attempt_at`, optional `check_path_error`, and either the primary scan's `event_id` or a solidified transfer `snapshot`. A normal unconfirmed receipt uses `pending_attempts` and does not set the error marker. Missing retry counters start at zero. Legacy entries without the marker fail closed when their retry state is nonzero or malformed until a successful lookup writes `false`. A short-lived receipt lookup also records `check_path_inflight`, `check_path_started_at` and its unique `check_path_token`. The claim transaction rechecks the latest next-attempt timestamp. Only the token owner may update or release the in-flight state. A new consumer may replace an expired token after 30 seconds. Missing tokens in the versioned solidified-sweep failure format remain fail-closed and cannot be cleared with an empty token. The first scanner to enqueue the transfer supplies the evidence. |
| `records:recharge_check_errors` | Hash keyed by check ID while that check has an unresolved receipt-path error. The check record and membership are marked, cleared and deleted in the same Redis transaction. Readiness uses `HLEN` and watches this hash, so a concurrent membership update retries the readiness transaction without downloading the complete error set. |
| `records:recharge_check_meta`, field `unresolved_errors` | Fixed-size index state `{version: 2, blocked}`. `blocked=true` preserves a fail-closed result when existing error state cannot be trusted. Older `{ids, blocked}` lists are converted to `recharge_check_errors` during the first transactional read or write. The conversion and subsequent task updates are atomic. A malformed index is rebuilt only while retaining the blocked state. Readiness checks this record, the member hash count and the in-flight state in one watched transaction; a concurrent member change retries the transaction. |
| `records:recharge_check_meta`, field `inflight_checks` | Records check IDs and the earliest start time for in-flight receipt lookups. Ordinary lookups under 30 seconds do not block new orders. An expired entry blocks orders until it is taken over, released on stop, or replaced by a recorded failure. Duplicate claims leave the current timeout in place. |
| `records:recharge_sweep_failures` | Hash keyed by network-configuration revision. A failed solidified sweep blocks new orders even if the database heartbeat could not be updated. Only a successful solidified-head probe under that same revision clears the observed marker. Existing `recharge_check_meta/sweep_failure` records are read and cleared for compatibility. |
| `recharge_checks:due` | Sorted set of zero-padded check IDs scored by the next attempt's Unix timestamp. Completion removes both the task and the due member. Notification pruning leaves all recharge keys untouched. |

The continuous scanner starts one recharge thread after loading the provider and store, stops it when replacing the provider or exiting, and closes its database connections. It waits one second after progress or three seconds while idle. The single-pass command runs one bounded sweep and verification pass synchronously. A failed sweep still allows queued checks to run. A solidified sweep makes no chain request without an uncovered automatic order. It calls [GetNowBlock](https://developers.tron.network/reference/getnowblock) and [GetBlockByNum](https://developers.tron.network/reference/getblockbynum) through the SolidityNode API. Each pass allows up to eight block reads with a shared eight-second deadline.

When the main scanner jumps, its Redis transaction also raises the solidified sweep's start to at least the jump target. This applies even without an existing solidified cursor. The sweep waits until the target solidifies and never moves an already newer cursor backward. A concurrent sweep cannot commit a stale result after the jump. A jump initiated by the solidified sweep does not advance the main cursor.

For an open payment window, if `solidified_tip - next_block + 1 > 50`, the sweep processes only the latest solidified block. For the first window or a new window after an idle period, the sweep counts from the opening time. If necessary it reads the timestamp at `solidified_tip - 50` without processing transfers there. A timestamp at or after the opening triggers the same jump. Otherwise the sweep locates the opening within the most recent 50 heights, processes blocks in order and stops at a gap, the tip or the read budget. It rechecks the limit on every pass. Saved search bounds cannot extend the search into older blocks. A read failure leaves the affected block uncommitted.

After the solidified sweep commits its own jump, `tron.recharge_backlog_skipped` records the prior cursor's `next_block` (1 if no cursor existed) as `first_skipped_block`, the height before the solidified tip as `last_skipped_block`, and the solidified tip as `latest`. This range may include idle periods. Reconcile payments in overlapping order windows against existing checks and ledger entries. After a main scanner jump, also check earlier uncredited orders because the solidified sweep may have been further behind.

Each verification batch reads a non-destructive snapshot of up to ten due events and shares an eight-second verification budget. The claim transaction rechecks `next_attempt_at` before permitting the lookup. Taking over an expired claim and crediting share the SQL lock for the same receiving address, currency, and exact amount. A takeover waits for an in-progress SQL commit or rollback. Routine claims and provider lookups run outside this lock. Checks awaiting solidification increment `pending_attempts` and retry after 3, 5, 10, 20, 30 and then 60 seconds. Transient failures increment `attempts` independently and retry after 15, 30, 60, 120, 240 and then 300 seconds. Each schedule repeats its last interval without a fixed attempt limit. Unattempted items remain due. Concurrent readers may inspect the same event, but only the consumer holding its current claim token may write state. If a worker stops after a provider lookup, it releases its token and leaves the existing error marker intact. If the final Redis completion write fails, it releases its token and rethrows so the task can be replayed. A stale consumer cannot clear a newer consumer's error, retry or completion state. After validating the solidified transaction and receipt, the consumer verifies its claim before entering the SQL transaction. That transaction rechecks the payment window using the final block time, locks the matching order and deduplicates the ledger credit. It rechecks the claim before commit and rolls back the order, balance, ledger and notification if the claim has expired or changed. After SQL commits or verification rules out a payment, a Redis transaction retires the task and its existing error marker together. A lost acknowledgement can cause another check, and a delayed retry cannot recreate a completed task.

If a receipt, source record or provider lookup fails, the worker records `check_path_error=true` on that persistent check and keeps the recharge heartbeat in `error`, including while the check waits for backoff. The batch reports `rate_limited` or `database_error` for those lookup failures and `upstream_error` for other upstream failures. A readable solidified block header alone cannot clear this failure. A successful lookup that finds an unconfirmed transaction clears `check_path_error` in the same Redis transaction that schedules the normal `pending_attempts` delay. If completion cannot be confirmed, any failure marker on the retained task still blocks new orders. Ordinary unconfirmed checks do not by themselves make `recharge_ready` false. Malformed or legacy unresolved failure state remains fail-closed until a successful lookup resolves it. Creating a new automatic recharge order checks readiness inside the write transaction and rejects the order before creating its account or order state while a receipt-path failure remains unresolved. Existing orders and completed credits remain readable and idempotent.

Neither scanner rewinds its cursor or rebuilds historical indexes. Orders cannot force a scan of skipped history. Skipping blocks leaves existing verification tasks and notification retries intact. The management API does not provide a manual credit action for automatic orders. Keep SQL and Redis backups in sync. Before rolling back, stop issuing orders, reconcile any missed payments and drain pending checks and notifications. A rollback does not restore skipped blocks.

## Runtime Boundaries

`GET /api/tron/events/` provides a read-only paginated view of scanner events. It supports `currency`, `block_number`, `from_address`, `to_address`, and search by transaction/address.

Running `python manage.py run_bot` requires the `telegram` module, an enabled bot and a usable credential. Local bot management remains available while either switch is off. In continuous mode the supervisor checks bot configuration about every two seconds, runs eligible bots concurrently and waits when none are eligible. A replacement poller waits for the previous one to exit. Repeat `--bot-id ID` to limit the managed bots.

In `--once` mode the command selects enabled bots once, requires at least one usable credential and fetches one batch per eligible bot. Both modes recheck each update against the current bot settings. Stopping that bot or changing either Telegram switch version invalidates the previous batch even if the switch is already back on. A late response cannot initiate processing of that batch or advance the offset for its unprocessed updates. A previously dispatched request or an update handler already in progress may finish. A one-shot poll interrupted by a failed recheck reports a command error. It does not set a continuous polling heartbeat.

The first word of a command determines its verb and optional `@username`. Arguments such as `/start referral` are separate. Matching is case-insensitive and uses the latest successful `getMe` result in continuous mode, even before profile persistence. Single-batch polling uses the saved username. With no known username the legacy behavior accepts addressed commands. Commands addressed to a different known bot still count toward public activity and receipts but skip replies, welcome eligibility changes and draft handling. Keyboard labels keep exact text matching.

Migration `0026` marks existing bot-user relationships as already seen in private, including relationships previously observed only in groups. New relationships track the first valid private message for each bot independently. A group interaction leaves this flag unchanged. A private command or first contact while welcome is disabled consumes the flag. First-contact and group welcome text requires both the global welcome module and the bot's welcome setting. If either is off, `/start` still offers available navigation. An empty private menu gives a notice and an empty group menu sends nothing. Updating public user and group profiles continues independently of welcome text. A service-message sender is counted once, and the other new members have no personal message-count increment. Service updates do not create speaking membership.

Message effects and pending replies commit together. A database receipt covers the local bot, Telegram bot identity and update ID for 48 hours. A reply is removed from pending state when Telegram confirms delivery or explicitly rejects it with HTTP/API `400` or `403`. Other failures leave the reply pending, hold the polling offset at the unprocessed update, and allow the worker to resume the unsent portion after retry or restart. A timeout or crash after Telegram accepts a reply can cause that reply to be sent again. Retries use the saved reply and its existing callback identifiers. Reconfirming the same shop quote by clicking either reply uses the same order idempotency key. Receipt cleanup runs when the bot receives updates again. Completed receipts contain no chat payload.

For SQLite only, a transient busy or locked result when confirming a sent or rejected reply or releasing its lease can trigger up to five local write retries. Confirmation and keyboard state commit together. Backoff stops scheduling further retries after half a second, independently of the database driver's own wait time. Each attempt checks the same lease owner. The retry loop never calls Telegram or repeats a business action. Persistent errors propagate to the poller and the normal replay and lease expiry rules still apply.

The poller subscribes to messages, callback queries and business connection changes. It adds business messages when the `private_notices` module is enabled. Module callbacks share the update receipt and pending reply mechanism. The worker acknowledges recognized clicks separately. A failed acknowledgement leaves the committed operation and pending reply available for normal delivery. Group clicks for private modules return a private-chat prompt without querying monitoring data or creating a clone.

After migrations, the local launcher schedules the same workers as the managed and standalone supervisors. The polling module and enabled bot records control polling. The former opt-in flags do not select workers. Each process rechecks its assigned modules, credentials, task ownership and current receiver authorization.

The launcher uses a host-local Unix process lock keyed by the absolute SQLite path or the MySQL endpoint and schema. A second launcher on the same host using the same database logs the contention once and waits to take over when the current holder exits. A direct `run_bot` invocation runs outside that lock. Use one launch method for a given database.

Each continuous poller obtains its public bot identity with `getMe` and logs successful startup at INFO after its first successful `getUpdates` response, including an empty batch. That line shows the bot's database ID, Telegram display name, username when available, and Telegram bot ID. The public bot ID identifies the update stream for deduplication. Failed identity queries or polls are retried with the existing delay. This startup check applies to continuous mode.

Continuous pollers also refresh the saved profile about every five minutes between polls. If a refresh fails, the worker retains the last saved profile and retries separately from message polling. A response for a removed or stopped bot or for an old token is discarded. If another row already owns the returned Telegram ID, both rows keep their current profile and the worker records a limited warning. Profile sync keeps the local label and configuration timestamp. Stopped bots keep the last saved profile, and single-batch polling does not fetch a profile.

The transport can derive the public bot ID from a valid numeric token prefix for single-batch polling. A successfully validated `getMe` response updates that ID on the transport. Every successful `getUpdates` request acknowledges the offset it was sent, including when the batch is empty. The poller then clears the acknowledged offset and advances it for each successfully handled update in the new batch.

The default informational output includes stop requests, completed worker stops, and a timestamped message-processing line with the bot's database ID, any registered command, delivery count and duration. In structured mode this line uses the event identifier `bot.message_processed`. The Chinese summary identifies the chat type, public sender name, username and Telegram user ID when available, and the command, message type or recognized button. Messages sent as a chat use that sender's display name in place of the anonymous user. Logs omit credentials, message bodies, media identifiers, callback payloads and chat IDs. With the launcher, this output shares the Django and Vite console. Add `--debug`, or use `--verbosity 2` with `run_bot`, for polling and batch timing, including empty results.

`python manage.py monitor_tron` requires the `tron` module. Each pass reads `tron_monitor_enabled`, `tron_poll_interval`, `tron_api_url` and the effective database or environment keys. The current client retains key rotation and rate limits while its configuration is unchanged. The continuous command waits at the current interval while monitoring is disabled or keys are missing and resumes when configured. If the TRON module is disabled after startup, a running standalone monitor reports `waiting` with reason `module_disabled` and resumes sampling when the module resumes. A single pass rejects an inactive module. A pass already in progress can finish. Eligible addresses require initialized Redis for resource sampling. A storage failure stops that batch and the continuous command waits for the next pass. With `--once`, disabled monitoring, missing keys or a global storage failure result in a command error. Individual provider failures remain isolated per address. A shared rate limit stops batch polling and preserves the interrupted and unqueried addresses, including their timestamps. Manual checks still record the error. Polling orders never-checked addresses first and then the oldest check time. Ordinary errors count as checks so one failing address cannot consume each round’s quota. A temporary database failure causes the continuous command to close its failed connection and retry in 15 seconds. A single pass reports a command error.

The local launcher also starts `monitor_tron --local-launcher` when the TRON module is enabled. On Unix, manual and launcher-managed continuous sampling on the same host share a per-database lock independent of the scanner. A waiting process takes over on release. Shutdown interrupts the wait and stops scheduling further addresses. Managed Docker and one-shot checks do not take this local lock. The first valid sample is silent. A later qualifying change goes to the subscriber's private chat via the separately enabled delivery worker.

`python manage.py scan_tron_blocks` is an independent read-only scanner. It requires the `tron` module, the same API key configuration, and initialized Redis. A continuous command that has started pauses when the TRON module is disabled, closes its recharge worker and provider, and reloads configuration when the module resumes. Starting the scanner against a disabled module fails before contacting a node. Only transactions with an explicit all-`SUCCESS` result are parsed. It stores matching TRX/TRC20 USDT transfers and records direct TRC10 transfers, standard TRC20 approval calls, account-permission updates and [USDT freeze alerts](#usdt-freeze-alerts) for enabled addresses. Transfers are idempotent by `tx_id` and `event_index`. Chain alerts are idempotent by monitored address, alert type, `tx_id`, and `event_index`. The default TRC20 USDT contract is `TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t`, and `TRON_USDT_CONTRACT` overrides it for ordinary transfer monitoring. Shop receipt matching always uses the standard mainnet contract and native TRX. A transfer matching both paths produces a single event. Each subscription can enqueue at most one notice for the same source event. The scanner performs no signing, transfer, payment or authorization execution.

The scanner inspects each contract in transaction order and uses its original index. A partial tip, invalid TRX parameters or incomplete transfer or approval data triggers a read by height. A confirmed empty contract call can be valid. Invalid TRX parameters or a truncated known USDT transfer or approval in the numbered block hold the cursor for retry, as do invalid block envelopes and failed writes. Unsupported contracts are ignored individually. The block result's `matched` count includes transfers matched through either ordinary address monitoring or shop receipt collection. Only the subscription route enqueues Telegram transfer notices.

Continuous scanning recycles obsolete database connections between passes. Each pass samples the chain tip and sets the target to `latest - confirmations`, with `--confirmations` defaulting to zero. The first pass without a saved cursor stores the target as its starting height, even with open orders. A continuous pass processes at most `--fetch-workers` eligible blocks before sampling the tip again. The next pass starts immediately after a successful batch. The scanner waits three seconds after a pass without a commit, including when another worker advances the cursor during a fetch.

Every pass, including `--once`, retries and supervised restarts, computes the eligible backlog as `target - next_block + 1`. A nonpositive count means there is nothing to scan. For 1 to 50 blocks the scanner starts at `next_block`. For 51 or more it fetches only `target` and skips all pending heights below it, even with outstanding orders. Ordinary scanning never backfills subscription notices or shop receipt observations for skipped heights. [Automatic recharge checks](#automatic-recharge-checks) still process already queued transfers.

The block's events and cursor advance commit atomically in Redis after the scanner verifies the saved cursor still matches the one used to select the height. Failed fetches, invalid blocks and confirmed write failures leave the saved cursor in place. If the commit outcome is unknown, the scanner rereads the persisted cursor and rechecks the limit against a fresh target.

The main scanner accepts gzip and uncompressed block responses. It rejects corrupt gzip data and decompressed responses over 16 MiB. When a selected height equals the sampled tip, it can reuse the `POST /wallet/getnowblock` response within that pass if the block has a valid timestamp and a complete, nonempty transaction list. It uses `POST /wallet/getblockbynum` for other heights and for tips with missing or incomplete transaction data. A by-height response with incomplete transaction records aborts the block. The solidified recharge sweep reads its own blocks independently.

In both modes, `--fetch-workers` limits concurrent block requests to 1–4 (default 4). The scanner commits each block in height order even if responses arrive out of order. `--once` keeps its initial target fixed across batches. Only `--once` applies `--batch-size` to limit total commits for the invocation. On a fetch or commit failure or during shutdown, the scanner discards uncommitted prefetch results and rechecks the backlog against the persisted cursor on its next pass.

Zero-confirmation scans can observe blocks before they are solidified and do not reconcile chain reorganizations. New recharge orders require independent solidified payment evidence before credit. Historical claims retain manual approval. On a rate limit, the continuous scanner retains the client and waits before sampling the tip again. `--once` reports a command error.

The local launcher starts a continuous scanner when the `tron` module is enabled. A missing API key or other scan failure prompts a retry with fresh configuration after 15 seconds. On a scan failure, previously committed blocks remain complete and the next pass uses the stored cursor to recompute the backlog. The child releases its per-database process lock on shutdown. Use a single continuous launch method for a given SQLite database. Managed and local supervisors reevaluate the TRON module during operation. Check the scanner and verification loops in the runtime report. The local launcher and worker commands default to Chinese console labels. Set `BOT_RUNTIME_LOG_FORMAT=structured` for structured event identifiers and fields.

The scanner ignores the legacy `BOT_TRON_SCAN_RESUME_ONLY` environment variable, including when an older [managed supervisor](managed-deployment.md) sets it after a worker exits.

With `REDIS_URL` configured, the local launcher warms the address cache after migrations. The managed Docker supervisor warms it before starting background workers when the selected release provides `warm_tron_address_cache`. The warmup command replaces the snapshot even when the list is empty and can run independently of TRON monitoring. The `tron_addresses` cache alias stores a JSON array of Base58 address strings for 60 seconds at `<prefix>:1:tron:monitored-addresses`. It includes enabled addresses that are managed by an administrator or have an active transfer or resource subscription. Each database should use its own `REDIS_CACHE_KEY_PREFIX`. Redis uses 250 ms connection and socket timeouts.

The continuous scanner checks for the address cache key before each pass and rebuilds it on a miss. The eligibility check always uses current SQL address and subscription configuration. Cache failures do not affect the separately configured durable store.

`python manage.py deliver_tron_notifications` requires the `telegram` and `tron` modules and initialized Redis. It supports a bounded `--once` pass, verifies the bot identity, and claims due Redis notices with a 90-second lease. Before delivery it rechecks the current SQL subscription and address. A stopped bot keeps notices pending. A paused subscription or disabled address cancels notices when the worker rechecks them. Telegram `400/403` ends delivery of the notice. `401` delays that bot for 300 seconds, and `429` uses `retry_after`. Bot backoff and notification state are updated in Redis. Concurrent identity failures for a current token merge the latest deadline after the lease and subscription are rechecked. A shorter response cannot end a longer delay or consume a retry attempt. Timeouts and server failures use bounded backoff with up to five attempts. A timeout or crash after Telegram accepts the message can cause a duplicate on retry. Managed Docker images containing the updated supervisor schedule the sender when both modules are enabled and the selected release provides the command.

After Redis confirms a notice as sent, the worker writes one `tron.delivery_sent` line to stdout before the unchanged `tron.delivery_batch_finished` summary. It includes `bot_id`, `notification_id`, `recipient` and `notice_event`. The recipient uses the bot's public member profile, with a local user number when no name or username is available. Event labels reflect the delivered sections after subscription checks. Legacy messages use fixed category labels. Logs omit private chat IDs, message bodies, remarks, amounts, addresses and transaction hashes.

The worker reserves an attempt before sending. A confirmed bot-wide throttle or credential rejection restores that attempt to the notice's budget. After committing a failure state for the current lease, the command logs the local bot and notice IDs, the outcome, the exception type and any known HTTP status. Identity lookup failures use `tron.delivery_identity_failed` and send failures use `tron.delivery_send_failed`. Send failures also include `recipient` and `notice_event`. Repeated identity failures and send retry warnings are rate-limited.

The scan and delivery commands surface fixed Redis diagnostics for connection configuration, service availability, permissions, initialization and unconfirmed commits. They omit connection URIs and raw error text. If the Redis connection drops at commit and the revision cannot be checked, the worker reports an unconfirmed commit. It resumes from persisted state on the next pass.

## 员工与权限管理

所有员工接口要求 `staff.manage` 能力和生效的 `staff` 模块。`GET /api/staff/` 返回后台员工分页列表。分页对象有两个独立的布尔字段。

- `has_active_superuser` 反映全库中是否存在已启用且用户名非空的员工超级管理员，不受搜索或分页影响。客户端仅在本机开发身份收到明确的 `false` 时提示创建首个超级管理员。旧接口缺失该字段时不推断账号状态。
- `can_manage_subscription_grants` 表示当前操作者能否授予或撤销全局订阅资金权限。只有已登录、已启用的具名员工超级管理员具备此权限。

员工记录的 `is_superuser` 只读，独立于普通角色。首个账号由部署者在同一数据库执行 `uv run --locked python manage.py createsuperuser` 创建。修改节点及通知参数仍需具名员工超级管理员。

| 请求 | 行为 |
| --- | --- |
| `POST /api/staff/` | 创建员工，必填 `username` 和至少 10 个字符的 `password`。可提交 `name`、`email`、`is_active`、`roles` 和独立资金授权。 |
| `GET /api/staff/{id}/` | 查看员工资料。密码只写，不回显。 |
| `PATCH /api/staff/{id}/`、`PUT /api/staff/{id}/` | 更新员工资料、启用状态、普通角色、密码或独立资金授权。完整更新还需提交 `username`。 |
| `DELETE /api/staff/{id}/` | 停用并保留历史，成功返回 `204`。停用当前登录账号或最后一名启用的员工超级管理员返回 `400`。 |

`roles` 只接受 `Bot 只读`、`Bot 运营` 和 `Bot 商城审核`。更新此数组保留独立授权及其他组。单独的 `can_resolve_subscriptions` 必须为 JSON 布尔值。传 `true` 授权已启用的具名普通员工处理所有机器人的[订阅资金待办](#订阅资金待办)，传 `false` 撤权，省略时保留原授权。具名员工超级管理员自带该能力，对其写入该字段返回 `400`。本机免登录身份不能提交该字段，也不能修改或停用超级管理员、已获该授权的员工，违反时返回 `403`。

员工行中的 `can_resolve_subscriptions` 仅表示是否加入 `Bot 订阅资金处理` 组。此组须具有 `telegram_tron_bot_subscription_resolver` 权限标记才会授予能力。当前登录者的实际权限以 `GET /api/backoffice/session/` 中的 `commerce.subscriptions.resolve` 为准。停用后不能行使权限，但仍保留组成员关系。需要永久撤权时一并提交 `{"is_active":false,"can_resolve_subscriptions":false}`。

具名操作者的员工变更、授权和 Django Admin 审计记录在同一事务提交。数据库写入结果无法确认时返回 `503`，先刷新员工及权限后再决定是否重试。
