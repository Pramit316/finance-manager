import React, { useState } from 'react';
import { createPortal } from 'react-dom';
import { useLocation } from 'react-router-dom';
import {
  Bot,
  Minus,
  Maximize2,
  Minimize2,
  X,
  Plus,
  History,
  Trash2,
  MessageSquare,
} from 'lucide-react';
import { useAssistant } from '../context/AssistantContext';
import { AssistantChatContent } from './AssistantChatContent';

export const FloatingAssistant: React.FC = () => {
  const location = useLocation();
  const {
    isOpen,
    isMinimized,
    isFullscreen,
    openWidget,
    closeWidget,
    toggleMinimize,
    toggleFullscreen,
    conversations,
    activeConvId,
    contextInsights,
    startNewChat,
    loadConversation,
    deleteConversation,
  } = useAssistant();

  const [historyOpen, setHistoryOpen] = useState(false);

  // Hide floating widget on the dedicated full-page /assistant route
  if (location.pathname.startsWith('/assistant')) {
    return null;
  }

  const insightCount = contextInsights?.insights?.length || 0;

  if (!isOpen) {
    return createPortal(
      <button
        type="button"
        className="floating-assistant-fab"
        onClick={openWidget}
        aria-label="Open FinTrack AI Financial Analyst"
      >
        <Bot size={20} />
        <span>AI Analyst</span>
        {insightCount > 0 && <span className="floating-fab-badge">{insightCount}</span>}
      </button>,
      document.body,
    );
  }

  if (isMinimized) {
    return createPortal(
      <div className="floating-assistant-pill">
        <button
          type="button"
          className="floating-pill-main"
          onClick={toggleMinimize}
        >
          <Bot size={16} style={{ color: 'var(--accent-primary)' }} />
          <span>FinTrack Analyst</span>
        </button>
        <button
          type="button"
          className="icon-btn"
          onClick={closeWidget}
          aria-label="Close AI Assistant"
        >
          <X size={15} />
        </button>
      </div>,
      document.body,
    );
  }

  return createPortal(
    <div
      className={isFullscreen ? 'floating-assistant-backdrop' : undefined}
      onClick={isFullscreen ? toggleFullscreen : undefined}
    >
      <div
        className={`floating-assistant-panel ${isFullscreen ? 'fullscreen' : ''}`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="floating-assistant-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
            <Bot size={18} style={{ color: 'var(--accent-primary)' }} />
            <div>
              <div style={{ fontWeight: 600, fontSize: '0.92rem' }}>FinTrack AI Analyst</div>
              <div style={{ fontSize: '0.72rem', color: 'var(--text-secondary)' }}>
                Read-only context: {contextInsights?.page || 'dashboard'}
              </div>
            </div>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: '0.25rem' }}>
            <button
              type="button"
              className="icon-btn"
              title="New conversation"
              onClick={() => {
                startNewChat();
                setHistoryOpen(false);
              }}
            >
              <Plus size={15} />
            </button>
            <button
              type="button"
              className="icon-btn"
              title="Conversation history"
              onClick={() => setHistoryOpen((v) => !v)}
            >
              <History size={15} />
            </button>
            <button
              type="button"
              className="icon-btn"
              title="Minimize"
              onClick={toggleMinimize}
            >
              <Minus size={15} />
            </button>
            <button
              type="button"
              className="icon-btn"
              title={isFullscreen ? 'Restore window' : 'Full screen'}
              onClick={toggleFullscreen}
            >
              {isFullscreen ? <Minimize2 size={15} /> : <Maximize2 size={15} />}
            </button>
            <button
              type="button"
              className="icon-btn"
              title="Close"
              onClick={closeWidget}
            >
              <X size={15} />
            </button>
          </div>
        </div>

        {historyOpen && (
          <div className="floating-history-drawer">
            <div style={{ fontSize: '0.76rem', fontWeight: 600, color: 'var(--text-secondary)', marginBottom: '0.35rem' }}>
              Recent Conversations
            </div>
            {conversations.length === 0 ? (
              <div style={{ fontSize: '0.8rem', color: 'var(--text-secondary)' }}>No saved conversations yet.</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', maxHeight: '180px', overflowY: 'auto' }}>
                {conversations.map((c) => (
                  <div
                    key={c.id}
                    role="button"
                    tabIndex={0}
                    className={`assistant-conv-item ${activeConvId === c.id ? 'active' : ''}`}
                    onClick={() => {
                      loadConversation(c.id);
                      setHistoryOpen(false);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        loadConversation(c.id);
                        setHistoryOpen(false);
                      }
                    }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', minWidth: 0, flex: 1 }}>
                      <MessageSquare size={13} style={{ flexShrink: 0 }} />
                      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {c.title}
                      </span>
                    </div>
                    <button
                      type="button"
                      className="icon-btn"
                      onClick={(e) => {
                        e.stopPropagation();
                        deleteConversation(c.id);
                      }}
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        <AssistantChatContent compact={!isFullscreen} />
      </div>
    </div>,
    document.body,
  );
};
