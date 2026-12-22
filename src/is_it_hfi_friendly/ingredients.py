"""Split a label's ingredient statement into individual ingredients."""

import re
from dataclasses import dataclass

# Section labels that introduce more ingredients, e.g. "contains 2% or less of:".
_LEAD_IN = re.compile(
    r"^(?:[a-z0-9% ]{1,40}\bof\b(?: the following)?|[a-z ]{1,30}):\s*"
    r"|^ingredients?\s+",
    re.IGNORECASE,
)
_BRACKETS = {"(": ")", "[": "]", "{": "}"}

# "Contains 2% or less of", "less than 2% of each of the following:", "2 percent or less:", "contient moins de 2 % de".
_NUMBER_WORDS = {"half": 0.5, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def _qty(k: str) -> str:
    """A pattern for "2%", "two percent" or "1/10 of 1%", with groups named from `k`."""
    return (
        rf"(?:(?P<{k}_frac>\d+\s*/\s*\d+)\s*of\s*)?(?P<{k}_qty>\d+\s*/\s*\d+|\d+(?:[.,]\d+)?"
        rf"|\b(?:{'|'.join(_NUMBER_WORDS)})\b)\s*(?:%|per\s?cent\b)"
    )


_AT_MOST = re.compile(
    r"(?P<intro>\b(?:(?:and\s+)?(?:each\s+of\s+)?(?:the\s+)?following(?:\s+ingredients?)?(?:\s+each)?\s+(?:is|are)\s+"
    r"(?:present\s+)?(?:at|in)?\s*)?(?:(?:also\s+)?(?:contain(?:s|ing)?|contient|contiene)\s*:?\s*)?(?:each\s+)?)"
    r"(?:(?:\b(?:(?:less|no\s+more|not\s+more|fewer)\s+than|under|up\s+to|at\s+most|moins\s+de|menos\s+de(?:l)?)|[<≤]=?)\s*"
    + _qty("a")
    + r"|(?<![\d.,/])"
    + _qty("b")
    + r"\s*(?:or|ou|o)\s*(?:less|fewer|under|moins|menos)(?:\b|(?=of\b)))"
    # Not an ingredient's own makeup: "milk (2% or less fat)".
    r"(?!\s*(?:of\s+)?(?:milk\s*|butter)?(?:fat|alcohol|acidity)\b)"
    r"(?:\s*(?:by\s+(?:weight|volume)|of\s+(?:the\s+)?(?:total\s+)?(?:product|recipe|weight))\b)?"
    r"(?P<of>(?:\s*\b(?:of|each|one|or|more|any|all|the|these|following|ingredients?"
    r"|de|des|du|chacun|chacune|les|suivants?|cada|uno|los|las|lo|siguientes?|ingr[ée]dients|ingredientes)\b|(?<=less)of\b)*)"
    r"(?P<colon>\s*:)?\s*",
    re.IGNORECASE,
)
# Allergen statements and similar trailers aren't ingredients. "Contains: 2% or less of salt" isn't one.
_TRAILER = re.compile(
    r"(?:^|[.;]\s*)(?:allergens?|contains|may contain|manufactured in|produced in)\b\s*:"
    r"(?!\s*(?:less|no\s+more|not\s+more|under|up\s+to|[<≤]|\d+(?:[.,/]\d+)?\s*(?:%|per\s?cent)|(?:one|two)\s+per\s?cent))"
    r"[^.]*\.?\s*$",
    re.IGNORECASE,
)
# Headings inside a "2% or less" section that say what the next ingredient is for. Any other heading
# ("Filling:") starts another part of the product, which that section's limit doesn't cover.
_ROLE = re.compile(
    r"\b(?:of(?: the following)?|leavening|preservatives?|colou?rs?|colou?rings?|flavou?rs?|flavou?rings?|emulsifiers?"
    r"|stabili[sz]ers?|thickeners?|conditioners?|enzymes?|vitamins?|minerals?|spices?|antioxidants?|acidity regulators?"
    r"|acids?|sweeteners?)$",
    re.IGNORECASE,
)
# A share the label declares for one ingredient: "Wholewheat Flour (80%)", "tomatoes 45%".
_DECLARED = re.compile(r"^(?:.*\s)?\(?(\d+(?:\.\d+)?)\s*%\)?$")


@dataclass(frozen=True)
class Ingredient:
    name: str
    share: float = 1.0  # the most this ingredient can be of the product, from 0 to 1
    why: str = ""  # how `share` is known, e.g. "listed 3rd"; empty when a section's heading says it
    exact: bool = False  # `share` is the ingredient's own, as declared or in a recipe, not a bound
    whole: str = "product"  # what it's a share of: "product", or "dish" for a recipe
    heading: str = ""  # a section of the label that starts here: "Contains 2% or less of", "Filling"


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def looks_like_list(text: str) -> bool:
    t = text.strip().lower()
    return t.startswith("ingredient") or t.count(",") >= 1 or t.count(";") >= 1


def _split_top(text: str) -> list[str]:
    """Split on , ; and sentence periods that aren't inside brackets or a number ("1.5%", "1,5 %")."""
    parts, buf, stack = [], [], []
    for i, ch in enumerate(text):
        if ch in _BRACKETS:
            stack.append(_BRACKETS[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
        elif not stack and (
            ch == ";"
            or (ch == "." and not text[i + 1 : i + 2].isdigit())
            or (ch == "," and not (text[i - 1 : i].isdigit() and re.match(r"\d+\s*%", text[i + 1 :])))
        ):
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _balance(text: str) -> str:
    """Close brackets a label left open (common in OCR'd lists), so one can't swallow the rest of the list."""
    stack: list[str] = []
    for ch in text:
        if ch in _BRACKETS:
            stack.append(_BRACKETS[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
    return text + "".join(reversed(stack))


def _clean(name: str) -> str:
    """The name alone, without a section label or a "2% or less" statement."""
    return _lead_in(_AT_MOST.sub(" ", name))[1]


def _limit(m: re.Match[str]) -> float:
    """The share a "2% or less" statement gives, from 0 to 1."""

    def number(s: str) -> float:
        if s.lower() in _NUMBER_WORDS:
            return _NUMBER_WORDS[s.lower()]
        top, _, bottom = s.replace(",", ".").partition("/")
        return float(top) / (float(bottom) or 1) if bottom else float(top)

    frac = m["a_frac"] or m["b_frac"]
    return min(number(m["a_qty"] or m["b_qty"]) * (number(frac) if frac else 1) / 100, 1.0)


@dataclass(frozen=True)
class _Part:
    """A piece of the list, with what a "2% or less" statement says about it."""

    text: str
    limit: float | None = None  # this ingredient's own: "salt (less than 2%)"
    section: float | None = None  # a section starts here: "contains 2% or less of: salt"
    heading: str = ""  # that section's statement
    ends: bool = False  # the section around it ends here, with the bracket it was in


def _statements(text: str) -> list[_Part]:
    """Split a list into ingredients at commas and at "2% or less" statements, which labels print with or
    without punctuation around them. A statement inside an ingredient's brackets is about what's in the
    brackets ("bread (flour, contains 2% or less of: yeast)"), so it doesn't limit the ingredient."""
    out: list[_Part] = []
    for part in _split_top(text):
        depth, top = 0, []  # top[i]: whether character i is outside brackets
        opens: list[int] = []
        groups: list[tuple[int, int]] = []
        for i, ch in enumerate(part):
            if ch in _BRACKETS:
                if depth == 0:
                    opens.append(i)
                depth += 1
            top.append(depth == 0)
            if ch in _BRACKETS.values() and depth:
                depth -= 1
                if depth == 0:
                    groups.append((opens[-1], i))

        # Brackets that open with a statement: "salt (less than 2%)", or a whole section, "(2% or less of: salt, yeast)".
        group = next(((a, b, m) for a, b in groups if (m := _AT_MOST.match(part[a + 1 : b].lstrip()))), None)
        if group:
            a, b, m = group
            inside = part[a + 1 : b].lstrip()
            if not inside[m.end() :].strip(" .*"):
                before, after = part[:a].strip(), part[b + 1 :].strip()
                out.append(_Part(f"{before} {after}".strip(), limit=_limit(m)))
                continue
            if part[:a].strip():
                out.append(_Part(part[:a]))
            out += _statements(inside)
            out.append(_Part(part[b + 1 :], ends=True))
            continue

        found = [m for m in _AT_MOST.finditer(part) if top[m.start()]]
        if not found:
            out.append(_Part(part))
            continue
        before = part[: found[0].start()]
        for k, m in enumerate(found):
            after = part[m.end() : found[k + 1].start() if k + 1 < len(found) else len(part)]
            limit = _limit(m)
            of = re.search(r"\b(?:of|de|des|du)\b", m["of"], re.IGNORECASE)
            section = bool(m["colon"] or re.search(r"following|suivant|siguiente", m[0], re.IGNORECASE))
            # Under 1% it's usually a preservative's own limit: "less than 1/10 of 1% of sodium benzoate, spices".
            section = section or (limit >= 0.01 and bool(of or m["intro"].strip()))
            if before.strip():
                if not section and not after.strip(" .*"):
                    out.append(_Part(before, limit=limit))  # "salt less than 2%"
                    before = ""
                    continue
                out.append(_Part(before))
                before = ""
            if section:
                out.append(_Part(after, section=limit, heading=re.sub(r"\s+", " ", m[0]).strip(" :")))
            else:
                out.append(_Part(after, limit=limit))  # "less than 2% salt"
    return out


def _lead_in(name: str) -> tuple[str, str]:
    """ "Contains 2% or less of: paprika" -> ("Contains 2% or less of", "paprika"). "Ingredients" isn't a heading."""
    name = re.sub(r"\s+", " ", name).strip(" .*:†‡-")
    name = re.sub(r"^(and/or|and|or)\s+", "", name, flags=re.IGNORECASE)
    heading = ""
    while (m := _LEAD_IN.match(name)) and m.end() < len(name):
        heading = "" if re.fullmatch(r"ingredients?", m.group().strip(" :"), re.IGNORECASE) else m.group().strip(" :")
        name = name[m.end() :]
    return heading, name.strip(" .*:")


def parse(text: str) -> list[Ingredient]:
    """Top-level ingredients. Each keeps its bracketed part, which describes it: "vegetable oil (canola,
    soybean)" and "chocolate chips (sugar, cocoa butter)" stay whole.

    Labels list ingredients by weight, most first, so the nth is at most 1/n of the product. A
    "2% or less" section, or a declared percentage, can bound it more tightly. Inside such a section the
    order is free, so its heading's limit is what counts.
    """
    text = _balance(_TRAILER.sub("", text.strip()).rstrip(" ."))
    found: dict[str, Ingredient] = {}
    at_most: float | None = None
    pending = ""  # a section's statement, until its first ingredient
    for part in _statements(text):
        if part.ends:
            at_most, pending = None, ""
        if part.section is not None:
            at_most, pending = part.section, part.heading
        heading, name = _lead_in(part.text)
        if heading and part.section is None and not _ROLE.search(heading):
            at_most, pending = None, ""
        if not name or name in found:
            continue
        n = len(found) + 1
        share, why = 1 / n, "the first ingredient" if n == 1 else f"listed {_ordinal(n)}"
        if at_most is not None and at_most < share:
            share, why = at_most, ""  # the section's heading already says why
        if part.limit is not None and part.limit < share:
            share, why = part.limit, "as declared"
        base, inner = split(name)
        declared = _DECLARED.match(base) or (len(inner) == 1 and _DECLARED.match(f"({inner[0]})"))
        if declared:
            share, why = float(declared.group(1)) / 100, "as declared"
        found[name] = Ingredient(name, min(share, 1.0), why, exact=bool(declared), heading=pending or heading)
        pending = ""
    return list(found.values())


def split(ingredient: str) -> tuple[str, list[str]]:
    """ "enriched flour (wheat flour, niacin)" -> ("enriched flour", ["wheat flour", "niacin"])."""
    base, groups, buf, depth = [], [], [], 0
    for ch in _balance(ingredient):
        if ch in _BRACKETS:
            depth += 1
            if depth == 1:
                continue
        elif ch in _BRACKETS.values() and depth:
            depth -= 1
            if depth == 0:
                groups.append("".join(buf))
                buf = []
                continue
        (buf if depth else base).append(ch)
    inner = [name for g in groups for part in _split_top(g) if (name := _clean(part))]
    return _clean("".join(base)), inner
