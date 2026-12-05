import React, { useCallback, useEffect, useState } from 'react';
import {
  ShieldCheck,
  Sparkles,
  RefreshCw,
  Eye,
  CheckCircle,
  XCircle,
  RotateCcw,
  AlertTriangle,
  Cpu,
} from 'lucide-react';
import { apiGet, apiPost } from '../lib/api';

interface AiStatus {
  gemini: {
    configured: boolean;
    model: string;
    tier: string;
    tier_reason: string;
    max_output_tokens: number;
    synthetic_only: boolean;
    personal_data_blocked: boolean;
  };
  ollama: {
    configured: boolean;
    base_url: string | null;
    model: string | null;
    local_only: boolean;
  };
  guards: {
    ai_db_writes_blocked: boolean;
    deterministic_validation_required: boolean;
    paid_models_blocked: boolean;
  };
}

interface AuditFinding {
  id: string;
  account_id: string | null;
  transaction_id: string | null;
  related_transaction_id: string | null;
  finding_type: string;
  severity: 'HIGH' | 'MEDIUM' | 'LOW';
  status: string;
  title: string;
  explanation: string;
  suggested_action: string;
  proposed_patch: Record<string, any> | null;
  confidence: number;
  detector_source: string;
  created_at: string;
}

interface AuditRevision {
  id: string;
  finding_id: string;
  action_type: string;
  status: 'APPLIED' | 'ROLLED_BACK';
  before_snapshot: any;
  after_snapshot: any;
  applied_by: string;
  applied_at: string;
  rolled_back_at: string | null;
}

interface PreviewResult {
  finding_id: string;
  finding_type: string;
  suggested_action: string;
  before_transactions: any[];
  after_transactions: any[];
  deleted_transaction_ids: string[];
  before_summary: Record<string, any>;
  after_summary: Record<string, any>;
}

const SEVERITY_COLORS: Record<string, string> = {
  HIGH: '#ef4444',
  MEDIUM: '#f59e0b',
  LOW: '#3b82f6',
};

export const Audit: React.FC = () => {
  const [aiStatus, setAiStatus] = useState<AiStatus | null>(null);
  const [pingResult, setPingResult] = useState<any>(null);
  const [pingBusy, setPingBusy] = useState(false);

  const [tab, setTab] = useState<'OPEN' | 'APPLIED' | 'DISMISSED' | 'REVISIONS'>('OPEN');
  const [findings, setFindings] = useState<AuditFinding[]>([]);
  const [counts, setCounts] = useState({ open: 0, high: 0, medium: 0, low: 0, applied: 0, dismissed: 0 });
  const [revisions, setRevisions] = useState<AuditRevision[]>([]);
  const [loading, setLoading] = useState(true);
  const [scanning, setScanning] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [preview, setPreview] = useState<PreviewResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadAiStatus = useCallback(async () => {
    try {
      const status = await apiGet<AiStatus>('/api/ai/status');
      setAiStatus(status);
    } catch (err: any) {
      setError(err.message);
    }
  }, []);

  const loadAuditData = useCallback(async () => {
    setLoading(true);
    try {
      const statusParam = tab === 'OPEN' ? 'OPEN,PREVIEWED' : tab === 'REVISIONS' ? '' : tab;
      const [findingsRes, revisionsRes] = await Promise.all([
        apiGet<{ findings: AuditFinding[]; counts: typeof counts }>(
          statusParam ? `/api/audit/findings?status=${encodeURIComponent(statusParam)}` : '/api/audit/findings',
        ),
        apiGet<{ revisions: AuditRevision[] }>('/api/audit/revisions'),
      ]);
      setFindings(findingsRes.findings || []);
      setCounts(findingsRes.counts || { open: 0, high: 0, medium: 0, low: 0, applied: 0, dismissed: 0 });
      setRevisions(revisionsRes.revisions || []);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [tab]);

  useEffect(() => {
    loadAiStatus();
  }, [loadAiStatus]);

  useEffect(() => {
    loadAuditData();
  }, [loadAuditData]);

  const handleTestConnection = async () => {
    setPingBusy(true);
    setError(null);
    setPingResult(null);
    try {
      const res = await apiPost('/api/ai/test-connection');
      setPingResult(res);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setPingBusy(false);
    }
  };

  const handleScan = async () => {
    setScanning(true);
    setError(null);
    setNotice(null);
    try {
      const res = await apiPost<any>('/api/audit/scan');
      setNotice(
        `Audit scan finished: ${res.new_findings_created} new finding(s), ${res.stale_findings_resolved} resolved, ${res.open_findings_total} open.`,
      );
      await loadAuditData();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setScanning(false);
    }
  };

  const handlePreview = async (id: string) => {
    setBusyId(id);
    setError(null);
    try {
      const res = await apiPost<PreviewResult>(`/api/audit/findings/${id}/preview`);
      setPreview(res);
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  const handleApprove = async (id: string) => {
    setBusyId(id);
    setError(null);
    setNotice(null);
    try {
      const rev = await apiPost<AuditRevision>(`/api/audit/findings/${id}/approve`);
      setNotice(`Applied ${rev.action_type} (revision ${rev.id.slice(0, 8)}). Rollback is available in Revision History.`);
      setPreview(null);
      await loadAuditData();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  const handleDismiss = async (id: string) => {
    setBusyId(id);
    setError(null);
    try {
      await apiPost(`/api/audit/findings/${id}/dismiss`);
      if (preview?.finding_id === id) setPreview(null);
      await loadAuditData();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  const handleRollback = async (revisionId: string) => {
    setBusyId(revisionId);
    setError(null);
    setNotice(null);
    try {
      await apiPost(`/api/audit/revisions/${revisionId}/rollback`);
      setNotice(`Rolled back revision ${revisionId.slice(0, 8)} and reopened its audit finding.`);
      await loadAuditData();
    } catch (err: any) {
      setError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  return (
    <div className="page-container">
      <div className="page-header">
        <div>
          <h2>AI Audit &amp; Reconciliation Review</h2>
          <p className="page-subtitle">
            Deterministic anomaly checks, correction previews, approval audit trail, and AI connection status
          </p>
        </div>
        <button className="btn" onClick={handleScan} disabled={scanning}>
          <RefreshCw size={16} /> {scanning ? 'Scanning...' : 'Run Audit Scan'}
        </button>
      </div>

      {error && (
        <div className="result-banner error" style={{ marginBottom: '1rem' }}>
          <AlertTriangle size={16} /> {error}
        </div>
      )}
      {notice && (
        <div className="result-banner success" style={{ marginBottom: '1rem' }}>
          <CheckCircle size={16} /> {notice}
        </div>
      )}

      {/* AI Settings & Connection Status */}
      <div className="card" style={{ marginBottom: '1.25rem' }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '1rem', flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
            <Cpu size={22} color="var(--accent-primary)" />
            <div>
              <h3 style={{ marginBottom: '0.2rem' }}>AI Settings &amp; Connection Status</h3>
              <p className="page-subtitle">
                Gemini: <strong>{aiStatus?.gemini.configured ? 'Configured' : 'Not configured'}</strong> · Model:{' '}
                <strong>{aiStatus?.gemini.model ?? '—'}</strong> ({aiStatus?.gemini.tier ?? 'unknown'}) · Local Ollama:{' '}
                <strong>{aiStatus?.ollama.configured ? aiStatus.ollama.model : 'Not configured'}</strong>
              </p>
            </div>
          </div>
          <button className="btn btn-secondary" onClick={handleTestConnection} disabled={pingBusy || !aiStatus?.gemini.configured}>
            <Sparkles size={16} /> {pingBusy ? 'Testing...' : 'Test Gemini Connection (Synthetic)'}
          </button>
        </div>

        <div style={{ display: 'flex', gap: '0.75rem', flexWrap: 'wrap', marginTop: '0.85rem', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
          <span className="status-badge" style={{ color: '#10b981', borderColor: '#10b98144' }}>
            <ShieldCheck size={14} /> Personal financial data blocked from unpaid Gemini
          </span>
          <span className="status-badge" style={{ color: '#3b82f6', borderColor: '#3b82f644' }}>
            AI direct DB writes blocked
          </span>
          <span className="status-badge" style={{ color: '#8b5cf6', borderColor: '#8b5cf644' }}>
            Deterministic Decimal validation required
          </span>
        </div>

        {pingResult && (
          <div style={{ marginTop: '0.85rem', fontSize: '0.88rem', color: 'var(--text-secondary)' }}>
            Gemini synthetic check: <strong>{pingResult.reply}</strong> · model <code>{pingResult.model}</code> ({pingResult.tier}) · tokens{' '}
            {pingResult.prompt_token_count ?? 0}/{pingResult.output_token_count ?? 0}
          </div>
        )}
      </div>

      {/* Audit Tabs */}
      <div style={{ display: 'flex', gap: '0.5rem', marginBottom: '1rem', flexWrap: 'wrap' }}>
        <button className={`btn ${tab === 'OPEN' ? '' : 'btn-secondary'}`} onClick={() => setTab('OPEN')}>
          Open ({counts.open})
        </button>
        <button className={`btn ${tab === 'APPLIED' ? '' : 'btn-secondary'}`} onClick={() => setTab('APPLIED')}>
          Applied ({counts.applied})
        </button>
        <button className={`btn ${tab === 'DISMISSED' ? '' : 'btn-secondary'}`} onClick={() => setTab('DISMISSED')}>
          Dismissed ({counts.dismissed})
        </button>
        <button className={`btn ${tab === 'REVISIONS' ? '' : 'btn-secondary'}`} onClick={() => setTab('REVISIONS')}>
          Revision History &amp; Rollback ({revisions.length})
        </button>
      </div>

      {/* Correction Preview Drawer / Panel */}
      {preview && (
        <div className="card" style={{ marginBottom: '1.25rem', borderColor: 'var(--accent-primary)' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.75rem' }}>
            <h3>Correction Preview ({preview.suggested_action})</h3>
            <div style={{ display: 'flex', gap: '0.5rem' }}>
              <button className="btn" onClick={() => handleApprove(preview.finding_id)} disabled={busyId === preview.finding_id}>
                <CheckCircle size={15} /> Approve &amp; Apply
              </button>
              <button className="btn btn-secondary" onClick={() => setPreview(null)}>
                Close
              </button>
            </div>
          </div>

          <div className="import-detail-grid" style={{ marginBottom: '0.85rem' }}>
            <div>
              <div className="detail-label">Income (Before → After)</div>
              <div className="detail-value">
                {preview.before_summary.total_income} → {preview.after_summary.total_income}
              </div>
            </div>
            <div>
              <div className="detail-label">Spending (Before → After)</div>
              <div className="detail-value">
                {preview.before_summary.total_spending} → {preview.after_summary.total_spending}
              </div>
            </div>
            <div>
              <div className="detail-label">Transfers (Before → After)</div>
              <div className="detail-value">
                {preview.before_summary.internal_transfers} → {preview.after_summary.internal_transfers}
              </div>
            </div>
            <div>
              <div className="detail-label">Transactions Removed</div>
              <div className="detail-value">{preview.deleted_transaction_ids.length}</div>
            </div>
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '0.75rem', fontSize: '0.82rem' }}>
            <div>
              <strong>Before</strong>
              <pre style={{ whiteSpace: 'pre-wrap', opacity: 0.85 }}>
                {JSON.stringify(
                  preview.before_transactions.map(t => ({
                    id: t.id,
                    source: t.source,
                    date: t.transaction_date,
                    amount: t.amount,
                    kind: t.transaction_kind,
                    category: t.category,
                    transfer_group_id: t.transfer_group_id,
                  })),
                  null,
                  2,
                )}
              </pre>
            </div>
            <div>
              <strong>After</strong>
              <pre style={{ whiteSpace: 'pre-wrap', opacity: 0.85 }}>
                {JSON.stringify(
                  preview.after_transactions.map(t => ({
                    id: t.id,
                    source: t.source,
                    date: t.transaction_date,
                    amount: t.amount,
                    kind: t.transaction_kind,
                    category: t.category,
                    transfer_group_id: t.transfer_group_id,
                  })),
                  null,
                  2,
                )}
              </pre>
            </div>
          </div>
        </div>
      )}

      {/* Main List */}
      {loading ? (
        <div className="table-loading">
          <div className="loader" style={{ width: 36, height: 36 }} />
        </div>
      ) : tab === 'REVISIONS' ? (
        revisions.length === 0 ? (
          <div className="card" style={{ textAlign: 'center', padding: '2.5rem', color: 'var(--text-secondary)' }}>
            No approved audit revisions yet.
          </div>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
            {revisions.map(rev => (
              <div key={rev.id} className="card" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '1rem', flexWrap: 'wrap' }}>
                <div>
                  <div style={{ fontWeight: 600 }}>
                    {rev.action_type} · <span style={{ color: rev.status === 'APPLIED' ? '#10b981' : '#f59e0b' }}>{rev.status}</span>
                  </div>
                  <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                    Revision {rev.id.slice(0, 8)} · Applied {new Date(rev.applied_at).toLocaleString()} by {rev.applied_by}
                    {rev.rolled_back_at && ` · Rolled back ${new Date(rev.rolled_back_at).toLocaleString()}`}
                  </div>
                </div>
                {rev.status === 'APPLIED' && (
                  <button className="btn btn-secondary" onClick={() => handleRollback(rev.id)} disabled={busyId === rev.id}>
                    <RotateCcw size={15} /> Rollback
                  </button>
                )}
              </div>
            ))}
          </div>
        )
      ) : findings.length === 0 ? (
        <div className="card" style={{ textAlign: 'center', padding: '2.5rem', color: 'var(--text-secondary)' }}>
          No {tab.toLowerCase()} audit findings. Click <strong>Run Audit Scan</strong> to inspect transactions.
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
          {findings.map(f => {
            const sevColor = SEVERITY_COLORS[f.severity] || '#6b7280';
            const autoApplicable = !['REQUEST_REIMPORT', 'REVIEW_MANUALLY'].includes(f.suggested_action);
            return (
              <div key={f.id} className="card">
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: '1rem', flexWrap: 'wrap' }}>
                  <div style={{ flex: 1, minWidth: 240 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', marginBottom: '0.3rem', flexWrap: 'wrap' }}>
                      <span className="status-badge" style={{ color: sevColor, borderColor: `${sevColor}44` }}>
                        {f.severity}
                      </span>
                      <span className="source-badge">{f.finding_type}</span>
                      <span style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                        {f.detector_source} · {(f.confidence * 100).toFixed(0)}% confidence
                      </span>
                    </div>
                    <h4 style={{ marginBottom: '0.25rem' }}>{f.title}</h4>
                    <p style={{ fontSize: '0.88rem', color: 'var(--text-secondary)' }}>{f.explanation}</p>
                  </div>

                  {tab === 'OPEN' && (
                    <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
                      {autoApplicable && (
                        <>
                          <button className="btn btn-secondary" onClick={() => handlePreview(f.id)} disabled={busyId === f.id}>
                            <Eye size={15} /> Preview
                          </button>
                          <button className="btn" onClick={() => handleApprove(f.id)} disabled={busyId === f.id}>
                            <CheckCircle size={15} /> Approve
                          </button>
                        </>
                      )}
                      <button className="btn btn-secondary" onClick={() => handleDismiss(f.id)} disabled={busyId === f.id}>
                        <XCircle size={15} /> Dismiss
                      </button>
                    </div>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
