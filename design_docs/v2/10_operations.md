# 10. Operations

Status: designed 2026-10-08

## 1. Purpose

How v2's new parts are installed, updated and watched on a Mac that nobody sits at. The rule from v1 still shapes everything: the laptop is where you and Claude work, the Mac is a box on a shelf, and every operation is started from the laptop over SSH.

v1/10 still applies to everything this doc does not change:
- the first boot and the bootstrap;
- the SSH and firewall settings;
- log rotation;
- pulling the logs to the laptop and the weekly report;
- deploy and rollback.

What v2 changes:
- **Services.** llama-server and the harness become launchd services, and Ollama's service goes away (3.1).
- **API keys.** Each key is made once, at install (3.2).
- **Deploys.** The list that decides what a deploy restarts gains the new parts, and every deploy that restarts the model warms it up before the smoke test (3.3).
- **Health check.** It checks the new parts and records how often a request had to read its whole prompt (3.4).
- **Exchange log.** The harness writes it instead of the tool server (3.5).
- **Memory notes.** They are backed up to the laptop, outside any git repository (3.6).
- **Models.** They are GGUF files, copied and checked by their hash (3.7).
- **Versions.** llama.cpp is held at a known version (3.8).
- **Moving to a new Mac.** One command on each Mac, run at its own keyboard, with nothing sent over SSH (3.10).
- **Deploying at the Mac.** One command at the serving Mac takes main live, waits for the model, and keeps or rolls back the commit (3.11).

## 2. Diagram

```
 A DEPLOY, started from the laptop

 ╭────────────────────╮      ╭────────────────────╮      ╭────────────────────╮      ╭────────────────────╮      ╭────────────────────╮
 │   changed files    │      │  select restarts   │      │      restart       │      │      warm up       │      │     smoke test     │
 │ since last deploy  │─────▶│ by folder changed  │─────▶│ llama, harness...  │─────▶│  both slots read   │─────▶│ a question via HA  │
 ╰────────────────────╯      ╰────────────────────╯      ╰────────────────────╯      ╰────────────────────╯      ╰────────────────────╯

 THE HEALTH CHECK, every five minutes

 ╭────────────────────╮      ╭────────────────────╮      ╭────────────────────╮      ╭────────────────────╮      ╭════════════════════╮
 │  check each part   │      │       record       │      │   count failures   │      │  restart the part  │      │    health.json     │
 │ llama, harness...  │─────▶│ RAM, slow requests │─────▶│ since last success │─────▶│  after 2 failures  │─────▶│    the snapshot    │
 ╰────────────────────╯      ╰────────────────────╯      ╰────────────────────╯      ╰────────────────────╯      ╰════════════════════╯
```

A deploy restarts only the parts whose files changed. A restart of llama-server or the harness is followed by a warm-up, so the first real question is not the one that pays for reading the stable prompt. The health check keeps one count per part of the checks it has failed since it last answered, and restarts the part when the count reaches two.

## 3. How it works, step by step

### 3.1 The services launchd runs

`scripts/services.sh install` writes one launchd agent per service, as in v1. These are the agents in v2:

| Agent | Program | Runs | Log |
|---|---|---|---|
| `llama` | `uv run serving launch`, which checks the model's hash and replaces itself with `llama-server` (doc 02 §3.5) | Always (`KeepAlive`) | `llama.log` |
| `harness` | `.venv/bin/python -m assistant_service` | Always | `harness.log` |
| `mcp` | The tool server, as in v1, on `127.0.0.1` from M2 | Always | `mcp.log` |
| `speech` | Qwen3-ASR, `.venv-speech/bin/speech-server` | Always | `speech.log` |
| `voice` | `.venv/bin/voice launch`, which replaces itself with OmniVoice's `voice-server` or Kokoro's `kokoro-server`, whichever `config/voice.toml` (or this Mac's `voice_engine` file) names | Always | `voice.log` |
| `health` | `scripts/health_check.py` | Every 300 seconds (`StartInterval`) | `health.log` |
| `listings` | `.venv/bin/listings-refresh`: the show, movie and restaurant snapshots the tool server reads | Daily at 4:30 (`StartCalendarInterval`) | `listings.log` |
| `newsletters` | `.venv/bin/newsletters-pull`: copies the Gmail newsletters label to dated markdown files (doc 14 §3.2) | Every 3,600 seconds (`StartInterval`) | `newsletters.log` |
| `ollama` | Removed: `services.sh install` unloads it and deletes its plist | Never | |

Two more agents run beside these but belong to the `price_tracker` repository: `com.price-tracker.api` and `com.price-tracker.check`, written by its `scripts/install_studio.sh` (doc 18 §3.1). `services.sh` neither writes nor restarts them, `deploy.sh` does not deploy them, and their logs are in `~/Library/Logs/PriceTracker/`.

**Start order.** launchd starts agents in no particular order, so each one tolerates the others being missing:
- **The harness waits for llama-server.** When the harness starts, it waits for llama-server's `/health` to report the model loaded, then warms both slots (doc 04 §3.6). Each warm-up request sends a slot its stable prompt once, so the cache holds it.
- **The harness notices when llama-server comes back.** It asks llama-server's `/health` once a minute, on the same timer that ends quiet conversations (doc 04 §3.5). If llama-server was unreachable and is back, the harness warms both slots again. A restart of llama-server alone, by the health check or by hand, therefore never leaves the first question to read the stable prompt.
- **Questions wait for the warm-up.** A question that arrives during a warm-up goes first (doc 04 §3.7).

### 3.2 API keys

llama-server and the harness each require a key:
- **Where.** The keys live in `~/Library/Application Support/studio-assistant/`, as `llama-server.key` and `harness.key`. Only your user can read them (`chmod 600`).
- **When they are made.** `scripts/services.sh install` makes each key once, if its file is missing, with `openssl rand -hex 32`. A later install keeps the existing key.
- **Who reads them.** The launcher passes the llama-server key file's path to `llama-server --api-key-file`, and the harness reads both files. The keys never appear on a command line, in a launchd file, or in the repository.
- **Home Assistant's copy.** The harness key also goes into the component's options in Home Assistant. `scripts/ha_setup.py` copies it there, as it sets the component's other options.
- **Changing a key.** Delete its file, run `services.sh install`, and, for the harness key, run `ha_setup.py` again.

### 3.3 A deploy

A deploy runs as in v1/10 §3.8:
1. raise the maintenance flag;
2. check out the commit;
3. run the tests;
4. restart what changed;
5. run the smoke test from the laptop;
6. roll back if it fails.

What changes is the list that maps each changed folder to what must restart, the warm-up before the smoke test, and the smoke test's reach.

`ops/deploy.py` compares the old and new commits, finds every changed file, and looks each one up in this list. The deploy then does every action at least one changed file asked for, each once:

| A change to | Restarts | Why |
|---|---|---|
| `config/serving.toml`, or the launcher's code | llama-server, then warms both slots | The model, its flags, or its file changed (doc 02 §3.5) |
| `assistant_service/`, `assistant_core/`, `config/tools.toml` | The harness, then warms both slots | The loop, the prompt, or the tools' tiers changed. A new prompt means a new stable prefix, so the slots are warmed with it |
| `web_search_mcp/`, `calculator_mcp/`, `weather_mcp/`, `wikipedia_mcp/`, `utils/` | The tool server | As in v1 |
| The files of `assistant_core/` that the component vendors (the event and transcript models) | Copies the component into the VM and restarts Home Assistant | The component and the harness must agree on the events they exchange |
| `custom_components/` | Copies the component into the VM and restarts Home Assistant | As in v1 |
| `uv.lock`, `pyproject.toml` | Syncs the environment and restarts every Python service, the harness included | As in v1 |
| `dashboard/`, the code it imports (`assistant_core/`, `assistant_service/`, `utils/`, `serving/settings.py`, `voice_server/settings.py`, `web_search_mcp/`, `wikipedia_mcp/`, and `ops/paths.py`, `ops/ha_client.py`, `ops/pipeline_runs.py`), and the configs it reads (`config/harness.toml`, `config/serving.toml`, `config/voice.toml`) | The exchange dashboard | Added 2026-11-11: the dashboard runs as its own service and kept old code until restarted by hand. Widened 2026-11-21: after #131 added a key to `config/voice.toml`, the dashboard's old settings code rejected it and the pronunciation list failed |
| `voice/`, `voice_server/`, `config/voice.toml`, `config/voices/`, and the `speech_server/`, `utils/` and `assistant_core/models.py` code and `config/harness.toml` fillers it uses | The voice. A change to `config/voice.toml` also has Home Assistant reload its Wyoming entry and clear its text-to-speech cache (`voice handoff`) | Added 2026-11-21 with the `voice` agent |
| `config/music.toml`, `music/`, `scripts/ha_setup.py` | Runs `ha_setup.py --only music`, after any component copy | Added 2026-12-04: the step rewrites the ducking, latest-episode and shuffle automations and which players Assist sees (doc 07 §3.2), so a merge reaches Home Assistant without a command by hand |
| `scripts/services.sh` | Rewrites and reloads every agent | As in v1 |
| `docker/searxng/` | SearXNG | As in v1 |
| `Brewfile` | Nothing | Programs are upgraded by hand (3.8) |
| The rest of `ops/`, docs, the benchmark, tests | Nothing | As in v1 |

Each service's row must cover every file its running process loaded and every config file it reads, or the service keeps old code that may reject new settings. `tests/test_deploy_plan.py` follows each long-running service's imports from its entry module, counts a config file as read when a loaded file calls its loader, and fails on any change that would not restart the service.

In v1, every change to `assistant_core/` copied the component into the VM and restarted Home Assistant, because the loop ran there. In v2 the loop runs in the harness, so most changes to it restart only the harness, which takes seconds instead of a minute.

The deploy waits up to two minutes for llama-server's `/health` after restarting it, since loading the model takes time; the larger model planned for the new Mac takes longer than E4B. The deploy then waits for the harness to report its warm-up done.

The smoke test is still v1's calculator question, asked through Home Assistant. In v2 it passes through every new part: Home Assistant, the thin client, the harness, llama-server and the tool server. It then asks the voice on its Wyoming port (10210) for one sentence and needs at least half a second of audio back. The voice check retries for up to five minutes, because a voice server that was just restarted loads its model before it listens. A deploy that silences the voice therefore fails and rolls back like one that breaks the answers.

### 3.4 The health check

The health check is still one launchd agent that runs every five minutes, checks each part, records the result, and restarts what has failed. It does five things in order.

**1. Check each part.** The cheapest probe that proves the part is really ours:

| Part | Probe | Healthy when |
|---|---|---|
| llama-server | `GET /health` | 200. A 503 means the model is still loading: recorded, but not counted as a failure for the first five minutes after a start |
| llama-server's slots | `GET /slots`, with its key | Recorded, not counted as a failure: the slots working on a request, with the request's id and the tokens written so far. A slot that is still on the same request with no new token at the next check is stuck (step 4) |
| The harness | `GET /health`, with its key | 200. Its answer also says whether it can reach llama-server and the tool server |
| The tool server | `GET /healthz`, as in v1 | It lists the tools the harness depends on |
| Whisper, Kokoro, Home Assistant, the VM | As in v1 | As in v1 |
| The VM's Wi-Fi bridge | `ifconfig bridge100` | Its Wi-Fi member does not learn addresses, and the Mac's own address is not in its address cache. Skipped when the VM is stopped or bridged to Ethernet |
| SearXNG | `GET /`, as in v1; with `--full`, one real search of the web engines | The status is below 500; with `--full`, at least one web engine answers. The detail names the engines that answered and those that did not, with SearXNG's reason, and says "no fallback" when only one answered |
| The newsletters pull | `status.json` in the newsletters folder (doc 14 §3.2) | Report only, never restarted: the last good pull is under three hours old. Skipped before the Gmail app password is stored, or while the agent is not loaded |
| Ollama | As in v1 | Until M2, then removed |

**2. Record RAM use and slow requests.** Each snapshot records the Mac's free memory and swap, as in v1. Two figures change:
- **Model memory.** It is llama-server's resident memory, instead of the size Ollama reported for its loaded model.
- **Slow requests (new).** The number of llama.cpp requests in the last five minutes that read more than 600 prompt tokens fresh. The count comes from the exchange log (3.5), which records each request's fresh and cached tokens. M1's target is that nine first requests out of ten read at most 600 (v2/00 §9), so a rising count means the prompt cache is being lost, for example after a llama.cpp upgrade. The check only reports it; restarting would not help.

**3. Count failures.** Each part has its own count of the checks it has failed since it last answered. A failed check adds one; one successful check sets it back to zero. The counts are kept between runs in `health_state.json`, as in v1.

**4. Restart the part.** What the health check may do on its own:

| When | It does | And then waits at least |
|---|---|---|
| A service has failed 2 checks since it last answered: llama-server, the harness, the tool server, Whisper or Kokoro | Restarts that service with `launchctl kickstart -k` | 30 minutes before restarting the same service again |
| A llama-server slot is stuck: on the same request, with no new token, at two checks in a row | Restarts llama-server with `launchctl kickstart -k` | The same 30 minutes as any llama-server restart |
| It is between 4 and 6 a.m. local time, nobody has talked to the assistant for 10 minutes, and llama-server has not been restarted today | Restarts llama-server | Until the next day; any restart that day counts, and a night busy through the whole window goes without |
| SearXNG is needed (Brave has under $0.20 of credit left, has no key, failed within the hour, or a benchmark runs) and does not answer | `scripts/searxng.sh up`, in the background (see DEVIATIONS) | 10 minutes |
| Nothing needs SearXNG and Docker Desktop is running | `scripts/searxng.sh off`, which also quits Docker Desktop | 10 minutes |
| The VM is stopped | Starts it | 30 minutes |
| The VM's Wi-Fi bridge learns addresses on Wi-Fi, or holds the Mac's own address there | Turns learning off on the Wi-Fi member, then removes the Mac's address, through two commands a sudoers rule allows without a password (below) | Nothing: it runs at every check that finds it |
| Home Assistant has failed checks while the VM runs | Nothing: the failures are recorded, and the VM is left running (see DEVIATIONS) | |
| A deploy is running (the maintenance flag is set) | Nothing | |
| The check was installed with `--leave-vm`, as on the laptop | Everything above except starting the VM, which is stopped there on purpose | |

**The Wi-Fi bridge.** Added 2026-12-06. UTM bridges the VM onto Wi-Fi through `bridge100`. Wi-Fi accepts frames only from the Mac's own address, so the bridge's Wi-Fi member runs MACNAT: the VM's frames leave with the Mac's address. Wi-Fi sends broadcasts and multicast back (ARP, mDNS, LLMNR), still carrying that address, and a bridge that learns addresses on its Wi-Fi member then records the Mac's own address as out on Wi-Fi. From then on everything the VM sends to the Mac, the speech, the voice and the harness, goes out over the air and is lost, for up to 20 minutes after the last echo. Music Assistant's discovery traffic made the echoes frequent enough on 2026-12-04 that Jarvis stopped within seconds of each fix. With learning off, the bridge hands any frame it has no entry for to both the Mac and Wi-Fi, which with two members costs nothing. UTM builds the bridge again, with learning on, whenever the VM starts or the Mac reboots, so the check looks every run; Jarvis can be silent for up to five minutes after either.

Changing the bridge needs root, and the health check runs as the Mac's user. `scripts/wifi_bridge_sudoers.sh install`, run by bootstrap's system step, writes `/etc/sudoers.d/studio-assistant-wifi-bridge`, which lets that user run exactly `/sbin/ifconfig bridge100 -learn <Wi-Fi interface>` and `/sbin/ifconfig bridge100 deladdr <the Mac's address>` without a password (doc 12 §3.9). Without the rule the check still fails and names the script to run.

These are v1's rules with the two new services added, plus two for llama-server that its `/health` cannot see. A slot can stay busy and silent while `/health` answers 200, so the failure count never rises: on 2026-10-20 two requests pinned to one slot hung it until the client gave up, and answers stayed worse until a restart. The daily restart clears damage of that kind that builds up too slowly for a check to notice. The waits stop a part that is truly broken from being restarted every five minutes; the report shows the pattern, and a person decides. When llama-server is restarted, the harness warms it again by itself (3.1).

**5. Write the snapshot.** The results, the counts, and every restart go into `health.json` (the latest) and `health.jsonl` (the history), as in v1.

### 3.5 The exchange log moves to the harness

In v1 the component built a record of each exchange and posted it to the tool server, which appended it to the day's file. In v2 the harness builds the record itself, because it runs the loop, and appends it to the same file:
- **Where.** `~/Library/Logs/studio-assistant/exchanges/YYYY-MM-DD.jsonl`. No HTTP is involved, and Home Assistant sends nothing.
- **What it gains.** For each llama.cpp request, the record adds:
  - its slot;
  - its prompt tokens for each part of the prompt;
  - the tokens read fresh and from the cache, from llama-server's `timings`;
  - the exchange's trust mark (doc 12 §3.2).
- **What it keeps out.** As in v1, the record leaves out the text of fetched pages.
- **Old route.** The tool server's `POST /exchanges` route is removed at M2.
- **Retention.** The log stays 90 days and is rotated, pulled to the laptop and reported on as in v1.

### 3.6 Backing up the memory notes

The memory notes (doc 11) are the only data on the Mac that cannot be rebuilt: the index can be rebuilt from them, and everything else comes from git or the laptop.

They are never put under git, because the repository is public. They are copied to the laptop instead:
- **The command.** `scripts/mini.sh notes` pulls the notes folder over SSH with rsync into `~/Library/Application Support/studio-assistant/notes-backup/` on the laptop. That folder is outside every repository. `mini.sh logs` runs it too, so the notes are copied whenever the logs are.
- **Deletions.** Deleting a note in Obsidian is how you curate, so the copy follows deletions: rsync runs with `--delete`. It also moves each deleted or changed file into a dated folder beside the copy (`--backup-dir`), so a note deleted by mistake can be recovered.
- **Retention.** Those dated folders are removed after 30 days, so a note you deleted is gone from the laptop a month later too.
- **Not included.** The harness's SQLite file holds only trust marks for conversations still in progress and is not backed up.

How you open the notes in Obsidian when the Mac has no screen is decided in doc 11.

### 3.7 Models are GGUF files

In v1, `mini.sh push-models` copied Ollama's blobs by digest. In v2 a model is one GGUF file, named with its source, revision and SHA-256 in `config/serving.toml` (doc 02 §3.5). The model commands:
- **Download.** `uv run serving fetch <model>` downloads the file from Hugging Face at the pinned revision, into `~/models/gguf/`, and checks its hash.
- **Copy to the Mac.** `mini.sh push-models` copies every file that `config/serving.toml` names to the same path on the Mac with rsync, then checks each hash there.
- **Check at start.** The launcher checks the hash again every time llama-server starts. A file that changed on disk is never served.

### 3.8 Versions

llama.cpp comes from homebrew-core and is held at the version the benchmark measured:
- **Holding it.** `brew pin llama.cpp` stops `brew upgrade` from moving it.
- **Recording it.** `docs/VERSIONS.md` gains rows for the llama.cpp version and build, and for each served model's source, revision and SHA-256. The Ollama rows are kept until M2 and then removed.
- **Upgrading it.**
  1. `brew unpin`, upgrade, and pin again.
  2. Run the benchmark.
  3. Run the slot timing test from doc 02 §3.4.

  A release that fixes llama.cpp issue 28139 changes how idle slots are cached. When one arrives, M1's measurements decide whether `--no-cache-idle-slots` stays.

### 3.9 Security posture

v1/10 §3.9 still applies, with three changes:
- **The firewall allow-list.** The bootstrap no longer allows Ollama. It does not list llama-server either, because a process that listens only on `127.0.0.1` never meets the firewall. The project's Python stays on the list, for the harness, Whisper and Kokoro.
- **The Keychain after a restart (to confirm in M8).** The tools that need a secret read it from the macOS Keychain (doc 12 §3.9). With automatic login, macOS should unlock the login keychain itself, so these tools should work after a power cut. M8 checks this. If it does not hold, those tools report themselves unavailable until you log in once through Screen Sharing.
- **No Obsidian plugins on the Mac.** If Obsidian runs on the Mac, it runs with no community plugins (doc 12 §3.8).

### 3.10 Moving to a new Mac

Added 2026-11-11, after the move from the laptop to the Mac Studio. That move used v1's laptop-driven commands (`mini.sh push-env`, `push-vm`) and needed fix after fix by hand: the harness refused Home Assistant because the address check read `en0`, which is the Studio's unplugged Ethernet port; the VM came up bridged to that same port; UTM 5 did not list the copied VM; Home Assistant's speech entries still pointed at the laptop, two of each; the Brave key stayed in the laptop's Keychain, which a session over SSH cannot write; and the dashboard's history stayed behind. Remote control of the new Mac was also the wrong default: nothing on it needs Remote Login once it is set up.

A move is now two commands, each run at the Mac it changes:

1. **On the old Mac, `scripts/export_to_new_mac.sh DESTINATION`.** It stops the services and the VM, then packs one folder, `studio-assistant-move`, onto a drive or any folder you can carry:

    | In the folder | From | Why |
    |---|---|---|
    | `bootstrap_mac.sh`, `Brewfile` | the checkout | The new Mac needs nothing else to start, not even git |
    | `env` | `.env` | Addresses, Home Assistant's token, the Samba password |
    | `app-support/` | `~/Library/Application Support/studio-assistant/` | The API keys Home Assistant already holds, the harness database, the Brave spend log |
    | `logs/` | `exchanges/`, `traces/`, `pipeline_runs/` | The dashboard's history; service logs and health state describe the old Mac and stay |
    | `brave-search-api.key`, `finnhub-api.key` | the login Keychain | The secrets outside `.env`: the Brave Search key and the Finnhub key (doc 16) |
    | `vm/Home Assistant.utm` | UTM's folder | The configured Home Assistant, with its network card's MAC address, so the router gives it the same address |
    | `manifest.txt` | | When, from which Mac, the repository and commit |

    The old Mac's services and VM stay stopped. Both copies of the VM share one MAC address, so it must never run on two Macs.

2. **On the new Mac, `bash <folder>/bootstrap_mac.sh`.** The bootstrap finds the export folder beside itself and reads the repository from the manifest. After v1's install steps it:
    - restores `.env` and the key folder before any service starts, keeping whatever was already there under a dated name;
    - merges the history without overwriting a day the new Mac has already logged;
    - puts the Brave key in the Keychain;
    - downloads the served model, or keeps a file that already matches its hash (`serving fetch`);
    - registers the VM with UTM (`haos_vm.sh register`), bridged to the new Mac's own interface, and starts it;
    - runs `ha_setup.py --only integrations --only pipeline`, which replaces Wyoming entries made for another address, duplicates included;
    - asks the smoke test's question through Home Assistant;
    - removes `env`, `app-support/` and the Brave key from the folder, last, so a run that stops partway can be repeated;
    - prints the router reservation to make, with the interface's hardware address.

    Everything that needs a person comes first: the Xcode tools, the installers' and system settings' password, Docker's terms, and the permission
    prompts for System Events and UTM. The script then prints "nothing below needs you" before the model download, which can take an hour.

Three changes make the scripts work on any Mac, not only the laptop:
- **One place knows the network.** `scripts/network_identity.sh` reads the interface that carries the default route, its address, its hardware address and the Bonjour name. `services.sh`, `haos_vm.sh` and `ha_setup.py` ask it instead of assuming `en0` or `192.168.1.152`.
- **The allowed hosts include the name.** The harness and the dashboard answer to the address and to `<name>.local`, in macOS's spelling and in the lowercase a browser sends, so the dashboard opens by name from the laptop.
- **The Brewfile installs llama.cpp**, not Ollama.

What still needs a person after the script: the router reservation, and erasing the drive, whose copy of the VM holds Home Assistant's accounts. `docs/MOVING_TO_A_NEW_MAC.md` is the human version of this section, as numbered steps, and the export copies it into the folder as `README.md`.

### 3.11 Deploying at the Mac

Added 2026-11-11. Section 3.3's deploy is driven from the laptop over SSH by `scripts/mini.sh deploy`. The serving Mac no longer takes commands over SSH (3.10), so the same protocol now runs at its keyboard: `scripts/deploy.sh`, which runs `ops/deploy_here.py`.

1. **Refuse a branch.** The serving checkout is detached at one commit. A checkout on a branch is somebody's working copy, and the deploy stops.
2. **Record a last good commit if none exists.** A Mac set up before this script has none, so the first failed deploy would have nothing to return to. The running commit is the best one known.
3. **Apply.** `ops.deploy`'s `switch_to` fetches, checks out `origin/main` (or `--ref`), runs the tests and restarts what changed, as in 3.3. What changed is counted from the commit whose restarts were last carried out (`applied_ref`, written after every applied deploy, kept or not), not from the checkout. A Mac deployed before `applied_ref` existed falls back to `last_good_ref`. Until 2026-11-21 the count started at `last_good_ref`. A failed test question never moves that file, so the rollback planned last good → last good. It checked the old code out but restarted nothing, and the failed commit's code kept running. A `git pull` on the Studio moves the checkout without restarting anything. On 2026-11-20 a pull made the deploy report "already at this commit" while the services still ran #107. The deploy now prints when the checkout and the deployed commit differ, and an abort returns the checkout to the deployed commit. There is no need to pull before deploying: the deploy fetches. When the engine is among the restarts (a change to `config/serving.toml`, `serving/`, Strata's patches, or the agents), the engine is readied first. Under Strata, the deployed commit's own `scripts/strata.sh ensure` brings Strata to that commit's pin and folder: only a check when it already matches, an install or update otherwise (doc 02 §3.10). Then `serving check` runs: the model's hash, the key, and Strata's install. If the abort follows a Strata change, the old commit's `strata.sh ensure` puts Strata back to the old pin. If the check or the tests fail, nothing restarts, the old commit is checked out again, the maintenance flag is cleared, and the script exits 1. A broken engine install therefore stops the deploy, instead of leaving launchd restarting a launch that refuses.
4. **Wait for the model.** If the restarts touched the answer path (llama-server, the tool server, the harness, the environment or every agent), the script polls the harness's `/health` until it reports llama-server and the tool server ready, for up to 15 minutes. A large model takes minutes to load, and the smoke test should judge the answer, not the start-up.
5. **Ask the test question.** `ops.smoke`, through Home Assistant, as in 3.3.
6. **Keep or roll back.**
    - It answers: record the commit as last good, clear the maintenance flag, exit 0.
    - It does not: switch back to the last good commit without tests, wait, and ask again. If that answers, clear the flag and exit 1. If not, leave the flag set, so the health check does not restart services under a person, and exit 2.

`scripts/mini.sh deploy` stays for a Mac that is still driven over SSH. `docs/DEPLOYING.md` is the human version of this section.

### 3.12 The engine agent under Strata

Added 2026-11-20. The `llama` agent runs whichever engine `config/serving.toml` names (doc 02 §3.10). Under Strata, three things differ:

- **Restarts wait for the engine.** Strata's Python server starts the engine as a child process, and the engine takes a few seconds to unmap the model after the server stops. `scripts/services.sh` therefore stops the agent, waits for the `strata` process to exit, and only then loads the agent again. It kills the engine if it is still running after 60 s, so two engines never hold their buffers at once. `stop`, `start`, `install` and `restart llama` all wait this way, and so do the health check's own engine restarts (a stuck slot, two failed checks, the daily refresh): they run `services.sh restart llama` instead of `launchctl kickstart -k`, which would start the new engine at once beside the old one.
- **Strata is brought to the pin before the engine stops.** Every engine start in `services.sh` first runs `scripts/strata.sh ensure`, which only checks when Strata already matches the checkout. An install or update therefore happens while the old engine still answers, and one that fails leaves it running. This also covers a deploy run by deploy code from before Strata: that code restarts the engine through the new checkout's `services.sh`.
- **The health check follows the engine.** It reads the memory of whichever engine process runs, `llama-server` or `strata`. It counts Strata's `/health` with `"loaded": false` as still loading, neither healthy nor failed. The stuck-slot check is off under Strata: its `/slots` reports whether its one slot is busy, but carries no task id or token count, so the check cannot tell a stuck request from the next one.
- **Switching back takes one command at the keyboard.** `scripts/services.sh engine llama-server` (or `strata`) writes this Mac's override, brings Strata to the pin if it is the choice, runs `serving check`, and restarts the engine and the harness. A choice the check refuses is undone, and nothing restarts. `scripts/services.sh engine default` follows `serving.toml` again.

## 4. Packages and tools, and what each does for the business logic

| Package or tool | Role in this subsystem |
|---|---|
| `ops` (ours) | As in v1, plus the new probes, the slow-request count, and the new restart list |
| `serving` launcher (ours, doc 02) | `launch`, `show` and `fetch`: starts llama-server from `config/serving.toml`, prints its command, and downloads a model at its pinned revision, checking the hash each time |
| launchd | Runs llama-server and the harness, and restarts them if they exit |
| `brew pin` | Holds llama.cpp at the measured version |
| `openssl rand` | Makes the API keys at install |
| rsync over SSH | Copies the models to the Mac and the memory notes to the laptop |

## 5. Configuration we control

| Setting | Where | Value |
|---|---|---|
| The agents | `scripts/services.sh` | `llama`, `harness`, `mcp`, `dashboard`, `speech`, `voice`, `health`, `listings`, `newsletters` (`ollama`, `whisper`, `kokoro` removed) |
| API key files | `~/Library/Application Support/studio-assistant/` | `llama-server.key`, `harness.key`, mode 600 |
| The harness's address, port and allowed host names | The harness's config file | Every address, port 8770, the Mac's name and address |
| The restart list | `ops/deploy.py` | The table in 3.3 |
| Waiting for llama-server after a restart | `ops/deploy.py` | Two minutes |
| Health thresholds and waits | `ops/health.py` | The table in 3.4 |
| The slow-request threshold | `ops/health.py` | More than 600 tokens read fresh |
| The grace while the model loads | `ops/health.py` | Five minutes after llama-server starts |
| The notes backup on the laptop | `scripts/mini.sh` | `~/Library/Application Support/studio-assistant/notes-backup/`; deleted notes kept 30 days |
| llama.cpp's version | `brew pin`, recorded in `docs/VERSIONS.md` | 0.6.0 (build 11429) on the laptop |

## 6. Failure modes

| Failure | What happens | What to do |
|---|---|---|
| llama-server restarts | The harness answers "I can't reach the model right now" until it is back, then warms both slots | Nothing; if it keeps happening, read `llama.log` |
| The model's file does not match its hash | The launcher refuses to start, and the health check counts llama-server as failed | `serving fetch` the model again, then `push-models` |
| The slow-request count rises | Answers start late; nothing restarts | Compare `cache_n` in the exchange log before and after the last change; an upgrade of llama.cpp or a change to the prompt is the usual cause |
| The harness key in Home Assistant is stale | Every question gets "I can't reach the assistant right now" | Run `ha_setup.py` again |
| A deploy changes the prompt but the warm-up fails | The smoke test still runs; only the first question is slow | Nothing; the next question warms the slot |
| The VM's Wi-Fi bridge holds the Mac's own address on Wi-Fi | Jarvis is silent: the VM cannot reach speech to text, the voice or the harness, though Home Assistant opens from the laptop | Nothing; the next health check repairs it. If `wifi_bridge` keeps failing with "no sudo rule", run `scripts/wifi_bridge_sudoers.sh install` in Terminal once |
| The notes backup is never pulled | The only copy is on the Mac | `mini.sh logs` runs it; the weekly report says when it last ran |
| An upgrade of llama.cpp breaks tool calls | The benchmark shows malformed calls before any deploy | Stay pinned; report it upstream |

## 7. Concepts for newcomers

**Warm-up.** One short request per slot, made before any question, so the cache already holds the part of the prompt that never changes. Without it, the first question after a restart reads the whole prompt.

**Pinning a Homebrew package.** `brew pin` marks a package so that `brew upgrade` leaves it alone. Upgrading it becomes a deliberate act.

**A hash check.** A SHA-256 hash is a fingerprint of a file's bytes. Comparing it with the recorded one proves the file is exactly the one that was tested.

## 8. Sources

- Apple, `launchd.plist(5)`: `KeepAlive`, `StartInterval`.
- Homebrew, `brew pin`: [docs.brew.sh/Manpage](https://docs.brew.sh/Manpage)
- rsync, `--delete` and `--backup-dir`: `man rsync`.
- llama.cpp server's `/health` and `timings`: [llama.cpp server README](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)
- The idle-slot bug: [llama.cpp issue 28139](https://github.com/ggml-org/llama.cpp/issues/28139)
