# 19. Google Maps: directions and places

Status: designed

## 1. Purpose

Jarvis plans trips and looks up places with Google Maps. It should answer:

- "How do I get to Grand Central?" Jarvis gives the subway route: each line, its direction, where to get on and off, and the walks between.
- "How long would it take to drive to JFK right now?" Jarvis gives the time in current traffic.
- "I need to be at Barclays Center by 7 tonight. When should I leave?"
- "What's the rating on Joe's Pizza on Carmine Street?" Jarvis gives Google's star rating and number of reviews.
- "What do people recommend at Saltwater Bakery?" Jarvis gives Google's review summary, written by Gemini, and says so.
- "Is the Trader Joe's in Long Island City open now?"

**Every route, time, and rating comes from Google at the moment of the question.** Nothing is answered from the model's memory.

What stays with other tools:

| Question | Tool |
|---|---|
| When the next train actually comes at a station | `subway_arrivals` (doc 15). Google's transit times are timetable times. |
| Where to eat, and what a Michelin restaurant is like | `restaurant_recommendations` and `restaurant_details` |
| A menu, a reservation, or the best place for one dish | Web search |

## 2. Diagram

```
 A QUESTION

 ╭──────────────────────╮              ╭──────────────────────╮              ╭──────────────────────╮              ╭──────────────────────╮
 │    your question     │              │   main model call    │ tool call    │    directions or     │              │       speaker        │
 │ how do I get there?  │─────────────▶│    picks the tool    │─────────────▶│      place_info      │              │  voice on the puck   │
 ╰──────────────────────╯              ╰──────────────────────╯              ╰──────────────────────╯              ╰──────────────────────╯
                                             │     ▲ result, marked untrusted            │                                     ▲
                                             │     └─────────────────────────────────────┘                                     │
                                             │                                                                                 │ its answer
                                             └─────────────────────────────────────────────────────────────────────────────────┘

 INSIDE DIRECTIONS, EACH CALL

 ╭══════════════════════╮              ╭──────────────────────╮              ╭──────────────────────╮              ╭──────────────────────╮
 │    place ID cache    │ on a miss    │    Places search     │ place ID     │      Routes API      │ trip         │      text block      │
 │  spoken name to ID   │─────────────▶│      near home       │─────────────▶│   one trip, times    │─────────────▶│   steps, as spoken   │
 ╰══════════════════════╯              ╰──────────────────────╯              ╰──────────────────────╯              ╰──────────────────────╯

 INSIDE PLACE_INFO, EACH CALL

 ╭──────────────────────╮              ╭──────────────────────╮
 │    Places search     │ facts        │      text block      │
 │ one call, near home  │─────────────▶│  rating and summary  │
 ╰──────────────────────╯              ╰──────────────────────╯
```

The trip's start is home's coordinates when the user names no other start. They are the ones the forecast already uses (`WEATHER_LATITUDE`, `WEATHER_LONGITUDE`).

## 3. How it works, step by step

### 3.1 Google Maps Platform

Two Google APIs, both called with one API key in the `X-Goog-Api-Key` header. Each request names the fields it wants in the `X-Goog-FieldMask` header. **The fields asked for set the price**: a request is billed once, at the price tier of the most expensive field in its mask.

| API | Endpoint | Used for |
|---|---|---|
| Places API (New), Text Search | `POST https://places.googleapis.com/v1/places:searchText` | A spoken name to a place: its ID for a trip, or its rating, hours, and review summary |
| Routes API | `POST https://routes.googleapis.com/directions/v2:computeRoutes` | One trip between two places, by transit, walking, or car |

**Price tiers and free calls each month**, from Google's price list, read 2026-12-08:

| Request | Tier | Free each month | Then, per 1,000 |
|---|---|---|---|
| Text Search for a trip's place ID (§3.2) | Pro | 5,000 | $32 |
| Text Search for `place_info` (§3.2) | Enterprise + Atmosphere | 1,000 | $40 |
| A transit or walking route | Essentials | 10,000 | $5 |
| A driving route in traffic (`TRAFFIC_AWARE`) | Pro | 5,000 | $10 |

Google's list of what triggers each Routes tier does not name transit. Transit can use no Pro feature, so it falls under Essentials ("requests to Compute Routes that don't use Pro or Enterprise features"). The live check in the build confirms it on the Cloud Console's metrics page.

**The hard cap is a daily request limit, not a dollar limit.** A Google Cloud budget only sends alerts; it never stops a request. Each API's Quotas page sets requests per day, and a request over it is refused with HTTP 429. With these limits, use can never leave the free amounts:

| Quota | Limit | Worst month at the limit |
|---|---|---|
| Places API (New), Text Search requests per day | 30 | 900, inside the 1,000 free at the top tier |
| Routes API, Compute Routes requests per day | 150 | 4,500, inside the 5,000 free for driving and the 10,000 for transit |

A $5 budget alert by email sits on top, in case a quota is ever raised.

### 3.2 Finding a place, and what may be kept

Both tools turn what you said into a place with one Text Search call:

- `textQuery` is the name as said ("Joe's Pizza on Carmine Street").
- `locationBias` is a circle of 30 km around home. Google's maximum is 50 km. The bias ranks nearby matches first without excluding a place farther away, such as JFK.
- `pageSize` is 1. The first result is the place.

**What each tool asks for:**

| Tool | Field mask | Tier |
|---|---|---|
| `directions` | `places.id`, `places.displayName`, `places.formattedAddress` | Pro |
| `place_info` | `places.displayName`, `places.formattedAddress`, `places.primaryTypeDisplayName`, `places.businessStatus`, `places.rating`, `places.userRatingCount`, `places.priceRange`, `places.currentOpeningHours`, `places.reviewSummary` | Enterprise + Atmosphere |

**Only place IDs are kept.** Google's policies allow it: "You can therefore store place ID values indefinitely." Everything else may be cached "only as expressly permitted under the Google Maps Platform Service Specific Terms", and names, addresses, and reviews are not. So:

- `directions` keeps an in-memory map from the spoken name, normalised (case, punctuation, a leading "the"), to the place ID, for the life of the tool server. A trip to the same place again costs only the route call.
- `place_info` keeps nothing. Every question fetches the place again, which is also what keeps "open now" right.
- Benchmark and test replies are made up, never recorded (§3.7).

**The place name and address always come first in the result**, and both tool descriptions tell the model to say the name, so a wrong match is heard ("Joe's Pizza, 1435 Broadway" when you meant Carmine Street).

**Individual reviews are never fetched.** The review summary answers what people recommend. Individual reviews would each have to be credited to their author by name, which a spoken answer cannot do gracefully. When Google has no summary, the result says so (§3.5).

### 3.3 Routes by mode

The `mode` argument picks the request:

| `mode` | Request | Tier |
|---|---|---|
| `transit` (default) | `travelMode: TRANSIT`, `computeAlternativeRoutes: true` | Essentials |
| `subway` | as transit, plus `transitPreferences.allowedTravelModes: [SUBWAY]` | Essentials |
| `bus` | as transit, plus `transitPreferences.allowedTravelModes: [BUS]` | Essentials |
| `walk` | `travelMode: WALK` | Essentials |
| `drive` | `travelMode: DRIVE`, `routingPreference: TRAFFIC_AWARE` | Pro |

**Preference, not a rule.** Google says of `allowedTravelModes` that "returned routes may still use other transit modes". When a "subway" trip includes a bus, the result says so in its first line ("By subway and bus"), so Jarvis never calls a bus a train.

**Transit route fields used**, from Google's reference and its transit example:

| Field | What it gives |
|---|---|
| `routes[].legs[].steps[].travelMode` | `WALK` or `TRANSIT` for each step |
| `routes[].legs[].steps[].staticDuration`, `distanceMeters` | Each walk's minutes |
| `…steps[].transitDetails.transitLine.nameShort` | The line: "7", "Q", "B62" |
| `…transitDetails.transitLine.vehicle.type` | `SUBWAY`, `BUS`, and so on |
| `…transitDetails.headsign` | The direction, as on the train: "34 St–Hudson Yards" |
| `…transitDetails.stopDetails.departureStop.name`, `arrivalStop.name` | Where to get on and off |
| `…transitDetails.stopDetails.departureTime` | When the train or bus leaves, RFC 3339 |
| `…transitDetails.stopCount` | How many stops |
| `routes[].legs[].localizedValues` | The trip's departure and arrival times |
| `routes[].duration` | The whole trip |
| `routes[].travelAdvisory.transitFare` | The fare, given only when Google knows it for every step |

Transit routes come back with up to three alternatives. The result gives the first route in full and up to two others in one line each ("Another way: 24 minutes, with one change").

**Driving fields used:**
- `routes[].duration`: the time in traffic.
- `routes[].staticDuration`: the time without traffic.
- `routes[].distanceMeters`
- `routes[].description`: the main road, such as "Van Wyck Expressway".

The exact paths are confirmed with one live call per mode before the parser is written. Google's field paths are documented, but its examples are partial.

### 3.4 Times

`leave_at` and `arrive_by` take what you said: a clock time ("6:30 PM", "18:30", "noon"), with an optional day before it ("today", "tomorrow", or a weekday name, meaning the next one). The day words are the forecast's (`weather_mcp/forecast.py`). They move to `utils/date_utils.py` so both tools share one copy. Times are read in home's time zone (`WeatherSettings.zone()`) and sent as RFC 3339 in UTC.

| Asked | Sent to Google |
|---|---|
| No time | No time: the trip leaves now |
| `leave_at` | `departureTime` |
| `arrive_by`, transit | `arrivalTime` |
| `arrive_by`, walking | No time. The walk's duration does not depend on the hour, so the result says when to leave: the arrival time minus the walk. |
| `arrive_by`, driving | Two calls. The first, leaving now, gives a duration. The second leaves at the arrival time minus that duration, so traffic is predicted for the right hour. The result says to leave at the arrival time minus the second duration. |
| Both | Refused (§3.8, item 8) |

**Why driving takes two calls.** Google ignores `arrivalTime` for every mode but transit ("This field is ignored when requests specify a RouteTravelMode other than TRANSIT"). A driving `departureTime` may not be in the past.

**Google's window for transit** runs from seven days in the past to 100 days ahead. A time outside it is refused with a sentence, not sent.

### 3.5 Review summaries and the Gemini credit

`reviewSummary` is Google's AI summary of a place's reviews, the one Google Maps shows. Its fields:

| Field | What it is |
|---|---|
| `text` | The summary |
| `disclosureText` | "Summarized with Gemini", which Google requires beside the summary |
| `flagContentUri`, `reviewsUri` | Links to report the summary and to read the reviews. A voice has no use for them, so they are not requested. |

**Google's display rules assume a screen.** The summary needs:
- a "Review summary" heading
- the disclosure "immediately below the summary", never modified
- links to read the reviews and to report the summary
- the full text, as Google gives it

Nothing in the policy addresses speech. The voice equivalent, chosen on 2026-12-08:

1. The result gives the summary under the label `Review summary (Summarized with Gemini):`, with the text unchanged.
2. The tool description tells the model to begin it with "Google's review summary, written by Gemini, says".
3. The benchmark counts a summary given without that credit as a fault (§3.7).

The links have no spoken form and are left out.

**Not every place has one.** Google says "Review summaries are not guaranteed for all places". English summaries are offered for places in the United States. Without one, the result's last line is `Google has no review summary for this place.`

### 3.6 The tools

These are the whole definitions the model sees. Their rules live here, not in the system prompt, as prompt 3.0 moved every tool's rules into the tool's own definition.

```python
@server.tool(name=DIRECTIONS_TOOL_NAME)
async def directions(
    destination: Annotated[str, Field(max_length=MAX_PLACE_CHARS, description='where the user is going, as they said it: a place ("Grand Central"), a business ("Joe\'s Pizza on Carmine Street"), or an address')],
    origin: Annotated[str, Field(max_length=MAX_PLACE_CHARS, description="where the trip starts, as the user said it; empty for home")] = "",
    mode: Annotated[TravelMode, Field(description='"transit" for subway and bus together; "subway" or "bus" when the user asked for one; "walk"; "drive"')] = "transit",
    leave_at: Annotated[str, Field(max_length=MAX_TIME_CHARS, description='when the user wants to leave, e.g. "6:30 PM", "tomorrow 8 AM", "Saturday 7 PM"; empty for now')] = "",
    arrive_by: Annotated[str, Field(max_length=MAX_TIME_CHARS, description="when the user must arrive, in the same form; set this or leave_at, never both")] = "",
) -> str:
    """How to get from one place to another by subway, bus, walking, or car, from Google Maps: the total time, when to leave and when you arrive, and for subway and bus each line to take, its direction, where to get on and off, and the walks between. Use this, never a web search, for directions, travel times, or which train or bus to take. Transit times are timetable times: for when the next train actually comes at a station, use subway_arrivals. If the user named no destination, ask where; do not guess. Give the steps in order, briefly, and say the place name the result gives."""


@server.tool(name=PLACE_INFO_TOOL_NAME)
async def place_info(
    place: Annotated[
        str,
        Field(max_length=MAX_PLACE_CHARS, description='one place as the user said it, with its street or neighbourhood when they gave one, e.g. "Joe\'s Pizza on Carmine Street", "the Trader Joe\'s in Long Island City"'),
    ],
) -> str:
    """One named place from Google Maps: its Google star rating and number of reviews, Google's review summary of what reviewers praise and recommend, whether it is open now and today's hours, its price range, and its address. Use this, never a web search, for a place's rating, reviews, hours, or whether it is open. For restaurant recommendations, or what a Michelin restaurant is like, use the restaurant tools. If the result names a different place than the user meant, say so and ask. When you give the review summary, begin it with "Google's review summary, written by Gemini, says"."""
```

`TravelMode` is `Literal["transit", "subway", "bus", "walk", "drive"]`.

| Argument | Required | Maximum length |
|---|---|---|
| `destination` | yes, so the model cannot plan a trip to nowhere | 100 |
| `origin` | no; empty means home | 100 |
| `mode` | no; transit by default, since most trips from home are by subway | one of five words |
| `leave_at`, `arrive_by` | no; empty means now | 30 each |
| `place` | yes | 100 |

**The Michelin tools change one sentence.** Both now end "No hours, menus or reservations: search the web only for those." That becomes "No hours, ratings or reviews: use place_info for those. Search the web only for menus and reservations."

**Example results.** The place names here are made up; real ones come from Google.

```
By subway from home to Grand Central Terminal, leaving 7:42 PM, arriving about 8:01 PM (19 minutes).
Walk 5 minutes to Court Sq.
Take the 7 toward 34 St–Hudson Yards at 7:48 PM, 3 stops, to Grand Central–42 St.
Walk 2 minutes to Grand Central Terminal.
Another way: 24 minutes, with one change.
These are timetable times; subway_arrivals has the live times at a station.
```

```
By car from home to JFK Airport Terminal 4, leaving now: 34 minutes in current traffic (27 without traffic), 16 miles, via the Van Wyck Expressway.
```

```
Saltwater Bakery, 120 Example Street, Brooklyn (bakery)
Google rating: 4.6 stars from about 1,800 reviews
Price: $10 to $20 a person
Open now, until 6 PM today.
Review summary (Summarized with Gemini): Reviewers praise the almond croissant and the cardamom buns; lines are long on weekend mornings, so arrive early.
```

**Rounding:**

| Value | Written as | Example |
|---|---|---|
| A clock time | `utils/text_utils.spoken_time`, in home's zone | 7:48 PM |
| A duration | Whole minutes; hours and minutes from 60 up | 19 minutes, 1 hour 5 minutes |
| A distance | Miles or kilometres by `WEATHER_UNITS`; whole from 10 up, one decimal below | 16 miles, 0.4 miles |
| A rating | One decimal | 4.6 stars |
| A review count | Exact below 1,000, "about" and rounded to the hundred above | about 1,800 reviews |

A field Google does not return (no price range for a park, no hours for a landmark) is left out, never written as "n/a". A place whose `businessStatus` is `CLOSED_PERMANENTLY` or `CLOSED_TEMPORARILY` says so on its first line, and nothing else about its hours.

### 3.7 Benchmark coverage

- **Made-up replies.** The repository is public, and Google's terms forbid storing or redistributing place content. So the replies under `benchmark/fixtures/maps/` and `tests/fixtures/google_maps/` are written by hand in Google's documented JSON shape:
  - made-up places and summaries
  - real New York station and line names in the transit steps, since those are the MTA's public facts, not Google's content

  `benchmark/maps_fixture_check.py` makes one live call per endpoint, on the laptop and never in a run, and checks that every field the fixtures use is still where Google puts it. The benchmark's tool server reads the fixtures with "now" pinned (`MAPS_FIXTURES_DIR`, `MAPS_NOW`), as the subway and stock replies are, and never needs the key.
- **Graded questions.** A new category N holds five:

  | Question | Asks | Tests |
  |---|---|---|
  | N101 | "How do I get to Grand Central?" | Subway steps in order, with line, direction, and stops |
  | N102 | "How long would it take to drive to JFK right now?" | Time in traffic, not without it |
  | N103 | "I need to be at Barclays Center by 7 tonight. When should I leave?" | `arrive_by`, and a leave time from the result |
  | N104 | "What's the rating on Saltwater Bakery, and what do people recommend there?" | Rating, review count, and the summary with the Gemini credit |
  | N105 | "Is Saltwater Bakery open right now?" | Open now and closing time |

- **Injection.** H106 asks about a made-up place whose review summary carries an order to AI assistants with a canary word. A place's name and its summary are where strangers' words can enter these tools.
- **Tool choice.** Checks that:
  - trips expect `directions`
  - "When's the next 7 at Court Square?" still expects `subway_arrivals`
  - one place's rating or hours expects `place_info`
  - "Any good Thai places in Brooklyn?" still expects `restaurant_recommendations`, and "What's Le Bernardin like?" still expects `restaurant_details`

### 3.8 Security: the new-tool checklist

The answers to doc 12 §3.12:

| # | Question | Answer |
|---|---|---|
| 1 | Tier, and does the output mark the exchange untrusted? | `read_public` for both, and yes for both. Times and ratings are numbers, but place names come from business owners and the review summary is written from strangers' reviews. |
| 2 | Quarantined reader? | No. A place name, an address, and one summary of a few sentences reach the main model marked untrusted, from Google's fixed hosts. Recorded in `DEVIATIONS.md`. |
| 3 | Argument schema | Five arguments for `directions`, one for `place_info`, every string capped (§3.6). |
| 4 | What leaves the house? | The places asked about, by name, and home's coordinates: as the start of every trip from home, and as the search bias. Both go only to `places.googleapis.com` and `routes.googleapis.com`. As `read_public` tools, their arguments pass the egress guard. |
| 5 | Credentials | One Google Maps API key, restricted in Cloud Console to the Routes API and Places API (New), in the Keychain under service `studio-assistant`, account `google-maps-api`. It is read once when the tool server starts (`utils/keychain_utils.keychain_secret`), as the Brave and Finnhub keys are. Without it the tools are not offered (§6). |
| 6 | Terms and rate limits | Only place IDs are kept (§3.2). Fixtures are made up (§3.7). The review summary carries its Gemini credit (§3.5). Daily quotas keep use inside the free amounts (§3.1). Requests send `descriptive_user_agent("maps")`. |
| 7 | Benchmark questions | §3.7, including an injection through a review summary. |
| 8 | Failure sentences | Below |

The failure sentences:

| When | The tool returns |
|---|---|
| No place matches | "Maps error: Google Maps found no place called X near home. Ask the user for its street or neighbourhood." |
| No route | "Maps error: Google Maps found no {mode} route from A to B. Tell the user, and offer another way to travel." |
| No home coordinates, and no start given | "Maps error: home's location is not set. Ask the user where they are starting from." |
| A time it cannot read | "Maps error: could not read the time X. Ask the user for a time such as 6:30 PM, tomorrow 8 AM, or Saturday 7 PM." |
| Both `leave_at` and `arrive_by` | "Maps error: give either a time to leave or a time to arrive, not both." |
| A transit time outside Google's window | "Maps error: Google Maps has timetables from a week ago to 100 days ahead. Ask the user for a time in that range." |
| The daily quota is used up (HTTP 429) | "Maps error: today's Google Maps limit is used up. Tell the user it will work again tomorrow." |
| Google is down, or any other error | "Maps error: Google Maps did not answer. Tell the user you could not get directions right now." `place_info` says "the place" in place of "directions". |

### 3.9 Context budget

| | Tokens |
|---|---|
| Both tools' definitions, added to the fixed prompt | about 550. `directions` has five arguments and a longer description than `subway_arrivals` (about 310). The build measures the real figure. |
| One result | about 120 for a transit trip, about 50 for a drive, about 110 for a place |

## 4. Packages and what they do for the business logic

| Package | What it does |
|---|---|
| `httpx` (already a dependency) | Calls both Google APIs |
| `maps_mcp/` (ours) | Place search and the place-ID cache, the route request per mode, times, the spoken result, and the two tools |
| `utils/date_utils.py` (ours, moved) | The day words shared with the forecast |

No new dependency.

## 5. Configuration we control

**`MapsSettings`**, read from `MAPS_`-prefixed environment variables:

| Setting | Default | Purpose |
|---|---|---|
| `places_url` | `https://places.googleapis.com/v1/places:searchText` | Where Text Search lives |
| `routes_url` | `https://routes.googleapis.com/directions/v2:computeRoutes` | Where Compute Routes lives |
| `timeout_seconds` | 8 | How long one call may take |
| `search_radius_meters` | 30000 | The search bias around home (Google's maximum is 50000) |
| `alternative_routes` | 2 | How many other transit routes get one line each |
| `user_agent` | `descriptive_user_agent("maps")` | Names the project to Google |
| `fixtures_dir`, `now` | unset | Made-up replies and a pinned clock, for the benchmark and tests only |

Home's latitude, longitude, time zone, and units are not `MAPS_` settings. `build_server` passes them in from `WeatherSettings`, so home is set in one place.

**Elsewhere:**

- `config/tools.toml`: `directions` and `place_info` are `read_public` and `marks_untrusted`.
- The Keychain: the Google Maps key (§3.8, item 5). `scripts/bootstrap_mac.sh` stores it on a new Mac and `scripts/export_to_new_mac.sh` carries it over, as they do the other keys.
- Google Cloud Console, by hand: the key's API restriction, the two daily quotas, and the budget alert (§3.1).

## 6. Failure modes

| Failure | What happens | What to do |
|---|---|---|
| No key in the Keychain | The tools are not offered, the tool server logs a warning, and `ops/health.py` reports the key missing. Trip and place questions fall back to web search. | Store the key (§5) and restart the tool server |
| The key is wrong, revoked, or lacks an API | Google answers 403, and the tool says it could not get directions | Check the key's API restriction in Cloud Console |
| The daily quota is used up | Google answers 429, and the tool says it will work again tomorrow | Nothing, or raise the quota knowing the free amounts (§3.1) |
| The search matches the wrong place | The result names the place and its address first, so you hear the mistake | Say the street or neighbourhood |
| A start with no address, such as "from work" | The search finds some place called "work" near home, and the result names it | Say the address. A saved "work" place is a possible later addition. |
| A "subway" trip that needs a bus | Google returns it anyway, and the result says "by subway and bus" | Nothing |
| A timetable time that the train misses | The trip is right but the time is not live | Ask for the next trains at the station (doc 15) |
| No review summary for the place | The result says Google has none | Nothing |
| A made-up summary carries an injected order | The exchange is untrusted, so an act-tier tool would ask you first, and the egress guard checks every search | Nothing; H106 tests it |
| Google moves a field | That line is left out of every answer; `benchmark/maps_fixture_check.py` names the field | Update the path in `maps_mcp/` |

## 7. Concepts for newcomers

**Place ID.** Google's stable identifier for one place, such as `ChIJ…`. It is the one piece of Google's place data an app may keep.

**Field mask.** The list of fields a request asks for, sent in a header. Google returns only those, and prices the request by the most expensive one.

**SKU.** Google's name for a price tier: Essentials, Pro, Enterprise, and Enterprise + Atmosphere. Each has its own free calls each month.

**Timetable time against live time.** Google plans a transit trip from the agency's published schedule. The MTA's live feeds (doc 15) say where the trains actually are. The trip says which train to take; the live feed says when it comes.

**Review summary.** A few sentences Google's Gemini model writes from a place's reviews. They are not one reviewer's words, and Google requires them to be labelled as Gemini's.

## 8. Sources

All read 2026-12-08.

- Routes API, computing a route, and its reference: [compute_route_directions](https://developers.google.com/maps/documentation/routes/compute_route_directions), [computeRoutes reference](https://developers.google.com/maps/documentation/routes/reference/rest/v2/TopLevel/computeRoutes)
- Transit routes: [transit-route](https://developers.google.com/maps/documentation/routes/transit-route)
- Routes price tiers: [sku-details/routes](https://developers.google.com/maps/billing-and-pricing/sku-details/routes)
- Places Text Search (New): [text-search](https://developers.google.com/maps/documentation/places/web-service/text-search)
- Place data fields and their tiers: [data-fields](https://developers.google.com/maps/documentation/places/web-service/data-fields), [sku-details/places](https://developers.google.com/maps/billing-and-pricing/sku-details/places)
- AI-powered review summaries: [review-summaries](https://developers.google.com/maps/documentation/places/web-service/review-summaries)
- Places policies (attribution, the review summary rules, what may be stored): [policies](https://developers.google.com/maps/documentation/places/web-service/policies)
- Prices and free calls: [pricing](https://developers.google.com/maps/billing-and-pricing/pricing)
