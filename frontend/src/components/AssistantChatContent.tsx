import React, { useEffect, useRef, useState } from 'react';
import {
  Bot,
  Send,
  AlertTriangle,
  RefreshCw,
  ChevronDown,
  ChevronRight,
  XCircle,
  Sparkles,
} from 'lucide-react';
import { useAssistant } from '../context/AssistantContext';
import type { ChatMessage } from '../context/AssistantContext';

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

export function MarkdownView({ content }: { content: string }) {
  const lines = (content || '').split('\n');
  const elements: React.ReactNode[] = [];
  let i = 0;
  let keyCounter = 0;

  while (i < lines.length) {
    const trimmed = lines[i].trim();
    if (!trimmed) {
      i++;
      continue;
    }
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
    if (trimmed.startsWith('|') && i + 1 < lines.length && lines[i + 1].trim().startsWith('|')) {
      const parseRow = (r: string) =>
        r.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
      const headers = parseRow(trimmed);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(parseRow(lines[i]));
        i++;
      }
      elements.push(
        <div key={keyCounter++} style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
          <table className="txn-table">
            <thead>
              <tr>{headers.map((h, idx) => <th key={idx}>{h}</th>)}</tr>
            </thead>
            <tbody>
              {rows.map((r, rIdx) => (
                <tr key={rIdx}>{r.map((cell, cIdx) => <td key={cIdx}>{renderInlineMarkdown(cell)}</td>)}</tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }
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
        <ul key={keyCounter++}>{items.map((item, idx) => <li key={idx}>{renderInlineMarkdown(item)}</li>)}</ul>,
      );
      continue;
    }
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
        <ol key={keyCounter++}>{items.map((item, idx) => <li key={idx}>{renderInlineMarkdown(item)}</li>)}</ol>,
      );
      continue;
    }
    elements.push(<p key={keyCounter++}>{renderInlineMarkdown(trimmed)}</p>);
    i++;
  }

  return <div className="md-body">{elements}</div>;
}

export const AssistantChatContent: React.FC<{ compact?: boolean }> = ({ compact = false }) => {
  const {
    messages,
    contextInsights,
    contextLoading,
    contextError,
    aiStatus,
    sending,
    loadingStage,
    streamingText,
    errorMsg,
    setErrorMsg,
    sendPrompt,
  } = useAssistant();

  const [input, setInput] = useState('');
  const [expandedTables, setExpandedTables] = useState<Record<string, boolean>>({});
  const messagesEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, sending, streamingText]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!input.trim() || sending) return;
    const text = input;
    setInput('');
    sendPrompt(text);
  };

  const renderCollapsibleTransactions = (
    txns: TransactionSummary[],
    tableKey: string,
    defaultCollapsed: boolean,
  ) => {
    if (!txns || txns.length === 0) return null;
    const isExpanded = expandedTables[tableKey] ?? !defaultCollapsed;
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
        <button
          type="button"
          className="btn btn-ghost"
          style={{ alignSelf: 'flex-start', padding: '0.32rem 0.68rem', fontSize: '0.78rem' }}
          onClick={() => setExpandedTables((prev) => ({ ...prev, [tableKey]: !isExpanded }))}
        >
          {isExpanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          {isExpanded ? `Hide transactions (${txns.length})` : `Show transactions (${txns.length})`}
        </button>

        {isExpanded && (
          <div style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
            <table className="txn-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Description</th>
                  <th>Account</th>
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

  const renderCardPayload = (msg: ChatMessage, res: Record<string, any>, suffix = '') => {
    if (!res || !res.kind) return null;

    if (res.metrics && Array.isArray(res.metrics) && res.metrics.length > 0) {
      return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
          <div className="analyst-metric-grid">
            {(res.metrics as Array<{ label: string; value: string; note?: string }>).map((m, idx) => (
              <div key={idx} className="analyst-metric-card">
                <div className="analyst-metric-label">{m.label}</div>
                <div className="analyst-metric-val">{formatMoney(m.value)}</div>
                {m.note && <div className="analyst-metric-note">{m.note}</div>}
              </div>
            ))}
          </div>

          {res.plan_categories && res.plan_categories.length > 0 && (
            <div>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: '0.32rem 0.68rem', fontSize: '0.78rem', marginBottom: '0.4rem' }}
                onClick={() =>
                  setExpandedTables((prev) => ({
                    ...prev,
                    [`plan-${msg.id}-${suffix}`]: !prev[`plan-${msg.id}-${suffix}`],
                  }))
                }
              >
                {expandedTables[`plan-${msg.id}-${suffix}`] ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                {expandedTables[`plan-${msg.id}-${suffix}`]
                  ? 'Hide category plan comparison'
                  : `Show category plan comparison (${res.plan_categories.length})`}
              </button>
              {expandedTables[`plan-${msg.id}-${suffix}`] && (
                <div style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
                  <table className="txn-table">
                    <thead>
                      <tr>
                        <th>Category</th>
                        <th>Planned</th>
                        <th>Actual</th>
                        <th>Remaining</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(res.plan_categories as any[]).map((c, idx) => (
                        <tr key={idx}>
                          <td>{c.category}</td>
                          <td>{formatMoney(c.planned)}</td>
                          <td>{formatMoney(c.actual)}</td>
                          <td style={{ fontWeight: 600 }}>{formatMoney(c.remaining)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}

          {res.categories && res.categories.length > 0 && (
            <div>
              <button
                type="button"
                className="btn btn-ghost"
                style={{ padding: '0.32rem 0.68rem', fontSize: '0.78rem', marginBottom: '0.4rem' }}
                onClick={() =>
                  setExpandedTables((prev) => ({
                    ...prev,
                    [`cats-${msg.id}-${suffix}`]: !prev[`cats-${msg.id}-${suffix}`],
                  }))
                }
              >
                {expandedTables[`cats-${msg.id}-${suffix}`] ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                {expandedTables[`cats-${msg.id}-${suffix}`]
                  ? 'Hide category breakdown'
                  : `Show category breakdown (${res.categories.length})`}
              </button>
              {expandedTables[`cats-${msg.id}-${suffix}`] && (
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
              )}
            </div>
          )}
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
              <div style={{ color: 'var(--text-secondary)', fontSize: '0.78rem' }}>{a.institution}</div>
              <div style={{ fontSize: '1rem', fontWeight: 700, marginTop: '0.3rem' }}>
                {formatMoney(a.latest_balance, a.currency)}
              </div>
              {a.latest_balance_date && (
                <div style={{ fontSize: '0.74rem', color: 'var(--text-secondary)' }}>
                  As of {formatDate(a.latest_balance_date)}
                </div>
              )}
            </div>
          ))}
        </div>
      );
    }

    if (res.kind === 'transaction_list' && res.transactions?.length) {
      // Collapse transaction tables by default so answers stay concise unless expanded
      return renderCollapsibleTransactions(res.transactions, `txns-${msg.id}-${suffix}`, true);
    }

    if (res.kind === 'audit_report' && res.missing_from_gmail_transactions?.length) {
      return renderCollapsibleTransactions(
        res.missing_from_gmail_transactions,
        `gmail-${msg.id}-${suffix}`,
        true,
      );
    }

    return null;
  };

  const suggested = contextInsights?.suggested_questions || [
    'How am I doing financially this month?',
    'Analyse my financial plan.',
    'Compare my spending this month with last month.',
    'What are my largest recurring expenses?',
  ];

  const showGeminiNotice = aiStatus?.gemini.connection_state === 'unavailable';

  return (
    <div style={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }}>
      {contextError && (
        <div className="assistant-context-error" role="status">
          Current page insights could not be loaded ({contextError}). You can still chat; the server will validate the requested context.
        </div>
      )}
      {errorMsg && (
        <div className="result-banner error" style={{ margin: '0.5rem 0.75rem 0', justifyContent: 'space-between' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', fontSize: '0.84rem' }}>
            <AlertTriangle size={15} />
            <span>{errorMsg}</span>
          </div>
          <button className="icon-btn" onClick={() => setErrorMsg(null)}>
            <XCircle size={14} />
          </button>
        </div>
      )}

      {showGeminiNotice && (
        <div
          style={{
            padding: '0.45rem 0.9rem',
            background: 'rgba(245, 158, 11, 0.08)',
            borderBottom: '1px solid rgba(245, 158, 11, 0.22)',
            fontSize: '0.78rem',
            color: '#fbbf24',
            display: 'flex',
            alignItems: 'center',
            gap: '0.4rem',
          }}
        >
          <Sparkles size={13} />
          <span>Cloud AI unavailable — using FinTrack&apos;s verified built-in financial analysis.</span>
        </div>
      )}

      <div className="assistant-messages" style={compact ? { padding: '0.85rem' } : undefined}>
        {messages.length === 0 ? (
          <div style={{ margin: 'auto', maxWidth: '640px', width: '100%' }}>
            {contextLoading && !contextInsights && (
              <div className="assistant-context-loading" role="status">
                <RefreshCw size={14} className="spin" />
                Loading verified financial context…
              </div>
            )}
            <div style={{ textAlign: 'center', marginBottom: '0.85rem' }}>
              <Bot size={compact ? 28 : 34} style={{ color: 'var(--accent-primary)', marginBottom: '0.35rem' }} />
              <h3 style={{ margin: '0 0 0.25rem', fontSize: compact ? '1rem' : '1.12rem' }}>
                Personal Financial Analyst
              </h3>
              <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: '0.83rem' }}>
                Viewing <strong>{contextInsights?.page || 'dashboard'}</strong> context ({contextInsights?.period_label || 'current period'})
                {contextInsights?.account_name ? ` · ${contextInsights.account_name}` : ''}.
              </p>
            </div>

            {contextInsights && contextInsights.insights.length > 0 && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.45rem', marginBottom: '0.85rem' }}>
                {contextInsights.insights.slice(0, compact ? 3 : 5).map((ins) => (
                  <button
                    key={ins.id}
                    type="button"
                    className="proactive-insight-card"
                    onClick={() => sendPrompt(ins.suggested_question)}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', fontWeight: 600, fontSize: '0.83rem', color: ins.severity === 'warning' ? '#fbbf24' : 'var(--text-primary)' }}>
                      <AlertTriangle size={14} />
                      <span>{ins.title}</span>
                    </div>
                    <div style={{ fontSize: '0.79rem', color: 'var(--text-secondary)', marginTop: '0.18rem' }}>
                      {ins.detail}
                    </div>
                  </button>
                ))}
              </div>
            )}

            <div className="assistant-suggestions" style={compact ? { gridTemplateColumns: '1fr' } : undefined}>
              {suggested.map((cmd) => (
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
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', fontSize: '0.76rem', color: 'var(--text-secondary)' }}>
                  <Bot size={14} style={{ color: 'var(--accent-primary)' }} />
                  <span>FinTrack Analyst</span>
                </div>

                <MarkdownView content={msg.content} />

                {msg.metadata?.result && renderCardPayload(msg, msg.metadata.result, 'primary')}

                {msg.metadata?.secondary_results?.map((sec, idx) => (
                  <React.Fragment key={idx}>{renderCardPayload(msg, sec, `sec-${idx}`)}</React.Fragment>
                ))}

                {msg.metadata?.follow_up_suggestions && msg.metadata.follow_up_suggestions.length > 0 && (
                  <div className="followup-chips">
                    {msg.metadata.follow_up_suggestions.map((sug) => (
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
              </div>
            ),
          )
        )}

        {sending && (
          <div className="assistant-bubble-ai">
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem', color: 'var(--text-secondary)', fontSize: '0.84rem' }}>
              <RefreshCw size={15} className="spin" />
              <span>{loadingStage}</span>
            </div>
            {streamingText && <MarkdownView content={streamingText} />}
          </div>
        )}
        <div ref={messagesEndRef} />
      </div>

      <form className="assistant-composer" onSubmit={handleSubmit}>
        <textarea
          className="assistant-textarea"
          placeholder="Ask e.g. 'How am I doing?' or 'Analyse my financial plan'..."
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault();
              handleSubmit(e);
            }
          }}
          disabled={sending}
        />
        <button type="submit" className="btn btn-primary" disabled={sending || !input.trim()}>
          <Send size={15} />
          {compact ? '' : 'Send'}
        </button>
      </form>
    </div>
  );
};
