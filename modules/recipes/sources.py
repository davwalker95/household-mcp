"""Recipe sources. Each returns plain recipe dicts; none of them ranks anything (Claude does that in chat).

To add or remove a source, edit SOURCES. Check its terms first: most recipe sites (Allrecipes, Serious Eats,
Skinnytaste, Budget Bytes, Well Plated, NYT Cooking...) forbid scraping or AI use, and Reddit needs approval.

Storage rules that shape this module:
  - Spoonacular: only the recipe id, title and image URL may be stored. Everything else, including anything derived
    from it, is fetched again when needed. Never cache its responses, not even in memory.
  - TheMealDB: content from the official API may be copied, so full recipes are cached.
"""
import asyncio
import random
import re
import time

import httpx

import config
from . import store

SOURCES: list[dict] = [
    {"name": "spoonacular", "enabled": True, "count": 16},
    # TheMealDB has no cook time, servings or nutrition, so it is a supplement.
    {"name": "themealdb", "enabled": True, "count": 6,
     "filters": [("i", "chicken_thighs"), ("c", "Chicken"), ("c", "Seafood"), ("c", "Beef"), ("c", "Pork")]},
]

SPOON_BASE = "https://api.spoonacular.com/recipes"
SPOON_PAGE = 40
SPOON_MAX_PAGES = 3
SPOON_MIN_GAP = 1.05  # free plan: 1 request per second
MEALDB_BASE = "https://www.themealdb.com/api/json/v1/1"


class SourceError(Exception):
    """Message is safe to show: it never contains the request URL or key."""


async def _get(client: httpx.AsyncClient, url: str, params: dict, headers: dict | None = None):
    try:
        r = await client.get(url, params=params, headers=headers)
    except httpx.HTTPError as e:
        raise SourceError(f"request failed ({type(e).__name__})") from None
    if r.status_code == 401:
        raise SourceError("API key rejected")
    if r.status_code == 402:
        raise SourceError("daily free quota used up (resets at midnight UTC)")
    if r.status_code != 200:
        raise SourceError(f"HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise SourceError("unreadable response") from None


def _web_url(u) -> str | None:
    return u if isinstance(u, str) and u.startswith(("https://", "http://")) else None


class Spoonacular:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def _call(self, client, path: str, params: dict):
        if not config.SPOONACULAR_API_KEY:
            raise SourceError("SPOONACULAR_API_KEY is not set")
        async with self._lock:
            await asyncio.sleep(max(0.0, self._last + SPOON_MIN_GAP - time.monotonic()))
            try:
                return await _get(client, f"{SPOON_BASE}/{path}", params, {"x-api-key": config.SPOONACULAR_API_KEY})
            finally:
                self._last = time.monotonic()

    async def find(self, client, filters: dict, exclude: set[str], count: int, seed: str) -> list[dict]:
        """The most popular main courses matching the filters that aren't in exclude."""
        params = {"type": "main course", "instructionsRequired": "true", "addRecipeInformation": "true",
                  "addRecipeInstructions": "true", "addRecipeNutrition": "true", "fillIngredients": "true",
                  "sort": "popularity", "sortDirection": "desc", "number": SPOON_PAGE}
        for ours, theirs in (("query", "query"), ("include_ingredients", "includeIngredients"),
                             ("exclude_ingredients", "excludeIngredients"), ("max_minutes", "maxReadyTime"),
                             ("min_protein_g", "minProtein")):
            if filters.get(ours):
                params[theirs] = filters[ours]
        out: list[dict] = []
        for page in range(SPOON_MAX_PAGES):
            data = await self._call(client, "complexSearch", {**params, "offset": page * SPOON_PAGE})
            results = data.get("results") or []
            out += [r for r in map(self.parse, results) if r["id"] not in exclude]
            if len(out) >= count or len(results) < SPOON_PAGE:
                break
        return out[:count]

    async def details(self, client, ids: list[str]) -> list[dict]:
        data = await self._call(client, "informationBulk",
                                {"ids": ",".join(i.split(":", 1)[1] for i in ids), "includeNutrition": "true"})
        return [self.parse(r) for r in data]

    @staticmethod
    def parse(r: dict) -> dict:
        nutrients = {n.get("name"): n.get("amount") for n in (r.get("nutrition") or {}).get("nutrients") or []}
        ingredients = []
        for i in r.get("extendedIngredients") or []:
            us = (i.get("measures") or {}).get("us") or {}
            amount, unit = us.get("amount", i.get("amount")), us.get("unitShort") or i.get("unit") or ""
            qty = f"{round(amount, 2):g} {unit}".strip() if isinstance(amount, (int, float)) else ""
            ingredients.append({"name": i.get("nameClean") or i.get("name") or "", "quantity": qty,
                                "original": i.get("original")})
        steps = [s["step"].strip() for block in r.get("analyzedInstructions") or []
                 for s in block.get("steps") or [] if s.get("step")]

        def minutes(k):
            v = r.get(k)
            return v if isinstance(v, (int, float)) and v > 0 else None

        def rounded(k):
            return round(nutrients[k]) if nutrients.get(k) is not None else None

        return {"id": f"spoonacular:{r['id']}", "title": r.get("title") or "Untitled",
                "image": _web_url(r.get("image")),
                "source_url": _web_url(r.get("sourceUrl")) or _web_url(r.get("spoonacularSourceUrl")),
                "credit": r.get("sourceName") or r.get("creditsText"), "total_minutes": minutes("readyInMinutes"),
                "prep_minutes": minutes("preparationMinutes"), "servings": r.get("servings"),
                "protein_g_per_serving": rounded("Protein"), "calories_per_serving": rounded("Calories"),
                "popularity_likes": r.get("aggregateLikes"), "ingredients": ingredients, "steps": steps}


class TheMealDB:
    def __init__(self, cfg: dict):
        self.cfg = cfg

    async def find(self, client, filters: dict, exclude: set[str], count: int, seed: str) -> list[dict]:
        """A weekly rotation from the configured categories. Only the ingredient/name filters apply here: the API
        has no time or nutrition data to filter on."""
        if filters.get("include_ingredients"):
            calls = [("filter.php", {"i": x.strip().replace(" ", "_")})
                     for x in filters["include_ingredients"].split(",") if x.strip()]
        elif filters.get("query"):
            calls = [("search.php", {"s": filters["query"]})]
        else:
            calls = [("filter.php", {k: v}) for k, v in self.cfg["filters"]]
        rng = random.Random(seed)
        pools = []
        for path, params in calls:
            data = await _get(client, f"{MEALDB_BASE}/{path}", params)
            pool = [m["idMeal"] for m in data.get("meals") or []]
            rng.shuffle(pool)
            pools.append(pool)
        banned = [x.strip().lower() for x in (filters.get("exclude_ingredients") or "").split(",") if x.strip()]
        out, seen, looked_up = [], set(), 0
        while any(pools) and len(out) < count and looked_up < count * 3:  # take turns so categories stay mixed
            for pool in pools:
                while pool and (f"themealdb:{pool[-1]}" in exclude or pool[-1] in seen):
                    pool.pop()
                if not pool or len(out) >= count:
                    continue
                meal = pool.pop()
                seen.add(meal)
                looked_up += 1
                for r in await self.details(client, [f"themealdb:{meal}"]):
                    names = " ".join(i["name"].lower() for i in r["ingredients"])
                    if not any(b in names for b in banned):
                        out.append(r)
        return out

    async def details(self, client, ids: list[str]) -> list[dict]:
        out = []
        for rid in ids:
            r = store.cached_recipe(rid)
            if not r:
                data = await _get(client, f"{MEALDB_BASE}/lookup.php", {"i": rid.split(":", 1)[1]})
                meals = data.get("meals")
                if not isinstance(meals, list) or not meals:
                    continue
                r = self.parse(meals[0])
                store.cache_recipe(rid, r)
            out.append(r)
        return out

    @staticmethod
    def parse(m: dict) -> dict:
        ingredients = []
        for n in range(1, 21):
            name = (m.get(f"strIngredient{n}") or "").strip()
            if name:
                qty = (m.get(f"strMeasure{n}") or "").strip()
                ingredients.append({"name": name, "quantity": qty, "original": f"{qty} {name}".strip()})
        steps = []
        for line in re.split(r"[\r\n]+", m.get("strInstructions") or ""):
            line = line.strip()
            if re.match(r"(?i)watch after ad", line):  # leftover page furniture; nothing after it is the recipe
                break
            if line and not re.fullmatch(r"(?i)(step\s*)?\d+[.:)]?", line):
                steps.append(line)
        return {"id": f"themealdb:{m['idMeal']}", "title": m.get("strMeal") or "Untitled",
                "image": _web_url(m.get("strMealThumb")),
                "source_url": _web_url(m.get("strSource")) or f"https://www.themealdb.com/meal/{m['idMeal']}",
                "credit": "TheMealDB", "total_minutes": None, "prep_minutes": None, "servings": None,
                "protein_g_per_serving": None, "calories_per_serving": None, "popularity_likes": None,
                "ingredients": ingredients, "steps": steps}


KINDS = {"spoonacular": Spoonacular, "themealdb": TheMealDB}


def build() -> dict:
    """The sources in use. Spoonacular is optional: without a key it's left out."""
    return {c["name"]: KINDS[c["name"]](c) for c in SOURCES
            if c["enabled"] and (c["name"] != "spoonacular" or config.SPOONACULAR_API_KEY)}
