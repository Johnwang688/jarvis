"""Draw the Windows voice pop-up from display state alone."""

from dataclasses import dataclass, replace
from functools import lru_cache
from math import cos, degrees, isfinite, tau
import os
from pathlib import Path
from unicodedata import category

from PIL import Image, ImageDraw, ImageFilter, ImageFont

if __package__:
    from .v3voice_problems import MICROPHONE, PROBLEMS, UNKNOWN
else:
    from v3voice_problems import MICROPHONE, PROBLEMS, UNKNOWN


CYAN = (111, 195, 223)
CYAN_HI = (154, 214, 234)
AMBER = (251, 191, 36)
RED = (248, 113, 113)
TEXT = (234, 242, 246)
TEXT_SECONDARY = (196, 208, 216)
MUTED = (159, 176, 186)
APPROVALS = ("asking", "needs_click")

RESTING_TEXT = 'Say “Jarvis” · or hold Right Ctrl'
MIC_OFF_TEXT = 'Mic off · hold Right Ctrl to talk'

SPEAKING_HINT = 'Say “stop” or press the key to interrupt'
ASKING_HINT = 'Say “yes” or “no”, or click a button.'
WAITING_HINT = 'Click a button, or wait for the prompt.'
CLICK_HINT = 'Voice can’t approve this one. Click here or use your phone.'
PLAYBACK_FAILED_HINT = 'Couldn’t play the question. Click here or use your phone.'
SOUND_OFF_HINT = 'Sound is off. Voice can’t answer. Click here or use your phone.'
MUTE_ACTIONS = ("mic", "speaker")
FINISHED_HINT = 'Ask “what happened?” for more'
LABELS = {
    "listening": "Listening", "working": "Working", "speaking": "Jarvis",
    "asking": "Approve?", "needs_click": "Needs a click", "finished": "Finished",
    "problem": MICROPHONE[0],
}
HINTS = {
    "speaking": SPEAKING_HINT, "asking": ASKING_HINT, "needs_click": CLICK_HINT,
    "finished": FINISHED_HINT, "problem": MICROPHONE[2],
}


@dataclass(frozen=True)
class PopupState:
    kind: str = "hidden"
    label: str = ""
    line: str = ""
    sub: str = ""
    level: float = 0.0
    expires: float = 0.0
    buttons: bool = False
    t: float = 0.0
    id: str = ""
    digest: str = ""
    click_live: bool | None = None
    mic_muted: bool = False
    speaker_muted: bool = False
    jobs: tuple[tuple[str, str, str], ...] = ()  # id, title, state
    asks: tuple[tuple[str, str], ...] = ()  # id, summary: at most one held approval


# The words and dot colour for a job's state, and whether it can still be stopped.
_JOB = {
    "running": ("Working", CYAN, True), "starting": ("Working", CYAN, True),
    "needs-you": ("Needs you", AMBER, True), "waiting": ("Waiting", MUTED, True),
    "finished": ("Done", MUTED, False), "failed": ("Failed", RED, False),
    "stopped": ("Stopped", MUTED, False), "unknown": ("Not sure", MUTED, True),
}
_ROW = 26
_ASK = 76


def name_talk_key(name):
    """Once, before anything is drawn, when the talk key isn't Right Ctrl."""
    global RESTING_TEXT, MIC_OFF_TEXT
    RESTING_TEXT = f'Say “Jarvis” · or hold {name}'
    MIC_OFF_TEXT = f'Mic off · hold {name} to talk'


def _clean(value):
    if type(value) is not str:
        return ""
    # Bidi overrides and other format controls must never reach text shaping.
    # Bound the amount of text that a malformed link event can give the renderer.
    value, cut = value[:600], len(value) > 600
    text = "".join(" " if char.isspace() else char for char in value
                   if category(char) not in ("Cc", "Cf", "Cs") or char.isspace())
    text = " ".join(text.split())
    return text + "…" if cut else text


def _fraction(value):
    if type(value) in (float, int) and 0 < value < float("inf"):
        return min(1.0, value)
    return 0.0


def valid_duration(seconds):
    return type(seconds) in (int, float) and 0 < seconds <= 600


def buttons_enabled(state):
    live = _fraction(state.expires) > 0 if state.click_live is None else state.click_live
    return state.kind in APPROVALS and state.buttons is True and live


_EVENT_TEXT = {
    "state": ("state", "reason"), "partial": ("text",), "heard": ("text",),
    "say": ("text",), "asking": ("sentence", "tool", "id", "digest"),
    "error": ("reason",), "notice": ("title", "text"),
}


def state_from_event(previous, event, *, device_error=False):
    """Translate decoded EVENT frames. The link driver owns display lifetimes.

    An approval's seconds start the display at a full bar. The window can take
    the same duration from the driver when the state is published.
    """
    def show(kind, line="", *, label=None, sub=None, buttons=False, card_id="", digest=""):
        return PopupState(kind=kind, label=LABELS.get(kind, "") if label is None else label,
                          line=line, sub=HINTS.get(kind, "") if sub is None else sub, level=previous.level,
                          expires=float(buttons), buttons=buttons, t=previous.t,
                          id=card_id, digest=digest, mic_muted=previous.mic_muted,
                          speaker_muted=previous.speaker_muted)

    def problem():
        reason = _clean(event.get("reason"))
        if device_error and (not reason or " " in reason):
            label, line, hint = MICROPHONE
            line = reason or line
        else:
            label, line, hint = PROBLEMS.get(reason, UNKNOWN)
        return show("problem", line, label=label, sub=hint)

    if type(event) is not dict:
        return previous
    kind = event.get("kind")
    if type(kind) is not str:
        return previous
    fields = _EVENT_TEXT.get(kind)
    if fields is None or any(key in event and type(event[key]) is not str for key in fields):
        return previous
    if kind == "state":
        kind = event.get("state")
        if kind == previous.kind or (kind == "asking" and previous.kind == "needs_click"):
            return previous
        if kind == "unavailable":
            return problem()
        if kind == "resting":
            return show("resting", RESTING_TEXT)
        if kind in ("hidden", "listening", "working", "speaking", *APPROVALS):
            return show(kind)
    elif kind in ("partial", "heard", "say"):
        if "text" not in event or (previous.kind in APPROVALS and kind in ("partial", "say")):
            return previous  # The approval remains visible while its sentence plays.
        message = _clean(event.get("text"))
        if kind == "partial":
            return show("listening", message)
        if kind == "heard":
            return show("working", message)
        return show("speaking", message)
    elif kind == "asking":
        remaining = event.get("expires_in", 0)
        click_remaining = event.get("click_expires_in", remaining)
        voice_allowed = event.get("voice_allowed")
        waiting = event.get("voice_waiting", False)
        playback_failed = event.get("voice_playback_failed", False)
        if (type(remaining) not in (int, float)
                or type(click_remaining) not in (int, float) or type(waiting) is not bool
                or type(playback_failed) is not bool
                or ("voice_allowed" in event and type(voice_allowed) is not bool)):
            return previous
        sound_off = event.get("sound_off") is True or previous.speaker_muted
        click_only = (sound_off or voice_allowed is False
                      or (voice_allowed is not True and previous.kind == "needs_click"))
        kind = "needs_click" if click_only else "asking"
        sentence = _clean(event.get("sentence")) or _clean(event.get("tool"))
        state = show(kind, sentence, buttons=valid_duration(click_remaining),
                     card_id=event.get("id", ""), digest=event.get("digest", ""))
        if "click_expires_in" in event:
            state = replace(state, click_live=state.buttons, expires=float(valid_duration(remaining)))
        if sound_off:
            state = replace(state, sub=SOUND_OFF_HINT, expires=0, click_live=state.buttons)
        elif waiting and not click_only:
            state = replace(state, sub=WAITING_HINT)
        elif click_only and playback_failed:
            state = replace(state, sub=PLAYBACK_FAILED_HINT)
        return state
    elif kind == "error":
        return problem()
    elif kind == "notice" and "text" in event:
        title = _clean(event.get("title"))
        if title in ("Finished", "Failed", "Stopped", "Waiting on you"):
            label = title
        else:
            label = f"Finished · {title}" if title else LABELS["finished"]
        return show("finished", _clean(event.get("text")), label=label)
    return previous


@lru_cache(maxsize=64)
def _font(paths, pixels, bold):
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    names = ("seguisb.ttf", "SegoeUIVariable.ttf", "segoeui.ttf") if bold else (
        "SegoeUIVariable.ttf", "segoeui.ttf")
    fallback = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    for path in (*paths, *(fonts / name for name in names), fallback):
        try:
            return ImageFont.truetype(path, pixels)
        except (OSError, ValueError):
            continue
    try:
        return ImageFont.load_default(size=pixels)
    except TypeError:  # Older Pillow provides a fixed-size bitmap font.
        return ImageFont.load_default()


def _glyph(font, char):
    mask = font.getmask(char, mode="L")
    return mask.size, bytes(mask)


@lru_cache(maxsize=64)
def _missing_glyph(font):
    # A Unicode noncharacter exposes the font's missing-glyph bitmap.
    try:
        return _glyph(font, "\U0010ffff")
    except UnicodeEncodeError:
        return None


@lru_cache(maxsize=4096)
def _has_glyph(font, char):
    try:
        return _glyph(font, char) != _missing_glyph(font)
    except UnicodeEncodeError:
        return False


def _display_text(text, font):
    chars = []
    marks = 0
    for char in _clean(text):
        if category(char).startswith("M"):
            marks += 1
            if marks > 2:
                continue
        else:
            marks = 0
        chars.append(char if char == " " or _has_glyph(font, char) else " ")
    return "".join(chars)


def _wrap(text, font, width, limit):
    """Fit measured glyphs, splitting an oversized word when needed."""
    lines = []
    text = _display_text(text, font)
    measure = font.getlength
    while text and len(lines) < limit:
        if measure(text) <= width:
            lines.append(text)
            break
        last = len(lines) == limit - 1
        suffix = ("…" if _has_glyph(font, "…") else "...") if last else ""
        if measure(suffix) > width:
            break
        left, right = 0, len(text)
        while left < right:
            mid = (left + right + 1) // 2
            if measure(text[:mid].rstrip() + suffix) <= width:
                left = mid
            else:
                right = mid - 1
        split = text.rfind(" ", 0, left + 1) if left < len(text) else left
        # On the final line use all available space before the ellipsis.
        end = left if last or split <= 0 else split
        lines.append(text[:end].rstrip() + suffix)
        text = text[max(1, end):].lstrip()
    return tuple(lines)


@dataclass(frozen=True)
class _Layout:
    pixels: tuple[int, int]
    panel: tuple[float, float]
    orb: tuple[float, float, float] = (0, 0, 0)
    body: tuple[float, float] = (0, 0)
    label: tuple[str, ...] = ()
    lines: tuple[str, ...] = ()
    sub: tuple[str, ...] = ()
    hint: tuple[str, ...] = ()
    hint_top: float = 0
    # The two rectangles are snapped in output pixels for drawing and hit testing.
    buttons: tuple[tuple[str, tuple[int, int, int, int]], ...] = ()
    mute_buttons: tuple[tuple[str, tuple[int, int, int, int]], ...] = ()
    body_width: float = 0
    hint_width: float = 0
    trailing_right: float = 0
    # Panel rows under the state line, and what a click on each part of them asks for.
    rows_top: float = 0
    jobs: tuple[tuple[float, str, tuple[int, int, int], bool, tuple[str, ...]], ...] = ()
    asks: tuple[tuple[float, tuple[str, ...]], ...] = ()
    panel_hits: tuple[tuple[tuple[str, str], tuple[int, int, int, int]], ...] = ()


def _layout(state, scale, width, paths):
    if scale <= 0 or width <= 0 or not isfinite(scale) or not isfinite(width):
        raise ValueError("scale and width must be positive and finite")
    if state.kind == "hidden":
        return _Layout((1, 1), (0, 0))

    def measured(text, points, available, limit=1, *, bold=False):
        font = _font(paths, max(1, round(points * scale * 2)), bold)
        return _wrap(text, font, max(0, available - 2) * scale * 2, limit)

    def output(w, h):
        return max(1, round(w * scale)), max(1, round(h * scale))

    def mute_buttons(w, center, inset):
        if w < 150:
            return ()
        return tuple((action, tuple(round(coord * scale) for coord in
                                   (right - 34, center - 14, right, center + 14)))
                     for action, right in zip(MUTE_ACTIONS, (w - inset - 40, w - inset)))

    # Approval cards stand alone. Too narrow a panel shows no rows rather than unreadable ones.
    rows = bool(state.jobs or state.asks) and state.kind not in APPROVALS and min(width, 470) >= 300

    def with_rows(layout):
        if not rows:
            return layout
        w, top = layout.panel
        y = top + 4
        jobs, asks, hits = [], [], []

        def hit(do, ident, *box):
            hits.append(((do, ident), tuple(round(coord * scale) for coord in box)))

        for ident, summary in state.asks:
            asks.append((y, measured(summary, 12.5, w - 48, 2)))
            hit("open", ident, w - 180, y + 40, w - 108, y + 70)
            hit("withdraw", ident, w - 100, y + 40, w - 14, y + 70)
            y += _ASK
        for ident, title, job in state.jobs:
            word, color, stoppable = _JOB.get(job, _JOB["unknown"])
            jobs.append((y, word, color, stoppable, measured(title, 12.5, w - 162)))
            hit("open", ident, 10, y, w - 42, y + _ROW)
            if stoppable:
                hit("stop", ident, w - 38, y, w - 12, y + _ROW)
            y += _ROW
        h = y + 8
        return replace(layout, pixels=output(w, h), panel=(w, h), rows_top=top, jobs=tuple(jobs),
                       asks=tuple(asks), panel_hits=tuple(hits))

    if state.kind == "resting":
        w, h = min(width, 470 if rows else 328), 38
        controls = mute_buttons(w, h / 2, 8)
        available = w - (130 if controls else 54)
        line = MIC_OFF_TEXT if state.mic_muted else _clean(state.line) or RESTING_TEXT
        lines = measured(line, 12.5, available)
        return with_rows(_Layout(output(w, h), (w, h), (10, 8, 22), (41, 11), lines=lines,
                                 mute_buttons=controls, body_width=available))

    w = min(width, 470)
    approval = state.kind in APPROVALS
    has_mute = not approval and w >= 150
    edge = w - (99 if has_mute else 15)
    trailing = {"listening": 51, "speaking": 39, "working": 28, "finished": 22}.get(state.kind, 0)
    available = edge - 71 - (trailing + 12 if trailing else 0)
    label = measured((_clean(state.label) or LABELS.get(state.kind, "")).upper(), 11, available, bold=True)
    lines = measured(state.line, 14, available, 2)
    sub = () if approval else measured(state.sub, 12, available, 2 if state.kind == "problem" else 1)
    body_h = 13 + (2 + 19 * len(lines) if lines else 0) + (3 + 15 * len(sub) if sub else 0)
    row_h = max(46, body_h)
    center = 12 + row_h / 2
    orb = (13, center - 23, 46)
    body = (71, center - body_h / 2)
    if not approval:
        h = 24 + row_h
        return with_rows(_Layout(output(w, h), (w, h), orb, body, label, lines, sub,
                                 mute_buttons=mute_buttons(w, center, 15), body_width=available,
                                 trailing_right=edge))

    row_top = 12 + row_h + 10
    buttons = ()
    hint_width = w - 28
    if state.buttons is True and w >= 184:
        rectangles = (("deny", (w - 169, row_top, w - 107, row_top + 33)),
                      ("approve", (w - 99, row_top, w - 15, row_top + 33)))
        buttons = tuple((name, tuple(round(coord * scale) for coord in box))
                        for name, box in rectangles)
        hint_width -= 164
    hint = measured(_clean(state.sub) or HINTS[state.kind], 12, hint_width, 2)
    second_h = max(33 if buttons else 15, 15 * len(hint))
    h = row_top + second_h + 10 + 3 + 1
    return _Layout(output(w, h), (w, h), orb, body, label, lines, hint=hint,
                   hint_top=row_top + (second_h - 15 * len(hint)) / 2, buttons=buttons,
                   body_width=available, hint_width=hint_width)


def size(state, *, scale=1.0, width=470, font_paths=()):
    return _layout(state, scale, width, tuple(font_paths)).pixels


def hit_test(state, x, y, *, scale=1.0, width=470, font_paths=()):
    if state.kind in APPROVALS and not buttons_enabled(state):
        return None
    layout = _layout(state, scale, width, tuple(font_paths))
    for action, (left, top, right, bottom) in layout.buttons + layout.mute_buttons + layout.panel_hits:
        if left <= x < right and top <= y < bottom:
            return action
    return None


# The dashboard's DEFAULT_RINGS with the 120-tick ring omitted. Angles are radians.
_RINGS = (
    (.99, .75, 0, .35, ((0, tau),)),
    (.845, 5, -.08, .32, ((0, .5), (.6, .75), (.85, 1.9), (2.2, 2.35),
                         (2.45, 3.6), (3.9, 4.6), (4.7, 4.8), (4.95, 5.9))),
    (.77, 1, .2, .6, ((.3, 2.6), (3.4, 5.5))),
    (.7, 2.5, -.14, .42, tuple((i * tau / 60, (i + .5) * tau / 60) for i in range(60))),
    (.6, 1, .3, .45, ((0, 2.4), (2.9, 5.6))),
)
_PALETTES = {
    "listening": (CYAN_HI, 1.35, 1.6), "working": (CYAN, 1.15, 3.4),
    "speaking": (CYAN_HI, 1.5, 1.2), "asking": (AMBER, 1.5, .35),
    "needs_click": (AMBER, 1.5, .35), "problem": (RED, 1.3, .6),
}


def _orb(image, orb, kind, t, factor):
    x, y, diameter = orb
    side = max(1, round(diameter * factor))
    center, radius = side / 2, side * .46
    k = max(.3, diameter / 130)
    hue, boost, spin = _PALETTES.get(kind, (CYAN, .85, .8))
    sprite = Image.new("RGBA", (side, side))
    draw = ImageDraw.Draw(sprite)

    def arc(draw, r, start, end, weight, ink):
        stroke = max(1, round(weight * factor))
        outer = radius * r + (stroke - 1) / 2
        box = (center - outer, center - outer, center + outer, center + outer)
        if end - start >= tau:
            draw.ellipse(box, outline=ink, width=stroke)
        else:
            angle = degrees(start % tau)
            draw.arc(box, angle, angle + degrees(end - start), fill=ink, width=stroke)

    for r, w, speed, alpha, arcs in _RINGS:
        rot = t * speed * spin
        ink = (*hue, round(255 * min(1, alpha * boost * 1.25)))
        for start, end in arcs:
            arc(draw, r, start + rot, end + rot, max(.6, w * k), ink)

    core = Image.new("L", sprite.size)
    draw = ImageDraw.Draw(core)
    arc(draw, .17, 0, tau, max(.9, 2 * k), 230)
    for i in range(3):
        start = t * .24 * spin + i * tau / 3
        arc(draw, .25, start, start + 1.2, max(.7, 1.5 * k), 230)
    glow = Image.new("RGBA", sprite.size, hue)
    glow.putalpha(core.filter(ImageFilter.GaussianBlur(max(3, 15 * k) * factor / 2)))
    emblem = Image.new("RGBA", sprite.size, (232, 238, 240))
    emblem.putalpha(core)
    sprite.alpha_composite(glow)
    sprite.alpha_composite(emblem)
    image.alpha_composite(sprite, (round(x * factor), round(y * factor)))


@lru_cache(maxsize=24)
def _glass(dimensions, radius, rim, factor):
    w, h = dimensions
    outline = (0, 0, w - 1, h - 1)
    radius = round(radius * factor)
    mask = Image.new("L", dimensions)
    ImageDraw.Draw(mask).rounded_rectangle(outline, radius, fill=255)
    image = Image.new("RGBA", dimensions, (22, 33, 42, 219))
    sheen = Image.new("RGBA", dimensions)
    draw = ImageDraw.Draw(sheen)
    for y in range(h):
        alpha = round(23 * max(0, 1 - y / max(1, .7 * h)) ** 2)
        draw.line((0, y, w, y), fill=(255, 255, 255, alpha))
    draw.rounded_rectangle(outline, radius, outline=rim, width=max(1, round(factor)))
    image.alpha_composite(sheen)
    image.putalpha(Image.composite(image.getchannel("A"), Image.new("L", dimensions), mask))
    return image, mask


def render(state, *, scale=1.0, width=470, font_paths=(), controls=True):
    """Return a straight-alpha RGBA frame, supersampled at twice the output DPI."""
    paths = tuple(font_paths)
    layout = _layout(state, scale, width, paths)
    if state.kind == "hidden":
        return Image.new("RGBA", layout.pixels)
    factor = scale * 2
    w, h = layout.panel
    pixels = tuple(n * 2 for n in layout.pixels)
    kind = state.kind
    t = state.t if isfinite(state.t) else 0
    approval = kind in APPROVALS
    accent = AMBER if approval else RED if kind == "problem" else CYAN_HI
    rim = (*accent, 140 if approval or kind == "problem" else 48)
    glass, mask = _glass(pixels, h / 2 if kind == "resting" and not layout.panel_hits else 18, rim, factor)
    image = glass.copy()
    _orb(image, layout.orb, kind, t, factor)
    overlay = Image.new("RGBA", pixels)
    draw = ImageDraw.Draw(overlay)
    text_layers = []

    def box(*coordinates):
        return tuple(round(coord * factor) for coord in coordinates)

    def text(lines, bounds, points, color, step, *, bold=False, anchor="lt"):
        if not lines:
            return
        left, top, right, bottom = (round(coord * scale) for coord in bounds)
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            return
        # Supersample each block separately so the final resize cannot spread
        # ink outside its rectangle, even with tall marks or glyph overhangs.
        layer = Image.new("RGBA", (width * 2, height * 2))
        ink = ImageDraw.Draw(layer)
        font = _font(paths, max(1, round(points * factor)), bold)
        x = 2 * width if anchor == "rm" else width if anchor == "mm" else 0
        y = height if anchor in ("lm", "mm", "rm") else 0
        for index, line in enumerate(lines):
            ink.text((x, y + round(step * index * factor)), line,
                     font=font, fill=color, anchor=anchor)
        text_layers.append((layer.resize((width, height), Image.Resampling.LANCZOS), (left, top)))

    x, y = layout.body
    right = x + layout.body_width
    if kind == "resting":
        text(layout.lines, (x, y, right, y + 16), 12.5, TEXT_SECONDARY, 15, anchor="lm")
    else:
        line_bottom = y + 15 + 19 * len(layout.lines)
        text(layout.label, (x, y, right, y + 13), 11, accent, 13, bold=True)
        text(layout.lines, (x, y + 15, right, line_bottom), 14, TEXT, 19)
        text(layout.sub, (x, line_bottom + 3, right, line_bottom + 3 + 15 * len(layout.sub)), 12, MUTED, 15)

    center = layout.orb[1] + layout.orb[2] / 2
    if kind in ("listening", "speaking"):
        phases = (0, .9, .3, .7, .1, .5, .8, .2, .6)
        phases = phases if kind == "listening" else phases[:7]
        level = 0 if kind == "speaking" and state.speaker_muted else _fraction(state.level)
        for i, phase in enumerate(phases):
            x = layout.trailing_right - (len(phases) - i) * 6 + 3
            pulse = .5 + .5 * cos(tau * (t + phase) / 1.1)
            half = 2 + level * (2.5 + 10.5 * pulse)
            color = CYAN if kind == "listening" else (*CYAN_HI, 217)
            draw.rounded_rectangle(box(x, center - half, x + 3, center + half),
                                   round(1.5 * factor), fill=color)
    elif kind == "working":
        for i in range(3):
            x = layout.trailing_right - 28 + i * 11
            alpha = round(140 + 115 * cos(tau * (t - i * .15) / 1.2))
            draw.ellipse(box(x, center - 3, x + 6, center + 3), fill=(*CYAN, alpha))
    elif kind == "finished":
        x = layout.trailing_right - 22
        draw.ellipse(box(x, center - 11, x + 22, center + 11), fill=(*CYAN, 41),
                     outline=(*CYAN, 128), width=max(1, round(factor)))
        draw.line([box(x + 6, center), box(x + 10, center + 4), box(x + 16, center - 5)],
                  fill=CYAN_HI, width=max(1, round(2 * factor)), joint="curve")
    elif approval:
        hint_bottom = layout.hint_top + 15 * len(layout.hint)
        text(layout.hint, (13, layout.hint_top, 13 + layout.hint_width, hint_bottom), 12, MUTED, 15)
        enabled = buttons_enabled(state)
        button_font = _font(paths, max(1, round(13 * factor)), True)
        for action, (left, top, right, bottom) in layout.buttons:
            approve = action == "approve" and enabled
            draw.rounded_rectangle((left * 2, top * 2, right * 2 - 1, bottom * 2 - 1),
                                   round(9 * factor), fill=AMBER if approve else (255, 255, 255, 15),
                                   outline=AMBER if approve else (255, 255, 255, 41),
                                   width=max(1, round(factor)))
            color = (27, 20, 3) if approve else TEXT if enabled else MUTED
            bounds = tuple(coord / scale for coord in (left, top, right, bottom))
            text((_display_text(action.title(), button_font),), bounds, 13, color, 13,
                 bold=True, anchor="mm")
        filled = round(pixels[0] * _fraction(state.expires))
        if layout.buttons or filled:
            bar_top = pixels[1] - round(4 * factor)
            bar_bottom = pixels[1] - round(factor) - 1
            draw.rectangle((0, bar_top, pixels[0] - 1, bar_bottom), fill=(*AMBER, 41))
            if filled:
                draw.rectangle((0, bar_top, filled - 1, bar_bottom), fill=AMBER)

    if controls:
        for action, (left, top, right, bottom) in layout.mute_buttons:
            muted = state.mic_muted if action == "mic" else state.speaker_muted
            center_x, center_y = (left + right) / (2 * scale), (top + bottom) / (2 * scale)
            ink = TEXT if muted else CYAN_HI
            draw.rounded_rectangle((left * 2, top * 2, right * 2 - 1, bottom * 2 - 1),
                                   round(9 * factor), fill=(255, 255, 255, 22 if muted else 10),
                                   outline=(255, 255, 255, 49 if muted else 29),
                                   width=max(1, round(factor)))
            detail = ImageDraw.Draw(overlay)

            def point(x, y):
                return box(center_x + x, center_y + y)

            stroke = max(1, round(1.4 * factor))
            if action == "mic":
                detail.rounded_rectangle((*point(-3, -7), *point(3, 2)), round(3 * factor), fill=ink)
                detail.arc((*point(-5, -5), *point(5, 5)), 0, 180, fill=ink, width=stroke)
                detail.line((point(0, 5), point(0, 8)), fill=ink, width=stroke)
            else:
                detail.polygon([point(x, y) for x, y in
                                ((-7, -2), (-4, -2), (0, -6), (0, 6), (-4, 2), (-7, 2))], fill=ink)
                if not muted:
                    detail.arc((*point(-4, -6), *point(7, 6)), -65, 65, fill=ink, width=stroke)
            if muted:
                slash = (point(-8, 8), point(8, -8))
                detail.line(slash, fill=(30, 44, 54), width=stroke * 3)
                detail.line(slash, fill=ink, width=stroke)

    if layout.panel_hits:
        line = ImageDraw.Draw(overlay)
        stroke = max(1, round(factor))
        line.line((*box(14, layout.rows_top), *box(w - 14, layout.rows_top)), fill=(255, 255, 255, 30),
                  width=stroke)

        def dot(y, color):
            line.ellipse(box(18, y - 4, 26, y + 4), fill=color)

        def button(label, left, top, right, bottom):
            line.rounded_rectangle(box(left, top, right, bottom), round(9 * factor),
                                   fill=(255, 255, 255, 15), outline=(255, 255, 255, 41), width=stroke)
            text((label,), (left, top, right, bottom), 13, TEXT, 13, bold=True, anchor="mm")

        for top, lines in layout.asks:
            dot(top + 14, AMBER)
            text(lines, (34, top + 6, w - 14, top + 38), 12.5, TEXT, 16)
            button("Open", w - 180, top + 40, w - 108, top + 70)
            button("Withdraw", w - 100, top + 40, w - 14, top + 70)
        for top, word, color, stoppable, lines in layout.jobs:
            middle = top + _ROW / 2
            dot(middle, color)
            text(lines, (34, top, w - 128, top + _ROW), 12.5, TEXT_SECONDARY, 15, anchor="lm")
            text((word,), (w - 124, top, w - 44, top + _ROW), 12, color, 15, anchor="rm")
            if stoppable:
                for start, end in (((-4, -4), (4, 4)), ((-4, 4), (4, -4))):
                    line.line((*box(w - 25 + start[0], middle + start[1]), *box(w - 25 + end[0], middle + end[1])),
                              fill=MUTED, width=max(1, round(1.5 * factor)))

    image.alpha_composite(overlay)
    # Clip all decoration to the same rounded silhouette, including the countdown.
    image.putalpha(Image.composite(image.getchannel("A"), Image.new("L", pixels), mask))
    image = image.resize(layout.pixels, Image.Resampling.LANCZOS)
    for layer, position in text_layers:
        image.alpha_composite(layer, position)
    return image
