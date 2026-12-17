import React, { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Brain, Pencil, Trash2, Search, RefreshCcw, StickyNote, ArrowRight } from "lucide-react";

function errMsg(e, fallback) {
  return e?.response?.data?.detail || fallback;
}

function fmtDate(iso) {
  if (!iso) return "";
  try {
    return new Date(iso).toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
  } catch {
    return "";
  }
}

/** Item search used when correcting which item a party's wording means. */
function ItemPicker({ customerId, onPick }) {
  const [q, setQ] = useState("");
  const [results, setResults] = useState([]);
  useEffect(() => {
    if (q.trim().length < 2) {
      setResults([]);
      return undefined;
    }
    const h = setTimeout(async () => {
      try {
        const { data } = await api.get("/items/search", {
          params: { q: q.trim(), limit: 8, customer_id: customerId || undefined },
        });
        setResults(Array.isArray(data) ? data : data.items || []);
      } catch {
        setResults([]);
      }
    }, 250);
    return () => clearTimeout(h);
  }, [q, customerId]);
  return (
    <div>
      <Input
        value={q}
        onChange={(e) => setQ(e.target.value)}
        placeholder="Search correct item…"
        className="h-8 text-sm rounded-sm"
        data-testid="ai-learning-item-search"
      />
      {results.length > 0 && (
        <div className="mt-1 max-h-40 overflow-y-auto rounded-sm border border-slate-200 bg-white">
          {results.map((it) => (
            <button
              key={it.id}
              type="button"
              onClick={() => {
                onPick(it);
                setQ("");
              }}
              className="block w-full text-left text-sm px-2 py-1.5 hover:bg-blue-50"
              data-testid={`ai-learning-item-option-${it.id}`}
            >
              {it.name}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

function AliasRow({ a, customerId, onSaved, onDelete }) {
  const [editing, setEditing] = useState(false);
  const [written, setWritten] = useState(a.written_as || "");
  const [item, setItem] = useState(null);
  const [saving, setSaving] = useState(false);

  const save = async () => {
    setSaving(true);
    try {
      const body = {};
      if (written.trim() !== (a.written_as || "")) body.written_as = written.trim();
      if (item && item.id !== a.item_id) body.item_id = item.id;
      if (Object.keys(body).length) {
        await api.patch(`/ai-learning/aliases/${a.id}`, body);
        toast.success("Saved — AI will use this next time");
        onSaved();
      }
      setEditing(false);
      setItem(null);
    } catch (e) {
      toast.error(errMsg(e, "Could not save"));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="rounded-sm border border-slate-200 bg-white p-2.5" data-testid={`ai-learning-alias-${a.id}`}>
      <div className="flex items-start gap-2">
        <div className="flex-1 min-w-0">
          <div className="flex flex-wrap items-center gap-1.5 text-sm">
            <span className="text-slate-500">Writes</span>
            <span className="font-semibold text-slate-900" data-testid={`ai-learning-alias-written-${a.id}`}>
              “{a.written_as}”
            </span>
            <ArrowRight className="w-3.5 h-3.5 text-slate-400" />
            <span className="font-bold text-blue-700" data-testid={`ai-learning-alias-item-${a.id}`}>
              {a.item_name}
            </span>
          </div>
          <div className="mt-1 flex flex-wrap gap-1.5 text-[11px]">
            <span className="rounded-sm bg-slate-100 px-1.5 py-0.5 text-slate-600">used {a.count}×</span>
            {a.corrected && (
              <span className="rounded-sm bg-emerald-100 px-1.5 py-0.5 text-emerald-700">corrected by you</span>
            )}
            {a.last_used && <span className="text-slate-400">last {fmtDate(a.last_used)}</span>}
          </div>
        </div>
        <Button
          size="sm"
          variant="outline"
          className="h-8 rounded-sm"
          onClick={() => setEditing((v) => !v)}
          data-testid={`ai-learning-alias-edit-btn-${a.id}`}
        >
          <Pencil className="w-3.5 h-3.5" />
          <span className="hidden sm:inline ml-1">Edit</span>
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="h-8 rounded-sm text-red-600 border-red-200 hover:bg-red-50"
          onClick={() => onDelete({ kind: "alias", id: a.id, label: `“${a.written_as}” → ${a.item_name}` })}
          data-testid={`ai-learning-alias-delete-btn-${a.id}`}
        >
          <Trash2 className="w-3.5 h-3.5" />
          <span className="hidden sm:inline ml-1">Delete</span>
        </Button>
      </div>
      {editing && (
        <div className="mt-2.5 grid gap-2 sm:grid-cols-2 border-t border-slate-100 pt-2.5">
          <div>
            <div className="text-[11px] font-semibold text-slate-600 mb-1">Party writes</div>
            <Input
              value={written}
              onChange={(e) => setWritten(e.target.value)}
              className="h-8 text-sm rounded-sm"
              data-testid={`ai-learning-alias-written-input-${a.id}`}
            />
          </div>
          <div>
            <div className="text-[11px] font-semibold text-slate-600 mb-1">
              Means item: <span className="text-blue-700">{item ? item.name : a.item_name}</span>
            </div>
            <ItemPicker customerId={customerId} onPick={setItem} />
          </div>
          <div className="sm:col-span-2 flex gap-2 justify-end">
            <Button
              size="sm"
              variant="outline"
              className="rounded-sm"
              onClick={() => {
                setEditing(false);
                setItem(null);
                setWritten(a.written_as || "");
              }}
              data-testid={`ai-learning-alias-cancel-btn-${a.id}`}
            >
              Cancel
            </Button>
            <Button
              size="sm"
              className="rounded-sm bg-blue-600 hover:bg-blue-700 text-white"
              disabled={saving || !written.trim()}
              onClick={save}
              data-testid={`ai-learning-alias-save-btn-${a.id}`}
            >
              {saving ? "Saving…" : "Save"}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}

function NoteRow({ n, onSaved, onDelete }) {
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(n.note || "");
  const [saving, setSaving] = useState(false);
  const save = async () => {
    setSaving(true);
    try {
      await api.patch(`/ai-learning/notes/${n.id}`, { note: text.trim() });
      toast.success("Note updated");
      setEditing(false);
      onSaved();
    } catch (e) {
      toast.error(errMsg(e, "Could not save"));
    } finally {
      setSaving(false);
    }
  };
  return (
    <div className="rounded-sm border border-amber-200 bg-amber-50/50 p-2.5" data-testid={`ai-learning-note-${n.id}`}>
      {editing ? (
        <div className="space-y-2">
          <Textarea
            value={text}
            onChange={(e) => setText(e.target.value)}
            rows={3}
            className="text-sm rounded-sm bg-white"
            data-testid={`ai-learning-note-input-${n.id}`}
          />
          <div className="flex gap-2 justify-end">
            <Button
              size="sm"
              variant="outline"
              className="rounded-sm"
              onClick={() => {
                setEditing(false);
                setText(n.note || "");
              }}
              data-testid={`ai-learning-note-cancel-btn-${n.id}`}
            >
              Cancel
            </Button>
            <Button
              size="sm"
              className="rounded-sm bg-blue-600 hover:bg-blue-700 text-white"
              disabled={saving || !text.trim()}
              onClick={save}
              data-testid={`ai-learning-note-save-btn-${n.id}`}
            >
              {saving ? "Saving…" : "Save"}
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex items-start gap-2">
          <StickyNote className="w-4 h-4 text-amber-600 mt-0.5 shrink-0" />
          <div className="flex-1 min-w-0">
            <div className="text-sm text-slate-800 whitespace-pre-wrap" data-testid={`ai-learning-note-text-${n.id}`}>
              {n.note}
            </div>
            <div className="mt-1 text-[11px] text-slate-400">
              {n.item_name ? `${n.item_name} · ` : ""}
              {fmtDate(n.created_at)}
            </div>
          </div>
          <Button
            size="sm"
            variant="outline"
            className="h-8 rounded-sm"
            onClick={() => setEditing(true)}
            data-testid={`ai-learning-note-edit-btn-${n.id}`}
          >
            <Pencil className="w-3.5 h-3.5" />
            <span className="hidden sm:inline ml-1">Edit</span>
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="h-8 rounded-sm text-red-600 border-red-200 hover:bg-red-50"
            onClick={() => onDelete({ kind: "note", id: n.id, label: n.note })}
            data-testid={`ai-learning-note-delete-btn-${n.id}`}
          >
            <Trash2 className="w-3.5 h-3.5" />
            <span className="hidden sm:inline ml-1">Delete</span>
          </Button>
        </div>
      )}
    </div>
  );
}

/** Party habits learned from ALL orders (typed in New Order or via AI). */
function PartyHabits() {
  const [q, setQ] = useState("");
  const [matches, setMatches] = useState([]);
  const [party, setParty] = useState(null);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (q.trim().length < 2 || (party && q === party)) {
      setMatches([]);
      return undefined;
    }
    const h = setTimeout(async () => {
      try {
        const { data: d } = await api.get("/customers/search", { params: { q: q.trim(), limit: 8 } });
        setMatches(Array.isArray(d) ? d : d.items || d.customers || []);
      } catch {
        setMatches([]);
      }
    }, 250);
    return () => clearTimeout(h);
  }, [q, party]);

  const open = async (name) => {
    setParty(name);
    setQ(name);
    setMatches([]);
    setLoading(true);
    try {
      const { data: d } = await api.get("/ai-learning/habits", { params: { party: name } });
      setData(d);
    } catch (e) {
      setData(null);
      toast.error(errMsg(e, "Could not load party habits"));
    } finally {
      setLoading(false);
    }
  };

  return (
    <section className="rounded-sm border border-blue-200 bg-blue-50/40 p-3 sm:p-4" data-testid="ai-learning-habits">
      <h2 className="text-base font-bold text-slate-900">Party habits — learned from all orders</h2>
      <p className="text-xs text-slate-500 mt-0.5">
        The AI studies every order (typed by hand in New Order or made through the AI chat): which items a party
        takes, how many and which type. It uses this to pick the right item from a screenshot.
      </p>
      <div className="relative mt-2 max-w-md">
        <Input
          value={q}
          onChange={(e) => {
            setQ(e.target.value);
            setParty(null);
          }}
          placeholder="Type a party name…"
          className="rounded-sm bg-white"
          data-testid="ai-learning-habits-party-input"
        />
        {matches.length > 0 && (
          <div className="absolute z-20 mt-1 w-full max-h-56 overflow-y-auto rounded-sm border border-slate-200 bg-white shadow">
            {matches.map((c) => (
              <button
                key={c.id}
                type="button"
                onClick={() => open(c.name)}
                className="block w-full text-left text-sm px-2 py-1.5 hover:bg-blue-50"
                data-testid={`ai-learning-habits-party-option-${c.id}`}
              >
                {c.name}
              </button>
            ))}
          </div>
        )}
      </div>
      {loading && <div className="mt-3 text-sm text-slate-500">Loading…</div>}
      {!loading && data && (
        <div className="mt-3" data-testid="ai-learning-habits-result">
          <div className="text-xs text-slate-600 mb-2">
            <b>{data.party}</b> · {data.orders_count} orders · {data.distinct_items} different items
          </div>
          {data.items.length === 0 ? (
            <div className="text-sm text-slate-500">No orders yet for this party.</div>
          ) : (
            <div className="overflow-x-auto rounded-sm border border-slate-200 bg-white">
              <table className="w-full text-sm">
                <thead className="bg-slate-50 text-[11px] uppercase text-slate-500">
                  <tr>
                    <th className="text-left px-2 py-1.5">Item</th>
                    <th className="text-right px-2 py-1.5">Times</th>
                    <th className="text-right px-2 py-1.5">Total qty</th>
                    <th className="text-left px-2 py-1.5">Type used</th>
                    <th className="text-right px-2 py-1.5">Last qty</th>
                    <th className="text-left px-2 py-1.5">Last order</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((it, i) => (
                    <tr key={it.item + i} className="border-t border-slate-100" data-testid={`ai-learning-habit-row-${i}`}>
                      <td className="px-2 py-1.5 font-semibold text-slate-900">{it.item}</td>
                      <td className="px-2 py-1.5 text-right">{it.times}</td>
                      <td className="px-2 py-1.5 text-right">{it.total_qty}</td>
                      <td className="px-2 py-1.5 text-slate-600">{it.variants}</td>
                      <td className="px-2 py-1.5 text-right">{it.last_qty}</td>
                      <td className="px-2 py-1.5 text-slate-600">{it.last_date}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

export default function AILearning() {
  const [q, setQ] = useState("");
  const [search, setSearch] = useState("");
  const [data, setData] = useState({ parties: [], total_aliases: 0, total_notes: 0 });
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [toDelete, setToDelete] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const { data: d } = await api.get("/ai-learning", { params: { q: search || undefined } });
      setData(d);
      setLoadError(false);
    } catch {
      setLoadError(true);
    } finally {
      setLoading(false);
    }
  }, [search]);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    const h = setTimeout(() => setSearch(q.trim()), 350);
    return () => clearTimeout(h);
  }, [q]);

  const confirmDelete = async () => {
    const d = toDelete;
    setToDelete(null);
    if (!d) return;
    try {
      await api.delete(d.kind === "alias" ? `/ai-learning/aliases/${d.id}` : `/ai-learning/notes/${d.id}`);
      toast.success("Deleted — AI will no longer use this");
      load();
    } catch (e) {
      toast.error(errMsg(e, "Could not delete"));
    }
  };

  return (
    <div className="space-y-5" data-testid="ai-learning-page">
      <div className="flex flex-wrap items-end gap-3">
        <div className="flex-1 min-w-[220px]">
          <h1 className="text-2xl font-bold text-slate-900 inline-flex items-center gap-2">
            <Brain className="w-6 h-6 text-blue-600" /> AI Learning
          </h1>
          <p className="text-sm text-slate-500 mt-1">
            Everything the AI has learned, party-wise: how each party writes item names, and the notes you told it.
            Fix or delete anything wrong — the AI uses this list on the next order.
          </p>
        </div>
        <Button
          variant="outline"
          className="rounded-sm"
          onClick={load}
          data-testid="ai-learning-refresh-btn"
        >
          <RefreshCcw className="w-4 h-4 mr-1" /> Refresh
        </Button>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <div className="relative flex-1 min-w-[220px] max-w-md">
          <Search className="w-4 h-4 text-slate-400 absolute left-2.5 top-1/2 -translate-y-1/2" />
          <Input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Search party, written text, item or note…"
            className="pl-8 rounded-sm"
            data-testid="ai-learning-search-input"
          />
        </div>
        <div className="flex gap-2 text-xs">
          <span className="rounded-sm border border-blue-200 bg-blue-50 px-2 py-1 text-blue-800" data-testid="ai-learning-total-aliases">
            Learned item names: <b>{data.total_aliases}</b>
          </span>
          <span className="rounded-sm border border-amber-200 bg-amber-50 px-2 py-1 text-amber-800" data-testid="ai-learning-total-notes">
            Notes: <b>{data.total_notes}</b>
          </span>
        </div>
      </div>

      <PartyHabits />

      {loadError && (
        <div className="rounded-sm border border-red-200 bg-red-50 p-3 text-sm text-red-700" data-testid="ai-learning-error">
          Could not load AI learning right now. Please try Refresh.
        </div>
      )}
      {loading && !data.parties.length && !loadError && (
        <div className="text-sm text-slate-500" data-testid="ai-learning-loading">Loading…</div>
      )}
      {!loading && !loadError && data.parties.length === 0 && (
        <div className="rounded-sm border border-dashed border-slate-300 p-8 text-center text-sm text-slate-500" data-testid="ai-learning-empty">
          {search
            ? "Nothing matches your search."
            : "Nothing learned yet. Add orders through the AI chat (screenshots too) or tell it things to remember."}
        </div>
      )}

      <div className="space-y-4">
        {data.parties.map((p) => (
          <section
            key={p.key}
            className="rounded-sm border border-slate-200 bg-slate-50/60 p-3 sm:p-4"
            data-testid={`ai-learning-party-${p.key}`}
          >
            <div className="flex flex-wrap items-center gap-2 mb-3">
              <h2 className="text-base font-bold text-slate-900" data-testid={`ai-learning-party-name-${p.key}`}>
                {p.party_name}
              </h2>
              <span className="text-[11px] text-slate-500">
                {p.aliases.length} item name{p.aliases.length === 1 ? "" : "s"} · {p.notes.length} note
                {p.notes.length === 1 ? "" : "s"}
              </span>
            </div>
            <div className="space-y-2">
              {p.aliases.map((a) => (
                <AliasRow key={a.id} a={a} customerId={p.customer_id} onSaved={load} onDelete={setToDelete} />
              ))}
              {p.notes.map((n) => (
                <NoteRow key={n.id} n={n} onSaved={load} onDelete={setToDelete} />
              ))}
            </div>
          </section>
        ))}
      </div>

      <AlertDialog open={!!toDelete} onOpenChange={(o) => !o && setToDelete(null)}>
        <AlertDialogContent data-testid="ai-learning-delete-dialog">
          <AlertDialogHeader>
            <AlertDialogTitle>Delete this learning?</AlertDialogTitle>
            <AlertDialogDescription className="break-words">
              {toDelete?.label}
              <br />
              The AI will forget this. It can learn it again from future orders.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel data-testid="ai-learning-delete-cancel-btn">Cancel</AlertDialogCancel>
            <AlertDialogAction
              onClick={confirmDelete}
              className="bg-red-600 hover:bg-red-700"
              data-testid="ai-learning-delete-confirm-btn"
            >
              Delete
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
