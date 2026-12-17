"""AI Tools registry — bridge between the chatbot's LLM and concrete
factory operations (orders, dispatches, ledger, payments, customers).

Design:
- Every tool has a TOOL_SPEC (name, description, JSON-schema args, is_write).
- The planner LLM sees TOOL_SPECS as JSON and picks ONE tool + args.
- READ tools execute immediately; WRITE tools return a pending_action
  that the frontend must confirm before we execute.

All DB access goes through the shared `db` handle from server.py — this
module is stateless, tools receive `db` as their first arg.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from rapidfuzz import fuzz, process as _rf_process
    from rapidfuzz.utils import default_process as _rf_default_process
    _RF_OK = True
except Exception:
    _RF_OK = False

logger = logging.getLogger("ai_tools")


# ----------------------------------------------------------- helpers
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fmt_inr(v: Any) -> str:
    try:
        n = float(v or 0)
    except Exception:
        return str(v or "")
    neg = n < 0
    n = abs(n)
    ip = int(n)
    fp = round(n - ip, 2)
    s = str(ip)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        grp = []
        while len(head) > 2:
            grp.insert(0, head[-2:])
            head = head[:-2]
        if head:
            grp.insert(0, head)
        s = ",".join(grp) + "," + tail
    if fp:
        s += f"{fp:.2f}"[1:]
    return f"-₹{s}" if neg else f"₹{s}"


async def _fuzzy_find_customer(db, query: str) -> Optional[Dict[str, Any]]:
    """Best-effort typo-tolerant customer lookup. Order of attempts:
      1. Exact case-insensitive match on name / phone.
      2. Case-insensitive substring regex on name / phone.
      3. rapidfuzz token_set_ratio against ALL customer names — handles
         typos like 'Moter' vs 'Motor', word reorderings, extra spaces.
    Returns the single best match (score >= 70 for step 3) or None."""
    if not query:
        return None
    q = query.strip()
    if not q:
        return None

    # 1) Exact match on name OR phone
    doc = await db.customers.find_one(
        {
            "$or": [
                {"name": {"$regex": f"^{re.escape(q)}$", "$options": "i"}},
                {"phone": {"$regex": f"^{re.escape(q)}$", "$options": "i"}},
            ]
        },
        {"_id": 0},
    )
    if doc:
        return doc

    # 2) Substring regex on name / phone. If exactly one match — take it.
    docs = (
        await db.customers.find(
            {
                "$or": [
                    {"name": {"$regex": re.escape(q), "$options": "i"}},
                    {"phone": {"$regex": re.escape(q), "$options": "i"}},
                ]
            },
            {"_id": 0},
        )
        .limit(6)
        .to_list(6)
    )
    if len(docs) == 1:
        return docs[0]
    if docs:
        docs.sort(key=lambda d: len(d.get("name") or ""))
        return docs[0]

    # 3) Typo-tolerant match via rapidfuzz across ALL customer names.
    if _RF_OK:
        all_docs = await db.customers.find(
            {}, {"_id": 0, "id": 1, "name": 1, "phone": 1, "city": 1,
                 "location": 1, "address": 1}
        ).to_list(5000)
        if not all_docs:
            return None
        # Build a name→doc map. If duplicate names exist, last wins (fine).
        by_name = {(d.get("name") or "").strip(): d for d in all_docs if d.get("name")}
        names = list(by_name.keys())
        if not names:
            return None
        # token_set_ratio ignores word order and duplicates, WRatio combines
        # several heuristics. Use WRatio for the primary score.
        best = _rf_process.extractOne(
            q, names, scorer=fuzz.WRatio, processor=_rf_default_process
        )
        if best and best[1] >= 70:
            return by_name.get(best[0])
        # Fallback: try partial_ratio for cases like "popular motor"
        # matching "POPULAR MOTOR CYCLE".
        best2 = _rf_process.extractOne(
            q, names, scorer=fuzz.partial_ratio, processor=_rf_default_process
        )
        if best2 and best2[1] >= 85:
            return by_name.get(best2[0])
    return None


async def _list_customer_matches(db, query: str, limit: int = 6) -> List[Dict[str, Any]]:
    """Return up to `limit` best-scored candidate customer docs. Used
    by search_customers and error hints on failed exact lookups."""
    q = (query or "").strip()
    if not q:
        return []

    # Fast path: regex substring
    docs = (
        await db.customers.find(
            {
                "$or": [
                    {"name": {"$regex": re.escape(q), "$options": "i"}},
                    {"phone": {"$regex": re.escape(q), "$options": "i"}},
                ]
            },
            {"_id": 0},
        )
        .limit(int(limit) * 3)
        .to_list(int(limit) * 3)
    )
    if len(docs) >= int(limit):
        return docs[: int(limit)]

    # Augment with rapidfuzz ranking against ALL customers to catch typos
    if _RF_OK:
        all_docs = await db.customers.find(
            {}, {"_id": 0, "id": 1, "name": 1, "phone": 1, "city": 1,
                 "location": 1, "address": 1}
        ).to_list(5000)
        by_name = {(d.get("name") or "").strip(): d for d in all_docs if d.get("name")}
        names = list(by_name.keys())
        # extract top candidates
        ranked = _rf_process.extract(
            q, names, scorer=fuzz.WRatio,
            processor=_rf_default_process, limit=int(limit) * 2,
        )
        seen_ids = {d.get("id") for d in docs}
        for name, score, _idx in ranked:
            if score < 50:
                continue
            d = by_name.get(name)
            if not d or d.get("id") in seen_ids:
                continue
            docs.append(d)
            seen_ids.add(d.get("id"))
            if len(docs) >= int(limit):
                break
    return docs[: int(limit)]


async def _fuzzy_find_item(db, query: str) -> Optional[Dict[str, Any]]:
    """Typo-tolerant item lookup. Mirrors _fuzzy_find_customer."""
    if not query:
        return None
    q = query.strip()
    if not q:
        return None
    doc = await db.items.find_one(
        {"name": {"$regex": f"^{re.escape(q)}$", "$options": "i"}}, {"_id": 0}
    )
    if doc:
        return doc
    docs = (
        await db.items.find(
            {"name": {"$regex": re.escape(q), "$options": "i"}}, {"_id": 0}
        )
        .limit(6)
        .to_list(6)
    )
    if len(docs) == 1:
        return docs[0]
    if docs:
        docs.sort(key=lambda d: len(d.get("name") or ""))
        return docs[0]
    # Typo-tolerant fallback
    if _RF_OK:
        all_items = await db.items.find(
            {}, {"_id": 0, "id": 1, "name": 1}
        ).to_list(5000)
        by_name = {(d.get("name") or "").strip(): d for d in all_items if d.get("name")}
        names = list(by_name.keys())
        if names:
            best = _rf_process.extractOne(
                q, names, scorer=fuzz.WRatio, processor=_rf_default_process
            )
            if best and best[1] >= 70:
                return by_name.get(best[0])
    return None


# ----------------------------------------------------------- READ tools
async def tool_list_pending_orders(db, party_name: Optional[str] = None,
                                    limit: int = 15) -> Dict[str, Any]:
    q: Dict[str, Any] = {"status": "Pending"}
    if party_name:
        cust = await _fuzzy_find_customer(db, party_name)
        if not cust:
            return {"ok": False, "message": f"No customer matches '{party_name}'."}
        q["customer_id"] = cust["id"]
    docs = (
        await db.orders.find(q, {"_id": 0})
        .sort("order_date", -1)
        .limit(int(limit))
        .to_list(int(limit))
    )
    rows = [
        {
            "id": d.get("id"),
            "customer": d.get("customer_name"),
            "order_date": d.get("order_date"),
            "delivery_date": d.get("delivery_date"),
            "items_count": len(d.get("items", [])),
            "total_pcs": sum(int(it.get("quantity") or 0) for it in d.get("items", [])),
            "notes": (d.get("notes") or "")[:80],
        }
        for d in docs
    ]
    return {"ok": True, "count": len(rows), "rows": rows}


async def tool_list_todays_dispatches(db, limit: int = 20) -> Dict[str, Any]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    q = {"dispatch_date": {"$regex": f"^{today}"}}
    docs = (
        await db.dispatches.find(q, {"_id": 0})
        .sort("dispatch_date", -1)
        .limit(int(limit))
        .to_list(int(limit))
    )
    rows = [
        {
            "slip_no": d.get("slip_no"),
            "customer": d.get("customer_name"),
            "total_pcs": d.get("total_pcs"),
            "total_value": d.get("total_value"),
            "transport_name": d.get("transport_name"),
            "gr_number": d.get("gr_number"),
            "dispatch_date": d.get("dispatch_date"),
        }
        for d in docs
    ]
    total_bill = sum(float(d.get("total_value") or 0) for d in docs)
    total_pcs = sum(int(d.get("total_pcs") or 0) for d in docs)
    return {
        "ok": True,
        "count": len(rows),
        "total_bill_amount": total_bill,
        "total_pcs": total_pcs,
        "rows": rows,
    }


async def tool_get_ledger_balance(db, party_name: str) -> Dict[str, Any]:
    cust = await _fuzzy_find_customer(db, party_name)
    if not cust:
        matches = await _list_customer_matches(db, party_name)
        return {
            "ok": False,
            "message": f"No customer matches '{party_name}'.",
            "hints": [m.get("name") for m in matches][:5],
        }
    # Sum of all dispatch total_value = debit
    dispatch_docs = await db.dispatches.find(
        {"customer_id": cust["id"]}, {"_id": 0, "total_value": 1, "slip_no": 1, "dispatch_date": 1}
    ).to_list(5000)
    debit = sum(float(d.get("total_value") or 0) for d in dispatch_docs)
    # Sum of all payments = credit
    pay_docs = await db.payments.find(
        {"customer_id": cust["id"]}, {"_id": 0, "amount": 1, "when": 1}
    ).to_list(5000)
    credit = sum(float(p.get("amount") or 0) for p in pay_docs)
    balance = debit - credit
    last_dispatch = None
    if dispatch_docs:
        latest = max(dispatch_docs, key=lambda d: d.get("dispatch_date") or "")
        last_dispatch = {"slip_no": latest.get("slip_no"),
                         "date": latest.get("dispatch_date"),
                         "amount": latest.get("total_value")}
    last_payment = None
    if pay_docs:
        latest = max(pay_docs, key=lambda d: d.get("when") or "")
        last_payment = {"date": latest.get("when"), "amount": latest.get("amount")}
    return {
        "ok": True,
        "customer": {"id": cust["id"], "name": cust.get("name"),
                     "phone": cust.get("phone"), "city": cust.get("city")},
        "total_dispatched": debit,
        "total_paid": credit,
        "balance": balance,
        "balance_side": "Dr" if balance >= 0 else "Cr",
        "dispatch_count": len(dispatch_docs),
        "payment_count": len(pay_docs),
        "last_dispatch": last_dispatch,
        "last_payment": last_payment,
    }


async def tool_search_customers(db, query: str, limit: int = 10) -> Dict[str, Any]:
    docs = await _list_customer_matches(db, query, limit=int(limit))
    return {
        "ok": True,
        "count": len(docs),
        "rows": [
            {
                "id": d.get("id"),
                "name": d.get("name"),
                "phone": d.get("phone"),
                "city": d.get("city"),
                "location": d.get("location"),
            }
            for d in docs
        ],
    }


async def tool_get_product_info(db, product_name: str) -> Dict[str, Any]:
    item = await _fuzzy_find_item(db, product_name)
    if not item:
        # search products collection too
        p = await db.products.find_one(
            {"name": {"$regex": re.escape(product_name), "$options": "i"}}, {"_id": 0}
        )
        if not p:
            return {"ok": False, "message": f"No item / product matches '{product_name}'."}
        return {"ok": True, "type": "product", "product": p}
    return {"ok": True, "type": "item", "item": item}


async def tool_list_overdue_parties(db, min_days: int = 30,
                                    limit: int = 15) -> Dict[str, Any]:
    """Return top parties with a positive Dr balance and no payment in the
    last `min_days` days."""
    # Aggregate dispatches per customer
    cust_docs = await db.customers.find({}, {"_id": 0, "id": 1, "name": 1, "phone": 1}).to_list(5000)
    result = []
    cutoff_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for c in cust_docs:
        dispatches = await db.dispatches.find(
            {"customer_id": c["id"]}, {"_id": 0, "total_value": 1, "dispatch_date": 1}
        ).to_list(5000)
        if not dispatches:
            continue
        debit = sum(float(d.get("total_value") or 0) for d in dispatches)
        payments = await db.payments.find(
            {"customer_id": c["id"]}, {"_id": 0, "amount": 1, "when": 1}
        ).to_list(5000)
        credit = sum(float(p.get("amount") or 0) for p in payments)
        bal = debit - credit
        if bal <= 0:
            continue
        last_pay = max((p.get("when") or "" for p in payments), default="")
        # days since last payment or last dispatch
        last_activity = last_pay or max((d.get("dispatch_date") or "" for d in dispatches), default="")
        try:
            la_dt = datetime.fromisoformat((last_activity or cutoff_iso).replace("Z", "+00:00"))
            days_ago = (datetime.now(timezone.utc) - la_dt).days
        except Exception:
            days_ago = 999
        if days_ago < int(min_days):
            continue
        result.append({
            "id": c["id"],
            "name": c.get("name"),
            "phone": c.get("phone"),
            "balance": bal,
            "days_since_activity": days_ago,
        })
    result.sort(key=lambda r: r["balance"], reverse=True)
    return {"ok": True, "count": len(result), "rows": result[: int(limit)]}


# ----------------------------------------------------------- WRITE tools
async def tool_record_payment(
    db, party_name: str, amount: float, mode: str = "Cash",
    notes: str = "", user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if amount is None or float(amount) <= 0:
        return {"ok": False, "message": "Amount must be > 0"}
    cust = await _fuzzy_find_customer(db, party_name)
    if not cust:
        return {"ok": False, "message": f"No customer matches '{party_name}'."}
    doc = {
        "id": str(uuid.uuid4()),
        "customer_id": cust["id"],
        "customer_name": cust.get("name"),
        "amount": float(amount),
        "mode": mode or "Cash",
        "notes": (notes or "").strip(),
        "when": _now_iso(),
        "created_by": (user or {}).get("email") or "ai-agent",
        "created_at": _now_iso(),
    }
    await db.payments.insert_one(dict(doc))
    doc.pop("_id", None)
    return {"ok": True, "payment": doc, "message":
            f"Recorded payment of {_fmt_inr(amount)} from {cust.get('name')}."}


# ---------------------------------------------------------------------------
# Item-alias auto-learning: how each party WRITES an item → which item we
# actually chose. Learned on every confirmed AI order; corrections weigh more.
# ---------------------------------------------------------------------------
def _norm_written(s: str) -> str:
    s = re.sub(r"[^0-9a-z\u0900-\u097f]+", " ", str(s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


async def _alias_lookup(db, customer_id: Optional[str], written: str) -> Optional[Dict[str, Any]]:
    w = _norm_written(written)
    if not w:
        return None
    if customer_id:
        a = await db.ai_item_aliases.find_one({"customer_id": customer_id, "written_norm": w}, {"_id": 0}, sort=[("count", -1)])
        if a:
            return {**a, "scope": "party"}
    a = await db.ai_item_aliases.find_one({"written_norm": w}, {"_id": 0}, sort=[("count", -1)])
    return {**a, "scope": "global"} if a else None


async def learn_alias(db, customer: Dict[str, Any], written: str, item: Dict[str, Any], corrected: bool = False) -> None:
    w = _norm_written(written)
    if not w or not item or not item.get("id"):
        return
    key = {"customer_id": customer.get("id"), "written_norm": w}
    prev = await db.ai_item_aliases.find_one(key, {"_id": 0})
    weight = 3 if corrected else 1
    now = _now_iso()
    if prev and prev.get("item_id") == item["id"]:
        await db.ai_item_aliases.update_one(key, {"$inc": {"count": weight}, "$set": {"last_used": now, "written_as": written}})
        return
    # new mapping, or the user picked a different item → replace the old one
    await db.ai_item_aliases.update_one(key, {"$set": {
        **key, "party_name": customer.get("name"), "written_as": str(written).strip()[:200],
        "item_id": item["id"], "item_name": item.get("name"), "count": weight,
        "corrected": bool(corrected or prev), "last_used": now,
        "replaced_item_name": (prev or {}).get("item_name"),
    }, "$setOnInsert": {"id": str(uuid.uuid4()), "created_at": now}}, upsert=True)


async def party_item_habits(db, customer_id: str) -> List[Dict[str, Any]]:
    """Items this party has ordered before — from ALL orders (typed by hand in
    New Order, edited, or created by the AI). Most-ordered first."""
    pipe = [
        {"$match": {"customer_id": customer_id}},
        {"$unwind": "$items"},
        {"$match": {"items.item_id": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$items.item_id", "name": {"$last": "$items.item_name"},
                    "times": {"$sum": 1}, "total_qty": {"$sum": "$items.quantity"}}},
        {"$sort": {"times": -1}},
        {"$limit": 400},
    ]
    return [{"item_id": r["_id"], "name": r.get("name") or "", "times": r["times"], "total_qty": r["total_qty"]}
            async for r in db.orders.aggregate(pipe)]


_STOP_TOKENS = {"pc", "pcs", "nos", "no", "qty", "piece", "pieces", "the", "and", "with"}
# Words that only name the product family — on their own they say nothing
# about WHICH item, so they can't decide a habit match.
_GENERIC_TOKENS = {"side", "stand", "std", "stnd", "center", "centre", "c", "s", "main", "seat", "kunda",
                   "front", "rear", "plate", "kit", "type", "new", "model", "bs6", "bs4"}


def _toks(s: str) -> List[str]:
    s = re.sub(r"(?<=[0-9a-z])[-.](?=[0-9a-z])", "", str(s or "").lower())
    toks = [x for x in re.split(r"[^0-9a-z]+", s) if x and x not in _STOP_TOKENS]
    # "ct 100" also counts as "ct100"
    joined = [toks[i] + toks[i + 1] for i in range(len(toks) - 1)
              if toks[i].isalpha() and toks[i + 1].isdigit()]
    return toks + joined


def _tok_hit(q: str, cand: List[str]) -> bool:
    for c in cand:
        if q == c or (len(q) >= 3 and c.startswith(q)):
            return True
        if _RF_OK and len(q) >= 4 and fuzz.ratio(q, c) >= 80:
            return True
    return False


def _habit_match(habits: List[Dict[str, Any]], texts: List[str]) -> Optional[Dict[str, Any]]:
    """Pick the party's usual item that the written text clearly points to.
    Score = share of the written words found in the item name; ties go to the
    item with the fewest extra words. Needs ≥75% coverage and a unique winner,
    so a vague 'side stand' never grabs a random side stand."""
    if not habits:
        return None
    best = None  # (coverage, -extras, habit)
    for txt in texts:
        txt = (txt or "").strip()
        if not txt:
            continue
        for h in habits:  # exact name → certain
            if h["name"] and h["name"].strip().lower() == txt.lower():
                return h
        base = [x for x in re.split(r"[^0-9a-z]+", re.sub(r"(?<=[0-9a-z])[-.](?=[0-9a-z])", "", txt.lower()))
                if x and x not in _STOP_TOKENS]
        if not base or all(q in _GENERIC_TOKENS for q in base):
            continue
        scored = []
        for h in habits:
            cand = _toks(h["name"])
            hits = sum(1 for q in base if _tok_hit(q, cand))
            # a joined token like "ct100" can cover two written words
            if hits < len(base):
                qj = _toks(txt)
                extra_hits = sum(1 for q in qj[len(base):] if q in cand)
                hits = min(len(base), hits + 2 * extra_hits)
            cov = hits / len(base)
            extras = max(0, len(set(cand)) - hits)
            scored.append((cov, -extras, h))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        top = scored[0]
        if top[0] < 0.75:
            continue
        if len(scored) > 1 and scored[1][0] == top[0] and scored[1][1] == top[1]:
            continue  # genuine tie → let the user choose
        if best is None or (top[0], top[1]) > (best[0], best[1]):
            best = top
    return best[2] if best else None


async def resolve_order_rows(db, cust: Dict[str, Any], items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Resolve each requested row to a real item: explicit item_id → learned
    party alias → party's usual items from ALL past orders (incl. manual
    New Order entries) → learned global alias → fuzzy on AI guess / written."""
    rows: List[Dict[str, Any]] = []
    habits: Optional[List[Dict[str, Any]]] = None
    for idx, row in enumerate(items or []):
        nm = str(row.get("item_name") or "").strip()
        written = str(row.get("written_as") or "").strip() or nm
        try:
            qty = int(float(row.get("quantity") or 0))
        except Exception:
            qty = 0
        try:
            bags = float(row.get("bags") or 0)
        except Exception:
            bags = 0
        it, source = None, "unresolved"
        if row.get("item_id"):
            it = await db.items.find_one({"id": row["item_id"]}, {"_id": 0})
            source = "corrected" if row.get("corrected") else "chosen"
        al = None
        if not it:
            al = await _alias_lookup(db, cust.get("id"), written)
            if al and al["scope"] == "party":
                it = await db.items.find_one({"id": al["item_id"]}, {"_id": 0})
                source = "learned_party"
        if not it and cust.get("id"):
            if habits is None:
                habits = await party_item_habits(db, cust["id"])
            h = _habit_match(habits, [written, nm])
            if h:
                it = await db.items.find_one({"id": h["item_id"]}, {"_id": 0})
                source = "party_habit" if it else source
        if not it and al:
            it = await db.items.find_one({"id": al["item_id"]}, {"_id": 0})
            source = "learned_global" if it else source
        if not it:
            # word-by-word match over the whole catalog (handles centre/center,
            # ct 100/ct-100, extra words like "assy") before loose fuzzy search
            catalog = [{"item_id": x["id"], "name": x.get("name") or ""}
                       async for x in db.items.find({}, {"_id": 0, "id": 1, "name": 1})]
            h = _habit_match(catalog, [written, nm])
            if h:
                it = await db.items.find_one({"id": h["item_id"]}, {"_id": 0})
                source = "ai_match" if it else source
        if not it and nm:
            f = await _fuzzy_find_item(db, nm)
            it = (await db.items.find_one({"id": f["id"]}, {"_id": 0})) if f else None
            source = "ai_match" if it else source
        if not it and written and written != nm:
            f = await _fuzzy_find_item(db, written)
            it = (await db.items.find_one({"id": f["id"]}, {"_id": 0})) if f else None
            source = "ai_match" if it else source
        if bags > 0 and it:
            # "2 bag" → pieces using the product's bag size (max of its range)
            prod = await db.products.find_one({"id": it.get("product_id")}, {"_id": 0, "max_per_bag": 1, "min_per_bag": 1}) \
                or await db.products.find_one({"name": it.get("product_name")}, {"_id": 0, "max_per_bag": 1, "min_per_bag": 1}) or {}
            per_bag = int(prod.get("max_per_bag") or prod.get("min_per_bag") or 0)
            if per_bag:
                qty = int(round(bags * per_bag))
        rows.append({"index": idx, "written_as": written, "quantity": qty, "bags": bags or None,
                     "item_id": (it or {}).get("id"), "item_name": (it or {}).get("name"),
                     "variant": (row.get("variant") or "").strip() or None,
                     "description": row.get("description") or "",
                     "corrected": bool(row.get("corrected")), "source": source})
    return rows


async def preview_create_order(db, args: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve before confirmation so the user can review / correct items."""
    cust = await _fuzzy_find_customer(db, args.get("party_name") or "")
    if not cust:
        return {"party": None, "rows": []}
    rows = await resolve_order_rows(db, cust, args.get("items") or [])
    od = parse_order_date(args.get("order_date"))
    return {"party": cust.get("name"), "customer_id": cust["id"], "rows": rows,
            "order_date": od[:10] if od else None}


def parse_order_date(val: Any) -> Optional[str]:
    """Accept YYYY-MM-DD[...] or Indian D/M/YYYY (D-M-YY, D.M.YYYY).
    Returns 'YYYY-MM-DDT00:00:00.000Z' (the format New Order saves) or None."""
    from datetime import date as _date
    s = str(val or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.match(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})$", s)
        if not m:
            return None
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
    try:
        return _date(y, mo, d).isoformat() + "T00:00:00.000Z"
    except ValueError:
        return None


async def tool_create_order(
    db, party_name: str, items: List[Dict[str, Any]],
    notes: str = "", user: Optional[Dict[str, Any]] = None,
    order_date: Optional[str] = None, delivery_date: Optional[str] = None,
) -> Dict[str, Any]:
    """items: list of {item_name, quantity, written_as?, item_id?, variant?}"""
    if not items:
        return {"ok": False, "message": "No items provided"}
    cust = await _fuzzy_find_customer(db, party_name)
    if not cust:
        return {"ok": False, "message": f"No customer matches '{party_name}'."}
    rows = await resolve_order_rows(db, cust, items)
    resolved_items: List[Dict[str, Any]] = []
    unresolved: List[str] = []
    learned: List[Dict[str, Any]] = []
    for r in rows:
        if r["quantity"] <= 0:
            continue
        if not r["item_id"]:
            unresolved.append(r["written_as"])
            continue
        full = await db.items.find_one({"id": r["item_id"]}, {"_id": 0}) or {}
        variant = r["variant"] or await _last_variant(db, cust["id"], r["item_id"])
        resolved_items.append({
            "product_name": full.get("product_name") or "",
            "item_id": r["item_id"],
            "item_name": full.get("name") or r["item_name"],
            "quantity": r["quantity"],
            "variant": variant or None,
            "description": r["description"],
            "written_as": r["written_as"],  # party's own wording — lets later hand edits teach the AI
        })
        learned.append({"written": r["written_as"], "item": full or {"id": r["item_id"], "name": r["item_name"]},
                        "corrected": r["corrected"]})
    if not resolved_items:
        return {"ok": False, "message": "None of the items could be matched.",
                "unresolved": unresolved}
    doc = {
        "id": str(uuid.uuid4()),
        "customer_id": cust["id"],
        "customer_name": cust.get("name"),
        "items": resolved_items,
        "order_date": parse_order_date(order_date) or _now_iso(),
        "delivery_date": parse_order_date(delivery_date),
        "status": "Pending",
        "notes": (notes or "").strip(),
        "created_by": (user or {}).get("email") or "ai-agent",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    await db.orders.insert_one(dict(doc))
    doc.pop("_id", None)
    # Auto-learning: remember how this party wrote each item → chosen item
    for L in learned:
        await learn_alias(db, cust, L["written"], L["item"], corrected=L["corrected"])
    total_pcs = sum(it["quantity"] for it in resolved_items)
    return {"ok": True, "order": doc, "unresolved": unresolved,
            "learned_aliases": len(learned),
            "message": f"Created order for {cust.get('name')} with "
                       f"{len(resolved_items)} item(s) · {total_pcs} pcs."}


async def tool_teach_item_alias(db, party_name: str, written_as: str, item_name: str) -> Dict[str, Any]:
    """User correction in chat: 'when PARTY writes X they mean ITEM'."""
    cust = await _fuzzy_find_customer(db, party_name) if party_name else None
    it = await _fuzzy_find_item(db, item_name)
    if not it:
        return {"ok": False, "message": f"No item matches '{item_name}'."}
    full = await db.items.find_one({"id": it["id"]}, {"_id": 0}) or it
    if cust:
        await learn_alias(db, cust, written_as, full, corrected=True)
    else:
        await learn_alias(db, {"id": None, "name": None}, written_as, full, corrected=True)
    return {"ok": True, "message": f"Learned: when {cust.get('name') if cust else 'any party'} writes "
                                   f"'{written_as}' → {full.get('name')}."}


async def tool_list_item_aliases(db, party_name: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
    flt: Dict[str, Any] = {}
    if party_name:
        cust = await _fuzzy_find_customer(db, party_name)
        flt["customer_id"] = cust["id"] if cust else "__none__"
    rows = await db.ai_item_aliases.find(flt, {"_id": 0, "party_name": 1, "written_as": 1, "item_name": 1, "count": 1, "corrected": 1}).sort("count", -1).to_list(max(1, int(limit or 50)))
    return {"ok": True, "count": len(rows), "aliases": rows}


async def tool_add_customer(
    db, name: str, phone: str = "", city: str = "",
    location: str = "", address: str = "",
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not name or not name.strip():
        return {"ok": False, "message": "Customer name is required"}
    # Avoid duplicates
    existing = await db.customers.find_one(
        {"name": {"$regex": f"^{re.escape(name.strip())}$", "$options": "i"}}, {"_id": 0}
    )
    if existing:
        return {"ok": False, "message":
                f"A customer named '{existing.get('name')}' already exists.",
                "existing": {"id": existing.get("id"),
                             "name": existing.get("name"),
                             "phone": existing.get("phone")}}
    doc = {
        "id": str(uuid.uuid4()),
        "name": name.strip(),
        "phone": (phone or "").strip(),
        "city": (city or "").strip(),
        "location": (location or "").strip(),
        "address": (address or "").strip(),
        "created_by": (user or {}).get("email") or "ai-agent",
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
    }
    await db.customers.insert_one(dict(doc))
    doc.pop("_id", None)
    return {"ok": True, "customer": doc,
            "message": f"Added customer '{doc['name']}'."}


async def tool_mark_dispatch_delivered(
    db, slip_no: str, user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if not slip_no:
        return {"ok": False, "message": "Slip number is required"}
    disp = await db.dispatches.find_one(
        {"slip_no": str(slip_no)}, {"_id": 0}
    )
    if not disp:
        return {"ok": False, "message": f"No dispatch found for slip #{slip_no}."}
    await db.dispatches.update_one(
        {"id": disp["id"]},
        {"$set": {"status": "Delivered", "delivered_at": _now_iso(),
                  "updated_at": _now_iso()}},
    )
    return {"ok": True, "message":
            f"Marked slip #{slip_no} ({disp.get('customer_name')}) as Delivered."}


# ----------------------------------------------------------- registry
# ---------------------------------------------------------------------------
# call_api — lets the assistant operate EVERY module through the app's own REST
# API, executed in-process AS THE LOGGED-IN USER (their JWT), so the server's
# normal page/add/edit/delete permission checks apply unchanged.
# ---------------------------------------------------------------------------
_API_BLOCK = re.compile(
    r"^/api/(auth|users|permissions|settings|admin/backup|admin/login-attestations|ai/|ai-learning|voice/|pwa|notifications)"
    r"|/import|/export|/template|/photo$|/slip$|^/api/$|^/api/ledger/(preview-pdf|email|whatsapp)|^/api/slip/"
)
# POSTs that only compute/preview — run without confirmation.
_SAFE_POSTS = {"/api/estimates/compute", "/api/dispatch/match", "/api/transport/optimize", "/api/transport/geocode"}
_API_CACHE: Dict[str, Any] = {}


def _schema_brief(schema: Dict[str, Any], comps: Dict[str, Any], depth: int = 0) -> str:
    if "$ref" in schema:
        name = schema["$ref"].split("/")[-1]
        sub = comps.get(name, {})
        if depth >= 2:
            return name
        props = sub.get("properties") or {}
        req = set(sub.get("required") or [])
        inner = ", ".join(f"{k}{'*' if k in req else ''}:{_schema_brief(v, comps, depth + 1)}" for k, v in props.items())
        return "{" + inner + "}"
    if "anyOf" in schema:
        return "|".join(_schema_brief(s, comps, depth) for s in schema["anyOf"] if s.get("type") != "null")
    typ = schema.get("type", "any")
    if typ == "array":
        return "[" + _schema_brief(schema.get("items") or {}, comps, depth) + "]"
    if "enum" in schema:
        return "enum(" + "/".join(map(str, schema["enum"])) + ")"
    return typ


def _api_routes() -> List[Dict[str, Any]]:
    if "routes" in _API_CACHE:
        return _API_CACHE["routes"]
    import server  # lazy: server imports this module
    spec = server.app.openapi()
    comps = (spec.get("components") or {}).get("schemas") or {}
    routes = []
    for path, ops in (spec.get("paths") or {}).items():
        if not path.startswith("/api/") or _API_BLOCK.search(path):
            continue
        for method, op in ops.items():
            m = method.upper()
            if m not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                continue
            qs = [p["name"] for p in op.get("parameters") or [] if p.get("in") == "query"]
            body = ""
            rb = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema")
            if rb:
                body = " body" + _schema_brief(rb, comps)
            elif op.get("requestBody"):
                continue  # file uploads etc. — not usable from chat
            desc = (op.get("summary") or "").strip()
            line = f"{m} {path}" + (f" ?{','.join(qs)}" if qs else "") + body + (f"  — {desc}" if desc else "")
            pat = "^" + re.sub(r"\\{[^/]+?\\}", "[^/]+", re.escape(path)) + "$"
            routes.append({"method": m, "path": path, "re": re.compile(pat), "line": line})
    _API_CACHE["routes"] = routes
    return routes


def api_catalog_prompt() -> str:
    return "\n".join(r["line"] for r in _api_routes())


def _match_route(method: str, path: str) -> Optional[Dict[str, Any]]:
    for r in _api_routes():
        if r["method"] == method and r["re"].match(path):
            return r
    return None


def call_api_needs_confirm(args: Dict[str, Any]) -> bool:
    m = str(args.get("method") or "GET").upper()
    p = str(args.get("path") or "").split("?")[0]
    return not (m == "GET" or (m == "POST" and p in _SAFE_POSTS))


async def tool_call_api(db, method: str, path: str, body: Any = None, query: Optional[Dict[str, Any]] = None,
                        summary: Optional[str] = None, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    import httpx
    import server
    if not user:
        return {"ok": False, "message": "Not signed in."}
    m = str(method or "GET").upper()
    p = "/" + str(path or "").lstrip("/")
    if "?" in p:
        p, qstr = p.split("?", 1)
        from urllib.parse import parse_qsl
        query = {**dict(parse_qsl(qstr)), **(query or {})}
    if not p.startswith("/api/"):
        p = "/api" + p
    if not _match_route(m, p):
        return {"ok": False, "message": f"{m} {p} is not an allowed API for the assistant."}
    token = server.create_token(user)
    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://assistant.internal", timeout=90) as c:
        r = await c.request(m, p, params=query or None,
                            json=body if m != "GET" and body is not None else None,
                            headers={"Authorization": f"Bearer {token}"})
    try:
        data = r.json()
    except ValueError:
        data = r.text[:2000]
    if r.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else data
        return {"ok": False, "status": r.status_code, "message": str(detail)[:1500]}
    if isinstance(data, list) and len(data) > 80:
        data = {"total_rows": len(data), "first_80_rows": data[:80]}
    return {"ok": True, "status": r.status_code, "data": data}


async def _last_variant(db, customer_id: str, item_id: str) -> Optional[str]:
    """Learned type: the variant this party used the last time for this item."""
    o = await db.orders.find_one(
        {"customer_id": customer_id, "items": {"$elemMatch": {"item_id": item_id, "variant": {"$nin": [None, ""]}}}},
        {"_id": 0, "items": 1}, sort=[("created_at", -1)],
    )
    for it in (o or {}).get("items", []):
        if it.get("item_id") == item_id and it.get("variant"):
            return it["variant"]
    return None


async def tool_get_party_history(db, party_name: str, limit: int = 25) -> Dict[str, Any]:
    """Learned profile of a party, computed from ALL its orders: which items,
    how much, which type/variant, last rate/date, plus saved notes."""
    cust = await _fuzzy_find_customer(db, party_name)
    if not cust:
        return {"ok": False, "message": f"No customer matches '{party_name}'."}
    agg: Dict[str, Dict[str, Any]] = {}
    n_orders = 0
    async for o in db.orders.find({"customer_id": cust["id"]}, {"_id": 0, "items": 1, "created_at": 1, "order_date": 1}).sort("created_at", 1):
        n_orders += 1
        when = (o.get("order_date") or o.get("created_at") or "")[:10]
        for it in o.get("items") or []:
            key = it.get("item_name") or it.get("product_name") or "?"
            a = agg.setdefault(key, {"item": key, "times": 0, "total_qty": 0, "variants": {}, "last_date": "", "last_qty": 0, "last_rate": None})
            q = int(it.get("quantity") or 0)
            a["times"] += 1
            a["total_qty"] += q
            a["last_date"], a["last_qty"] = when, q
            if it.get("rate") is not None:
                a["last_rate"] = it.get("rate")
            if it.get("variant"):
                a["variants"][it["variant"]] = a["variants"].get(it["variant"], 0) + 1
    rows = sorted(agg.values(), key=lambda r: (-r["times"], -r["total_qty"]))[: max(1, int(limit or 25))]
    for r in rows:
        r["variants"] = ", ".join(f"{k} ({v}x)" for k, v in sorted(r["variants"].items(), key=lambda kv: -kv[1])) or "-"
    notes = await db.ai_memory.find({"customer_id": cust["id"]}, {"_id": 0, "note": 1, "item_name": 1, "created_at": 1}).sort("created_at", -1).to_list(30)
    aliases = await db.ai_item_aliases.find({"customer_id": cust["id"]}, {"_id": 0, "written_as": 1, "item_name": 1, "count": 1}).sort("count", -1).to_list(40)
    return {"ok": True, "party": cust.get("name"), "orders_count": n_orders, "learned_item_names": aliases, "distinct_items": len(agg),
            "preferences": cust.get("preferences") or {}, "items": rows, "saved_notes": notes}


async def tool_get_item_buyers(db, item_name: str, limit: int = 15) -> Dict[str, Any]:
    """Which parties buy an item, how much and which type — learned from orders."""
    it = await _fuzzy_find_item(db, item_name)
    if not it:
        return {"ok": False, "message": f"No item matches '{item_name}'."}
    pipe = [
        {"$match": {"items.item_id": it["id"]}},
        {"$unwind": "$items"},
        {"$match": {"items.item_id": it["id"]}},
        {"$group": {"_id": "$customer_name", "times": {"$sum": 1}, "total_qty": {"$sum": "$items.quantity"},
                    "last_date": {"$max": "$created_at"}, "variants": {"$addToSet": "$items.variant"}}},
        {"$sort": {"total_qty": -1}},
        {"$limit": max(1, int(limit or 15))},
    ]
    rows = []
    async for r in db.orders.aggregate(pipe):
        rows.append({"party": r["_id"], "times": r["times"], "total_qty": r["total_qty"],
                     "last_date": (r.get("last_date") or "")[:10],
                     "variants": ", ".join(v for v in r.get("variants") or [] if v) or "-"})
    notes = await db.ai_memory.find({"item_id": it["id"]}, {"_id": 0, "note": 1, "party_name": 1}).to_list(20)
    return {"ok": True, "item": it.get("name"), "buyers": rows, "saved_notes": notes}


def _close_name(query: str, name: Optional[str]) -> bool:
    """Only link a memory to a record when the names really match."""
    q, n = (query or "").strip().lower(), (name or "").strip().lower()
    if not q or not n:
        return False
    if len(q) >= 3 and q in n:
        return True
    return bool(_RF_OK and fuzz.token_sort_ratio(q, n) >= 85)


async def tool_save_memory(db, note: str, party_name: Optional[str] = None,
                           item_name: Optional[str] = None) -> Dict[str, Any]:
    """Remember something the user told the assistant (party-wise / item-wise)."""
    note = (note or "").strip()
    if not note:
        return {"ok": False, "message": "Nothing to remember."}
    doc: Dict[str, Any] = {"id": str(uuid.uuid4()), "note": note[:1000], "created_at": _now_iso(),
                           "customer_id": None, "party_name": None, "item_id": None, "item_name": None}
    if party_name:
        cust = await _fuzzy_find_customer(db, party_name)
        ok = cust and _close_name(party_name, cust.get("name"))
        doc["customer_id"] = cust["id"] if ok else None
        doc["party_name"] = cust.get("name") if ok else party_name.strip()
    if item_name:
        it = await _fuzzy_find_item(db, item_name)
        ok = it and _close_name(item_name, it.get("name"))
        doc["item_id"] = it["id"] if ok else None
        doc["item_name"] = it.get("name") if ok else item_name.strip()
    await db.ai_memory.insert_one(dict(doc))
    doc.pop("_id", None)
    where = " / ".join(x for x in [doc["party_name"], doc["item_name"]] if x) or "general"
    return {"ok": True, "saved": doc, "message": f"Saved to memory ({where})."}


async def tool_recall_memory(db, query: Optional[str] = None, party_name: Optional[str] = None,
                             limit: int = 30) -> Dict[str, Any]:
    """Search what the assistant has been told before."""
    flt: Dict[str, Any] = {}
    if party_name:
        cust = await _fuzzy_find_customer(db, party_name)
        flt["customer_id"] = cust["id"] if cust else "__none__"
    if query:
        rx = {"$regex": re.escape(query.strip()), "$options": "i"}
        flt["$or"] = [{"note": rx}, {"party_name": rx}, {"item_name": rx}]
    rows = await db.ai_memory.find(flt, {"_id": 0}).sort("created_at", -1).to_list(max(1, int(limit or 30)))
    return {"ok": True, "count": len(rows), "notes": rows}


async def recent_memory_lines(db, limit: int = 60) -> List[str]:
    rows = await db.ai_memory.find({}, {"_id": 0}).sort("created_at", -1).to_list(limit)
    out = []
    for r in rows:
        tag = " / ".join(x for x in [r.get("party_name"), r.get("item_name")] if x)
        out.append(f"- [{tag or 'general'}] {r.get('note')}")
    return out


TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "list_pending_orders",
        "description": "List Pending orders. Optionally filter by party_name.",
        "args": {"party_name": "string (optional)", "limit": "integer (default 15)"},
        "is_write": False,
    },
    {
        "name": "list_todays_dispatches",
        "description": "List dispatch slips created today (UTC).",
        "args": {"limit": "integer (default 20)"},
        "is_write": False,
    },
    {
        "name": "get_ledger_balance",
        "description": "Get the current outstanding ledger balance for a customer (Dr/Cr).",
        "args": {"party_name": "string (required)"},
        "is_write": False,
    },
    {
        "name": "search_customers",
        "description": "Search customers by name or phone.",
        "args": {"query": "string (required)", "limit": "integer (default 10)"},
        "is_write": False,
    },
    {
        "name": "get_product_info",
        "description": "Look up an item (SKU) or product by name.",
        "args": {"product_name": "string (required)"},
        "is_write": False,
    },
    {
        "name": "list_overdue_parties",
        "description": "List customers with a positive Dr balance and no activity for at least `min_days` days.",
        "args": {"min_days": "integer (default 30)", "limit": "integer (default 15)"},
        "is_write": False,
    },
    {
        "name": "record_payment",
        "description": "WRITE: record a payment received from a customer. Requires user confirmation.",
        "args": {
            "party_name": "string (required)",
            "amount": "number (required, > 0)",
            "mode": "string (Cash / UPI / Bank / Cheque; default Cash)",
            "notes": "string (optional)",
        },
        "is_write": True,
    },
    {
        "name": "get_party_history",
        "description": "Learned party profile from ALL past orders: which items they take, total & last qty, which type/variant, last rate, plus saved notes. Use for 'what does X usually take', 'same as last time', or before an order when unsure.",
        "args": {"party_name": "string (required)", "limit": "integer (default 25)"},
        "is_write": False,
    },
    {
        "name": "get_item_buyers",
        "description": "Which parties buy an item, how much, which type/variant — learned from orders.",
        "args": {"item_name": "string (required)", "limit": "integer (default 15)"},
        "is_write": False,
    },
    {
        "name": "save_memory",
        "description": "Remember a fact/preference/instruction the user tells you, optionally tagged to a party and/or item (e.g. 'AMK Traders always wants Type B side stands'). Saves immediately, no confirmation.",
        "args": {"note": "string (required, the fact in clear words)", "party_name": "string (optional)", "item_name": "string (optional)"},
        "is_write": False,
    },
    {
        "name": "recall_memory",
        "description": "Search notes the user told you earlier (by text and/or party).",
        "args": {"query": "string (optional)", "party_name": "string (optional)", "limit": "integer (default 30)"},
        "is_write": False,
    },
    {
        "name": "call_api",
        "description": "Operate ANY module of the software through its REST API (see API catalog) as the current user — their own permissions apply. GET runs immediately; POST/PUT/PATCH/DELETE ask the user to confirm first. Look up ids with GET calls first (e.g. GET /api/customers/search?q=...). Fields marked * are required.",
        "args": {"method": "GET|POST|PUT|PATCH|DELETE", "path": "e.g. /api/orders/{id} with real ids", "query": "object (optional query params)", "body": "object (JSON body for writes)", "summary": "string — one-line plain description of the change (for writes; shown on the confirm banner)"},
        "is_write": False,
    },
    {
        "name": "teach_item_alias",
        "description": "Learn a correction: when a party writes an item a certain way, which catalog item it really is (e.g. user says 'AI ne galat item liya, X ka matlab Y hai'). Saves immediately.",
        "args": {"party_name": "string (optional; omit = applies to all parties)", "written_as": "string (how the party writes it)", "item_name": "string (correct catalog item)"},
        "is_write": False,
    },
    {
        "name": "list_item_aliases",
        "description": "Show what the assistant has learned about how parties write item names.",
        "args": {"party_name": "string (optional)", "limit": "integer (default 50)"},
        "is_write": False,
    },
    {
        "name": "create_order",
        "description": "WRITE: create a new Pending order for a customer. Requires user confirmation. items = [{item_name, quantity}].",
        "args": {
            "party_name": "string (required)",
            "items": "array of {written_as:string (EXACTLY how the party wrote it, e.g. 'activa stnd blk'), item_name:string (your best guess of the catalog item), quantity:integer (pieces), bags:number (use INSTEAD of quantity when the user says bags/bag/bori, e.g. '2 bag' → bags:2; the server converts to pieces), variant:string (optional; omit to reuse the party's last type)}. The server first applies learned party aliases, so always send written_as.",
            "notes": "string (optional)",
            "order_date": "string YYYY-MM-DD (optional) — set it whenever the user/screenshot gives an order date (Indian D/M/YYYY, e.g. 4/11/2026 = 2026-11-04). Omit = today.",
            "delivery_date": "string YYYY-MM-DD (optional)",
        },
        "is_write": True,
    },
    {
        "name": "add_customer",
        "description": "WRITE: create a new customer record. Requires user confirmation.",
        "args": {
            "name": "string (required)",
            "phone": "string (optional)",
            "city": "string (optional)",
            "location": "string (optional)",
            "address": "string (optional)",
        },
        "is_write": True,
    },
    {
        "name": "mark_dispatch_delivered",
        "description": "WRITE: mark a dispatch slip as Delivered. Requires user confirmation.",
        "args": {"slip_no": "string (required)"},
        "is_write": True,
    },
]

_TOOL_FUNCS: Dict[str, Callable] = {
    "list_pending_orders": tool_list_pending_orders,
    "list_todays_dispatches": tool_list_todays_dispatches,
    "get_ledger_balance": tool_get_ledger_balance,
    "search_customers": tool_search_customers,
    "get_product_info": tool_get_product_info,
    "list_overdue_parties": tool_list_overdue_parties,
    "record_payment": tool_record_payment,
    "create_order": tool_create_order,
    "call_api": tool_call_api,
    "teach_item_alias": tool_teach_item_alias,
    "list_item_aliases": tool_list_item_aliases,
    "get_party_history": tool_get_party_history,
    "get_item_buyers": tool_get_item_buyers,
    "save_memory": tool_save_memory,
    "recall_memory": tool_recall_memory,
    "add_customer": tool_add_customer,
    "mark_dispatch_delivered": tool_mark_dispatch_delivered,
}


# Permission each legacy write tool needs (same keys the REST endpoints use).
_WRITE_PERMS = {"create_order": "add:orders", "record_payment": "add:customerLedger",
                "add_customer": "add:customers", "mark_dispatch_delivered": "edit:orders"}


# Page access (sidebar keys) a user needs for the assistant to touch a module.
# Any one listed key is enough. Unlisted API areas → admin only.
_PAGE_BY_PREFIX = [
    ("/api/admin/dispatch-ledger", ("dispatchLedger",)),
    ("/api/admin/activity-logs", ("adminSettings", "loginAudit")),
    ("/api/dashboard", ("dashboard", "orders")),
    ("/api/orders", ("orders", "newOrder")),
    ("/api/dispatch", ("dispatch", "dispatchLedger")),
    ("/api/estimates", ("estimates",)),
    ("/api/customers", ("customers", "orders", "newOrder")),
    ("/api/payments", ("customers", "dispatchLedger")),
    ("/api/sale-returns", ("customers", "orders")),
    ("/api/products", ("products", "orders", "newOrder")),
    ("/api/items", ("products", "orders", "newOrder", "dispatch", "estimates")),
    ("/api/raw-materials", ("rawMaterials",)),
    ("/api/suppliers", ("suppliers", "vendorLedger", "purchaseCenter")),
    ("/api/supplier-", ("vendorLedger", "purchaseCenter", "suppliers")),
    ("/api/purchase-returns", ("vendorLedger", "purchaseCenter")),
    ("/api/vendor-price-lists", ("vendorPriceLists",)),
    ("/api/price-lists", ("priceLists",)),
    ("/api/reports", ("dailyReport",)),
    ("/api/transport", ("dailyReport",)),
    ("/api/rail-crossings", ("dailyReport",)),
    ("/api/flyovers", ("dailyReport",)),
]
_PAGE_BY_TOOL = {
    "list_pending_orders": ("orders",), "list_todays_dispatches": ("dispatch", "dispatchLedger", "dailyReport"),
    "get_ledger_balance": ("customers",), "search_customers": ("customers", "orders", "newOrder"),
    "get_product_info": ("products", "orders", "newOrder"), "list_overdue_parties": ("customers",),
    "get_party_history": ("orders", "customers"), "get_item_buyers": ("orders", "products"),
    "record_payment": ("customers", "dispatchLedger"), "create_order": ("orders", "newOrder"),
    "teach_item_alias": ("orders", "newOrder"), "list_item_aliases": ("orders", "newOrder"),
    "add_customer": ("customers",), "mark_dispatch_delivered": ("dispatch", "dispatchLedger", "orders"),
}


def _user_pages(user: Dict[str, Any]) -> Optional[set]:
    """None = unrestricted (admin)."""
    if (user or {}).get("role") == "admin":
        return None
    import server
    perms = user.get("permissions")
    return set(perms if isinstance(perms, list) else server.DEFAULT_USER_PERMISSIONS)


def page_allowed(user: Dict[str, Any], name: str, args: Dict[str, Any]) -> bool:
    pages = _user_pages(user)
    if pages is None:
        return True
    if name == "call_api":
        p = "/" + str((args or {}).get("path") or "").split("?")[0].lstrip("/")
        if not p.startswith("/api/"):
            p = "/api" + p
        for prefix, keys in _PAGE_BY_PREFIX:
            if p.startswith(prefix):
                return bool(pages & set(keys))
        return False
    keys = _PAGE_BY_TOOL.get(name)
    return True if keys is None else bool(pages & set(keys))


def needs_confirm(name: str, args: Dict[str, Any]) -> bool:
    if name == "call_api":
        return call_api_needs_confirm(args or {})
    return is_write_tool(name)


def is_write_tool(name: str) -> bool:
    for s in TOOL_SPECS:
        if s["name"] == name:
            return bool(s.get("is_write"))
    return False


async def execute_tool(
    db, name: str, args: Dict[str, Any],
    user: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    fn = _TOOL_FUNCS.get(name)
    if not fn:
        return {"ok": False, "message": f"Unknown tool: {name}"}
    if not page_allowed(user or {}, name, args or {}):
        return {"ok": False, "message": "You don't have access to this section. Ask an admin to grant page access."}
    try:
        if name in _WRITE_PERMS:
            import server
            if not server.has_action_permission(user or {}, _WRITE_PERMS[name]):
                return {"ok": False, "message": "You don't have permission for this. Ask an admin to grant access."}
        # Only pass `user` to write tools (and call_api, which acts as the user)
        if is_write_tool(name) or name == "call_api":
            return await fn(db, **(args or {}), user=user)
        return await fn(db, **(args or {}))
    except TypeError as e:
        return {"ok": False, "message": f"Bad arguments for {name}: {e}"}
    except Exception as e:
        logger.exception("Tool %s failed", name)
        return {"ok": False, "message": f"Tool error: {e}"}


def human_intent(name: str, args: Dict[str, Any]) -> str:
    """Short one-line description of what a write tool would do — shown
    on the confirmation banner in the chatbot."""
    if name == "call_api":
        return str(args.get("summary") or f"{args.get('method')} {args.get('path')}")
    if name == "record_payment":
        return f"Record ₹{args.get('amount')} payment from {args.get('party_name')} ({args.get('mode', 'Cash')})"
    if name == "create_order":
        items = args.get("items") or []
        summary = ", ".join(
            f"{it.get('quantity')}× {it.get('item_name')}" for it in items[:3]
        )
        if len(items) > 3:
            summary += f" +{len(items) - 3} more"
        od = parse_order_date(args.get("order_date"))
        when = f" · order date {od[8:10]}/{od[5:7]}/{od[:4]}" if od else " · order date today"
        return f"Create order for {args.get('party_name')}{when} — {summary}"
    if name == "add_customer":
        return f"Add customer '{args.get('name')}' ({args.get('phone', '—')})"
    if name == "mark_dispatch_delivered":
        return f"Mark dispatch slip #{args.get('slip_no')} as Delivered"
    return f"Execute {name}"
