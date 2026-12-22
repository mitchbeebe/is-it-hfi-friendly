"""Decide whether a food, ingredient list, or label photo contains fructose, sucrose, or sorbitol.

Known sugar names are matched in code against the BU table. Measured sugars come from food composition
tables (AFCD, CIQUAL, USDA), found by full-text search. TypeSafe's Jev model makes the judgments code
can't: which search result is the food or ingredient, what an unmatched ingredient contains, estimates
for unmeasured sugars, and reading label photos.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
from collections.abc import Sequence
from typing import Any

import httpx
from typesafe_sdk import AsyncTypeSafeClient, Choice, Image, Noul

from . import afcd, foods, off, sugars
from . import ingredients as ing
from .cache import Cache
from .models import Alternative, Basis, Food, Item, Load, MeasuredMatch, OffMatch, Portion, Result, Serving, Verdict
from .sugars import TABLE, Sugar, SugarEntry

FDC_SEARCH = "https://api.nal.usda.gov/fdc/v1/foods/search"
FDC_FOOD = "https://api.nal.usda.gov/fdc/v1/food"
IMAGES_HEADER = {"TypeSafe-Danger-Zone-Images": "true"}
SUGAR_ORDER: list[Sugar] = ["fructose", "sucrose", "sorbitol"]
STATUS_ORDER = ["not_tolerated", "caution", "tolerated"]
GENERIC_TYPES = {"Foundation", "SR Legacy", "Survey (FNDDS)"}
log = logging.getLogger("uvicorn.error")


class NotAFood(ValueError):
    pass


# ---------------------------------------------------------------- ingredient lists

INGREDIENT_CRITERIA = {
    "fructose": "Fructose, or a food that naturally contains fructose: any fruit, dried fruit, fruit juice, "
    "fruit puree or concentrate; vegetables with natural sugars such as tomatoes, onions, carrots, peas, "
    "beets, sweet potatoes, corn; honey; agave; inulin.",
    "sucrose": "Sucrose (table sugar) or an ingredient made with it, e.g. sugar, syrups made from cane or "
    "beet sugar, chocolate, candy, sweetened products.",
    "sorbitol": "Sorbitol, or an ingredient made with sorbitol such as isomalt or polydextrose.",
    "unsure": "Might contain fructose, sucrose or sorbitol depending on how it was made, e.g. an unspecified "
    "flavoring blend or a sugar alcohol other than sorbitol.",
    "none": "Contains no fructose, sucrose or sorbitol, e.g. water, salt, plain flour, starch, oils, plain "
    "meat, sausage casings, eggs, plain milk and cheese, vinegar, acids, vitamins, minerals, leavening, colors, "
    "preservatives, gums.",
    "label_note": "Not a food ingredient: a footnote or other label text that got split off the list, e.g. "
    "'Dried', 'Organic', 'Milk chocolate contains milk solids 20% minimum' or 'Made in a facility that "
    "also processes nuts'.",
}
MATCH_QUESTION = (
    "Which of these measured foods is the food ingredient `ingredient` from a label? Pick the closest one in the "
    "same form: fresh, dried, powdered, juice and concentrate are different forms, while words like organic or "
    "non-GMO don't matter. Prefer the plain or raw version. Anything in brackets describes the ingredient."
)
NOT_LISTED = "None of these foods is this ingredient, even in another form."
DESCRIBE_QUESTION = (
    "Which best describes the food ingredient `ingredient`? Anything in brackets describes it or lists what "
    "it's made of."
)
# How _answer decides from Jev's probabilities; part of the cache version, since the decision is what's cached.
ANSWER_RULE = "likeliest answer, not listed included"
# Answers are cached per ingredient, so changing the questions, the criteria, the rule or the food data retires them.
INGREDIENT_VERSION = hashlib.sha256(
    json.dumps(
        [INGREDIENT_CRITERIA, MATCH_QUESTION, NOT_LISTED, DESCRIBE_QUESTION, ANSWER_RULE, foods.VERSION],
        sort_keys=True,
    ).encode()
).hexdigest()[:12]
INGREDIENT_NS = f"ingredient:{INGREDIENT_VERSION}"
INGREDIENT_TTL = 90 * 86400
SAFE_MIN = 0.7  # P(none) needed to call an ingredient free of all three sugars
ALSO_MIN = 0.3  # a second sugar is listed when its probability is at least this


def _bu_item(entry: SugarEntry, name: str, basis: Basis = "bu_table") -> Item:
    named = sugars.norm(name) in {sugars.norm(n) for n in (entry.name, *entry.names)}
    tolerance = entry.tolerance[0] + entry.tolerance[1:].lower()
    what = tolerance if named else f"Contains {entry.name.split(' (')[0].lower()}: {tolerance.lower()}"
    # Entries that follow research rather than BU link to it.
    research = basis == "bu_table" and entry.source is not None
    return Item(
        name=name,
        status=entry.status,
        sugars=entry.contains,
        basis="research" if research else basis,
        reason=f"{what}. {entry.description}",
        bu_name=entry.name,
        url=entry.source if research else None,
    )


def _bounded_item(entry: SugarEntry, i: ing.Ingredient, serving: Serving | None) -> Item:
    """A listed sugar whose maximum amount research gives, weighed at the most the ingredient can be of
    the product, like a measured food."""
    # Per 100 g of the product. Sucrose alone is halved by fructose_load; anything else counts in full.
    grams = sum(entry.max_grams.values()) * i.share
    item = _bu_item(entry, i.name)
    return item.model_copy(update={"grams": grams, "reason": item.reason + _share_text(i, grams, serving)})


def _short(name: str) -> str:
    """A table's food name for display: "Salt, white (sea, igneous or rock), iodine added" -> "Salt, white, iodine added"."""
    return ", ".join(re.sub(r"\s*\([^)]*\)", "", name).split(", ")[:3])


def _num(x: float) -> str:
    """Two significant figures, without the exponent .2g gives 99.8: "0.086", "2.4", "33", "100"."""
    return f"{x:.2g}" if abs(x) < 99.5 else f"{x:.0f}"


def _pct(share: float) -> str:
    """0.025 -> "2.5%", 1/3 -> "33%"."""
    return f"{_num(share * 100)}%"


def _share_text(i: ing.Ingredient, load: float, serving: Serving | None) -> str:
    """What the ingredient adds to the product's fructose load (`load`, per 100 g of the product), and the
    share that's from: "5.1% of the dish (in USDA's recipe), so it adds 0.043 g fructose load per 100 g
    of the dish." Per serving when the serving is known."""
    per = f"per {serving.grams:g} g serving" if serving else f"per 100 g of the {i.whole}"
    amount = f"{'' if i.exact else 'up to '}{_num(load * serving.grams / 100 if serving else load)} g fructose load"
    if i.share >= 1:
        # The whole product, so per 100 g it's the food's own amounts, already given.
        return f" It adds {amount} {per}." if serving else ""
    share = f"{_pct(i.share)} of the {i.whole}" + (f" ({i.why})" if i.why else "")
    return f" {share if i.exact else 'At most ' + share}, so it adds {amount} {per}."


def _matched(i: ing.Ingredient, f: foods.Food) -> str:
    """The matched food's name to start the reason with, unless it's the ingredient's own."""
    name = _short(f.name)
    return "" if name.lower() == _base(i.name).lower() else f"{name}: "


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:]


def _measured_item(i: ing.Ingredient, f: foods.Food, serving: Serving | None = None) -> Item:
    """An ingredient matched to a measured food. Its amount counts at the most the ingredient can be of the
    product, and per serving when the product's serving size is known."""
    values = {s: f.amount(s) or 0.0 for s in SUGAR_ORDER}
    found = [s for s in SUGAR_ORDER if values[s] > 0]
    if not found:
        return Item(
            name=i.name,
            status="tolerated",
            basis=f.source,
            reason=_capitalize(f"{_matched(i, f)}no fructose or sucrose."),
            url=foods.url(f.id),
        )
    amounts = _join([f"{_num(values[s])} g {s}" for s in found])
    load = sum(values[s] * (0.5 if s == "sucrose" else 1) for s in found) * i.share
    reason = _capitalize(f"{_matched(i, f)}{amounts} per 100 g.") + _share_text(i, load, serving)
    return Item(
        name=i.name,
        status="not_tolerated",
        sugars=found,
        basis=f.source,
        reason=reason,
        # Per 100 g of the product, an upper bound; fructose_load halves sucrose itself.
        grams=values["sucrose"] * i.share if found == ["sucrose"] else load,
        url=foods.url(f.id),
    )


def _jev_item(name: str, probs: dict[str, float]) -> Item:
    if (p := probs.get("label_note", 0)) >= SAFE_MIN:
        return Item(
            name=name,
            status="tolerated",
            basis="jev",
            reason=f"A note on the label, not an ingredient ({p:.0%}).",
        )
    # Not sure enough it's a note, so it's judged as an ingredient.
    probs = {k: v for k, v in probs.items() if k != "label_note"}
    choice = max(probs, key=probs.__getitem__)
    found = [s for s in SUGAR_ORDER if probs[s] >= ALSO_MIN or s == choice]
    if choice in SUGAR_ORDER:
        names = " and ".join(found)
        return Item(
            name=name,
            status="not_tolerated",
            sugars=found,
            basis="jev",
            reason=f"Likely contains {names} ({probs[choice]:.0%}).",
        )
    if choice == "none" and probs["none"] >= SAFE_MIN:
        return Item(
            name=name,
            status="tolerated",
            basis="jev",
            reason=f"No fructose, sucrose or sorbitol ({probs['none']:.0%}).",
        )
    return Item(
        name=name,
        sugars=found if choice != "unsure" else [],
        basis="jev",
        status="caution",
        reason="May contain fructose, sucrose or sorbitol. Check the product or ask your dietitian.",
    )


def _bu_decide(name: str, part: ing.Ingredient | None = None, serving: Serving | None = None) -> Item | None:
    """The BU table's verdict on an ingredient, if it names a sugar. Given the ingredient's place on the
    label (`part`), a sugar with a known maximum amount is weighed by its share of the product."""
    # A sugar anywhere counts, including inside brackets: "chocolate chips (sugar, cocoa butter)".
    flagged = [e for e in sugars.match(name) if e.status != "tolerated"]
    if part is not None and len(flagged) == 1 and flagged[0].max_grams:
        return _bounded_item(flagged[0], part, serving)
    if flagged:
        # The worst match decides; e.g. "glucose-fructose syrup" beats "glucose".
        return _bu_item(min(flagged, key=lambda e: STATUS_ORDER.index(e.status)), name)
    # A tolerated sugar decides only when it's what the ingredient is, not something inside its brackets:
    # "dextrose" or "corn starch", but not "chocolate (dextrose, cocoa butter)".
    if tolerated := sugars.match(_base(name)):
        return _bu_item(tolerated[0], name)
    return None


def _base(name: str) -> str:
    """ "enriched flour (wheat flour, niacin)" -> "enriched flour"; "tomatoes 45%" -> "tomatoes"."""
    return re.sub(r"\s*\d+(?:\.\d+)?\s*%$", "", ing.split(name)[0])


def _answer_item(i: ing.Ingredient, answer: dict[str, Any], serving: Serving | None = None) -> Item:
    """An item from Jev's answer: the measured food it picked, or the sugars it described."""
    if (food_id := answer.get("food")) and (f := foods.get(food_id)):
        return _measured_item(i, f, serving)
    return _jev_item(i.name, answer.get("probs") or {k: float(k == "unsure") for k in INGREDIENT_CRITERIA})


def _answer(candidates: list[foods.Food], match: dict[str, float] | None, describe: dict[str, float]) -> dict[str, Any]:
    """{"food": id} when Jev's likeliest answer is a candidate, else {"probs": the description}.

    Probabilities aren't added across candidates: different foods aren't one answer, so together they
    shouldn't outvote "not listed" (a roll "made with potato starch" for potato starch).
    """
    if match and (choice := max(match, key=match.__getitem__)).startswith("food_"):
        return {"food": candidates[int(choice[5:])].id}
    return {"probs": {k: describe.get(k, 0.0) for k in INGREDIENT_CRITERIA}}


async def classify_ingredients(
    ts: AsyncTypeSafeClient,
    text: str | Sequence[ing.Ingredient],
    cache: Cache | None = None,
    serving: Serving | None = None,
) -> list[Item]:
    """Each ingredient of a label's list (`text`), or of a recipe whose shares are known, first match wins:
    a BU sugar name, a food named exactly that in the measured data, an earlier answer for the same name,
    then one Jev call for the rest.

    In that call Jev picks which of a few likely foods each ingredient is. It describes the ingredient
    instead only when it rules out every one, as for "natural flavor" or "vitamin B12".
    """
    parsed = ing.parse(text) if isinstance(text, str) else list(text)
    # A recipe gives each ingredient's weight, so a sugar it names is weighed by its measured amount
    # ("Sugars, granulated" at 0.49% of a chili). A label gives none, so a sugar it names decides.
    weighed = not isinstance(text, str)
    items: list[Item | None] = []
    unknown: dict[str, tuple[ing.Ingredient, list[foods.Food]]] = {}
    for n, part in enumerate(parsed):
        if weighed and (f := foods.exact(_base(part.name))):
            items.append(_measured_item(part, f, serving))
        elif item := _bu_decide(part.name, part, serving):
            items.append(item)
        elif f := foods.exact(_base(part.name)):
            items.append(_measured_item(part, f, serving))
        elif cache and (answer := cache.get(INGREDIENT_NS, sugars.norm(part.name), INGREDIENT_TTL)):
            items.append(_answer_item(part, answer, serving))
        else:
            items.append(None)
            unknown[f"i{n}"] = (part, foods.candidates(_base(part.name)))
    if unknown:
        # Questions name each ingredient inline: Jev is far more accurate this way than when asked to
        # look up `ingredients[i]` in a shared list.
        questions: dict[str, Choice] = {}
        for k, (part, candidates) in unknown.items():
            if candidates:
                questions[f"{k}_match"] = Choice(
                    instructions={"ingredient": part.name, "question": MATCH_QUESTION},
                    criteria={**{f"food_{j}": f.label for j, f in enumerate(candidates)}, "not_listed": NOT_LISTED},
                )
            questions[f"{k}_describe"] = Choice(
                instructions={"ingredient": part.name, "question": DESCRIBE_QUESTION}, criteria=INGREDIENT_CRITERIA
            )
        r = await ts.system_one(
            state="Ingredients from a food label, checked one at a time for a hereditary fructose intolerance diet.",
            questions=questions,
        )
        for k, (part, candidates) in unknown.items():
            match = dict(r.choices[f"{k}_match"].probabilities) if candidates else None
            answer = _answer(candidates, match, dict(r.choices[f"{k}_describe"].probabilities))
            items[int(k[1:])] = _answer_item(part, answer, serving)
            if cache:
                cache.set(INGREDIENT_NS, sugars.norm(part.name), answer)
    if weighed:
        return [i for i in items if i is not None]
    # Where each is on the label bounds them all together (prefs.most_load); declared shares don't fit that.
    exact = any(p.exact for p in parsed)
    return [
        i.model_copy(update={"share": None if exact else p.share, "heading": p.heading or None})
        for p, i in zip(parsed, items)
        if i is not None
    ]


# ---------------------------------------------------------------- food names (FoodData Central)

ESTIMATES: dict[Sugar, str] = {
    "fructose": "Does `food` contain fructose? Fruits, fruit juices, honey, most vegetables and many sweetened foods do.",
    "sucrose": "Does `food` contain sucrose (table sugar)? Many fruits and vegetables contain it naturally, "
    "and most sweetened foods contain added sugar.",
    "sorbitol": "Does `food` contain sorbitol? Apples, pears, stone fruits, dried fruits and many sugar-free "
    "candies and gums do.",
}
LIKELY, POSSIBLE = 0.6, 0.45


def _food_label(f: dict[str, Any]) -> str:
    brand = f.get("brandName") or f.get("brandOwner")
    return " | ".join(x for x in (f["description"], brand, f["dataType"]) if x)


def _nutrients(f: dict[str, Any]) -> dict[str, float]:
    return {n["nutrientName"]: n["value"] for n in f.get("foodNutrients", []) if n.get("value") is not None}


def _has_measured(f: dict[str, Any]) -> bool:
    n = _nutrients(f)
    return "Fructose" in n or "Sucrose" in n


async def _search_type(http: httpx.AsyncClient, query: str, data_types: list[str], size: int) -> list[dict[str, Any]]:
    # POST, because GET with several data types is rejected with a 400 about half the time.
    r = await http.post(
        FDC_SEARCH,
        params={"api_key": os.environ["FOODDATA_CENTRAL_API_KEY"]},
        json={"query": query, "dataType": data_types, "pageSize": size},
    )
    r.raise_for_status()
    return r.json().get("foods", [])


async def _search(http: httpx.AsyncClient, query: str) -> list[dict[str, Any]]:
    """Generic foods, then branded ones. Searched separately because branded products far outnumber
    generic foods and would otherwise crowd them out: "lentils" finds 25 brands and no SR Legacy entry."""
    generic, branded = await asyncio.gather(
        _search_type(http, query, sorted(GENERIC_TYPES), 20),
        _search_type(http, query, ["Branded"], 10),
    )
    return [f for f in generic if not _unspecified(f)] + branded


def _unspecified(food: dict[str, Any]) -> bool:
    """A Survey food "not further specified" ("Taco, NFS"): a blend of, or pointer to, specific dishes
    ("Taco, fish", "Taco, meat, no cheese"), so its recipe lists other dishes rather than ingredients.
    Leaving these out matches a specific dish, with its own recipe, that the person can change."""
    return re.search(r"\bNFS\b", food["description"]) is not None


WHOLE_FOOD_PICK = (
    "Which entry from a food composition table is the same food as `user_typed`? Pick the plain, raw version "
    "unless `user_typed` says how it is prepared, or the plain cooked one when only cooked versions are listed. "
    "If `user_typed` is a general name such as 'rice' or 'cheese', pick its most common plain form."
)
WHOLE_FOOD_NONE = "None of these is the same food, or `user_typed` is a packaged product or a dish."


def _local_criteria(local: list[foods.Food]) -> dict[str, str | None]:
    return {**{f"local_{i}": f.label for i, f in enumerate(local)}, "none": WHOLE_FOOD_NONE}


def _local_choice(local: list[foods.Food], choice: str) -> foods.Food | None:
    return None if choice == "none" else local[int(choice[6:])]


async def _pick(
    ts: AsyncTypeSafeClient, query: str, usda: list[dict[str, Any]], local: list[foods.Food]
) -> tuple[dict | None, list[dict], bool, bool, foods.Food | None]:
    """One Jev call picks the USDA food the user meant and the measured whole food that matches it.

    Returns (USDA food, its runners-up, is_food, is_brand, measured food).
    """
    criteria = {
        f"food_{i}": _food_label(f) + (" | sugars measured" if _has_measured(f) else "") for i, f in enumerate(usda)
    }
    criteria["none"] = "None of these foods is what the user typed."
    questions: dict[str, Any] = {
        "is_food": Noul(instructions="Is `user_typed` the name of a food, drink, dish, or food ingredient?"),
        "is_brand": Noul(
            instructions="Does `user_typed` name a specific brand or branded product (for example Cheerios, Oreos, "
            "Coke or Heinz ketchup), rather than a kind of food?"
        ),
    }
    if usda:
        questions["pick"] = Choice(
            instructions="Which database food best matches the food described in `user_typed`? Prefer a plain, "
            "generic version (SR Legacy, Foundation, or Survey data) unless `user_typed` names a brand or product. "
            "If `user_typed` is a general name such as 'rice', pick its most common plain form, not a dish made with it. "
            "Among equally close matches, prefer one marked 'sugars measured'.",
            criteria=criteria,
        )
    if local:
        questions["whole"] = Choice(instructions=WHOLE_FOOD_PICK, criteria=_local_criteria(local))
    r = await ts.system_one(state={"user_typed": query}, questions=questions)
    is_food = r.nouls["is_food"].noul >= 0.3
    is_brand = r.nouls["is_brand"].noul >= 0.5
    measured = _local_choice(local, r.choices["whole"].choice) if local else None
    if not usda:
        return None, [], is_food, is_brand, measured
    probs = r.choices["pick"].probabilities
    ranked = [k for k in sorted(probs, key=probs.__getitem__, reverse=True) if k != "none"]
    chosen = None if r.choices["pick"].choice == "none" else usda[int(r.choices["pick"].choice[5:])]
    if is_brand and chosen is not None and not chosen.get("ingredients"):
        # A brand-name product needs its own ingredient list. USDA also has generic-style entries for some
        # brands ("Cereals ready-to-eat, GENERAL MILLS, CHEERIOS") without one, which would hide its sugar.
        listed = [usda[int(k[5:])] for k in ranked if usda[int(k[5:])].get("ingredients")]
        chosen = listed[0] if listed else chosen
    others = [usda[int(k[5:])] for k in ranked if usda[int(k[5:])] is not chosen][:5]
    return chosen, others, is_food, is_brand, measured


async def _estimate(ts: AsyncTypeSafeClient, food: str, which: list[Sugar]) -> list[Item]:
    if not which:
        return []
    r = await ts.system_one(
        state="A food checked for a hereditary fructose intolerance diet.",
        questions={s: Noul(instructions={"food": food, "question": ESTIMATES[s]}) for s in which},
    )
    items = []
    for s in which:
        p = r.nouls[s].noul
        if p >= LIKELY:
            items.append(
                Item(
                    name=s.capitalize(),
                    status="not_tolerated",
                    sugars=[s],
                    basis="jev",
                    reason=f"Not measured; likely ({p:.0%}).",
                )
            )
        elif p >= POSSIBLE:
            items.append(
                Item(
                    name=s.capitalize(),
                    status="caution",
                    sugars=[s],
                    basis="jev",
                    reason=f"Not measured; possible ({p:.0%}).",
                )
            )
    return items


async def _pick_local(ts: AsyncTypeSafeClient, name: str) -> foods.Food | None:
    """Jev picks the measured whole food (AFCD or CIQUAL) that `name` is, if there is one."""
    local = foods.search(name, sources=("afcd", "ciqual"), limit=10)
    if not local:
        return None
    r = await ts.system_one(
        state={"user_typed": name},
        questions={"whole": Choice(instructions=WHOLE_FOOD_PICK, criteria=_local_criteria(local))},
    )
    return _local_choice(local, r.choices["whole"].choice)


def _source(local: foods.Food | None, fdc_id: int | None, use_local: bool) -> tuple[Basis, str | None]:
    """Which source a whole food's value came from, and its page there."""
    if use_local and local is not None:
        return local.source, foods.url(local.id)
    return "fdc", foods.url(f"fdc:{fdc_id}") if fdc_id is not None else None


def measured_sugars(
    nutrients: dict[str, float], local: foods.Food | None, fdc_id: int | None = None
) -> tuple[list[Item], list[Sugar]]:
    """One item per measured sugar (zeros included), and which sugars were measured.

    Per sugar, the composition table's value (AFCD or CIQUAL, mostly lab-analysed) wins over USDA's
    search result, `fdc_id`. AFCD reports every variety of a food, so its amounts are shown as a range.
    """
    items: list[Item] = []
    measured: list[Sugar] = []
    no_sugar = nutrients.get("Total Sugars") == 0 or (local is not None and local.total_sugars == 0)
    au = afcd.by_id(local.id) if local is not None and local.source == "afcd" else None
    for s in SUGAR_ORDER:
        label = s.capitalize()
        value = local.amount(s) if local is not None else None
        if au is not None and getattr(au, s) is not None:
            kinds = [v for v in afcd.varieties(au) if getattr(v, s) is not None]
            values = [getattr(v, s) for v in kinds]
            lo, hi = min(values), max(values)
            basis: Basis = "afcd"
            if lo != hi:
                amount = f"{lo:g}–{hi:g} g"
                form = f" ({au.form})" if au.form else ""
                reason = (
                    f"Range across {len(kinds)} kinds of {au.first}{form}. Closest: {au.name}, {getattr(au, s):g} g."
                )
            else:
                amount = f"{hi:g} g"
                reason = ""
        elif local is not None and value is not None:
            hi, basis = value, local.source
            amount = f"under {getattr(local, s):g} g" if s in local.below else f"{value:g} g"
            reason = ""
        elif (grams := nutrients.get(label)) is not None:
            hi, amount, basis, reason = grams, f"{grams:g} g", "fdc", ""
        else:
            continue
        measured.append(s)
        url = _source(local, fdc_id, basis != "fdc")[1]
        if hi > 0:
            items.append(
                Item(
                    name=f"{label}: {amount} per 100 g",
                    status="not_tolerated",
                    sugars=[s],
                    basis=basis,
                    reason=reason,
                    grams=hi,
                    url=url,
                )
            )
        elif not no_sugar:
            items.append(Item(name=f"{label}: {amount} per 100 g", status="tolerated", basis=basis, reason="", url=url))
    if no_sugar:
        measured += [s for s in ("fructose", "sucrose") if s not in measured]
        basis, url = _source(local, fdc_id, local is not None and local.total_sugars == 0)
        items.insert(
            0,
            Item(
                name="Total sugars: 0 g per 100 g",
                status="tolerated",
                basis=basis,
                # Sugar alcohols such as sorbitol aren't counted in total sugars.
                reason="Sorbitol isn't counted in total sugars.",
                url=url,
            ),
        )
    return items, measured


def unidentified_sugars(
    nutrients: dict[str, float],
    local: foods.Food | None,
    measured: list[Sugar],
    items: list[Item],
    fdc_id: int | None = None,
) -> list[Item]:
    """A caution item when the data shows sugar but not which kind, or no sugar data at all, so "OK" never
    rests on a guess alone."""
    total = (
        local.total_sugars if local is not None and local.total_sugars is not None else nutrients.get("Total Sugars")
    )
    explained = all(s in measured for s in ("fructose", "sucrose")) or any(
        i.status == "not_tolerated" and {"fructose", "sucrose"} & set(i.sugars) for i in items
    )
    # The label says all of it is added, which added_sugars counts.
    all_added = local is None and total is not None and total <= nutrients.get("Sugars, added", 0)
    if total == 0 or explained or all_added:
        return []
    if total is None:
        basis, url = _source(local, fdc_id, True)
        return [
            Item(
                name="Sugars: not measured",
                status="caution",
                basis=basis,
                reason="No sugar measurements, so nothing confirms it's free of fructose and sucrose.",
                url=url,
            )
        ]
    basis, url = _source(local, fdc_id, local is not None and local.total_sugars is not None)
    return [
        Item(
            name=f"Sugars: {total:g} g per 100 g",
            status="caution",
            basis=basis,
            reason="Sugar measured, but not which kinds. Some may be fructose or sucrose.",
            url=url,
        )
    ]


def added_sugars(nutrients: dict[str, float], serving: Serving | None, fdc_id: int | None = None) -> list[Item]:
    """A label's added sugars, for a product without an ingredient list to name them. They're nearly always
    table sugar, corn syrup, honey or fruit juice, so they count as fructose in full, the most they can add
    to the fructose load, and are weighed against the person's limits like any measured sugar.

    Like total sugars, they're rounded to the gram per serving, so "1 g" is weighed as the most it can be,
    1.5 g, as an ingredient list naming cane sugar is weighed by the most the total sugars allow."""
    listed = nutrients.get("Sugars, added")
    if not listed:
        return []
    most = listed
    if serving is not None:
        most = _under(listed * serving.grams / 100) * 100 / serving.grams
        if serving.max_sugars is not None:
            most = min(most, serving.max_sugars * 100 / serving.grams)
    return [
        Item(
            name=f"Added sugars: {listed:g} g per 100 g",
            status="not_tolerated",
            sugars=["fructose", "sucrose"],
            basis="fdc",
            reason="From the nutrition label. Added sugars are nearly always table sugar, corn syrup, honey or "
            "fruit juice.",
            grams=most,
            url=_source(None, fdc_id, False)[1],
        )
    ]


async def check_food(
    ts: AsyncTypeSafeClient, http: httpx.AsyncClient, query: str, fdc_id: int | None = None, cache: Cache | None = None
) -> Result:
    picked = None
    usda = await _search(http, query)
    if fdc_id is not None:
        # The person chose this USDA food under "Not it?"; match measured data to it rather than to what they typed.
        picked = next((f for f in usda if f["fdcId"] == fdc_id), None)
    if picked is not None:
        chosen = picked
        others = [f for f in usda if f is not chosen][:5]
        local = None if chosen.get("ingredients") else await _pick_local(ts, chosen["description"])
    else:
        # Measured whole foods are bundled, so they're found instantly and picked in the same Jev call.
        local_candidates = foods.search(query, sources=("afcd", "ciqual"), limit=10)
        chosen, others, is_food, is_brand, local = await _pick(ts, query, usda, local_candidates)
        if not is_food:
            raise NotAFood(f"“{query}” doesn't look like a food. Try a food name or paste an ingredient list.")
        if is_brand and local is None and not (chosen or {}).get("ingredients"):
            usda = [f for f in (chosen, *others) if f is not None]
            if (result := await _off_by_name(ts, http, query, usda, cache)) is not None:
                return result
    alternatives = [Alternative(fdc_id=f["fdcId"], label=_food_label(f)) for f in others]
    has_measures = chosen is not None and chosen["dataType"] in ("SR Legacy", "Foundation")
    portions = await _fetch_portions(http, chosen["fdcId"]) if has_measures else []
    return await _fdc_result(ts, query, chosen, local, alternatives, cache, portions)


def _portions(food: dict[str, Any]) -> list[Portion]:
    """A USDA food's household measures, smallest first: "1 tsp (2.8 g)", "1 clove (3 g)". RACC is left out:
    it's FDA's amount for the food's whole category, 85 g for any vegetable, garlic included."""
    found: dict[str, Portion] = {}
    for p in food.get("foodPortions") or []:
        unit = (p.get("measureUnit") or {}).get("name") or ""
        grams = p.get("gramWeight")
        if unit == "RACC" or not grams:
            continue
        # SR Legacy names the measure in `modifier` ("clove"), Foundation in the unit ("cup", modifier "chopped").
        words = [f"{p.get('amount') or 1:g}", "" if unit == "undetermined" else unit]
        words.append(p.get("modifier") or p.get("portionDescription") or "")
        name = " ".join(w for w in words if w)
        found.setdefault(name, Portion(label=f"{name} ({grams:g} g)", grams=grams))
    return sorted(found.values(), key=lambda p: p.grams)


async def _fetch_portions(http: httpx.AsyncClient, fdc_id: int) -> list[Portion]:
    """An SR Legacy or Foundation food's household measures. Search results don't include them, so this
    is one more request; a failure just means no measures to pick from."""
    try:
        r = await http.get(f"{FDC_FOOD}/{fdc_id}", params={"api_key": os.environ["FOODDATA_CENTRAL_API_KEY"]})
        r.raise_for_status()
    except httpx.HTTPError:
        log.warning("FoodData Central portions lookup failed", exc_info=True)
        return []
    return _portions(r.json())


def _recipe(food: dict[str, Any]) -> list[ing.Ingredient]:
    """A Survey (FNDDS) food's recipe, by weight, most first. Its ingredients are SR Legacy foods or other
    Survey foods. The weights are before cooking, so water lost in cooking isn't counted."""
    weights: dict[str, float] = {}
    for f in food.get("finalFoodInputFoods") or food.get("inputFoods") or []:
        # Search results and food details name the fields differently.
        name = (f.get("foodDescription") or f.get("ingredientDescription") or "").strip()
        grams = f.get("gramWeight") or f.get("ingredientWeight") or 0
        if name and grams > 0:
            weights[name] = weights.get(name, 0) + grams
    total = sum(weights.values())
    ranked = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)
    return [ing.Ingredient(name, grams / total, "in USDA's recipe", exact=True, whole="dish") for name, grams in ranked]


# USDA writes units as codes or plain: "GRM" or "g", "MLT" or "ml".
UNITS = {"grm": "g", "g": "g", "mlt": "ml", "ml": "ml"}


def _serving(food: dict[str, Any], nutrients: dict[str, float]) -> Serving | None:
    """A USDA branded product's serving, and the most sugar it can have by the label's rounding.

    US labels round total sugars to the nearest gram, and list under 0.5 g as 0 g, so a serving that
    lists 3 g has at most 3.5 g. USDA stores values per 100 g, converted from the label's serving.
    """
    size, unit = food.get("servingSize"), (food.get("servingSizeUnit") or "").lower()
    if not size or unit not in UNITS:
        return None  # ml is close enough to g for the drinks and sauces that use it
    household = (food.get("householdServingFullText") or "").strip()
    if household.lower() in ("none", "null", "n/a"):
        household = ""  # some USDA records store a missing description as text
    label = f"{household} ({size:g} {UNITS[unit]})" if household else f"{size:g} {UNITS[unit]}"
    max_sugars = None
    if (total := nutrients.get("Total Sugars")) is not None:
        max_sugars = _under(total * size / 100)
    return Serving(grams=size, label=label, max_sugars=max_sugars)


def _under(listed: float) -> float:
    """What a label's total sugars are under. Labels round to the nearest gram at most, and list under 0.5 g
    as 0 g, so 3 g means under 3.5 g."""
    return 0.5 if listed < 0.5 else round(listed) + 0.5


def _off_serving(p: off.Product) -> Serving | None:
    """An Open Food Facts product's serving, and what its total sugars are under.

    US labels give nutrients per serving. Others, as in the EU and Australia, give them per 100 g,
    so the rounding applies to that.
    """
    if not p.serving_grams:
        return None
    max_sugars = None
    if p.countries == ["United States"] and p.sugars_serving is not None:
        max_sugars = _under(p.sugars_serving)
    elif p.sugars_100g is not None:
        max_sugars = _under(p.sugars_100g) * p.serving_grams / 100
    return Serving(grams=p.serving_grams, label=p.serving_label, max_sugars=max_sugars)


async def _fdc_result(
    ts: AsyncTypeSafeClient,
    query: str,
    chosen: dict[str, Any] | None,
    local: foods.Food | None,
    alternatives: list[Alternative],
    cache: Cache | None,
    portions: Sequence[Portion] = (),
) -> Result:
    """`portions` are a whole food's household measures, offered when it has no ingredient list."""
    if chosen is None and local is None:
        items = await _estimate(ts, query, list(SUGAR_ORDER))
        if not items:
            # "OK" shouldn't rest on a guess alone.
            items = [
                Item(
                    name="No measured data",
                    status="caution",
                    basis="jev",
                    reason="Judged unlikely to contain fructose, sucrose or sorbitol, but there's no data to confirm it.",
                )
            ]
        return summarize(
            items,
            alternatives=alternatives,
            notes=["No matching food in USDA FoodData Central, so this is an estimate from the name alone."],
        )

    food = None
    if chosen is not None:
        food = Food(
            fdc_id=chosen["fdcId"],
            description=chosen["description"],
            brand=chosen.get("brandName") or chosen.get("brandOwner"),
            data_type=chosen["dataType"],
        )
    items: list[Item] = []
    nutrients = _nutrients(chosen) if chosen else {}
    serving = _serving(chosen, nutrients) if chosen is not None and chosen["dataType"] == "Branded" else None
    ingredients_text = ((chosen or {}).get("ingredients") or "").strip() or None
    # A dish made of other foods; a recipe of one food is just that food. A whole food matched to measured
    # data keeps it: USDA's "Apple, raw" is a recipe of five apple varieties, without their sorbitol.
    recipe = _recipe(chosen) if chosen is not None and not ingredients_text and local is None else []
    if ingredients_text:
        # A packaged product's own label beats generic data about the food it's made from.
        local = None
        items += await classify_ingredients(ts, ingredients_text, cache, serving)
    elif len(recipe) > 1:
        ingredients_text = "; ".join(f"{i.name} ({_pct(i.share)})" for i in recipe)
        items += await classify_ingredients(ts, recipe, cache)

    fdc_id = food.fdc_id if food is not None else None
    measured_items, measured = measured_sugars(nutrients, local, fdc_id)
    if serving is not None:
        # The label's total sugars are per serving; the per-100 g line would only restate them.
        measured_items = [i for i in measured_items if not i.name.startswith("Total sugars: 0 g")]
    items += measured_items
    notes: list[str] = []
    if len(recipe) > 1:
        notes.append("Worked out from USDA's typical recipe for this dish. Recipes vary, so ask how it was made.")
    if not ingredients_text:
        if local is not None:
            name = local.name
        else:
            assert food is not None  # returned above when neither source matched
            name = food.description + (f" ({food.brand})" if food.brand else "")
        unmeasured = [s for s in SUGAR_ORDER if s not in measured]
        generic = local is not None or (food is not None and food.data_type in GENERIC_TYPES)
        if generic and "sorbitol" in unmeasured:
            # Sorbitol is mostly added to prepared foods. The whole foods that have it (apples, pears, stone
            # fruits) have far more fructose, so its amount wouldn't change the verdict.
            unmeasured.remove("sorbitol")
        items += await _estimate(ts, name, unmeasured)
        items += unidentified_sugars(nutrients, local, measured, items, fdc_id)
        items += added_sugars(nutrients, serving, fdc_id)
        if generic:
            notes.append(
                "This is a generic food without an ingredient list. Packaged versions vary, so check the label."
            )
    measured_food = None
    if local is not None:
        au = afcd.by_id(local.id) if local.source == "afcd" else None
        measured_food = MeasuredMatch(
            source=local.source,
            id=local.id,
            name=local.name,
            note=au.derivation if au else local.note,
            kinds=len(afcd.varieties(au)) if au else 1,
        )
    return summarize(
        items,
        food=food,
        measured_food=measured_food,
        ingredients_text=ingredients_text,
        serving=serving,
        portions=[] if ingredients_text else list(portions),
        alternatives=alternatives,
        notes=notes,
    )


async def check_text(
    ts: AsyncTypeSafeClient, http: httpx.AsyncClient, text: str, fdc_id: int | None = None, cache: Cache | None = None
) -> Result:
    text = text.strip()
    if off.is_barcode(text) and fdc_id is None:
        return await check_barcode(ts, http, text, cache)
    if ing.looks_like_list(text) and fdc_id is None:
        return summarize(await classify_ingredients(ts, text, cache), ingredients_text=text)
    return await check_food(ts, http, text, fdc_id, cache)


# ---------------------------------------------------------------- packaged foods (barcodes, Open Food Facts)


async def _search_gtin(http: httpx.AsyncClient, code: str) -> dict[str, Any] | None:
    """The USDA branded food with this barcode, if there is one."""
    wanted = off.gtins(code)
    r = await http.get(
        FDC_SEARCH,
        params={
            "api_key": os.environ["FOODDATA_CENTRAL_API_KEY"],
            "query": " OR ".join(f"gtinUpc:{g}" for g in wanted),
            "dataType": "Branded",
            "pageSize": 5,
        },
    )
    r.raise_for_status()
    return next((f for f in r.json().get("foods", []) if f.get("gtinUpc") in wanted), None)


async def check_barcode(
    ts: AsyncTypeSafeClient, http: httpx.AsyncClient, code: str, cache: Cache | None = None
) -> Result:
    # Either database being down shouldn't stop a lookup the other can answer.
    fdc_r, off_r = await asyncio.gather(_search_gtin(http, code), off.product(http, code), return_exceptions=True)
    errors = [x for x in (fdc_r, off_r) if isinstance(x, BaseException)]
    if any(not isinstance(x, httpx.HTTPError) for x in errors):
        raise errors[0]
    fdc = None if isinstance(fdc_r, BaseException) else fdc_r
    product = None if isinstance(off_r, BaseException) else off_r
    # USDA's branded data comes from manufacturers, so it wins whenever Open Food Facts can't add an ingredient list.
    if fdc is not None and (fdc.get("ingredients") or product is None or not product.ingredients):
        return await _fdc_result(ts, code, fdc, None, [], cache)
    if product is not None:
        note = "Ingredients from Open Food Facts, a volunteer-run database. Check them against the package."
        return await _off_result(ts, product, cache, notes=[note])
    if errors:
        raise errors[0]
    raise NotAFood(
        f"Couldn't find barcode {code} in USDA FoodData Central or Open Food Facts. "
        "Try a photo of the ingredient list instead."
    )


async def _pick_off(
    ts: AsyncTypeSafeClient, query: str, products: list[off.Product]
) -> tuple[off.Product | None, list[off.Product]]:
    """Jev picks the Open Food Facts product the user named. Returns (product, runners-up)."""
    if not products:
        return None, []
    criteria: dict[str, str | None] = {f"off_{i}": p.label for i, p in enumerate(products)}
    criteria["none"] = "None of these is the product named in `user_typed`."
    r = await ts.system_one(
        state={"user_typed": query},
        questions={
            "pick": Choice(
                instructions="Which product from Open Food Facts is the one named in `user_typed`? If several are "
                "the same product, pick the one whose name matches `user_typed` most closely.",
                criteria=criteria,
            )
        },
    )
    choice = r.choices["pick"].choice
    if choice == "none":
        return None, []
    chosen = products[int(choice[4:])]
    probs = r.choices["pick"].probabilities
    ranked = [products[int(k[4:])] for k in sorted(probs, key=probs.__getitem__, reverse=True) if k != "none"]
    return chosen, [p for p in ranked if p is not chosen][:4]


async def _off_by_name(
    ts: AsyncTypeSafeClient, http: httpx.AsyncClient, query: str, usda: list[dict[str, Any]], cache: Cache | None
) -> Result | None:
    """For a brand USDA has no ingredient list for: the product from Open Food Facts, if it has one."""
    try:
        products = await off.search(http, query)
    except httpx.HTTPError:
        log.warning("Open Food Facts search failed", exc_info=True)
        return None
    chosen, others = await _pick_off(ts, query, products)
    if chosen is None:
        return None
    try:
        chosen = await off.product(http, chosen.code) or chosen
    except httpx.HTTPError:
        log.warning("Open Food Facts product lookup failed", exc_info=True)
        return None
    alternatives = [Alternative(barcode=p.code, label=p.label) for p in others]
    alternatives += [Alternative(fdc_id=f["fdcId"], label=_food_label(f)) for f in usda[:3]]
    where = f"sold in {', '.join(chosen.countries)}" if chosen.countries else "from an unknown country"
    note = (
        f"USDA has no ingredient list for this product, so this one is from Open Food Facts ({where}). "
        "Recipes differ by country, so check your package."
    )
    return await _off_result(ts, chosen, cache, alternatives, [note])


async def _off_result(
    ts: AsyncTypeSafeClient,
    p: off.Product,
    cache: Cache | None,
    alternatives: Sequence[Alternative] = (),
    notes: Sequence[str] = (),
) -> Result:
    match = OffMatch(code=p.code, name=p.name, brand=p.brand, countries=p.countries, url=p.url)
    serving = _off_serving(p)
    notes = list(notes)
    if p.ingredients:
        items = await classify_ingredients(ts, p.ingredients, cache, serving)
        if not p.english:
            notes.append(
                "The ingredient list isn't in English, so some sugars may not match the BU table by name. "
                "Those were judged by the AI model."
            )
    else:
        # Judged like a USDA product without its ingredient list: the label's total sugars count as measured,
        # and the AI estimates the rest. Without a sugar figure, nothing confirms it's OK, so it's Caution at best.
        # Rounded as USDA stores it; Open Food Facts converts from the serving, so it has "6.66666666666667".
        figures = {"Total Sugars": p.sugars_100g, "Sugars, added": p.added_sugars_100g}
        nutrients = {k: round(v, 2) for k, v in figures.items() if v is not None}
        items, measured = measured_sugars(nutrients, None)
        if serving is not None:
            # The serving line already says what the label's total sugars are under.
            items = [i for i in items if not i.name.startswith("Total sugars: 0 g")]
        name = p.name + (f" ({p.brand})" if p.brand else "")
        items += await _estimate(ts, name, [s for s in SUGAR_ORDER if s not in measured])
        items += unidentified_sugars(nutrients, None, measured, items)
        items += added_sugars(nutrients, serving)
        items = [i.model_copy(update={"basis": "off", "url": p.url}) if i.basis == "fdc" else i for i in items]
        # The other notes are about the ingredient list, which this product doesn't have.
        notes = [
            (
                "Open Food Facts has this product but no ingredient list, so this is judged from its nutrition "
                "label and name. Check the ingredients on the package."
                if p.sugars_100g is not None
                else "Open Food Facts has this product but no ingredient list or sugar figure, so this is an "
                "estimate from its name. Check the label."
            )
        ]
    return summarize(
        items,
        off_product=match,
        ingredients_text=p.ingredients,
        serving=serving,
        alternatives=list(alternatives),
        notes=notes,
    )


# ---------------------------------------------------------------- label photos

# Common whole-food sources that aren't in the BU table: (label wording, sugars).
LABEL_FOODS: list[tuple[str, list[Sugar]]] = [
    ("apple, apple juice, or apple puree", ["fructose", "sorbitol"]),
    ("pear or pear juice", ["fructose", "sorbitol"]),
    ("grape or grape juice", ["fructose"]),
    ("raisins", ["fructose"]),
    ("dates", ["fructose", "sucrose"]),
    ("figs", ["fructose"]),
    ("prunes or plums", ["fructose", "sorbitol"]),
    ("cherries", ["fructose", "sorbitol"]),
    ("peaches or apricots", ["fructose", "sorbitol"]),
    ("strawberries, raspberries, blueberries, or cranberries", ["fructose"]),
    ("orange, lemon, or lime juice", ["fructose", "sucrose"]),
    ("pineapple, mango, or banana", ["fructose", "sucrose"]),
    ("tomato, tomato paste, or tomato concentrate", ["fructose"]),
    ("onion or onion powder", ["fructose"]),
    ("carrots", ["fructose", "sucrose"]),
    ("peas", ["fructose", "sucrose"]),
    ("sweet potatoes", ["fructose", "sucrose"]),
    ("beets", ["sucrose"]),
    ("chocolate", ["sucrose"]),
]
FOUND_MIN = 0.5
# The measured food with the most sugar among the forms a label's wording covers, for weighing one in the
# "2% or less" section. Others have no measured powder, which could have far more, so they aren't weighed.
LABEL_MOST = {
    "raisins": "Raisin",
    "dates": "Date, dried",
    "tomato, tomato paste, or tomato concentrate": "Tomato, sundried",
    "onion or onion powder": "Onion, mature, brown skinned, peeled, fresh, fried, no added fat",
    "chocolate": "Cocoa or chocolate powder, for beverages, with sugar",
}
SECTION_QUESTION = Noul(
    instructions="Does the ingredient list in `label` have a statement such as 'contains 2% or less of', 'less than 2% "
    "of the following' or '2% or less of each', giving a limit of 2% or lower?"
)


def _section_question(names: str) -> Choice:
    return Choice(
        instructions=f"Where in the ingredient list in `label` is {names}, relative to the '2% or less' (or 'less than "
        "2%') statement?",
        criteria={
            "after": "Only after the statement, among the ingredients it introduces.",
            "before": "Before the statement, or both before and after it.",
            "unsure": "It isn't in the list, or its place can't be read.",
        },
    )


def _printed_names(e: SugarEntry) -> list[str]:
    """How an entry might be printed on a label, e.g. "Castor/Caster Sugar" -> castor sugar, caster sugar."""
    names = [n for n in e.names if "/" not in n and "(" not in n]
    if "/" in e.name:
        first, rest = e.name.split("/", 1)
        names += [f"{first} {rest.split(' ', 1)[1]}", rest]
    if "(" in e.name:
        names.append(e.name.split(" (")[0])
    return list(dict.fromkeys(n.lower() for n in names))[:5]


COMMON_NAMES = {
    "cane sugar",
    "brown sugar",
    "high fructose corn syrup",
    "glucose syrup",
    "corn syrup solids",
    "sugar alcohol",
}


def _longer_names(entry: SugarEntry) -> list[str]:
    """BU names that contain this entry's primary name, e.g. "cane sugar" for "sugar"."""
    mine = sugars.norm(_printed_names(entry)[0])
    longer = {
        n
        for e in TABLE
        if e is not entry
        for n in _printed_names(e)
        if mine != sugars.norm(n) and mine in sugars.norm(n)
    }
    return sorted(longer, key=lambda n: (n not in COMMON_NAMES, len(n)))[:3]


def _label_question(names: Sequence[str]) -> Noul:
    return Noul(instructions=f"Is {' or '.join(repr(n) for n in names)} one of the ingredients listed in `label`?")


def _overlap_question(name: str, longer: Sequence[str]) -> Choice:
    """Jev handles "is X there?" well but not "X, unless only inside Y", so the distinction gets its own question."""
    return Choice(
        instructions=f"How does '{name}' appear in the ingredient list in `label`?",
        criteria={
            "own": f"'{name}' is listed as an ingredient by itself.",
            "part_of_longer": f"'{name}' only appears as part of a longer ingredient name, such as "
            + " or ".join(f"'{x}'" for x in longer)
            + ".",
            "absent": f"The words '{name}' don't appear in the ingredient list.",
        },
    )


def _split_names(names: str) -> list[str]:
    return [n for n in re.split(r",\s*(?:or\s+)?|\s+or\s+", names) if n]


def _label_name(names: str) -> str:
    """ "onion or onion powder" -> "Onion"."""
    return names.split(",")[0].split(" or ")[0].capitalize()


def _label_most(names: str) -> foods.Food:
    return max((f for f in foods._all() if f.name == LABEL_MOST[names]), key=foods.load)


def _food_question(names: str) -> Noul:
    return Noul(
        instructions=f"Does the ingredient list in `label` include {names}, in any form (fresh, dried, juice, "
        "concentrate, puree or powder)?"
    )


def _catch_all(kind: str, known: Sequence[str]) -> Noul:
    return Noul(instructions=f"Does the ingredient list in `label` include {kind} other than " + ", ".join(known) + "?")


SUGAR_ALCOHOLS = ["sorbitol", "mannitol", "xylitol", "maltitol", "lactitol", "erythritol", "isomalt"]
SYRUPS = sorted({n for e in TABLE for n in _printed_names(e) if "syrup" in n}, key=len)
FRUITS = [n for names, _ in LABEL_FOODS[:13] for n in _split_names(names)]  # through tomato
LABEL_CATCH_ALL: list[tuple[str, Noul]] = [
    ("A fruit ingredient", _catch_all("a fruit, fruit juice, fruit puree, or dried fruit", FRUITS)),
    ("A syrup", _catch_all("an ingredient with the word 'syrup' in its name", SYRUPS)),
    ("A sugar alcohol", _catch_all("a sugar alcohol (an ingredient whose name ends in '-itol')", SUGAR_ALCOHOLS)),
]


async def check_image(ts: AsyncTypeSafeClient, data: bytes, avoid: Sequence[str] = ()) -> Result:
    """`avoid` adds a question per term the person avoids, since Jev only reports what it's asked about."""
    questions: dict[str, Noul | Choice] = {
        "has_ingredients": Noul(instructions="Does `label` show a food product's ingredient list?"),
        "legible": Noul(instructions="Is the ingredient text in `label` sharp and readable?"),
        "has_panel": Noul(instructions="Does `label` show a Nutrition Facts panel?"),
        "two_percent": SECTION_QUESTION,
        "zero_sugar": Noul(instructions="Does the Nutrition Facts panel in `label` show Total Sugars of 0 g?"),
    }
    for i, e in enumerate(TABLE):
        if e.status == "tolerated":
            continue  # can't change the verdict
        questions[f"bu{i}"] = _label_question(_printed_names(e))
        if longer := _longer_names(e):
            questions[f"bu{i}_alone"] = _overlap_question(_printed_names(e)[0], longer)
    for i, (names, _) in enumerate(LABEL_FOODS):
        questions[f"food{i}"] = _food_question(names)
    for i, (_, q) in enumerate(LABEL_CATCH_ALL):
        questions[f"other{i}"] = q
    for i, term in enumerate(avoid):
        questions[f"avoid{i}"] = Noul(
            instructions=f"Is '{term}' one of the ingredients listed in `label`, or part of an ingredient's name?"
        )

    r = await ts.system_one(state={"label": Image(data)}, questions=questions, extra_headers=IMAGES_HEADER)
    yes = {k: a.noul >= FOUND_MIN for k, a in r.nouls.items()}
    for k, a in r.choices.items():
        yes[k.removesuffix("_alone")] &= a.choice == "own"

    if not yes["has_ingredients"]:
        if yes["has_panel"]:
            note = "Sugar alcohols such as sorbitol aren't counted in Total Sugars."
            if yes["zero_sugar"]:
                return summarize(
                    [],
                    verdict="caution",
                    notes=[
                        "The Nutrition Facts panel shows 0 g total sugars, but there's no ingredient list in the photo.",
                        note,
                        "Take a photo of the ingredient list to be sure.",
                    ],
                )
            return summarize(
                [],
                verdict="caution",
                notes=[
                    "This photo shows a Nutrition Facts panel but no ingredient list.",
                    "Take a photo of the ingredient list to see which sugars are in it.",
                ],
            )
        raise NotAFood(
            "Couldn't find an ingredient list in that photo. Try a closer, well-lit shot of the ingredients."
        )

    # Which of the ingredients with a known most are in the "2% or less" section. Only a sure answer counts,
    # since it can turn Avoid into OK.
    ask = {f"bu{i}": repr(_printed_names(e)[0]) for i, e in enumerate(TABLE) if e.max_grams and yes.get(f"bu{i}")}
    ask |= {f"food{i}": names for i, (names, _) in enumerate(LABEL_FOODS) if names in LABEL_MOST and yes[f"food{i}"]}
    minor: set[str] = set()
    if ask and r.nouls["two_percent"].noul >= SAFE_MIN and r.nouls["legible"].noul >= FOUND_MIN:
        places = await ts.system_one(
            state={"label": Image(data)},
            questions={k: _section_question(names) for k, names in ask.items()},
            extra_headers=IMAGES_HEADER,
        )
        minor = {k for k, a in places.choices.items() if a.probabilities.get("after", 0) >= SAFE_MIN}

    def part(name: str) -> ing.Ingredient:
        return ing.Ingredient(name, 0.02, 'in the "2% or less" part')

    items = [
        _bounded_item(e, part(e.name.split(" (")[0]), None).model_copy(update={"basis": "label"})
        if f"bu{i}" in minor
        else _bu_item(e, e.name.split(" (")[0], basis="label")
        for i, e in enumerate(TABLE)
        if yes.get(f"bu{i}")
    ]
    items += [
        Item(name=term, status="not_tolerated", basis="label", avoided_by=term, reason="Listed on the label.")
        for i, term in enumerate(avoid)
        if yes[f"avoid{i}"]
    ]
    items += [
        _measured_item(part(_label_name(names)), _label_most(names))
        if f"food{i}" in minor
        else Item(
            name=_label_name(names),
            status="not_tolerated",
            sugars=s,
            basis="label",
            reason=f"Listed on the label: {names}. Not in the BU table, but it naturally contains {' and '.join(s)}.",
        )
        for i, (names, s) in enumerate(LABEL_FOODS)
        if yes[f"food{i}"]
    ]
    items += [
        Item(
            name=title,
            status="caution",
            basis="label",
            reason=f"{title} on the label isn't in the BU table and may contain fructose, sucrose, or sorbitol.",
        )
        for i, (title, _) in enumerate(LABEL_CATCH_ALL)
        if yes[f"other{i}"]
    ]
    notes = [] if yes["legible"] else ["The text in this photo is hard to read, so some ingredients may be missed."]
    return summarize(items, notes=notes)


# ---------------------------------------------------------------- verdict


def _effective(i: Item) -> str:
    return "not_tolerated" if i.avoided_by else i.status


def summarize(items: list[Item], verdict: Verdict | None = None, load: Load | None = None, **kw: Any) -> Result:
    """The verdict is the worst of the items and the product's fructose load. Items keep their order,
    which for an ingredient list is the label's, except that lines your Settings add come first.

    Items weighed into the load (`trace`) count through it, not one by one: each is Caution for having
    the sugar, but the product is OK when all of them together are under the limit."""
    counted = [i for i in items if i.avoided_by or not i.allowed_by]
    found = [s for s in SUGAR_ORDER if any(s in i.sugars and _effective(i) == "not_tolerated" for i in counted)]
    if load is not None and load.status == "not_tolerated":
        found = [s for s in SUGAR_ORDER if s in found or s in load.sugars]
    avoided = list(dict.fromkeys(i.avoided_by for i in items if i.avoided_by))
    statuses = [_effective(i) for i in counted if not (i.trace and load)] + ([load.status] if load else [])
    if verdict is None:
        verdict = "avoid" if "not_tolerated" in statuses else "caution" if "caution" in statuses else "ok"
    if verdict == "avoid":
        if found:
            headline = f"Contains {_join(found)}"
        elif avoided:
            headline = f"Contains {_join([_midsentence(t) for t in avoided[:3]])}, which you avoid"
        else:
            headline = "Contains sugars not tolerated with HFI"
    elif verdict == "caution":
        cautions = [i for i in counted if i.status == "caution"]
        small = load is not None and load.status == "caution"
        if (cautions or small) and all(i.trace for i in cautions):
            load_sugars = load.sugars if load is not None and small else []
            found = [s for s in SUGAR_ORDER if any(s in i.sugars for i in cautions) or s in load_sugars]
            headline = f"Small amounts of {_join(found)}"
        else:
            headline = "Unclear: may contain fructose, sucrose, or sorbitol"
    elif load is not None and load.with_allowed is not None and load.with_allowed.status != "tolerated":
        headline = "OK with your allowed foods"
    elif low := [
        s
        for s in SUGAR_ORDER
        if any(i.trace and s in i.sugars for i in counted) or load and load.grams and s in load.sugars
    ]:
        headline = f"Very low in {_join(low)}"
    elif len(counted) < len(items) and any(i.status != "tolerated" for i in items):
        headline = "OK with your allowed foods"
    else:
        headline = "No fructose, sucrose, or sorbitol found"
    items = sorted(items, key=lambda i: i.basis != "settings")
    return Result(verdict=verdict, headline=headline, sugars=found, items=items, load=load, **kw)


def _midsentence(term: str) -> str:
    """ "Natural flavor" -> "natural flavor", but "MSG" stays "MSG"."""
    first = term.split()[0]
    return term if first.isupper() and len(first) > 1 else term[:1].lower() + term[1:]


def _join(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]
