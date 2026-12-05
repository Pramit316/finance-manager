import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  Bot,
  Send,
  Plus,
  Trash2,
  Sparkles,
  ShieldCheck,
  CheckCircle2,
  XCircle,
  RotateCcw,
  AlertTriangle,
  RefreshCw,
  MessageSquare,
} from 'lucide-react';
import { apiFetch, apiGet, apiPost } from '../lib/api';

interface ConversationSummary {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

interface TransactionSummary {
  id: string;
  description: string;
  date: string | null;
  amount: string;
  currency: string;
  source_label: string;
  transaction_kind: string;
  category: string | null;
  account_name: string | null;
}

interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  created_at: string;
  metadata?: {
    interpreter_mode?: string;
    notice?: string | null;
    tool_name?: string | null;
    pending_action_id?: string;
    action_status?: 'PENDING' | 'CONFIRMED' | 'CANCELLED' | 'EXPIRED';
    revision_id?: string;
    revision_status?: 'APPLIED' | 'ROLLED_BACK';
    can_undo?: boolean;
    kind?: string;
    result?: Record<string, any>;
  };
}

interface AiStatus {
  gemini: { configured: boolean; model: string; tier: string; personal_data_blocked: boolean };
  guards: { ai_db_writes_blocked: boolean; deterministic_validation_required: boolean };
}

const SUGGESTED_COMMANDS = [
  'Show my expenses for this month.',
  'Show me all uncategorised transactions.',
  'Check why my account balance is incorrect.',
  'Find transactions missing from Gmail sync.',
  'Find and merge duplicate transactions.',
  'Categorise all Bhatbhateni payments as groceries.',
  'Delete all unknown transactions with zero amounts.',
  'Undo the last transaction correction.',
];

const KIND_LABELS: Record<string, string> = {
  EXPENSE: 'Expense',
  INCOME: 'Income',
  INTERNAL_TRANSFER: 'Internal Transfer',
  REFUND: 'Refund',
  BANK_FEE: 'Bank Fee',
  INTEREST: 'Interest',
  TAX: 'Tax',
  UNKNOWN: 'Uncategorised',
};

function formatMoney(raw: string | number | null | undefined, currency = 'NPR'): string {
  if (raw === null || raw === undefined || raw === '') return '—';
  const num = Number(raw);
  if (Number.isNaN(num)) return String(raw);
  const prefix = currency === 'NPR' || !currency ? 'Rs.' : currency;
  const formatted = Math.abs(num).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  return num < 0 ? `-${prefix} ${formatted}` : `${prefix} ${formatted}`;
}

function formatDate(raw: string | null | undefined): string {
  if (!raw) return '—';
  const d = new Date(raw);
  if (Number.isNaN(d.getTime())) return raw;
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function humanKind(kind: string | null | undefined): string {
  if (!kind) return 'Uncategorised';
  return KIND_LABELS[kind] || kind;
}

export function Assistant() {
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [aiStatus, setAiStatus] = useState<AiStatus | null>(null);

  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [busyActionId, setBusyActionId] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  const loadConversations = useCallback(async () => {
    try {
      const [convRes, statusRes] = await Promise.all([
        apiGet<{ conversations: ConversationSummary[] }>('/api/ai/assistant/conversations'),
        apiGet<AiStatus>('/api/ai/status').catch(() => null),
      ]);
      setConversations(convRes.conversations || []);
      if (statusRes) setAiStatus(statusRes);
    } catch (e: any) {
      setErrorMsg(e?.message || 'Unable to load assistant history.');
    }
  }, []);

  const loadConversationDetail = useCallback(async (convId: string) => {
    setErrorMsg(null);
    try {
      const data = await apiGet<{
        id: string;
        title: string;
        messages: ChatMessage[];
      }>(`/api/ai/assistant/conversations/${convId}`);
      setActiveConvId(data.id);
      setMessages(data.messages || []);
    } catch (e: any) {
      setErrorMsg(e?.message || 'Failed to open conversation.');
    }
  }, []);

  useEffect(() => {
    loadConversations();
  }, [loadConversations]);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, sending]);

  const handleNewChat = () => {
    setActiveConvId(null);
    setMessages([]);
    setErrorMsg(null);
  };

  const handleDeleteConversation = async (convId: string, e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      const res = await apiFetch(`/api/ai/assistant/conversations/${convId}`, {
        method: 'DELETE',
      });
      if (!res.ok) throw new Error('Failed to delete conversation.');
      if (activeConvId === convId) {
        handleNewChat();
      }
      await loadConversations();
    } catch (err: any) {
      setErrorMsg(err?.message || 'Failed to delete conversation.');
    }
  };

  const sendPrompt = async (textOverride?: string) => {
    const promptText = (textOverride ?? input).trim();
    if (!promptText || sending) return;

    setSending(true);
    setErrorMsg(null);
    if (!textOverride) setInput('');

    const tempUserId = `temp-${Date.now()}`;
    setMessages((prev) => [
      ...prev,
      {
        id: tempUserId,
        role: 'user',
        content: promptText,
        created_at: new Date().toISOString(),
      },
    ]);

    try {
      const res = await apiPost<{
        conversation_id: string;
        user_message: ChatMessage;
        assistant_message: ChatMessage;
      }>('/api/ai/assistant/chat', {
        message: promptText,
        conversation_id: activeConvId,
      });

      setActiveConvId(res.conversation_id);
      setMessages((prev) => [
        ...prev.filter((m) => m.id !== tempUserId),
        res.user_message,
        res.assistant_message,
      ]);
      await loadConversations();
    } catch (e: any) {
      setMessages((prev) => prev.filter((m) => m.id !== tempUserId));
      setErrorMsg(e?.message || 'Could not process your request.');
    } finally {
      setSending(false);
    }
  };

  const handleConfirmPending = async (pendingActionId: string) => {
    setBusyActionId(pendingActionId);
    setErrorMsg(null);
    try {
      const res = await apiPost<{
        status: string;
        primary_revision_id?: string | null;
        assistant_message: ChatMessage;
      }>(`/api/ai/assistant/actions/${pendingActionId}/confirm`);

      setMessages((prev) => [
        ...prev.map((m) =>
          m.metadata?.pending_action_id === pendingActionId
            ? {
                ...m,
                metadata: {
                  ...m.metadata,
                  action_status: 'CONFIRMED' as const,
                  revision_id: res.primary_revision_id || undefined,
                },
              }
            : m,
        ),
        res.assistant_message,
      ]);
    } catch (e: any) {
      setErrorMsg(e?.message || 'Failed to confirm action.');
    } finally {
      setBusyActionId(null);
    }
  };

  const handleCancelPending = async (pendingActionId: string) => {
    setBusyActionId(pendingActionId);
    setErrorMsg(null);
    try {
      const res = await apiPost<{
        status: string;
        assistant_message: ChatMessage;
      }>(`/api/ai/assistant/actions/${pendingActionId}/cancel`);

      setMessages((prev) => [
        ...prev.map((m) =>
          m.metadata?.pending_action_id === pendingActionId
            ? {
                ...m,
                metadata: { ...m.metadata, action_status: 'CANCELLED' as const },
              }
            : m,
        ),
        res.assistant_message,
      ]);
    } catch (e: any) {
      setErrorMsg(e?.message || 'Failed to cancel action.');
    } finally {
      setBusyActionId(null);
    }
  };

  const handleUndoRevision = async (revisionId: string) => {
    setBusyActionId(revisionId);
    setErrorMsg(null);
    try {
      const res = await apiPost<{
        status: string;
        assistant_message?: ChatMessage;
      }>(`/api/ai/assistant/undo/${revisionId}`, {
        conversation_id: activeConvId,
      });

      setMessages((prev) => {
        const updated = prev.map((m) =>
          m.metadata?.revision_id === revisionId
            ? { ...m, metadata: { ...m.metadata, revision_status: 'ROLLED_BACK' as const } }
            : m,
        );
        return res.assistant_message ? [...updated, res.assistant_message] : updated;
      });
    } catch (e: any) {
      setErrorMsg(e?.message || 'Failed to undo correction.');
    } finally {
      setBusyActionId(null);
    }
  };

  const renderTransactionTable = (txns: TransactionSummary[]) => {
    if (!txns || txns.length === 0) return null;
    return (
      <div style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
        <table className="txn-table">
          <thead>
            <tr>
              <th>Date</th>
              <th>Description</th>
              <th>Account</th>
              <th>Source</th>
              <th>Type</th>
              <th>Category</th>
              <th>Amount</th>
            </tr>
          </thead>
          <tbody>
            {txns.map((t) => (
              <tr key={t.id}>
                <td style={{ whiteSpace: 'nowrap' }}>{formatDate(t.date)}</td>
                <td>{t.description}</td>
                <td>{t.account_name || '—'}</td>
                <td>{t.source_label}</td>
                <td>{humanKind(t.transaction_kind)}</td>
                <td>{t.category || 'Uncategorised'}</td>
                <td style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>
                  {formatMoney(t.amount, t.currency)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  };

  const renderWritePreview = (msg: ChatMessage, res: Record<string, any>) => {
    const beforeList: TransactionSummary[] = res.before_transactions || [];
    const afterList: TransactionSummary[] = res.after_transactions || [];
    const deletedSet = new Set<string>(res.deleted_transaction_ids || []);
    const afterMap = new Map(afterList.map((t) => [t.id, t]));
    const beforeMap = new Map(beforeList.map((t) => [t.id, t]));
    const orderedIds = Array.from(
      new Set([...beforeList.map((t) => t.id), ...afterList.map((t) => t.id)]),
    );

    const pendingId: string | undefined = msg.metadata?.pending_action_id || res.pending_action_id;
    const actionStatus = msg.metadata?.action_status || 'PENDING';
    const isBusy = Boolean(pendingId && busyActionId === pendingId);

    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
        {res.human_impacts && res.human_impacts.length > 0 && (
          <div className="impact-list">
            {(res.human_impacts as string[]).map((line, i) => (
              <div key={i} style={{ display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
                <CheckCircle2 size={15} style={{ color: '#34d399', flexShrink: 0 }} />
                <span>{line}</span>
              </div>
            ))}
          </div>
        )}

        {orderedIds.length > 0 && (
          <div style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
            <table className="txn-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Description</th>
                  <th>Amount</th>
                  <th>Type</th>
                  <th>Category</th>
                  <th>Account</th>
                </tr>
              </thead>
              <tbody>
                {orderedIds.map((id) => {
                  const b = beforeMap.get(id);
                  const a = afterMap.get(id);
                  const row = b || a;
                  if (!row) return null;
                  const deleted = deletedSet.has(id);
                  const amtChanged = !deleted && b && a && b.amount !== a.amount;
                  const kindChanged = !deleted && b && a && b.transaction_kind !== a.transaction_kind;
                  const catChanged = !deleted && b && a && (b.category || '') !== (a.category || '');

                  return (
                    <tr key={id} style={deleted ? { opacity: 0.72 } : undefined}>
                      <td style={{ whiteSpace: 'nowrap' }}>{formatDate(row.date)}</td>
                      <td>
                        <div>{row.description}</div>
                        {deleted && (
                          <span
                            className="source-badge"
                            style={{
                              marginTop: '0.2rem',
                              background: 'rgba(239, 68, 68, 0.14)',
                              color: '#f87171',
                              borderColor: 'rgba(239, 68, 68, 0.35)',
                            }}
                          >
                            Will Remove
                          </span>
                        )}
                      </td>
                      <td>
                        {deleted ? (
                          <span style={{ textDecoration: 'line-through', color: '#f87171' }}>
                            {formatMoney(row.amount, row.currency)}
                          </span>
                        ) : amtChanged && b && a ? (
                          <span className="diff-cell-changed" style={{ padding: '0.12rem 0.35rem' }}>
                            {formatMoney(b.amount, b.currency)} → {formatMoney(a.amount, a.currency)}
                          </span>
                        ) : (
                          formatMoney(row.amount, row.currency)
                        )}
                      </td>
                      <td>
                        {kindChanged && b && a ? (
                          <span className="diff-cell-changed" style={{ padding: '0.12rem 0.35rem' }}>
                            {humanKind(b.transaction_kind)} → {humanKind(a.transaction_kind)}
                          </span>
                        ) : (
                          humanKind(row.transaction_kind)
                        )}
                      </td>
                      <td>
                        {catChanged && b && a ? (
                          <span className="diff-cell-changed" style={{ padding: '0.12rem 0.35rem' }}>
                            {b.category || 'None'} → {a.category || 'None'}
                          </span>
                        ) : (
                          row.category || 'Uncategorised'
                        )}
                      </td>
                      <td>{row.account_name || '—'}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {pendingId && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.55rem', alignItems: 'center' }}>
            {actionStatus === 'PENDING' ? (
              <>
                <button
                  className="btn-success"
                  disabled={isBusy}
                  onClick={() => handleConfirmPending(pendingId)}
                >
                  <CheckCircle2 size={15} />
                  {isBusy ? 'Applying...' : 'Confirm & Execute'}
                </button>
                <button
                  className="btn btn-ghost"
                  disabled={isBusy}
                  onClick={() => handleCancelPending(pendingId)}
                >
                  <XCircle size={15} />
                  Cancel
                </button>
              </>
            ) : (
              <span
                className="source-badge"
                style={{
                  color:
                    actionStatus === 'CONFIRMED'
                      ? '#34d399'
                      : actionStatus === 'CANCELLED'
                        ? '#94a3b8'
                        : '#fbbf24',
                }}
              >
                {actionStatus === 'CONFIRMED'
                  ? 'Confirmed & Applied'
                  : actionStatus === 'CANCELLED'
                    ? 'Cancelled'
                    : 'Expired'}
              </span>
            )}
          </div>
        )}
      </div>
    );
  };

  const renderResultBody = (msg: ChatMessage) => {
    const meta = msg.metadata || {};
    const res = meta.result || {};

    if (meta.kind === 'action_executed' && meta.revision_id) {
      const undone = meta.revision_status === 'ROLLED_BACK';
      return (
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
          {meta.can_undo && !undone && (
            <button
              className="btn-warning"
              disabled={busyActionId === meta.revision_id}
              onClick={() => handleUndoRevision(meta.revision_id!)}
            >
              <RotateCcw size={14} />
              {busyActionId === meta.revision_id ? 'Undoing...' : 'Undo This Action'}
            </button>
          )}
          {undone && (
            <span className="source-badge" style={{ color: '#fbbf24' }}>
              Undone — previous values restored
            </span>
          )}
        </div>
      );
    }

    if (res.kind === 'write_preview') {
      return renderWritePreview(msg, res);
    }

    if (res.kind === 'transaction_list') {
      return renderTransactionTable(res.transactions || []);
    }

    if (res.kind === 'duplicate_list' && res.duplicates?.length) {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.55rem' }}>
          {(res.duplicates as any[]).map((d, idx) => (
            <div key={idx} className="candidate-card">
              <div style={{ fontWeight: 600 }}>{d.title}</div>
              <div style={{ color: 'var(--text-secondary)', fontSize: '0.8rem', marginTop: '0.2rem' }}>
                {d.explanation}
              </div>
              {d.primary_transaction && (
                <div style={{ marginTop: '0.35rem', fontSize: '0.82rem' }}>
                  Primary: {d.primary_transaction.description} ({formatMoney(d.primary_transaction.amount, d.primary_transaction.currency)} · {d.primary_transaction.source_label})
                </div>
              )}
              {d.duplicate_transaction && (
                <div style={{ marginTop: '0.2rem', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                  Duplicate: {d.duplicate_transaction.description} ({formatMoney(d.duplicate_transaction.amount, d.duplicate_transaction.currency)} · {d.duplicate_transaction.source_label})
                </div>
              )}
            </div>
          ))}
        </div>
      );
    }

    if ((res.kind === 'analytics_summary' || res.kind === 'category_summary') && res.categories?.length) {
      return (
        <div style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
          <table className="txn-table">
            <thead>
              <tr>
                <th>Category</th>
                <th>Share</th>
                <th>Total</th>
              </tr>
            </thead>
            <tbody>
              {(res.categories as any[]).map((c, idx) => (
                <tr key={idx}>
                  <td>{c.category}</td>
                  <td>{c.percentage}%</td>
                  <td style={{ fontWeight: 600 }}>{formatMoney(c.total)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    }

    if (res.kind === 'balance_summary' && res.accounts?.length) {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.65rem' }}>
          <div className="candidate-grid">
            {(res.accounts as any[]).map((a) => (
              <div key={a.account_id} className="candidate-card">
                <div style={{ fontWeight: 600 }}>{a.account_name}</div>
                <div style={{ color: 'var(--text-secondary)', fontSize: '0.8rem' }}>{a.institution}</div>
                <div style={{ fontSize: '1.05rem', fontWeight: 700, marginTop: '0.35rem' }}>
                  {formatMoney(a.latest_balance, a.currency)}
                </div>
                {a.latest_balance_date && (
                  <div style={{ fontSize: '0.76rem', color: 'var(--text-secondary)' }}>
                    As of {formatDate(a.latest_balance_date)}
                  </div>
                )}
              </div>
            ))}
          </div>
          {res.balance_issues?.length > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
              {(res.balance_issues as any[]).map((iss, idx) => (
                <div key={idx} className="candidate-card" style={{ borderColor: 'rgba(245, 158, 11, 0.35)' }}>
                  <div style={{ fontWeight: 600, color: '#fbbf24' }}>{iss.title}</div>
                  <div style={{ fontSize: '0.81rem', color: 'var(--text-secondary)' }}>{iss.explanation}</div>
                </div>
              ))}
            </div>
          )}
        </div>
      );
    }

    if (res.kind === 'audit_report') {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
          {res.failed_statement_reconciliations?.length > 0 && (
            <div>
              <div style={{ fontSize: '0.82rem', fontWeight: 600, color: '#fbbf24', marginBottom: '0.35rem' }}>
                Statement Balance Mismatches
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
                {(res.failed_statement_reconciliations as any[]).map((f, idx) => (
                  <div key={idx} className="candidate-card" style={{ borderColor: 'rgba(245,158,11,0.35)' }}>
                    <div style={{ fontWeight: 600 }}>{f.filename} ({f.source})</div>
                    <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                      Difference: {formatMoney(f.difference)} {f.error ? `· ${f.error}` : ''}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {res.issues?.length > 0 && (
            <div>
              <div style={{ fontSize: '0.82rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '0.35rem' }}>
                Detected Audit Issues ({res.issues.length})
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
                {(res.issues as any[]).slice(0, 8).map((iss, idx) => (
                  <div key={idx} className="candidate-card">
                    <div style={{ fontWeight: 600 }}>{iss.title}</div>
                    <div style={{ fontSize: '0.81rem', color: 'var(--text-secondary)' }}>{iss.explanation}</div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {res.missing_from_gmail_transactions?.length > 0 && (
            <div>
              <div style={{ fontSize: '0.82rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '0.35rem' }}>
                Statement Transactions Without a Gmail Alert Match ({res.missing_from_gmail_count})
              </div>
              {renderTransactionTable(res.missing_from_gmail_transactions)}
            </div>
          )}
        </div>
      );
    }

    return null;
  };

  return (
    <div className="page-container">
      <div
        className="page-header"
        style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem' }}
      >
        <div>
          <h1 className="page-title" style={{ display: 'flex', alignItems: 'center', gap: '0.6rem' }}>
            <Bot size={28} style={{ color: 'var(--accent-primary)' }} />
            AI Financial Assistant
          </h1>
          <p className="page-subtitle">
            Ask questions or run cleanups in plain language. Every write shows a preview and requires confirmation before changing your records.
          </p>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', alignItems: 'center' }}>
          <span className="source-badge" style={{ color: '#34d399', borderColor: 'rgba(16, 185, 129, 0.35)' }}>
            <ShieldCheck size={14} style={{ marginRight: '0.3rem' }} />
            Personal data kept off unpaid cloud AI
          </span>
          <span className="source-badge">
            <Sparkles size={14} style={{ marginRight: '0.3rem' }} />
            {aiStatus?.gemini.configured ? `Gemini Intent (${aiStatus.gemini.model})` : 'Local Intent Mode'}
          </span>
        </div>
      </div>

      {errorMsg && (
        <div className="result-banner error" style={{ marginBottom: '0.75rem', justifyContent: 'space-between' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <AlertTriangle size={17} />
            <span>{errorMsg}</span>
          </div>
          <button className="icon-btn" onClick={() => setErrorMsg(null)}>
            <XCircle size={15} />
          </button>
        </div>
      )}

      <div className="assistant-shell">
        {/* Conversation History Sidebar */}
        <aside className="assistant-sidebar">
          <button className="btn btn-primary" style={{ width: '100%', justifyContent: 'center' }} onClick={handleNewChat}>
            <Plus size={16} />
            New Conversation
          </button>

          <div style={{ fontSize: '0.78rem', fontWeight: 600, color: 'var(--text-secondary)', marginTop: '0.25rem' }}>
            Conversation History
          </div>

          <div className="assistant-conv-list">
            {conversations.length === 0 ? (
              <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)', padding: '0.5rem' }}>
                Your recent chats will appear here.
              </div>
            ) : (
              conversations.map((c) => (
                <div
                  key={c.id}
                  role="button"
                  tabIndex={0}
                  className={`assistant-conv-item ${activeConvId === c.id ? 'active' : ''}`}
                  onClick={() => loadConversationDetail(c.id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      loadConversationDetail(c.id);
                    }
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', minWidth: 0, flex: 1 }}>
                    <MessageSquare size={14} style={{ flexShrink: 0 }} />
                    <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {c.title}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="icon-btn"
                    title="Delete conversation"
                    onClick={(e) => handleDeleteConversation(c.id, e)}
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              ))
            )}
          </div>
        </aside>

        {/* Main Chat Area */}
        <section className="assistant-chat-panel">
          <div className="assistant-messages">
            {messages.length === 0 ? (
              <div style={{ margin: 'auto', maxWidth: '720px', width: '100%', padding: '1rem' }}>
                <div style={{ textAlign: 'center', marginBottom: '1rem' }}>
                  <Bot size={36} style={{ color: 'var(--accent-primary)', marginBottom: '0.45rem' }} />
                  <h2 style={{ margin: '0 0 0.35rem', fontSize: '1.15rem' }}>
                    What would you like to check or clean up?
                  </h2>
                  <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: '0.88rem' }}>
                    Choose a suggested command below or type your own instruction.
                  </p>
                </div>

                <div className="assistant-suggestions">
                  {SUGGESTED_COMMANDS.map((cmd) => (
                    <button
                      key={cmd}
                      type="button"
                      className="assistant-suggestion-chip"
                      onClick={() => sendPrompt(cmd)}
                    >
                      {cmd}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              messages.map((msg) =>
                msg.role === 'user' ? (
                  <div key={msg.id} className="assistant-bubble-user">
                    {msg.content}
                  </div>
                ) : (
                  <div key={msg.id} className="assistant-bubble-ai">
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                        <Bot size={14} style={{ color: 'var(--accent-primary)' }} />
                        <span>FinTrack Assistant</span>
                        {msg.metadata?.interpreter_mode && (
                          <span className="source-badge" style={{ fontSize: '0.72rem' }}>
                            {msg.metadata.interpreter_mode}
                          </span>
                        )}
                      </div>
                    </div>

                    {msg.metadata?.notice && (
                      <div style={{ fontSize: '0.8rem', color: '#fbbf24', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                        <AlertTriangle size={14} />
                        <span>{msg.metadata.notice}</span>
                      </div>
                    )}

                    <div style={{ fontSize: '0.94rem', lineHeight: 1.5, color: 'var(--text-primary)' }}>
                      {msg.content}
                    </div>

                    {renderResultBody(msg)}
                  </div>
                ),
              )
            )}

            {sending && (
              <div className="assistant-bubble-ai" style={{ flexDirection: 'row', alignItems: 'center', gap: '0.6rem', color: 'var(--text-secondary)' }}>
                <RefreshCw size={16} className="spin" />
                <span>Interpreting instruction and running deterministic checks...</span>
              </div>
            )}
            <div ref={messagesEndRef} />
          </div>

          <form
            className="assistant-composer"
            onSubmit={(e) => {
              e.preventDefault();
              sendPrompt();
            }}
          >
            <textarea
              className="assistant-textarea"
              placeholder="Ask e.g. 'Show my expenses for this month' or 'Categorise all Bhatbhateni payments as groceries'..."
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.shiftKey) {
                  e.preventDefault();
                  sendPrompt();
                }
              }}
              disabled={sending}
            />
            <button type="submit" className="btn btn-primary" disabled={sending || !input.trim()}>
              <Send size={16} />
              Send
            </button>
          </form>
        </section>
      </div>
    </div>
  );
}
