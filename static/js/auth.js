/**
 * 统一认证模块
 * 支持就地 TOTP 验证（不跳转）、session 检查、用户信息获取
 *
 * 核心功能：
 * 1. checkAuthBeforeRender() - 阻塞式认证检查，在页面渲染前执行
 * 2. fetch 包装 - 自动添加 Authorization 头，处理 401 认证失败
 */
const Auth = {
  // JWT 存储键名
  JWT_KEY: 'feclaw_jwt',
  USER_KEY: 'feclaw_user',
  EXPIRES_KEY: 'feclaw_jwt_expires_at',

  // 根域名（SSO 同步用）
  ROOT_DOMAIN: 'feclaw.lizidaren.cn',

  // API 端点
  API_BASE: '/api/v0.2/workspace',
  VERIFY_TOTP_ENDPOINT: '/api/v0.2/workspace/totp/verify',

  // 登录页面路径
  LOGIN_PATH: '/login',

  /**
   * 在页面加载前检查认证（阻塞式）
   * 必须在 <head> 中调用，阻止页面渲染
   * @returns {Promise<boolean>} 是否已认证
   */
  async checkAuthBeforeRender() {
    // 0. 检查 URL 参数中的 token（SSO 同步回调或 OAuth 回调）
    //    先保存 token，防止后续检查因无 token 而跳转
    const urlParams = new URLSearchParams(window.location.search);
    const urlToken = urlParams.get('token');
    if (urlToken) {
      this.setToken(urlToken);
      // 清理 URL 中的 token，避免泄露
      urlParams.delete('token');
      const newUrl = window.location.pathname + (urlParams.toString() ? '?' + urlParams.toString() : '');
      window.history.replaceState({}, '', newUrl);
    }

    const token = this.getToken();
    const expiresAt = localStorage.getItem(this.EXPIRES_KEY);

    // 1. 没有 JWT → 根据域名决定行为
    if (!token) {
      if (this._isSubdomain()) {
        // 子域名：重定向到根域名 SSO 同步端点
        const currentPath = window.location.pathname + window.location.search;
        const currentHost = window.location.hostname;
        const syncUrl = `https://feclaw.lizidaren.cn/api/auth/sync?redirect=${encodeURIComponent(currentPath)}&host=${encodeURIComponent(currentHost)}`;
        window.location.href = syncUrl;
        return false;
      }
      // 根域名：跳转登录页（但不在登录页本身跳转，防止无限循环）
      if (!window.location.pathname.includes('/login')) {
        this.redirectToLogin();
      }
      return false;
    }

    // 2. JWT 已过期 → 清除并跳转登录
    if (expiresAt && Date.now() > parseInt(expiresAt)) {
      this.clearAuth();
      if (!window.location.pathname.includes('/login')) {
        this.redirectToLogin();
      }
      return false;
    }

    // 3. 有 token 且未过期，返回成功
    return true;
  },

  /**
   * 包装 fetch，自动添加 Authorization 头并处理 401
   * 使用方式：直接调用 window.fetch()
   */
  async fetch(url, options = {}) {
    const token = this.getToken();
    if (token) {
      options.headers = options.headers || {};
      if (!(options.headers instanceof Headers)) {
        options.headers = new Headers(options.headers);
      }
      options.headers.set('Authorization', `Bearer ${token}`);
    }

    const response = await window._originalFetch(url, options);

    // 认证失败 → 清除认证并跳转登录
    if (response.status === 401) {
      this.clearAuth();
      this.redirectToLogin();
      throw new Error('Authentication failed');
    }

    return response;
  },

  /**
   * 清除所有认证信息
   */
  clearAuth() {
    localStorage.removeItem(this.JWT_KEY);
    localStorage.removeItem(this.EXPIRES_KEY);
    localStorage.removeItem(this.USER_KEY);
    localStorage.removeItem('feclaw_agent_hash');
  },

  /**
   * 设置认证信息（登录成功后调用）
   * @param {string} token JWT token
   * @param {string|number} expiresAt 过期时间（ISO 字串或毫秒数）
   * @param {object} user 用户信息（可选）
   */
  setAuth(token, expiresAt, user = null) {
    this.setToken(token);
    if (expiresAt) {
      // 支持两种格式：ISO 字串或毫秒数
      const expiresMs = typeof expiresAt === 'string'
        ? (expiresAt.includes('T') ? new Date(expiresAt).getTime() : parseInt(expiresAt))
        : expiresAt;
      localStorage.setItem(this.EXPIRES_KEY, expiresMs.toString());
    }
    if (user) {
      this.setUser(user);
    }
  },

  /**
   * 检查登录状态
   * @returns {Promise<{loggedIn: boolean, user?: object}>}
   */
  async checkSession() {
    const token = this.getToken();
    if (!token) {
      return { loggedIn: false };
    }

    // 验证 token 是否有效
    try {
      const response = await fetch(`${this.API_BASE}/me`, {
        headers: { 'Authorization': `Bearer ${token}` }
      });

      if (response.ok) {
        const data = await response.json();
        // 保存用户信息
        this.setUser({ user_id: data.user_id, workspace_root: data.workspace_root });
        return { loggedIn: true, user: data };
      } else if (response.status === 401) {
        // Token 无效，清除
        this.clearToken();
        return { loggedIn: false };
      }
    } catch (error) {
      console.error('[Auth] checkSession error:', error);
    }

    return { loggedIn: false };
  },

  /**
   * 就地验证 TOTP（当前页面验证，不跳转）
   * @param {string} code - 6位验证码
   * @param {string} agentHash - Agent 的 4位 hash（可选，部分场景需要）
   * @returns {Promise<{success: boolean, token?: string, error?: string}>}
   */
  async verifyTotp(code, agentHash = null) {
    try {
      // 构建请求体
      // 注意：现有 API 需要 user_id，但我们可能没有
      // 如果 URL 中有 agent_hash，可以用它来查找 user_id
      const body = { code };

      // 如果提供了 agentHash，加入请求（需要后端支持）
      if (agentHash) {
        body.agent_hash = agentHash;
      }

      const response = await fetch(this.VERIFY_TOTP_ENDPOINT, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body)
      });

      if (response.ok) {
        const data = await response.json();
        // 保存 token
        this.setToken(data.token);
        if (data.user_id) {
          this.setUser({ user_id: data.user_id });
        }
        return { success: true, token: data.token, expires_at: data.expires_at };
      } else {
        const errorData = await response.json().catch(() => ({ detail: '验证失败' }));
        return { success: false, error: errorData.detail || '验证码无效或已过期' };
      }
    } catch (error) {
      console.error('[Auth] verifyTotp error:', error);
      return { success: false, error: '网络错误，请重试' };
    }
  },

  /**
   * 检查 URL 参数中的 TOTP 并验证
   * URL 格式：?totp=XXXXXX 或 ?totp=XXXXXX&agent=ABCD
   * @returns {Promise<{verified: boolean, error?: string}>}
   */
  async checkUrlTotp() {
    const params = new URLSearchParams(window.location.search);
    const totp = params.get('totp');
    const agentHash = params.get('agent') || params.get('agent_hash');

    if (!totp) {
      return { verified: false };
    }

    console.log('[Auth] Found TOTP in URL:', totp, 'agent:', agentHash);

    // 显示验证提示
    this.showVerifyingOverlay();

    try {
      // 先尝试直接验证（如果 API 支持纯 TOTP 验证）
      let result;

      if (agentHash) {
        // 使用 agent_hash + code 验证
        result = await this.verifyWithAgent(agentHash, totp);
      } else {
        // 尝试使用现有的 verify API（可能需要 user_id）
        // 这里我们假设后端可能扩展支持纯 code 验证
        result = await this.verifyTotp(totp);
      }

      if (result.success) {
        // 清除 URL 参数中的 TOTP（避免重复验证）
        this.clearUrlParams(['totp', 'agent', 'agent_hash']);

        // 隐藏验证提示
        this.hideVerifyingOverlay();

        return { verified: true };
      } else {
        this.hideVerifyingOverlay();
        this.showError(result.error || '验证失败');

        return { verified: false, error: result.error };
      }
    } catch (error) {
      this.hideVerifyingOverlay();
      console.error('[Auth] checkUrlTotp error:', error);
      return { verified: false, error: '验证过程出错' };
    }
  },

  /**
   * 使用 Agent hash + TOTP 验证
   * （调用 Agent TOTP 验证 API）
   * @param {string} agentHash - Agent 的 4位 hash
   * @param {string} code - 6位验证码
   * @returns {Promise<{success: boolean, token?: string, error?: string}>}
   */
  async verifyWithAgent(agentHash, code) {
    try {
      // 使用统一的简化路径端点 /api/totp/verify
      const response = await fetch('/api/totp/verify', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ agent_hash: agentHash, code })
      });

      if (response.ok) {
        const data = await response.json();
        this.setToken(data.token);
        this.setUser({ user_id: data.user_id, agent_hash: data.agent_hash });
        return { success: true, token: data.token };
      } else {
        // 如果该 API 不存在，尝试备用方式
        const errorData = await response.json().catch(() => ({ detail: '验证失败' }));
        return { success: false, error: errorData.detail };
      }
    } catch (error) {
      console.error('[Auth] verifyWithAgent error:', error);
      return { success: false, error: '网络错误' };
    }
  },

  /**
   * 跳转到登录页
   */
  redirectToLogin() {
    window.location.href = this.LOGIN_PATH;
  },

  /**
   * 获取当前用户信息
   * @returns {Promise<{user_id?: string, workspace_root?: string} | null>}
   */
  async getCurrentUser() {
    // 先从本地存储获取
    const cachedUser = this.getUser();
    if (cachedUser && cachedUser.user_id) {
      return cachedUser;
    }

    // 如果有 token，从 API 获取
    const { loggedIn, user } = await this.checkSession();
    if (loggedIn) {
      return user;
    }

    return null;
  },

  /**
   * 确保已登录（用于页面初始化）
   * 流程：检查 session → 如果未登录且 URL 有 TOTP → 验证 → 如果验证失败 → 跳转登录
   * @returns {Promise<boolean>} 是否已登录
   */
  async ensureAuthenticated() {
    // 1. 检查现有 session
    const { loggedIn } = await this.checkSession();
    if (loggedIn) {
      return true;
    }

    // 2. 检查 URL 参数中的 TOTP
    const { verified } = await this.checkUrlTotp();
    if (verified) {
      return true;
    }

    // 3. 未登录且无有效 TOTP，跳转登录
    this.redirectToLogin();
    return false;
  },

  // ========== Token 管理 ==========

  getToken() {
    let token = localStorage.getItem(this.JWT_KEY);
    if (!token) {
      token = this.getTokenFromCookie();
      if (token) {
        localStorage.setItem(this.JWT_KEY, token);
      }
    }
    return token;
  },

  getTokenFromCookie() {
    const match = document.cookie.match(new RegExp('(^| )feclaw_jwt=([^;]+)'));
    return match ? decodeURIComponent(match[2]) : null;
  },

  setToken(token) {
    localStorage.setItem(this.JWT_KEY, token);
    // 同时设置 cookie，供服务端页面路由认证使用
    document.cookie = `feclaw_jwt=${token}; path=/; domain=.feclaw.lizidaren.cn; SameSite=Lax; max-age=${60*60*24*7}`;
  },

  clearToken() {
    localStorage.removeItem(this.JWT_KEY);
    localStorage.removeItem(this.USER_KEY);
    // 清除 cookie
    document.cookie = 'feclaw_jwt=; path=/; max-age=0';
  },

  // ========== User 信息管理 ==========

  getUser() {
    try {
      const userStr = localStorage.getItem(this.USER_KEY);
      return userStr ? JSON.parse(userStr) : null;
    } catch {
      return null;
    }
  },

  setUser(user) {
    localStorage.setItem(this.USER_KEY, JSON.stringify(user));
  },

  // ========== URL 参数清理 ==========

  clearUrlParams(paramsToRemove) {
    const url = new URL(window.location.href);
    paramsToRemove.forEach(param => url.searchParams.delete(param));
    window.history.replaceState({}, '', url.toString());
  },

  // ========== UI 辅助 ==========

  showVerifyingOverlay() {
    if (document.getElementById('auth-verifying-overlay')) return;

    const overlay = document.createElement('div');
    overlay.id = 'auth-verifying-overlay';
    overlay.innerHTML = `
      <style>
        #auth-verifying-overlay {
          position: fixed;
          top: 0;
          left: 0;
          right: 0;
          bottom: 0;
          background: rgba(0, 0, 0, 0.7);
          display: flex;
          align-items: center;
          justify-content: center;
          z-index: 10000;
          font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
        }
        .auth-verifying-box {
          background: #1a1a2e;
          border-radius: 16px;
          padding: 30px 40px;
          text-align: center;
          color: #e0e0e0;
        }
        .auth-spinner {
          width: 40px;
          height: 40px;
          border: 3px solid rgba(102, 126, 234, 0.3);
          border-top-color: #667eea;
          border-radius: 50%;
          animation: auth-spin 1s linear infinite;
          margin: 0 auto 15px;
        }
        @keyframes auth-spin {
          to { transform: rotate(360deg); }
        }
        .auth-verifying-text {
          font-size: 16px;
        }
      </style>
      <div class="auth-verifying-box">
        <div class="auth-spinner"></div>
        <div class="auth-verifying-text">正在验证登录...</div>
      </div>
    `;
    document.body.appendChild(overlay);
  },

  hideVerifyingOverlay() {
    const overlay = document.getElementById('auth-verifying-overlay');
    if (overlay) overlay.remove();
  },

  showError(message) {
    const existingError = document.getElementById('auth-error-modal');
    if (existingError) existingError.remove();

    const modal = document.createElement('div');
    modal.id = 'auth-error-modal';
    modal.innerHTML = `
      <style>
        #auth-error-modal {
          position: fixed;
          top: 0;
          left: 0;
          right: 0;
          bottom: 0;
          background: rgba(0, 0, 0, 0.7);
          display: flex;
          align-items: center;
          justify-content: center;
          z-index: 10000;
          font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
        }
        .auth-error-box {
          background: #1a1a2e;
          border-radius: 16px;
          padding: 30px 40px;
          text-align: center;
          color: #e0e0e0;
          max-width: 400px;
        }
        .auth-error-icon {
          font-size: 48px;
          margin-bottom: 15px;
        }
        .auth-error-message {
          font-size: 16px;
          margin-bottom: 20px;
          color: #ff6b6b;
        }
        .auth-error-btn {
          background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
          color: white;
          border: none;
          padding: 12px 30px;
          border-radius: 8px;
          cursor: pointer;
          font-size: 15px;
        }
        .auth-error-btn:hover {
          opacity: 0.9;
        }
      </style>
      <div class="auth-error-box">
        <div class="auth-error-icon">⚠️</div>
        <div class="auth-error-message">${message}</div>
        <button class="auth-error-btn" onclick="Auth.goToLogin()">去登录</button>
      </div>
    `;
    document.body.appendChild(modal);
  },

  /**
   * 判断当前页面是否在子域名上
   * @returns {boolean}
   */
  _isSubdomain() {
    const host = window.location.hostname;
    // 根域名本身 → 不是子域名
    if (host === this.ROOT_DOMAIN || host === 'localhost' || host === '127.0.0.1') {
      return false;
    }
    // 匹配 *.feclaw.lizidaren.cn → 子域名
    if (host.endsWith('.' + this.ROOT_DOMAIN)) {
      return true;
    }
    return false;
  },

  goToLogin() {
    document.getElementById('auth-error-modal')?.remove();
    this.redirectToLogin();
  }
};

// ========== 初始化 fetch 包装 ==========

// 保存原始 fetch，并替换为 Auth.fetch
// 注意：只在非登录页执行，避免登录页的 fetch 被拦截导致无法登录
if (!window._originalFetch && !window.location.pathname.includes('/login')) {
  window._originalFetch = window.fetch;
  window.fetch = Auth.fetch.bind(Auth);
}

// 导出（如果使用模块系统）
if (typeof module !== 'undefined' && module.exports) {
  module.exports = Auth;
}