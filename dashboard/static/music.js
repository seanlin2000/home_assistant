// The Music tab (design doc v2/07 §3.6): find music, open an album or a podcast, turn an item and some spoken phrases into a shortcut Home Assistant
// plays without a search, try a phrase, and keep the names the speech recognizer listens for. It loads before app.js and only defines functions,
// which use app.js's helpers ($, el, sectionHead, plural, getJsonOrReason) once called. Every change names the revision this page last read; one
// refused because another tab saved first reloads the tab and says so, keeping what was typed in the form.

const MUSIC_KINDS = ["Song", "Album", "Playlist", "Artist", "Podcast"];
const MUSIC_TITLE_LABELS = { Song: "Song title", Album: "Album title", Playlist: "Playlist name", Artist: "Artist name", Podcast: "Podcast name" };
const MUSIC_WITH_ARTIST = new Set(["Song", "Album"]);
const MUSIC_MAX_PHRASE = 80;
const MUSIC_PLAIN_PHRASE = /^[\p{L}\p{N}][\p{L}\p{N}'’ -]*$/u;
// Phrases Home Assistant would take from its own meaning: a shortcut on one of them plays this item whenever it is said.
const MUSIC_TOO_GENERAL = new Set(["play", "play music", "play something", "play a song", "pause", "stop", "next", "resume", "skip"]);
const MUSIC_TRY_HINT = "Try “play radiohead”, “play the latest episode of the daily” or “what time is it”.";

const music = {
  view: null,
  kind: "Song",
  title: "",
  artist: "",
  results: null,
  opened: null,
  episodeSearch: "",
  chosen: null,
  phrases: "",
  editingId: null,
  homeAssistantChecks: null,
  formError: "",
  listError: "",
  namesError: "",
  outcome: null,
  offerName: "",
  confirmingId: null,
  newName: "",
  tryText: "",
  tryResult: null,
  playing: "",
};

const phraseKey = (phrase) => phrase.toLowerCase().replace(/['’]/g, "").replace(/-/g, " ").replace(/\s+/g, " ").trim();
const typedPhrases = () => music.phrases.split("\n").map((line) => line.replace(/\s+/g, " ").trim()).filter(Boolean);
const musicPost = (path, body, method = "POST") => fetch(`/api/music${path}`, { method, headers: { "content-type": "application/json" }, body: JSON.stringify(body) });

async function refreshMusic() {
  try {
    music.view = await getJsonOrReason("/api/music");
    renderMusic();
  } catch (error) {
    $("music-page").replaceChildren(el("section", { class: "panel" }, sectionHead("Music"), el("div", { class: "note-line" }, String(error.message || error))));
  }
}

function renderMusic() {
  const main = el("div", { class: "music-column" }, findPanel(), music.opened ? openedPanel() : null, music.chosen ? shortcutFormPanel() : null, shortcutsPanel());
  const side = el("div", { class: "music-column" }, tryPanel(), namesPanel(), versionsPanel());
  $("music-page").replaceChildren(el("div", { class: "pron-layout" }, main, side));
}

async function answerOf(response) {
  const answer = await response.json();
  if (!response.ok) throw Object.assign(new Error(answer.error || `${response.status}`), { status: response.status });
  return answer;
}

function findPanel() {
  const pills = MUSIC_KINDS.map((kind) => el("button", { type: "button", class: `music-pill${kind === music.kind ? " on" : ""}`, "aria-pressed": String(kind === music.kind), onclick: () => pickKind(kind) }, kind));
  const title = el("input", { class: "pron-input", value: music.title, placeholder: "Pre-Romance", oninput: (event) => (music.title = event.target.value) });
  const artist = el("input", { class: "pron-input", value: music.artist, placeholder: "eill", oninput: (event) => (music.artist = event.target.value) });
  return el(
    "section",
    { class: "panel", "aria-label": "Find music" },
    sectionHead("Find music", "Music Assistant searches Spotify and the podcast directory"),
    el(
      "form",
      { class: "music-form", onsubmit: search },
      el("div", { class: "music-pills", role: "group", "aria-label": "What to find" }, pills),
      el("label", { class: "music-field" }, el("span", {}, MUSIC_TITLE_LABELS[music.kind]), title),
      MUSIC_WITH_ARTIST.has(music.kind) ? el("label", { class: "music-field" }, el("span", {}, "Artist (optional)"), artist) : null,
      el("button", { type: "submit", class: "button primary" }, "Search"),
    ),
    el("div", { id: "music-find-error", class: "pron-error", role: "alert" }),
    music.playing ? el("div", { class: "note-line" }, `▶ Playing “${music.playing}” on the Sonos.`) : null,
    music.results ? resultList() : null,
  );
}

function pickKind(kind) {
  Object.assign(music, { kind, results: null });
  renderMusic();
}

async function search(event) {
  event.preventDefault();
  if (!music.title.trim()) return showMusicError("music-find-error", "Type what to find first.");
  try {
    const body = { title: music.title.trim(), artist: MUSIC_WITH_ARTIST.has(music.kind) ? music.artist.trim() : "", kind: music.kind };
    music.results = (await answerOf(await musicPost("/search", body))).items;
    renderMusic();
  } catch (error) {
    showMusicError("music-find-error", error.message);
  }
}

function resultList() {
  if (!music.results.length) return el("div", { class: "note-line" }, "Music Assistant found nothing by that name.");
  return el("div", { class: "music-list" }, music.results.map(resultRow));
}

function resultRow(item) {
  const opens = item.kind === "Album" ? "Show songs" : item.kind === "Podcast" ? "Show episodes" : null;
  return el(
    "div",
    { class: `music-item${music.chosen && music.chosen.uri === item.uri ? " chosen" : ""}` },
    cover(item),
    itemText(item.name, `${item.kind} · ${item.line}`),
    el(
      "div",
      { class: "music-actions" },
      sonosPlayButton(item),
      opens ? el("button", { type: "button", class: "button", onclick: () => openItem(item) }, opens) : null,
      el("button", { type: "button", class: "button", onclick: () => chooseItem(item) }, "Make a shortcut"),
    ),
  );
}

function cover(item) {
  const placeholder = () => el("div", { class: "music-cover", "aria-hidden": "true" }, "♪");
  if (!item.image) return placeholder();
  return el("img", { class: "music-cover", src: item.image, alt: "", loading: "lazy", referrerpolicy: "no-referrer", onerror: (event) => event.currentTarget.replaceWith(placeholder()) });
}

const itemText = (name, line) => el("div", { class: "music-item-text" }, el("div", { class: "music-item-name" }, name), el("div", { class: "music-item-line" }, line));

function sonosPlayButton(item, latestEpisode = false, label = "▶") {
  return el("button", { type: "button", class: "button", title: `Play ${item.name} on the Sonos`, onclick: (event) => play(event.currentTarget, item, latestEpisode) }, label);
}

async function play(button, item, latestEpisode) {
  button.disabled = true;
  try {
    await answerOf(await musicPost("/play", { uri: item.uri, latest_episode: latestEpisode }));
    music.playing = latestEpisode ? `the latest ${item.name}` : item.name;
    renderMusic();
  } catch (error) {
    button.disabled = false;
    showMusicError("music-find-error", error.message);
  }
}

async function openItem(item) {
  Object.assign(music, { opened: { item, songs: [], episodes: [], loading: true }, episodeSearch: "" });
  renderMusic();
  await loadOpened();
}

async function loadOpened() {
  try {
    const listing = await answerOf(await musicPost("/browse", { uri: music.opened.item.uri, search: music.episodeSearch.trim() }));
    Object.assign(music.opened, listing, { loading: false, error: "" });
  } catch (error) {
    Object.assign(music.opened, { loading: false, error: error.message });
  }
  renderMusic();
}

function openedPanel() {
  const { item } = music.opened;
  const isPodcast = item.kind === "Podcast";
  const head = el(
    "div",
    { class: "music-open-head" },
    cover(item),
    itemText(item.name, isPodcast ? "podcast · newest first, from Music Assistant" : `${item.line} · album · ${plural(music.opened.songs.length, "song")}`),
    el(
      "div",
      { class: "music-actions" },
      isPodcast ? null : sonosPlayButton(item, false, "▶ Play album"),
      el("button", { type: "button", class: "button", onclick: () => chooseItem(item, isPodcast) }, isPodcast ? "Shortcut for the latest episode" : "Make a shortcut"),
      el("button", { type: "button", class: "button", onclick: closeOpened }, "Close"),
    ),
  );
  return el("section", { class: "panel", "aria-label": isPodcast ? "Episodes" : "Songs" }, head, isPodcast ? episodeSearchForm() : null, openedRows());
}

function closeOpened() {
  music.opened = null;
  renderMusic();
}

function episodeSearchForm() {
  const input = el("input", { type: "search", class: "pron-search", placeholder: "Find an episode", "aria-label": "Find an episode", value: music.episodeSearch, oninput: (event) => (music.episodeSearch = event.target.value) });
  return el("form", { class: "music-inline", onsubmit: (event) => (event.preventDefault(), loadOpened()) }, input, el("button", { type: "submit", class: "button" }, "Find"));
}

function openedRows() {
  const { loading, error, songs, episodes } = music.opened;
  if (loading) return el("div", { class: "note-line" }, "Loading…");
  if (error) return el("div", { class: "pron-error" }, error);
  if (music.opened.item.kind === "Podcast") return episodes.length ? el("div", { class: "music-list" }, episodes.map(episodeRow)) : el("div", { class: "note-line" }, "No episode title has those words.");
  return el("div", { class: "music-list" }, songs.map((song, index) => songRow(song, index + 1)));
}

function songRow(song, number) {
  return el("div", { class: "music-item" }, el("span", { class: "music-number" }, number), itemText(song.name, song.line), el("div", { class: "music-actions" }, sonosPlayButton(song), shortcutButton(song)));
}

function episodeRow(episode, index) {
  const facts = [episode.released ? new Date(`${episode.released}T12:00:00`).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" }) : null, episode.minutes ? `${episode.minutes} min` : null, episode.fully_played ? "played" : null];
  const item = { uri: episode.uri, name: episode.name, kind: "Episode", line: music.opened.item.name, artist: "" };
  return el(
    "div",
    { class: "music-item" },
    itemText(episode.name, facts.filter(Boolean).join(" · ")),
    index === 0 && !music.episodeSearch.trim() ? el("span", { class: "badge" }, "newest") : null,
    el("div", { class: "music-actions" }, sonosPlayButton(item), shortcutButton(item)),
  );
}

const shortcutButton = (item) => el("button", { type: "button", class: "button", onclick: () => chooseItem(item) }, "Make a shortcut");

function chooseItem(item, latestEpisode = false) {
  Object.assign(music, { chosen: { ...item, latest_episode: latestEpisode }, editingId: null, phrases: "", homeAssistantChecks: null, formError: "", outcome: null });
  renderMusic();
  document.querySelector(".music-phrases")?.focus();
}

function shortcutFormPanel() {
  const chosen = music.chosen;
  const phrases = el("textarea", { class: "pron-sentence music-phrases", rows: 3, "aria-label": "Phrases, one per line", placeholder: "play my eill song", oninput: (event) => typePhrases(event.target.value) });
  phrases.value = music.phrases;
  return el(
    "section",
    { class: "panel", "aria-label": "Shortcut" },
    sectionHead(music.editingId ? "Edit shortcut" : "New shortcut", "say a phrase to the puck, and Home Assistant plays exactly this, with no search"),
    el(
      "div",
      { class: "music-chosen" },
      cover(chosen),
      itemText(`Plays ${chosen.latest_episode ? `the latest episode of ${chosen.name}` : chosen.name}`, `${chosen.kind} · ${chosen.line}`),
      el("div", { class: "music-actions" }, sonosPlayButton(chosen, chosen.latest_episode), el("button", { type: "button", class: "button", onclick: cancelShortcut }, "Cancel")),
    ),
    el("label", { class: "music-field" }, el("span", {}, "Phrases, one per line"), phrases),
    el("div", { id: "music-checks", class: "music-checks" }, phraseChecks()),
    el(
      "div",
      { class: "pron-buttons" },
      el("button", { type: "button", class: "button", onclick: checkWithHomeAssistant }, "Check with Home Assistant"),
      el("button", { type: "button", class: "button primary", onclick: saveShortcut }, "Save"),
    ),
    el("div", { class: "note-line" }, "Use plain words. Pick phrases that are easy to say: the speech recognizer still has to hear them right. Case and punctuation don't matter."),
    chosen.kind === "Song" ? el("div", { class: "note-line" }, "A song also plays when you say “play the song” and its title, so phrases are optional.") : null,
    el("div", { id: "music-form-error", class: "pron-error", role: "alert" }, music.formError),
  );
}

function typePhrases(text) {
  Object.assign(music, { phrases: text, homeAssistantChecks: null });
  $("music-checks").replaceChildren(...phraseChecks());
}

function cancelShortcut() {
  Object.assign(music, { chosen: null, editingId: null, phrases: "", homeAssistantChecks: null, formError: "" });
  renderMusic();
}

// Checked here as they are typed; "Check with Home Assistant" adds what Home Assistant's own matcher says, which catches other automations too.
function phraseChecks() {
  const taken = new Map(music.view.shortcuts.filter((shortcut) => shortcut.id !== music.editingId).flatMap((shortcut) => shortcut.phrases.map((phrase) => [phraseKey(phrase), shortcut.name])));
  const seen = new Set();
  return typedPhrases().map((phrase, index) => {
    const verdict = localVerdict(phrase, taken, seen) || homeAssistantVerdict(index) || ["", "ready", "This shortcut wins over the built-in “play …” search."];
    seen.add(phraseKey(phrase));
    return el("div", { class: "music-check" }, el("span", { class: `badge ${verdict[0]}` }, verdict[1]), el("span", { class: "music-check-phrase" }, phrase), el("span", { class: "music-check-why" }, verdict[2]));
  });
}

function localVerdict(phrase, taken, seen) {
  const key = phraseKey(phrase);
  if (phrase.length > MUSIC_MAX_PHRASE) return ["bad", "too long", `Keep it to ${MUSIC_MAX_PHRASE} characters.`];
  if (!MUSIC_PLAIN_PHRASE.test(phrase)) return ["bad", "not allowed", "Use only letters, digits, spaces, apostrophes and hyphens: other marks change what a sentence matches."];
  if (taken.has(key)) return ["bad", "taken", `Already plays ${taken.get(key)}.`];
  if (seen.has(key)) return ["bad", "repeated", "This phrase is in the list twice."];
  if (MUSIC_TOO_GENERAL.has(key)) return ["warn", "too general", `Every “${phrase}” would play this instead of doing what it says.`];
  return null;
}

function homeAssistantVerdict(index) {
  const match = music.homeAssistantChecks && music.homeAssistantChecks[index];
  if (!match) return null;
  if (match.kind === "sentence") return ["bad", "taken", `${match.detail}. Both would run, so choose another phrase.`];
  if (match.kind === "shortcut" && !editingShortcutHas(match.sentence)) return ["bad", "taken", match.detail];
  if (match.kind === "builtin") return ["good", "ready", `Wins over Home Assistant's ${match.detail}.`];
  return ["good", "ready", "Home Assistant has no sentence like it yet."];
}

function editingShortcutHas(sentence) {
  const editing = music.view.shortcuts.find((shortcut) => shortcut.id === music.editingId);
  return Boolean(editing && editing.phrases.some((phrase) => phraseKey(phrase) === phraseKey(sentence)));
}

async function checkWithHomeAssistant() {
  const phrases = typedPhrases();
  if (!phrases.length) return showMusicError("music-form-error", "Type a phrase first.");
  try {
    music.homeAssistantChecks = (await answerOf(await musicPost("/check", { sentences: phrases }))).matches;
    $("music-checks").replaceChildren(...phraseChecks());
    showMusicError("music-form-error", "");
  } catch (error) {
    showMusicError("music-form-error", error.message);
  }
}

async function saveShortcut() {
  const phrases = typedPhrases();
  if (!phrases.length && music.chosen.kind !== "Song") return showMusicError("music-form-error", "Type at least one phrase.");
  const { uri, name, line, kind, latest_episode } = music.chosen;
  const body = { revision: music.view.revision, shortcut: { phrases, uri, name, line, kind, latest_episode }, replaces: music.editingId };
  const saved = await sendShortcutChange("PUT", "/shortcuts", body, "formError");
  if (!saved) return renderMusic();
  const artist = music.chosen.artist;
  Object.assign(music, { chosen: null, editingId: null, phrases: "", homeAssistantChecks: null, formError: "" });
  music.offerName = artist && !music.view.names.some((listed) => phraseKey(listed) === phraseKey(artist)) ? artist : "";
  renderMusic();
}

// errorField names where a refusal is shown: the shortcut form's error line, or the list's.
async function sendShortcutChange(method, path, body, errorField) {
  Object.assign(music, { formError: "", listError: "" });
  try {
    const response = await musicPost(path, body, method);
    if (response.status === 409) return reloadAfterConflict(() => (music.outcome = "stale"));
    music.view = await answerOf(response);
    music.outcome = music.view.home_assistant === "in sync" ? "saved" : null;
    return true;
  } catch (error) {
    music[errorField] = error.message;
    return false;
  }
}

async function reloadAfterConflict(sayWhy) {
  sayWhy();
  await refreshMusic();
  return false;
}

function showMusicError(id, message) {
  const line = $(id);
  if (line) line.textContent = message;
  return Boolean(line);
}

function shortcutsPanel() {
  const view = music.view;
  return el(
    "section",
    { class: "panel", "aria-label": "Shortcuts" },
    sectionHead("Shortcuts", `revision ${view.revision} · ${plural(view.shortcuts.length, "shortcut")}`),
    outcomeBanner(),
    homeAssistantBanner(),
    nameOffer(),
    gitBanner(view.in_git, view.revision, view.git_revision, "shortcuts"),
    el("div", { id: "music-list-error", class: "pron-error", role: "alert" }, music.listError),
    shortcutTable(),
  );
}

function outcomeBanner() {
  const revision = music.view.revision;
  if (music.outcome === "saved") return el("div", { class: "music-banner good" }, `Saved as revision ${revision} and written to Home Assistant. Say it to the puck to try it.`);
  if (music.outcome === "stale") return el("div", { class: "pron-banner" }, `Another tab saved revision ${revision} first, so nothing was saved. The list below is the newer one; anything you typed is still in the form. Save again to add it.`);
  return null;
}

// Whether Home Assistant's automation holds this list: it may not, after a save Home Assistant missed or a rebuilt virtual machine.
function homeAssistantBanner() {
  const state = music.view.home_assistant;
  if (state === "in sync") return null;
  const why =
    state === "unreachable"
      ? `Saved here as revision ${music.view.revision}, but Home Assistant didn't answer, so these shortcuts may not be live. The dashboard tries again when it starts.`
      : "Home Assistant's shortcuts automation differs from this list, so some phrases may play the wrong thing or nothing.";
  return el("div", { class: "pron-banner" }, why, " ", el("button", { type: "button", class: "button", onclick: writeAgain }, "Write it now"));
}

async function writeAgain(event) {
  event.currentTarget.disabled = true;
  await sendShortcutChange("POST", "/write", {}, "listError");
  renderMusic();
}

function nameOffer() {
  if (!music.offerName) return null;
  const name = music.offerName;
  return el(
    "div",
    { class: "music-banner" },
    `Add “${name}” to the names the speech recognizer listens for? It then writes the name the way Spotify spells it. `,
    el("button", { type: "button", class: "button primary", onclick: () => addName(name) }, `Add ${name}`),
    " ",
    el("button", { type: "button", class: "button", onclick: () => ((music.offerName = ""), renderMusic()) }, "No thanks"),
  );
}

function gitBanner(inGit, revision, gitRevision, what) {
  if (inGit) return null;
  const gitSide = gitRevision === undefined ? "" : gitRevision === null ? ", git has no copy" : `, git has revision ${gitRevision}`;
  return el("div", { class: "pron-banner" }, `The ${what} are not in git yet: live revision ${revision}${gitSide}. On the laptop, run `, el("code", {}, "uv run music pull"), " and merge its pull request.");
}

function shortcutTable() {
  const shortcuts = music.view.shortcuts;
  if (!shortcuts.length) return el("div", { class: "note-line" }, "No shortcuts yet. Find something above and choose Make a shortcut.");
  const head = el("thead", {}, el("tr", {}, el("th", {}, "Say"), el("th", {}, "Plays"), el("th", { class: "pron-actions" }, "")));
  return el("table", { class: "parts pron-table" }, head, el("tbody", {}, shortcuts.map((shortcut) => (music.confirmingId === shortcut.id ? confirmingShortcutRow(shortcut) : shortcutRow(shortcut)))));
}

function shortcutRow(shortcut) {
  const plays = shortcut.latest_episode ? `the latest episode of ${shortcut.name}` : shortcut.name;
  return el(
    "tr",
    {},
    el("td", {}, el("div", { class: "music-said" }, shortcut.phrases.map((phrase) => el("div", {}, phrase)), titlePhraseLine(shortcut))),
    el("td", {}, itemText(plays, `${shortcut.kind} · ${shortcut.line}`)),
    el(
      "td",
      { class: "pron-actions" },
      sonosPlayButton(shortcut, shortcut.latest_episode),
      el("button", { type: "button", class: "button", onclick: () => editShortcut(shortcut) }, "Edit"),
      el("button", { type: "button", class: "button", onclick: () => confirmDelete(shortcut.id) }, "Delete"),
    ),
  );
}

// A song's three "play the song …" sentences differ only in quotation marks, so the list shows the plain one.
function titlePhraseLine(shortcut) {
  const [plain] = music.view.title_phrases[shortcut.id] || [];
  return plain ? el("div", { class: "music-title-phrase" }, `${plain} (quoted or not)`) : null;
}

function confirmingShortcutRow(shortcut) {
  return el(
    "tr",
    { class: "pron-confirming" },
    el("td", { colspan: 2 }, `Delete the shortcut for ${shortcut.name}? Saying “${shortcut.phrases[0] || music.view.title_phrases[shortcut.id][0]}” then goes to Home Assistant's own search.`),
    el(
      "td",
      { class: "pron-actions" },
      el("button", { type: "button", class: "button danger", onclick: () => deleteShortcut(shortcut.id) }, "Delete"),
      el("button", { type: "button", class: "button", onclick: () => confirmDelete(null) }, "Keep"),
    ),
  );
}

function editShortcut(shortcut) {
  Object.assign(music, { chosen: { ...shortcut }, editingId: shortcut.id, phrases: shortcut.phrases.join("\n"), homeAssistantChecks: null, formError: "", outcome: null });
  renderMusic();
  document.querySelector(".music-phrases")?.focus();
}

function confirmDelete(id) {
  music.confirmingId = id;
  renderMusic();
}

async function deleteShortcut(id) {
  music.confirmingId = null;
  await sendShortcutChange("DELETE", "/shortcuts", { revision: music.view.revision, id }, "listError");
  renderMusic();
}

function tryPanel() {
  const input = el("input", { class: "pron-input", value: music.tryText, placeholder: "play my eill song", "aria-label": "A phrase to try", oninput: (event) => (music.tryText = event.target.value) });
  const result = music.tryResult ? el("div", { class: "music-result" }, el("span", { class: "note-line" }, tryKindLabel(music.tryResult.kind)), el("span", {}, music.tryResult.detail)) : null;
  return el(
    "section",
    { class: "panel", "aria-label": "Try a phrase" },
    sectionHead("Try a phrase", "what Home Assistant would do, without doing it"),
    el("form", { class: "music-inline", onsubmit: tryPhrase }, input, el("button", { type: "submit", class: "button primary" }, "Check")),
    el("div", { id: "music-try-error", class: "pron-error", role: "alert" }),
    result,
    el("div", { class: "note-line" }, MUSIC_TRY_HINT),
  );
}

const tryKindLabel = (kind) => ({ shortcut: "A shortcut", sentence: "Another automation", builtin: "Home Assistant's own sentence", none: "No match" })[kind];

async function tryPhrase(event) {
  event.preventDefault();
  if (!music.tryText.trim()) return showMusicError("music-try-error", "Type a phrase first.");
  try {
    music.tryResult = (await answerOf(await musicPost("/check", { sentences: [music.tryText.trim()] }))).matches[0];
    renderMusic();
  } catch (error) {
    showMusicError("music-try-error", error.message);
  }
}

function namesPanel() {
  const view = music.view;
  const chips = view.names.map((name) => el("span", { class: "music-chip" }, name, el("button", { type: "button", "aria-label": `Remove ${name}`, title: `Remove ${name}`, onclick: () => removeName(name) }, "×")));
  const input = el("input", { class: "pron-input", value: music.newName, placeholder: "a name, spelled as on Spotify", "aria-label": "A name to add", maxlength: 40, oninput: (event) => (music.newName = event.target.value) });
  return el(
    "section",
    { class: "panel", "aria-label": "Names to listen for" },
    sectionHead("Names to listen for", `${view.names.length} of ${view.names_limit}`),
    el("div", { class: "note-line" }, "Qwen3-ASR gets this list with every question, so it writes these names the way they are spelled. Changes take effect on the next question."),
    gitBanner(view.names_in_git, view.names_revision, undefined, "names"),
    view.names.length ? el("div", { class: "music-chips" }, chips) : el("div", { class: "note-line" }, "No names yet."),
    el("form", { class: "music-inline", onsubmit: (event) => (event.preventDefault(), addName(music.newName)) }, input, el("button", { type: "submit", class: "button" }, "Add")),
    el("div", { id: "music-names-error", class: "pron-error", role: "alert" }, music.namesError),
  );
}

async function addName(name) {
  if (!name.trim()) return showMusicError("music-names-error", "Type a name first.");
  if (await sendNameChange("PUT", name.trim())) Object.assign(music, { newName: "", offerName: "" });
  renderMusic();
}

async function removeName(name) {
  await sendNameChange("DELETE", name);
  renderMusic();
}

async function sendNameChange(method, name) {
  music.namesError = "";
  try {
    const response = await musicPost("/names", { revision: music.view.names_revision, name }, method);
    if (response.status === 409) return reloadAfterConflict(() => (music.namesError = "Another tab changed the names first, so nothing was saved. The list above is the newer one."));
    music.view = await answerOf(response);
    return true;
  } catch (error) {
    Object.assign(music, { namesError: error.message, offerName: "" });
    return false;
  }
}

function versionsPanel() {
  const view = music.view;
  const rows = view.history.length ? view.history.map((version) => versionRow(version, view.revision)) : [el("li", { class: "note-line" }, "No saves yet.")];
  return el("section", { class: "panel", "aria-label": "Saved versions" }, sectionHead("Saved versions", "the last ten saves of the shortcuts; a restore is saved as a new revision"), el("ol", { class: "pron-history" }, rows));
}

function versionRow(version, current) {
  const when = new Date(version.saved_at).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const action = version.revision === current ? el("span", { class: "badge" }, "current") : el("button", { type: "button", class: "button", onclick: () => restoreShortcuts(version.revision) }, "Restore");
  const changes = version.changes.map((change) => el("li", { class: change.startsWith("−") ? "removed" : change.startsWith("+") ? "added" : "" }, change));
  return el("li", { class: "pron-version" }, el("div", { class: "pron-version-head" }, el("strong", {}, `r${version.revision}`), el("span", { class: "panel-note" }, when), action), el("ul", { class: "pron-changes" }, changes));
}

async function restoreShortcuts(version) {
  await sendShortcutChange("POST", "/restore", { revision: music.view.revision, version }, "listError");
  renderMusic();
}
