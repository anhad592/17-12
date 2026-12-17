"""AI Assistant service — floating chatbot + on-demand summaries.

Uses the Emergent Universal LLM key via emergentintegrations. Chat
sessions are persisted in MongoDB (`ai_chat_sessions` + `ai_chat_messages`
collections) so multi-turn conversations survive page reloads.

- Feature A: multi-turn chat assistant that can answer questions about
  orders, dispatches, customers, ledger balances etc. Streams responses
  via SSE for perceived speed.
- Feature C: on-demand AI summaries of ledger / dispatch data.

The voice-order flow (feature B) is already served by
`parse_voice_order_with_items` in server.py and is unchanged here.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

from emergentintegrations.llm.chat import (
    ImageContent,
    LlmChat,
    StreamDone,
    TextDelta,
    UserMessage,
)

logger = logging.getLogger("ai_service")

import re as _re
_KEY_RE = _re.compile(r"key=[^&\s'\"]+")


def _redact(x) -> str:
    """Strip API keys that provider error URLs may carry (?key=...).
    Rate-limit errors become a short, friendly message."""
    t = str(x)
    if "429" in t or "RateLimit" in t or "RESOURCE_EXHAUSTED" in t:
        return ("Gemini usage limit reached on your Google API key (free tier allows only a few "
                "requests per minute). Please wait a minute, or enable billing in Google AI Studio "
                "to remove the limit.")
    return _KEY_RE.sub("key=***", t)

# Chatbot + summaries run on Google Gemini with the owner's own key
# (GEMINI_API_KEY), billed by Google directly.
CHAT_PROVIDER = "gemini"
CHAT_MODEL = "gemini-3-flash-preview"
API_KEY_ENV = "GEMINI_API_KEY"

# For structured / one-shot tasks (summaries) a faster & cheaper mini is
# fine and keeps latency low.
SUMMARY_MODEL = "gemini-3-flash-preview"


# ==================================================================
# Chat sessions — persistent multi-turn conversations
# ==================================================================
CHAT_SYSTEM_PROMPT = """You are the JK Products factory floor assistant — a smart, concise co-pilot for a two-wheeler spare-parts manufacturing and dispatch business.

You help the admin/operator with:
- Order & dispatch questions ("how many pending orders for AMK?", "what did we ship yesterday?").
- Ledger & payment context ("who owes the most?", "any overdue parties?").
- Inventory & product questions ("bag size for M8 nut", "stock of raw material X").
- Voice-order hints in English / Hindi / Hinglish.
- Everyday operational Q&A on the factory floor.

Style:
- Reply in the SAME language / script the user used (English, Hindi, or Hinglish written in Roman script).
- Be brief and action-oriented. Bullet points for lists. Use bold for numbers / party names.
- Use Indian number formatting (1,23,456) and the ₹ symbol for currency.
- If you don't know a factual answer (e.g., real-time DB data you weren't given), say so and suggest which page in the app to open (Orders, Dispatch Center, Customer Ledger, Vendor Ledger, Products, etc.).
- Never fabricate order/slip/GR numbers. Never claim to have queried the DB unless the user has explicitly pasted data.

Keep replies short — usually under 6 lines — unless the user asks for depth."""


async def _get_or_create_session(db, session_id: Optional[str], user_id: str) -> Dict[str, Any]:
    """Return an existing session doc or create a new one. Idempotent."""
    if session_id:
        doc = await db.ai_chat_sessions.find_one(
            {"id": session_id, "user_id": user_id}, {"_id": 0}
        )
        if doc:
            return doc
    sid = session_id or str(uuid.uuid4())
    doc = {
        "id": sid,
        "user_id": user_id,
        "title": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.ai_chat_sessions.insert_one(dict(doc))
    return doc


async def _load_history(db, session_id: str, limit: int = 40) -> List[Dict[str, Any]]:
    """Load last N messages for the session, oldest first."""
    cur = (
        db.ai_chat_messages.find(
            {"session_id": session_id}, {"_id": 0}
        )
        .sort("created_at", 1)
        .limit(limit)
    )
    return await cur.to_list(length=limit)


async def _save_message(
    db,
    session_id: str,
    role: str,
    content: str,
) -> Dict[str, Any]:
    doc = {
        "id": str(uuid.uuid4()),
        "session_id": session_id,
        "role": role,
        "content": content,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.ai_chat_messages.insert_one(dict(doc))
    await db.ai_chat_sessions.update_one(
        {"id": session_id},
        {"$set": {"updated_at": doc["created_at"]}},
    )
    return doc


def _build_chat(session_id: str, history: List[Dict[str, Any]]) -> LlmChat:
    """Instantiate a fresh LlmChat and seed it with prior messages so the
    model has context. LlmChat maintains its own in-memory history for
    subsequent turns during this request."""
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    chat = LlmChat(
        api_key=api_key,
        session_id=session_id,
        system_message=CHAT_SYSTEM_PROMPT,
    ).with_model(CHAT_PROVIDER, CHAT_MODEL)
    # Note: LlmChat doesn't expose a public "seed history" API. We rely
    # on our own DB history + fresh instances per HTTP request. To give
    # the model context of past turns, we prepend the last few Q/A into
    # the user's next message when the client asks. Simpler & robust.
    return chat


def _format_context(history: List[Dict[str, Any]], max_turns: int = 8) -> str:
    """Take the last N turns and format them as a compact context block
    the model receives inside the user message."""
    tail = history[-(max_turns * 2):] if history else []
    if not tail:
        return ""
    lines = ["Previous conversation:"]
    for m in tail:
        role = "User" if m["role"] == "user" else "Assistant"
        content = (m.get("content") or "").strip()
        if not content:
            continue
        # Keep each turn compact
        if len(content) > 600:
            content = content[:600] + "…"
        lines.append(f"{role}: {content}")
    lines.append("")
    return "\n".join(lines)


async def chat_stream(
    db,
    user: Dict[str, Any],
    session_id: Optional[str],
    user_text: str,
) -> AsyncIterator[Dict[str, Any]]:
    """Async generator that yields SSE-friendly dicts:
        {"type": "session", "session_id": ...}
        {"type": "delta", "text": "..."}
        {"type": "done", "assistant_message_id": ...}
        {"type": "error", "message": "..."}

    Persists both the user question and the assistant's final answer.
    """
    if not user_text or not user_text.strip():
        yield {"type": "error", "message": "Message is empty"}
        return

    user_id = str(user.get("id") or user.get("email") or "anon")
    try:
        sess = await _get_or_create_session(db, session_id, user_id)
    except Exception as e:
        logger.error("Failed to open chat session: %s", _redact(e))
        yield {"type": "error", "message": f"Session error: {_redact(e)}"}
        return

    session_id = sess["id"]
    yield {"type": "session", "session_id": session_id, "title": sess.get("title")}

    # Persist the user message first so it survives a mid-stream disconnect
    await _save_message(db, session_id, "user", user_text.strip())

    # Auto-title the session on the very first user message
    if not sess.get("title"):
        title = user_text.strip().splitlines()[0][:60]
        await db.ai_chat_sessions.update_one(
            {"id": session_id}, {"$set": {"title": title}}
        )

    # Rebuild history (excluding the just-saved user message so we can
    # send it as the "current turn" instead of context)
    history = await _load_history(db, session_id, limit=40)
    prior = history[:-1] if history and history[-1].get("role") == "user" else history

    try:
        chat = _build_chat(session_id, prior)
    except Exception as e:
        yield {"type": "error", "message": _redact(e)}
        return

    context = _format_context(prior)
    prompt = user_text.strip()
    if context:
        prompt = f"{context}\nUser: {prompt}"

    collected: List[str] = []
    try:
        async for event in chat.stream_message(UserMessage(text=prompt)):
            if isinstance(event, TextDelta):
                collected.append(event.content)
                yield {"type": "delta", "text": event.content}
            elif isinstance(event, StreamDone):
                break
    except Exception as e:
        logger.error("LLM stream failed: %s", _redact(e))
        yield {"type": "error", "message": f"LLM error: {_redact(e)}"}
        # Still persist whatever we managed to collect so history stays consistent
        if collected:
            msg = await _save_message(
                db, session_id, "assistant", "".join(collected)
            )
            yield {"type": "done", "assistant_message_id": msg["id"]}
        return

    final = "".join(collected).strip()
    if not final:
        yield {"type": "error", "message": "Empty response from model"}
        return
    msg = await _save_message(db, session_id, "assistant", final)
    yield {"type": "done", "assistant_message_id": msg["id"]}


async def list_sessions(db, user_id: str, limit: int = 30) -> List[Dict[str, Any]]:
    cur = (
        db.ai_chat_sessions.find({"user_id": user_id}, {"_id": 0})
        .sort("updated_at", -1)
        .limit(limit)
    )
    return await cur.to_list(length=limit)


async def get_session_messages(
    db, session_id: str, user_id: str
) -> List[Dict[str, Any]]:
    sess = await db.ai_chat_sessions.find_one(
        {"id": session_id, "user_id": user_id}, {"_id": 0}
    )
    if not sess:
        return []
    return await _load_history(db, session_id, limit=200)


async def delete_session(db, session_id: str, user_id: str) -> None:
    await db.ai_chat_sessions.delete_one({"id": session_id, "user_id": user_id})
    await db.ai_chat_messages.delete_many({"session_id": session_id})


# ==================================================================
# On-demand summaries (feature C)
# ==================================================================
LEDGER_SUMMARY_SYSTEM = """You are the JK Products factory floor assistant.

The user has just opened a party's ledger. Given a compact JSON of the
ledger (opening/closing balance, period totals, and per-row transactions),
write a SHORT natural-language summary suitable to read at a glance on
the shop floor.

Structure (max 6 bullets total):
- One-line headline: e.g. "Party is ₹X Dr as of {end_date}."
- Money flow: total dispatched vs total received in the period.
- Notable activity: largest 1–2 dispatches / payments (date + amount).
- Trend / concern: growing debit, long silent stretch, or "all clean".
- Suggested action (only if warranted): "collect ₹X — overdue since …",
  "confirm bill amount", etc. Do NOT invent facts.

Style:
- Use ₹ and Indian number formatting.
- Reply in the language the user's app is in (default English).
- Never invent slip numbers, dates or amounts — quote what's in the JSON.
- Keep it under ~100 words."""


DISPATCH_SUMMARY_SYSTEM = """You are the JK Products factory floor assistant.

The user has opened the Dispatch Report page. Given a compact JSON of
today's / the period's dispatches (per-slip totals + optional
per-item breakdown), write a SHORT operational summary.

Structure (max 6 bullets total):
- Headline: total slips + total pcs + total bill amount for the period.
- Top parties by amount (top 2–3, one line each).
- Any anomalies: parties with unusually large amounts, missing bag counts,
  missing private marks, GR numbers not filled.
- Suggested next actions.

Style rules — same as ledger summary."""


async def _summarize(system_prompt: str, payload: Dict[str, Any]) -> str:
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    chat = LlmChat(
        api_key=api_key,
        session_id=f"summary-{uuid.uuid4()}",
        system_message=system_prompt,
    ).with_model(CHAT_PROVIDER, SUMMARY_MODEL)
    text = f"Data (JSON):\n```json\n{json.dumps(payload, ensure_ascii=False, default=str)[:8000]}\n```\n\nSummarize now."
    reply = await chat.send_message(UserMessage(text=text))
    raw = reply if isinstance(reply, str) else getattr(reply, "content", str(reply))
    return (raw or "").strip()


async def summarize_ledger(payload: Dict[str, Any]) -> str:
    return await _summarize(LEDGER_SUMMARY_SYSTEM, payload)


async def summarize_dispatch(payload: Dict[str, Any]) -> str:
    return await _summarize(DISPATCH_SUMMARY_SYSTEM, payload)


# ==================================================================
# Tool-calling agent — plan → confirm-if-write → execute → respond
# ==================================================================
import ai_tools as _tools

# In-memory registry of pending write actions awaiting user confirmation.
# Keyed by action_id → {user_id, tool, args, created_at}
_PENDING: Dict[str, Dict[str, Any]] = {}


def _tool_specs_prompt() -> str:
    lines = ["Available tools:"]
    for s in _tools.TOOL_SPECS:
        write_flag = " [WRITE - needs confirmation]" if s.get("is_write") else ""
        lines.append(f"- {s['name']}{write_flag}: {s['description']}")
        for k, v in (s.get("args") or {}).items():
            lines.append(f"    · {k}: {v}")
    lines.append("\nAPI catalog for call_api (METHOD path ?query-params body{field*=required:type}):")
    lines.append(_tools.api_catalog_prompt())
    return "\n".join(lines)


PLANNER_SYSTEM = f"""You are the JK Products factory assistant's PLANNER.

You are ALSO a full general-purpose AI assistant (like ChatGPT/Gemini): you can answer ANY question — general knowledge, maths, business advice, writing messages/letters, translation, explanations, coding, GST/accounting questions, etc. You are NOT limited to the software.

Given a user message, decide whether to (a) call ONE of the available tools to fetch/change/remember factory data, or (b) reply directly with a complete, helpful answer (any general topic, chit-chat, advice).

{{tool_specs}}

Return STRICT JSON matching one of these shapes — no prose, no markdown, no code fences, JUST JSON:

  {{{{"action": "tool", "tool": "<tool_name>", "args": {{{{...}}}}}}}}

  {{{{"action": "reply", "text": "<direct reply to user in their language>"}}}}

{{memory}}

Rules:
- Only pick a tool if the user is clearly asking for factory data or an operation. Otherwise use "reply" and give a full, well-explained answer (no word limit for general questions).
- LEARNING: whenever the user TELLS you a fact, preference, rule or instruction worth remembering (about a party, an item, rates, types/variants, delivery habits, anything), call save_memory with a clear note and the party_name / item_name it belongs to.
- Use the "Things you have learned" list above as your memory; use get_party_history to learn from past orders (what a party takes, which type, how much). For "same as last time" / "usual order", call get_party_history first.
- FULL CONTROL: you can run every module (orders edit/cancel/status, dispatch, payments, purchases, supplier/vendor ledger, sale/purchase returns, customers, items, products, raw materials, price lists, vendor price lists, estimates, transport, reports) via call_api. You work in STEPS: call GET endpoints to find ids/data first; you will see each result under "Results so far" and can then call the next tool. Use real ids from results — never invent ids. When you have what you need, return action "reply" with the final, well-formatted answer.
- For a call_api write, put a clear one-line "summary" of the exact change (party, items, amounts) — the user must confirm it. If a result says permission denied, tell the user they need access from the admin.
- ORDERS: when the user gives a party name and item(s) with quantity/bags, call create_order DIRECTLY — the confirm card IS the confirmation. Never ask "shall I create it? yes/no" in text, and never answer with an empty reply. A new message with a party + items is a NEW order, even if earlier messages were about something else.
- ORDER DATE: if the user or the screenshot mentions an order date ("order date 4/11/2026", "4-11", "kal ka order"), ALWAYS pass order_date as YYYY-MM-DD. Dates are Indian style D/M/YYYY (4/11/2026 = 4 November 2026 = 2026-11-04). If the year is missing use the current year. Today's date is given at the top of the message.
- When creating an order, if the user doesn't say the type/variant, omit it — the system reuses the party's last type automatically.
- For write tools you STILL propose the tool call — the system will ask the user to confirm before executing.
- Numbers must be numbers (not strings). Missing optional args must be omitted.
- If the user's request is ambiguous (e.g. missing party name), pick a search tool first OR reply asking for clarification.
- Reply text should match the language / script the user used.
"""

RESPONDER_SYSTEM = """You are the JK Products factory assistant.

You will receive:
- The user's original question.
- The RESULT of a tool call executed on their behalf (JSON).
Compose a SHORT natural-language reply that presents the result clearly.

Rules:
- Reply in the same language / script the user used.
- Use ₹ + Indian number formatting for money.
- Bullet points or a compact table style for lists (max 8 rows shown).
- If the tool result has `ok: false`, empathically say what went wrong and how the user can fix it (e.g. try a different party name).
- Never invent data that isn't in the tool result.
- Keep it concise unless the user asked for detail; for party history give the useful patterns (top items, usual qty, usual type, last rate/date).
- After save_memory, confirm in one short line what you will remember."""


IMAGE_HINT = (
    "\n\nA SCREENSHOT/PHOTO is attached to this message (e.g. a WhatsApp order, a handwritten "
    "list or a bill). Read it carefully: find the party/customer name and every item line with its "
    "quantity. If the user wants an order (or the image is clearly an order), call create_order with "
    "party_name and items=[{written_as, item_name, quantity}] — written_as = the item text EXACTLY as "
    "written in the image, item_name = your best catalog guess (quantity as integer pieces). The server "
    "auto-applies what it learned about how this party writes items. "
    "If the party name is not visible and the user did not type it, reply asking for the party name "
    "and list the items you read."
)
MAX_IMAGE_BYTES = 7_500_000
MAX_AGENT_STEPS = 6
_RETRY_WAITS = (2, 5, 10)  # seconds; Gemini free tier returns 429 on bursts


def _is_rate_limit(e: Exception) -> bool:
    t = str(e)
    return "429" in t or "RateLimit" in t or "RESOURCE_EXHAUSTED" in t


async def _send_with_retry(chat: LlmChat, msg: UserMessage):
    for wait in (*_RETRY_WAITS, None):
        try:
            return await chat.send_message(msg)
        except Exception as e:
            if wait is None or not _is_rate_limit(e):
                raise
            logger.info("Gemini rate-limited, retrying in %ss", wait)
            await asyncio.sleep(wait)


def prepare_image(image_b64: str) -> str:
    """Validate + downscale an uploaded screenshot. Returns raw JPEG base64."""
    import base64
    import io
    from PIL import Image
    data = image_b64.split(",", 1)[1] if image_b64.startswith("data:") else image_b64
    try:
        raw = base64.b64decode(data, validate=False)
        img = Image.open(io.BytesIO(raw))
        img = img.convert("RGB")
    except Exception:
        raise ValueError("Could not read the image. Please share a PNG or JPEG screenshot.")
    img.thumbnail((2048, 2048))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    out = base64.b64encode(buf.getvalue()).decode()
    if len(out) > MAX_IMAGE_BYTES:
        raise ValueError("Image is too large. Please share a smaller screenshot.")
    return out


async def _planner(user_text: str, history: List[Dict[str, Any]],
                   image_b64: Optional[str] = None, db=None,
                   scratch: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Ask the LLM to pick a tool or reply. Returns a parsed dict."""
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    mem_lines = await _tools.recent_memory_lines(db) if db is not None else []
    memory = ("Things you have learned (saved memory, newest first):\n" + "\n".join(mem_lines)) if mem_lines else "Things you have learned: (nothing saved yet)"
    sys_prompt = PLANNER_SYSTEM.format(tool_specs=_tool_specs_prompt(), memory=memory)
    chat = LlmChat(
        api_key=api_key,
        session_id=f"plan-{uuid.uuid4()}",
        system_message=sys_prompt,
    ).with_model(CHAT_PROVIDER, CHAT_MODEL)
    ctx = _format_context(history, max_turns=12)
    from lib.dates import today_iso as _today
    prompt = f"Today's date: {_today('Asia/Kolkata')}\n" + (f"{ctx}\n" if ctx else "") + f"User: {user_text.strip()}"
    if image_b64:
        prompt += IMAGE_HINT
    if scratch:
        prompt += "\n\nResults so far (tools you already called for THIS request, in order):"
        for i, st in enumerate(scratch, 1):
            res = json.dumps(st["result"], ensure_ascii=False, default=str)
            prompt += f"\n{i}. {st['tool']} {json.dumps(st['args'], ensure_ascii=False, default=str)}\n   -> {res[:7000]}"
        prompt += "\nDecide the NEXT step (another tool) or give the final reply."
    prompt += "\n\nReturn JSON only."
    files = [ImageContent(image_base64=image_b64)] if image_b64 else None
    reply = await _send_with_retry(chat, UserMessage(text=prompt, file_contents=files) if files
                                   else UserMessage(text=prompt))
    raw = reply if isinstance(reply, str) else getattr(reply, "content", str(reply))
    raw = (raw or "").strip()
    # Strip ```json fences if the model added them anyway
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
        raw = raw.strip()
    try:
        return json.loads(raw)
    except Exception:
        # Fallback: treat as reply
        return {"action": "reply", "text": raw}


async def _responder_stream(
    user_text: str, tool_name: str, tool_result: Dict[str, Any]
) -> AsyncIterator[Any]:
    api_key = os.environ.get(API_KEY_ENV)
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not configured")
    chat = LlmChat(
        api_key=api_key,
        session_id=f"resp-{uuid.uuid4()}",
        system_message=RESPONDER_SYSTEM,
    ).with_model(CHAT_PROVIDER, SUMMARY_MODEL)
    prompt = (
        f"User asked: {user_text}\n\n"
        f"Tool: {tool_name}\n"
        f"Tool result (JSON):\n```json\n"
        f"{json.dumps(tool_result, ensure_ascii=False, default=str)[:6000]}\n```\n\n"
        "Reply now."
    )
    for wait in (*_RETRY_WAITS, None):
        started = False
        try:
            async for event in chat.stream_message(UserMessage(text=prompt)):
                started = True
                yield event
            return
        except Exception as e:
            if started or wait is None or not _is_rate_limit(e):
                raise
            logger.info("Gemini rate-limited (responder), retrying in %ss", wait)
            await asyncio.sleep(wait)


async def agent_stream(
    db, user: Dict[str, Any], session_id: Optional[str], user_text: str,
    confirm_action_id: Optional[str] = None,
    image_base64: Optional[str] = None,
    item_overrides: Optional[Dict[str, str]] = None,
    qty_overrides: Optional[Dict[str, int]] = None,
) -> AsyncIterator[Dict[str, Any]]:
    """Main agent loop with tool-calling. Yields SSE-ready dicts:
        {type: session, session_id}
        {type: reply_delta, text}          — direct chat reply tokens
        {type: tool_call, tool, args}      — informational
        {type: confirm, action_id, tool, args, intent}  — pause for confirm
        {type: tool_result, tool, result}  — after execution
        {type: reply_delta, text}          — natural-language responder
        {type: done, assistant_message_id}
        {type: error, message}
    """
    image_b64: Optional[str] = None
    if image_base64 and not confirm_action_id:
        try:
            image_b64 = prepare_image(image_base64)
        except ValueError as e:
            yield {"type": "error", "message": str(e)}
            return
        if not (user_text or "").strip():
            user_text = "Create an order from this screenshot"
    if not user_text or not user_text.strip():
        yield {"type": "error", "message": "Message is empty"}
        return

    user_id = str(user.get("id") or user.get("email") or "anon")
    try:
        sess = await _get_or_create_session(db, session_id, user_id)
    except Exception as e:
        logger.error("Failed to open agent session: %s", _redact(e))
        yield {"type": "error", "message": f"Session error: {_redact(e)}"}
        return
    session_id = sess["id"]
    yield {"type": "session", "session_id": session_id, "title": sess.get("title")}

    # ---- Confirmation continuation? ----
    if confirm_action_id:
        pending = _PENDING.pop(confirm_action_id, None)
        if not pending or pending.get("user_id") != user_id:
            yield {"type": "error", "message":
                   "This action is no longer pending. Please try again."}
            return
        tool = pending["tool"]
        args = pending["args"] or {}
        if tool == "create_order" and qty_overrides:
            # user fixed a quantity on the confirm banner
            items = [dict(r) for r in args.get("items") or []]
            for k, q in qty_overrides.items():
                try:
                    i, qn = int(k), int(q)
                except (TypeError, ValueError):
                    continue
                if 0 <= i < len(items) and qn > 0:
                    items[i]["quantity"] = qn
            args = {**args, "items": items}
        if tool == "create_order" and item_overrides:
            # user corrected the AI's item choice on the confirm banner → learn it
            items = [dict(r) for r in args.get("items") or []]
            for k, iid in item_overrides.items():
                try:
                    i = int(k)
                except (TypeError, ValueError):
                    continue
                if not (0 <= i < len(items)) or not iid:
                    continue
                if iid == "__remove__":
                    items[i]["_removed"] = True  # user deleted this line on the banner
                elif iid != items[i].get("item_id"):
                    items[i]["item_id"], items[i]["corrected"] = iid, True
            items = [r for r in items if not r.get("_removed")]
            if not items:
                _PENDING.pop(confirm_action_id, None)
                txt = "All items were removed, so no order was created."
                yield {"type": "reply_delta", "text": txt}
                msg = await _save_message(db, session_id, "assistant", txt)
                yield {"type": "done", "assistant_message_id": msg["id"]}
                return
            args = {**args, "items": items}
        # persist the user's confirmation message
        confirm_msg = user_text.strip() or f"Confirmed: {_tools.human_intent(tool, args)}"
        await _save_message(db, session_id, "user", confirm_msg)
        yield {"type": "tool_call", "tool": tool, "args": args}
        result = await _tools.execute_tool(db, tool, args, user=user)
        yield {"type": "tool_result", "tool": tool, "result": result}
        # Stream natural language reply
        collected: List[str] = []
        try:
            async for event in _responder_stream(confirm_msg, tool, result):
                if isinstance(event, TextDelta):
                    collected.append(event.content)
                    yield {"type": "reply_delta", "text": event.content}
                elif isinstance(event, StreamDone):
                    break
        except Exception as e:
            yield {"type": "error", "message": f"LLM error: {_redact(e)}"}
        final = "".join(collected).strip() or (result.get("message") or "Done.")
        if not collected:
            yield {"type": "reply_delta", "text": final}
        msg = await _save_message(db, session_id, "assistant", final)
        yield {"type": "done", "assistant_message_id": msg["id"]}
        return

    # ---- Fresh user turn ----
    await _save_message(db, session_id, "user",
                        user_text.strip() + (" [📷 screenshot attached]" if image_b64 else ""))
    if not sess.get("title"):
        title = user_text.strip().splitlines()[0][:60]
        await db.ai_chat_sessions.update_one(
            {"id": session_id}, {"$set": {"title": title}}
        )
    history = await _load_history(db, session_id, limit=30)
    prior = history[:-1] if history and history[-1].get("role") == "user" else history

    scratch: List[Dict[str, Any]] = []
    empty_retry = False
    for _step in range(MAX_AGENT_STEPS):
        try:
            plan = await _planner(user_text, prior, image_b64, db=db, scratch=scratch)
        except Exception as e:
            logger.error("Planner failed: %s", _redact(e))
            yield {"type": "error", "message": f"Planner error: {_redact(e)}"}
            return

        action = (plan or {}).get("action") or "reply"

        # ---- Final / direct reply ----
        if action != "tool" and not str(plan.get("text") or "").strip() and not empty_retry:
            # planner gave an empty answer → one more try with a nudge
            empty_retry = True
            scratch.append({"tool": "-", "args": {}, "result": {
                "note": "Your previous answer was EMPTY. Either call the right tool (e.g. create_order when the "
                        "user gives a party + items) or reply with real text."}})
            continue
        if action != "tool":
            reply = str(plan.get("text") or "").strip() or (
                "Sorry, I couldn't work that out. Please write it again, e.g. 'PARTY NAME, 2 bag centre stand "
                "splendor, order date 5/11'.")
            yield {"type": "reply_delta", "text": reply}
            msg = await _save_message(db, session_id, "assistant", reply)
            yield {"type": "done", "assistant_message_id": msg["id"]}
            return

        tool = plan.get("tool") or ""
        args = plan.get("args") or {}
        if tool not in _tools._TOOL_FUNCS:
            scratch.append({"tool": tool, "args": args, "result": {"ok": False, "message": "Unknown tool"}})
            continue

        yield {"type": "tool_call", "tool": tool, "args": args}

        # ---- Write → require confirmation ----
        if _tools.needs_confirm(tool, args):
            action_id = str(uuid.uuid4())
            _PENDING[action_id] = {
                "user_id": user_id,
                "tool": tool,
                "args": args,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            preview = None
            if tool == "create_order":
                preview = await _tools.preview_create_order(db, args)
                if preview.get("rows"):
                    # lock in the resolved items so Confirm creates exactly what was shown
                    args = {**args, "items": [
                        {"written_as": r["written_as"], "item_name": r["item_name"] or r["written_as"],
                         "item_id": r["item_id"], "quantity": r["quantity"], "variant": r["variant"],
                         "description": r["description"]} for r in preview["rows"]]}
                    _PENDING[action_id]["args"] = args
            intent = _tools.human_intent(tool, args)
            pending_note = f"⚙️  Ready to: {intent}. Please confirm."
            yield {"type": "confirm", "action_id": action_id,
                   "tool": tool, "args": args, "intent": intent, "preview": preview}
            yield {"type": "reply_delta", "text": pending_note}
            msg = await _save_message(db, session_id, "assistant", pending_note)
            yield {"type": "done", "assistant_message_id": msg["id"]}
            return

        # ---- Read → execute, feed result back to the planner ----
        result = await _tools.execute_tool(db, tool, args, user=user)
        yield {"type": "tool_result", "tool": tool, "result": result}
        scratch.append({"tool": tool, "args": args, "result": result})

    # Step budget used up → summarise what we have
    last = scratch[-1] if scratch else {"tool": "-", "result": {}}
    collected: List[str] = []
    try:
        async for event in _responder_stream(user_text, last["tool"], {"steps": scratch}):
            if isinstance(event, TextDelta):
                collected.append(event.content)
                yield {"type": "reply_delta", "text": event.content}
            elif isinstance(event, StreamDone):
                break
    except Exception as e:
        yield {"type": "error", "message": f"LLM error: {_redact(e)}"}
    final = "".join(collected).strip() or "Done."
    if not collected:
        yield {"type": "reply_delta", "text": final}
    msg = await _save_message(db, session_id, "assistant", final)
    yield {"type": "done", "assistant_message_id": msg["id"]}


async def cancel_pending(action_id: str, user_id: str) -> bool:
    p = _PENDING.get(action_id)
    if not p or p.get("user_id") != user_id:
        return False
    _PENDING.pop(action_id, None)
    return True
