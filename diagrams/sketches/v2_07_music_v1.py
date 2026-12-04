"""Sketch: v2 music. Four lanes: a "play X" search, a shortcut, ducking on the puck's state, and the Music tab writing what the other lanes read."""

from canvas import Canvas

CONTENT = 22
COLUMNS = (14, 53, 92, 131)
W = 146
SEARCH_LANE = 'SAY "PLAY THE SONG PRE-ROMANCE BY EILL"'
SHORTCUT_LANE = 'SAY "PLAY MY EILL SONG", A SHORTCUT'
DUCKING_LANE = "WHILE JARVIS LISTENS OR SPEAKS"
TAB_LANE = "THE MUSIC TAB, ON THE STUDIO'S DASHBOARD"

lanes = [
    (
        SEARCH_LANE,
        [["speech to text", "Qwen3-ASR + names"], ["Home Assistant", "play {search_query}"], ["Music Assistant", "searches Spotify"], ["Sonos Era 100 SL", "plays the first hit"]],
        ["text", "search", "stream"],
    ),
    (
        SHORTCUT_LANE,
        [["speech to text", "Qwen3-ASR + names"], ["sentence trigger", "checked first"], ["Music Assistant", "plays the saved URI"], ["Sonos Era 100 SL", "exactly that item"]],
        ["text", "URI", "stream"],
    ),
    (
        DUCKING_LANE,
        [["Voice PE puck", "leaves idle"], ["ducking automation", "saves the volume"], ["Sonos Era 100 SL", "down to 10%"], ["puck idle again", "volume put back"]],
        ["state", "volume", "until"],
    ),
    (
        TAB_LANE,
        [["Music tab", "search, phrases, names"], ["live copies", "10 versions kept"], ["Home Assistant", "one automation"], ["", ""]],
        ["save", "rewrite", None],
    ),
]
STORED = {(TAB_LANE, 1)}
EMPTY = {(TAB_LANE, 3)}


def draw_lane(canvas: Canvas, top: int, title: str, boxes: list[list[str]], labels: list[str | None]) -> list[tuple[int, int, int]]:
    canvas.put(top, 1, title)
    spans = []
    for index, (column, lines) in enumerate(zip(COLUMNS, boxes)):
        if (title, index) in EMPTY:
            continue
        spans.append(canvas.box(top + 2, column, [line.center(CONTENT) for line in lines], stored=(title, index) in STORED))
    for (_, right, _), (left, _, _), label in zip(spans, spans[1:], labels):
        if label is None:
            continue
        canvas.hline(top + 4, right + 1, left - 1)
        canvas.put(top + 3, right + 2, label)
    return spans


def draw_names_to_speech_server(canvas: Canvas, spans: list[tuple[int, int, int]]) -> int:
    _, _, store_bottom = spans[1]
    box_top = store_bottom + 2
    _, _, server_bottom = canvas.box(box_top, COLUMNS[2], [line.center(CONTENT) for line in ["speech server", "reloads the names"]])
    canvas.vline(COLUMNS[1], store_bottom + 1, box_top + 2, head="")
    canvas.corner(box_top + 2, COLUMNS[1], "└")
    server_left = COLUMNS[2] - (CONTENT + 4) // 2
    canvas.hline(box_top + 2, COLUMNS[1] + 1, server_left - 1)
    canvas.put(box_top + 1, COLUMNS[1] + 2, "names file")
    return server_bottom


canvas = Canvas(W, 40)
top = 0
for title, boxes, labels in lanes:
    spans = draw_lane(canvas, top, title, boxes, labels)
    last_row = draw_names_to_speech_server(canvas, spans) if title == TAB_LANE else spans[0][2]
    top = last_row + 2

print("\n".join(line.ljust(W) for line in canvas.render().rstrip("\n").splitlines()))
