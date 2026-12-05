import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useLocation } from 'react-router-dom';
import { apiFetch, apiGet, apiPost } from '../lib/api';

export interface ConversationSummary {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
}

export interface ChatMessage {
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

export interface PageContextPayload {
  page: 'dashboard' | 'budget' | 'transactions' | 'audit' | 'accounts' | 'imports' | 'assistant';
  date_from?: string;
  date_to?: string;
  year?: number;
  month?: number;
  all_time?: boolean;
  account_id?: string;
  source?: string;
  transaction_kind?: string;
  category?: string;
  search?: string;
  min_amount?: string;
  max_amount?: string;
}

export interface ProactiveInsight {
  id: string;
  severity: 'warning' | 'info' | 'positive';
  title: string;
  detail: string;
  suggested_question: string;
}

export interface ContextInsightsData {
  page: string;
  period_label: string;
  account_name: string | null;
  is_reliable: boolean;
  reliability_warnings: string[];
  insights: ProactiveInsight[];
  suggested_questions: string[];
}

export interface AiStatus {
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
}

interface AssistantContextValue {
  isOpen: boolean;
  isMinimized: boolean;
  isFullscreen: boolean;
  openWidget: () => void;
  closeWidget: () => void;
  toggleMinimize: () => void;
  toggleFullscreen: () => void;
  conversations: ConversationSummary[];
  activeConvId: string | null;
  messages: ChatMessage[];
  aiStatus: AiStatus | null;
  pageContext: PageContextPayload;
  setPageContext: (ctx: Partial<PageContextPayload>) => void;
  contextInsights: ContextInsightsData | null;
  contextLoading: boolean;
  contextError: string | null;
  sending: boolean;
  loadingStage: string;
  streamingText: string;
  errorMsg: string | null;
  setErrorMsg: (msg: string | null) => void;
  sendPrompt: (text: string) => Promise<void>;
  startNewChat: () => void;
  loadConversation: (convId: string) => Promise<void>;
  deleteConversation: (convId: string) => Promise<void>;
  refreshInsights: () => Promise<void>;
}

const AssistantContext = createContext<AssistantContextValue | null>(null);

function routeToPage(pathname: string): PageContextPayload['page'] {
  if (pathname.startsWith('/budget')) return 'budget';
  if (pathname.startsWith('/transactions')) return 'transactions';
  if (pathname.startsWith('/audit')) return 'audit';
  if (pathname.startsWith('/imports')) return 'imports';
  if (pathname.startsWith('/assistant')) return 'assistant';
  return 'dashboard';
}

function contextualLoadingLabel(text: string): string {
  const low = text.toLowerCase();
  if (low.includes('plan') || low.includes('budget')) return 'Comparing your Financial Plan vs actual spending...';
  if (low.includes('compare') || low.includes('increased') || low.includes('last month')) {
    return 'Comparing spending across periods...';
  }
  if (low.includes('recurring') || low.includes('fixed')) return 'Analysing multi-month recurring expenses...';
  if (low.includes('health') || low.includes('checklist') || low.includes('audit') || low.includes('issue')) {
    return 'Reviewing Financial Health findings...';
  }
  if (low.includes('saving')) return 'Calculating savings rate and cash flow...';
  return 'Analysing your verified financial data...';
}

export const AssistantProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const location = useLocation();
  const routePage = routeToPage(location.pathname);

  const [isOpen, setIsOpen] = useState(false);
  const [isMinimized, setIsMinimized] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);

  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [activeConvId, setActiveConvId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [aiStatus, setAiStatus] = useState<AiStatus | null>(null);
  const [contextInsights, setContextInsights] = useState<ContextInsightsData | null>(null);
  const [contextLoading, setContextLoading] = useState(true);
  const [contextError, setContextError] = useState<string | null>(null);
  const [pageOverrides, setPageOverrides] = useState<Partial<PageContextPayload>>({});
  const insightsRequestId = useRef(0);

  const [sending, setSending] = useState(false);
  const [loadingStage, setLoadingStage] = useState('Analysing your verified financial data...');
  const [streamingText, setStreamingText] = useState('');
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const pageContext: PageContextPayload = {
    page: routePage,
    ...(pageOverrides.page === routePage ? pageOverrides : {}),
  };

  // Clear route-specific filter overrides when switching pages
  useEffect(() => {
    setPageOverrides((prev) => (prev.page === routePage ? prev : { page: routePage }));
  }, [routePage]);

  const setPageContext = useCallback((ctx: Partial<PageContextPayload>) => {
    setPageOverrides((prev) => {
      const next = { ...prev, ...ctx };
      if (JSON.stringify(prev) === JSON.stringify(next)) return prev;
      return next;
    });
  }, []);

  const loadConversations = useCallback(async () => {
    try {
      const [convRes, statusRes] = await Promise.all([
        apiGet<{ conversations: ConversationSummary[] }>('/api/ai/assistant/conversations'),
        apiGet<AiStatus>('/api/ai/status').catch(() => null),
      ]);
      setConversations(convRes.conversations || []);
      if (statusRes) setAiStatus(statusRes);
    } catch (e: any) {
      setErrorMsg(e?.message || 'Conversation history could not be loaded.');
    }
  }, []);

  const refreshInsights = useCallback(async () => {
    const requestId = ++insightsRequestId.current;
    setContextLoading(true);
    setContextError(null);
    try {
      const data = await apiPost<ContextInsightsData>('/api/ai/assistant/context-insights', {
        page_context: pageContext,
      });
      if (requestId === insightsRequestId.current) setContextInsights(data);
    } catch (e: any) {
      if (requestId === insightsRequestId.current) {
        setContextInsights(null);
        setContextError(e?.message || 'Current page insights could not be loaded.');
      }
    } finally {
      if (requestId === insightsRequestId.current) setContextLoading(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(pageContext)]);

  useEffect(() => {
    loadConversations();
  }, [loadConversations]);

  useEffect(() => {
    refreshInsights();
  }, [refreshInsights]);

  const loadConversation = useCallback(async (convId: string) => {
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

  const startNewChat = useCallback(() => {
    setActiveConvId(null);
    setMessages([]);
    setErrorMsg(null);
  }, []);

  const deleteConversation = useCallback(
    async (convId: string) => {
      try {
        const res = await apiFetch(`/api/ai/assistant/conversations/${convId}`, {
          method: 'DELETE',
        });
        if (!res.ok) throw new Error('Failed to delete conversation.');
        if (activeConvId === convId) {
          startNewChat();
        }
        await loadConversations();
      } catch (e: any) {
        setErrorMsg(e?.message || 'Conversation could not be deleted.');
      }
    },
    [activeConvId, loadConversations, startNewChat],
  );

  const sendPrompt = useCallback(
    async (promptTextRaw: string) => {
      const promptText = promptTextRaw.trim();
      if (!promptText || sending) return;

      setSending(true);
      setLoadingStage(contextualLoadingLabel(promptText));
      setStreamingText('');
      setErrorMsg(null);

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

        const streamRes = await apiFetch('/api/ai/assistant/chat/stream', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            message: promptText,
            conversation_id: activeConvId,
            page_context: pageContext,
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
              if (evt.type === 'status' && evt.text) setLoadingStage(evt.text);
              else if (evt.type === 'delta' && evt.text) setStreamingText((prev) => prev + evt.text);
              else if (evt.type === 'done' && evt.payload) finalPayload = evt.payload;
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
            page_context: pageContext,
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
        setErrorMsg(e?.message || 'Unable to process your question right now.');
      } finally {
        setSending(false);
        setStreamingText('');
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [activeConvId, sending, JSON.stringify(pageContext), loadConversations],
  );

  return (
    <AssistantContext.Provider
      value={{
        isOpen,
        isMinimized,
        isFullscreen,
        openWidget: () => {
          setIsOpen(true);
          setIsMinimized(false);
        },
        closeWidget: () => {
          setIsOpen(false);
          setIsFullscreen(false);
        },
        toggleMinimize: () => setIsMinimized((v) => !v),
        toggleFullscreen: () => {
          setIsOpen(true);
          setIsMinimized(false);
          setIsFullscreen((v) => !v);
        },
        conversations,
        activeConvId,
        messages,
        aiStatus,
        pageContext,
        setPageContext,
        contextInsights,
        contextLoading,
        contextError,
        sending,
        loadingStage,
        streamingText,
        errorMsg,
        setErrorMsg,
        sendPrompt,
        startNewChat,
        loadConversation,
        deleteConversation,
        refreshInsights,
      }}
    >
      {children}
    </AssistantContext.Provider>
  );
};

export function useAssistant() {
  const ctx = useContext(AssistantContext);
  if (!ctx) {
    throw new Error('useAssistant must be used inside AssistantProvider');
  }
  return ctx;
}

export function usePageAssistantContext(payload: PageContextPayload) {
  const ctx = useContext(AssistantContext);
  const serialized = JSON.stringify(payload);
  useEffect(() => {
    if (ctx) {
      ctx.setPageContext(payload);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serialized]);
}
