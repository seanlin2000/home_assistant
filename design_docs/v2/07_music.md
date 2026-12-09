# 07. Music

Status: designed

## 1. Purpose

You ask for music by voice and it plays on the Sonos Era 100 SL in the living room. Jarvis should handle:

- "Play Radiohead", "play the album OK Computer", "play the song Pre-Romance by eill", "play my playlist Running".
- "Play the latest episode of Morning Brief."
- "Shuffle my playlist Running", "turn off shuffle".
- "Play my eill song": a shortcut you made in the dashboard, which plays one saved song exactly, however hard the artist's name is to say.
- "Pause", "next", "volume down".
- Talking over the music: the Sonos drops to a low volume while Jarvis listens and answers, then comes back.

**Music never goes through the language model.** Home Assistant's own sentences send "play X" to Music Assistant, and a shortcut plays a saved Spotify item with no search at all. Listing an album's songs or a podcast's episodes happens on a screen (the dashboard's Music tab or Music Assistant's own player), not by voice.

This doc replaces v1/07. Two of its claims were wrong: v2 needs no Home Assistant Spotify integration (it cannot play to a Sonos), and the puck's echo cancellation removes only the puck's own speaker, not the Sonos.

## 2. Diagram

```
 SAY "PLAY THE SONG PRE-ROMANCE BY EILL"

 ╭────────────────────────╮             ╭────────────────────────╮             ╭────────────────────────╮             ╭────────────────────────╮
 │     speech to text     │ text        │     Home Assistant     │ search      │    Music Assistant     │ stream      │    Sonos Era 100 SL    │
 │   Qwen3-ASR + names    │────────────▶│  play {search_query}   │────────────▶│    searches Spotify    │────────────▶│  plays the first hit   │
 ╰────────────────────────╯             ╰────────────────────────╯             ╰────────────────────────╯             ╰────────────────────────╯

 SAY "PLAY MY EILL SONG", A SHORTCUT

 ╭────────────────────────╮             ╭────────────────────────╮             ╭────────────────────────╮             ╭────────────────────────╮
 │     speech to text     │ text        │    sentence trigger    │ URI         │    Music Assistant     │ stream      │    Sonos Era 100 SL    │
 │   Qwen3-ASR + names    │────────────▶│     checked first      │────────────▶│  plays the saved URI   │────────────▶│   exactly that item    │
 ╰────────────────────────╯             ╰────────────────────────╯             ╰────────────────────────╯             ╰────────────────────────╯

 WHILE JARVIS LISTENS OR SPEAKS

 ╭────────────────────────╮             ╭────────────────────────╮             ╭────────────────────────╮             ╭────────────────────────╮
 │     Voice PE puck      │ state       │   ducking automation   │ volume      │    Sonos Era 100 SL    │ until       │    puck idle again     │
 │      leaves idle       │────────────▶│    saves the volume    │────────────▶│      down to 10%       │────────────▶│    volume put back     │
 ╰────────────────────────╯             ╰────────────────────────╯             ╰────────────────────────╯             ╰────────────────────────╯

 THE MUSIC TAB, ON THE STUDIO'S DASHBOARD

 ╭────────────────────────╮             ╭════════════════════════╮             ╭────────────────────────╮
 │       Music tab        │ save        │      live copies       │ rewrite     │     Home Assistant     │
 │ search, phrases, names │────────────▶│    10 versions kept    │────────────▶│     one automation     │
 ╰────────────────────────╯             ╰════════════════════════╯             ╰────────────────────────╯
                                                     │
                                                     │                         ╭────────────────────────╮
                                                     │ names file              │     speech server      │
                                                     └────────────────────────▶│   reloads the names    │
                                                                               ╰────────────────────────╯
```

## 3. How it works, step by step

### 3.1 The pieces

| Piece | What it does here |
|---|---|
| Sonos Era 100 SL | The speaker, on Wi-Fi so it is always reachable. The SL has no microphones, so only the puck listens. |
| Home Assistant's Sonos integration | Volume and transport for the speaker. The ducking automation (3.5) uses its entity. Needs UPnP turned on in the Sonos app (Account → Privacy and Security), and the speaker must reach Home Assistant on TCP 1400. |
| Music Assistant (the app and its integration) | Searches, queues, and streams. Its Sonos provider plays to the speaker directly. The "Sonos S1" provider is for older speakers and is never added. |
| Music Assistant's Spotify provider | Signs in to your Premium account (free accounts do not work). Its engine is Spotify Soloist, Spotify's own player, which Music Assistant downloads and runs. The other engine, librespot, signed in but played nothing for our account on 2026-12-04: Spotify refused every song's decryption key (`error audio key 0 1` in the log), which Music Assistant's docs say happens to accounts made since December 2024 and to some older ones. A personal Spotify Client ID is optional and only gives it a rate limit of its own; its redirect URI is `https://music-assistant.io/callback`. Its podcasts come with the same sign-in. |
| Music Assistant's iTunes Podcast Search provider | Optional, and not set up here: podcasts that are not on Spotify. Free, no key. |

Home Assistant's own Spotify integration is not used: Spotify's Web API cannot control a Sonos, and Home Assistant's docs point to Music Assistant for that.

Several integrations each make entities for the one speaker. Two of them matter:

| Entity | Made by | What it is for |
|---|---|---|
| `media_player.living_room_music` | Music Assistant | Playing music: "play X", pause, next, shortcuts. The only player Assist sees |
| `media_player.sonos_living_room` | The Sonos integration | The speaker's volume whatever it plays, Bluetooth included. Ducking turns it down |
| The speaker's switches and numbers (bass, treble, loudness, status light) | The Sonos integration | The same settings as the Sonos app |
| `media_player.home_assistant_voice_0a0f56` | Music Assistant | Music Assistant's player for the puck's own speaker. Hidden |
| Every other Music Assistant player | Music Assistant | Speakers Music Assistant once saw (laptops and TVs). Hidden |

Hidden means hidden from Assist and from Home Assistant's lists; the entity still works. The `music` step of `ha_setup.py` keeps it that way (3.2).

### 3.2 One-time setup, by hand

1. In the Sonos app: put the speaker on the home Wi-Fi, name its room, update it, and turn on UPnP. No router reservation is needed: both integrations find the speaker by discovery and follow it to a new address.
2. In Home Assistant: confirm the discovered Sonos integration. If it shows no speaker a minute later, reload it (⋮ → Reload); on 2026-12-03 the first load found none and the reload did. Then add the Music Assistant integration with "Use the official Music Assistant app" ticked, so Home Assistant installs the app. Rename Music Assistant's player for the Sonos to `media_player.living_room_music` (its ⚙ in Settings → Entities), the name `config/music.toml` gives.
3. In Music Assistant: add Spotify under Settings → Music Sources, choose Spotify Soloist, and follow its steps: an API key from Spotify's Soloist page, then pairing from the Spotify app on a phone signed in to the same account.
4. In Music Assistant: create a long-lived token for the dashboard, then store it in the Studio's Keychain (3.7), in Terminal on the Studio:

   ```
   security add-generic-password -U -s studio-assistant -a music-assistant-token -w
   ```

5. Put the puck and the Music Assistant player for the Sonos in the same area.

`scripts/ha_setup.py` does the rest through Home Assistant's API, in its `music` step: the latest-episode and shuffle automations (3.3), the ducking automation (3.5), which players Assist sees (3.3), and hiding Music Assistant's other players. Nobody runs it by hand: `scripts/deploy.sh` runs it whenever `config/music.toml`, `music/` or `ha_setup.py` changes, and `scripts/bootstrap_mac.sh` runs it when it points Home Assistant at a new Mac. Signing in to Spotify needs a phone, so it stays by hand.

Music Assistant decrypts and re-encodes every song inside the Home Assistant VM. At 3 GB and 2 cores its Spotify streams stalled and the first song took over 30 seconds; at 8 GB and 4 cores, the size `scripts/haos_vm.sh` now gives a new VM, they played at once (2026-12-04).

### 3.3 "Play X" by voice

Home Assistant matches the sentence itself, before our agent is asked. These sentences come from Home Assistant's built-in set (the `HassMediaSearchAndPlay` intent):

| You say | What Home Assistant searches |
|---|---|
| "play Pre-Romance by eill" | everything, for "Pre-Romance by eill" |
| "play the song Pre-Romance by eill" | songs only, for "Pre-Romance by eill" |
| "play the album OK Computer" | albums only, for "OK Computer" |
| "play Radiohead in the living room" | everything, for "Radiohead", on the living room's player |

The words "song" or "track", "album", "artist", "playlist", and "podcast" narrow the search. Nothing splits "by eill" off: the whole phrase is the search text, and Spotify's search makes sense of it. Music Assistant asks Spotify for up to five results of each kind, and Home Assistant plays the first one. Artists come first in that list, so a plain "play X" may start an artist rather than the song; saying "the song" avoids that.

The player is the one in the puck's area. Only the Music Assistant player for the Sonos is exposed to Assist. The Sonos integration's player for the same speaker is hidden, and so is Music Assistant's player for the puck, which sits in the same area: with two searchable players in the area, Home Assistant plays on neither.

Podcasts:

- "Play the podcast Morning Brief" starts at the oldest episode you have not finished. That suits a series, not a daily show.
- "Play the latest episode of Morning Brief" uses Music Assistant's `start_item: latest`, which plays the newest episode. Home Assistant's built-in sentences cannot pass it, so one automation adds the sentence:

```yaml
id: music_latest_episode
alias: Play the latest episode of a podcast
triggers:
  - trigger: conversation
    command: "play the (latest|newest) [episode of] {podcast}"
actions:
  - action: music_assistant.play_media
    target:
      entity_id: media_player.living_room_music
    data:
      media_id: "{{ trigger.slots.podcast }}"
      media_type: podcast
      start_item: latest
  - set_conversation_response: "Playing the latest {{ trigger.slots.podcast }}."
```

Music Assistant finds the podcast by name, as it does for "play X".

Shuffle:

| You say | What happens |
|---|---|
| "shuffle my playlist Running", "play the playlist Running on shuffle" (or "… shuffled") | Shuffle turns on, then the playlist plays shuffled |
| "turn on shuffle", "shuffle on" | Shuffle turns on for what is playing; the songs not yet played are shuffled |
| "turn off shuffle", "shuffle off", "stop shuffling" | Shuffle turns off; the songs not yet played go back in order |

Home Assistant's built-in sentences have no shuffle, and Home Assistant 2026.9's `music_assistant.play_media` has no `shuffle` field (it arrives in 2026.12), so the `music_shuffle` automation adds the sentences. It turns the queue's shuffle on with `media_player.shuffle_set` before it plays the playlist, because Music Assistant (2.10.15) keeps the queue's shuffle when a playlist starts and shuffles the playlist as it loads it. Turning it on after the play would shuffle the rest but always start on the playlist's first song.

Shuffle is a setting of the queue, so it stays on after "shuffle my playlist …": a later "play my playlist Gym" or "play Radiohead" plays shuffled too. Starting an album or a podcast turns it off, since those have an order of their own, and so does "turn off shuffle". Only playlists are shuffled by name; "play the album OK Computer" followed by "turn on shuffle" shuffles an album after its first song.

### 3.4 Shortcuts

A shortcut is a few phrases and one Spotify item: a song, album, playlist, artist, podcast episode, or a podcast's latest episode. All shortcuts live in one Home Assistant automation that the dashboard writes whole on every save:

```yaml
id: music_shortcuts
alias: Music shortcuts (written by the dashboard)
mode: restart
triggers:
  - trigger: conversation
    id: "1"
    command:
      - play my eill song
      - play pre romance
actions:
  - choose:
      - conditions:
          - condition: trigger
            id: "1"
        sequence:
          - action: music_assistant.play_media
            target:
              entity_id: media_player.living_room_music
            data:
              media_id: spotify://track/…
              media_type: track
          - set_conversation_response: Playing Pre-Romance.
```

Home Assistant checks sentence triggers before its built-in sentences, so a shortcut wins over "play X". Two automations whose sentences match the same words both run, so a phrase that already matches another automation's sentence (for example "play the latest episode of …", 3.3) is refused rather than saved. The dashboard finds those by asking Home Assistant what each new phrase matches before it saves (3.7): a sentence trigger whose sentence is not one of the shortcuts' own is a clash.

A phrase is plain words: letters, digits, spaces, apostrophes, and hyphens, at most 80 characters. Home Assistant reads `[ ] ( ) | { } < >` as sentence syntax, so a phrase holding one could match far more than you typed; the dashboard refuses those characters. Each phrase belongs to one shortcut. Very general phrases ("play music", "pause", "next") are flagged, because they would take over requests that mean something else.

A song shortcut also answers to its title, so typed phrases are optional for a song:

| Said | The speech recognizer writes | Matched by |
|---|---|---|
| "play the song Fight Together" | `Play the song "Fight Together."` | `play the song "Fight Together"` |
| | `Play the song 'Fight Together.'` | `play the song 'Fight Together'` |
| | `Play the song Fight Together.` | `play the song Fight Together` |

- **Why three.** Qwen3-ASR often puts a title in quotation marks. Home Assistant drops full stops, commas, question marks and exclamation marks before it matches, but keeps quotation marks, and a sentence matches only the marks it holds. On 2026-12-09 the shortcut phrase "play the song fight together" never fired: every request came out quoted and went to the built-in search, which played another song of the same name.
- **The title.** The Spotify name without a trailing `(…)`, `[…]`, `（…）` or ` - …` ("Fight Together (From ONE PIECE)" is said "Fight Together"), and without `. , ! ?`. A title that is then not plain words ("Rock & Roll") or too long gets no title phrases, and the song needs a typed phrase.
- **Written, not stored.** The title phrases are made when the automation is written (`trigger_phrases`), so every saved song has them once the dashboard restarts and rewrites the automation. A title phrase that another shortcut already says, typed or from its own title, is left to that shortcut, since both would run. The tab lists the plain form under each song's phrases.

### 3.5 Ducking

One automation, written by `ha_setup.py`, watches the puck:

```yaml
id: music_ducking
alias: Duck the Sonos while Jarvis listens or speaks
mode: single
triggers:
  - trigger: state
    entity_id: assist_satellite.living_room_puck
    from: idle
    to: [listening, processing, responding]
variables:
  speaker: media_player.living_room
  ducked_volume: 0.1
  saved_volume: "{{ state_attr('media_player.living_room', 'volume_level') }}"
conditions:
  - condition: template
    value_template: "{{ saved_volume is number and saved_volume > ducked_volume }}"
actions:
  - action: media_player.volume_set
    target:
      entity_id: "{{ speaker }}"
    data:
      volume_level: "{{ ducked_volume }}"
  - wait_template: "{{ is_state('assist_satellite.living_room_puck', 'idle') }}"
    timeout: "00:03:00"
  - if:
      - condition: template
        value_template: >-
          {{ state_attr(speaker, 'volume_level') is number
             and (state_attr(speaker, 'volume_level') - ducked_volume) | abs <= 0.05 }}
    then:
      - action: media_player.volume_set
        target:
          entity_id: "{{ speaker }}"
        data:
          volume_level: >-
            {{ ([[saved_volume + state_attr(speaker, 'volume_level') - ducked_volume, 0] | max, 1] | min) | round(2) }}
```

- It saves only the volume. Sonos's snapshot and restore would also restart the source, which cuts off a Bluetooth stream from the laptop.
- It does not check that the Sonos is playing, so Bluetooth and AirPlay audio are ducked too.
- It stays down through follow-up questions, and comes back once the puck is idle again, or after three minutes at most.
- It keeps a volume command heard while ducked:
  - **Nothing said about the volume:** the saved volume comes back.
  - **"Volume down" or "volume up":** Music Assistant moves the ducked volume 1 to 3 points, and the saved volume comes back moved by the same amount.
  - **"Set the volume to 40%":** a change of more than 5 points from the ducked volume is a level you chose, so it stays.
- It uses the Sonos integration's player, whose volume works whatever the speaker is playing.

Ducking starts only after the wake word, so "Hey Jarvis" itself has to be heard over the music. Keep the Sonos a few feet from the puck and the volume moderate. Jarvis's answers stay on the puck's speaker.

### 3.6 The Music tab

The dashboard gets a sixth tab, Music, beside Pronunciation. The mockup the user approved on 2026-12-03 is the reference for its layout.

- **Find music.** A type (song, album, playlist, artist, podcast), a title, and an optional artist. Each result has ▶, which plays it on the Sonos, and "Make a shortcut". An album opens to its songs and a podcast to its episodes, newest first, with a box to find an episode by its title. A podcast also offers "Shortcut for the latest episode".
- **New shortcut.** What it plays, and its phrases, one per line; a song needs none, since it answers to its title (3.4). Each phrase is checked as you type (3.4): ready, taken by another shortcut, not allowed, repeated, or too general. "Check with Home Assistant" asks Home Assistant what each phrase matches today without running anything (3.7), which finds a clash with another automation.
- **Shortcuts.** The saved list, with ▶, Edit, and Delete (which asks first). After a save, the page says whether Home Assistant has the new automation (3.7).
- **Try a phrase.** Shows what Home Assistant would do with any sentence: a shortcut, "play X", the latest-episode sentence, or not music.
- **Names to listen for.** The speech recognizer's word list (3.8).
- **Saved versions.** The last ten saves, each restorable, as on the Pronunciation tab. A save names the revision the page last read; a save made from an older page is refused with 409, so one tab never undoes another's change.

### 3.7 The dashboard's side

New routes, all under `/api/music/`:

| Route | Does |
|---|---|
| `GET /api/music` | Shortcuts, names, revision, versions, and whether Home Assistant's automation matches the live copy |
| `POST /api/music/search` | Calls Home Assistant's `music_assistant.search` (with `return_response`) |
| `POST /api/music/browse` | An album's songs through Home Assistant's `media_player.browse_media`; a podcast's episodes through Music Assistant's own API |
| `POST /api/music/play` | Plays an item on the Sonos with `music_assistant.play_media` |
| `PUT`, `DELETE /api/music/shortcuts` | Adds, edits, or deletes a shortcut |
| `PUT`, `DELETE /api/music/names` | Adds or removes a name |
| `POST /api/music/restore` | Restores a saved version |
| `POST /api/music/check` | What Home Assistant matches for each sentence, without running it |

How each reaches Home Assistant and Music Assistant:

- **Writing the automation.** `POST /api/config/automation/config/music_shortcuts` with the whole automation. Home Assistant validates it, writes it to its automations file, and reloads that one automation. The endpoint needs an admin token; `HA_TOKEN` is the owner's.
- **When Home Assistant does not answer**, the live copy is still saved and the page says the automation is not in Home Assistant yet, with a button to try again. When the dashboard starts, it compares Home Assistant's automation with the live copy and rewrites it if they differ, so a rebuilt Home Assistant gets its shortcuts back.
- **Checking a phrase** uses the websocket command behind Developer tools → Assist, `conversation/agent/homeassistant/debug`. It only recognises: a sentence trigger comes back as `source: trigger` with the matched sentence, a built-in sentence as `source: builtin` with its intent and slots, and nothing runs. `/api/conversation/process` would run the match, so it is not used.
- **Podcast episodes.** Home Assistant's Music Assistant browser leaves podcasts out ("we cannot browse their episodes"), so the dashboard asks Music Assistant directly: `music/podcasts/podcast_episodes` on its HTTP API (port 8095), newest first, with an optional title search. Music Assistant's long-lived tokens last a year. The token lives in the Keychain (service `studio-assistant`, account `music-assistant-token`, beside the Brave and Finnhub keys), as doc 12 §3.9 asks of new credentials, and never reaches the browser.
- **The play and search calls** run as Home Assistant actions on the Music Assistant player; the dashboard calls nothing on Spotify itself.

### 3.8 Names for the speech recognizer

Qwen3-ASR takes a context text with each transcription, which biases it toward the names in it, so "eill" comes out spelt as Spotify spells it. Today that text is `context` in `config/speech.toml`, read once when the speech server starts.

- The Music tab keeps a names list. Saving a shortcut whose artist is not on it offers to add the artist.
- The speech server joins `context` with the list and reloads the list when its file changes, as the voice server already reloads the pronunciation dictionaries (`LivePronunciations`). A change takes effect on the next question, with no restart.
- The list holds at most 100 names, because it is sent with every question.

`speech-names-check` (`speech_server/names_check.py`) transcribes a folder of clips without and with the names and prints both. The first run, on 2026-12-04 on the laptop, used synthetic clips: macOS's `say` speaking each name spelt the way it sounds, such as "ale" for eill.

| Measure | Without the names | With them |
|---|---|---|
| Names spelt right (6 clips) | 0 | 5 |
| Mean time per clip | 0.274 s | 0.293 s |

- **What the list fixed.** Five names came out as spelt: "Ael" became "Eill", "Amy Lyon" became "Aimyon", and "Yo Ass So B" became "YOASOBI".
- **What it did not.** "play my ale song" stayed "ale": a name inside a made-up phrase was not pulled toward the list. Shortcut phrases should use words the recognizer already writes, as the tab's hint says.
- **One control changed.** "Play the latest episode of Hard Fork" came back as "Played the latest episode…", which the latest-episode sentence would miss.
- **Next.** Recordings of the household saying the names are the real test. Save them as 16 kHz WAVs with a `.txt` of what was said beside each, and run the check again.

### 3.9 Storage

The shortcuts and the names are stored the way the pronunciation dictionaries are:

- **The live copy** is in `~/Library/Application Support/studio-assistant/music/` (`shortcuts.json`, `names.json`). The dashboard edits it and the speech server reads `names.json`.
- **The last ten versions** are kept beside it.
- **Git's copy** is in `config/music/`. It changes only through a pull request made from the live copy, by `uv run music pull` on the laptop, which shares its steps with `uv run pronunciations pull`.

The revision and history logic in `PronunciationStore` moves into one shared store that both features use, rather than being copied.

A shortcut is stored as its phrases, the Music Assistant URI, the media type, the name and line the tab shows, and `start_item: latest` for a podcast's latest episode.

### 3.10 Security

The dashboard has no login. It answers the home network only, refuses requests addressed to other hosts or sent from other sites (doc 13), and gains its first write into Home Assistant. That write is narrow:

1. **What it can write.** Only the `music_shortcuts` automation, in the fixed shape of 3.4. The page sends phrases and an item, never YAML.
2. **Phrases.** Plain words only (3.4), so a phrase cannot widen its own trigger. At most ten phrases a shortcut and 80 characters a phrase.
3. **Items.** A URI must have Music Assistant's form, `provider://type/id`, and the dashboard resolves it through Music Assistant before saving; anything else is refused.
4. **Names.** Plain words, at most 40 characters each and 100 in all. They reach only the speech recognizer's context text.
5. **What leaves the house.** Search text and what you play go to Spotify through Music Assistant; cover art is loaded from Spotify's image servers by the browser. Podcast searches reach Apple when iTunes Podcast Search is asked.
6. **Credentials.** `HA_TOKEN` (as today) and the Music Assistant token (Keychain) stay on the Mac. The browser sees neither.
7. **The model.** None of this goes through the language model, so nothing a web page or email says can make a shortcut.

### 3.11 Build order

Each is its own pull request, stacked on the one before:

1. `config/music.toml` and the `music` step of `scripts/ha_setup.py`: the ducking, latest-episode and shuffle automations, and which players Assist sees.
2. The shared live-copy store, the shortcuts and names files, the Home Assistant and Music Assistant calls, the `/api/music` routes, `uv run music pull`, and their tests.
3. The Music tab.
4. The speech server's live names list, with the clip test of 3.8.

Pull requests 1 to 3 are tested against fakes of Home Assistant and Music Assistant; each is tried on the Studio once Music Assistant and Spotify are set up there (3.2).

## 4. Packages and what they do for the business logic

| Package | What it does |
|---|---|
| Music Assistant (Home Assistant app and integration) | Search, queues, streaming to the Sonos, Spotify and podcast providers |
| Home Assistant's Sonos integration | The speaker's volume and transport, for ducking |
| `httpx` (already used) | The dashboard's calls to Home Assistant's REST API and Music Assistant's HTTP API |
| `ops/ha_client.py` (ours) | Home Assistant's REST and websocket calls, shared with `ha_setup.py` |

No new Python packages.

## 5. Configuration we control

**`config/music.toml`**, read by `ha_setup.py` and the dashboard:

| Setting | Default | Purpose |
|---|---|---|
| `home_assistant.player` | `media_player.living_room_music` | The Music Assistant player that shortcuts and the latest-episode and shuffle sentences play on |
| `home_assistant.speaker` | empty | The Sonos integration's player, which ducking turns down |
| `home_assistant.satellite` | empty | The puck whose state ducking follows |
| `ducking.volume` | 0.1 | How low the Sonos goes while Jarvis listens and speaks |
| `ducking.limit_seconds` | 180 | The longest the Sonos stays ducked |
| `music_assistant.url` | `http://192.168.1.156:8095` | Music Assistant's HTTP API |
| `tab.search_limit` | 5 | Results of each kind the tab shows |
| `tab.names_limit` | 100 | The most names the speech recognizer is sent |

An empty entity means the only one of its kind: the one Music Assistant player, the one Sonos player, and the one Assist satellite Home Assistant has. Music Assistant keeps a player for every speaker it ever saw, so its player for the Sonos is named. When there are several, or none, the `music` step names the candidates and writes nothing; an entity named here must exist. The YAML in 3.3 to 3.5 uses example names.

**Elsewhere:**

- `~/Library/Application Support/studio-assistant/music/`: the live shortcuts and names (3.9).
- `config/music/`: git's copy.
- The Keychain: the Music Assistant token. `scripts/bootstrap_mac.sh` asks for it on a new Mac and `scripts/export_to_new_mac.sh` carries it over, as they do the Brave key.
- `config/speech.toml` `context`: the fixed part of the speech recognizer's context text.

## 6. Failure modes

| Failure | What happens | What to do |
|---|---|---|
| Music Assistant is down | "Play X" and shortcuts fail; Jarvis says it could not play. The tab says Music Assistant did not answer. | Restart the Music Assistant app in Home Assistant. |
| Spotify sign-in expired | Searches return nothing from Spotify. | Sign in again under Music Assistant's Spotify source. |
| Sonos not found | The Sonos integration has no device. Discovery uses multicast, which the VM's Wi-Fi bridge can drop. | Reload the Sonos integration. If it still finds nothing, reserve the speaker's address on the router and give it to the integration by hand. |
| "Subscriptions failed" in Repairs | The speaker cannot send its updates to Home Assistant on TCP 1400, so Home Assistant polls it instead and learns of changes a few seconds late. | Check the Sonos integration's diagnostics: `subscriptions_failed: false` with events counted means a startup failure that cleared; ignore the repair. |
| Spotify plays nothing, with `error audio key` in Music Assistant's log | librespot is blocked for the account; search still works. | Run the Spotify source's setup again and choose Spotify Soloist. |
| Songs stall or take 30 seconds to start | The VM is short of memory or cores. | Give the VM 8 GB and 4 cores in UTM (VM stopped). |
| Music Assistant tells the speaker an old address | After the VM's address changes, Music Assistant keeps the one it found at start, so the Sonos fetches songs from nowhere. | Restart the Music Assistant app; its `/info` then shows the new `base_url`. |
| Home Assistant does not answer a save | The live copy is saved; the tab shows the shortcut is not in Home Assistant yet. | "Try again now", or restart the dashboard, which rewrites the automation. |
| Home Assistant rebuilt | Shortcuts are missing until the dashboard starts. The ducking, latest-episode and shuffle automations are missing until the `music` step runs. | `bootstrap_mac.sh` runs the step; otherwise run `uv run python scripts/ha_setup.py --only music`, and restart the dashboard. |
| Music Assistant token expired (after a year) | The tab cannot list podcast episodes; everything else works. | Create a new token in Music Assistant and store it in the Keychain. |
| A phrase is misheard | The phrase falls through to "play X" or to the agent. | Pick an easier phrase, or add the hard name to the names list. |
| A Spotify item is removed | Its shortcut fails to play. | Edit the shortcut and choose the item again. |
| The wake word is not heard over the music | Nothing happens, since ducking starts only after the wake word. | Lower the music or move the Sonos further from the puck. |

## 7. Concepts for newcomers

**Provider and player.** Music Assistant's two halves: a provider is where music comes from (Spotify, a podcast directory), a player is where it goes (the Sonos).

**Intent and sentence trigger.** An intent is a built-in action Home Assistant knows, such as searching and playing media, reached by its built-in sentences. A sentence trigger is a sentence an automation adds; Home Assistant checks those first.

**Music Assistant URI.** An item's address, `provider://type/id`, such as `spotify://track/…`. A shortcut stores one, so it plays the same item every time.

**Ducking.** Lowering music while someone speaks, then raising it again.

**Context biasing.** Giving a speech recognizer words it should expect, so it spells them the way you want.

## 8. Sources

Read on 2026-12-03.

- Music Assistant, Spotify provider (Premium, engines, Client ID, redirect URI): [music-assistant.io/music-providers/spotify](https://www.music-assistant.io/music-providers/spotify/)
- Music Assistant, Sonos players: [music-assistant.io/player-support/sonos](https://www.music-assistant.io/player-support/sonos/)
- Music Assistant, voice control: [music-assistant.io/integration/voice](https://www.music-assistant.io/integration/voice/)
- Music Assistant, iTunes Podcast Search: [music-assistant.io/music-providers/itunes-podcast](https://www.music-assistant.io/music-providers/itunes-podcast/)
- Music Assistant server source: the latest-episode keyword (`controllers/player_queues/media_resolver.py`), which media keeps the queue's shuffle (`controllers/player_queues/controller.py`, `_settled_shuffle`), podcast episodes (`controllers/music/media/podcasts.py`), and tokens (`controllers/webserver/auth.py`): [github.com/music-assistant/server](https://github.com/music-assistant/server)
- Home Assistant, Music Assistant integration and its actions: [home-assistant.io/integrations/music_assistant](https://www.home-assistant.io/integrations/music_assistant/)
- Home Assistant, Sonos integration (UPnP, ports, announce): [home-assistant.io/integrations/sonos](https://www.home-assistant.io/integrations/sonos/)
- Home Assistant, Spotify integration (Sonos not supported): [home-assistant.io/integrations/spotify](https://www.home-assistant.io/integrations/spotify/)
- Home Assistant, sentence triggers (syntax, wildcards, priority): [home-assistant.io/triggers/conversation](https://www.home-assistant.io/triggers/conversation/)
- Home Assistant core source: `media_player/intent.py`, `music_assistant/media_browser.py`, `music_assistant/services.yaml`, `config/automation.py`, `conversation/http.py`, `conversation/default_agent.py`: [github.com/home-assistant/core](https://github.com/home-assistant/core)
- Home Assistant's English sentences: `sentences/en/HassMediaSearchAndPlay/` and `lists/en/media.yaml`: [github.com/OHF-Voice/intents](https://github.com/OHF-Voice/intents)
