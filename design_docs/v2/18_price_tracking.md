# 18. Price tracking

Status: designed 2026-12-06

## 1. Purpose

Jarvis reads the prices the user tracks with the price tracker: Amazon items, round-trip or one-way flights, and hotel stays. It should answer:

- "Did the Echo Dot get cheaper?"
- "What's the cheapest San Francisco flight now?"
- "How's the hotel price doing?"
- "What am I tracking?"
- "Any updates?" The updates now include a Prices section with this morning's new lows and targets reached.

**The tracker is a separate program and a separate repository.** `price_tracker` checks every price once a morning on the Studio, keeps the history in its own database, and serves it through a small API. A Mac app on the laptop adds and changes what is tracked. Home Assistant gets only a tool and an updates section that read that API, so this repository stays light: no scraping, no database, no scheduled job.

**Jarvis only reads.** Adding an item, changing a target, or stopping tracking happens in the Price Tracker app. If asked, Jarvis says so.

## 2. Diagram

```
 A QUESTION

 ╭──────────────────────╮              ╭──────────────────────╮              ╭──────────────────────╮              ╭──────────────────────╮
 │    your question     │              │   main model call    │ tool call    │    price_tracking    │              │       speaker        │
 │ cheaper flights yet? │─────────────▶│    picks the tool    │─────────────▶│   one item, or all   │              │  voice on the puck   │
 ╰──────────────────────╯              ╰──────────────────────╯              ╰──────────────────────╯              ╰──────────────────────╯
                                             │     ▲ prices, marked untrusted            │                                     ▲
                                             │     └─────────────────────────────────────┘                                     │
                                             │                                                                                 │ its answer
                                             └─────────────────────────────────────────────────────────────────────────────────┘

 WHERE ITS NUMBERS COME FROM, ON THE STUDIO

 ╭──────────────────────╮              ╭══════════════════════╮              ╭──────────────────────╮              ╭──────────────────────╮
 │     daily check      │ writes       │    price history     │ read by      │     tracker API      │ replies      │      text block      │
 │ price_tracker, 7 AM  │─────────────▶│ price_tracker SQLite │─────────────▶│ price_tracker :8785  │─────────────▶│   matched, rounded   │
 ╰──────────────────────╯              ╰══════════════════════╯              ╰──────────────────────╯              ╰──────────────────────╯

 ANY UPDATES?

 ╭──────────────────────╮              ╭──────────────────────╮              ╭──────────────────────╮
 │       updates        │ GET          │     tracker API      │ replies      │      text block      │
 │    prices section    │─────────────▶│  health and alerts   │─────────────▶│  alerts since 7 AM   │
 ╰──────────────────────╯              ╰──────────────────────╯              ╰──────────────────────╯
```

## 3. How it works, step by step

### 3.1 The price tracker

The tracker lives in `~/code/price_tracker` (a private repository, github.com/seanlin2000/price_tracker). Its `docs/DESIGN.md` is the full design; what this repository relies on is:

| Part | What it does |
|---|---|
| The daily check | A launchd agent, `com.price-tracker.check`, at 7:00 each morning. It reads each item's page (Amazon's product page, a Google Flights search per date pair, a Google Hotels search), records the price, and records an alert when the price is a **new low** (below every earlier check) or **falls to or below the target** (the check before was above it). A failed read is recorded with its reason and leaves the earlier prices in place. |
| The price history | A SQLite database in `~/Library/Application Support/PriceTracker/`. Prices are whole cents; times are UTC. |
| The API | A launchd agent, `com.price-tracker.api`, on port 8785. Every request needs the key in `~/Library/Application Support/PriceTracker/api.key` as a bearer token and a host name on its allowed list; a browser request, which carries an `Origin` header, is refused. |
| The install | `scripts/install_studio.sh` in that repository, run at the Studio's keyboard. It writes both agents and creates the key once. A rerun after `git pull` is its deploy. |

The tool server calls three of the API's requests, all reads, at `http://127.0.0.1:8785`:

| Request | Fields used | For |
|---|---|---|
| `GET /watches` | `label`, `keywords`, `kind`, `spec`, `target_cents`, `active`, `now`, `lowest`, `last_failure` | Every tracked item with its latest good check (`now`) and its lowest check (`lowest`), each with a price, a time, and a `detail` (Amazon: in stock; flight: dates, airline, stops, departure; hotel: nightly price and nights) |
| `GET /alerts?since=<time>` | `watch_id`, `price_cents`, `previous_low_cents`, `target_cents`, `new_low`, `below_target` | Which items hit a new low or their target in this morning's check |
| `GET /health` | `last_run.started_at`, `last_run.finished_at` | When this morning's check ran, the start of "this morning's alerts" |

The replies are pinned by the saved examples in that repository's `contract/` folder, which the tracker's own tests rewrite from its real API. This repository's tests copy them into `tests/fixtures/price_tracker_2026-12-06/` and serve them through `httpx.MockTransport`, so a change to the API's shape fails here as soon as the copy is refreshed.

### 3.2 Finding the item the user means

With no item, the tool reports everything being checked. With one, it looks for the item in two steps.

**Keywords first.** Each tracked item may carry up to ten other names, its `keywords`, which the user types in the Price Tracker app's "Also called" field ("SF trip", "Christmas flight", "San Francisco"). The tracker only stores them; this tool is what reads them.

1. **The item's words.** Lowercase letters and digits, less the filler words "the", "a", "my", "price", "prices", "tracked" and "watch".
2. **A keyword matches** when every one of its words is among the item's words, so "is the Christmas flight cheaper" matches the keyword "Christmas flight".
3. **Items with a matching keyword are reported**, and no other. Two items sharing the keyword are both reported, and the model asks which.

**Then the name.** When no keyword matches:

1. **Each tracked item's words.** Its label, its kind ("amazon"; "flight", "flights", "fly"; "hotel", "stay", "room"), and for a flight its two airport codes.
2. **The best match wins.** The item with the most words in common is reported. Items that tie are all reported, and the model says which it means or asks.
3. **No match is still an answer.** If no word matches, the result says "Nothing tracked matched X" and lists everything tracked, so the model can pick the right one or ask, instead of saying it found nothing.

"The San Francisco flight" matches a flight whose keywords include "San Francisco"; without one, it matches by the word "flight", and with two flights tracked the model hears both and asks which. There is no city-to-airport table: a keyword does the same job for the places the user actually flies to.

Items whose dates have passed (`active` false) are left out of the full list but can still be found by name, with the note "no longer checked: its dates have passed".

### 3.3 The result

| Value | Written as | Example |
|---|---|---|
| A price of $100 or more | Whole dollars | $642 |
| A price under $100 | Cents | $29.99 |
| A date | Month and day, plus the year if it is more than six months away, so "January 15" in December is the coming one (`utils/text_utils.spoken_month_day`) | January 15 |
| A check's time | "this morning" for today's, "yesterday", otherwise the date | this morning |
| A label | At most 60 characters, cut at a word, trailing punctuation dropped | Amazon Echo Dot (5th gen), Vibrant sounding speaker |

Amazon writes its titles at up to 200 characters, and the tracker keeps 120; 60 keeps the spoken name short and limits what a seller's words can carry (§3.6).

Every item, from the contract's three watches at 9:30 AM on December 4, when the flight's morning check had failed:

```
Tracked prices, from this morning's check (3 items):
- Amazon Echo Dot (5th gen), Vibrant sounding speaker | Amazon | $29.99, a new low this morning, down from $39.99 | lowest since tracking | at or below your $29.99 target
- JFK → SFO, round trip, nonstop | flight | cheapest $279: Alaska, nonstop, leaving January 15 at 8:05 AM, back January 21 | lowest since tracking | at or below your $280 target | this morning's check failed, so this price is from yesterday
- Ace Hotel Brooklyn | hotel, January 15 to 17, 2 nights | $642 for the stay, $301 a night with taxes and fees, a new low this morning, down from $709 | lowest since tracking | $42 above your $600 target
```

One item, for "how's the hotel price doing?":

```
Ace Hotel Brooklyn, January 15 to 17 (2 nights), tracked since December 2
Now: $642 for the stay, $301 a night with taxes and fees, from this morning's check; a new low, down from $709
Lowest since tracking: $642, this morning
Target: $600; the price is $42 above it
```

When the lowest is not today's price, its line reads "Lowest since tracking: $39.99, December 3". An Amazon item adds "out of stock" when the page said so; a flight gives the leave and return windows it searches.

### 3.4 The tool

This is the whole definition the model sees. Its rules live here, not in the system prompt (prompt 3.0).

```python
@server.tool(name=PRICE_TRACKING_TOOL_NAME)
async def price_tracking(
    item: Annotated[
        str,
        Field(max_length=MAX_ITEM_CHARS, description='one tracked item as the user said it, e.g. "the Echo Dot", "the flight", "Ace Hotel"; empty for everything tracked'),
    ] = "",
) -> str:
    """Prices the user tracks with the price tracker: Amazon items, flights, and hotel stays, checked once each morning. For each: the latest price, the lowest since tracking began and when, the user's target, and whether this morning's price was a new low or reached the target. Use this, never a web search, for a price the user tracks or whether something they watch got cheaper. Items are added or changed only in the Price Tracker app on the laptop; say so if asked. Say only the numbers the user asked for."""
```

| Argument | Required | Maximum length |
|---|---|---|
| `item` | no; empty means everything | 80 |

The tool is registered only when the key file exists (§6). Routing is off for the production model (`route_questions = false`), so there is no router rule and no prompt change, and `PROMPT_VERSION` stays as it is.

### 3.5 The updates section

The `updates` tool gains a section `prices`, after `newsletters`. It is **off by default**, like `broadway_closings`: `UpdatesSettings.default_off` names it, so it is listed under the tool's `include` argument and appears only when the user asks for it ("any updates, with prices?"). Taking it out of `UPDATES_DEFAULT_OFF` turns it on for every call.

| | |
|---|---|
| Name | `prices` |
| Contents, in the tool description | "new lows and targets reached in this morning's price check" |
| Title | Prices |
| Reads | `GET /health`, then `GET /alerts?since=` the last run's start, so it covers the morning's check and any Check now since |

From the same moment as §3.3:

```
Prices, from this morning's check:
- Ace Hotel Brooklyn: a new low of $642 for the stay, down from $709
- Amazon Echo Dot (5th gen), Vibrant sounding speaker: a new low of $29.99, down from $39.99; at or below your $29.99 target
```

With no alerts: "Prices: no new lows and no targets reached in this morning's check." Before the first check has finished: "Prices: the price tracker has not finished a daily check yet." When the tracker does not answer, the section is the updates tool's usual line ("Prices: could not be read right now…") and the other sections still answer. Without the key file the section is left out of the tool's description and its answers, as the tool is.

### 3.6 Security: the new-tool checklist

The answers to doc 12 §3.12:

| # | Question | Answer |
|---|---|---|
| 1 | Tier, and does the output mark the exchange untrusted? | `read_private`, and yes. What the user shops for and where they travel is private. Amazon titles are written by sellers and hotel names come from Google's page, so the text is marked like any other text from the web. |
| 2 | Quarantined reader? | No. The only text is one label per item, cut to 60 characters, which the tracker read from Amazon or Google. Recorded in `DEVIATIONS.md`. |
| 3 | Argument schema | One optional string with a maximum length of 80 (§3.4). |
| 4 | What leaves the house? | Nothing. The tool server calls `127.0.0.1:8785` on the same Mac. The tracker's own reads of Amazon and Google happen each morning whether or not anyone asks, and are covered by its design. |
| 5 | Credentials | The tracker's API key, a file only the user can read (`~/Library/Application Support/PriceTracker/api.key`, mode 600), read once when the tool server starts. It is a file rather than a Keychain item because the tracker's own server reads it too, as the harness and llama-server keys are files (doc 10 §3.2). The key also allows adding and deleting items; the client here sends only the three reads in §3.1. Recorded in `DEVIATIONS.md`. |
| 6 | Terms and rate limits | Not for the tool: it reads a service on the same Mac. A question costs three requests: `/watches` and `/health` together, then `/alerts` since the last check began, for this morning's new lows. The updates section sends the last two. |
| 7 | Benchmark questions | None. The user declined benchmark questions for this tool (2026-12-05). The tests call it through `McpToolBox` with the contract replies. Recorded in `DEVIATIONS.md`. |
| 8 | Failure sentences | "Price tracking error: the price tracker did not answer. Tell the user you could not check tracked prices right now." / "Price tracking error: the price tracker refused the key. Tell the user the price tracker needs setting up again." / "Price tracking error: nothing is being tracked yet. Tell the user to add items in the Price Tracker app on the laptop." |

### 3.7 Context budget

| | Tokens |
|---|---|
| The tool's definition, added to the fixed prompt | about 210. Its name, description, and schema come to 805 characters by the count doc 16 used, against `stock_quote`'s 1,054 by the same count today (about 280 tokens). |
| The updates tool's description | about 5 more: off by default, the section adds only its title to the "only when asked for" sentence and its name to `include` |
| One result | about 60 for one item; about 50 per item for everything |

## 4. Packages and what they do for the business logic

| Package | What it does |
|---|---|
| `httpx` (already a dependency) | Calls the tracker's API |
| `price_tracking_mcp/` (ours) | The API client, item matching, rounding, and the tool |
| `updates_mcp/` (ours) | The `prices` section, through the same client |

No new dependency.

## 5. Configuration we control

**`PriceTrackingSettings`**, read from `PRICE_TRACKING_`-prefixed environment variables:

| Setting | Default | Purpose |
|---|---|---|
| `api_url` | `http://127.0.0.1:8785` | Where the tracker's API answers |
| `key_file` | `~/Library/Application Support/PriceTracker/api.key` | The tracker's key, written by its install script |
| `timeout_seconds` | 5 | How long one request may take |

**Elsewhere:**

- `config/tools.toml`: `price_tracking` is `read_private` and `marks_untrusted`.
- `ops/deploy.py`: a change under `price_tracking_mcp/` restarts the tool server.
- The tracker's own settings (port, check time, allowed hosts) are in its repository and its launchd agents.

## 6. Failure modes

| Failure | What happens | What to do |
|---|---|---|
| The tracker is not installed (no key file) | The tool is not offered, the Prices section is left out, and the tool server logs a warning once at start | Run `scripts/install_studio.sh` in `price_tracker`, then restart the tool server |
| The tracker's API is down | The tool says it could not check tracked prices; the Prices section says it could not be read | `scripts/status.sh` in `price_tracker`; launchd restarts the API on its own |
| The key was replaced | The API answers 401; the tool says the tracker needs setting up again | Restart the tool server so it reads the new key |
| This morning's check failed for one item | That item's line says so and gives the last good price with its date | Nothing, unless it keeps failing; the tracker's log has the reason |
| Google or Amazon change their pages | Checks fail and say so, as above | Fix the reader in `price_tracker` |
| A seller's title carries an injected order | The exchange is untrusted, so an act-tier tool would ask the user first; the label is 60 characters at most | Nothing |
| Nothing is tracked | The tool says to add items in the Price Tracker app | Add them on the laptop |

## 7. Concepts for newcomers

**Lowest since tracking.** The lowest price any morning check has recorded since the item was added, not the lowest price ever. A new low is a price below every earlier check.

**Target.** A price the user sets. The tracker alerts once when the price falls to or below it, not every day it stays there.

**Bearer key.** A secret sent in each request's `Authorization: Bearer …` header. Whoever holds it can use the API, so it is kept in a file only the user can read.

**Contract.** Saved example replies from the tracker's real API. Both repositories test against them, so the two sides agree on the shape of a reply.

## 8. Sources

- The tracker's design: `docs/DESIGN.md` in github.com/seanlin2000/price_tracker (private)
- The API's replies: `contract/*.json` in the same repository
- Doc 12 §3.12, the new-tool checklist; doc 16, the stock tool this one follows in shape
