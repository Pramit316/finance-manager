import { Bot, Plus, Trash2, ShieldCheck, MessageSquare } from 'lucide-react';
import { useAssistant } from '../context/AssistantContext';
import { AssistantChatContent } from '../components/AssistantChatContent';

export function Assistant() {
  const {
    conversations,
    activeConvId,
    startNewChat,
    loadConversation,
    deleteConversation,
  } = useAssistant();

  return (
    <div className="page-container">
      <div
        className="page-header"
        style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', flexWrap: 'wrap', gap: '1rem' }}
      >
        <div>
          <h1 className="page-title" style={{ display: 'flex', alignItems: 'center', gap: '0.6rem' }}>
            <Bot size={28} style={{ color: 'var(--accent-primary)' }} />
            AI Financial Analyst
          </h1>
          <p className="page-subtitle">
            Read-only personal financial analysis grounded in your verified income, spending, budgets, Monthly Plans, and Financial Health checks.
          </p>
        </div>

        <span className="source-badge" style={{ color: '#34d399', borderColor: 'rgba(16, 185, 129, 0.35)' }}>
          <ShieldCheck size={14} style={{ marginRight: '0.3rem' }} />
          Personal financial data stays private
        </span>
      </div>

      <div className="assistant-shell">
        <aside className="assistant-sidebar">
          <button
            className="btn btn-primary"
            style={{ width: '100%', justifyContent: 'center' }}
            onClick={startNewChat}
          >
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
                  onClick={() => loadConversation(c.id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      loadConversation(c.id);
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
                    onClick={(e) => {
                      e.stopPropagation();
                      deleteConversation(c.id);
                    }}
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              ))
            )}
          </div>
        </aside>

        <section className="assistant-chat-panel">
          <AssistantChatContent />
        </section>
      </div>
    </div>
  );
}
