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
  ChevronDown,
  ChevronRight,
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
    revision_ids?: string[];
    revision_status?: 'APPLIED' | 'ROLLED_BACK';
    can_undo?: boolean;
    kind?: string;
    follow_up_suggestions?: string[];
    result?: Record<string, any>;
    secondary_results?: Record<string, any>[];
  };
}

interface AiStatus {
  gemini: {
    configured: boolean;
    connected?: boolean;
    connection_state?: 'connected' | 'configured' | 'unavailable' | 'not_configured';
    unavailable_reason?: string | null;
    model: string;
    tier: string;
    personal_data_blocked: boolean;
  };
  ollama: {
    configured: boolean;
    model: string | null;
  };
  guards: {
    ai_db_writes_blocked: boolean;
    deterministic_validation_required: boolean;
  };
}

const SUGGESTED_COMMANDS = [
  'What issues did you find in my Financial Health check?',
  'Apply all recommended changes in my financial checklist.',
  'Show my expenses for this month.',
  'Show me all uncategorised transactions.',
  'Check why my account balance is incorrect.',
  'Find transactions missing from Gmail sync.',
  'Categorise all Bhatbhateni payments as groceries.',
  'Delete unknown transactions with zero amounts.',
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

/** Lightweight safe React Markdown renderer (headings, bold, italic, code, lists, tables). */
function renderInlineMarkdown(text: string): React.ReactNode[] {
  const parts: React.ReactNode[] = [];
  const regex = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let k = 0;
  while ((match = regex.exec(text)) !== null) {
    if (match.index > lastIndex) {
      parts.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    if (token.startsWith('**') && token.endsWith('**')) {
      parts.push(<strong key={k++}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith('`') && token.endsWith('`')) {
      parts.push(<code key={k++}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith('*') && token.endsWith('*')) {
      parts.push(<em key={k++}>{token.slice(1, -1)}</em>);
    }
    lastIndex = regex.lastIndex;
  }
  if (lastIndex < text.length) {
    parts.push(text.slice(lastIndex));
  }
  return parts;
}

function MarkdownView({ content }: { content: string }) {
  const lines = (content || '').split('\n');
  const elements: React.ReactNode[] = [];
  let i = 0;
  let keyCounter = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i++;
      continue;
    }

    // Headings
    if (trimmed.startsWith('### ')) {
      elements.push(<h3 key={keyCounter++}>{renderInlineMarkdown(trimmed.slice(4))}</h3>);
      i++;
      continue;
    }
    if (trimmed.startsWith('## ')) {
      elements.push(<h2 key={keyCounter++}>{renderInlineMarkdown(trimmed.slice(3))}</h2>);
      i++;
      continue;
    }
    if (trimmed.startsWith('# ')) {
      elements.push(<h1 key={keyCounter++}>{renderInlineMarkdown(trimmed.slice(2))}</h1>);
      i++;
      continue;
    }

    // Markdown table
    if (trimmed.startsWith('|') && i + 1 < lines.length && lines[i + 1].trim().startsWith('|')) {
      const parseRow = (r: string) =>
        r
          .trim()
          .replace(/^\|/, '')
          .replace(/\|$/, '')
          .split('|')
          .map((c) => c.trim());
      const headers = parseRow(trimmed);
      i += 2; // skip header & separator
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(parseRow(lines[i]));
        i++;
      }
      elements.push(
        <div key={keyCounter++} style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
          <table className="txn-table">
            <thead>
              <tr>
                {headers.map((h, idx) => (
                  <th key={idx}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, rIdx) => (
                <tr key={rIdx}>
                  {r.map((cell, cIdx) => (
                    <td key={cIdx}>{renderInlineMarkdown(cell)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }

    // Unordered list
    if (/^[-*]\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (/^[-*]\s+/.test(cur)) {
          items.push(cur.replace(/^[-*]\s+/, ''));
          i++;
        } else if (lines[i].startsWith('   ') && items.length > 0 && cur.startsWith('- ')) {
          items[items.length - 1] += ` — ${cur.slice(2)}`;
          i++;
        } else {
          break;
        }
      }
      elements.push(
        <ul key={keyCounter++}>
          {items.map((item, idx) => (
            <li key={idx}>{renderInlineMarkdown(item)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (/^\d+\.\s+/.test(cur)) {
          items.push(cur.replace(/^\d+\.\s+/, ''));
          i++;
        } else if (lines[i].startsWith('   ') && items.length > 0 && cur.startsWith('- ')) {
          items[items.length - 1] += ` (${cur.slice(2)})`;
          i++;
        } else {
          break;
        }
      }
      elements.push(
        <ol key={keyCounter++}>
          {items.map((item, idx) => (
            <li key={idx}>{renderInlineMarkdown(item)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    elements.push(<p key={keyCounter++}>{renderInlineMarkdown(trimmed)}</p>);
    i++;
  }

  return <div className="md-body">{elements}</div>;
}

export function Assistant() {
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [aiStatus, setAiStatus] = useState<AiStatus | null>(null);

  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [loadingStage, setLoadingStage] = useState('Reviewing your request...');
  const [streamingText, setStreamingText] = useState('');
  const [busyActionId, setBusyActionId] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [expandedTables, setExpandedTables] = useState<Record<string, boolean>>({});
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
  }, [messages, sending, streamingText]);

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

  const contextualLoadingLabel = (text: string) => {
    const low = text.toLowerCase();
    if (low.includes('health') || low.includes('checklist') || low.includes('issue') || low.includes('recommended')) {
      return 'Reviewing your Financial Health findings...';
    }
    if (low.includes('duplicate')) return 'Scanning for duplicate transactions...';
    if (low.includes('undo') || low.includes('rollback')) return 'Preparing rollback preview...';
    if (low.includes('categoris') || low.includes('categoriz')) return 'Matching merchant transactions...';
    return 'Analyzing your financial records...';
  };

  const sendPrompt = async (textOverride?: string) => {
    const promptText = (textOverride ?? input).trim();
    if (!promptText || sending) return;

    setSending(true);
    setLoadingStage(contextualLoadingLabel(promptText));
    setStreamingText('');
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
      let finalPayload: {
        conversation_id: string;
        user_message: ChatMessage;
        assistant_message: ChatMessage;
      } | null = null;

      // Try SSE streaming endpoint first; fall back cleanly to JSON endpoint if unavailable
      const streamRes = await apiFetch('/api/ai/assistant/chat/stream', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message: promptText,
          conversation_id: activeConvId,
        }),
      });

      if (streamRes.ok && streamRes.body) {
        const reader = streamRes.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const frames = buffer.split('\n\n');
          buffer = frames.pop() || '';
          for (const frame of frames) {
            const line = frame.split('\n').find((l) => l.startsWith('data: '));
            if (!line) continue;
            const evt = JSON.parse(line.slice(6));
            if (evt.type === 'status' && evt.text) {
              setLoadingStage(evt.text);
            } else if (evt.type === 'delta' && evt.text) {
              setStreamingText((prev) => prev + evt.text);
            } else if (evt.type === 'done' && evt.payload) {
              finalPayload = evt.payload;
            }
          }
        }
      }

      if (!finalPayload) {
        finalPayload = await apiPost<{
          conversation_id: string;
          user_message: ChatMessage;
          assistant_message: ChatMessage;
        }>('/api/ai/assistant/chat', {
          message: promptText,
          conversation_id: activeConvId,
        });
      }

      setActiveConvId(finalPayload.conversation_id);
      setMessages((prev) => [
        ...prev.filter((m) => m.id !== tempUserId),
        finalPayload.user_message,
        finalPayload.assistant_message,
      ]);
      await loadConversations();
    } catch (e: any) {
      setMessages((prev) => prev.filter((m) => m.id !== tempUserId));
      setErrorMsg(e?.message || 'Could not process your request.');
    } finally {
      setSending(false);
      setStreamingText('');
    }
  };

  const handleConfirmPending = async (pendingActionId: string) => {
    setBusyActionId(pendingActionId);
    setErrorMsg(null);
    try {
      const res = await apiPost<{
        status: string;
        primary_revision_id?: string | null;
        revision_ids?: string[];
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
                  revision_ids: res.revision_ids || undefined,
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

  const renderCollapsibleTransactionTable = (
    txns: TransactionSummary[],
    tableKey: string,
    defaultCollapsed = false,
  ) => {
    if (!txns || txns.length === 0) return null;
    const isExpanded = expandedTables[tableKey] ?? !defaultCollapsed;
    const limit = isExpanded ? txns.length : 0;

    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem' }}>
        {defaultCollapsed && (
          <button
            type="button"
            className="btn btn-ghost"
            style={{ alignSelf: 'flex-start', padding: '0.35rem 0.7rem', fontSize: '0.8rem' }}
            onClick={() =>
              setExpandedTables((prev) => ({ ...prev, [tableKey]: !isExpanded }))
            }
          >
            {isExpanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
            {isExpanded
              ? `Hide affected transactions (${txns.length})`
              : `Show affected transactions (${txns.length})`}
          </button>
        )}

        {limit > 0 && (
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
                {txns.slice(0, limit).map((t) => (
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
        )}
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
    const tableKey = `preview-${msg.id}`;
    const shouldCollapseByDefault = orderedIds.length > 5;
    const showTable = expandedTables[tableKey] ?? !shouldCollapseByDefault;

    return (
      <div className="assistant-action-card">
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
          <>
            {shouldCollapseByDefault && (
              <button
                type="button"
                className="btn btn-ghost"
                style={{ alignSelf: 'flex-start', padding: '0.35rem 0.7rem', fontSize: '0.8rem' }}
                onClick={() =>
                  setExpandedTables((prev) => ({ ...prev, [tableKey]: !showTable }))
                }
              >
                {showTable ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                {showTable
                  ? `Hide Before & After details (${orderedIds.length} records)`
                  : `View Before & After details (${orderedIds.length} records)`}
              </button>
            )}

            {showTable && (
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
          </>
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

  const renderSingleResultCard = (msg: ChatMessage, res: Record<string, any>, keySuffix = '') => {
    if (!res || !res.kind) return null;

    if (res.kind === 'write_preview') {
      return renderWritePreview(msg, res);
    }

    if (res.kind === 'transaction_list') {
      const txns: TransactionSummary[] = res.transactions || [];
      return renderCollapsibleTransactionTable(txns, `txns-${msg.id}-${keySuffix}`, txns.length > 8);
    }

    if (res.kind === 'duplicate_list' && res.duplicates?.length) {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
          {(res.duplicates as any[]).slice(0, 6).map((d, idx) => (
            <div key={idx} className="candidate-card">
              <div style={{ fontWeight: 600 }}>{d.title}</div>
              <div style={{ color: 'var(--text-secondary)', fontSize: '0.8rem', marginTop: '0.2rem' }}>
                {d.explanation}
              </div>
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
      );
    }

    if (res.kind === 'audit_report' && res.missing_from_gmail_transactions?.length) {
      return renderCollapsibleTransactionTable(
        res.missing_from_gmail_transactions,
        `gmail-${msg.id}-${keySuffix}`,
        true,
      );
    }

    return null;
  };

  const renderResultBody = (msg: ChatMessage) => {
    const meta = msg.metadata || {};
    const res = meta.result || {};

    return (
      <>
        {meta.kind === 'action_executed' && meta.revision_id && (
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
            {meta.can_undo && meta.revision_status !== 'ROLLED_BACK' && (
              <button
                className="btn-warning"
                disabled={busyActionId === meta.revision_id}
                onClick={() => handleUndoRevision(meta.revision_id!)}
              >
                <RotateCcw size={14} />
                {busyActionId === meta.revision_id ? 'Undoing...' : 'Undo This Action'}
              </button>
            )}
            {meta.revision_status === 'ROLLED_BACK' && (
              <span className="source-badge" style={{ color: '#fbbf24' }}>
                Undone — previous values restored
              </span>
            )}
          </div>
        )}

        {renderSingleResultCard(msg, res, 'primary')}

        {meta.secondary_results?.map((sec, idx) => (
          <React.Fragment key={idx}>{renderSingleResultCard(msg, sec, `sec-${idx}`)}</React.Fragment>
        ))}

        {meta.follow_up_suggestions && meta.follow_up_suggestions.length > 0 && (
          <div className="followup-chips">
            {meta.follow_up_suggestions.map((sug) => (
              <button
                key={sug}
                type="button"
                className="followup-chip"
                disabled={sending}
                onClick={() => sendPrompt(sug)}
              >
                {sug}
              </button>
            ))}
          </div>
        )}

        {(meta.tool_name || meta.interpreter_mode) && (
          <details style={{ fontSize: '0.75rem', color: 'var(--text-secondary)', marginTop: '0.15rem' }}>
            <summary style={{ cursor: 'pointer' }}>Developer Diagnostics</summary>
            <div style={{ marginTop: '0.35rem', padding: '0.45rem 0.6rem', background: 'var(--bg-secondary)', borderRadius: '6px' }}>
              Mode: {meta.interpreter_mode || '—'} · Tool: {meta.tool_name || 'conversational'}
            </div>
          </details>
        )}
      </>
    );
  };

  const connectionBadgeLabel = () => {
    const state = aiStatus?.gemini.connection_state;
    if (state === 'connected') return `Gemini Connected (${aiStatus?.gemini.model})`;
    if (state === 'unavailable') return 'Built-in Financial Assistant Active';
    if (state === 'configured') return `Gemini Intent Ready (${aiStatus?.gemini.model})`;
    return 'Built-in Financial Assistant Mode';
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
            Ask naturally about your Financial Health findings, recommended corrections, spending, or transactions. Every write requires your confirmation.
          </p>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', alignItems: 'center' }}>
          <span className="source-badge" style={{ color: '#34d399', borderColor: 'rgba(16, 185, 129, 0.35)' }}>
            <ShieldCheck size={14} style={{ marginRight: '0.3rem' }} />
            Financial data stays private
          </span>
          <span
            className="source-badge"
            title={aiStatus?.gemini.unavailable_reason || undefined}
            style={
              aiStatus?.gemini.connection_state === 'connected'
                ? { color: '#34d399', borderColor: 'rgba(16, 185, 129, 0.35)' }
                : aiStatus?.gemini.connection_state === 'unavailable'
                  ? { color: '#fbbf24', borderColor: 'rgba(245, 158, 11, 0.35)' }
                  : undefined
            }
          >
            <Sparkles size={14} style={{ marginRight: '0.3rem' }} />
            {connectionBadgeLabel()}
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
                Your conversations will appear here.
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

        <section className="assistant-chat-panel">
          <div className="assistant-messages">
            {messages.length === 0 ? (
              <div style={{ margin: 'auto', maxWidth: '720px', width: '100%', padding: '1rem' }}>
                <div style={{ textAlign: 'center', marginBottom: '1rem' }}>
                  <Bot size={36} style={{ color: 'var(--accent-primary)', marginBottom: '0.45rem' }} />
                  <h2 style={{ margin: '0 0 0.35rem', fontSize: '1.15rem' }}>
                    How can I help with your finances today?
                  </h2>
                  <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: '0.88rem' }}>
                    Ask about your Financial Health findings, recommended corrections, spending totals, or start with a suggestion below.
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
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                      <Bot size={14} style={{ color: 'var(--accent-primary)' }} />
                      <span>FinTrack Assistant</span>
                    </div>

                    {msg.metadata?.notice && (
                      <div style={{ fontSize: '0.8rem', color: '#fbbf24', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                        <AlertTriangle size={14} />
                        <span>{msg.metadata.notice}</span>
                      </div>
                    )}

                    <MarkdownView content={msg.content} />

                    {renderResultBody(msg)}
                  </div>
                ),
              )
            )}

            {sending && (
              <div className="assistant-bubble-ai">
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', color: 'var(--text-secondary)', fontSize: '0.86rem' }}>
                  <RefreshCw size={15} className="spin" />
                  <span>{loadingStage}</span>
                </div>
                {streamingText && <MarkdownView content={streamingText} />}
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
              placeholder="Ask about Financial Health issues, apply recommended fixes, undo changes, or check expenses..."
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
