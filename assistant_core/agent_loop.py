"""The agent loop: prompt the model, run any tools it asks for, prompt again, stream the spoken answer. Same code in the benchmark and the product."""

import asyncio
import itertools
import json
import random
import re
import time
from collections.abc import AsyncIterator
from datetime import date

from assistant_core.llm_client import LLMClient
from assistant_core.memory import ConversationMemory, NoMemory
from assistant_core.models import (
    CALCULATOR_TOOL_NAMES,
    MOVIES_TOOL_NAMES,
    NEWSLETTERS_TOOL_NAMES,
    PRICE_TRACKING_TOOL_NAMES,
    REDDIT_TOOL_NAMES,
    REDDIT_UNAVAILABLE_PREFIX,
    RESTAURANTS_TOOL_NAMES,
    SEARCH_TOOL_NAMES,
    SHOWS_TOOL_NAMES,
    SPORTS_TOOL_NAMES,
    STOCKS_TOOL_NAMES,
    SUBWAY_TOOL_NAMES,
    UPDATES_TOOL_NAMES,
    WEATHER_TOOL_NAMES,
    AgentEvent,
    AgentPolicy,
    AnswerDelta,
    Completion,
    Done,
    FillerSpoken,
    GenerationStats,
    MalformedToolCall,
    Message,
    RetriedReply,
    Role,
    TextDelta,
    ToolCall,
    ToolCallRecord,
    ToolCallRequest,
    ToolFinished,
    ToolStarted,
    Transcript,
)
from assistant_core.prompts import (
    DETAILED_ANSWER_WORD_LIMIT,
    SILENCE_MARKER,
    WORD_LIMIT_AFTER_TOOLS_LINE,
    per_question_block,
    question_with_block,
    system_prompt,
    word_limit_after_tools_line,
    word_limit_for,
)
from assistant_core.router import decide_route, directive_for, route_to_offered_tools, tool_round_cap
from assistant_core.tool_guards import GuardedToolBox, ToolRefused, load_tool_table, speaks_its_result, untrusted_block_opening
from assistant_core.tools import ToolBox
from utils.spoken_reading_utils import is_reading, shortened_reading

EMPTY_COMPLETION_RETRIES = 1
MALFORMED_RETRIES = 1
REPEATED_CALL_NOTE = "You already made this exact call for this question; here is its result again. Use it rather than calling again."
# A calculator-only round takes milliseconds and returns one short line, so it does not count toward the tool round cap and a chain of dependent
# math steps runs to the end; this ceiling only stops a model that keeps calculating in a loop.
CALCULATOR_ROUND_CEILING = 8
TOOL_LIMIT_NOTICE = "Tool call limit reached. Answer the user now with what you already know; do not call any more tools."
CUT_TO_FIT_NOTE = "(The rest was cut to fit. Answer the user now from what is here; do not call any more tools.)"
# Search results measured 3.6 characters a token on average with Qwen's tokenizer, and as few as 2 on pages of tables and numbers;
# counting three keeps most cuts inside the room, and each message adds its template markers.
CHARS_PER_TOKEN_ESTIMATE = 3
WORD_LIMIT_NOTE_TOKENS = len(WORD_LIMIT_AFTER_TOOLS_LINE.format(words=DETAILED_ANSWER_WORD_LIMIT)) // CHARS_PER_TOKEN_ESTIMATE + 2  # room kept for the note after the results
MESSAGE_MARKER_TOKENS = 10
TOOL_UNREACHABLE_NOTICE = "The web search tool is unavailable right now. Tell the user you could not check the web, then answer from your own knowledge with that caveat."
# A sentence end counts only once the space after it has arrived, so "$3." or "version 2." at the end of a streamed chunk does not close the answer.
SENTENCE_END = re.compile(r"[.!?][\"')\]]?\s")
WORD = re.compile(r"\S+")
# Gemma 4 now and then writes its tool call as text ("<tool_call> search_and_read(query=...)", "<execute_tool> ...") instead of calling the tool.
MARKUP_START = "<"
WRITTEN_TOOL_CALL = re.compile(r"^\s*<\|?\s*(tool_call|execute_tool|tool_code|function_call)\b", re.IGNORECASE)
# search_and_read joins its pages with a blank line, each starting with its rank: "[2] Title".
PAGE_SECTION_START = re.compile(r"\n\n(?=\[\d+\] )")
SECTION_SEPARATOR_LENGTH = 2
UNTRUSTED_OPENING = re.compile(r'^<untrusted source="[^"]*">\n')
UNTRUSTED_CLOSING = "\n</untrusted>"


class SpeechHold:
    """Holds back the start of a model reply while it could still be the silence marker, so a reply that is only the marker is never spoken.
    The moment the text stops matching the marker, everything held is released at once, so an ordinary answer is spoken without delay. A reply
    that starts with markup is held to its end, since no spoken answer starts with "<"; it may be a tool call written as text."""

    def __init__(self) -> None:
        self._held_parts: list[str] = []
        self._released = False

    def release(self, text: str) -> str:
        """The text that may be spoken now: nothing while the reply so far could still be the marker or is markup, then everything held plus this chunk."""
        if self._released:
            return text
        self._held_parts.append(text)
        held_text = "".join(self._held_parts)
        if SILENCE_MARKER.startswith(held_text.strip()) or held_text.lstrip().startswith(MARKUP_START):
            return ""
        self._released = True
        return held_text

    def leftover(self) -> str:
        """At the end of the reply: held text that is neither the silence marker nor a written tool call, which may now be spoken."""
        held_text = "".join(self._held_parts)
        if self._released or held_text.strip() == SILENCE_MARKER or WRITTEN_TOOL_CALL.match(held_text):
            return ""
        return held_text


class ToolRoundAllowance:
    """The tool rounds this exchange may still run: the cap counts rounds that call any tool besides the calculator, and calculator-only rounds have their own ceiling."""

    def __init__(self, max_tool_rounds: int) -> None:
        self._max_tool_rounds = max_tool_rounds
        self._tool_rounds = 0
        self._calculator_rounds = 0

    def allows(self, calls: list[ToolCall]) -> bool:
        if uses_only_the_calculator(calls):
            return self._calculator_rounds < CALCULATOR_ROUND_CEILING
        return self._tool_rounds < self._max_tool_rounds

    def count(self, calls: list[ToolCall]) -> None:
        if uses_only_the_calculator(calls):
            self._calculator_rounds += 1
        else:
            self._tool_rounds += 1


def uses_only_the_calculator(calls: list[ToolCall]) -> bool:
    return all(call.name in CALCULATOR_TOOL_NAMES for call in calls)


def calls_that_raise_the_word_limit(records: list[ToolCallRecord]) -> int:
    """Every call except the calculator's: its result is a step toward a number, not another fact to say."""
    return sum(1 for record in records if record.call.name not in CALCULATOR_TOOL_NAMES)


class ModelReply:
    """What one call to the model produced, collected while its events are streamed onward."""

    def __init__(self) -> None:
        self.text_parts: list[str] = []
        self.tool_calls: list[ToolCall] = []
        self.malformed: list[str] = []
        self.completion: Completion | None = None
        self.speech_hold = SpeechHold()

    @property
    def text(self) -> str:
        return "".join(self.text_parts)

    @property
    def is_silence(self) -> bool:
        return self.text.strip() == SILENCE_MARKER


class SpokenAnswerCap:
    """Soft word cap: past the budget, speech stops at the end of the current sentence, and the rest of the answer is dropped."""

    def __init__(self, word_budget: int) -> None:
        self._word_budget = word_budget
        self._closed = False
        self.truncated = False
        self.spoken_parts: list[str] = []

    def admit(self, text: str) -> str:
        if self._closed:
            self.truncated = self.truncated or bool(text.strip())
            return ""
        admitted = self._text_through_closing_sentence(text)
        self.truncated = bool(text[len(admitted) :].strip())
        self.spoken_parts.append(admitted)
        return admitted

    def _text_through_closing_sentence(self, text: str) -> str:
        # Count words over everything spoken so far: a streamed chunk can carry half a word, or only the space after a sentence's full stop.
        spoken_before = "".join(self.spoken_parts)
        answer_so_far = spoken_before + text
        words = list(WORD.finditer(answer_so_far))
        if len(words) <= self._word_budget:
            return text
        closing_sentence_end = SENTENCE_END.search(answer_so_far, words[self._word_budget].start())
        if closing_sentence_end is None:
            return text
        self._closed = True
        return text[: closing_sentence_end.end() - len(spoken_before)]

    @property
    def spoken_text(self) -> str:
        return "".join(self.spoken_parts).strip()


async def run(conversation: list[Message], llm: LLMClient, tools: ToolBox, policy: AgentPolicy, memory: ConversationMemory | None = None, today: date | None = None) -> AsyncIterator[AgentEvent]:
    """One exchange. today is pinned only by the benchmark, whose sports questions were recorded on a fixed day."""
    started = time.perf_counter()
    conversation = within_history_window(without_replayed_readings(without_replayed_fillers(conversation, policy)), policy)
    memory = memory or NoMemory()
    tools = GuardedToolBox(tools, load_tool_table(), conversation)
    messages = [Message(role=Role.SYSTEM, content=system_prompt()), *conversation]
    transcript = Transcript(model=llm.model_name, system_prompt=system_prompt(), conversation=list(conversation))
    cap = SpokenAnswerCap(policy.word_budget)
    tool_specs = await load_tool_specs(tools, transcript)
    transcript.tool_specs = tool_specs
    directive = None
    if policy.route_questions and tool_specs:
        route_started = seconds_since(started)
        transcript.route = route_to_offered_tools(await decide_route(llm, conversation, policy), tool_specs)
        transcript.route.started_seconds = route_started
        directive = directive_for(transcript.route)
    question = latest_question(conversation)
    answer_before = previous_answer(conversation)
    transcript.per_question_block = per_question_block(today or date.today(), word_limit_for(question, previous_answer=answer_before), directive, memory.get_context(conversation))
    spoken_question = put_block_before_question(messages, transcript.per_question_block)
    rounds = ToolRoundAllowance(tool_round_cap(transcript.route, policy.max_tool_rounds))
    runner = ToolCallRunner(tools, policy, started)
    reading = None
    for round_index in itertools.count():
        reply = ModelReply()
        async for event in stream_model_reply(llm, messages, tool_specs, policy, reply, cap, transcript, started):
            yield event
        if may_ask_again(reply, transcript):
            set_aside_unusable_reply(reply, transcript, round_index)
            reply = ModelReply()
            async for event in stream_model_reply(llm, messages, tool_specs, policy, reply, cap, transcript, started):
                yield event
        record_model_reply(transcript, reply, messages)
        if not reply.tool_calls:
            break
        round_allowed = rounds.allows(reply.tool_calls)
        if not round_allowed or transcript.hit_context_limit:
            transcript.hit_tool_round_cap = not round_allowed
            messages.extend(limit_notices(reply.tool_calls))
            reply = ModelReply()
            async for event in stream_model_reply(llm, messages, tool_specs, policy, reply, cap, transcript, started):
                yield event
            record_model_reply(transcript, reply, messages)
            break
        rounds.count(reply.tool_calls)
        async for event in execute_tool_calls(runner, reply.tool_calls, round_index, messages, transcript, policy):
            yield event
        reading = reading_to_speak(reply.tool_calls, transcript.tool_call_records)
        if reading:
            for event in spoken_reading(reading, messages, transcript, started):
                yield event
            break
        if not next_request_fits(messages, transcript, policy):
            cut_last_results_to_fit(messages, transcript, policy)
        if not uses_only_the_calculator(reply.tool_calls):
            add_word_limit_after_results(messages, word_limit_for(question, calls_that_raise_the_word_limit(transcript.tool_call_records), answer_before))
    restore_spoken_question(messages, spoken_question)
    finish_transcript(transcript, reply, cap, messages, started)
    if reading:
        record_reading(transcript, reading)
    transcript.untrusted = tools.untrusted
    memory.remember(transcript.conversation)
    yield Done(transcript=transcript)


def without_replayed_fillers(conversation: list[Message], policy: AgentPolicy) -> list[Message]:
    """Earlier answers come back from Home Assistant with the filler sentence in front but without the tool call it covered for. Left in, they show
    the model a run of turns that announce a lookup and then answer with none, and a small model copies that instead of calling the tool."""
    fillers = policy.every_filler_phrase
    return [without_leading_filler(message, fillers) if message.role == Role.ASSISTANT else message for message in conversation]


def without_leading_filler(message: Message, fillers: list[str]) -> Message:
    """The answer alone, after every filler line in front of it (a Reddit answer can carry three); a turn that is nothing but fillers stays as it was,
    so the history keeps one assistant turn after each question."""
    answer = message.content
    while filler := leading_filler(answer, fillers):
        answer = answer.removeprefix(filler).strip()
    return message.model_copy(update={"content": answer}) if answer and answer != message.content else message


def leading_filler(text: str, fillers: list[str]) -> str | None:
    return next((filler for filler in fillers if text.startswith(filler)), None)


def without_replayed_readings(conversation: list[Message]) -> list[Message]:
    """A replayed reading, about 500 words, as its opening and closing lines: what was read and what comes next, all "continue" needs."""
    return [shortened_reading_turn(message) if message.role == Role.ASSISTANT else message for message in conversation]


def shortened_reading_turn(message: Message) -> Message:
    shortened = shortened_reading(message.content)
    return message.model_copy(update={"content": shortened}) if shortened else message


def within_history_window(conversation: list[Message], policy: AgentPolicy) -> list[Message]:
    """The current question and the last few exchanges before it, each one a question and the replies after it. Home Assistant replays every earlier
    answer as bare text, and the longer that run of tool-less answers grows, the more the model answers from it instead of calling a tool."""
    question_indexes = [index for index, message in enumerate(conversation) if message.role == Role.USER]
    questions_kept = policy.history_exchanges + 1
    if len(question_indexes) <= questions_kept:
        return list(conversation)
    return conversation[question_indexes[-questions_kept] :]


def reply_is_empty(reply: ModelReply) -> bool:  # deslop: allow-comments
    """True when the model produced neither words nor a tool call. Gemma 4 on Ollama does this about one answer in seven: it writes a tool call with
    a small formatting slip, Ollama's parser drops it without reporting anything, and the reply arrives empty. Read aloud, that is silence, so the
    loop asks once more before giving up."""
    return reply.completion is not None and not reply.text_parts and not reply.tool_calls and not reply.malformed


def reply_is_broken(reply: ModelReply) -> bool:
    """The only output was an unparseable or written-out tool call, which left in the history would teach the model the broken format (design doc v2/04 section 3.3)."""
    if reply.completion is None or reply.tool_calls:
        return False
    return (bool(reply.malformed) and not reply.text_parts) or bool(WRITTEN_TOOL_CALL.match(reply.text))


def may_ask_again(reply: ModelReply, transcript: Transcript) -> bool:
    if reply_is_empty(reply):
        return transcript.empty_completion_retries < EMPTY_COMPLETION_RETRIES
    return reply_is_broken(reply) and transcript.malformed_retries < MALFORMED_RETRIES


def set_aside_unusable_reply(reply: ModelReply, transcript: Transcript, round_index: int) -> None:
    """Count the reply and keep its cost, its thinking, and any broken call on the transcript, but leave it out of the messages the model sees next."""
    if reply_is_empty(reply):
        transcript.empty_completion_retries += 1
    else:
        transcript.malformed_retries += 1
        transcript.malformed_tool_calls.extend(reply.malformed or [reply.text])
    transcript.model_calls.append(reply.completion.stats)
    transcript.retried_replies.append(RetriedReply(round_index=round_index, message=reply.completion.message))


def latest_question(conversation: list[Message]) -> str:
    return next((message.content for message in reversed(conversation) if message.role == Role.USER), "")


def previous_answer(conversation: list[Message]) -> str:
    """The reply spoken before the latest question, which a request to repeat it sets the word limit by."""
    question_index = max((index for index, message in enumerate(conversation) if message.role == Role.USER), default=0)
    return next((message.content for message in reversed(conversation[:question_index]) if message.role == Role.ASSISTANT and message.content), "")


def put_block_before_question(messages: list[Message], block: str) -> tuple[int, Message] | None:
    """Prefix the latest user message with the per-question block and return where it was and what was said, so the history keeps the words as spoken.
    Earlier questions are replayed without their blocks, so the prompt departs from the cached one only at the previous question (design doc v2/02 3.3)."""
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].role == Role.USER:
            spoken = messages[index]
            messages[index] = spoken.model_copy(update={"content": question_with_block(spoken.content, block)})
            return index, spoken
    return None


def restore_spoken_question(messages: list[Message], spoken_question: tuple[int, Message] | None) -> None:
    if spoken_question is not None:
        index, spoken = spoken_question
        messages[index] = spoken


async def load_tool_specs(tools: ToolBox, transcript: Transcript) -> list:
    try:
        return await tools.list_tools()
    except Exception as error:
        transcript.error = f"tool server unavailable: {error}"
        return []


async def stream_model_reply(
    llm: LLMClient, messages: list[Message], tool_specs: list, policy: AgentPolicy, reply: ModelReply, cap: SpokenAnswerCap, transcript: Transcript, started: float
) -> AsyncIterator[AgentEvent]:
    call_started = seconds_since(started)
    async for event in llm.chat(messages, tool_specs, policy):
        if isinstance(event, TextDelta):
            reply.text_parts.append(event.text)
            speakable = reply.speech_hold.release(event.text)
            spoken = cap.admit(speakable) if speakable else ""
            if spoken:
                mark_first_spoken(transcript, started)
                yield AnswerDelta(text=spoken)
        elif isinstance(event, ToolCallRequest):
            if transcript.time_to_first_spoken_seconds is None and not speaks_its_result(event.call.name):  # one filler per exchange; a reading's first line says what comes
                mark_first_spoken(transcript, started)
                transcript.filler_text = filler_for(event.call.name, policy)
                yield FillerSpoken(text=transcript.filler_text)
            reply.tool_calls.append(event.call)
        elif isinstance(event, MalformedToolCall):
            reply.malformed.append(event.raw)
        elif isinstance(event, Completion):
            event.stats.started_seconds = call_started
            reply.completion = event
    leftover = reply.speech_hold.leftover()
    spoken = cap.admit(leftover) if leftover else ""
    if spoken:
        mark_first_spoken(transcript, started)
        yield AnswerDelta(text=spoken)


def filler_for(tool_name: str, policy: AgentPolicy) -> str:
    """The sentence spoken while the first tool of an exchange runs: a web line for search tools, a forecast line for the weather, a numbers line for
    sports, a listings line for shows and for movies, a Michelin line for restaurants, a newsletters line, a train line for the subway, a markets line for stocks, an updates line, a tracker line for tracked prices, a Reddit line, a math line for everything else.
    """
    if tool_name in SEARCH_TOOL_NAMES:
        phrases = policy.filler_phrases
    elif tool_name in WEATHER_TOOL_NAMES:
        phrases = policy.weather_filler_phrases
    elif tool_name in SPORTS_TOOL_NAMES:
        phrases = policy.sports_filler_phrases
    elif tool_name in SHOWS_TOOL_NAMES:
        phrases = policy.shows_filler_phrases
    elif tool_name in MOVIES_TOOL_NAMES:
        phrases = policy.movies_filler_phrases
    elif tool_name in RESTAURANTS_TOOL_NAMES:
        phrases = policy.restaurants_filler_phrases
    elif tool_name in NEWSLETTERS_TOOL_NAMES:
        phrases = policy.newsletters_filler_phrases
    elif tool_name in SUBWAY_TOOL_NAMES:
        phrases = policy.subway_filler_phrases
    elif tool_name in STOCKS_TOOL_NAMES:
        phrases = policy.stocks_filler_phrases
    elif tool_name in UPDATES_TOOL_NAMES:
        phrases = policy.updates_filler_phrases
    elif tool_name in PRICE_TRACKING_TOOL_NAMES:
        phrases = policy.prices_filler_phrases
    elif tool_name in REDDIT_TOOL_NAMES:
        phrases = policy.reddit_filler_phrases
    else:
        phrases = policy.calculate_filler_phrases
    return random.choice(phrases or policy.filler_phrases)


def mark_first_spoken(transcript: Transcript, started: float) -> None:
    if transcript.time_to_first_spoken_seconds is None:
        transcript.time_to_first_spoken_seconds = time.perf_counter() - started


def seconds_since(started: float) -> float:
    """Where a step starts on the exchange's timeline, which the exchange dashboard draws (design doc v2/13 section 3.2)."""
    return time.perf_counter() - started


def record_model_reply(transcript: Transcript, reply: ModelReply, messages: list[Message]) -> None:
    transcript.malformed_tool_calls.extend(reply.malformed)
    transcript.tool_call_count += len(reply.tool_calls)
    if reply.completion is None:
        raise RuntimeError("model client ended its stream without a Completion event")
    transcript.model_calls.append(reply.completion.stats)
    if transcript.time_to_first_token_seconds is None:
        transcript.time_to_first_token_seconds = reply.completion.stats.time_to_first_token_seconds
    messages.append(reply.completion.message)


async def execute_tool_calls(runner: "ToolCallRunner", calls: list[ToolCall], round_index: int, messages: list[Message], transcript: Transcript, policy: AgentPolicy) -> AsyncIterator[AgentEvent]:
    """Runs one turn's calls. A Reddit call still running after a few seconds gets the still-trying line, and one that never reached Reddit the
    could-not-reach line, each at most once an exchange, so the user is not left in silence while Arctic Shift retries."""
    for call in calls:
        yield ToolStarted(call=call)
    turn = asyncio.ensure_future(runner.run_turn(calls, round_index))
    if any(call.name in REDDIT_TOOL_NAMES for call in calls) and not await finished_within(turn, policy.still_trying_after_seconds):
        for notice in notices_not_yet_spoken(transcript, policy.reddit_still_trying_phrases):
            yield notice
    for tool_call_record in await turn:
        transcript.tool_call_records.append(tool_call_record)
        messages.append(Message(role=Role.TOOL, content=tool_call_record.result, tool_call_id=tool_call_record.call.id, tool_name=tool_call_record.call.name))
        yield ToolFinished(call=tool_call_record.call, seconds=tool_call_record.seconds, error=tool_call_record.error)
        if reddit_was_unreachable(tool_call_record):
            for notice in notices_not_yet_spoken(transcript, policy.reddit_unavailable_phrases):
                yield notice


def reading_to_speak(calls: list[ToolCall], records: list[ToolCallRecord]) -> str | None:
    """The text to speak as it is: the round's only call went to a tool that speaks its result, ran, was not a repeat (whose note would be spoken),
    and returned a reading rather than a failure sentence, which goes back to the model to explain."""
    if len(calls) != 1 or not speaks_its_result(calls[0].name):
        return None
    record = records[-1]
    if record.refused or record.error or record.repeated:
        return None
    text = without_untrusted_wrapper(record.result)
    return text if is_reading(text) else None


def without_untrusted_wrapper(result: str) -> str:
    return UNTRUSTED_OPENING.sub("", result, count=1).removesuffix(UNTRUSTED_CLOSING)


def spoken_reading(reading: str, messages: list[Message], transcript: Transcript, started: float) -> list[AnswerDelta]:
    """The reading a paragraph at a time, outside the spoken-answer cap, and kept as the assistant's turn in place of a model answer."""
    mark_first_spoken(transcript, started)
    messages.append(Message(role=Role.ASSISTANT, content=reading))
    return [AnswerDelta(text=f"{paragraph}\n") for paragraph in reading.split("\n")]


async def finished_within(task: asyncio.Future, seconds: float) -> bool:
    done, _ = await asyncio.wait({task}, timeout=seconds)
    return bool(done)


def notices_not_yet_spoken(transcript: Transcript, phrases: list[str]) -> list[FillerSpoken]:
    """One of the phrases, spoken as a filler and kept on the transcript, unless one of them was already spoken this exchange."""
    if not phrases or set(phrases) & set(transcript.tool_notices):
        return []
    notice = random.choice(phrases)
    transcript.tool_notices.append(notice)
    return [FillerSpoken(text=notice)]


def reddit_was_unreachable(tool_call_record: ToolCallRecord) -> bool:
    """Whether the tool's own first words, inside the untrusted block the guard wraps Reddit's text in, say Arctic Shift never answered."""
    name = tool_call_record.call.name
    tool_text = tool_call_record.result.removeprefix(untrusted_block_opening(name))
    return name in REDDIT_TOOL_NAMES and not tool_call_record.repeated and tool_text.startswith(REDDIT_UNAVAILABLE_PREFIX)


class ToolCallRunner:
    """Runs the calls of one model turn at the same time, and answers a call already made for this question from its first result instead of the network."""

    def __init__(self, tools: ToolBox, policy: AgentPolicy, exchange_started: float) -> None:
        self._tools = tools
        self._policy = policy
        self._exchange_started = exchange_started
        self._first_results: dict[str, ToolCallRecord] = {}

    async def run_turn(self, calls: list[ToolCall], round_index: int) -> list[ToolCallRecord]:
        """One record per call, in the order the model asked. The calls of a turn start together, so they share the turn's start."""
        turn_started = seconds_since(self._exchange_started)
        records = await asyncio.gather(*(execute_one_call(self._tools, call, round_index, self._policy) for call in self._calls_not_yet_made(calls)))
        ran_now = {record.call.id: record for record in records}
        self._first_results.update({call_key(record.call): record for record in records})
        answered = [ran_now.get(call.id) or repeat_of(self._first_results[call_key(call)], call, round_index) for call in calls]
        return [record.model_copy(update={"started_seconds": turn_started}) for record in answered]

    def _calls_not_yet_made(self, calls: list[ToolCall]) -> list[ToolCall]:
        """The first of each distinct call in this turn that no earlier turn of the question made, in the order the model asked."""
        first_of_each: dict[str, ToolCall] = {}
        for call in calls:
            first_of_each.setdefault(call_key(call), call)
        return [call for key, call in first_of_each.items() if key not in self._first_results]


def call_key(call: ToolCall) -> str:
    return f"{call.name}:{json.dumps(call.arguments, sort_keys=True, default=str)}"


def repeat_of(first: ToolCallRecord, call: ToolCall, round_index: int) -> ToolCallRecord:
    return ToolCallRecord(round_index=round_index, call=call, result=f"{REPEATED_CALL_NOTE}\n{first.result}", seconds=0.0, refused=first.refused, repeated=True)


async def execute_one_call(tools: ToolBox, call: ToolCall, round_index: int, policy: AgentPolicy) -> ToolCallRecord:
    call_started = time.perf_counter()
    try:
        result = await asyncio.wait_for(tools.call(call), timeout=policy.tool_timeout_seconds)
        return ToolCallRecord(round_index=round_index, call=call, result=result, seconds=time.perf_counter() - call_started)
    except ToolRefused as refusal:
        return ToolCallRecord(round_index=round_index, call=call, result=str(refusal), seconds=time.perf_counter() - call_started, refused=True)
    except Exception as error:
        return ToolCallRecord(round_index=round_index, call=call, result=TOOL_UNREACHABLE_NOTICE, seconds=time.perf_counter() - call_started, error=f"{type(error).__name__}: {error}")


def next_request_fits(messages: list[Message], transcript: Transcript, policy: AgentPolicy) -> bool:
    """Whether the next request, with its reply, stays within the context budget: llama-server refuses a prompt longer than its context outright.
    The last request's counted prompt plus an estimate of what was added since (the model's reply and the tool results)."""
    last_prompt_tokens = transcript.model_calls[-1].prompt_tokens if transcript.model_calls else None
    if last_prompt_tokens is None:
        return True
    added_tokens = sum(estimated_tokens(message) for message in messages[last_reply_index(messages) :])
    return last_prompt_tokens + added_tokens + WORD_LIMIT_NOTE_TOKENS + policy.max_output_tokens <= policy.context_tokens


def estimated_tokens(message: Message) -> int:
    arguments = "".join(json.dumps(call.arguments) for call in message.tool_calls)
    return (len(message.content) + len(arguments)) // CHARS_PER_TOKEN_ESTIMATE + MESSAGE_MARKER_TOKENS


def last_reply_index(messages: list[Message]) -> int:
    return max(index for index, message in enumerate(messages) if message.role == Role.ASSISTANT)


def cut_last_results_to_fit(messages: list[Message], transcript: Transcript, policy: AgentPolicy) -> None:
    """Cuts the last round's tool results down to the room left in the context, so the model answers from the start of every result instead of
    from none of them. The context is then full, so the model must answer next; the transcript's tool call records keep the results whole."""
    result_indices = range(last_reply_index(messages) + 1, len(messages))
    room_in_characters = room_left_for_results(messages, transcript, policy) * CHARS_PER_TOKEN_ESTIMATE
    shares = fair_shares([len(messages[index].content) for index in result_indices], room_in_characters)
    for index, share in zip(result_indices, shares):
        messages[index] = messages[index].model_copy(update={"content": cut_result_to_length(messages[index].content, share)})
    transcript.hit_context_limit = True


def room_left_for_results(messages: list[Message], transcript: Transcript, policy: AgentPolicy) -> int:
    reply_index = last_reply_index(messages)
    result_markers = MESSAGE_MARKER_TOKENS * (len(messages) - reply_index - 1)
    used_tokens = transcript.model_calls[-1].prompt_tokens + estimated_tokens(messages[reply_index]) + result_markers + WORD_LIMIT_NOTE_TOKENS + policy.max_output_tokens
    return max(policy.context_tokens - used_tokens, 0)


def add_word_limit_after_results(messages: list[Message], word_limit: int) -> None:
    """Each tool call besides the calculator's raises the word limit, so it is restated after the last result, the last thing the model reads before answering, where it
    leaves the cached prompt before it untouched. The note before the question could count only the question."""
    last_result = messages[-1]
    messages[-1] = last_result.model_copy(update={"content": f"{last_result.content}\n\n{word_limit_after_tools_line(word_limit)}"})


def fair_shares(lengths: list[int], room: int) -> list[int]:
    """Splits the room evenly, except that a piece shorter than its even share keeps its whole length and leaves the rest to the longer pieces."""
    shares = [0] * len(lengths)
    remaining = room
    shortest_first = sorted(range(len(lengths)), key=lambda position: lengths[position])
    for handed_out, position in enumerate(shortest_first):
        shares[position] = min(lengths[position], remaining // (len(lengths) - handed_out))
        remaining -= shares[position]
    return shares


def cut_result_to_length(content: str, length: int) -> str:
    """A search result lists several pages one after another; each page keeps its own opening part, so a cut never drops the later pages whole.
    The untrusted wrapper's tags stay whole, so the model still sees where the stranger's text starts and ends."""
    if len(content) <= length:
        return content
    opening_match = UNTRUSTED_OPENING.match(content)
    opening = opening_match.group(0) if opening_match else ""
    closing = UNTRUSTED_CLOSING if opening and content.endswith(UNTRUSTED_CLOSING) else ""
    sections = PAGE_SECTION_START.split(content[len(opening) : len(content) - len(closing)])
    room_for_sections = max(length - len(opening) - len(closing) - len(CUT_TO_FIT_NOTE) - SECTION_SEPARATOR_LENGTH * len(sections), 0)
    shares = fair_shares([len(section) for section in sections], room_for_sections)
    kept = [section[:share] for section, share in zip(sections, shares) if share]
    return opening + "\n\n".join([*kept, CUT_TO_FIT_NOTE]) + closing


def limit_notices(calls: list[ToolCall]) -> list[Message]:
    return [Message(role=Role.TOOL, content=TOOL_LIMIT_NOTICE, tool_call_id=call.id, tool_name=call.name) for call in calls]


def finish_transcript(transcript: Transcript, reply: ModelReply, cap: SpokenAnswerCap, messages: list[Message], started: float) -> None:
    transcript.final_answer = reply.text.strip()
    transcript.stayed_silent = reply.is_silence
    transcript.spoken_text = cap.spoken_text
    transcript.truncated = cap.truncated
    transcript.conversation = [message for message in messages if message.role != Role.SYSTEM]
    transcript.total_seconds = time.perf_counter() - started


def record_reading(transcript: Transcript, reading: str) -> None:
    """The exchange ended on a tool round, so the answer is the reading; left empty, the exchange would be logged as failed."""
    transcript.final_answer = reading
    transcript.spoken_text = reading


def total_output_tokens(stats: list[GenerationStats]) -> int:
    return sum(call.output_tokens or 0 for call in stats)
