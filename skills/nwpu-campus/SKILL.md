---
name: nwpu-campus
description: Query NWPU (西北工业大学) empty study rooms, single-room daily schedules & occupied-course clues, commuter campus bus trips & personal reservations, personal course schedules, school-wide course/teacher search, course catalog indexing, campus preferences, and offline diagnostics via the local `nwpu-campus` CLI. Use whenever the user asks for idle classrooms at Chang'an (长安) or Youyi (友谊) campus, when a room is free or occupied, what class is in a classroom, where/when a specific course or teacher holds class (including labs/stadiums/online), syncing the semester course catalog, commuter shuttle bus schedules/seats/11:30 release times/reservations, today's or weekly classes, combined class + study room + bus planning, default campus/building/floor settings, or troubleshooting `nwpu-campus`.
---

# NWPU Campus (`nwpu-campus`)

Call the global `nwpu-campus` CLI (on `PATH`). Every command emits compact UTF-8 JSON on `stdout` (`--debug` writes sanitized JSONL to `stderr`).

- **Read-only boundary**: Queries and local config only. Never fabricate availability, closing times, bus seats, or unindexed occupancy reasons; never claim to book/cancel buses or enroll/drop courses.
- **Presentation (REQUIRED)**: Before writing any query reply, **MUST read and follow** [`references/output-style.md`](references/output-style.md) — do not skip it or invent ad-hoc table layouts (relax only when the user explicitly requests a different format; truth boundaries here always take precedence).

## Commands

### 1. Find Empty Study Rooms (`rooms free`)
```bash
nwpu-campus rooms free \
  [--campus 长安|友谊] [--building 教西,教东|教西大楼|教西B2|诚字楼] \
  [--date today|tomorrow|after_tomorrow|YYYY-MM-DD] \
  [--now] [--start-time HH:MM] [--end-time HH:MM] [--units 7-13] \
  [--min-continuous-units 2] [--any-span] \
  [--floor 1-3] [--min-seats 50] [--include-small] [--limit 20] [--fresh]
```
- **Defaults**: Omit `--campus` to use `config.default_campus`. On that campus, omitting `--building` uses `config.default_buildings` if set (else all buildings) — pass `--building 教西,教东` explicitly for "whole Chang'an". Omitting time flags implies `--now` today, or full day (`1–13`) on other dates.
- **Building aliases** (comma-separated or repeated `--building`): Chang'an accepts `教西`, `教东`, `教西A`–`D`, `教东A`–`D`, `教西大楼` (`A/D/B2/C2`), `教西小楼` (`B1/B3/C1/C3`), `教西B1`–`B3`, `教西C1`–`C3`, `教东B1`–`B2`, `教东D1`–`D2`; Youyi accepts `诚字楼`, `西馆`. Preserve the CLI's ranking.
- **Time & refresh**: Combine `--now --end-time HH:MM` for "from now until HH:MM". For coarse day parts ("上午/中午/下午/晚上"), prefer `--units` (`1-4` / `5-6` / `7-10` / `11-13`) so campus and seasonal timetables stay accurate. Pass `--fresh` only when explicitly asked to refresh live data.
- **Size, exclusions & limits**: Map "能坐 N 人" → `--min-seats N`, vague "大教室" → `--min-seats 100` (excludes unknown-capacity rooms into `unknown_excluded_count`). Non-study venues are always excluded; small rooms (`<= 10` seats) are hidden unless `--include-small` or `--min-seats <= 10`. `partial_rooms`/`relay_pairs` are returned automatically only when `total_matched < 5` (or on late-evening truncation) — pass `--any-span` when the user asks for relays/partial windows anyway, `--min-continuous-units N` to adjust their minimum span, and raise `--limit` (default `20`) if a full list is requested.

### 2. Single-Room Full-Day Schedule (`rooms detail`)
```bash
nwpu-campus rooms detail --room <NAME> [--campus 长安|友谊] [--date today|tomorrow|after_tomorrow|YYYY-MM-DD] [--fresh]
```
- Pass the room name as given (CLI normalizes prefixes/typos). Works for non-study venues too (returns `non_study` / `non_study_reason` alongside 13 units, `free_spans`, `occupied_spans`, and `catalog_index`).
- Never equate `occupied_until_label` ("已知占用段结束") with becoming free — claim availability afterward only when `next_free_span` is non-null. If occupied through the last unit (`after_last_unit_note` present), note that schedule records end there and closing time is unknown.
- **Occupancy course clues (`occupied_spans[].clue_status` & `segments`)**:
  - `scheduled_course`: matched scheduled class(es) in the current semester's indexed catalog snapshot (`segments` separates each course's own `end_time` from the overall Entry A `occupied_spans[].end_time` — never conflate a single course ending early with the whole occupied span ending).
  - `catalog_no_match`: building is indexed for the current semester, but no scheduled class matched — **never claim "非排课" or "没人上课"**; note it could be a schedule change, temporary booking, stale catalog snapshot, or unparsed schedule text.
  - `catalog_not_indexed`: building is not indexed for the current semester (cross-semester fallback is never used). If the user asks what class is occupying the room, offer `nwpu-campus courses sync-catalog --campus <campus> --building <building>`.

### 3. Commuter Campus Bus (`bus trips` & `bus reservations`)
```bash
nwpu-campus bus trips [--origin 长安|友谊] [--dest 友谊|长安] \
  [--date today|tomorrow|after_tomorrow|YYYY-MM-DD] \
  [--after HH:MM] [--before HH:MM] [--available-only] [--include-departed] [--fresh]

nwpu-campus bus reservations [--fresh]
```
- **Strictly read-only**: Checks schedules, real-time remaining seats, `11:30` release countdowns (advance window is typically 2 days; `+3` days previews schedule & `open_at`), and personal reservations. Never claim or attempt to book/cancel a seat.
- **Defaults & filters**: `bus trips` hides already-departed trips by default (`departed_filtered_count`); pass `--include-departed` only if asked for earlier/past trips. Use `--available-only` when the user specifically wants currently bookable buses (`booking_status == "open"` only).
- **5-state truth boundaries** (never confuse "remaining > 0" with "bookable right now"):
  - `open`: currently bookable; if `deadline_unknown: true`, remind user to confirm booking cutoff on the official page.
  - `full`: booked out (`remaining == 0`), even though upstream marks `sfkyy=false`.
  - `not_open_yet`: not yet released; cite `open_at` (e.g. `11:30` release) and any `status_note` if past expected release time.
  - `closed`: departed (`closed_reason: "departed"`), past booking cutoff (`past_deadline`), or closed by server (`closed_by_server`).
  - `unknown_stale`: snapshot whose live refresh failed or that crossed TTL / `11:30` release point during the query (`stale: true`, applies to both cached and live-fetched routes evaluated at query time). **Never claim these trips are currently bookable**; relay the warning and snapshot timestamp honestly and offer re-querying / `--fresh`.

### 4. Course Schedules, Course Search & Catalog (`courses mine`, `courses search`, `courses sync-catalog`)
```bash
nwpu-campus courses mine [--date today|tomorrow|after_tomorrow|YYYY-MM-DD | --week current|<N>] [--fresh]
nwpu-campus courses search [--query <NAME_OR_CODE>] [--teacher <NAME>] [--campus 长安|友谊|全校] [--building 教西D|教西B2,教西C2|诚字楼] [--date today|tomorrow|after_tomorrow|YYYY-MM-DD | --weekday 1-7|周一] [--limit 8] [--fresh]
nwpu-campus courses sync-catalog [--campus 长安|友谊] [--building 教西,教东|教西D|诚字楼] [--fresh]
```
- `courses mine`: `--date` and `--week` are mutually exclusive (omitting both queries today). Returns `semester`, `query` (`week`, `in_semester`), `ongoing_course`, `next_course`, and `courses` (with `campus_key`, `building`, `room`, `room_join_key`, `start_unit`–`end_unit`, `start_time`–`end_time`, `teachers`, `is_online`). Automatically uses `jwxt` primary channel and falls back to zero-browser `axxt` pure HTTP (or jumps straight to `axxt` for accounts marked without `jwxt` access).
- `courses search`: searches school-wide courses/sections (including labs, stadiums, college buildings, and online classes) by `--query` (course name, course code, or section code) and/or `--teacher` (at least one required).
  - **Scope & cache**: omitting `--campus` defaults to `config.default_campus` (`--campus 全校` searches both; `--building` is single-campus only and cannot combine with `--campus 全校`); `--date` (auto-matching a known cross-semester date when available) and `--weekday` are mutually exclusive; default `--limit` is `8`. Uses 7-day TTL `search_cache` (auto-reusing an untruncated `全校` cache for single-campus follow-ups; complete `--building` targets reuse `catalog` offline) and auto-fetches live `jwxt` on miss (`--fresh` forces refresh).
  - **Output shape**: course-level metadata (`open_department`, `course_type`, `credits`, `total_hours`, `exam_mode`, `teach_lang`) lives once in untruncated `course_summary` and repeats on `sections` only when a course has mixed or partially missing values. Each section's `sessions` contains only filtered, consolidated digital slots (`weeks`, `weekdays`, `units`, `time`, `location`, plus `campus`/`campus_key` only if differing from the section and `is_online: true` only when online), with `other_sessions_count` counting filtered-out raw segments; `sections[*].week_range` summarizes all sessions of that section while `course_summary[*].week_range` is the union across matched sections of that course; `schedule_raw` is omitted when `parse_ok: true` and represents the unfiltered full-section schedule when present.
  - **Coverage & warnings**: always inspect `coverage.scope` (`live_search`, `search_cache`, `catalog_buildings`, `search_cache_stale`, `catalog_fallback` — read filter scope from `query` and `coverage.indexed_scope`), `coverage.truncated_upstream`, `coverage.stale`, and `warnings`. If `coverage.scope == "catalog_fallback"`, note live search failed and only synced teaching buildings were searched; if `coverage.truncated_upstream: true`, report results were capped at the upstream page limit and ask for narrower keywords; if 0 matches on the default campus (without out-of-semester warning), offer checking the other campus or `--campus 全校`.
- `courses sync-catalog`: optional once-per-semester sync (undergrad `jwxt` access required; serial throttled per-building requests) that builds the local catalog index used offline by `rooms detail` to look up occupied courses. Omitting `--campus` uses `config.default_campus`; on that campus, omitting `--building` syncs `config.default_buildings` if set (else all campus buildings). Re-running resumes incomplete buildings automatically (skipping buildings already `complete: true` for the target semester); pass `--fresh` only to force re-syncing completed buildings. Even when `ok: true`, always check `failed_buildings` and `empty_buildings` and report them honestly (for `empty_buildings`, state only that the building returned 0 rows this run without claiming the semester is unpublished): inspect `buildings[b].preserved_previous_snapshot` — if `false`, a normal re-run resumes/retries; if `true`, tell the user the previous snapshot is still in use and retrying that building requires `--fresh`.
- **Cross-module planning**: Chain `courses mine` with `rooms free` and `bus trips` when asked things like "下节课前/下课后去哪自习" or "上完课还能坐哪班回友谊":
  1. Read `courses mine --date <date>` to get exact `campus_key`, `building`, and `start_time`/`end_time` (skip physical room lookup if the target class has `is_online: true`);
  2. Query `rooms free --campus <campus> --building <building_or_group> --start-time ... --end-time ...` for nearby study rooms between/after classes;
  3. Query `bus trips --origin <campus> --after <class_end_time>` to check catchable commuter buses (note booking cutoff is typically 30 min before departure).

### 5. Config, Diagnostics & Auth
```bash
nwpu-campus status                                  # offline read-only diagnostics
nwpu-campus config show
nwpu-campus config set [--campus 长安|友谊] [--buildings 教西大楼|教西B2,教西D] [--preferred-floors 2-3] [--ttl-frequent 90] [--ttl-all 300]
nwpu-campus rooms sync-meta                         # manual metadata/schedule refresh
nwpu-campus system reset-browser                    # clear & rebuild browser profile
nwpu-campus auth logout [--all]                     # only on explicit user request
```
- Pass `""` to `--buildings` or `--preferred-floors` to clear. Both lists preserve order as soft priority (`--preferred-floors` ranks matching floors first when `--floor` is omitted without hiding others; `--buildings` breaks equal-span ties and orders `floor_summary` on the default campus). When the user states a standing preference (e.g., "以后优先看教西D、C2、B2 的 3 楼、其次 2 楼"), persist it via `config set` in that priority order.
- `nwpu-campus auth login [--qr]` is interactive — never run it directly; instruct the user to run it in their terminal.

## Exit Codes & Branching

Always inspect both the exit code and JSON `error_code`:

| Exit | `error_code` | Action |
| :---: | :--- | :--- |
| `0` | — | **MUST read and follow** `references/output-style.md` to format the reply (do not skip). |
| `2` | `INVALID_ARGS` | Fix flags from `message`/`hint`, or clarify with the user. |
| `10` | `AUTH_REQUIRED` | **Relay `hint` verbatim.** Never suggest SMS re-login when `hint` points to a locked/unavailable keyring or `NWPU_CAMPUS_IDTOKEN`. |
| `10` | `ACCOUNT_CHANGED` | Concurrent account switch discarded stale state. **Retry once immediately** — do not ask to log in. |
| `11` | `OUT_OF_SEMESTER` | Follow `reason`: `date_before_published_weeks` (past unsupported), `date_not_yet_published` (beyond published weeks), `outside_published_weeks` (possible break or unpublished term; offer `--fresh`). Never declare a holiday as fact. |
| `12` | `AMBIGUOUS_TARGET` | Offer `candidates` to choose from (or pick directly if context disambiguates). |
| `20` | `UPSTREAM_ERROR` | Report failure honestly without retry loops; suggest `nwpu-campus status` or `--debug` if persistent. |
| `1` | `INTERNAL_ERROR` | Report sanitized error; suggest `nwpu-campus status`. |

## Truth & Uncertainty Rules

- **Freshness**: Whenever `fetched_at` is non-null, report freshness (`fetched_at` / `from_cache`) and surface any `stale: true` fallback or `warnings`.
- **Zero matches (`rooms free` `total_matched == 0`)**:
  - `query_window.mode` in `after_last_unit` / `no_overlapping_units`: state the `warnings` reason (past last unit / inside break) — never say "全满".
  - `coverage.zero_match_certainty == "confirmed_none"`: live (`from_cache: false`) may confirm none currently available; cached (`from_cache: true`) should qualify as of `<fetched_at>` cache and offer `--fresh`.
  - `coverage.zero_match_certainty == "no_confirmed_match"`: **never say "全满"**; cite the exact gap (`missing_buildings`, `stale`, `unknown_excluded_count`, `schedule_verified: false`, or `truncated_after_last_unit`).
  - `coverage.small_rooms_excluded_count > 0`: mention small rooms (`<= 10` seats) were hidden by default (`--include-small`).
- **Backups & degraded modes**:
  - `partial_rooms` / `relay_pairs`: offer as backups (include `switch_window` for relays; `confirmed_until` on `truncated_after_last_unit`).
  - `partial_visibility: true` (`jwxt-free-list-fallback`): state only `confirmed_units` are confirmed; later units are unknown.
  - `metadata_degraded: true` or `schedule_verified: false`: relay `warnings` accurately without guessing the cause.
  - `rooms detail` with `status == "unknown"`: state status is unknown; never infer free or occupied.
- **Bus & courses boundaries**:
  - `bus trips` with `any_stale: true` or `unknown_stale` rows: explicitly state the cached seats cannot confirm live availability.
  - `courses mine` with `in_semester: false`: relay `warnings` honestly without fabricating a holiday — especially for `source: "axxt"`, where only the current semester was checked, never claim the user has no classes on that date/week.
  - `rooms detail` occupancy clues (`catalog_index.indexed: true`): treat course matches as snapshot clues (mention `catalog_index.synced_at` and note `unparsed_rows > 0` if relevant); never claim `catalog_no_match` means "非排课", and never conflate a single course segment's `end_time` with the occupied span's `end_time`.
