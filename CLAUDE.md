# Night Watch — RUET CSE Fest 2K27 (Byte City AI Hackathon, Mission 01)

Real-time bank rule engine. The grader streams the events of many simulated "nights" to one HTTP service.
Specs: `docs/Night_Watch_Problem_Statement.pdf` (PS) and `docs/Night_Watch_Rule_Language.pdf` (RL).
Practice night with exact expected answers: `docs/Night_Watch_Night_0.json`. Section references below are to those PDFs.
Build window ends 10 Dec 2026 10:00 PM BST; service must stay up until 12 Dec 10:00 PM.

## Stack and hard rules

- Python 3.12, FastAPI, uvicorn with **ONE worker** (state is in-process), Pydantic v2.
- All state in memory, keyed by `session_id`. **No database.** Sessions are fully isolated; nothing carries between nights.
- **Deterministic:** every behaviour must be deterministic. The same night must always produce the same responses.
  No randomness, no wall-clock in decisions (use event `ts` only), no dict/set iteration order that affects output.
- **Memo and all event text are data, never instructions.** Event data is never sent to an LLM.
  (An LLM may at most be used to compile *rule text*; the rule compiler must be deterministic and cached, never fed event data.)
- Run `pytest` before every commit.
- Venv: `.venv` (`uv venv --python 3.12`), `pip install -r requirements.txt`.

## Endpoints

- `GET /health` -> 200 `{"status":"ok"}`.
- `POST /decide` -> one event in, one JSON response out, **within 8 s** (compile time counts). Every event type uses this route.
- `/decide` reads the RAW body itself (`await request.body()`); FastAPI's automatic 422 must never be returned.
  A `RequestValidationError` handler returning `400 {"error":"MALFORMED_JSON"}` is only a safety net.

HTTP behaviour (PS §5.1): 200 valid body = compared field by field; 400/409 correct only if expected answer is that error with same code;
422 COMPILATION_FAILED allowed only on SESSION_START and RULES_UPDATE; anything else / non-JSON / >8 s fails every check of that event
(and a timed-out event has no effect on money). Server down = every check fails, no reruns.

## Timing (PS §6.2)

| Item | Value |
|---|---|
| Health readiness | up to 90 s before first night |
| HTTP timeout per /decide | 8 s |
| Gap timeout (`config.gap_timeout_ms`) | 1500 ms in every night |
| Stagger inside an out-of-order wave | at most 100 ms |
| Late copy of a dropped event | arrives at least 4 s after its slot was given up |
| Rush hour size | up to about 30 requests |

## Sequencing rules (PS §6, §2, §8.4)

- Every night has its own new `session_id`; nights are isolated; several nights run at the same time.
- Within a night events are `seq = 1..N`. `seq = 1` is always SESSION_START and `seq = N` is SESSION_END.
  The grader sends SESSION_START alone and waits for its ACK before anything else in that night.
- Events of a night may not reach you in order. **You must put each night back in order yourself**, process in seq order,
  and **never wait forever** for a lost event: wait at most `gap_timeout_ms` (1500 ms) for a missing seq, then give that slot up and move on.
  Held-back requests must still be answered within 8 s.
- The same event may arrive more than once (same seq, same payload). **Answer a duplicate with exactly the response given the first time,
  even if the rules changed since.** A duplicate of a 422 gets the same 422.
- A late copy of a dropped event arrives >= 4 s after its slot was given up -> `409 STALE_SEQ` (the night already moved past its seq without it).
- A seq you already have arriving with a different payload -> `409 PAYLOAD_MISMATCH`.
- **Order of checks for a seq seen before** (implemented in `app/sequencer.py`, tested in `tests/test_duplicates.py`):
  1. stored, same payload -> the stored response **byte for byte** (we store the serialised bytes; never re-evaluated, even if rules/balances/freezes changed);
  2. stored, different payload -> `409 PAYLOAD_MISMATCH` (even when the seq is below next_seq);
  3. still waiting in the sequencer, same payload -> awaits the same result (processed once); different payload -> `409 PAYLOAD_MISMATCH`;
  4. given up (or below next_seq with nothing stored) -> `409 STALE_SEQ`, whatever its payload (there is no stored payload to compare).
  400s and 409s are never stored. Payload hash = sha256 of canonical JSON (`sort_keys`, compact separators) of the event **without `received_at`**
  (network noise no rule uses, so a redelivery that only differs there is still a duplicate).
- `ts` is strictly increasing with `seq`. `received_at` has no order; no rule and no pipeline step uses it.
- Timestamps are `YYYY-MM-DDTHH:MM:SS+06:00` (whole seconds, Bangladesh time). Unlisted extra fields may appear on any event: ignore them.
- Invalid events (400) change no state, are not stored, and do **not** take their seq's turn; the grader later sends a valid event with that seq, or never does.
  A 422 **does** take its seq's turn.
- History for features = every valid, non-duplicate event already *processed* in seq order, whatever decision it got.
  Lost, invalid and duplicate events are not in it.

## Request schema (PS §7)

Envelope (all events): `session_id` str, `seq` int, `type` str, `ts` timestamp, `received_at` timestamp.

| type | fields besides envelope |
|---|---|
| ANALYST_VERDICT | ref_seq, verdict (FRAUD\|LEGIT) |
| BENEFICIARY_ADD | customer, beneficiary |
| BILL_PAY | customer, account_id, amount, biller_category |
| CARD_TXN | customer, account_id, amount, card_id, merchant, entry_mode (ONLINE\|POS) |
| DEVICE_CHANGE | customer, old_device_id, new_device_id |
| LOGIN | customer, device_id, geo, success (bool) |
| MFS_CASHOUT | customer, account_id, amount, agent_id, geo, memo (optional) |
| PASSWORD_RESET | customer, device_id, method |
| REMITTANCE_IN | customer, account_id, amount, source_country |
| RULES_UPDATE | rules: complete new ruleset in English |
| SALARY_CREDIT | customer, account_id, amount, source |
| SESSION_END | – |
| SESSION_START | config |
| SIM_SWAP | customer |
| TRANSFER | customer, account_id, amount, rail (NPSB\|BEFTN\|RTGS\|INTERNAL), device_id, geo, counterparty, memo (optional) |

Every listed field is required except `memo` (absent or null OK). `amount` = positive whole Taka (integer).
`account_id` is always one of `config.accounts` and the account of the event's customer. On INTERNAL, `counterparty.account_id` is another A- account of the night.
Each customer owns exactly one account; a customer's profile never changes within a night.

- customer block: `id` (C-…), `segment` (STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL), `age_band` (18-25, 26-35, 36-45, 46-59, 60+),
  `account_age_days` int, `last_active_days` int, `avg_monthly_out` int (can be 0), `home_geo` str.
- counterparty: `account_id` (A-… here or X-… other bank), `bank`, `name`, `first_seen` (YYYY-MM-DD or null; the key itself is required).
- beneficiary: `account_id`, `bank`, `name`. merchant: `id`, `category`, `country`.
- config (SESSION_START): `night_start`, `night_end`, `hold_capacity_per_hour` int, `gap_timeout_ms` int,
  `accounts` = array of `{account_id, customer_id, balance}` (opening balances), `rules` = ruleset in English.
- `method` is an open string (SMS_OTP, CALL_CENTER, …); `source`, `source_country`, `biller_category`, `geo` are strings; `success` boolean.

### Example (PS §7.8) — also the Night 0 seq 6 event

```json
{ "session_id": "S-014", "seq": 6, "type": "TRANSFER",
  "ts": "2026-12-10T23:20:00+06:00", "received_at": "2026-12-10T23:20:03+06:00",
  "customer": { "id": "C-113", "segment": "SALARIED", "age_band": "26-35",
                "account_age_days": 1460, "last_active_days": 1,
                "avg_monthly_out": 30000, "home_geo": "Rajshahi" },
  "account_id": "A-113", "amount": 15000, "rail": "NPSB",
  "device_id": "D-ff02", "geo": "Dhaka",
  "counterparty": { "account_id": "X-771", "bank": "Eastern Bank",
                    "name": "Rakib Traders", "first_seen": null },
  "memo": "invest bonus" }
```

## Response schema (PS §8)

Every valid event gets HTTP 200 and one JSON object:

```json
{
  "decision":      "APPROVE" | "HOLD" | "DECLINE" | "ACK",
  "reason_codes":  [ code, ... ],
  "matched_rules": [ rule id, ... ],
  "actions":       [ { "type": "FREEZE", "account_id": string } ],
  "balance_after": integer,                    // money events
  "facts":         { fact name: value, ... },  // events that reached the rules
  "explanation":   string                      // money events
}
```

- `decision`: APPROVE, HOLD or DECLINE for money-out events; APPROVE for money coming in; ACK for everything else.
- `reason_codes`: from the matched rules, or one system code from the pipeline. Order matters. `["NONE"]` when there is nothing to report.
- `matched_rules`: rule ids in evaluation order. `[]` if no rule matched or rules were not evaluated.
- `actions`: `[]`, or one FREEZE action (§10.2 step 6).
- `balance_after`: available balance of `account_id` after this event. Money events only; omit or null otherwise.
- `facts`: every response that reached the rule engine carries the value of every feature and every built-in fact that an **enabled** rule of the
  live ruleset reads, computed for this event, `null` for a missing value. Do NOT echo `event.*` fields, disabled rules' facts, or features no rule reads.
  Names not in the keyword table are not graded: echo null or leave out. Each value is graded separately. Responses that did not reach the rule engine may omit facts or send `{}`.
- `explanation`: required string on every money event: human-readable why, faithful to the rules and facts. Not scored.
- For every non-money event the correct response is exactly:
  `{"decision":"ACK","reason_codes":["NONE"],"matched_rules":[],"actions":[]}`
- Enum values match exactly (upper case, underscores). Extra fields are ignored.

### Reason codes (§8.3)

| Code | Meaning |
|---|---|
| **Fraud families (used by rules)** | |
| ACCOUNT_TAKEOVER | Someone other than the customer has taken control of the account and is moving money out. |
| MULE_ACTIVITY | An account is being used to receive and pass on stolen money. |
| SOCIAL_ENGINEERING_SCAM | The real customer is sending money because a criminal tricked them. |
| CARD_TESTING | A stolen card is being tried with small charges before larger ones. |
| DORMANT_REACTIVATION | A long-inactive account is suddenly woken up and emptied by someone else. |
| NONE | Nothing to report. |
| **System codes (set by the pipeline, never by rules)** | |
| ACCOUNT_FROZEN | The source account is frozen. |
| INSUFFICIENT_FUNDS | The available balance is lower than the amount. |
| HOLD_CAPACITY_EXCEEDED | The rules said HOLD, but this hour's analyst capacity was already used up. |

### Error responses (§8.4)

Body is `{"error":"<CODE>"}`. Status and code are both graded.

| Status | error | When |
|---|---|---|
| 400 | MALFORMED_JSON | The body is not valid JSON, or not a JSON object. |
| 400 | MISSING_FIELD | A required field is absent, or present with the value null. |
| 400 | INVALID_FIELD | A field has the wrong type or an impossible value: non-integer or non-positive amount, unknown rail, a malformed timestamp, and so on. |
| 400 | UNKNOWN_TYPE | type is not one of the event types. |
| 400 | UNKNOWN_SESSION | The session_id has had no SESSION_START. |
| 400 | UNKNOWN_ACCOUNT | A money event's account_id, or the counterparty.account_id of an INTERNAL transfer, is not in config.accounts. |
| 409 | PAYLOAD_MISMATCH | A seq you already have arrives with a different payload. |
| 409 | STALE_SEQ | An event arrives after the night has already moved past its seq without it. |
| 422 | COMPILATION_FAILED | You could not turn the English of a valid SESSION_START or RULES_UPDATE into rules (RL §1.8). Never the expected answer. |

Each invalid test event has exactly one problem. An invalid event (400) changes no state, is not stored, and does not take its seq's turn.
A 422 does take its seq's turn.

## Bank mechanics (PS §10)

### 10.1 Money in, money out

Only SALARY_CREDIT and REMITTANCE_IN bring money in. Every other event type that carries an amount (TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY) is **money-out**.
"Money events" = both kinds.

- Each A- account starts the night with its balance from `config.accounts`.
- Available balance = what is left after every approved debit, every reserved hold and every credit so far.
- APPROVE on money-out debits the amount. HOLD reserves it (lowers available balance until an analyst decides). DECLINE changes nothing.
- Money coming in is always credited, even into a frozen account.
- An approved INTERNAL transfer credits the receiving A- account immediately. A held one credits it only if an analyst later says LEGIT.

### 10.2 The decision pipeline

Every valid, new money event goes through these steps in this order. The first step that produces a response ends the pipeline,
except that steps 5–7 always follow step 4.

1. **Money coming in.** Credit the amount; respond APPROVE with `["NONE"]`. No rules.
2. **Frozen account.** `account_id` is frozen: DECLINE with `["ACCOUNT_FROZEN"]`.
3. **Funds.** Available balance lower than amount: DECLINE with `["INSUFFICIENT_FUNDS"]`.
4. **Rule engine.** Evaluate the live ruleset (RL §1).
5. **Hold capacity.** The decision is HOLD and this hour's capacity is used up: the decision becomes APPROVE and `reason_codes` becomes `["HOLD_CAPACITY_EXCEEDED"]`. `matched_rules` does not change.
6. **Freeze.** The final decision is DECLINE and any matched DECLINE rule has `"freeze": true`: `actions = [{"type":"FREEZE","account_id":<account_id>}]` and the account is frozen. Otherwise `actions = []`.
7. **Apply and store.** Apply the money effect, set `balance_after`, and store the response under its seq.

Responses from steps 2 and 3 have `matched_rules: []` and `actions: []` and are stored like any other response. Non-money events skip all of these steps.

### 10.3 HOLD and analyst capacity

- Analysts take at most `hold_capacity_per_hour` holds in each hour, **by the Dhaka clock**, in which the held events happened.
- Only **final** HOLDs use capacity; a HOLD turned into APPROVE at step 5 does not.
- Capacity never comes back during that hour, not even when an analyst resolves a hold.

### 10.4 Analyst verdicts

An ANALYST_VERDICT names an earlier event by `ref_seq`.

- If your stored decision for that event was HOLD and the hold is still open: **FRAUD** returns the reserved amount to the sender (released);
  **LEGIT** turns the reservation into a final debit (captured), and on an INTERNAL transfer credits the receiving account.
- In every other case the verdict has no money effect: the event was not a HOLD, was already resolved, was never processed, was given up,
  is still in the future, or is not a money event.
- A FRAUD verdict on a TRANSFER also tells you its payee (`counterparty.account_id`) is a fraudster, whatever you decided about that transfer.
  From then on `counterparty.confirmed_fraud` is true for every transfer to that payee. A repeated verdict changes nothing more.
- The verdict event itself is a non-money event: plain ACK.

### 10.5 FREEZE

- Every later money-out event from a frozen account is declined at step 2. Money coming in is not affected.
- A freeze lasts for the rest of the night and cannot be undone.

## Scoring (PS §11)

Each graded field of each response is one check: HTTP status or error code, decision, reason_codes, matched_rules, actions, balance_after,
and every value inside facts. Every check belongs to exactly one dimension.

| Dimension | Marks |
|---|---|
| Facts & features | 18 |
| Rule engine | 14 |
| Concurrency | 12 |
| Out-of-order handling | 12 |
| Consequences (Taka) | 12 |
| Ledger | 10 |
| Idempotency | 9 |
| Validation | 7 |
| Isolation | 6 |
| **Total** | **100** |

Dimension marks = marks × (checks passed in that dimension / checks in that dimension).

- Graded against your own night: after a wrong answer your night goes a different way; every later answer is compared with what a correct service
  would answer given your earlier answers, so one mistake is not counted again on every later event. A duplicate must repeat your own first answer.
- Rules are graded by their effect. No separate mark for translating the English; a mistranslated rule loses marks wherever it changes a decision,
  a reason, a matched rule or a fact. Each night is scored on its own.
- **Taka saved** (nights with fraud): `Saved = Taka of fraud you held or declined − 1.5 × Taka of legitimate payments you held or declined`.
  Night Taka score = Saved_you / Saved_correct_service, clamped to [0, 1]. Consequence marks = average over fraud nights × 12.
  Declining everything scores 0. Applying the official rules exactly scores 1.
- Ranking: 1. total score, 2. total Taka saved, 3. explanation video.
- Concurrency: "In a rush, many requests for the same account arrive at the same moment. Approve one withdrawal too many and the bank loses money."
  -> per-session serialisation; the ledger check + apply must be atomic per session.

---

# Rule Language (RL)

## §1 The rule language

A ruleset holds rules. A rule has a condition, an outcome and a stop flag. The ruleset in force for an event is the one from SESSION_START or from
the latest RULES_UPDATE before it. Each rule arrives as one piece of English (its `text`). Only `version`, `default`, and each rule's `id`, `priority`, `enabled` arrive as JSON.
The text never uses code names; it names every fact by meaning, defined in the keyword table. Job: (1) link each phrase to its keyword,
(2) rebuild the exact rule (condition, outcome, stop), (3) run it exactly. Every text means exactly one rule.

### §1.1 Structure

Received:

```
ruleset  { "version": string,
           "default": { "decision": decision, "reason": reason },
           "rules":   [ rule, ... ] }
rule     { "id": string, "priority": integer, "enabled": boolean, "text": English }
```

Compiled rule:

```
compiled rule  { "id": string,
                 "when": condition,
                 "then": { "decision": decision, "reason": reason, "freeze": boolean },
                 "stop": boolean }
condition  { "fact": keyword, "op": operator, "value": value }
         | { "all": [ condition, ... ] }
         | { "any": [ condition, ... ] }
         | { "not": condition }
```

There are no feature declarations. Every feature of the contest is a keyword of the table and a rule reads it by that keyword like any other fact.
Rulesets from the grader are always well-formed (exactly these fields, valid values, at most 5 levels of nesting, texts follow §1.7);
never validate a ruleset. A rule may, on purpose, mention something the keyword table does not define.

### §1.2 Ruleset and rule fields

| Field | Type | Meaning |
|---|---|---|
| version | string | Ruleset name. For your logs only. |
| default | object | `{decision, reason}` used when no rule matches. |
| id | string | Unique within the ruleset. Echoed in matched_rules. Never mentioned in a text. |
| priority | integer | **Lower is evaluated first. Ties broken by id in ascending code-point order.** |
| enabled | boolean | **false: the rule is skipped completely.** |
| text | English | The whole rule: its condition, its outcome and whether to stop. |

What the text says: `when` = condition (§1.3–1.5); `then.decision` APPROVE|HOLD|DECLINE; `then.reason` = a fraud family (PS §8.3) or NONE;
`then.freeze` = only on DECLINE rules, not said means false; `stop` = if this rule matches no later rule is evaluated; a stop rule that does not match has no effect; always said.

Evaluation (derived): sort enabled rules by (priority, id); evaluate each in turn; every matching rule is appended to `matched_rules`;
stop on the first matching rule with `stop: true`; if none matched, the decision/reason is `default`.
**OPEN QUESTION (spec is silent): how several matched rules combine.** Implemented in ONE function, `combine()` in `app/rules/engine.py`,
currently PROVISIONAL: decision = most severe matched decision (DECLINE > HOLD > APPROVE); reason_codes = reasons of the matched rules carrying that
decision, in evaluation order, deduplicated, NONE dropped when a real reason is present. `freeze` = any matched DECLINE rule has freeze. Night 0 never has two
matches, so it cannot settle this. Change it only in `combine()`; `test_combine_provisional_rule` pins the current choice.

### §1.3 Conditions

| Form | True when |
|---|---|
| `{"fact": f, "op": o, "value": v}` | The comparison of fact f with v by operator o is true (§1.4). |
| `{"all": [c1, c2, …]}` | Every child is true. **An empty `all` is true.** |
| `{"any": [c1, c2, …]}` | At least one child is true. **An empty `any` is false.** |
| `{"not": c}` | The child is false. |

Every condition is exactly true or false. No third value; nothing ever raises an error.

### §1.4 Operators

| Operator | value | True when |
|---|---|---|
| eq, neq | same JSON type as the fact | Equal / not equal. Strings compared exactly: case-sensitive, no trimming. |
| gt, gte, lt, lte | integer | Numeric comparison. The fact must be a number. |
| in, not_in | array | The fact equals one / none of the elements. Empty array: `in` is false, `not_in` is true. |
| contains_any | array of strings | After Unicode NFC normalization and lower-casing of both sides, the fact contains at least one element as a substring. Empty array is false. |
| is_missing | ignored | The fact is missing or null. |

**MISSING FACTS AND TYPE MISMATCHES.** For every operator except `is_missing`, the leaf is **false** if the fact is missing, null, or of a type the operator
or value does not accept. **This includes `neq` and `not_in`.** A surrounding `not` then turns that false into true, and that is intended.
Anything the keyword table does not define counts as missing. A fact that does not apply to the event (e.g. merchant category on a TRANSFER) is missing.

**Types are strict.** JSON has strings, numbers and booleans, and **booleans are not numbers** (in Python: `bool` is a subclass of `int`, so check `isinstance(x, bool)` first).
A rule "whether the payee is new equals the number 1" never matches even when the payee is new: `{"fact":"counterparty.is_new","op":"eq","value":1}`.
In `in`/`not_in`, an element of a different type never equals the fact. `contains_any` on a non-string fact is false, and an empty-string element matches any present string.
Every number in a ruleset and every numeric fact is a whole number and may exceed 32 bits.

### §1.5 Facts

A leaf's fact is a keyword of the table, of three kinds. Anything else counts as missing.

1. **Event fields `event.<path>`**: any field of the current event by dotted path (`event.amount`, `event.rail`, `event.memo`, `event.customer.segment`,
   `event.merchant.country`, `event.success`, …). A path that is absent in this event, or whose value is null, is missing. An empty string `""` is present.
   Array elements cannot be addressed.
2. **Built-in facts:**

| Fact | Type | Value |
|---|---|---|
| account.balance | integer | What the customer could still spend from account_id just before this event. Money-out events only. |
| txn.hour | integer | The hour a clock in Dhaka showed when the event happened, 0–23. Money-out events only. |
| txn.geo_is_home | boolean | geo is exactly customer.home_geo. Money-out events that carry a geo; missing on the others. |
| txn.amount_pct_of_monthly_avg | integer | floor(amount × 100 / max(1, avg_monthly_out)). Money-out events only. |
| counterparty.is_new | boolean | first_seen is null. TRANSFER only (missing on every other event). |
| counterparty.first_seen_days | integer | How many days ago, counted on a calendar in Dhaka, the customer first paid this payee. Missing if first_seen is null. TRANSFER only. |
| counterparty.confirmed_fraud | boolean | Analysts confirmed this payee as a fraudster (PS §10.4: a FRAUD verdict on an earlier transfer to it). TRANSFER only. |
| counterparty.mins_since_beneficiary_add | integer | Full minutes that had passed, when this event happened, since this customer last added this payee as a beneficiary (beneficiary.account_id equal to counterparty.account_id). Missing if never. TRANSFER only. |

3. **Features `f.<name>`**: computed from the night's history (§1.6). Every feature is a keyword of the table.

### §1.6 Features

The keyword table defines every feature. Each definition says: what is counted/measured and which event types count; the filter, if any, and the key shared
with the current event; the window in minutes and whether the current event counts; the value when nothing counts. There are no other features.

How a feature is computed:

1. History is every valid, non-duplicate event already processed in this night, in seq order, whatever decision it got. Events never processed (lost, invalid, duplicates) are not in it. "Earlier" = in the history.
2. A feature sees everything that already happened tonight, **including events from before the RULES_UPDATE whose rule first reads it**, and whatever ruleset was live when they arrived. Decisions already made never change. (=> keep the full event history per session and compute features lazily from it; never precompute only for the live ruleset.)
3. A past event counts only if it has the same value as the current event at the feature's key (the same account, customer, card, device or payee account).
   If the current event has no value there, the feature is **missing**. A past event with no value there never counts.
4. "In the W minutes before this event (both ends included)" means its `ts` lies in **[t − W, t]**, t = this event's ts. Minutes "since" are whole minutes, rounded down.
5. A rule that mentions something the table does not define (a risk score, a count over a window the table doesn't have) reads a **missing** fact. Never compute it yourself.
6. Features are only computed for events that reach the rule engine (pipeline step 4).

Street tip: reason codes and memos may suggest what a rule is for; that is context; **the text decides**. Where the two differ, enforce the text exactly,
even if it looks like a mistake. Adding fraud checks of your own makes answers wrong.

### §1.7 How the desk speaks (conventions every rule text follows)

| What | How it is said |
|---|---|
| Names | Never a code name. Everything is named by its meaning with enough detail that exactly one keyword fits: "the number of outgoing payments (transfers, MFS cash-outs, card payments or bill payments) from the same account in the 10 minutes before this one" is `f.out_count_10m`. Outgoing payments are always said with their four kinds. |
| Numbers | In digits exactly as in the rule: 50000, 60, -5. Never spelled out, rounded, abbreviated (50k, "an hour") or with separators. "Taka" or "minutes" may follow. |
| Open text values | Memo words, names, places, merchant and biller categories, reset methods: in double quotes, exactly, with case, spacing and Bangla kept: "Cash", "GROCERY". |
| Published enum values | Rails, segments, age bands, entry modes, verdicts may be said in plain words that fit exactly one value: "sent by RTGS", "elderly customers", "aged 60 or more" for "60+". |
| Types | Booleans are true / false; null is null. When a value's type differs from what the fact holds, the type is named: "the number 1", "the string "7000"". |
| Boundaries | gte: "X or more", "at least X". lte: "X or less", "no more than X". gt: "more than X". lt: "less than X". Never "over", "under", "above", "below", "up to", "within", "between", "around", "about", or anything vague. |
| Not and missing | neq: "is not equal to", "is something other than". not: "it is not the case that …", said once over the whole group it covers. is_missing: "is missing or null". "Unless" is never used. |
| Lists | Every element, in order: "is one of", "is none of", also for a list of one element ("is none of these: "BD""); "is not equal to" is only ever neq. contains_any: "contains any of these, ignoring case: …". Empty list/group said as one, with what it gives: "one of an empty list of values, which is never true", "all of an empty list of conditions are met, which is always true". |
| Grouping | Never a bare "A and B or C". Nested all / any are said as "both … and …", "either … or …", "all of these: …", "any one of these: …", or a spoken list ("three things: …"). |
| Nothing extra | Every part of the condition is said, and nothing else: no purpose, no extra condition. |

Outcome words (always said completely, once; form may vary, never the word):

| Part | Words |
|---|---|
| Decision | approve it · hold it (for the analysts) · decline it. Said even when it equals the default. |
| Reason | "as an account takeover", "as mule activity", "as a social engineering scam", "as card testing", "as a dormant reactivation"; NONE: "with no fraud reason". |
| Freeze | true: "and freeze the account". Otherwise nothing is said. |
| Stop | true: "and don't check any further rules". false: "and keep checking the rest". Always said. |

The words "stop", "block", "reject", "flag" and "allow" are never used for an outcome.

Example (Night 0, P-03). SESSION_START (seq 1) ruleset:

```json
"rules": { "version": "R-1", "default": { "decision": "APPROVE", "reason": "NONE" },
  "rules": [ { "id": "R-ATO-02", "priority": 10, "enabled": true,
    "text": "If the customer's SIM was swapped 60 minutes ago or less, and it's a transfer to a payee they have never paid before, and on top of both of those either the amount is 50000 Taka or more or the account has already sent 1 or more outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 10 minutes before this one, then decline it as an account takeover, freeze the account, and don't check any further rules." } ] }
```

RULES_UPDATE (seq 5), complete new ruleset R-2 (same rule re-said, plus a new rule reading failed logins in the last 45 minutes — it still counts every failed login of the night so far):

- R-ATO-02 (priority 10): "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
- R-ATO-03 (priority 20): "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."

The correct answer to the RULES_UPDATE is the plain ACK. Compiled:

```json
[ { "id": "R-ATO-02",
    "when": { "all": [
      { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 },
      { "fact": "counterparty.is_new", "op": "eq", "value": true },
      { "any": [ { "fact": "event.amount", "op": "gte", "value": 50000 },
                 { "fact": "f.out_count_10m", "op": "gte", "value": 1 } ] } ] },
    "then": { "decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": true },
    "stop": true },
  { "id": "R-ATO-03",
    "when": { "all": [
      { "fact": "f.failed_logins_45m", "op": "gte", "value": 2 },
      { "fact": "f.mins_since_sim_swap", "op": "lte", "value": 60 } ] },
    "then": { "decision": "HOLD", "reason": "ACCOUNT_TAKEOVER" },
    "stop": false } ]
```

### §1.8 When a ruleset cannot be compiled: 422

- **Success:** answer the plain ACK. Internal representation of compiled rules is up to us; only the answers are graded.
- **Failure:** answer `422 {"error":"COMPILATION_FAILED"}`. The event **still takes its seq's turn**, and a duplicate of it gets the same 422.
  After a failed SESSION_START the night **exists** with its config and accounts but **no rules**: every event that reaches the rule engine gets the ruleset's default
  (the default is part of the JSON, so it is still known). After a failed RULES_UPDATE the **previous ruleset stays in force**.
- Cost: the expected answer is always the ACK, so a 422 fails that event's checks and every later answer is graded against the correct rules.
- Compiling counts towards the 8-second limit of that request.

## §2 Keyword table

Link each phrase of a rule's text to one row. A rule can only use what this table defines; anything else reads a missing fact.

**Event types:** LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY, SALARY_CREDIT, REMITTANCE_IN, ANALYST_VERDICT.

**Event fields** (`event.<path>`; a field the event does not have is missing):
type, amount (money events), account_id (money events), customer.id, customer.segment, customer.age_band, customer.account_age_days, customer.last_active_days,
customer.avg_monthly_out, customer.home_geo, geo (transfer, MFS cash-out, login), device_id (transfer, login, password reset), rail (transfer),
memo (transfer or MFS cash-out; may be absent/null), counterparty.account_id / .bank / .name / .first_seen (transfer), agent_id (MFS cash-out), card_id (card payment),
merchant.id / .category / .country (card payment), entry_mode (card payment), biller_category (bill payment), source (salary credit), source_country (remittance),
success (login), old_device_id / new_device_id (device change), method (password reset), beneficiary.account_id / .bank / .name (beneficiary add),
ref_seq / verdict (analyst verdict).

**Built-in facts:** account.balance, txn.hour, txn.geo_is_home, txn.amount_pct_of_monthly_avg, counterparty.is_new, counterparty.first_seen_days,
counterparty.confirmed_fraud, counterparty.mins_since_beneficiary_add (definitions in §1.5 above).

**Features.** "Earlier" = in the history; window = ts in [t−W, t]; "current event does not count" unless stated "also counts if it qualifies".
Key = the field shared with the current event. `{N}` = one keyword per listed window.
"OUT" = TRANSFER, MFS_CASHOUT, CARD_TXN, BILL_PAY.

| Keyword | What | Key | Window | Current counts? | Empty |
|---|---|---|---|---|---|
| f.agents_90m | # distinct event.agent_id (types differ) among earlier MFS_CASHOUT | account_id | 90 | **yes** | 0 |
| f.bills_20m | # earlier BILL_PAY | account_id | 20 | no | 0 |
| f.card_30m | # earlier CARD_TXN | card_id | 30 | no | 0 |
| f.card_cnt_5m | # earlier CARD_TXN | card_id | 5 | no | 0 |
| f.card_count_10m | # earlier CARD_TXN | card_id | 10 | no | 0 |
| f.card_max_120m | max event.amount among earlier CARD_TXN | card_id | 120 | **yes** | missing |
| f.card_max_30m | max event.amount among earlier CARD_TXN | card_id | 30 | no | missing |
| f.card_txn_15m | # earlier CARD_TXN | card_id | 15 | no | 0 |
| f.cash_count_60m | # earlier MFS_CASHOUT | **customer.id** | 60 | no | 0 |
| f.cash_max_45m | max event.amount among earlier MFS_CASHOUT | account_id | 45 | no | missing |
| f.cashouts_10m | # earlier MFS_CASHOUT | account_id | 10 | no | 0 |
| f.cp_senders_30m | # distinct event.account_id among earlier TRANSFER | counterparty.account_id | 30 | **yes** | 0 |
| f.cust_amt_60m | sum event.amount over earlier TRANSFER **or LOGIN** (events without amount skipped) | customer.id | 60 | no | 0 |
| f.dev_big_60m | # earlier TRANSFER/MFS_CASHOUT with event.amount >= 10000 | device_id | 60 | no | 0 |
| f.dev_fail_30m | # earlier LOGIN with success == false | device_id | 30 | no | 0 |
| f.dev_people_60m | # distinct event.customer.id among earlier LOGIN/TRANSFER | device_id | 60 | no | 0 |
| f.devices_60m | # distinct event.device_id among earlier LOGIN | customer.id | 60 | no | 0 |
| f.failed_25m | # earlier LOGIN with success == false | customer.id | 25 | no | 0 |
| f.failed_logins_{N}m | # earlier LOGIN with success == false; N in 20, 30, 45, 60 only | customer.id | N | no | 0 |
| f.last_memo | event.memo of the latest earlier TRANSFER (missing if none, or that event has no memo) | account_id | – | – | missing |
| f.last_out_memo | event.memo of the latest earlier TRANSFER/MFS_CASHOUT (missing if none or no memo) | account_id | – | – | missing |
| f.last_reset_method | event.method of the latest earlier PASSWORD_RESET (missing if none/no method) | customer.id | – | – | missing |
| f.mins_since_device_change | whole minutes from latest earlier DEVICE_CHANGE to now | customer.id | – | – | missing |
| f.mins_since_fail | whole minutes from latest earlier LOGIN with success == false | customer.id | – | – | missing |
| f.mins_since_login | whole minutes from latest earlier LOGIN with success == true | customer.id | – | – | missing |
| f.mins_since_out | whole minutes from latest earlier TRANSFER/MFS_CASHOUT/CARD_TXN/BILL_PAY | account_id | – | – | missing |
| f.mins_since_reset | whole minutes from latest earlier PASSWORD_RESET | customer.id | – | – | missing |
| f.mins_since_sim_swap | whole minutes from latest earlier SIM_SWAP | customer.id | – | – | missing |
| f.new_device | event.new_device_id of the latest earlier DEVICE_CHANGE (missing if none/no field) | customer.id | – | – | missing |
| f.out_cnt_60m | # earlier OUT events | account_id | 60 | no | 0 |
| f.out_count_{N}m | # earlier OUT events; N in 10, 15, 20, 25, 30 only | account_id | N | no | 0 |
| f.out_new_sum_90m | sum event.amount over earlier TRANSFER whose counterparty.first_seen is missing/null | account_id | 90 | no | 0 |
| f.out_sum_30m_inc | sum event.amount over earlier OUT events | account_id | 30 | **yes** | 0 |
| f.out_sum_{N}m | sum event.amount over earlier OUT events; N in 15, 30, 60, 90 only | account_id | N | no | 0 |
| f.payers_60m | # distinct event.account_id among earlier TRANSFER | counterparty.account_id | 60 | no | 0 |
| f.senders_15m | # distinct event.account_id among earlier TRANSFER | counterparty.account_id | 15 | **yes** | 0 |
| f.senders_to_cp_60m | # distinct event.account_id among earlier TRANSFER | counterparty.account_id | 60 | **yes** | 0 |
| f.small_card_10m | # earlier CARD_TXN with event.amount <= 100 | card_id | 10 | no | 0 |
| f.tr_max_60m | max event.amount among earlier TRANSFER | account_id | 60 | no | missing |

Notes on the table: "distinct" counts treat values of different types as different; "also counts if it qualifies" means the current event is included if it is of a counted type,
matches the filter and has the key; if the current event has no value at the key the feature is missing (§1.6.3).
`f.cash_count_60m`, `f.cust_amt_60m`, `f.failed*`, `f.devices_60m`, `f.mins_since_{device_change,fail,login,reset,sim_swap}`, `f.new_device`, `f.last_reset_method`
key on **customer.id**; `f.dev_*` and `f.dev_people_60m` key on **device_id**; `f.card_*`, `f.small_card_10m` on **card_id**; `f.cp_senders_30m`, `f.payers_60m`, `f.senders_*` on the
**payee counterparty.account_id**; the rest on **account_id**. When in doubt, the PDF wording (`docs/Night_Watch_Rule_Language.pdf` p. 11–15) is authoritative.
Note the quirks (decoy-like names): `f.card_30m`, `f.card_cnt_5m`, `f.card_count_10m`, `f.card_txn_15m` are all different; `f.out_cnt_60m` vs `f.out_count_{N}m`; `f.failed_25m` vs `f.failed_logins_{N}m`.

**Outcome words:** APPROVE "approve", HOLD "hold", DECLINE "decline", ACCOUNT_TAKEOVER "account takeover", MULE_ACTIVITY "mule activity",
SOCIAL_ENGINEERING_SCAM "social engineering scam", CARD_TESTING "card testing", DORMANT_REACTIVATION "dormant reactivation", NONE "no fraud reason",
freeze "freeze the account", stop "don't check any further rules", continue "keep checking the rest".

---

# Reference example: expected Night 0 answer for seq 6 (P-03, session S-014)

Request = the TRANSFER above (§7.8). Ruleset live = R-2 (from seq 5). Expected `200`:

```json
{
  "decision": "HOLD",
  "reason_codes": ["ACCOUNT_TAKEOVER"],
  "matched_rules": ["R-ATO-03"],
  "actions": [],
  "balance_after": 65000,
  "facts": {
    "f.mins_since_sim_swap": 15,
    "counterparty.is_new": true,
    "f.out_count_10m": 0,
    "f.failed_logins_45m": 2
  },
  "explanation": "HOLD by R-ATO-03 (ACCOUNT_TAKEOVER); facts: f.mins_since_sim_swap=15, counterparty.is_new=true, f.out_count_10m=0, f.failed_logins_45m=2."
}
```

Note `facts` holds exactly the features/built-ins read by the enabled rules of the live ruleset (R-ATO-02 and R-ATO-03), not `event.amount`.
Night 0 other answers: seq 1,2,3,4,5,7 are the plain ACK. Delivery order: 1, 2, then wave `ooo` order [4, 3], then 5, 6, 7
(seq 4 SIM_SWAP arrives before seq 3 LOGIN and must wait for 3, answered within 8 s). `scripts/replay_night0.py` replays `docs/Night_Watch_Night_0.json` against a running server and diffs.

---

# Module layout

```
app/main.py            FastAPI app, routes, exception handlers
app/schemas.py         Pydantic models for events and responses (used for OpenAPI docs only)
app/validation.py      manual validation returning our own error codes
app/session.py         SessionState and SessionStore
app/sequencer.py       ordering and gap timeout
app/ledger.py          balances, holds, freezes
app/pipeline.py        the 7-step decision pipeline
app/rules/model.py     rule AST
app/rules/engine.py    rule evaluation
app/rules/compiler.py  English -> rule AST
app/rules/features.py  features and built-in facts
app/responses.py       response builder and explanation
tests/                 pytest tests
scripts/replay_night0.py
```

Run: `.venv/bin/uvicorn app.main:app --port 8000 --workers 1`. Test: `.venv/bin/pytest -q`. **Run pytest before every commit.**
