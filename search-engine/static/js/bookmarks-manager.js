// Bookmarks Manager Module
const BookmarksManager = {
    modal: null,
    listEl: null,
    searchInput: null,
    closeBtn: null,
    starBtn: null,
    allBookmarks: [],

    init() {
        this.modal = document.getElementById('bookmarks-modal');
        this.listEl = document.getElementById('bookmarks-list');
        this.searchInput = document.getElementById('bookmarks-search');
        this.closeBtn = document.getElementById('close-bookmarks');
        this.starBtn = document.getElementById('bookmark-button');

        this.setupEventListeners();
        this.loadBookmarks(false);
    },

    setupEventListeners() {
        this.closeBtn?.addEventListener('click', () => this.close());

        this.modal?.addEventListener('click', (e) => {
            if (e.target === this.modal) this.close();
        });

        this.searchInput?.addEventListener('input', (e) => {
            this.filterBookmarks(e.target.value);
        });

        this.starBtn?.addEventListener('click', () => this.toggleCurrentBookmark());
    },

    async open() {
        if (this.modal) this.modal.style.display = 'block';
        await this.loadBookmarks(true);
    },

    close() {
        if (this.modal) this.modal.style.display = 'none';
        if (this.searchInput) this.searchInput.value = '';
    },

    async loadBookmarks(render = true) {
        try {
            const res = await fetch('/api/bookmarks', { credentials: 'include' });
            if (!res.ok) return;
            this.allBookmarks = await res.json();
            if (render) this.renderBookmarks(this.allBookmarks);
            this.updateStarState();
        } catch (err) {
            console.error('Failed to load bookmarks:', err);
        }
    },

    isBookmarked(url) {
        if (!url) return false;
        return this.allBookmarks.some((b) => b.url === url);
    },

    updateStarState() {
        if (!this.starBtn) return;
        const tab = typeof getActiveTab === 'function' ? getActiveTab() : null;
        const url = tab && tab.view === 'browser' ? tab.currentUrl : '';
        const active = this.isBookmarked(url);
        this.starBtn.classList.toggle('bookmarked', active);
        this.starBtn.title = active ? 'Remove Bookmark (Ctrl+D)' : 'Bookmark this page (Ctrl+D)';
    },

    async toggleCurrentBookmark() {
        const tab = typeof getActiveTab === 'function' ? getActiveTab() : null;
        if (!tab || !tab.currentUrl || tab.view !== 'browser') {
            if (typeof showToast === 'function') {
                showToast('Open a web page to bookmark it', 'info');
            }
            return;
        }

        const existing = this.allBookmarks.find((b) => b.url === tab.currentUrl);
        if (existing) {
            await this.deleteBookmark(existing.id);
        } else {
            await this.addBookmark(tab.title || tab.currentUrl, tab.currentUrl);
        }
    },

    async addBookmark(title, url) {
        try {
            let favicon = '';
            try {
                favicon = `https://${new URL(url).hostname}/favicon.ico`;
            } catch (_) {}

            const res = await fetch('/api/bookmarks', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                credentials: 'include',
                body: JSON.stringify({ title, url, favicon }),
            });
            if (res.ok) {
                await this.loadBookmarks(this.modal?.style.display === 'block');
                if (typeof showToast === 'function') showToast('Bookmark saved', 'success');
            }
        } catch (err) {
            console.error('Error saving bookmark:', err);
            if (typeof showToast === 'function') showToast('Failed to save bookmark', 'error');
        }
    },

    async deleteBookmark(id) {
        try {
            const res = await fetch(`/api/bookmarks/${id}`, {
                method: 'DELETE',
                credentials: 'include',
            });
            if (res.ok) {
                this.allBookmarks = this.allBookmarks.filter((b) => b.id !== id);
                if (this.modal?.style.display === 'block') {
                    this.renderBookmarks(this.allBookmarks);
                }
                this.updateStarState();
                if (typeof showToast === 'function') showToast('Bookmark removed', 'info');
            }
        } catch (err) {
            console.error('Error deleting bookmark:', err);
        }
    },

    filterBookmarks(query) {
        const q = query.trim().toLowerCase();
        if (!q) {
            this.renderBookmarks(this.allBookmarks);
            return;
        }
        const filtered = this.allBookmarks.filter(
            (b) => b.title.toLowerCase().includes(q) || b.url.toLowerCase().includes(q)
        );
        this.renderBookmarks(filtered);
    },

    renderBookmarks(bookmarks) {
        if (!this.listEl) return;
        if (!bookmarks || bookmarks.length === 0) {
            this.listEl.innerHTML = `
                <div class="empty-state">
                    <p>No bookmarks yet. Click the ★ icon in the address bar to save a page.</p>
                </div>
            `;
            return;
        }

        this.listEl.innerHTML = bookmarks
            .map(
                (b) => `
            <div class="history-item bookmark-item" data-url="${this.escapeHtml(b.url)}">
                <div class="history-icon">⭐</div>
                <div class="history-content">
                    <div class="history-url" title="${this.escapeHtml(b.title)}">${this.escapeHtml(b.title)}</div>
                    <div class="history-time">${this.escapeHtml(b.url)}</div>
                </div>
                <button class="history-delete bookmark-delete" data-id="${b.id}" title="Remove Bookmark">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <polyline points="3 6 5 6 21 6"></polyline>
                        <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                    </svg>
                </button>
            </div>
        `
            )
            .join('');

        this.listEl.querySelectorAll('.bookmark-item').forEach((item) => {
            item.addEventListener('click', (e) => {
                if (e.target.closest('.bookmark-delete')) return;
                const url = item.dataset.url;
                this.close();
                if (typeof handleSearch === 'function') handleSearch(url);
            });
        });

        this.listEl.querySelectorAll('.bookmark-delete').forEach((btn) => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                this.deleteBookmark(parseInt(btn.dataset.id, 10));
            });
        });
    },

    escapeHtml(text) {
        const div = document.createElement('div');
        div.textContent = text || '';
        return div.innerHTML;
    },
};

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => BookmarksManager.init());
} else {
    BookmarksManager.init();
}

window.bookmarksManager = BookmarksManager;
