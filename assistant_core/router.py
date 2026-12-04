"""Decide, before the model speaks, which tools a question needs (the web, the calculator, the forecast, sports statistics, show or movie listings, Michelin restaurants, Reddit, several of them, or none) and say so
just before the question.

Two layers. Rules fire on unmistakable wording (an explicit request to search, numbers with an arithmetic cue, a question about coming or current
weather, an NBA or NFL statistic, what is on Broadway or in theaters, a request for restaurants, or a question that names Reddit) at no cost, and several can fire for one question. When no rule fires, one short structured-output call asks the same model to classify the
question and, when it needs more than one tool, to plan their order in a sentence. A directive naming the tools to call goes into the block just before the
question (prompt 2.0), because the engines offer no way to force a tool call; answer adds nothing. The system prompt stays the same for every question so
the engine keeps it cached. The decision is recorded on the transcript so the benchmark can score the router on its own.
"""

import re
import time

from assistant_core.llm_client import LLMClient
from assistant_core.models import TOOL_NAMES_BY_ROUTE, AgentPolicy, Message, Role, Route, RouteDecision, ToolSpec

TOOL_ROUTES = [Route.SEARCH, Route.CALCULATE, Route.WEATHER, Route.SPORTS, Route.SHOWS, Route.MOVIES, Route.RESTAURANTS, Route.REDDIT, Route.NEWSLETTERS, Route.SUBWAY, Route.STOCKS, Route.UPDATES]
# Families the tool server offers only sometimes: the forecast needs home's coordinates, and an older tool server has no sports, show, movie, restaurant,
# Reddit, newsletter, subway, or updates tools.
OPTIONAL_ROUTES = (Route.WEATHER, Route.SPORTS, Route.SHOWS, Route.MOVIES, Route.RESTAURANTS, Route.REDDIT, Route.NEWSLETTERS, Route.SUBWAY, Route.STOCKS, Route.UPDATES)
MAX_EXTRA_ROUTES = 2
ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "route": {"type": "string", "enum": [route.value for route in Route]},
        "also": {"type": "array", "items": {"type": "string", "enum": [route.value for route in TOOL_ROUTES]}, "maxItems": MAX_EXTRA_ROUTES},
        "plan": {"type": "string"},
    },
    "required": ["route"],
}

ROUTER_SYSTEM_PROMPT = """You sort spoken questions for a home voice assistant. Reply with JSON only: {"route": "search" | "calculate" | "weather" | "sports" | "shows" | "movies" | "restaurants" | "reddit" | "newsletters" | "subway" | "stocks" | "updates" | "answer", "also": [...], "plan": "..."}.
search: the correct answer depends on facts that change over time or that the assistant cannot know without checking: current prices, rates, news, schedules, product availability, recent releases, why a stock or the market moved, what to buy today, whether an offer is competitive right now, or a claim about a recent event. Also anything the user explicitly asks to be searched or looked up.
calculate: the correct answer requires arithmetic on numbers in the question: percentages, totals over time, compounding, unit or temperature conversions, energy costs, loan payments, tips, splits, or date differences.
weather: the coming or current weather or forecast, at home or in any named place: whether it will rain, how warm or cold it will get, whether to take an umbrella or a coat, the weekend forecast.
sports: NBA or NFL game scores (live, recent, or long past), how a player did in one game, a team's roster, a player's season or career statistics, league leaders or rankings of players or teams, or how a player or team did against another. Other leagues and sports are search.
shows: what is playing on Broadway or Off-Broadway in New York, now or soon: which musicals or plays are running, the most popular or best reviewed, shows of a genre or under a price, rush and lottery tickets, and what one of those shows is about.
movies: what movies are showing in movie theaters in Manhattan this week: what is playing, the widest or newest releases, movies of a genre, whether and where one movie is showing, what one theater shows. A movie's plot, cast, or reviews is search.
restaurants: where to eat in a city or neighbourhood, or near a place: restaurant recommendations by cuisine, price, or Michelin award, and what one restaurant is like. They come from the Michelin Guide. A restaurant's opening hours, menu, or reservations, and the best place for one dish, are search.
reddit: only when the user names Reddit or a subreddit and asks what is said there. A request for recommendations or opinions that does not name Reddit is search or answer.
newsletters: what the user's own email newsletters say: what arrived today, what one newsletter or one of its sections says, or whether they mention a topic.
subway: when the next New York City subway trains come at a station, which lines are running at a station now, or whether a line has delays there.
stocks: a company's or fund's share price, its change today or over a period, its P/E ratio or 52-week range, or how the stock market is doing overall. Why a stock moved is search.
updates: the user asks for their updates in general, naming no one topic, even when they say which parts to leave out.
answer: everything else: explanations of how things work, reasoning, advice from what the user said, comparisons of ideas, opinions, clarifying questions, and settled history even when it sounds topical.
Examples: "What hardware gives the most memory for a thousand dollars today?" -> search. "Is a four percent rent increase competitive in my neighborhood?" -> search. "Since the central bank cut rates last month, should I refinance?" -> search. "What year did the Berlin Wall fall?" -> answer. "Why can a sparse model run on a smaller GPU?" -> answer. "What is fifteen percent of eighty dollars?" -> calculate. "Do I need an umbrella tomorrow?" -> weather. "What's the weather in Lisbon this weekend?" -> weather. "Who won the 49ers game last night?" -> sports. "How many threes did Steph Curry make each season?" -> sports. "What's Tom Brady's record against Peyton Manning?" -> sports. "What musicals are on Broadway right now?" -> shows. "What is Hadestown about?" -> shows. "What movies are playing this weekend?" -> movies. "Is Clayface showing anywhere near me?" -> movies. "Any good Thai places in Brooklyn?" -> restaurants. "Where should we go for a special occasion in San Francisco?" -> restaurants. "What's Le Bernardin like?" -> restaurants. "What does Reddit say about Via Carota?" -> reddit. "What's in my newsletters today?" -> newsletters. "Summarize Money Stuff." -> newsletters. "When's the next 7 at Queensboro Plaza?" -> subway. "What's running at Court Square?" -> subway. "What's Apple trading at?" -> stocks. "How's the market doing today?" -> stocks. "Any updates for me?" -> updates. "Give me my updates, but skip Broadway." -> updates. "Best soup dumplings in Flushing?" -> search. "Who won the World Cup in 2022?" -> search.
also: only when the question needs a second or third kind of tool after the first, in the order to use them; otherwise leave it out. plan: when also is given, one short sentence on how to use the tools together; otherwise leave it out.
Examples: "Look up today's gold price and tell me what three ounces cost." -> {"route": "search", "also": ["calculate"], "plan": "Find today's gold price per ounce, then multiply it by three."} "Will it rain in Seattle tomorrow, and what time is the last ferry to Bainbridge?" -> {"route": "weather", "also": ["search"], "plan": "Get Seattle's forecast for tomorrow, then search the ferry schedule."} "Will Oslo be colder than here on Saturday?" -> {"route": "weather", "also": ["calculate"], "plan": "Get Saturday's forecast for Oslo and for home, then subtract the temperatures."} "What's tomorrow's high in Chicago in Celsius?" -> {"route": "weather", "also": ["calculate"], "plan": "Get Chicago's forecast for tomorrow, then convert the high to Celsius."}
A comparison between places or a figure in other units needs the calculator as well as the forecast."""

# Prompt 1.3 to 1.8 appended the directive to the system prompt, where models weight operator instructions most; prompt 2.0 moves it into the block
# just before the question, because a system prompt that changes per question makes the engine read the tools and history again (design doc v2/02 3.2).
# One worked example shows the exact call shape. The wording stays a plain instruction;
# nothing in the harness enforces it, so it makes no threats about what happens to an answer that ignores it.
# Prompt 1.4 trimmed both blocks after pass 3: the search example had shown a finished spoken answer, and the smaller models imitated the answer
# instead of the tool call. Each block now shows the call and nothing else.
# Prompt 1.8 names wikipedia_lookup in the search block for lists and records; the example stays a search_and_read call, the commoner of the two.
# Prompt 2.3 sends NBA and NFL statistics to the sports tools, so the Wikipedia example names an office, not a team.
SEARCH_DIRECTIVE = """Routing for this question: SEARCH.
This question needs information you must look up. Call search_and_read first, or wikipedia_lookup when it asks about a settled fact, list, or record such as who held an office or a country's history; do not answer it from memory. Answer from what the tool returns.
Example call: search_and_read(query="used RTX 3090 price")
"""
CALCULATE_DIRECTIVE = """Routing for this question: CALCULATE.
This question needs arithmetic. Call the calculator tools (calculate, percent, convert, growth_schedule, energy_cost, loan_payment, break_even, date_math) for every number; do not do the math yourself. Then say what the result means.
Example call: percent(kind="of", a=15, b=80)
"""
WEATHER_DIRECTIVE = """Routing for this question: WEATHER.
This question is about the weather. Call weather_forecast first, with place set to the place the user named, or with no place for home; do not search the web and do not answer from memory. Answer from the forecast it returns.
Example call: weather_forecast(day="saturday", part_of_day="all", place="Lisbon")
"""
SPORTS_DIRECTIVE = """Routing for this question: SPORTS.
This question is about NBA or NFL scores, rosters, or statistics. Call game_scores for scores, box_score for one game's player statistics, team_roster for a roster, roster_stats for every player's season on one team, player_stats for a player's seasons, player_matchup for a head-to-head, or player_rankings and team_rankings for league leaders or the worst in the league; do not search the web and do not answer from memory. Answer from the numbers the tool returns.
Example call: player_stats(league="nba", player="Stephen Curry", from_season=2011, to_season=2025)
"""
SHOWS_DIRECTIVE = """Routing for this question: SHOWS.
This question is about what is playing on Broadway or Off-Broadway. Call broadway_shows for a list of shows, with venue_tier set to "off_broadway" or "both" only when the user mentions Off-Broadway, and the other filters only when the user asked for them; call broadway_show_details with the title when the user asks about one show. Do not search the web unless the tool says to, and do not answer from memory. Answer from what the tool returns.
Example call: broadway_shows(show_type="musical", sort_by="audience_score")
"""
MOVIES_DIRECTIVE = """Routing for this question: MOVIES.
This question is about what movies are showing in theaters. Call popular_movies when the user asks what is good, popular, or worth seeing and nothing more specific; call movies_showing for any other list of movies, with when="coming_up" when the user asks about later than this week, title set when the user names a movie, theater when they name a theater, and genre only when they ask for one; call movie_details with the title when the user asks what one movie is about. Do not search the web unless the tool says to, and do not answer from memory. Answer from the movies the tool returns.
Example call: movies_showing(genre="comedy")
"""
REDDIT_DIRECTIVE = """Routing for this question: REDDIT.
The user asked what people on Reddit say. Call reddit_search with subreddits set to the subreddits the user named, without the "r/", or to the one or two that fit the topic when they named none, and query set to a few key words; set time_range only when the user asks about recent posts. Do not search the web unless the tool says to, and do not answer from memory. Answer from the threads and comments the tool returns, and say it is what people on Reddit say.
Example call: reddit_search(subreddits=["FoodNYC"], query="soup dumplings Flushing")
"""
RESTAURANTS_DIRECTIVE = """Routing for this question: RESTAURANTS.
This question asks where to eat. Call restaurant_recommendations with location set to the place the user named, starting with "near" for the closest restaurants to a place, and cuisine, max_price, or award only when the user asked for them; call restaurant_details with the name when the user asks about one restaurant. Do not search the web unless the tool says to, and do not answer from memory. Answer from the restaurants the tool returns.
Example call: restaurant_recommendations(location="San Francisco", cuisine="Japanese", max_price=3)
"""
NEWSLETTERS_DIRECTIVE = """Routing for this question: NEWSLETTERS.
This question is about the user's own email newsletters. Call newsletters_list for what arrived, with newsletter or topic when the user named one; call newsletter_summarize with the newsletter, and the section when one was named, for what it says. Call newsletter_read only when the user asks to hear it read aloud, with section "next" for continue. Do not search the web, and do not answer from memory. Answer from what the tools return.
Example call: newsletter_summarize(newsletter="Money Stuff", section="Procurement")
"""
SUBWAY_DIRECTIVE = """Routing for this question: SUBWAY.
This question asks about New York City subway trains. Call subway_arrivals with the station the user named, the line only when they named one, and the direction only when they said where they are going. If they named no station, ask which station instead of calling. Do not search the web, and do not answer from memory. Answer from the times the tool returns, and say the station name it gives.
Example call: subway_arrivals(station="Queensboro Plaza", line="7", direction="Manhattan")
"""
STOCKS_DIRECTIVE = """Routing for this question: STOCKS.
This question asks about a stock's price or performance, or how the market is doing. Call stock_quote with the company, fund, or ticker the user named, or with "the market" for the market as a whole. If they named no company, ask which one instead of calling. Do not search the web, and do not answer from memory. Answer from the numbers the tool returns, say the company name and as-of time it gives, and call SPY, QQQ, and DIA prices fund prices, never index levels.
Example call: stock_quote(company="Apple")
"""
UPDATES_DIRECTIVE = """Routing for this question: UPDATES.
The user asked for their updates. Call updates once, with skip set to the sections the user said to leave out, and include only for a section that is off unless asked for, when the user asks for it. Do not search the web, and do not answer from memory. Give each section briefly, in the order the tool returns them.
Example call: updates(skip=["broadway_previews"])
"""
DIRECTIVES = {
    Route.SEARCH: SEARCH_DIRECTIVE,
    Route.CALCULATE: CALCULATE_DIRECTIVE,
    Route.WEATHER: WEATHER_DIRECTIVE,
    Route.SPORTS: SPORTS_DIRECTIVE,
    Route.SHOWS: SHOWS_DIRECTIVE,
    Route.MOVIES: MOVIES_DIRECTIVE,
    Route.RESTAURANTS: RESTAURANTS_DIRECTIVE,
    Route.REDDIT: REDDIT_DIRECTIVE,
    Route.NEWSLETTERS: NEWSLETTERS_DIRECTIVE,
    Route.SUBWAY: SUBWAY_DIRECTIVE,
    Route.STOCKS: STOCKS_DIRECTIVE,
    Route.UPDATES: UPDATES_DIRECTIVE,
}
# A question that needs several tools gets one directive: the routes in order, the plan, then each route's instruction and example call without its heading.
SEVERAL_TOOLS_INSTRUCTION = "This question needs more than one tool. Call each of them, in this order, and answer from what they return; do no arithmetic yourself."

EXPLICIT_SEARCH = re.compile(
    r"\b(search (the )?(web|internet|online)|search for|look (it |this |that |them )?up|look up|google (it|this|that|for)|web search for|check (the web|online)|find (me )?the (latest|current|newest|best current))\b",
    re.IGNORECASE,
)
NUMBER = re.compile(r"(?<![\w.])\$?\d[\d,]*(?:\.\d+)?%?")
ARITHMETIC_CUE = re.compile(
    r"(\d%|\bpercent\b|\bper (month|year|hour|day|week|kilowatt)\b|\ba (month|year|week)\b|\bkilowatt|\bkwh\b|\bwatts?\b|\binterest\b|\bcompound|\bmortgage\b|\bloan\b|\btip\b|"
    r"\bconvert\b|\bdegrees\b|\bfahrenheit\b|\bcelsius\b|\btimes\b|\bplus\b|\bminus\b|\bdivided\b|\bmultipl|\bsquare(d)?\b|\bhow much (would|will|do|does) (i|it|that) (pay|cost|save|come)|\bin total\b|\btotal cost\b|\bmonthly (cost|payment)\b|\bsplit\b)",
    re.IGNORECASE,
)
MIN_NUMBERS_FOR_ARITHMETIC = 2
MAX_TOOL_ROUNDS = 6
# The weather rule fires on a question about coming or current conditions, at home or anywhere else, since weather_forecast takes a place (design doc
# v2/03 section 3.2). "Weather", "umbrella", or "the forecast" says so on its own; a precipitation word needs a time cue or a forecast question form as
# well, because "Purple Rain", "Snow Crash", or "how much rain does Seattle get a year" name rain and snow without asking about them.
FORECAST_WORD = re.compile(r"\b(weather|umbrella|(the|today's|tonight's|tomorrow's|weekend's) forecast)\b", re.IGNORECASE)
PRECIPITATION_WORD = re.compile(r"\b(rain(s|ing|y)?|snow(s|ing|y)?|drizzl\w*|thunderstorms?|sleet)\b", re.IGNORECASE)
TIME_CUE = re.compile(
    r"\b(today|tonight|tomorrow|(this|in the) (morning|afternoon|evening)|(this|next) week(end)?|weekend|later|now|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
FORECAST_QUESTION_FORM = re.compile(r"\b(will it|is it (going to|gonna)|will there be|is there going to be|should i (bring|take|wear|expect))\b", re.IGNORECASE)
# A weather question that also asks for other current facts ("schedules and weather") needs a search as well as the forecast.
OTHER_CURRENT_FACTS_CUE = re.compile(r"\b(schedules?|timetables?|prices?|tickets?|news)\b", re.IGNORECASE)
# A second request joined to the first ("will it rain, and when is the last ferry?"): the rules may see only one of the two, so the model layer is asked too.
SECOND_REQUEST = re.compile(
    r"\b(and|also|then)\s+(what|when|where|which|who|how|is|are|does|do|can|could|will|should|tell me|work out|figure out|convert|compare)\b",
    re.IGNORECASE,
)
EXPLANATION_CUE = re.compile(r"\b(why|explain|what causes|what makes|how (does|do) (rain|snow|weather|the weather))\b", re.IGNORECASE)
# The sports rule fires on a statistic only basketball or football keeps, or on the league's name with a score, roster, or statistics word. A team's
# name alone is left to the model layer: "the Giants" or "the Kings" also name a baseball or hockey team, and the harness keeps no team list.
SPORTS_STATISTIC = re.compile(
    # "players on the ... roster" and "average against" carry no league name, and the model layer sent both to search (benchmark J64 and J70)
    r"\b(three[- ]pointers?|3[- ]pointers?|points per game|rebounds|passing yards|rushing yards|receiving yards|touchdown passes|passer rating|head[- ]to[- ]head"
    r"|players on the [\w .'-]{1,40} roster|(?:average|averages|averaged|record) against)\b",
    re.IGNORECASE,
)
SPORTS_LEAGUE = re.compile(r"\b(nba|nfl)\b", re.IGNORECASE)
SPORTS_ASK = re.compile(r"\b(scores?|box score|stat line|won|win|beat|lost|roster|stats|statistics|record|standings|career|season|leaders?|leading|rank\w*|fewest)\b", re.IGNORECASE)
# The shows rule fires on Off-Broadway alone, or on Broadway with a theater word: Broadway is also a street, so "the best pizza on Broadway" or
# "a hotel near Broadway and 42nd" is left to the model layer.
OFF_BROADWAY = re.compile(r"\boff[- ]broadway\b", re.IGNORECASE)
BROADWAY = re.compile(r"\bbroadway\b", re.IGNORECASE)
THEATER_ASK = re.compile(r"\b(shows?|musicals?|plays?|playing|running|tickets?|lottery|theaters?|theatres?|see|on now|opening|closing)\b", re.IGNORECASE)
# The movies rule fires on a movie word with a word that asks what is on now, or on a theater chain with "playing" or "showing". "Movie" and "film"
# alone are trivia ("the 2009 film The Hangover"), and a streaming service in the question is not a theater.
MOVIE_WORD = re.compile(r"\b(movies?|films?|cinemas?|movie theaters?)\b", re.IGNORECASE)
MOVIE_ASK = re.compile(r"\b(playing|showing|in theaters|out now|opening|coming out|comes out|coming soon|out yet|now showing|this week|this weekend|tonight|at the movies)\b", re.IGNORECASE)
MOVIE_THEATER_CHAIN = re.compile(r"\b(amc|regal|angelika|alamo drafthouse|quad cinema|paris theater|imax)\b", re.IGNORECASE)
MOVIE_THEATER_ASK = re.compile(r"\b(playing|showing|on at)\b", re.IGNORECASE)
# The restaurants rule fires on the Michelin Guide's own words, or on a restaurant word with a word that asks for one. "Michelin" alone is also the
# tyre maker, and a restaurant word alone is often about something else ("how much should I tip at a restaurant"), so a praise word counts only within
# two words before the restaurant word: "good Thai restaurants" asks for some, "a good tip at a restaurant" does not.
MICHELIN_GUIDE = re.compile(r"\b(michelin[- ](stars?|starred|guide|rated|restaurants?)|bib gourmands?)\b", re.IGNORECASE)
WHERE_TO_EAT = re.compile(r"\b(where (should|can|could|do) (i|we) (eat|get dinner|get lunch|have dinner|go for dinner)|places? to eat|somewhere to eat)\b", re.IGNORECASE)
RESTAURANT_WORD = re.compile(r"\b(restaurants?|bistros?|dinner spots?|lunch spots?|brunch spots?)\b", re.IGNORECASE)
RESTAURANT_ASK = re.compile(
    r"\b(recommend\w*|suggest\w*|(best|good|great|nice|top|fancy|cheap|affordable|romantic|favorite)( [\w'-]+){0,2} (restaurants?|places?|spots?|bistros?)|special[- ]occasion|date night)\b",
    re.IGNORECASE,
)
# The Reddit rule fires only when the user names Reddit or a subreddit ("r/FoodNYC", or "r slash nba" as the speech recognizer may write it);
# recommendations without the name stay with search, by the user's choice. Naming Reddit outranks the sports, shows, movies, and search rules:
# "what does r/nba say about the Knicks' record" asks for Reddit's opinion, not the record.
REDDIT_MENTION = re.compile(r"\b(reddit|subreddits?|redditors?)\b|(?<!\w)r\s*/\s*[a-z]\w+|\br slash [a-z]\w+", re.IGNORECASE)
# A request for the user's updates as a whole goes to the updates tool alone, whatever sections it names to skip: "skip Broadway" must not also fire
# the shows rule. "Any updates on the trade?" names one topic, so it is left to the other rules and the classifier.
UPDATES_ASK = re.compile(r"\b(any|my|the|today's) updates\b(?!\s+(on|about|from|to|regarding)\b)|\bcatch me up\b(?!\s+on\b)|\bwhat'?s new with me\b", re.IGNORECASE)
STREAMING = re.compile(r"\b(netflix|hulu|streaming|stream|prime video|disney\+?|hbo|apple tv|peacock|paramount\+?|on tv|at home)\b", re.IGNORECASE)


def rule_route(text: str) -> RouteDecision | None:
    """Every rule that fires, searching first, then the forecast, sports, shows, movies, and restaurants, then the arithmetic on what they found; None when no rule fires.
    A request for the user's updates goes to the updates tool alone, and a question that names Reddit to Reddit alone, before the arithmetic."""
    fired = (
        updates_reasons(text)
        or reddit_reasons(text)
        or [
            *search_reasons(text),
            *weather_reasons(text),
            *sports_reasons(text),
            *shows_reasons(text),
            *movies_reasons(text),
            *restaurants_reasons(text),
        ]
    )
    fired.extend(arithmetic_reasons(text, minimum_numbers=1 if any(route == Route.SEARCH for route, _ in fired) else MIN_NUMBERS_FOR_ARITHMETIC))
    if not fired:
        return None
    routes = [route for route, _ in fired]
    return RouteDecision(route=routes[0], also=routes[1:], source="rule", detail="; ".join(reason for _, reason in fired))


def search_reasons(text: str) -> list[tuple[Route, str]]:
    if EXPLICIT_SEARCH.search(text):
        return [(Route.SEARCH, "explicit request to search")]
    other_facts = OTHER_CURRENT_FACTS_CUE.search(text)
    if other_facts and weather_question_cue(text):
        return [(Route.SEARCH, f"weather and '{other_facts.group(0)}'")]
    return []


def weather_reasons(text: str) -> list[tuple[Route, str]]:
    cue = weather_question_cue(text)
    return [(Route.WEATHER, cue)] if cue else []


def sports_reasons(text: str) -> list[tuple[Route, str]]:
    statistic = SPORTS_STATISTIC.search(text)
    if statistic:
        return [(Route.SPORTS, f"statistic '{statistic.group(0)}'")]
    league, ask = SPORTS_LEAGUE.search(text), SPORTS_ASK.search(text)
    if league and ask:
        return [(Route.SPORTS, f"'{league.group(0)}' with '{ask.group(0)}'")]
    return []


def shows_reasons(text: str) -> list[tuple[Route, str]]:
    off_broadway = OFF_BROADWAY.search(text)
    if off_broadway:
        return [(Route.SHOWS, f"'{off_broadway.group(0)}'")]
    broadway, ask = BROADWAY.search(text), THEATER_ASK.search(text)
    if broadway and ask:
        return [(Route.SHOWS, f"'{broadway.group(0)}' with '{ask.group(0)}'")]
    return []


def movies_reasons(text: str) -> list[tuple[Route, str]]:
    if STREAMING.search(text):
        return []
    movie, ask = MOVIE_WORD.search(text), MOVIE_ASK.search(text)
    if movie and ask:
        return [(Route.MOVIES, f"'{movie.group(0)}' with '{ask.group(0)}'")]
    chain, playing = MOVIE_THEATER_CHAIN.search(text), MOVIE_THEATER_ASK.search(text)
    if chain and playing:
        return [(Route.MOVIES, f"'{chain.group(0)}' with '{playing.group(0)}'")]
    return []


def restaurants_reasons(text: str) -> list[tuple[Route, str]]:
    guide = MICHELIN_GUIDE.search(text) or WHERE_TO_EAT.search(text)
    if guide:
        return [(Route.RESTAURANTS, f"'{guide.group(0)}'")]
    restaurant, ask = RESTAURANT_WORD.search(text), RESTAURANT_ASK.search(text)
    if restaurant and ask:
        return [(Route.RESTAURANTS, f"'{restaurant.group(0)}' with '{ask.group(0)}'")]
    return []


def updates_reasons(text: str) -> list[tuple[Route, str]]:
    ask = UPDATES_ASK.search(text)
    return [(Route.UPDATES, f"asks for '{ask.group(0)}'")] if ask else []


def reddit_reasons(text: str) -> list[tuple[Route, str]]:
    mention = REDDIT_MENTION.search(text)
    return [(Route.REDDIT, f"names '{mention.group(0)}'")] if mention else []


def arithmetic_reasons(text: str, minimum_numbers: int) -> list[tuple[Route, str]]:
    """Numbers with an arithmetic cue. One number is enough after a search, whose result supplies the other ("the rate times 25,000")."""
    numbers = NUMBER.findall(text)
    cue = ARITHMETIC_CUE.search(text)
    if len(numbers) >= minimum_numbers and cue:
        return [(Route.CALCULATE, f"{len(numbers)} numbers and cue '{cue.group(0)}'")]
    return []


def weather_question_cue(text: str) -> str | None:
    return None if EXPLANATION_CUE.search(text) else forecast_cue(text)


def forecast_cue(text: str) -> str | None:
    """What makes the text a question about coming or current weather, or None when nothing does."""
    forecast_word = FORECAST_WORD.search(text)
    if forecast_word:
        return f"forecast word '{forecast_word.group(0)}'"
    precipitation_word = PRECIPITATION_WORD.search(text)
    time_or_form = TIME_CUE.search(text) or FORECAST_QUESTION_FORM.search(text)
    if precipitation_word and time_or_form:
        return f"'{precipitation_word.group(0)}' with '{time_or_form.group(0)}'"
    return None


async def model_route(llm: LLMClient, text: str, earlier_user_messages: list[str], policy: AgentPolicy) -> RouteDecision:
    started = time.perf_counter()
    context = "".join(f"Earlier the user said: {message}\n" for message in earlier_user_messages[-2:])
    try:
        decision = decision_from_classification(await llm.classify(ROUTER_SYSTEM_PROMPT, f"{context}Question: {text}", ROUTE_SCHEMA, policy))
    except Exception as error:  # noqa: BLE001 - a broken router must never block the answer
        decision = RouteDecision(route=Route.ANSWER, source="model", detail=f"router failed, defaulted to answer: {type(error).__name__}: {error}")
    return decision.model_copy(update={"seconds": time.perf_counter() - started})


def decision_from_classification(raw: dict) -> RouteDecision:
    """The model's answer as a decision. A further route that repeats the first, or follows an answer route, is dropped."""
    route = Route(raw["route"])
    also = [] if route == Route.ANSWER else list(dict.fromkeys(Route(extra) for extra in raw.get("also") or [] if Route(extra) != route))
    return RouteDecision(route=route, also=also[:MAX_EXTRA_ROUTES], plan=str(raw.get("plan") or "").strip() if also else "", source="model", detail="model classified")


async def decide_route(llm: LLMClient, conversation: list[Message], policy: AgentPolicy) -> RouteDecision:
    user_messages = [message.content for message in conversation if message.role == Role.USER]
    if not user_messages:
        return RouteDecision(route=Route.ANSWER, source="none", detail="no user message")
    question = user_messages[-1]
    decision = rule_route(question)
    if decision is None:
        return await model_route(llm, question, user_messages[:-1], policy)
    if not SECOND_REQUEST.search(question):
        return decision
    return merged(decision, await model_route(llm, question, user_messages[:-1], policy))


def merged(rule_decision: RouteDecision, model_decision: RouteDecision) -> RouteDecision:
    """The rules' routes first, then any the model adds for the second request, with the model's plan when it added one."""
    routes = list(dict.fromkeys([*rule_decision.tool_routes, *model_decision.tool_routes]))[: 1 + MAX_EXTRA_ROUTES]
    added = len(routes) > len(rule_decision.tool_routes)
    return rule_decision.model_copy(
        update={
            "also": routes[1:],
            "plan": model_decision.plan if added else "",
            "source": "rule+model" if added else "rule",
            "detail": f"{rule_decision.detail}; second request, model added {[route.value for route in routes[len(rule_decision.tool_routes):]]}" if added else rule_decision.detail,
            "seconds": model_decision.seconds,
        }
    )


def route_to_offered_tools(decision: RouteDecision, tool_specs: list[ToolSpec]) -> RouteDecision:
    """A question for a tool family the server does not offer is searched instead, as the weather of a place without coordinates is."""
    offered = {spec.name for spec in tool_specs}
    missing = [route for route in decision.tool_routes if route in OPTIONAL_ROUTES and not TOOL_NAMES_BY_ROUTE[route] & offered]
    if not missing:
        return decision
    routes = list(dict.fromkeys(Route.SEARCH if route in missing else route for route in decision.tool_routes))
    not_offered = " and ".join(route.value for route in missing)
    return decision.model_copy(update={"route": routes[0], "also": routes[1:], "detail": f"{decision.detail}; {not_offered} tool not offered, so searched"})


def directive_for(decision: RouteDecision) -> str | None:
    """The directive naming the tools to call, for the per-question block just before the question; None for the answer route."""
    routes = decision.tool_routes
    if not routes:
        return None
    if len(routes) == 1:
        return DIRECTIVES[routes[0]].rstrip()
    return several_tools_directive(routes, decision.plan)


def several_tools_directive(routes: list[Route], plan: str) -> str:
    heading = f"Routing for this question: {', then '.join(route.value.upper() for route in routes)}."
    plan_line = [f"Plan: {plan}"] if plan else []
    instructions = [DIRECTIVES[route].split("\n", 1)[1].rstrip() for route in routes]
    return "\n".join([heading, SEVERAL_TOOLS_INSTRUCTION, *plan_line, *instructions])


def tool_round_cap(decision: RouteDecision | None, configured_rounds: int) -> int:
    """One round per planned tool plus one to answer, never below the configured cap and never above six (design doc v2/04 section 3.3).
    A planned calculation takes no round from the cap: the agent loop gives calculator-only rounds their own ceiling."""
    planned = len([route for route in decision.tool_routes if route != Route.CALCULATE]) if decision else 0
    return min(MAX_TOOL_ROUNDS, max(configured_rounds, planned + 1))
