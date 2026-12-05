import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  ShieldCheck,
  Sparkles,
  RefreshCw,
  Eye,
  CheckCircle2,
  XCircle,
  RotateCcw,
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  SlidersHorizontal,
  Edit3,
  Cpu,
  History,
  CheckSquare,
  Square,
  Info,
  X,
} from 'lucide-react';
import { apiGet, apiPatch, apiPost } from '../lib/api';
import { usePageAssistantContext } from '../context/AssistantContext';

interface AiStatus {
  gemini: {
    configured: boolean;
    connected?: boolean;
    connection_state?: 'connected' | 'configured' | 'unavailable' | 'not_configured';
    unavailable_reason?: string | null;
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

interface AccountOption {
  id: string;
  name: string;
  institution: string;
  currency: string;
}

export interface TransactionSummary {
  id: string;
  description: string;
  date: string | null;
  amount: string;
  debit_amount?: string | null;
  credit_amount?: string | null;
  currency: string;
  balance_after?: string | null;
  source: string;
  source_label: string;
  transaction_kind: string;
  category: string | null;
  subcategory?: string | null;
  merchant?: string | null;
  account_id: string | null;
  account_name: string | null;
  institution?: string | null;
  is_manual?: boolean;
  classification_source?: string | null;
}

interface AuditFinding {
  id: string;
  account_id: string | null;
  account_name: string | null;
  transaction_id: string | null;
  related_transaction_id: string | null;
  finding_type: string;
  severity: 'HIGH' | 'MEDIUM' | 'LOW';
  status: 'OPEN' | 'APPLIED' | 'DISMISSED' | 'STALE';
  title: string;
  explanation: string;
  suggested_action: string;
  can_auto_fix: boolean;
  reversible: boolean;
  proposed_patch: Record<string, any> | null;
  confidence: number;
  detector_source: string;
  transaction: TransactionSummary | null;
  related_transaction: TransactionSummary | null;
  candidate_transactions: TransactionSummary[];
  created_at: string | null;
  updated_at: string | null;
}

interface FindingsCounts {
  open: number;
  auto_fixable: number;
  manual_review: number;
  high: number;
  medium: number;
  low: number;
  applied: number;
  dismissed: number;
}

interface PreviewResult {
  mode: 'single' | 'bulk';
  finding_id?: string;
  finding_ids?: string[];
  finding_type?: string;
  title?: string;
  can_auto_apply?: boolean;
  reversible: boolean;
  skipped?: Array<{ finding_id: string; reason: string }>;
  before_transactions: TransactionSummary[];
  after_transactions: TransactionSummary[];
  deleted_transaction_ids: string[];
  impact: {
    currency: string;
    income_delta: string;
    spending_delta: string;
    transfers_delta: string;
    duplicates_removed: number;
    balance_changed: boolean;
  };
  human_impacts: string[];
}

interface AuditRevision {
  id: string;
  finding_id: string | null;
  finding_type: string | null;
  title: string;
  action_type: string;
  status: 'APPLIED' | 'ROLLED_BACK';
  before_snapshot: { transactions?: TransactionSummary[] } | null;
  after_snapshot: { transactions?: TransactionSummary[] } | null;
  applied_by: string;
  applied_at: string | null;
  rolled_back_at: string | null;
}

interface ConfirmDialogState {
  title: string;
  message: string;
  confirmLabel: string;
  tone: 'success' | 'warning' | 'danger';
  onConfirm: () => Promise<void>;
}

const ISSUE_GROUP_META: Record<
  string,
  { label: string; summary: string; order: number }
> = {
  ZERO_AMOUNT: {
    label: 'Transactions Missing an Amount',
    summary: 'Entries showing Rs. 0.00 that can be matched with a statement or email record',
    order: 1,
  },
  CROSS_SOURCE_DUPLICATE: {
    label: 'Possible Duplicate Transactions',
    summary: 'Transactions recorded twice across bank statements and email alerts',
    order: 2,
  },
  AMBIGUOUS_MATCH: {
    label: 'Uncertain Matches Requiring Review',
    summary: 'Multiple similar entries exist — please compare them before deciding',
    order: 3,
  },
  INTERNAL_TRANSFER_CANDIDATE: {
    label: 'Internal Transfers Counted as Income or Spending',
    summary: 'Money moved between your own accounts that should be excluded from spending totals',
    order: 4,
  },
  TYPE_MISMATCH: {
    label: 'Transaction Direction Mismatches',
    summary: 'Entries where the money direction (money in vs money out) does not match the transaction type',
    order: 5,
  },
  UNCLASSIFIED_UNKNOWN: {
    label: 'Uncategorised Transactions',
    summary: 'Transactions missing a spending category or clear transaction type',
    order: 6,
  },
  RUNNING_BALANCE_MISMATCH: {
    label: 'Running Balance Mismatches',
    summary: 'Statement rows where the running balance changed by more or less than expected',
    order: 7,
  },
};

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

const DEFAULT_CATEGORIES = [
  'Food & Dining',
  'Groceries',
  'Transport',
  'Utilities & Bills',
  'Mobile & Internet',
  'Shopping',
  'Health & Medical',
  'Entertainment',
  'Education',
  'Rent & Housing',
  'Salary & Income',
  'Transfer',
  'Fees & Charges',
  'Other',
];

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
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  return parsed.toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
}

function formatDateTime(raw: string | null | undefined): string {
  if (!raw) return '—';
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  return parsed.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function humanKind(kind: string | null | undefined): string {
  if (!kind) return 'Uncategorised';
  return KIND_LABELS[kind] || kind.replace(/_/g, ' ').toLowerCase();
}

function humanGroupMeta(findingType: string) {
  return (
    ISSUE_GROUP_META[findingType] || {
      label: 'Other Financial Checks',
      summary: 'Items flagged by FinTrack for review',
      order: 99,
    }
  );
}

function severityDisplay(sev: 'HIGH' | 'MEDIUM' | 'LOW') {
  if (sev === 'HIGH') {
    return { label: 'Needs Urgent Check', bg: 'rgba(239, 68, 68, 0.14)', color: '#f87171', border: 'rgba(239, 68, 68, 0.35)' };
  }
  if (sev === 'MEDIUM') {
    return { label: 'Recommended', bg: 'rgba(245, 158, 11, 0.14)', color: '#fbbf24', border: 'rgba(245, 158, 11, 0.35)' };
  }
  return { label: 'Optional Check', bg: 'rgba(136, 150, 176, 0.14)', color: '#94a3b8', border: 'rgba(136, 150, 176, 0.3)' };
}

function describeFindingForUser(finding: AuditFinding) {
  const patch = finding.proposed_patch || {};
  const txn = finding.transaction;
  const currency = txn?.currency || 'NPR';

  let whatWrong = finding.explanation;
  let whyFlagged = 'Detected automatically by FinTrack financial consistency rules.';
  let recommendedAction = 'Review the transaction details and apply a correction if needed.';
  let effectWhenApplied = 'Updates the transaction record while keeping your original statement data untouched.';

  switch (finding.finding_type) {
    case 'ZERO_AMOUNT': {
      whatWrong =
        'This entry was imported with an amount of Rs. 0.00, so it is missing its real value.';
      if (patch.consolidate_gmail_id && finding.related_transaction) {
        whyFlagged = `A matching ${finding.related_transaction.source_label} record for ${formatMoney(
          patch.new_amount ?? finding.related_transaction.amount,
          currency,
        )} was found around the same date.`;
        recommendedAction =
          'Restore the real amount on this record and merge away the extra email duplicate.';
        effectWhenApplied = `Sets the amount to ${formatMoney(
          patch.new_amount ?? finding.related_transaction.amount,
          currency,
        )} and removes the redundant duplicate alert so nothing is double-counted.`;
      } else if (patch.mark_duplicate_or_remove) {
        whyFlagged =
          'This zero-amount entry already appears as a complete transaction from another source.';
        recommendedAction = 'Remove the redundant zero-amount entry.';
        effectWhenApplied =
          'Removes the incomplete Rs. 0.00 entry without affecting your real balances or totals.';
      } else if (patch.new_amount !== undefined) {
        whyFlagged =
          'The statement balance or original debit/credit columns show the true transaction amount.';
        recommendedAction = `Update the missing amount to ${formatMoney(patch.new_amount, currency)}.`;
        effectWhenApplied = `Updates the transaction amount to ${formatMoney(
          patch.new_amount,
          currency,
        )} without creating a duplicate entry.`;
      } else {
        whyFlagged =
          'No unique matching record or clear balance difference was found to infer the amount safely.';
        recommendedAction =
          'Check your original bank statement or receipt and edit or ignore this entry manually.';
        effectWhenApplied = 'No automatic change will be made unless you edit it manually.';
      }
      break;
    }
    case 'CROSS_SOURCE_DUPLICATE': {
      whatWrong =
        'The same payment appears to have been imported twice (from your statement and an email alert).';
      whyFlagged =
        'Both records share the same account, date window, and transaction amount.';
      recommendedAction = 'Keep the official statement record and remove the extra email copy.';
      effectWhenApplied =
        'Removes one duplicate copy so your income and spending totals are accurate.';
      break;
    }
    case 'AMBIGUOUS_MATCH': {
      const count = finding.candidate_transactions?.length || 0;
      whatWrong =
        'This zero-amount entry could match more than one existing alert from the same day.';
      whyFlagged = `FinTrack found ${count || 'multiple'} possible matching alerts and refused to guess which one is right.`;
      recommendedAction =
        'Compare the candidate transactions below and update manually or ignore if already handled.';
      effectWhenApplied = 'FinTrack will never auto-merge ambiguous matches.';
      break;
    }
    case 'INTERNAL_TRANSFER_CANDIDATE': {
      whatWrong =
        'This looks like money moved between your own accounts, but it is currently counted as income or spending.';
      whyFlagged =
        'Another matching entry of the same amount was found moving the opposite direction in one of your other accounts.';
      recommendedAction = 'Link both entries as an Internal Transfer.';
      effectWhenApplied =
        'Excludes this movement from income and spending reports while keeping account balances unchanged.';
      break;
    }
    case 'TYPE_MISMATCH': {
      whatWrong =
        'The transaction type does not match whether money entered or left your account.';
      whyFlagged =
        'For example, an incoming deposit was marked as an Expense, or an outgoing payment was marked as Income.';
      recommendedAction =
        finding.can_auto_fix && patch.transaction_kind
          ? `Update the transaction type to ${humanKind(patch.transaction_kind)}.`
          : 'Click "Edit Manually" to verify the right transaction type.';
      effectWhenApplied =
        'Fixes income and expense totals without changing the underlying transaction amount or balance.';
      break;
    }
    case 'UNCLASSIFIED_UNKNOWN': {
      whatWrong = 'This transaction does not yet have a clear type or category.';
      whyFlagged = 'Automatic rules did not recognise the payee or description.';
      recommendedAction =
        finding.can_auto_fix && patch.transaction_kind
          ? `Assign it as ${humanKind(patch.transaction_kind)}${
              patch.category ? ` under "${patch.category}"` : ''
            }.`
          : 'Click "Edit Manually" to choose the right type and category.';
      effectWhenApplied =
        'Improves your category breakdown without changing any monetary amounts or balances.';
      break;
    }
    case 'RUNNING_BALANCE_MISMATCH': {
      whatWrong =
        'The running balance after this entry did not match the previous balance plus this amount.';
      whyFlagged =
        'This usually means a row between statements was skipped, duplicated, or imported with Rs. 0.00.';
      recommendedAction =
        'Check neighbouring transactions on the same account or run a fresh statement import.';
      effectWhenApplied = 'Informational check only — no automatic edits are applied.';
      break;
    }
    default:
      break;
  }

  return {
    whatWrong,
    whyFlagged,
    recommendedAction,
    effectWhenApplied,
    reversibility: finding.reversible
      ? 'Reversible anytime from Change History'
      : 'Manual review only (no automatic changes)',
  };
}

export function Audit() {
  const [aiStatus, setAiStatus] = useState<AiStatus | null>(null);
  const [aiSettingsOpen, setAiSettingsOpen] = useState(false);
  const [aiPingResult, setAiPingResult] = useState<{
    ok: boolean;
    message: string;
    latency?: number;
  } | null>(null);
  const [testingAi, setTestingAi] = useState(false);

  const [accounts, setAccounts] = useState<AccountOption[]>([]);
  const [categories, setCategories] = useState<string[]>(DEFAULT_CATEGORIES);

  const [activeTab, setActiveTab] = useState<'OPEN' | 'APPLIED' | 'DISMISSED' | 'HISTORY'>('OPEN');
  const [findings, setFindings] = useState<AuditFinding[]>([]);
  const [counts, setCounts] = useState<FindingsCounts>({
    open: 0,
    auto_fixable: 0,
    manual_review: 0,
    high: 0,
    medium: 0,
    low: 0,
    applied: 0,
    dismissed: 0,
  });
  const [revisions, setRevisions] = useState<AuditRevision[]>([]);

  // Filters
  const [accountFilter, setAccountFilter] = useState('');
  const [typeFilter, setTypeFilter] = useState('');
  const [severityFilter, setSeverityFilter] = useState('');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');

  usePageAssistantContext({
    page: 'audit',
    account_id: accountFilter || undefined,
    date_from: dateFrom || undefined,
    date_to: dateTo || undefined,
  });

  // Grouping & selection
  const [expandedGroups, setExpandedGroups] = useState<Record<string, boolean>>({});
  const [selectedIds, setSelectedIds] = useState<Record<string, boolean>>({});

  // Loading & feedback states
  const [loading, setLoading] = useState(true);
  const [scanning, setScanning] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const [banner, setBanner] = useState<{ type: 'success' | 'error'; text: string } | null>(null);

  // Modals
  const [preview, setPreview] = useState<PreviewResult | null>(null);
  const [originalModalTxn, setOriginalModalTxn] = useState<{
    finding: AuditFinding;
    txn: TransactionSummary;
  } | null>(null);
  const [editModalFinding, setEditModalFinding] = useState<AuditFinding | null>(null);
  const [editKind, setEditKind] = useState('EXPENSE');
  const [editCategory, setEditCategory] = useState('');
  const [editMerchant, setEditMerchant] = useState('');
  const [confirmDialog, setConfirmDialog] = useState<ConfirmDialogState | null>(null);

  const loadMetadata = useCallback(async () => {
    try {
      const [acctData, catData, statusData] = await Promise.all([
        apiGet<AccountOption[]>('/api/accounts/'),
        apiGet<{ categories: string[] }>('/api/analytics/distinct-categories').catch(() => ({
          categories: [],
        })),
        apiGet<AiStatus>('/api/ai/status').catch(() => null),
      ]);
      setAccounts(acctData || []);
      const mergedCats = Array.from(
        new Set([...(catData?.categories || []), ...DEFAULT_CATEGORIES]),
      ).filter(Boolean);
      setCategories(mergedCats);
      if (statusData) setAiStatus(statusData);
    } catch {
      // Non-fatal metadata load
    }
  }, []);

  const loadData = useCallback(async () => {
    setLoading(true);
    try {
      const statusParam =
        activeTab === 'HISTORY' || activeTab === 'OPEN' ? 'OPEN,PREVIEWED' : activeTab;
      const params = new URLSearchParams();
      params.set('status', statusParam);
      if (accountFilter) params.set('account_id', accountFilter);
      if (typeFilter) params.set('finding_type', typeFilter);
      if (severityFilter) params.set('severity', severityFilter);
      if (dateFrom) params.set('date_from', dateFrom);
      if (dateTo) params.set('date_to', dateTo);

      const [findingsRes, revisionsRes] = await Promise.all([
        apiGet<{ findings: AuditFinding[]; counts: FindingsCounts }>(
          `/api/audit/findings?${params.toString()}`,
        ),
        apiGet<{ revisions: AuditRevision[] }>('/api/audit/revisions'),
      ]);

      const nextFindings = findingsRes.findings || [];
      setFindings(nextFindings);
      setCounts(
        findingsRes.counts || {
          open: 0,
          auto_fixable: 0,
          manual_review: 0,
          high: 0,
          medium: 0,
          low: 0,
          applied: 0,
          dismissed: 0,
        },
      );
      setRevisions(revisionsRes.revisions || []);
      setSelectedIds({});

      // Expand first 2 groups by default when groups appear
      setExpandedGroups((prev) => {
        const next = { ...prev };
        const distinctTypes = Array.from(new Set(nextFindings.map((f) => f.finding_type)));
        distinctTypes.forEach((ft, idx) => {
          if (next[ft] === undefined) {
            next[ft] = idx < 2;
          }
        });
        return next;
      });
    } catch (e: any) {
      setBanner({ type: 'error', text: e?.message || 'Unable to load Financial Health Check data.' });
    } finally {
      setLoading(false);
    }
  }, [activeTab, accountFilter, typeFilter, severityFilter, dateFrom, dateTo]);

  useEffect(() => {
    loadMetadata();
  }, [loadMetadata]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const handleScan = async () => {
    setScanning(true);
    setBanner(null);
    try {
      const res = await apiPost<{
        new_findings_created: number;
        stale_findings_resolved: number;
        open_findings_total: number;
      }>('/api/audit/scan');
      await loadData();
      setBanner({
        type: 'success',
        text: `Health check complete — ${res.open_findings_total} issue${
          res.open_findings_total === 1 ? '' : 's'
        } currently need attention (${res.new_findings_created} new, ${res.stale_findings_resolved} resolved).`,
      });
    } catch (e: any) {
      setBanner({ type: 'error', text: e?.message || 'Health check scan failed.' });
    } finally {
      setScanning(false);
    }
  };

  const handleTestAi = async () => {
    setTestingAi(true);
    setAiPingResult(null);
    try {
      const res = await apiPost<{
        ok: boolean;
        latency_ms?: number;
        error?: string;
        model?: string;
      }>('/api/ai/test-connection');
      setAiPingResult({
        ok: res.ok,
        latency: res.latency_ms,
        message: res.ok
          ? `Connected to ${res.model} (${res.latency_ms}ms using synthetic test payload only)`
          : res.error || 'Connection check failed',
      });
    } catch (e: any) {
      setAiPingResult({ ok: false, message: e?.message || 'Connection test failed.' });
    } finally {
      setTestingAi(false);
    }
  };

  const handleOpenPreview = async (finding: AuditFinding) => {
    setBusyAction(true);
    setBanner(null);
    try {
      const data = await apiPost<Omit<PreviewResult, 'mode'>>(
        `/api/audit/findings/${finding.id}/preview`,
      );
      setPreview({
        ...data,
        mode: 'single',
        title: humanGroupMeta(finding.finding_type).label,
      });
    } catch (e: any) {
      setBanner({ type: 'error', text: e?.message || 'Could not generate correction preview.' });
    } finally {
      setBusyAction(false);
    }
  };

  const selectedFindingIds = useMemo(
    () => Object.keys(selectedIds).filter((id) => selectedIds[id]),
    [selectedIds],
  );

  const handleBulkPreview = async () => {
    if (selectedFindingIds.length === 0) return;
    setBusyAction(true);
    setBanner(null);
    try {
      const data = await apiPost<Omit<PreviewResult, 'mode'>>(
        '/api/audit/findings/bulk-preview',
        { finding_ids: selectedFindingIds },
      );
      setPreview({
        ...data,
        mode: 'bulk',
        title: `Review ${data.finding_ids?.length || selectedFindingIds.length} Selected Corrections`,
      });
    } catch (e: any) {
      setBanner({ type: 'error', text: e?.message || 'Could not preview selected corrections.' });
    } finally {
      setBusyAction(false);
    }
  };

  const handleConfirmApplyPreview = async () => {
    if (!preview) return;
    setBusyAction(true);
    setBanner(null);
    try {
      if (preview.mode === 'single' && preview.finding_id) {
        await apiPost(`/api/audit/findings/${preview.finding_id}/approve`);
        setPreview(null);
        await loadData();
        setBanner({
          type: 'success',
          text: 'Correction applied safely. You can undo it anytime from Change History.',
        });
      } else if (preview.mode === 'bulk' && preview.finding_ids?.length) {
        const res = await apiPost<{
          applied_count: number;
          skipped: Array<{ finding_id: string; reason: string }>;
        }>('/api/audit/findings/bulk-approve', { finding_ids: preview.finding_ids });
        setPreview(null);
        await loadData();
        setBanner({
          type: 'success',
          text: `Applied ${res.applied_count} validated correction${
            res.applied_count === 1 ? '' : 's'
          }.${res.skipped.length ? ` ${res.skipped.length} item(s) required manual review and were skipped.` : ''}`,
        });
      }
    } catch (e: any) {
      setBanner({ type: 'error', text: e?.message || 'Could not apply correction.' });
    } finally {
      setBusyAction(false);
    }
  };

  const requestBulkApplyDirect = () => {
    if (selectedFindingIds.length === 0) return;
    setConfirmDialog({
      title: `Apply ${selectedFindingIds.length} Validated Correction${
        selectedFindingIds.length === 1 ? '' : 's'
      }?`,
      message:
        'Only safely validated corrections will be updated. Your original bank/wallet records remain preserved, and every change can be undone from Change History.',
      confirmLabel: 'Apply Corrections',
      tone: 'success',
      onConfirm: async () => {
        const res = await apiPost<{
          applied_count: number;
          skipped: Array<{ finding_id: string; reason: string }>;
        }>('/api/audit/findings/bulk-approve', { finding_ids: selectedFindingIds });
        await loadData();
        setBanner({
          type: 'success',
          text: `Applied ${res.applied_count} validated correction${
            res.applied_count === 1 ? '' : 's'
          }.${res.skipped.length ? ` ${res.skipped.length} skipped for manual check.` : ''}`,
        });
      },
    });
  };

  const requestDismiss = (finding: AuditFinding) => {
    setConfirmDialog({
      title: 'Ignore this issue?',
      message:
        'FinTrack will move this item to Ignored Issues and stop flagging it unless your statement data changes.',
      confirmLabel: 'Ignore Issue',
      tone: 'danger',
      onConfirm: async () => {
        await apiPost(`/api/audit/findings/${finding.id}/dismiss`);
        await loadData();
        setBanner({ type: 'success', text: 'Issue moved to Ignored Issues.' });
      },
    });
  };

  const requestRollback = (revision: AuditRevision) => {
    setConfirmDialog({
      title: 'Undo this correction?',
      message: `This will restore the affected transaction${
        (revision.before_snapshot?.transactions?.length || 0) > 1 ? 's' : ''
      } back to the exact state before "${revision.title}" was applied.`,
      confirmLabel: 'Undo Correction',
      tone: 'warning',
      onConfirm: async () => {
        await apiPost(`/api/audit/revisions/${revision.id}/rollback`);
        await loadData();
        setBanner({
          type: 'success',
          text: 'Correction undone. Previous transaction values have been restored.',
        });
      },
    });
  };

  const openEditModal = (finding: AuditFinding) => {
    if (!finding.transaction) return;
    setEditModalFinding(finding);
    setEditKind(finding.transaction.transaction_kind || 'EXPENSE');
    setEditCategory(finding.transaction.category || '');
    setEditMerchant(finding.transaction.merchant || '');
  };

  const handleSaveManualEdit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!editModalFinding?.transaction) return;
    setBusyAction(true);
    setBanner(null);
    try {
      await apiPatch(`/api/transactions/${editModalFinding.transaction.id}`, {
        transaction_kind: editKind,
        category: editCategory || null,
        merchant: editMerchant || null,
      });
      await apiPost('/api/audit/scan').catch(() => null);
      setEditModalFinding(null);
      await loadData();
      setBanner({
        type: 'success',
        text: 'Transaction updated manually and health check refreshed.',
      });
    } catch (err: any) {
      setBanner({ type: 'error', text: err?.message || 'Failed to save manual update.' });
    } finally {
      setBusyAction(false);
    }
  };

  const groupedFindings = useMemo(() => {
    const groups: Record<string, AuditFinding[]> = {};
    for (const f of findings) {
      if (!groups[f.finding_type]) groups[f.finding_type] = [];
      groups[f.finding_type].push(f);
    }
    return Object.entries(groups).sort(
      ([a], [b]) => humanGroupMeta(a).order - humanGroupMeta(b).order,
    );
  }, [findings]);

  const toggleGroupSelection = (items: AuditFinding[]) => {
    const fixable = items.filter((f) => f.can_auto_fix && f.status === 'OPEN');
    if (fixable.length === 0) return;
    const allSelected = fixable.every((f) => selectedIds[f.id]);
    setSelectedIds((prev) => {
      const next = { ...prev };
      for (const f of fixable) {
        if (allSelected) {
          delete next[f.id];
        } else {
          next[f.id] = true;
        }
      }
      return next;
    });
  };

  const resetFilters = () => {
    setAccountFilter('');
    setTypeFilter('');
    setSeverityFilter('');
    setDateFrom('');
    setDateTo('');
  };

  const hasFilters = Boolean(accountFilter || typeFilter || severityFilter || dateFrom || dateTo);

  // Build comparison rows for Preview modal
  const previewRows = useMemo(() => {
    if (!preview) return [];
    const beforeMap = new Map<string, TransactionSummary>();
    const afterMap = new Map<string, TransactionSummary>();
    for (const t of preview.before_transactions) beforeMap.set(t.id, t);
    for (const t of preview.after_transactions) afterMap.set(t.id, t);
    const deletedSet = new Set(preview.deleted_transaction_ids || []);

    const orderedIds = Array.from(
      new Set([
        ...preview.before_transactions.map((t) => t.id),
        ...preview.after_transactions.map((t) => t.id),
      ]),
    );

    return orderedIds.map((id) => ({
      id,
      before: beforeMap.get(id) || null,
      after: afterMap.get(id) || null,
      deleted: deletedSet.has(id),
    }));
  }, [preview]);

  return (
    <div className="page-container">
      {/* Header */}
      <div className="page-header" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem' }}>
        <div>
          <h1 className="page-title" style={{ display: 'flex', alignItems: 'center', gap: '0.6rem' }}>
            <ShieldCheck size={28} style={{ color: 'var(--success)' }} />
            Financial Health Check
          </h1>
          <p className="page-subtitle">
            Review missing amounts, duplicate alerts, and uncategorised entries. Every fix is previewed first and can be undone anytime.
          </p>
        </div>

        <button
          className="btn btn-primary"
          onClick={handleScan}
          disabled={scanning || busyAction}
        >
          <RefreshCw size={16} className={scanning ? 'spin' : ''} />
          {scanning ? 'Checking Statements...' : 'Run Health Check'}
        </button>
      </div>

      {/* Feedback Banner */}
      {banner && (
        <div
          className={`result-banner ${banner.type === 'success' ? 'success' : 'error'}`}
          style={{ marginBottom: '1rem', justifyContent: 'space-between' }}
        >
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem' }}>
            {banner.type === 'success' ? <CheckCircle2 size={18} /> : <AlertTriangle size={18} />}
            <span>{banner.text}</span>
          </div>
          <button
            className="icon-btn"
            onClick={() => setBanner(null)}
            aria-label="Dismiss message"
          >
            <X size={15} />
          </button>
        </div>
      )}

      {/* Summary KPI Cards */}
      <div className="kpi-grid" style={{ marginBottom: '1.25rem' }}>
        <div className="kpi-card">
          <div className="kpi-icon" style={{ background: 'rgba(245, 158, 11, 0.14)', color: '#fbbf24' }}>
            <AlertTriangle size={20} />
          </div>
          <div>
            <div className="kpi-label">Issues Requiring Attention</div>
            <div className="kpi-value">{counts.open}</div>
            <div className="kpi-sub">
              {counts.auto_fixable} safe auto-fix · {counts.manual_review} manual check
            </div>
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-icon" style={{ background: 'rgba(16, 185, 129, 0.14)', color: '#34d399' }}>
            <CheckCircle2 size={20} />
          </div>
          <div>
            <div className="kpi-label">Issues Fixed</div>
            <div className="kpi-value">{counts.applied}</div>
            <div className="kpi-sub">All applied fixes remain reversible</div>
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-icon" style={{ background: 'rgba(136, 150, 176, 0.14)', color: '#94a3b8' }}>
            <XCircle size={20} />
          </div>
          <div>
            <div className="kpi-label">Ignored Issues</div>
            <div className="kpi-value">{counts.dismissed}</div>
            <div className="kpi-sub">Marked as expected or already handled</div>
          </div>
        </div>
      </div>

      {/* Tabs & Filters */}
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          justifyContent: 'space-between',
          alignItems: 'center',
          gap: '0.85rem',
          marginBottom: '1rem',
        }}
      >
        <div className="audit-tabs" role="tablist">
          <button
            role="tab"
            aria-selected={activeTab === 'OPEN'}
            className={`audit-tab ${activeTab === 'OPEN' ? 'active' : ''}`}
            onClick={() => setActiveTab('OPEN')}
          >
            <AlertTriangle size={15} />
            Needs Attention ({counts.open})
          </button>
          <button
            role="tab"
            aria-selected={activeTab === 'APPLIED'}
            className={`audit-tab ${activeTab === 'APPLIED' ? 'active' : ''}`}
            onClick={() => setActiveTab('APPLIED')}
          >
            <CheckCircle2 size={15} />
            Fixed ({counts.applied})
          </button>
          <button
            role="tab"
            aria-selected={activeTab === 'DISMISSED'}
            className={`audit-tab ${activeTab === 'DISMISSED' ? 'active' : ''}`}
            onClick={() => setActiveTab('DISMISSED')}
          >
            <XCircle size={15} />
            Ignored ({counts.dismissed})
          </button>
          <button
            role="tab"
            aria-selected={activeTab === 'HISTORY'}
            className={`audit-tab ${activeTab === 'HISTORY' ? 'active' : ''}`}
            onClick={() => setActiveTab('HISTORY')}
          >
            <History size={15} />
            Change History ({revisions.length})
          </button>
        </div>
      </div>

      {activeTab !== 'HISTORY' && (
        <div className="filters-bar" style={{ marginBottom: '1.1rem' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', color: 'var(--text-secondary)', fontSize: '0.82rem' }}>
            <SlidersHorizontal size={14} />
            <span>Filter:</span>
          </div>

          <select
            className="filter-select"
            aria-label="Filter by account"
            value={accountFilter}
            onChange={(e) => setAccountFilter(e.target.value)}
          >
            <option value="">All Accounts</option>
            {accounts.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name} ({a.institution})
              </option>
            ))}
          </select>

          <select
            className="filter-select"
            aria-label="Filter by issue type"
            value={typeFilter}
            onChange={(e) => setTypeFilter(e.target.value)}
          >
            <option value="">All Issue Types</option>
            {Object.entries(ISSUE_GROUP_META).map(([key, meta]) => (
              <option key={key} value={key}>
                {meta.label}
              </option>
            ))}
          </select>

          <select
            className="filter-select"
            aria-label="Filter by priority"
            value={severityFilter}
            onChange={(e) => setSeverityFilter(e.target.value)}
          >
            <option value="">All Priorities</option>
            <option value="HIGH">Needs Urgent Check</option>
            <option value="MEDIUM">Recommended</option>
            <option value="LOW">Optional Check</option>
          </select>

          <input
            type="date"
            className="filter-select"
            aria-label="From date"
            value={dateFrom}
            onChange={(e) => setDateFrom(e.target.value)}
            title="Start date"
          />
          <input
            type="date"
            className="filter-select"
            aria-label="To date"
            value={dateTo}
            onChange={(e) => setDateTo(e.target.value)}
            title="End date"
          />

          {hasFilters && (
            <button className="btn btn-ghost" onClick={resetFilters}>
              Clear Filters
            </button>
          )}
        </div>
      )}

      {/* Bulk Selection Bar */}
      {activeTab === 'OPEN' && selectedFindingIds.length > 0 && (
        <div className="bulk-bar">
          <div style={{ fontSize: '0.9rem', fontWeight: 500 }}>
            <strong>{selectedFindingIds.length}</strong> compatible correction
            {selectedFindingIds.length === 1 ? '' : 's'} selected
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.55rem' }}>
            <button className="btn btn-ghost" onClick={() => setSelectedIds({})}>
              Clear Selection
            </button>
            <button
              className="btn btn-ghost"
              onClick={handleBulkPreview}
              disabled={busyAction}
            >
              <Eye size={15} />
              Review Selected Issues
            </button>
            <button
              className="btn-success"
              onClick={requestBulkApplyDirect}
              disabled={busyAction}
            >
              <CheckCircle2 size={15} />
              Apply Validated Corrections
            </button>
          </div>
        </div>
      )}

      {/* Main Content */}
      {loading ? (
        <div className="card" style={{ padding: '2.5rem', textAlign: 'center', color: 'var(--text-secondary)' }}>
          <RefreshCw size={24} className="spin" style={{ marginBottom: '0.75rem' }} />
          <div>Checking your financial records...</div>
        </div>
      ) : activeTab === 'HISTORY' ? (
        <div className="card" style={{ padding: '1.2rem' }}>
          {revisions.length === 0 ? (
            <div style={{ padding: '2rem', textAlign: 'center', color: 'var(--text-secondary)' }}>
              No corrections have been applied yet. Any correction you approve appears here with a one-click Undo option.
            </div>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
              {revisions.map((rev) => {
                const beforeTxns = rev.before_snapshot?.transactions || [];
                const afterTxns = rev.after_snapshot?.transactions || [];
                const afterMap = new Map(afterTxns.map((t) => [t.id, t]));
                return (
                  <div key={rev.id} className="audit-issue-card">
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'flex-start',
                        flexWrap: 'wrap',
                        gap: '0.75rem',
                      }}
                    >
                      <div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
                          <strong style={{ fontSize: '0.96rem' }}>{rev.title}</strong>
                          <span
                            className={`status-badge ${
                              rev.status === 'APPLIED' ? 'status-completed' : 'status-warning'
                            }`}
                          >
                            {rev.status === 'APPLIED' ? 'Applied' : 'Undone'}
                          </span>
                        </div>
                        <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', marginTop: '0.2rem' }}>
                          Applied {formatDateTime(rev.applied_at)}
                          {rev.rolled_back_at ? ` · Undone ${formatDateTime(rev.rolled_back_at)}` : ''}
                        </div>
                      </div>

                      {rev.status === 'APPLIED' && (
                        <button
                          className="btn-warning"
                          onClick={() => requestRollback(rev)}
                          disabled={busyAction}
                        >
                          <RotateCcw size={14} />
                          Undo Correction
                        </button>
                      )}
                    </div>

                    {beforeTxns.length > 0 && (
                      <div style={{ overflowX: 'auto' }}>
                        <table className="txn-table">
                          <thead>
                            <tr>
                              <th>Description</th>
                              <th>Before</th>
                              <th>After</th>
                              <th>Account & Source</th>
                            </tr>
                          </thead>
                          <tbody>
                            {beforeTxns.map((bt) => {
                              const at = afterMap.get(bt.id);
                              return (
                                <tr key={bt.id}>
                                  <td>{bt.description}</td>
                                  <td>
                                    {formatMoney(bt.amount, bt.currency)} · {humanKind(bt.transaction_kind)}
                                    {bt.category ? ` (${bt.category})` : ''}
                                  </td>
                                  <td>
                                    {at ? (
                                      <span className="diff-cell-changed" style={{ padding: '0.15rem 0.4rem' }}>
                                        {formatMoney(at.amount, at.currency)} · {humanKind(at.transaction_kind)}
                                        {at.category ? ` (${at.category})` : ''}
                                      </span>
                                    ) : (
                                      <span style={{ color: '#f87171' }}>Removed duplicate</span>
                                    )}
                                  </td>
                                  <td>
                                    {bt.account_name || 'Account'} · {bt.source_label}
                                  </td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    )}

                    <details style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                      <summary style={{ cursor: 'pointer' }}>Developer Details (Technical JSON)</summary>
                      <pre style={{ marginTop: '0.5rem', overflowX: 'auto', background: 'var(--bg-secondary)', padding: '0.65rem', borderRadius: '6px' }}>
                        {JSON.stringify(
                          {
                            revision_id: rev.id,
                            action_type: rev.action_type,
                            before_snapshot: rev.before_snapshot,
                            after_snapshot: rev.after_snapshot,
                          },
                          null,
                          2,
                        )}
                      </pre>
                    </details>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      ) : groupedFindings.length === 0 ? (
        <div className="card" style={{ padding: '2.75rem', textAlign: 'center' }}>
          <CheckCircle2 size={36} style={{ color: 'var(--success)', marginBottom: '0.75rem' }} />
          <h3 style={{ margin: '0 0 0.4rem', fontSize: '1.1rem' }}>
            {activeTab === 'OPEN'
              ? 'Everything looks healthy!'
              : activeTab === 'APPLIED'
                ? 'No fixed issues match your current filters'
                : 'No ignored issues'}
          </h3>
          <p style={{ margin: 0, color: 'var(--text-secondary)', fontSize: '0.9rem' }}>
            {activeTab === 'OPEN'
              ? hasFilters
                ? 'Try clearing your filters or run a fresh health check.'
                : 'Your accounts, balances, and imported transactions have no open issues.'
              : 'Items you fix or ignore will appear in their respective tabs.'}
          </p>
        </div>
      ) : (
        <div>
          {groupedFindings.map(([findingType, items]) => {
            const meta = humanGroupMeta(findingType);
            const isExpanded = Boolean(expandedGroups[findingType]);
            const fixableItems = items.filter((f) => f.can_auto_fix && f.status === 'OPEN');
            const manualItems = items.filter((f) => !f.can_auto_fix);
            const allGroupSelected =
              fixableItems.length > 0 && fixableItems.every((f) => selectedIds[f.id]);

            return (
              <div key={findingType} className="audit-group-card">
                <div
                  className="audit-group-header"
                  role="button"
                  tabIndex={0}
                  onClick={() =>
                    setExpandedGroups((prev) => ({ ...prev, [findingType]: !isExpanded }))
                  }
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      setExpandedGroups((prev) => ({ ...prev, [findingType]: !isExpanded }));
                    }
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', minWidth: 0 }}>
                    {activeTab === 'OPEN' && fixableItems.length > 0 && (
                      <button
                        type="button"
                        className="icon-btn"
                        aria-label={`Select all fixable issues in ${meta.label}`}
                        onClick={(e) => {
                          e.stopPropagation();
                          toggleGroupSelection(items);
                        }}
                      >
                        {allGroupSelected ? (
                          <CheckSquare size={18} style={{ color: 'var(--accent-primary)' }} />
                        ) : (
                          <Square size={18} />
                        )}
                      </button>
                    )}

                    {isExpanded ? <ChevronDown size={18} /> : <ChevronRight size={18} />}

                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontWeight: 600, fontSize: '0.98rem' }}>{meta.label}</div>
                      <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
                        {meta.summary}
                      </div>
                    </div>
                  </div>

                  <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap' }}>
                    {fixableItems.length > 0 && (
                      <span
                        className="source-badge"
                        style={{
                          background: 'rgba(16, 185, 129, 0.14)',
                          color: '#34d399',
                          border: '1px solid rgba(16, 185, 129, 0.3)',
                        }}
                      >
                        {fixableItems.length} Safely Fixable
                      </span>
                    )}
                    {manualItems.length > 0 && (
                      <span
                        className="source-badge"
                        style={{
                          background: 'rgba(245, 158, 11, 0.14)',
                          color: '#fbbf24',
                          border: '1px solid rgba(245, 158, 11, 0.3)',
                        }}
                      >
                        {manualItems.length} Manual Review
                      </span>
                    )}
                    <span className="source-badge">{items.length} total</span>
                  </div>
                </div>

                {isExpanded && (
                  <div className="audit-group-body">
                    {items.map((finding) => {
                      const sev = severityDisplay(finding.severity);
                      const info = describeFindingForUser(finding);
                      const txn = finding.transaction;

                      return (
                        <div key={finding.id} className="audit-issue-card">
                          {/* Top row: selection, title, badges */}
                          <div
                            style={{
                              display: 'flex',
                              justifyContent: 'space-between',
                              alignItems: 'flex-start',
                              gap: '0.75rem',
                              flexWrap: 'wrap',
                            }}
                          >
                            <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', flexWrap: 'wrap' }}>
                              {activeTab === 'OPEN' && finding.can_auto_fix && (
                                <button
                                  type="button"
                                  className="icon-btn"
                                  aria-label="Select issue for bulk review"
                                  onClick={() =>
                                    setSelectedIds((prev) => ({
                                      ...prev,
                                      [finding.id]: !prev[finding.id],
                                    }))
                                  }
                                >
                                  {selectedIds[finding.id] ? (
                                    <CheckSquare size={18} style={{ color: 'var(--accent-primary)' }} />
                                  ) : (
                                    <Square size={18} />
                                  )}
                                </button>
                              )}
                              <strong style={{ fontSize: '0.96rem', color: 'var(--text-primary)' }}>
                                {txn?.description || finding.title}
                              </strong>
                            </div>

                            <div style={{ display: 'flex', alignItems: 'center', gap: '0.45rem', flexWrap: 'wrap' }}>
                              <span
                                className="source-badge"
                                style={{
                                  background: finding.can_auto_fix
                                    ? 'rgba(16, 185, 129, 0.14)'
                                    : 'rgba(245, 158, 11, 0.14)',
                                  color: finding.can_auto_fix ? '#34d399' : '#fbbf24',
                                  border: `1px solid ${
                                    finding.can_auto_fix
                                      ? 'rgba(16, 185, 129, 0.35)'
                                      : 'rgba(245, 158, 11, 0.35)'
                                  }`,
                                }}
                              >
                                {finding.can_auto_fix ? 'Safe Auto-Fix Available' : 'Manual Investigation Needed'}
                              </span>
                              <span
                                className="source-badge"
                                style={{
                                  background: sev.bg,
                                  color: sev.color,
                                  border: `1px solid ${sev.border}`,
                                }}
                              >
                                {sev.label}
                              </span>
                            </div>
                          </div>

                          {/* Transaction Details Strip */}
                          {txn && (
                            <div className="audit-issue-meta">
                              <div>
                                <div style={{ color: 'var(--text-secondary)', fontSize: '0.74rem' }}>Date</div>
                                <div>{formatDate(txn.date)}</div>
                              </div>
                              <div>
                                <div style={{ color: 'var(--text-secondary)', fontSize: '0.74rem' }}>Bank Account</div>
                                <div>{txn.account_name || finding.account_name || 'Unknown Account'}</div>
                              </div>
                              <div>
                                <div style={{ color: 'var(--text-secondary)', fontSize: '0.74rem' }}>Import Source</div>
                                <div>{txn.source_label}</div>
                              </div>
                              <div>
                                <div style={{ color: 'var(--text-secondary)', fontSize: '0.74rem' }}>Current Amount</div>
                                <div style={{ fontWeight: 600 }}>{formatMoney(txn.amount, txn.currency)}</div>
                              </div>
                              {txn.balance_after !== null && txn.balance_after !== undefined && (
                                <div>
                                  <div style={{ color: 'var(--text-secondary)', fontSize: '0.74rem' }}>Running Balance</div>
                                  <div>{formatMoney(txn.balance_after, txn.currency)}</div>
                                </div>
                              )}
                              <div>
                                <div style={{ color: 'var(--text-secondary)', fontSize: '0.74rem' }}>Type & Category</div>
                                <div>
                                  {humanKind(txn.transaction_kind)}
                                  {txn.category ? ` · ${txn.category}` : ''}
                                </div>
                              </div>
                            </div>
                          )}

                          {/* Plain-language Explanation */}
                          <div className="audit-issue-explain">
                            <div>
                              <strong style={{ color: 'var(--text-primary)' }}>What went wrong: </strong>
                              {info.whatWrong}
                            </div>
                            <div>
                              <strong style={{ color: 'var(--text-primary)' }}>Why FinTrack flagged it: </strong>
                              {info.whyFlagged}
                            </div>
                            <div>
                              <strong style={{ color: 'var(--text-primary)' }}>Recommended action: </strong>
                              {info.recommendedAction}
                            </div>
                            <div>
                              <strong style={{ color: 'var(--text-primary)' }}>What happens if applied: </strong>
                              {info.effectWhenApplied} ({info.reversibility}).
                            </div>
                          </div>

                          {/* Ambiguous or Related Candidates Comparison */}
                          {(finding.candidate_transactions?.length > 0 || finding.related_transaction) && (
                            <div>
                              <div style={{ fontSize: '0.8rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '0.45rem' }}>
                                {finding.candidate_transactions?.length > 1
                                  ? 'Possible Matching Records (Compare Side-by-Side)'
                                  : 'Related Record Found'}
                              </div>
                              <div className="candidate-grid">
                                {(finding.candidate_transactions?.length > 0
                                  ? finding.candidate_transactions
                                  : finding.related_transaction
                                    ? [finding.related_transaction]
                                    : []
                                ).map((cand) => (
                                  <div key={cand.id} className="candidate-card">
                                    <div style={{ fontWeight: 600, marginBottom: '0.25rem' }}>{cand.description}</div>
                                    <div style={{ color: 'var(--text-secondary)' }}>
                                      {formatDate(cand.date)} · {cand.source_label}
                                    </div>
                                    <div style={{ marginTop: '0.25rem', fontWeight: 600 }}>
                                      {formatMoney(cand.amount, cand.currency)} · {humanKind(cand.transaction_kind)}
                                    </div>
                                  </div>
                                ))}
                              </div>
                            </div>
                          )}

                          {/* Action Buttons */}
                          <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.55rem', alignItems: 'center' }}>
                            {activeTab === 'OPEN' && finding.can_auto_fix && (
                              <button
                                className="btn-success"
                                onClick={() => handleOpenPreview(finding)}
                                disabled={busyAction}
                              >
                                <Eye size={15} />
                                Review & Fix
                              </button>
                            )}

                            {txn && (
                              <button
                                className="btn btn-ghost"
                                onClick={() => setOriginalModalTxn({ finding, txn })}
                              >
                                <Info size={15} />
                                View Original Transaction
                              </button>
                            )}

                            {activeTab === 'OPEN' && txn && (
                              <button
                                className="btn btn-ghost"
                                onClick={() => openEditModal(finding)}
                              >
                                <Edit3 size={15} />
                                Edit Manually
                              </button>
                            )}

                            {activeTab === 'OPEN' && (
                              <button
                                className="btn-danger-ghost"
                                onClick={() => requestDismiss(finding)}
                                disabled={busyAction}
                              >
                                <XCircle size={15} />
                                Ignore Issue
                              </button>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Collapsed AI & Connection Settings */}
      <div className="card" style={{ marginTop: '1.5rem', padding: '0.9rem 1.15rem' }}>
        <button
          type="button"
          className="section-toggle"
          style={{ width: '100%', justifyContent: 'space-between', margin: 0 }}
          onClick={() => setAiSettingsOpen((v) => !v)}
        >
          <span style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontWeight: 600 }}>
            <Cpu size={17} style={{ color: 'var(--accent-primary)' }} />
            AI & Connection Settings
          </span>
          <span style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
            {aiStatus?.gemini.connection_state === 'connected'
              ? 'Gemini connected'
              : aiStatus?.gemini.connection_state === 'unavailable'
                ? 'Gemini unavailable (built-in assistant active)'
                : aiStatus?.gemini.configured
                  ? 'Gemini configured (optional)'
                  : 'Deterministic mode active'}
            {aiSettingsOpen ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
          </span>
        </button>

        {aiSettingsOpen && (
          <div style={{ marginTop: '0.9rem', paddingTop: '0.9rem', borderTop: '1px solid var(--border)', display: 'flex', flexDirection: 'column', gap: '0.85rem' }}>
            <div style={{ fontSize: '0.86rem', color: 'var(--text-secondary)', lineHeight: 1.5 }}>
              Financial Health Check runs using deterministic rules so it stays 100% accurate and available even when AI is offline. Personal transactions are never sent to unpaid cloud models.
            </div>

            {aiStatus && (
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', fontSize: '0.82rem' }}>
                <span
                  className="source-badge"
                  style={
                    aiStatus.gemini.connection_state === 'connected'
                      ? { color: '#34d399', borderColor: 'rgba(16,185,129,0.35)' }
                      : aiStatus.gemini.connection_state === 'unavailable'
                        ? { color: '#fbbf24', borderColor: 'rgba(245,158,11,0.35)' }
                        : undefined
                  }
                >
                  Gemini:{' '}
                  {aiStatus.gemini.connection_state === 'connected'
                    ? `Connected (${aiStatus.gemini.model})`
                    : aiStatus.gemini.connection_state === 'unavailable'
                      ? `Unavailable (${aiStatus.gemini.unavailable_reason || aiStatus.gemini.model})`
                      : aiStatus.gemini.configured
                        ? `Configured (${aiStatus.gemini.model})`
                        : 'Not configured'}
                </span>
                <span className="source-badge">
                  Local Ollama: {aiStatus.ollama.configured ? aiStatus.ollama.model || 'Configured' : 'Not configured'}
                </span>
                {aiStatus.gemini.personal_data_blocked && (
                  <span className="source-badge" style={{ color: '#34d399', borderColor: 'rgba(16,185,129,0.35)' }}>
                    Personal financial data blocked from unpaid Gemini
                  </span>
                )}
                {aiStatus.guards.ai_db_writes_blocked && (
                  <span className="source-badge">AI direct DB writes blocked</span>
                )}
              </div>
            )}

            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '0.75rem' }}>
              <button
                className="btn btn-ghost"
                onClick={handleTestAi}
                disabled={testingAi}
              >
                <Sparkles size={15} />
                {testingAi ? 'Testing Connection...' : 'Test Gemini Connection (Synthetic)'}
              </button>
              {aiPingResult && (
                <span style={{ fontSize: '0.84rem', color: aiPingResult.ok ? '#34d399' : '#f87171' }}>
                  {aiPingResult.message}
                </span>
              )}
            </div>
          </div>
        )}
      </div>

      {/* Correction Preview Modal */}
      {preview &&
        createPortal(
          <div className="modal-backdrop" onClick={() => !busyAction && setPreview(null)}>
            <div className="modal audit-modal" onClick={(e) => e.stopPropagation()}>
              <div className="modal-header">
                <div>
                  <h2 style={{ margin: 0, fontSize: '1.15rem' }}>
                    {preview.title || 'Review Proposed Correction'}
                  </h2>
                  <div style={{ fontSize: '0.82rem', color: 'var(--text-secondary)', marginTop: '0.2rem' }}>
                    {preview.reversible
                      ? 'You can undo this correction anytime from Change History.'
                      : 'Manual review required before making changes.'}
                  </div>
                </div>
                <button className="icon-btn" onClick={() => setPreview(null)} aria-label="Close preview">
                  <X size={18} />
                </button>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: '1rem', marginTop: '0.75rem' }}>
                {/* Financial Impact Differences */}
                <div>
                  <div style={{ fontSize: '0.82rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '0.4rem' }}>
                    Financial Impact
                  </div>
                  <div className="impact-list">
                    {preview.human_impacts.map((line, i) => (
                      <div key={i} style={{ display: 'flex', alignItems: 'center', gap: '0.45rem' }}>
                        <CheckCircle2 size={15} style={{ color: '#34d399', flexShrink: 0 }} />
                        <span>{line}</span>
                      </div>
                    ))}
                  </div>
                </div>

                {preview.skipped && preview.skipped.length > 0 && (
                  <div className="result-banner error" style={{ margin: 0 }}>
                    <AlertTriangle size={16} />
                    <span>
                      {preview.skipped.length} selected item(s) could not be safely auto-applied and will remain open for manual review.
                    </span>
                  </div>
                )}

                {/* Before / After Comparison Table */}
                <div>
                  <div style={{ fontSize: '0.82rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '0.4rem' }}>
                    Before & After Comparison
                  </div>
                  <div style={{ overflowX: 'auto', border: '1px solid var(--border)', borderRadius: '8px' }}>
                    <table className="txn-table">
                      <thead>
                        <tr>
                          <th>Description</th>
                          <th>Amount</th>
                          <th>Type</th>
                          <th>Category</th>
                          <th>Account</th>
                          <th>Import Source</th>
                        </tr>
                      </thead>
                      <tbody>
                        {previewRows.map(({ id, before, after, deleted }) => {
                          const row = before || after;
                          if (!row) return null;
                          const amtChanged = !deleted && before && after && before.amount !== after.amount;
                          const kindChanged =
                            !deleted && before && after && before.transaction_kind !== after.transaction_kind;
                          const catChanged =
                            !deleted && before && after && (before.category || '') !== (after.category || '');

                          return (
                            <tr key={id} style={deleted ? { opacity: 0.72 } : undefined}>
                              <td>
                                <div>{row.description}</div>
                                {deleted && (
                                  <span
                                    className="source-badge"
                                    style={{
                                      marginTop: '0.25rem',
                                      background: 'rgba(239, 68, 68, 0.14)',
                                      color: '#f87171',
                                      borderColor: 'rgba(239, 68, 68, 0.35)',
                                    }}
                                  >
                                    Removed Duplicate
                                  </span>
                                )}
                              </td>
                              <td>
                                {deleted ? (
                                  <span style={{ textDecoration: 'line-through', color: '#f87171' }}>
                                    {formatMoney(row.amount, row.currency)}
                                  </span>
                                ) : amtChanged && before && after ? (
                                  <span className="diff-cell-changed" style={{ padding: '0.15rem 0.4rem' }}>
                                    {formatMoney(before.amount, before.currency)} →{' '}
                                    {formatMoney(after.amount, after.currency)}
                                  </span>
                                ) : (
                                  formatMoney(row.amount, row.currency)
                                )}
                              </td>
                              <td>
                                {kindChanged && before && after ? (
                                  <span className="diff-cell-changed" style={{ padding: '0.15rem 0.4rem' }}>
                                    {humanKind(before.transaction_kind)} → {humanKind(after.transaction_kind)}
                                  </span>
                                ) : (
                                  humanKind(row.transaction_kind)
                                )}
                              </td>
                              <td>
                                {catChanged && before && after ? (
                                  <span className="diff-cell-changed" style={{ padding: '0.15rem 0.4rem' }}>
                                    {before.category || 'None'} → {after.category || 'None'}
                                  </span>
                                ) : (
                                  row.category || 'Uncategorised'
                                )}
                              </td>
                              <td>{row.account_name || '—'}</td>
                              <td>{row.source_label}</td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>

                {/* Collapsed Developer Details */}
                <details style={{ fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                  <summary style={{ cursor: 'pointer' }}>Developer Details (Technical JSON)</summary>
                  <pre style={{ marginTop: '0.5rem', overflowX: 'auto', background: 'var(--bg-primary)', padding: '0.7rem', borderRadius: '6px', maxHeight: '220px' }}>
                    {JSON.stringify(preview, null, 2)}
                  </pre>
                </details>
              </div>

              <div className="modal-actions" style={{ marginTop: '1.15rem' }}>
                <button className="btn btn-ghost" onClick={() => setPreview(null)} disabled={busyAction}>
                  Cancel
                </button>
                {(preview.mode === 'bulk' || preview.can_auto_apply) && (
                  <button
                    className="btn-success"
                    onClick={handleConfirmApplyPreview}
                    disabled={busyAction}
                  >
                    <CheckCircle2 size={15} />
                    {busyAction
                      ? 'Applying...'
                      : preview.mode === 'bulk'
                        ? `Apply ${preview.finding_ids?.length || 0} Corrections`
                        : 'Confirm & Apply Correction'}
                  </button>
                )}
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* View Original Transaction Modal */}
      {originalModalTxn &&
        createPortal(
          <div className="modal-backdrop" onClick={() => setOriginalModalTxn(null)}>
            <div className="modal audit-modal" onClick={(e) => e.stopPropagation()}>
              <div className="modal-header">
                <h2 style={{ margin: 0, fontSize: '1.1rem' }}>Original Transaction Details</h2>
                <button className="icon-btn" onClick={() => setOriginalModalTxn(null)}>
                  <X size={18} />
                </button>
              </div>

              <div className="import-detail-grid" style={{ marginTop: '0.75rem' }}>
                <div>
                  <div className="import-detail-label">Description</div>
                  <div>{originalModalTxn.txn.description}</div>
                </div>
                <div>
                  <div className="import-detail-label">Date</div>
                  <div>{formatDate(originalModalTxn.txn.date)}</div>
                </div>
                <div>
                  <div className="import-detail-label">Bank Account</div>
                  <div>{originalModalTxn.txn.account_name || 'Unknown'}</div>
                </div>
                <div>
                  <div className="import-detail-label">Import Source</div>
                  <div>{originalModalTxn.txn.source_label}</div>
                </div>
                <div>
                  <div className="import-detail-label">Recorded Amount</div>
                  <div>{formatMoney(originalModalTxn.txn.amount, originalModalTxn.txn.currency)}</div>
                </div>
                <div>
                  <div className="import-detail-label">Debit / Credit</div>
                  <div>
                    Debit: {formatMoney(originalModalTxn.txn.debit_amount, originalModalTxn.txn.currency)} · Credit:{' '}
                    {formatMoney(originalModalTxn.txn.credit_amount, originalModalTxn.txn.currency)}
                  </div>
                </div>
                <div>
                  <div className="import-detail-label">Running Balance</div>
                  <div>{formatMoney(originalModalTxn.txn.balance_after, originalModalTxn.txn.currency)}</div>
                </div>
                <div>
                  <div className="import-detail-label">Current Classification</div>
                  <div>
                    {humanKind(originalModalTxn.txn.transaction_kind)}
                    {originalModalTxn.txn.category ? ` · ${originalModalTxn.txn.category}` : ''}
                  </div>
                </div>
              </div>

              <details style={{ marginTop: '1rem', fontSize: '0.78rem', color: 'var(--text-secondary)' }}>
                <summary style={{ cursor: 'pointer' }}>Developer Details (Technical JSON)</summary>
                <pre style={{ marginTop: '0.5rem', overflowX: 'auto', background: 'var(--bg-primary)', padding: '0.7rem', borderRadius: '6px' }}>
                  {JSON.stringify(originalModalTxn, null, 2)}
                </pre>
              </details>

              <div className="modal-actions" style={{ marginTop: '1rem' }}>
                <button className="btn btn-ghost" onClick={() => setOriginalModalTxn(null)}>
                  Close
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* Manual Edit Modal */}
      {editModalFinding &&
        editModalFinding.transaction &&
        createPortal(
          <div className="modal-backdrop" onClick={() => !busyAction && setEditModalFinding(null)}>
            <div className="modal" onClick={(e) => e.stopPropagation()}>
              <div className="modal-header">
                <h2 style={{ margin: 0, fontSize: '1.1rem' }}>Edit Transaction Manually</h2>
                <button className="icon-btn" onClick={() => setEditModalFinding(null)}>
                  <X size={18} />
                </button>
              </div>

              <p style={{ fontSize: '0.86rem', color: 'var(--text-secondary)', marginTop: '0.35rem' }}>
                {editModalFinding.transaction.description} ({formatMoney(
                  editModalFinding.transaction.amount,
                  editModalFinding.transaction.currency,
                )})
              </p>

              <form onSubmit={handleSaveManualEdit} style={{ display: 'flex', flexDirection: 'column', gap: '0.9rem', marginTop: '0.75rem' }}>
                <div className="form-group">
                  <label className="form-label">Transaction Type</label>
                  <select
                    className="form-input"
                    value={editKind}
                    onChange={(e) => setEditKind(e.target.value)}
                  >
                    {Object.entries(KIND_LABELS).map(([k, label]) => (
                      <option key={k} value={k}>
                        {label}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="form-group">
                  <label className="form-label">Category</label>
                  <select
                    className="form-input"
                    value={editCategory}
                    onChange={(e) => setEditCategory(e.target.value)}
                  >
                    <option value="">Uncategorised</option>
                    {categories.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="form-group">
                  <label className="form-label">Merchant / Payee (Optional)</label>
                  <input
                    type="text"
                    className="form-input"
                    value={editMerchant}
                    onChange={(e) => setEditMerchant(e.target.value)}
                    placeholder="e.g., Bhatbhateni, WorldLink, Nabil Transfer"
                  />
                </div>

                <div className="modal-actions">
                  <button
                    type="button"
                    className="btn btn-ghost"
                    onClick={() => setEditModalFinding(null)}
                    disabled={busyAction}
                  >
                    Cancel
                  </button>
                  <button type="submit" className="btn-success" disabled={busyAction}>
                    <CheckCircle2 size={15} />
                    {busyAction ? 'Saving...' : 'Save Changes'}
                  </button>
                </div>
              </form>
            </div>
          </div>,
          document.body,
        )}

      {/* Confirmation Modal */}
      {confirmDialog &&
        createPortal(
          <div className="modal-backdrop" onClick={() => !busyAction && setConfirmDialog(null)}>
            <div className="modal" onClick={(e) => e.stopPropagation()}>
              <div className="modal-header">
                <h2 style={{ margin: 0, fontSize: '1.1rem' }}>{confirmDialog.title}</h2>
                <button className="icon-btn" onClick={() => setConfirmDialog(null)} disabled={busyAction}>
                  <X size={18} />
                </button>
              </div>
              <p style={{ color: 'var(--text-secondary)', fontSize: '0.9rem', lineHeight: 1.5, marginTop: '0.5rem' }}>
                {confirmDialog.message}
              </p>
              <div className="modal-actions" style={{ marginTop: '1.1rem' }}>
                <button
                  className="btn btn-ghost"
                  onClick={() => setConfirmDialog(null)}
                  disabled={busyAction}
                >
                  Cancel
                </button>
                <button
                  className={
                    confirmDialog.tone === 'success'
                      ? 'btn-success'
                      : confirmDialog.tone === 'warning'
                        ? 'btn-warning'
                        : 'btn-danger-ghost'
                  }
                  disabled={busyAction}
                  onClick={async () => {
                    setBusyAction(true);
                    try {
                      await confirmDialog.onConfirm();
                      setConfirmDialog(null);
                    } catch (e: any) {
                      setBanner({ type: 'error', text: e?.message || 'Action failed.' });
                      setConfirmDialog(null);
                    } finally {
                      setBusyAction(false);
                    }
                  }}
                >
                  {busyAction ? 'Processing...' : confirmDialog.confirmLabel}
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )}

      {/* Viewport-fixed toast so errors/feedback are always visible while scrolled */}
      {banner &&
        createPortal(
          <div
            className={`result-banner ${banner.type === 'success' ? 'success' : 'error'} audit-toast`}
            style={{ justifyContent: 'space-between' }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: '0.55rem' }}>
              {banner.type === 'success' ? <CheckCircle2 size={18} /> : <AlertTriangle size={18} />}
              <span>{banner.text}</span>
            </div>
            <button
              className="icon-btn"
              onClick={() => setBanner(null)}
              aria-label="Dismiss toast"
            >
              <X size={15} />
            </button>
          </div>,
          document.body,
        )}
    </div>
  );
}
