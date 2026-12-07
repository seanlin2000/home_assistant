# home_assistant

A voice assistant for a small studio apartment that keeps its data at home. Say "Hey Jarvis", ask a question, and it answers from a language model running on a Mac in the room, searching the web through a self-hosted aggregator when the question needs current information. It also plays Spotify and reports the weather. Audio, transcripts, and the model never leave the local network.

## Status

Phase 2 (proof of concept) is running. Benchmark passes 1 to 5 are complete (`benchmark/results/version_N/report.md`). Pass 5 ran every runnable model under the same prompt: the Gemma 4 26B-A4B preview scored 232 of 280 and the Qwen 3.6 35B-A3B preview 208, against 186 for the dense Gemma 4 12B and 157 to 176 for the small models, which points at a 26B or 35B mixture-of-experts model on a 32 GB machine. Home Assistant OS runs in a VM on the Mac with our `studio_assistant` conversation agent deployed, Whisper and Kokoro served from the Mac, Piper and openWakeWord as add-ons, and a "Jarvis" Assist pipeline wired end to end. Typed questions through Home Assistant's conversation API answer from the local model, call the calculator, and search the web; the voice puck and music are not connected yet. The as-built state of each part is in `design_docs/v1/`, with departures from the original design in `design_docs/v1/DEVIATIONS.md`.

## How it fits together

```
  Voice PE puck ──▶ Home Assistant (Assist pipeline) ──▶ intents (music, weather)
                                   │
                                   └──▶ our conversation agent ──▶ Ollama + local model
                                                 │                       │ tool call
                                                 │                 assistant_mcp, the tool server ──▶ the web
                                                 │                 (web search, calculator, and every other tool package)
                                                 └──▶ OmniVoice / Kokoro ──▶ puck speaker
  Music Assistant + Spotify ──▶ Sonos
```

## Documents

- `operator_manual/`: the Home Assistant Handbook, the book that explains the built system and how to run each part. Read it at https://seanlin2000.github.io/home_assistant/ or with `uv run mkdocs serve`; maintained by the `operator-manual` skill; every diagram is drawn to the `draw-diagram` skill's rules by the `diagrams/` package.
- `docs/phase2_walkthrough.md`: a hands-on tour of the running proof of concept, component by component.
- `docs/VERSIONS.md`: what the running system was built and measured with, and how to refresh it.
- `docs/voice_pe_firmware.md`: the Voice PE firmware with interruption (the wake word interrupts a reply and listens), and how to build, flash, and undo it.
- `design_docs/v1/10_operations.md`: running, updating, and debugging the headless Mac mini from the laptop.
- `design_docs/README.md`: how the docs are versioned and the reading order.
- `design_docs/v0/00_system_overview.md`: start here.
- `CLAUDE.md` and `claude_docs/CLEAN_CODE.md`: coding conventions.

## Development

All Python runs from a `uv`-managed virtual environment in this folder. See `design_docs/v1/09_dev_environment.md`.

```
brew install uv shfmt shellcheck gh mermaid-cli
uv python install 3.12
scripts/dev_setup.sh          # uv sync --locked (fails if uv.lock is stale), clears the macOS hidden flag on .venv, installs the pre-commit hook
uv run pytest
scripts/lint.sh               # black, isort, shfmt, shellcheck
uv run deslop                 # typed parameters and comment-to-code ratio, per claude_docs/CLEAN_CODE.md
uv run manual-check           # every diagram in operator_manual/ renders, every page has its headings
uv run manual-check --png out/ operator_manual/04_conversation_agent.md   # also write that page's diagrams as PNGs, to look at
uv run draw-diagram diagram.mmd --png out/diagram.png                      # render one loose diagram the way the site does
uv run mkdocs serve           # read the operator manual at http://127.0.0.1:8000/home_assistant/
scripts/speech_lab.sh         # try speech models in the browser at http://127.0.0.1:8795: Qwen3-ASR, Qwen3-TTS, OmniVoice (own .venv-speech-lab)
scripts/speech_server.sh --asr-port 10301   # the speech server by hand, beside the speech agent: Qwen3-ASR over Wyoming (own .venv-speech; config/speech.toml)
```

Upgrade dependencies deliberately with `scripts/dev_setup.sh --upgrade`, review the `uv.lock` diff, run the tests, commit.

### Changing the code

`main` is protected: every change goes through a branch and a pull request. The pre-commit hook in `.githooks/` refuses a commit unless `scripts/lint.sh -c`,
`uv run deslop`, and `uv run pytest` pass; CI (`.github/workflows/checks.yml`) runs the same three checks on the pull request and must be green to merge.

The PR description follows `.github/pull_request_template.md`: a summary, then one section per important change. Each bullet opens with the line reference,
then a short bold phrase naming the change, then the business logic. References come from `uv run pr-refs resolve path:symbol` and are checked by
`uv run pr-refs check body.md`, the shape by `uv run pr-refs lint body.md`, and CI runs both, so references are never typed from memory and the
template is followed rather than imitated. The `/create-pr` skill in `.claude/skills/create-pr/SKILL.md` runs the whole path: worktree from `origin/main`, commits
through the hook, description, checks, push, PR, CI. See `design_docs/v1/09_dev_environment.md`, section 12.

## Operating the Mac that runs it

Services on the Mac are launchd agents; the health check is an agent that runs every five minutes and records what it sees (design doc 10), and the
listings refresh is one that runs at 4:30 every morning and rewrites the Broadway and movie listings in `~/Library/Caches/studio-assistant/listings/`, and the Michelin restaurants once a month (`uv run listings-refresh` by hand).

```
scripts/services.sh install                    # write and load the agents (HEALTH_CHECK_FLAGS=--leave-vm on the laptop)
scripts/services.sh status                     # ports plus the last health snapshot
scripts/services.sh dashboard                  # start the exchange dashboard if needed and open it (port 8775)
uv run python scripts/health_check.py --dry-run   # probe everything and say what the policy would do
uv run python scripts/ops_report.py --days 1 ~/Library/Logs/studio-assistant   # this machine's exchanges, health, Ollama speeds
```

Moving the assistant to a new Mac takes one command on each machine, run at its own keyboard, with nothing sent over the network. The steps to follow are in [`docs/MOVING_TO_A_NEW_MAC.md`](docs/MOVING_TO_A_NEW_MAC.md); the design is v2/10 section 3.10.

```
scripts/export_to_new_mac.sh /Volumes/<drive>                 # old Mac, from its production checkout: stops it, packs .env, keys, history, the Brave key and the VM
bash /Volumes/<drive>/studio-assistant-move/bootstrap_mac.sh  # new Mac: installs everything, restores the pack, points Home Assistant here, asks the test question
```

An update merged on GitHub goes live with one command at the serving Mac. The steps are in [`docs/DEPLOYING.md`](docs/DEPLOYING.md); the design is v2/10 section 3.11.

```
cd ~/Code/home_assistant_live && scripts/deploy.sh   # fetch main -> tests -> restart what changed -> wait for the model -> test question -> keep or roll back
scripts/deploy.sh --dry-run                           # what would restart and why
```

The Mac mini is driven from the laptop over SSH once `MINI_HOST` is in `.env`:

```
scripts/mini.sh bootstrap        # once: Homebrew, clone, venv, agents, SearXNG, power, firewall, SSH keys-only
scripts/mini.sh push-env; scripts/mini.sh push-models; scripts/mini.sh push-vm
scripts/mini.sh deploy           # pinned commit -> tests on the mini -> restart what changed -> smoke test -> mark good or roll back
scripts/mini.sh logs; scripts/mini.sh report --days 7   # mirror the mini's logs into logs/mini/ and summarise them
```

## Benchmark

```
scripts/searxng.sh up                                  # local search aggregator (Docker)
uv run benchmark-run --run version_5 --candidate qwen3.5-9b   # one folder per pass of the agent; omit --candidate for every model
uv run benchmark-run --run voice_1 --speak 127.0.0.1:10210  # also speak every answer through the voice, recording when its audio starts and ends
uv run benchmark-judge version_5 --export              # write judge cases for the Opus subagent; --import reads its verdicts back
uv run benchmark-report version_5                      # writes report.md and the review sheet
uv run benchmark-report version_5 --compare version_4  # with a table against the previous pass
uv run benchmark-manual claude-fable-5-1-manual-2 --run version_5 # replay the closed-book reference answers through the same loop
uv run python scripts/benchmark_llm.py --run version_5 # raw tokens per second per model
```

TriviaBench (`benchmark/triviabench/`) measures how far the search tools lift a local model on general knowledge: TriviaQA questions, balanced by topic, era,
and difficulty, asked through the harness service with "Search the web before you answer." appended. XS is 100 questions, S is 1,000 (XS included). Answers
are graded by TriviaQA alias matching, and each run writes a misses sheet with the queries the model ran. A closed-book Claude Opus 5.5 pass is the reference.
`--no-search` asks the bare question instead, of a harness started with `ASSISTANT_TOOLS_TABLE=benchmark/triviabench/no_search_tools.toml`, which offers
only the calculator tools; give it its own `--run`. A search run's harness started with `ASSISTANT_TOOLS_TABLE=benchmark/triviabench/search_tools.toml`
offers the search tools and the calculator only, so the other tools do not get in the way.

```
scripts/services.sh install                                                      # the harness, serving the model the candidate names
uv run triviabench-run --size xs --candidate gemma4-e4b-harness --run trivia_1   # resumable; --force starts the candidate over
uv run triviabench-report --run trivia_1 --size xs                               # report_xs.md and misses_xs_<candidate>.md
uv run triviabench-run --size xs --candidate gemma4-e4b-harness --run trivia_1_no_search --no-search   # the harness started with the no-search table
```

## License

See `LICENSE`.
