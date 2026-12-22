"""Read a label photo with Google Cloud Vision and find the ingredient list in it.

Vision reads everything on the package, in an order that can mix columns ("PARMESAN 5 servings per container
CHEESE"). So the list is rebuilt from where each word is: it starts at "Ingredients:" and follows the lines below in
the same column and print size, up to an allergen or company statement. A list that can't be read whole is an error,
never a shorter list, since a missing ingredient could turn Avoid into OK.
"""

import base64
import itertools
import math
import os
import re
from dataclasses import dataclass, field
from statistics import median
from typing import Any

import httpx

URL = "https://vision.googleapis.com/v1/images:annotate"
MIN_CONFIDENCE = 0.6  # a word Vision is less sure of than this may be misread
MAX_UNSURE = 0.08  # the most of a list's words that can be that unsure

_HEADER = re.compile(r"^[^a-z]*(?:[ln]?gredients?|ingredients?|ingrédients?|ingredientes?)\b\s*[:.]?", re.IGNORECASE)
# What follows a list. "Contains 2% or less of" continues it, and so does "contains one or more of the following".
_END = re.compile(
    r"\b(?:contains?|contiene|contient)\s*:(?!\s*(?:less|\d))"
    r"|\bcontains?\s+(?:bioengineered|(?:wheat|milk|eggs?|soy(?:beans?)?|almonds?|peanuts?|tree\s+nuts|fish|sesame|coconut)\b"
    r"(?!\s+(?:protein|starch|gluten|flour|powder|extract|oil)))"
    r"|\bmay\s+contain\b|\ballerg(?:ens?|y)\b|\bphenylketonurics\b|\bcaffeine\s+content\b|\bnutrition\s+facts\b"
    r"|\b(?:distributed|dist\.?|manufactured|mfd\.?|produced|packed|made|prepared|certified\s+organic)\s+(?:by|for|in|on|under)\b"
    r"|\b(?:canned|bottled)\s+under\b|\bproduct\s+of\b|\bnet\s+(?:wt|weight|\d)|\bindividuals\s+with\b|\bkeep\s+(?:refrigerated|frozen)\b|\brefrigerate\s+after\b"
    r"|\belaborado\s+(?:en|por|para)\b|\bproducto\s+de\b|\bbest\s+(?:by|before)\b|\bwww\.|©"
    r"|(?<=\.)\s(?:[^\s,]+\s){1,6}?(?:company|llc|inc|corp)\b",  # "SALT. ACME FOODS LLC"
    re.IGNORECASE,
)


class Unreadable(ValueError):
    """The photo has no ingredient list, or not a whole one that can be read. `str()` is why, for the log."""


class Unavailable(Exception):
    """Cloud Vision can't be used now: no key, a refused one, or the quota is used up."""


@dataclass(eq=False)
class Word:
    text: str
    left: tuple[float, float]  # middle of its left edge
    right: tuple[float, float]
    height: float
    confidence: float
    paragraph: int
    source: Word | None = field(default=None, repr=False)  # the word as it is in the photo, before turning
    next: Word | None = field(default=None, repr=False)
    prev: Word | None = field(default=None, repr=False)


async def read(http: httpx.AsyncClient, image: bytes) -> dict[str, Any]:
    """Vision's full text annotation for a photo."""
    key = os.environ.get("GOOGLE_VISION_API_KEY")
    if not key:
        raise Unavailable("GOOGLE_VISION_API_KEY isn't set")
    r = await http.post(
        URL,
        headers={"X-Goog-Api-Key": key},
        json={
            "requests": [
                {
                    "image": {"content": base64.b64encode(image).decode()},
                    "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                }
            ]
        },
    )
    if r.is_error:
        raise Unavailable(f"Cloud Vision said {r.status_code}: {r.text[:300]}")
    response = r.json()["responses"][0]
    if "error" in response:
        raise Unavailable(f"Cloud Vision: {response['error'].get('message')}")
    return response.get("fullTextAnnotation") or {}


def _mid(a: dict[str, float], b: dict[str, float]) -> tuple[float, float]:
    return (a.get("x", 0) + b.get("x", 0)) / 2, (a.get("y", 0) + b.get("y", 0)) / 2


def words(annotation: dict[str, Any]) -> list[Word]:
    """The photo's words with the punctuation Vision splits off them put back: "WATER" + "," -> "WATER,"."""
    out: list[Word] = []
    n = 0
    for page in annotation.get("pages", []):
        for block in page.get("blocks", []):
            for paragraph in block.get("paragraphs", []):
                n += 1
                joined = False
                for w in paragraph.get("words", []):
                    text = "".join(s.get("text", "") for s in w["symbols"])
                    v = w["boundingBox"]["vertices"]
                    left, right = _mid(v[0], v[3]), _mid(v[1], v[2])
                    height = math.dist(*(((p.get("x", 0), p.get("y", 0))) for p in (v[0], v[3])))
                    alnum = any(c.isalnum() for c in text)
                    if joined and out:
                        last = out[-1]
                        last.text += text
                        last.right = right
                        if alnum:
                            last.height = max(last.height, height)
                            last.confidence = min(last.confidence, w.get("confidence", 1))
                    else:
                        out.append(Word(text, left, right, height, w.get("confidence", 1) if alnum else 1, n))
                    joined = "detectedBreak" not in (w["symbols"][-1].get("property") or {})
    return [w for w in out if w.height > 0]


def _turn(p: tuple[float, float], angle: float) -> tuple[float, float]:
    cos, sin = math.cos(-angle), math.sin(-angle)
    return p[0] * cos - p[1] * sin, p[0] * sin + p[1] * cos


def _turned(found: list[Word], angle: float) -> list[Word]:
    """The same words with the page turned so text at `angle` reads left to right; text at other angles is left out.
    Text on a can or bottle slants more toward its sides."""
    out = []
    for w in found:
        left, right = _turn(w.left, angle), _turn(w.right, angle)
        if right[0] > left[0] and (len(w.text) < 3 or abs(right[1] - left[1]) < right[0] - left[0]):
            out.append(Word(w.text, left, right, w.height, w.confidence, w.paragraph, w))
    return out


def _alike(a: Word, b: Word) -> bool:
    """Whether two words are the same print size. Vision's heights can be off by half, so letter widths count too."""
    heights = a.height / b.height
    widths = (math.dist(a.left, a.right) / len(a.text)) / (math.dist(b.left, b.right) / len(b.text) or 1)
    return 0.6 < heights < 1.67 or (0.45 < heights < 2.2 and 0.7 < widths < 1.4)


def _link(found: list[Word]) -> None:
    """Join each word to the next on its line. Lines on a can curve, so it's judged between neighbors."""
    pairs = []
    for a in found:
        for b in found:
            if a is b or not _alike(a, b):
                continue
            h = min(a.height, b.height)
            dx, dy = b.left[0] - a.right[0], abs(b.left[1] - a.right[1])
            # Justified lines can have wide gaps, but across one a word has to be in the same paragraph.
            if -0.6 * h < dx < (8 if a.paragraph == b.paragraph else 1.8) * h and dy < 0.5 * h:
                pairs.append((abs(dx) + 2 * dy, a, b))
    for _, a, b in sorted(pairs, key=lambda p: p[0]):
        if a.next is None and b.prev is None:
            a.next, b.prev = b, a


def _line(w: Word) -> list[Word]:
    out = [w]
    while (n := out[-1].next) is not None and n not in out:
        out.append(n)
    return out


def _below(line: list[Word], found: list[Word], used: set[int], left: float) -> list[Word] | None:
    """The next line of the column: the closest one under `line` in the same print size that shares its width."""
    h = median(w.height for w in line)
    start, end = line[0].left[0], line[-1].right[0]
    ours = {w.paragraph for w in line}

    def inside(w: Word) -> bool:
        """In this column: from its left edge on, or in its paragraph, since centered lines start anywhere."""
        return w.left[0] >= left - 2.5 * h or w.paragraph in ours

    best: tuple[float, list[Word]] | None = None
    for w in found:
        if id(w) in used or not (_alike(w, line[0]) or _alike(w, line[-1])) or not inside(w) or w.left[0] > end:
            continue
        # The start of its line, or of the part of it that's in this column.
        if w.prev is not None and (inside(w.prev) or w.prev.paragraph == w.paragraph):
            continue
        near = min(line, key=lambda o: abs((o.left[0] + o.right[0]) - (w.left[0] + w.right[0])))
        drop = (w.left[1] + w.right[1] - near.left[1] - near.right[1]) / 2
        row = _line(w)
        if not 0.5 * h < drop < 2.3 * h or row[-1].right[0] < start:
            continue
        # Prefer the closest line, then the one starting nearest the column's edge.
        score = drop + (0.1 * abs(w.left[0] - left) if left > -math.inf else 0)
        if best is None or score < best[0]:
            best = score, row
    return best[1] if best else None


def _follow(header: Word, found: list[Word], bottom: float) -> tuple[list[Word], bool, list[Word]]:
    """The words from `header` to the end of its list, whether that end is on the label, and what follows it on the
    same line. The end is a statement that follows lists, a period, or blank space below that the photo (which
    ends at `bottom`) shows."""
    line, used, out = _line(header), set(), []
    # A heading alone on its line can be centered over the list, so the list's first line says where its edge is.
    left = header.left[0] if len(line) > 1 else -math.inf
    while True:
        used.update(id(w) for w in line)
        out += line
        text = " ".join(w.text for w in out)
        if m := _END.search(text, _start(text)):
            kept, length = [], 0
            for w in out:
                if length >= m.start():
                    break
                kept.append(w)
                length += len(w.text) + 1
            return kept, True, out[len(kept) :]
        below = _below(line, found, used, left)
        if below is None:
            break
        line = below
        if left == -math.inf or abs(line[0].left[0] - left) < 2.5 * line[0].height:
            left = line[0].left[0] if left == -math.inf else min(left, line[0].left[0])
    text = " ".join(w.text for w in out)
    if re.search(r"\.[*†‡)]*$|[*†‡\"]\s*organic\.?$", text, re.IGNORECASE):
        return out, True, []
    last, h = line[-1], median(w.height for w in line)
    low, start, end = max(w.left[1] for w in line), min(w.left[0] for w in out), max(w.right[0] for w in out)
    blank = low + 2.5 * h < bottom and not any(
        0.5 * h < w.left[1] - low < 4 * h and start < w.right[0] and w.left[0] < end for w in found if w not in out
    )
    return out, blank and text.count("(") <= text.count(")") and not last.text.endswith((",", ":", "(")), []


def _skipped(listed: list[Word], after: list[Word], found: list[Word]) -> list[Word]:
    """Words inside the list that weren't followed, so the list has a hole: they have listed words on both sides, or
    right above and below, or are next to one in its paragraph. `after` is what follows the list on its last line."""
    mine = {id(w.source) for w in listed + after}
    out = []
    for w in found:
        if id(w.source) in mine or not any(c.isalpha() for c in w.text):
            continue
        x, y, h = (w.left[0] + w.right[0]) / 2, (w.left[1] + w.right[1]) / 2, w.height
        near = [o for o in listed if _alike(o, w)]
        row = [o for o in near if min(abs(o.right[1] - w.left[1]), abs(o.left[1] - w.right[1])) < 0.5 * h]
        column = [(o.left[1] + o.right[1]) / 2 - y for o in near if o.left[0] < x < o.right[0]]
        before, behind = [o for o in row if o.right[0] <= x], [o for o in row if o.left[0] >= x]
        beside = any(
            o.paragraph == w.paragraph and min(abs(o.left[0] - w.right[0]), abs(w.left[0] - o.right[0])) < 3 * h
            for o in row
        )
        if (
            not after
            and beside
            or before
            and behind
            or (any(-2.3 * h < d < 0 for d in column) and any(0 < d < 2.3 * h for d in column))
        ):
            out.append(w)
    return out


def _start(text: str) -> int:
    m = _HEADER.match(text)
    return m.end() if m else 0


def _balanced(text: str) -> bool:
    """Whether every bracket has its pair. One missed ")" would put the rest of the list inside one ingredient."""
    depth = 0
    for c in text:
        depth += (c in "([{") - (c in ")]}")
        if depth < 0:
            return False
    return depth == 0


def _headers(found: list[Word]) -> list[Word]:
    """Where a list may start: "Ingredients:" when it's printed with a colon, else the bare word when it isn't part
    of a claim ("NO artificial ingredients"), else "Carbonated water", since sodas often have no heading."""
    named = [w for w in found if _HEADER.match(w.text)]
    if colon := [w for w in named if ":" in w.text]:
        return colon
    if bare := [w for w in named if w.text[:1].isupper()]:
        return bare
    return [
        a for a, b in itertools.pairwise(found) if a.text.lower() == "carbonated" and b.text.lower().startswith("water")
    ]


def ingredient_list(annotation: dict[str, Any]) -> str:
    """The label's ingredient list, or Unreadable when there isn't a whole one."""
    found = words(annotation)
    size = annotation.get("pages", [{}])[0]
    width, height = size.get("width", 0), size.get("height", 0)
    problem = "no list"
    best = ""
    for h in _headers(found):
        # The middle of its paragraph's slants: on a bottle the heading's own is the steepest.
        near = [w for w in found if w.paragraph == h.paragraph and len(w.text) > 2]
        slants = [math.atan2(w.right[1] - w.left[1], w.right[0] - w.left[0]) for w in near]
        own = math.atan2(h.right[1] - h.left[1], h.right[0] - h.left[0])
        angle = own + median(math.remainder(a - own, math.tau) for a in slants)
        page = _turned(found, angle)
        _link(page)
        mine = next((w for w in page if w.source is h), None)
        if mine is None:
            continue
        # The photo's edge below the list, in the turned page.
        bottom = max(_turn((x, y), angle)[1] for x in (0, width) for y in (0, height))
        listed, ended, after = _follow(mine, page, bottom)
        text = " ".join(w.text for w in listed)
        text = text[_start(text) :].strip()
        if len(re.findall(r"[^\W\d_]{3,}", text)) < 2:
            continue
        unsure = [w for w in listed if w.confidence < MIN_CONFIDENCE]
        if not ended:
            problem = "no end"
        elif skipped := _skipped(listed, after, page):
            problem = f"skipped {[w.text for w in skipped]}"
        elif len(unsure) > MAX_UNSURE * len(listed):
            problem = f"unsure of {[w.text for w in unsure]}"
        elif len(cut := [w for w in listed if w.source and _at_edge(w.source, width, height)]) > 1:
            problem = f"cut off at {[w.text for w in cut]}"
        elif not _balanced(text):
            problem = "unbalanced brackets"
        elif len(text) > len(best):
            best = text
    if not best:
        raise Unreadable(problem)
    return best


def _at_edge(w: Word, width: float, height: float) -> bool:
    """Whether a word touches the photo's edge, so what's past it may be missing."""
    room = max(1, 0.03 * w.height)
    return any(x < room or x > width - room or y < room or y > height - room for x, y in (w.left, w.right))
