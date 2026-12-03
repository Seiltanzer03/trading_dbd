// Defensive response parsing for endpoints that must remain useful through
// proxy errors, text/plain 5xx pages and malformed upstream JSON.

export function aiProviderWarning(body = {}) {
  if (!body.degraded) return '';
  const structured = body.llm_shadow_decision?.status === 'ok'
    && (body.provider_error?.scope === 'prose_only' || !body.provider_error);
  const title = structured
    ? 'ТЕКСТОВЫЙ ОТЧЁТ ЛОКАЛЬНЫЙ · СТРУКТУРИРОВАННЫЙ LLM ДОСТУПЕН'
    : 'LLM НЕДОСТУПЕН · ПОКАЗАН DETERMINISTIC РАЗБОР';
  const reasons = {
    provider_timeout: 'истекло время ожидания ответа провайдера',
    provider_auth: 'провайдер отклонил доступ или ключ не настроен',
    provider_rate_limit: 'достигнут лимит запросов провайдера',
    provider_bad_response: 'провайдер вернул некорректный ответ',
    provider_invalid_payload: 'ответ провайдера не прошёл проверку',
    provider_unavailable: 'провайдер временно недоступен',
    provider_input_too_large: 'входные данные превысили лимит подготовки запроса',
  };
  const code = body.provider_error?.code;
  const reason = Object.hasOwn(reasons, code)
    ? `\n${structured ? 'Сбой текстового канала' : 'Причина'}: ${reasons[code]} (${code}).` : '';
  return `${title}${reason}\nID: ${body.request_id || '—'}\n\n`;
}

function compactText(value, limit = 180) {
  return String(value || '').replace(/\s+/g, ' ').trim().slice(0, limit);
}

export function structuredErrorMessage(value) {
  if (value == null) return '';
  if (typeof value === 'string') return compactText(value);
  if (Array.isArray(value)) {
    const parts = value.map((item) => structuredErrorMessage(item)).filter(Boolean);
    return compactText(parts.join('; '));
  }
  if (typeof value === 'object') {
    const direct = value.message || value.msg || value.detail || value.error;
    if (direct != null && direct !== value) {
      const parsed = structuredErrorMessage(direct);
      if (parsed) return parsed;
    }
    const loc = Array.isArray(value.loc) ? value.loc.join('.') : '';
    const type = typeof value.type === 'string' ? value.type : '';
    if (loc || type) return compactText([loc, type].filter(Boolean).join(' · '));
    try { return compactText(JSON.stringify(value)); } catch (_) { return 'Некорректный ответ сервера'; }
  }
  return compactText(value);
}

export async function readResponseSafely(response) {
  const status = Number(response?.status) || 0;
  const contentType = String(response?.headers?.get?.('content-type') || '').toLowerCase();
  let text = '';
  try { text = await response.text(); } catch (_) { /* preserve status */ }
  let body = null;
  if (text && (contentType.includes('json') || /^[\s]*[{[]/.test(text))) {
    try { body = JSON.parse(text); } catch (_) { body = null; }
  }
  return { ok: Boolean(response?.ok), status, contentType, body, text: compactText(text) };
}

let aiVerdictInFlight = null;

async function fetchStructuredOnce(url, init = {}) {
  const response = await fetch(url, init);
  const parsed = await readResponseSafely(response);
  if (!parsed.ok) {
    const detail = structuredErrorMessage(parsed.body?.error?.message)
      || structuredErrorMessage(parsed.body?.detail)
      || structuredErrorMessage(parsed.body?.error)
      || parsed.text || `HTTP ${parsed.status}`;
    const error = new Error(detail);
    error.status = parsed.status;
    error.requestId = parsed.body?.error?.request_id || parsed.body?.request_id || null;
    error.code = parsed.body?.error?.code
      || (typeof parsed.body?.error === 'string' ? parsed.body.error : 'http_error');
    error.retryAfterSec = Number(parsed.body?.retry_after_sec || 0) || 0;
    error.reconciliation = parsed.body?.reconciliation || null;
    error.positionReview = parsed.body?.position_review || null;
    throw error;
  }
  if (!parsed.body || typeof parsed.body !== 'object') {
    const error = new Error(`HTTP ${parsed.status} · некорректный ответ сервера`);
    error.status = parsed.status;
    throw error;
  }
  return parsed.body;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function reviewTimeout(code, message, requestId = null) {
  return Object.assign(new Error(message), { code, requestId });
}

async function fetchReviewStep(url, init, remainingMs) {
  const controller = new AbortController();
  const signal = init.signal;
  const abort = () => controller.abort(signal.reason);
  if (signal?.aborted) abort();
  else signal?.addEventListener('abort', abort, { once: true });
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => {
      reject(reviewTimeout('ai_review_transport_timeout',
        'Сервер не ответил вовремя. Проверьте сохранённые разборы.'));
      controller.abort();
    }, Math.min(18000, remainingMs));
  });
  try {
    return await Promise.race([
      fetchStructuredOnce(url, { ...init, signal: controller.signal }), timeout,
    ]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', abort);
  }
}

async function fetchAiVerdictUntilMaterialized(url, init = {}) {
  // A review-trigger event (+/-0.15R, a strategy/risk boundary, new option
  // chain or trade edit) can legitimately require the full deterministic
  // 6,500-path recalculation. The server performs that outside this HTTP call
  // and returns a fast 503 while it is warming. Poll with separate short HTTP
  // requests so Caddy never holds one request long enough to emit a 504.
  const deadline = performance.now() + 120000;
  let currentUrl = url;
  let currentInit = init;
  let jobUrl = null;
  let warmingError = null;
  while (performance.now() < deadline) {
    let delaySec;
    try {
      const body = await fetchReviewStep(currentUrl, currentInit, deadline - performance.now());
      if (body.status !== 'pending' || !body.review_job) return body;
      const poll = body.review_job.poll_url;
      if (typeof poll !== 'string' || !/^\/api\/ai\/reviews\/[a-f0-9]{32}$/.test(poll)
          || (jobUrl !== null && poll !== jobUrl)) {
        throw new Error('Некорректный адрес готовности ИИ-разбора');
      }
      warmingError = null;
      jobUrl = poll;
      currentUrl = poll;
      currentInit = {...init, method: 'GET'};
      delete currentInit.body;
      delaySec = Number(body.review_job.retry_after_sec) || 1;
    } catch (error) {
      const warming = error?.status === 503 && error?.code === 'ai_snapshot_warming';
      if (!warming) throw error;
      // This job stopped before provider admission because the frozen cache
      // changed. A fresh POST may wait for materialization; no inference retry.
      currentUrl = url;
      currentInit = init;
      jobUrl = null;
      warmingError = error;
      delaySec = error.retryAfterSec || 2;
    }
    const remainingMs = deadline - performance.now();
    if (remainingMs > 0) await sleep(Math.min(remainingMs, Math.min(5, Math.max(1, delaySec)) * 1000));
  }
  throw reviewTimeout('ai_review_deadline', warmingError
    ? 'Сервер продолжает пересчитывать снимок сделки. Попробуйте открыть разбор позже.'
    : 'Время ожидания ИИ-разбора истекло. Проверьте сохранённые разборы.', warmingError?.requestId);
}

export async function fetchStructured(url, init = {}) {
  // /api/ai/verdict is intentionally serialized on the server. Re-clicking the
  // AI button while the first request is still running used to replace the
  // visible modal, send a second POST, and display the server's correct HTTP 429
  // while the successful first response rendered into a detached DOM node.
  // Share the same promise instead: every open/re-open receives one authoritative
  // result. Event-driven materializer warmups are retried through separate fast
  // requests rather than one long gateway-bound request.
  const method = String(init?.method || 'GET').toUpperCase();
  if (url === '/api/ai/verdict' && method === 'POST') {
    if (aiVerdictInFlight) return aiVerdictInFlight;
    aiVerdictInFlight = fetchAiVerdictUntilMaterialized(url, init);
    try {
      return await aiVerdictInFlight;
    } finally {
      aiVerdictInFlight = null;
    }
  }
  return fetchStructuredOnce(url, init);
}
