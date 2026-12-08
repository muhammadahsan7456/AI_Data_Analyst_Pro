"""
AI Data Analyst Pro - Schema-driven metric (numeric) and grouping (categorical) column
resolution, plus generic numeric comparison parsing.

Why this exists: the query planner used to decide "which numeric column does 'total X'
mean" and "which categorical column does 'top N Y' mean" using two narrow hardcoded
keyword whitelists - e.g. numeric candidates were only columns whose NAME contained one
of ["cod","val","amount","price","cost","weight","total","pieces","quantity"], and
grouping candidates only columns matching
["destination","origin","status","city","country","company","category","type","state"].

A column like "Revenue" or "SalesRep" matches neither list, so "total revenue" silently
summed whatever OTHER numeric column happened to be first in the table, and "top 3 sales
reps by revenue" silently grouped by the "Revenue" column itself (since it's the only
column name literally present in the question) instead of by SalesRep. Both failures
produce a confident, wrong-looking-plausible number - worse than an error.

This module resolves both kinds of column against the dataset's REAL schema (numeric
columns from actual pandas dtype detection, categorical columns from actual value
cardinality - both already computed by ai/schema_intelligence.py) instead of a fixed list
of English words, so it works for whatever columns a user's dataset happens to have.
"""

import re
import difflib

# Common, dataset-agnostic English words for "the kind of number being asked about".
# These are generic business/analytics vocabulary - not specific data VALUES (those come
# from value_matcher.py) - so keeping this list broad costs nothing and only helps: it is
# consulted only when the column's own name isn't already mentioned in the question.
_METRIC_SYNONYMS = {
    "revenue": ["revenue", "sales", "turnover", "income"],
    "sales": ["sales", "revenue", "turnover"],
    # "price" is deliberately not an amount/value synonym any more: a per-unit price is
    # not the amount of an order, and it used to win "total amount" on any table that
    # had both a Unit_Price and a Total/Revenue column.
    "amount": ["amount", "amt", "value", "cod", "cod_value", "cash", "cash_received", "revenue", "sales", "total", "rupees"],
    "value": ["value", "amount", "cod", "cod_value", "worth", "revenue", "sales"],
    "cod": ["cod", "cod_value", "cod_amount", "amount", "cash", "cash_received", "collection"],
    "price": ["price", "rate", "unitprice"],
    "cost": ["cost", "cogs", "expense", "expenses"],
    "quantity": ["quantity", "qty", "units", "pieces", "items"],
    "pieces": ["pieces", "piece", "pcs", "quantity", "qty", "items", "units"],
    "profit": ["profit", "margin", "earning"],
    "margin": ["margin", "profit"],
    "discount": ["discount", "rebate"],
    "salary": ["salary", "wage", "pay", "income"],
    "score": ["score", "rating", "grade"],
    "rating": ["rating", "score"],
    "weight": ["weight", "mass", "kg", "grams"],
    "duration": ["duration", "hours", "minutes"],
    "balance": ["balance", "due", "outstanding"],
    "tax": ["tax", "vat", "gst"],
    "fee": ["fee", "charge"],
    "spend": ["spend", "spending", "expense", "cost"],
    "budget": ["budget", "allocation"],
}


def is_id_like_column(col: str) -> bool:
    """
    True for a column that identifies a row rather than measuring something about it.

    Deliberately checks the ORIGINAL casing for a capital "ID" suffix (OrderID,
    CustomerID, UserID - the overwhelmingly common convention for identifier columns) so
    it does not also catch ordinary words that merely end in the letters "i" and "d",
    such as "Paid" or "Valid".
    """
    cl = col.lower().strip()
    if cl in ("recordid", "index", "sr", "s.no", "sno", "id", "guid", "uuid", "rowid"):
        return True
    if cl.endswith("_id") or col.endswith("ID"):
        return True
    return False


def get_real_numeric_columns(schema_intel: dict) -> list:
    """The dataset's actual numeric columns (by dtype), minus row identifiers."""
    return [c for c in (schema_intel.get("numeric_columns") or []) if not is_id_like_column(c)]


def get_real_categorical_columns(schema_intel: dict) -> list:
    """The dataset's actual categorical columns (by real value cardinality) plus non-ID text columns."""
    cats = list((schema_intel.get("categorical_columns") or {}).keys())
    # Also include text columns that are not identifiers, since columns like Destination,
    # City, Company, Product, SalesRep, etc. are frequently grouped by.
    text_cols = [c for c in (schema_intel.get("text_columns") or []) if not is_id_like_column(c)]
    for c in text_cols:
        if c not in cats:
            cats.append(c)
    return cats


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _singularize(s: str) -> str:
    """Cheap English singularisation - just enough to match "cities"->"city",
    "categories"->"category", "statuses"->"status", "channels"->"channel"."""
    if s.endswith("ies") and len(s) > 4:
        return s[:-3] + "y"
    if s.endswith("es") and len(s) > 4 and s[-3] in "sxzh":
        return s[:-2]
    if s.endswith("s") and not s.endswith("ss") and len(s) > 3:
        return s[:-1]
    return s


# Words that say HOW to aggregate or what currency/unit a number is in, but not WHICH
# column is meant. "total revenue" must be decided by "revenue", never by "total".
_NON_EVIDENCE_WORDS = {
    "total", "sum", "average", "avg", "mean", "median", "max", "maximum", "min", "minimum",
    "overall", "net", "the", "of", "per", "by", "and", "for", "in", "what", "is", "are",
    "how", "much", "many", "which", "show", "list", "give", "me", "top", "highest", "lowest",
    "most", "least", "best", "worst", "pkr", "usd", "gbp", "eur", "inr", "aed", "sar", "rs",
    "rupees", "dollars", "amt", "num", "no", "count", "number", "all", "each",
}

# Phrases whose meaning is a specific metric even though no word of them names it.
_PHRASE_ALIASES = [
    (r"\b(?:average\s+)?order\s+(?:values?|amounts?|totals?)\b|\baov\b|\bbasket\s+size\b|\bticket\s+size\b", " revenue "),
    (r"\bbest[\s-]+sell(?:ing|er|ers)\b|\bsold\b|\bselling\b", " quantity "),
    (r"\bspend(?:s|ing)?\b|\bspent\b", " revenue "),
]


def _col_tokens(col: str) -> list:
    """Words of a column name: Total_Revenue_PKR -> [total, revenue, pkr];
    UnitPrice -> [unit, price]."""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(col))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def resolve_metric_column(q_lower: str, numeric_cols: list):
    """
    Which numeric column is "total X" / "average X" / "X over N" talking about?

    Returns (column_name_or_None, matched_by_exact_name: bool). The exact-name match is
    tried first and always wins over the synonym table, so a dataset that happens to name
    its column "Revenue" is matched on the literal word "revenue" before any synonym logic
    runs at all - the synonym table only helps when the user's word and the column's name
    genuinely differ (e.g. asking for "sales" when the column is named "Revenue").
    """
    if not numeric_cols:
        return None, False

    for col in sorted(numeric_cols, key=len, reverse=True):
        col_l = col.lower()
        for variant in {col_l, col_l.replace("_", " ")}:
            if len(variant) >= 3 and re.search(r"\b" + re.escape(variant) + r"\b", q_lower):
                return col, True
        # Loose containment for compound names ("unitprice" inside "unit price paid")
        col_norm = _norm(col)
        if len(col_norm) >= 5 and col_norm in _norm(q_lower):
            return col, True

    # Score every numeric column by how well its OWN name words match the question's
    # content words, and only then by the synonym table. The previous version walked the
    # question left to right and returned the first column any synonym bucket reached, so
    # the generic word "total" (listed under "amount") fired before "revenue" was ever
    # looked at: "total revenue" summed Unit_Price_PKR (it contains "price"/"pkr") instead
    # of Total_Revenue_PKR. Aggregation words and currency/unit suffixes are not evidence
    # of WHICH column is meant, so they are ignored here; a column literally named after
    # them is still caught by the exact-name pass above.
    # A snake_case token like "shipping_cost" names one SPECIFIC field. If the exact-name
    # match above already failed to find a real column for it, that specific field simply
    # isn't in this dataset - so its words are excluded from the loose fallback below.
    locked_words = set()
    for compound in re.findall(r"\b[a-z]+_[a-z_]+\b", q_lower):
        locked_words.update(compound.split("_"))

    q_norm_text = q_lower
    for pat, rep in _PHRASE_ALIASES:
        q_norm_text = re.sub(pat, rep, q_norm_text)
    q_words = [w for w in re.findall(r"[a-z]+", q_norm_text)
               if w not in locked_words and w not in _NON_EVIDENCE_WORDS]
    q_forms = set()
    for w in q_words:
        q_forms.update({w, _singularize(w)})

    best_col, best_score = None, 0.0
    for col in numeric_cols:
        tokens = [t for t in _col_tokens(col) if t not in _NON_EVIDENCE_WORDS]
        token_forms = set(tokens) | {_singularize(t) for t in tokens}
        score = 0.0
        # direct hits on the column's own words weigh most
        score += 3.0 * len(token_forms & q_forms) / max(1, len(set(tokens)) ** 0.5)
        # synonym hits: a question word whose bucket names one of the column's words
        for w in q_forms:
            for key, syns in _METRIC_SYNONYMS.items():
                if w == key or w in syns:
                    if any(syn in tok or tok == syn for syn in syns for tok in tokens):
                        score += 1.0 if w == key else 0.75
                        break
        if score > best_score + 1e-9:
            best_col, best_score = col, score
    if best_col is not None and best_score > 0:
        return best_col, False

    q_words = [w for w in re.findall(r"[a-z]+", q_lower) if w not in locked_words]

    # A non-technical user's typo ("revenu" for "Revenue") should still resolve - tried
    # last, and only against real column names (not the synonym table, to avoid a typo
    # accidentally drifting onto an unrelated bucket) with a conservative cutoff.
    col_names_lower = [c.lower() for c in numeric_cols]
    for w in q_words:
        if len(w) < 4:
            continue
        close = difflib.get_close_matches(w, col_names_lower, n=1, cutoff=0.8)
        if close:
            return numeric_cols[col_names_lower.index(close[0])], True

    return None, False


_ENTITY_SUFFIXES = {"name", "title", "label", "desc", "description"}
_PROPERTY_SUFFIXES = {"category", "type", "group", "class", "code", "id", "no", "number", "status", "size", "brand"}
# Words that look like column words but are almost never the thing to group by when they
# appear on their own in a question.
_GROUP_STOPWORDS = {"order", "orders", "record", "records", "row", "rows", "data", "total", "date",
                    "the", "and", "for", "with", "from", "which", "what", "how", "many", "much",
                    "show", "list", "number", "count", "value", "amount", "price", "unit", "units"}


def resolve_groupby_column(q_lower: str, categorical_cols: list, exclude: str = None):
    """
    Which categorical column should a ranking/grouping/comparison question group by?

    Three patterns, tried in this order because natural language is ambiguous about
    which side of "by" is the group key:

      "top N <entity> BY <metric>"   - the entity (what's being ranked) is BEFORE "by";
                                        the word after "by" is the SORT metric, not the
                                        group column. ("top 3 sales reps by revenue"
                                        groups by SalesRep, not by Revenue.)
      "group by <X>" / "per <X>" /
      "for each <X>" / "<agg> by <X>" - X, right after "by"/"per", IS the group key.
                                        ("revenue by city", "count by product")
      bare mention of the column name  - "which city has the highest revenue"
    """
    candidates = [c for c in categorical_cols if c != exclude]
    if not candidates:
        return None

    def _token_hit(word, head_only=False):
        """Columns that one of whose own words IS this word (singular/plural tolerant):
        "city"/"cities" -> Customer_City, "products" -> Product_Name / Product_Category.
        When several columns share the word, prefer the one that names the entity itself
        (Product_Name) over a property of it (Product_Category), and the column where the
        word is the head noun (last word) over one where it is only a qualifier."""
        w = _singularize(_norm(word))
        if len(w) < 3:
            return None
        hits = []
        for col in candidates:
            toks = [_singularize(t) for t in _col_tokens(col)]
            if w in toks:
                pos = toks.index(w)
                rest = [t for i, t in enumerate(toks) if i != pos]
                is_head = pos == len(toks) - 1 or (rest and all(t in _ENTITY_SUFFIXES for t in toks[pos + 1:]))
                if head_only and not is_head:
                    continue
                score = 0
                if pos == len(toks) - 1:
                    score += 2                      # head noun: Customer_City for "city"
                if rest and all(t in _ENTITY_SUFFIXES for t in rest):
                    score += 3                      # Product_Name for "product"
                if any(t in _PROPERTY_SUFFIXES for t in rest):
                    score -= 1                      # Product_Category is a property
                hits.append((score, -len(col), col))
        if not hits:
            return None
        hits.sort(reverse=True)
        return hits[0][2]

    def match_phrase(phrase):
        phrase_norm = _norm(phrase)
        if not phrase_norm:
            return None
        phrase_sing = _singularize(phrase_norm)
        for col in sorted(candidates, key=lambda c: -len(c)):
            col_norm = _norm(col)
            if col_norm and (col_norm == phrase_norm
                             or _singularize(col_norm) == phrase_sing):
                return col
        # word-level first: "products" is one of Product_Name's / Product_Category's own
        # words, and _token_hit knows to prefer the entity (Product_Name) over a property
        words = re.findall(r"[a-z0-9]+", phrase.lower())
        if len(words) == 1:
            hit = _token_hit(words[0])
            if hit:
                return hit
        for col in sorted(candidates, key=lambda c: -len(c)):
            col_norm = _norm(col)
            if len(col_norm) >= 4 and (col_norm in phrase_norm or phrase_norm in col_norm
                                       or (len(phrase_sing) >= 4 and phrase_sing in col_norm)):
                return col
        for word in words:
            hit = _token_hit(word)
            if hit:
                return hit
        return None

    m = re.search(r"\b(?:top|highest|lowest|most|best|worst)\b\s*\d*\s*"
                  r"([a-z][a-z0-9_ ]{2,30}?)\s+by\b", q_lower)
    if m:
        hit = match_phrase(m.group(1))
        if hit:
            return hit

    m = re.search(r"\b(?:group(?:ed)?\s+by|per|for each|by)\s+([a-z][a-z0-9_ ]{1,30})", q_lower)
    if m:
        hit = match_phrase(m.group(1))
        if hit:
            return hit

    for col in sorted(candidates, key=lambda c: -len(c)):
        col_l = col.lower()
        for variant in {col_l, col_l.replace("_", " ")}:
            if len(variant) >= 3 and re.search(r"\b" + re.escape(variant) + r"\b", q_lower):
                return col
        col_norm = _norm(col)
        q_norm = _norm(q_lower)
        if len(col_norm) >= 5 and (col_norm in q_norm or _singularize(col_norm) in q_norm):
            return col

    # Head-noun mention: "which city has the highest revenue" names Customer_City by its
    # last word. Without this the planner found no group column and returned the 10
    # highest individual ROWS instead of the city with the highest total.
    for word in re.findall(r"[a-z]+", q_lower):
        if word in _GROUP_STOPWORDS:
            continue
        hit = _token_hit(word, head_only=True)
        if hit:
            return hit

    return None


# (phrase, sql_operator). Order matters: longer/more specific phrases are listed first so
# "at least" is not pre-empted by a looser later pattern.
_COMPARISON_PHRASES = [
    (r"at least", ">="), (r"minimum of", ">="),
    (r"at most", "<="), (r"maximum of", "<="),
    (r"more than", ">"), (r"greater than", ">"), (r"over", ">"), (r"above", ">"), (r"exceeding", ">"),
    (r"less than", "<"), (r"fewer than", "<"), (r"under", "<"), (r"below", "<"),
    (r"exactly", "="), (r"equal to", "="),
]


def extract_numeric_comparisons(q_lower: str, numeric_cols: list) -> list:
    """
    Find "<column word(s)> <over/under/at least/...> <number>" style conditions and tie
    each one to a real numeric column, generically - not a hardcoded field name.

    Returns a list of (column, operator, value) tuples for every comparison recognised.
    A comparison whose column word doesn't resolve to any real numeric column is dropped
    silently by this function; the caller is responsible for treating an unresolved
    comparison as reportable rather than as "no constraint was intended".
    """
    results = []
    for phrase, op in _COMPARISON_PHRASES:
        pattern = r"\b([a-z][a-z_]*(?:\s+[a-z][a-z_]*)?)\s+(?:is\s+|was\s+)?" + phrase + r"\s+(\d+(?:\.\d+)?)"
        for m in re.finditer(pattern, q_lower):
            col_phrase, num = m.group(1), m.group(2)
            col, _ = resolve_metric_column(col_phrase, numeric_cols)
            if col:
                results.append((col, op, float(num)))
        # Number BEFORE the column word: "orders above 10000 revenue", "over 5 units".
        # This word order used to be dropped silently, so the query ran unfiltered.
        pattern_rev = r"\b" + phrase + r"\s+(?:rs\.?\s*|pkr\s*|\$\s*)?(\d+(?:\.\d+)?)\s*(?:rs|pkr)?\s+(?:in\s+|of\s+)?([a-z][a-z_]*(?:\s+[a-z][a-z_]*)?)"
        for m in re.finditer(pattern_rev, q_lower):
            num, col_phrase = m.group(1), m.group(2)
            col, _ = resolve_metric_column(col_phrase, numeric_cols)
            if col and not any(r[0] == col and r[1] == op and r[2] == float(num) for r in results):
                results.append((col, op, float(num)))
    return results
