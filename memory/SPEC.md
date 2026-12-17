# JK Products — Factory Order Management ERP (clone of github.com/anhad592/1.0.8, now v1.0.10)
Code copied unchanged from repo 1.0.8 (CRA/craco React frontend in /app/frontend, FastAPI monolith /app/backend/server.py).
Original repo notes: memory/PRD_original_1.0.8.md.

## Deviations from the original
- Fresh DB: seed creates `admin` (ADMIN_INITIAL_PASSWORD) and the original operator `user`/`user123` (USER_INITIAL_PASSWORD). The original JK1 demo seed was removed. Default products + 388 item SKUs auto-seed (original behaviour).
- Login OTP emails go via Emergent managed email (backend/emailer.py, sender name "JK Products") instead of Gmail SMTP; recipient = backup settings send_to, else the user's email. OTP code is also logged server-side (original behaviour). Daily backup email still uses Gmail SMTP settings (unconfigured by default).
- AI chatbot + ledger/dispatch summaries use Google Gemini (`gemini-3-flash-preview`) with the owner's own GEMINI_API_KEY (ai_service.py). Voice agent + speech-to-text still use EMERGENT_LLM_KEY. The owner's key has no quota for gemini-3.1-pro-preview (429).
- package.json gained `"dev": "craco start"` so supervisor's `yarn dev` runs CRA.

## Auth
POST /api/auth/login {email: email-or-username, password} → {token,user} or {otp_required, challenge_id}. Bearer token in localStorage `foms_token`. Roles admin/user with per-module page access + add/edit/delete permissions.
Routes: /login, dashboard, customers, products, orders, new order, dispatch, dispatch ledger, /reports/daily (Transport tab inside), ledgers, price lists, purchase center, admin users/settings (Backup & Restore).

## AI chatbot screenshot → order (added)
- Chatbot (floating "AI" panel, components/AIChatbot.jsx) has an image button (testid ai-chatbot-image-btn) + paste support. The image is downscaled client-side and sent as `image_base64` in POST /api/ai/chat/stream.
- Backend ai_service.agent_stream → prepare_image (Pillow, ≤2048px JPEG) → Gemini planner reads party + items from the image → proposes create_order → user must Confirm (existing confirmation flow) before the order is written.
- Test fixture image: /app/tests/fixtures/order_screenshot.png (party ARUN SPRING, items SEAT KUNDA GLAMOUR ZIG ZAG BS6 FIX (H) PC ×50, SIDE STAND TVS RADEON ×20).

## AI assistant — full control + learning (added)
- Chatbot = general-purpose AI (any topic) + factory operator. Multi-step agent (ai_service.agent_stream, MAX_AGENT_STEPS=6): planner (Gemini) picks a tool, sees results, chains more tools, then replies.
- `call_api` tool (ai_tools.py) operates EVERY module via the app's own REST API in-process (httpx ASGITransport) using a JWT for the logged-in user → server permission checks apply. Catalog auto-built from OpenAPI (114 routes); blocked: auth/users/permissions/settings/backup/attestations/ai/voice/import/export.
- GET (and compute-only POSTs) run immediately; POST/PUT/PATCH/DELETE always need the user's Confirm.
- Per-user rights: page access (user.permissions or DEFAULT_USER_PERMISSIONS) checked per tool/API prefix (_PAGE_BY_PREFIX/_PAGE_BY_TOOL); legacy write tools check add:/edit: keys (_WRITE_PERMS). Admin unrestricted.
- Learning: get_party_history / get_item_buyers compute from all orders (items, qty, variant/type, last rate/date); save_memory / recall_memory store notes in `ai_memory` (party/item tagged; linked only on close name match); recent 60 notes injected into planner prompt. create_order reuses the party's last variant per item.
- Gemini free-tier 429s: auto retry (2/5/10s) then friendly message.
- AI Voice button removed from Layout (VoiceAgent.jsx kept, unmounted). AIChatbot mounted in Layout (testid ai-chatbot-fab).

## Item-name auto-learning (party-wise) (added)
- Collection `ai_item_aliases` {customer_id, party_name, written_as, written_norm, item_id, item_name, count, corrected}. create_order rows carry `written_as` (exact text the party wrote) + AI guess `item_name`.
- Resolution (ai_tools.resolve_order_rows): explicit item_id → learned party alias → learned global alias → fuzzy(AI guess) → fuzzy(written).
- Before confirm, chat shows preview rows (testids ai-order-preview, ai-order-row-{i}, -change-btn-, -delete-btn-, -undo-btn-, -search-, -option-{i}-{itemId}, -source-). "Delete" drops a line (sent as item_overrides {i: "__remove__"}); if all lines are removed, no order is created. User can "Change" the item; Confirm sends `item_overrides` {index: item_id} → order created with the corrected item and alias learned with weight 3 (corrected=true). Every confirmed AI order learns aliases (weight 1).
- Chat correction: tool teach_item_alias ("X party jab 'abc' likhe to matlab ITEM"); list_item_aliases shows what's learned. get_party_history includes learned_item_names.

## Backup includes AI learning (added)
- Backup ZIP dumps every collection, so ai_memory, ai_item_aliases, ai_chat_sessions, ai_chat_messages are always included; restore reloads them.
- New: GET /api/admin/backup/download (admin, full ZIP file) + GET /api/admin/backup/ai-summary (counts). Settings → Backup & Restore shows "AI memory & learning" counts (testid backup-ai-summary) and a "Download backup" button (testid backup-download-btn). Daily emailed backup still needs Gmail settings.

## AI Learning page (added)
- Route /admin/ai-learning (Settings → "AI Learning", nav testid nav-ai-learning). New grantable page key `aiLearning` (admin always; staff only if granted in Users → Manage access).
- API: GET /api/ai-learning?q= → {parties:[{key, customer_id, party_name, aliases[], notes[]}], total_aliases, total_notes}; PATCH/DELETE /api/ai-learning/aliases/{id} (body {written_as?, item_id?} — changing the item marks corrected, count≥3); PATCH/DELETE /api/ai-learning/notes/{id} ({note}). Blocked from the AI's call_api tool.
- UI testids: ai-learning-page, -search-input, -party-{key}, -alias-{id} (+ -edit-btn-, -delete-btn-, -save-btn-, -written-input-), ai-learning-item-search / -item-option-{itemId}, -note-{id} (+ -edit-btn-, -delete-btn-, -input-, -save-btn-), -delete-dialog / -delete-confirm-btn.

## Learning from manual orders (added)
- resolve_order_rows order: explicit item_id → learned party alias → **party habit** (items this party ordered in ANY order, incl. hand-typed New Order; ai_tools.party_item_habits + _habit_match word-coverage scorer, ≥75% coverage, unique winner, generic-only words like "side stand" ignored) → learned global alias → fuzzy. Preview source label "party's usual item" (source party_habit).
- GET /api/ai-learning/habits?party= (aiLearning access) → party's items from all orders (times, total qty, type used, last qty/date). AI Learning page section testids: ai-learning-habits, -habits-party-input, -habits-party-option-{id}, -habits-result, ai-learning-habit-row-{i}.

## Orders list ordering (fix)
- GET /api/orders returns orders sorted by ORDER DATE (YYYY-MM-DD part of order_date, fallback created_at) newest first, then created_at newest first within the same day. A back-dated order shows among that day's orders, not at the top.
- Confirm banner rows also have a Qty box (testid ai-order-row-qty-input-{i}, plain text field with digits only, no spinner); sent as `qty_overrides` {index: qty>0}. Confirm is disabled while a qty is empty/0.

## Learning from hand edits (added)
- AI-made orders store `written_as` on each order item. PATCH /api/orders/{id} (_carry_written_as in server.py) keeps written_as on unchanged lines; when lines with written_as are swapped for different items (removed count == added count, paired in order) the new item inherits written_as and the AI learns the correction (learn_alias corrected, weight 3). Orders made before this change / by hand have no written_as, so only party habits (computed live from all orders) reflect their edits.

## AI order date (fix)
- create_order tool takes order_date / delivery_date (YYYY-MM-DD or Indian D/M/YYYY, parsed by ai_tools.parse_order_date → 'YYYY-MM-DDT00:00:00.000Z'). Planner prompt gets today's IST date and must pass order_date when the user/screenshot mentions one. Confirm banner shows "Order date: DD/MM/YYYY" (testid ai-order-preview-date; "Today" when not given) and the intent text includes it.
- Chat UI ignores tool_call/tool_result events (look-ups run in the background; only the question, a "Thinking…" indicator and the final answer/confirm card show).
- Chat fixes: an empty planner answer is retried once, then a helpful fallback text (never "…"). Planner must call create_order directly for party+items messages (confirm card = confirmation). Rows accept `bags` → pcs = bags × product max_per_bag (e.g. Center Stand with Kit 55/bag → 2 bags = 110); row shows "· 2 bags". After party alias/habit/global alias, a word-coverage match over the whole catalog runs before loose fuzzy (centre≈center, ct 100≈ct-100).
