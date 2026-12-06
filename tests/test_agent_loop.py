import asyncio
import json

from assistant_core import agent_loop
from assistant_core.agent_loop import SpeechHold, SpokenAnswerCap
from assistant_core.llama_server_client import response_request_body
from assistant_core.llm_client import to_ollama_message
from assistant_core.models import AgentEvent, AgentPolicy, AnswerDelta, Done, FillerSpoken, Message, Role, ToolCall, ToolFinished, ToolStarted
from assistant_core.prompts import SILENCE_MARKER, question_with_block
from tests.fakes import FakeToolBox, ScriptedLLM, empty_reply, malformed_reply, mixed_tool_calls_reply, several_tool_calls_reply, text_reply, tool_replies_past_the_cap, tool_reply, with_thinking


async def collect(llm: ScriptedLLM, tools: FakeToolBox, policy: AgentPolicy | None = None) -> list[AgentEvent]:
    conversation = [Message(role=Role.USER, content="What is the fed funds rate?")]
    return [event async for event in agent_loop.run(conversation, llm, tools, policy or AgentPolicy(filler_phrases=["Checking."]))]


async def test_plain_answer_streams_text_and_returns_transcript() -> None:
    llm = ScriptedLLM([text_reply("It is ", "four percent.")])
    events = await collect(llm, FakeToolBox())
    assert [event.text for event in events if isinstance(event, AnswerDelta)] == ["It is ", "four percent."]
    transcript = events[-1].transcript
    assert isinstance(events[-1], Done)
    assert transcript.final_answer == "It is four percent."
    assert transcript.tool_call_count == 0
    assert transcript.time_to_first_spoken_seconds is not None
    assert llm.seen_messages[0][0].role == Role.SYSTEM


async def test_tool_call_speaks_filler_before_running_tool_then_answers() -> None:
    llm = ScriptedLLM([tool_reply("fed funds rate"), text_reply("It is 4.25 percent.")])
    tools = FakeToolBox()
    events = await collect(llm, tools)
    kinds = [type(event).__name__ for event in events]
    assert kinds == ["FillerSpoken", "ToolStarted", "ToolFinished", "AnswerDelta", "Done"]
    assert events[0].text == "Checking."
    assert tools.calls[0].arguments == {"query": "fed funds rate"}
    transcript = events[-1].transcript
    assert transcript.tool_call_count == 1
    assert transcript.tool_call_records[0].result.startswith('<untrusted source="search_and_read">\n[1] Source')
    assert transcript.untrusted
    second_call_messages = llm.seen_messages[1]
    assert second_call_messages[-1].role == Role.TOOL
    assert second_call_messages[-1].tool_call_id == "call_0"


async def test_tool_round_cap_forces_a_final_answer() -> None:
    llm = ScriptedLLM([tool_reply("q1"), tool_reply("q2"), tool_reply("q3"), text_reply("Here is what I have.")])
    policy = AgentPolicy(max_tool_rounds=2, filler_phrases=["Checking."])
    events = await collect(llm, FakeToolBox(), policy)
    transcript = events[-1].transcript
    assert transcript.hit_tool_round_cap is True
    assert transcript.tool_call_count == 3
    assert transcript.final_answer == "Here is what I have."
    assert agent_loop.TOOL_LIMIT_NOTICE in [message.content for message in llm.seen_messages[-1]]


def calculator_replies(count: int) -> list[list]:
    return [tool_reply(f"{step} * 2", f"call_calc_{step}", "calculate") for step in range(count)]


async def test_a_calculator_chain_longer_than_the_round_cap_runs_to_the_end() -> None:
    llm = ScriptedLLM([tool_reply("gold price"), *calculator_replies(5), text_reply("Here is the total.")])
    events = await collect(llm, FakeToolBox(), AgentPolicy(max_tool_rounds=2, filler_phrases=["Checking."]))
    transcript = events[-1].transcript
    assert transcript.hit_tool_round_cap is False
    assert transcript.tool_call_count == 6
    assert transcript.final_answer == "Here is the total."


async def test_a_model_that_keeps_calculating_stops_at_the_calculator_ceiling() -> None:
    llm = ScriptedLLM([*calculator_replies(agent_loop.CALCULATOR_ROUND_CEILING + 1), text_reply("Here is what I have.")])
    events = await collect(llm, FakeToolBox())
    transcript = events[-1].transcript
    assert transcript.hit_tool_round_cap is True
    assert transcript.tool_call_count == agent_loop.CALCULATOR_ROUND_CEILING + 1
    assert agent_loop.TOOL_LIMIT_NOTICE in [message.content for message in llm.seen_messages[-1]]


async def test_a_round_that_mixes_search_and_the_calculator_counts_toward_the_cap() -> None:
    llm = ScriptedLLM([mixed_tool_calls_reply("search_and_read", "calculate"), tool_reply("q2", "call_2"), text_reply("Here is what I have.")])
    events = await collect(llm, FakeToolBox(), AgentPolicy(max_tool_rounds=1, filler_phrases=["Checking."]))
    transcript = events[-1].transcript
    assert transcript.hit_tool_round_cap is True
    assert transcript.tool_call_count == 3


async def test_calculator_calls_do_not_raise_the_word_limit() -> None:
    llm = ScriptedLLM([mixed_tool_calls_reply("search_and_read", "calculate"), *calculator_replies(1), text_reply("Done.")])
    await collect(llm, FakeToolBox())
    assert llm.seen_messages[1][-1].content.endswith("the answer word limit is now about 39 spoken words.")
    assert "word limit" not in llm.seen_messages[2][-1].content


async def test_the_last_result_ends_with_the_word_limit_raised_for_each_call_and_the_record_keeps_the_result_alone() -> None:
    llm = ScriptedLLM([several_tool_calls_reply("gold price", "silver price"), text_reply("Done.")])
    events = await collect(llm, FakeToolBox())
    sent = llm.seen_messages[1]
    assert sent[-1].content.endswith("the answer word limit is now about 59 spoken words.")
    assert "word limit" not in sent[-2].content
    assert all("word limit" not in record.result for record in events[-1].transcript.tool_call_records)


async def test_a_request_to_repeat_gets_the_previous_answer_length_as_its_word_limit() -> None:
    llm = ScriptedLLM([text_reply("Nine games tonight.")])
    previous_answer = " ".join(["word"] * 64)
    conversation = [Message(role=Role.USER, content="What NBA games are on?"), Message(role=Role.ASSISTANT, content=previous_answer), Message(role=Role.USER, content="Can you repeat that?")]
    events = [event async for event in agent_loop.run(conversation, llm, FakeToolBox(), AgentPolicy(filler_phrases=["Checking."]))]
    assert "Answer word limit: about 64 spoken words." in events[-1].transcript.per_question_block


CONTEXT_POLICY = AgentPolicy(filler_phrases=["Checking."], context_tokens=16384, max_output_tokens=600)
PAGE_TOO_LONG_TO_FIT = "word " * 8000
TWO_PAGES_TOO_LONG_TO_FIT = f"Read 2 of 8 results for \"q1\".\n\n[1] First page\nURL: https://a.example\n{'alpha ' * 4000}\n\n[2] Second page\nURL: https://b.example\n{'beta ' * 4000}"


async def test_results_that_would_overflow_the_context_are_cut_to_the_room_left() -> None:
    llm = ScriptedLLM([tool_reply("q1", prompt_tokens=6000), text_reply("Here is what I know.")])
    events = await collect(llm, FakeToolBox(result=PAGE_TOO_LONG_TO_FIT), CONTEXT_POLICY)
    transcript = events[-1].transcript
    passed_on = llm.seen_messages[1][-1].content
    assert transcript.hit_context_limit is True and transcript.hit_tool_round_cap is False
    assert passed_on.startswith('<untrusted source="search_and_read">\nword word') and f"{agent_loop.CUT_TO_FIT_NOTE}\n</untrusted>" in passed_on
    assert 6000 + len(passed_on) // agent_loop.CHARS_PER_TOKEN_ESTIMATE + 600 <= 16384
    assert PAGE_TOO_LONG_TO_FIT.strip() in transcript.tool_call_records[0].result
    assert transcript.final_answer == "Here is what I know."


async def test_a_cut_keeps_the_opening_of_every_page_in_a_result() -> None:
    llm = ScriptedLLM([tool_reply("q1", prompt_tokens=6000), text_reply("Here is what I know.")])
    await collect(llm, FakeToolBox(result=TWO_PAGES_TOO_LONG_TO_FIT), CONTEXT_POLICY)
    passed_on = llm.seen_messages[1][-1].content
    assert "[1] First page\nURL: https://a.example\nalpha" in passed_on and "[2] Second page\nURL: https://b.example\nbeta" in passed_on


class ToolBoxWithAResultPerQuery(FakeToolBox):
    def __init__(self, results_by_query: dict[str, str]) -> None:
        super().__init__()
        self._results_by_query = results_by_query

    async def call(self, call: ToolCall) -> str:
        self.calls.append(call)
        return self._results_by_query[call.arguments["query"]]


async def test_results_of_one_round_share_the_room_and_a_short_one_stays_whole() -> None:
    short_result = "The rate is 4.25 percent."
    llm = ScriptedLLM([several_tool_calls_reply("q1", "q2", prompt_tokens=6000), text_reply("Here is what I know.")])
    await collect(llm, ToolBoxWithAResultPerQuery({"q1": short_result, "q2": PAGE_TOO_LONG_TO_FIT}), CONTEXT_POLICY)
    first, second = llm.seen_messages[1][-2].content, llm.seen_messages[1][-1].content
    assert short_result in first and agent_loop.CUT_TO_FIT_NOTE not in first
    assert agent_loop.CUT_TO_FIT_NOTE in second


async def test_with_no_room_left_only_the_note_is_passed_on() -> None:
    llm = ScriptedLLM([tool_reply("q1", prompt_tokens=16000), text_reply("Here is what I know.")])
    await collect(llm, FakeToolBox(result=PAGE_TOO_LONG_TO_FIT), CONTEXT_POLICY)
    assert llm.seen_messages[1][-1].content.startswith(f'<untrusted source="search_and_read">\n{agent_loop.CUT_TO_FIT_NOTE}\n</untrusted>\n\n')


async def test_a_call_after_a_cut_is_not_run_and_the_model_must_answer() -> None:
    llm = ScriptedLLM([tool_reply("q1", prompt_tokens=6000), tool_reply("q2", "call_1"), text_reply("Here is what I know.")])
    tools = FakeToolBox(result=PAGE_TOO_LONG_TO_FIT)
    events = await collect(llm, tools, CONTEXT_POLICY)
    assert [call.arguments["query"] for call in tools.calls] == ["q1"]
    assert agent_loop.TOOL_LIMIT_NOTICE in [message.content for message in llm.seen_messages[-1]]
    assert events[-1].transcript.final_answer == "Here is what I know."


async def test_results_that_fit_the_context_are_passed_on_whole() -> None:
    llm = ScriptedLLM([tool_reply("q1", prompt_tokens=6000), text_reply("It is 4.25 percent.")])
    events = await collect(llm, FakeToolBox(), CONTEXT_POLICY)
    assert events[-1].transcript.hit_context_limit is False
    assert agent_loop.CUT_TO_FIT_NOTE not in llm.seen_messages[1][-1].content


async def test_answer_after_the_tool_round_cap_is_spoken() -> None:
    policy = AgentPolicy(filler_phrases=["Checking."])
    llm = ScriptedLLM([*tool_replies_past_the_cap(policy), text_reply("Here is ", "what I found.")])
    events = await collect(llm, FakeToolBox(), policy)
    spoken = [event.text for event in events if isinstance(event, AnswerDelta)]
    transcript = events[-1].transcript
    assert spoken == ["Here is ", "what I found."]
    assert transcript.spoken_text == "".join(spoken).strip()
    assert transcript.hit_tool_round_cap is True
    assert transcript.final_answer == "Here is what I found."
    assert len(transcript.model_calls) == policy.max_tool_rounds + 2


async def test_answer_after_the_tool_round_cap_is_cut_by_the_word_budget() -> None:
    policy = AgentPolicy(word_budget=3, filler_phrases=["Checking."])
    llm = ScriptedLLM([*tool_replies_past_the_cap(policy), text_reply("One two three four. ", "Five six.")])
    events = await collect(llm, FakeToolBox(), policy)
    transcript = events[-1].transcript
    assert [event.text for event in events if isinstance(event, AnswerDelta)] == ["One two three four. "]
    assert transcript.spoken_text == "One two three four."
    assert transcript.truncated is True
    assert transcript.final_answer == "One two three four. Five six."


async def test_tool_failure_is_reported_to_model_not_raised() -> None:
    llm = ScriptedLLM([tool_reply("q"), text_reply("I could not check the web, but roughly four percent.")])
    events = await collect(llm, FakeToolBox(fail=True))
    finished = next(event for event in events if isinstance(event, ToolFinished))
    assert finished.error is not None and "ConnectionError" in finished.error
    assert events[-1].transcript.tool_call_records[0].result == agent_loop.TOOL_UNREACHABLE_NOTICE


async def test_tool_server_unavailable_still_answers() -> None:
    class DeadToolBox(FakeToolBox):
        async def list_tools(self):
            raise ConnectionError("refused")

    llm = ScriptedLLM([text_reply("Answering from memory.")])
    events = await collect(llm, DeadToolBox())
    transcript = events[-1].transcript
    assert transcript.final_answer == "Answering from memory."
    assert transcript.error is not None and "tool server unavailable" in transcript.error


async def test_word_cap_stops_speech_at_sentence_end() -> None:
    cap = SpokenAnswerCap(word_budget=5)
    spoken = [cap.admit(chunk) for chunk in ["One two three. ", "Four five six seven. ", "Eight nine."]]
    assert spoken == ["One two three. ", "Four five six seven. ", ""]
    assert cap.truncated is True
    assert cap.spoken_text == "One two three. Four five six seven."


async def test_word_cap_counts_a_word_split_across_chunks_once() -> None:
    cap = SpokenAnswerCap(word_budget=4)
    spoken = [cap.admit(chunk) for chunk in ["Twen", "ty one. ", "Two three. ", "Four."]]
    assert spoken == ["Twen", "ty one. ", "Two three. ", "Four."]
    assert cap.truncated is False


async def test_word_cap_ignores_a_decimal_point_at_the_end_of_a_chunk() -> None:
    cap = SpokenAnswerCap(word_budget=2)
    spoken = [cap.admit(chunk) for chunk in ["It costs $3.", "50 a month. ", "Plus tax."]]
    assert spoken == ["It costs $3.", "50 a month. ", ""]
    assert cap.spoken_text == "It costs $3.50 a month."


async def test_word_cap_drops_the_rest_of_the_chunk_after_the_closing_sentence() -> None:
    cap = SpokenAnswerCap(word_budget=2)
    spoken = [cap.admit(chunk) for chunk in ["One two three. Four five", " six."]]
    assert spoken == ["One two three. ", ""]
    assert cap.truncated is True
    assert cap.spoken_text == "One two three."


async def test_word_cap_closes_when_the_space_after_a_full_stop_arrives_in_the_next_chunk() -> None:
    cap = SpokenAnswerCap(word_budget=2)
    spoken = [cap.admit(chunk) for chunk in ["One two three.", " Four five."]]
    assert spoken == ["One two three.", " "]
    assert cap.truncated is True
    assert cap.spoken_text == "One two three."


async def test_multi_exchange_conversation_carries_history() -> None:
    llm = ScriptedLLM([text_reply("Pick 24 GB."), text_reply("Still 24 GB.")])
    tools = FakeToolBox()
    first = [event async for event in agent_loop.run([Message(role=Role.USER, content="16 or 24 GB?")], llm, tools, AgentPolicy())]
    conversation = first[-1].transcript.conversation + [Message(role=Role.USER, content="It costs $400 more.")]
    second = [event async for event in agent_loop.run(conversation, llm, tools, AgentPolicy())]
    roles = [message.role for message in llm.seen_messages[1]]
    assert roles == [Role.SYSTEM, Role.USER, Role.ASSISTANT, Role.USER]
    assert second[-1].transcript.final_answer == "Still 24 GB."
    assert isinstance(second[0], AnswerDelta)
    assert not any(isinstance(event, (FillerSpoken, ToolStarted)) for event in second)


async def test_earlier_answers_reach_the_model_without_the_filler_spoken_before_them() -> None:
    llm = ScriptedLLM([text_reply("It opened in 1936.")])
    conversation = [
        Message(role=Role.USER, content="When was the Golden Gate Bridge built?"),
        Message(role=Role.ASSISTANT, content="One moment, checking the web. It was built from 1933 to 1937."),
        Message(role=Role.USER, content="Checking the forecast. And the Bay Bridge?"),
    ]
    events = [event async for event in agent_loop.run(conversation, llm, FakeToolBox(), AgentPolicy(filler_phrases=["One moment, checking the web."]))]
    sent = llm.seen_messages[0]
    assert sent[2].content == "It was built from 1933 to 1937."
    assert sent[3].content.endswith("The user said: Checking the forecast. And the Bay Bridge?")
    assert events[-1].transcript.conversation[1].content == "It was built from 1933 to 1937."


def test_a_sports_filler_is_dropped_from_a_replayed_answer_like_the_others() -> None:
    replayed = Message(role=Role.ASSISTANT, content="One moment, pulling up the numbers.\n\nStephen Curry made two three-pointers.")
    assert agent_loop.without_replayed_fillers([replayed], AgentPolicy())[0].content == "Stephen Curry made two three-pointers."


def test_a_turn_that_is_only_the_filler_is_kept_as_it_was() -> None:
    filler_only = Message(role=Role.ASSISTANT, content="Let me work that out.")
    assert agent_loop.without_replayed_fillers([filler_only], AgentPolicy()) == [filler_only]


def spoken_exchanges(count: int) -> list[Message]:
    return [message for number in range(1, count + 1) for message in (Message(role=Role.USER, content=f"Question {number}?"), Message(role=Role.ASSISTANT, content=f"Answer {number}."))]


async def test_only_the_last_few_exchanges_reach_the_model_and_the_transcript() -> None:
    llm = ScriptedLLM([text_reply("Answer 6.")])
    conversation = [*spoken_exchanges(5), Message(role=Role.USER, content="Question 6?")]
    events = [event async for event in agent_loop.run(conversation, llm, FakeToolBox(), AgentPolicy(history_exchanges=2))]
    sent = llm.seen_messages[0]
    assert [message.content for message in sent[1:-1]] == ["Question 4?", "Answer 4.", "Question 5?", "Answer 5."]
    assert sent[-1].content.endswith("The user said: Question 6?")
    assert [message.content for message in events[-1].transcript.conversation] == ["Question 4?", "Answer 4.", "Question 5?", "Answer 5.", "Question 6?", "Answer 6."]


def test_an_exchange_keeps_its_tool_turns_and_the_window_starts_at_a_question() -> None:
    call = ToolCall(id="call_1", name="search_and_read", arguments={"query": "bay bridge"})
    looked_up = [
        Message(role=Role.USER, content="When was the Bay Bridge built?"),
        Message(role=Role.ASSISTANT, content="", tool_calls=[call]),
        Message(role=Role.TOOL, content="Opened in 1936.", tool_call_id="call_1", tool_name="search_and_read"),
        Message(role=Role.ASSISTANT, content="It opened in 1936."),
    ]
    conversation = [*spoken_exchanges(3), *looked_up, Message(role=Role.USER, content="And the Golden Gate?")]
    windowed = agent_loop.within_history_window(conversation, AgentPolicy(history_exchanges=1))
    assert windowed == [*looked_up, conversation[-1]]


def test_a_conversation_within_the_window_is_replayed_whole() -> None:
    conversation = [*spoken_exchanges(3), Message(role=Role.USER, content="Question 4?")]
    assert agent_loop.within_history_window(conversation, AgentPolicy(history_exchanges=3)) == conversation
    assert agent_loop.within_history_window(conversation, AgentPolicy(history_exchanges=0)) == [conversation[-1]]


async def test_calculator_call_speaks_the_math_filler_not_the_web_one() -> None:
    llm = ScriptedLLM([tool_reply("18% of 245", tool_name="percent"), text_reply("Forty-four dollars and ten cents.")])
    policy = AgentPolicy(filler_phrases=["Checking the web."], calculate_filler_phrases=["Doing the math."])
    events = await collect(llm, FakeToolBox(), policy)
    assert isinstance(events[0], FillerSpoken)
    assert events[0].text == "Doing the math."


async def test_forecast_call_speaks_the_forecast_filler_not_the_web_one() -> None:
    llm = ScriptedLLM([tool_reply("tomorrow", tool_name="weather_forecast"), text_reply("Dry tomorrow afternoon.")])
    policy = AgentPolicy(filler_phrases=["Checking the web."], weather_filler_phrases=["Checking the forecast."])
    events = await collect(llm, FakeToolBox(), policy)
    assert events[0] == FillerSpoken(text="Checking the forecast.")


async def test_empty_completion_is_retried_once_and_the_retry_answers() -> None:
    llm = ScriptedLLM([empty_reply(), text_reply("Yes, it can.")])
    events = await collect(llm, FakeToolBox())
    transcript = events[-1].transcript
    assert transcript.final_answer == "Yes, it can."
    assert transcript.empty_completion_retries == 1
    assert len(transcript.model_calls) == 2
    assert len(llm.seen_messages) == 2 and llm.seen_messages[1] == llm.seen_messages[0]


async def test_second_empty_completion_is_accepted_as_an_empty_answer() -> None:
    llm = ScriptedLLM([empty_reply(), empty_reply()])
    events = await collect(llm, FakeToolBox())
    transcript = events[-1].transcript
    assert transcript.final_answer == ""
    assert transcript.empty_completion_retries == 1


async def test_filler_is_spoken_once_even_when_tools_run_in_two_rounds() -> None:
    llm = ScriptedLLM([tool_reply("18% of 64.50", "call_0", "percent"), tool_reply("11.61 + 64.50", "call_1", "calculate"), text_reply("Seventy-six eleven.")])
    events = await collect(llm, FakeToolBox())
    assert len([event for event in events if isinstance(event, FillerSpoken)]) == 1
    assert events[-1].transcript.final_answer == "Seventy-six eleven."


def spoken_deltas(events: list[AgentEvent]) -> list[str]:
    return [event.text for event in events if isinstance(event, AnswerDelta)]


async def test_silence_marker_alone_is_never_spoken_and_is_recorded() -> None:
    events = await collect(ScriptedLLM([text_reply(SILENCE_MARKER)]), FakeToolBox())
    transcript = events[-1].transcript
    assert spoken_deltas(events) == []
    assert transcript.stayed_silent is True
    assert transcript.spoken_text == ""
    assert transcript.time_to_first_spoken_seconds is None


async def test_silence_marker_surrounded_by_whitespace_is_still_silence() -> None:
    events = await collect(ScriptedLLM([text_reply(" ", f"{SILENCE_MARKER}", "\n")]), FakeToolBox())
    assert spoken_deltas(events) == []
    assert events[-1].transcript.stayed_silent is True


async def test_an_ordinary_answer_is_released_from_its_first_chunk() -> None:
    events = await collect(ScriptedLLM([text_reply("Canberra ", "is the capital.")]), FakeToolBox())
    assert spoken_deltas(events) == ["Canberra ", "is the capital."]
    assert events[-1].transcript.stayed_silent is False


async def test_an_answer_that_starts_with_the_marker_character_is_spoken_in_full() -> None:
    events = await collect(ScriptedLLM([text_reply(" ", SILENCE_MARKER, " Canberra", " is the capital.")]), FakeToolBox())
    assert spoken_deltas(events) == [f" {SILENCE_MARKER} Canberra", " is the capital."]
    assert events[-1].transcript.stayed_silent is False


def test_silence_hold_releases_everything_held_once_the_text_diverges() -> None:
    hold = SpeechHold()
    assert [hold.release(chunk) for chunk in ["\n", SILENCE_MARKER, "Not silent.", " More."]] == ["", "", f"\n{SILENCE_MARKER}Not silent.", " More."]


async def test_the_model_sees_the_block_before_the_question_but_the_history_keeps_the_words_as_spoken() -> None:
    llm = ScriptedLLM([text_reply("It is four percent.")])
    events = await collect(llm, FakeToolBox())
    sent_question = llm.seen_messages[0][-1].content
    assert sent_question.startswith("<assistant_software_note>\nToday is ") and sent_question.endswith("</assistant_software_note>\nThe user said: What is the fed funds rate?")
    assert "today is" not in llm.seen_messages[0][0].content.lower()
    transcript = events[-1].transcript
    assert transcript.conversation[0].content == "What is the fed funds rate?"


async def test_a_broken_tool_call_is_asked_again_once_and_kept_out_of_the_history() -> None:
    llm = ScriptedLLM([malformed_reply(), text_reply("It is four percent.")])
    transcript = (await collect(llm, FakeToolBox()))[-1].transcript
    assert transcript.final_answer == "It is four percent."
    assert transcript.malformed_retries == 1 and transcript.malformed_tool_calls == ['{"query": "fed funds']
    assert llm.seen_messages[1] == llm.seen_messages[0]
    assert all(message.content != '{"query": "fed funds' for message in transcript.conversation)


class SlowToolBox(FakeToolBox):
    """Counts how many calls are in flight at once."""

    def __init__(self) -> None:
        super().__init__()
        self.in_flight = 0
        self.most_in_flight = 0

    async def call(self, call: ToolCall) -> str:
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        return await super().call(call)


async def test_calls_in_one_turn_run_together_and_their_results_keep_the_order_asked() -> None:
    tools = SlowToolBox()
    events = await collect(ScriptedLLM([several_tool_calls_reply("gold price", "silver price"), text_reply("Done.")]), tools)
    transcript = events[-1].transcript
    assert tools.most_in_flight == 2
    assert [record.call.arguments["query"] for record in transcript.tool_call_records] == ["gold price", "silver price"]
    assert [type(event) for event in events if isinstance(event, (ToolStarted, ToolFinished))] == [ToolStarted, ToolStarted, ToolFinished, ToolFinished]


async def test_a_repeated_call_is_answered_from_the_first_without_reaching_the_tool_again() -> None:
    tools = FakeToolBox()
    llm = ScriptedLLM([several_tool_calls_reply("gold price", "gold price"), tool_reply("gold price", "call_9"), text_reply("Done.")])
    transcript = (await collect(llm, tools))[-1].transcript
    assert [call.arguments["query"] for call in tools.calls] == ["gold price"]
    assert [record.repeated for record in transcript.tool_call_records] == [False, True, True]
    assert transcript.tool_call_records[2].result.startswith(agent_loop.REPEATED_CALL_NOTE)


async def test_a_tool_call_written_as_text_is_never_spoken_and_is_asked_again() -> None:
    written = '<tool_call> search_and_read(query="fed funds rate") </tool_call>'
    llm = ScriptedLLM([text_reply("<tool", "_call> search_and_read", '(query="fed funds rate") </tool_call>'), text_reply("It is four percent.")])
    events = await collect(llm, FakeToolBox())
    assert spoken_deltas(events) == ["It is four percent."]
    transcript = events[-1].transcript
    assert transcript.malformed_retries == 1 and transcript.malformed_tool_calls == [written]
    assert llm.seen_messages[1] == llm.seen_messages[0]


async def test_a_reply_that_starts_with_markup_but_is_not_a_tool_call_is_spoken_at_its_end() -> None:
    events = await collect(ScriptedLLM([text_reply("<3 thanks, ", "glad to help.")]), FakeToolBox())
    assert "".join(spoken_deltas(events)) == "<3 thanks, glad to help."


async def test_every_step_is_stamped_with_its_start_in_the_exchange() -> None:
    """The dashboard draws each step where it ran (design doc v2/13 section 3.2); calls of one turn start together."""
    events = await collect(ScriptedLLM([several_tool_calls_reply("gold price", "silver price"), text_reply("Done.")]), SlowToolBox())
    transcript = events[-1].transcript
    first_call, second_call = transcript.model_calls
    gold, silver = transcript.tool_call_records
    assert transcript.route.started_seconds <= first_call.started_seconds <= gold.started_seconds
    assert gold.started_seconds == silver.started_seconds
    assert second_call.started_seconds >= gold.started_seconds + gold.seconds


async def test_the_transcript_keeps_the_block_and_tool_definitions_the_model_was_sent() -> None:
    llm = ScriptedLLM([text_reply("It is four percent.")])
    transcript = (await collect(llm, FakeToolBox()))[-1].transcript
    assert llm.seen_messages[0][-1].content == question_with_block("What is the fed funds rate?", transcript.per_question_block)
    assert transcript.conversation[0].content == "What is the fed funds rate?"
    assert transcript.per_question_block.startswith("<assistant_software_note>\nToday is") and transcript.per_question_block.endswith("</assistant_software_note>")
    assert [tool.name for tool in transcript.tool_specs] == ["search_and_read"]


def sent_to_the_model(messages: list[Message]) -> str:
    """Every byte either client would send for these messages: llama-server's request body and Ollama's messages."""
    return json.dumps(response_request_body(messages, [], AgentPolicy())) + json.dumps([to_ollama_message(message) for message in messages])


async def test_thinking_is_recorded_and_never_spoken_and_the_plan_behind_a_tool_call_reaches_the_next_round() -> None:
    search_thought, answer_thought = "The rate changes often; search for it.", "The source says 4.25 percent."
    llm = ScriptedLLM([with_thinking(tool_reply("fed funds rate"), search_thought), with_thinking(text_reply("It is 4.25 percent."), answer_thought)])
    events = await collect(llm, FakeToolBox())
    transcript = events[-1].transcript
    spoken = " ".join(event.text for event in events if isinstance(event, (AnswerDelta, FillerSpoken)))
    assert [message.thinking for message in transcript.conversation if message.role == Role.ASSISTANT] == [search_thought, answer_thought]
    assert search_thought not in spoken and answer_thought not in spoken
    assert search_thought in json.dumps(response_request_body(llm.seen_messages[1], [], AgentPolicy()))


async def test_a_reply_asked_again_keeps_its_thinking_on_the_transcript_and_out_of_the_next_request() -> None:
    thought = "Maybe search, maybe not."
    llm = ScriptedLLM([with_thinking(empty_reply(), thought), tool_reply("fed funds rate"), with_thinking(malformed_reply(), "Answer now."), text_reply("It is 4.25 percent.")])
    transcript = (await collect(llm, FakeToolBox()))[-1].transcript
    assert [(retried.round_index, retried.message.thinking) for retried in transcript.retried_replies] == [(0, thought), (1, "Answer now.")]
    assert llm.seen_messages[1] == llm.seen_messages[0]
    assert thought not in sent_to_the_model(llm.seen_messages[3])
    assert all(message.thinking != thought for message in transcript.conversation)
