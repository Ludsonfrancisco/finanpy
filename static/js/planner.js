(function () {
  'use strict';

  function getCsrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  const theme = document.querySelector('meta[name="theme-color"]');
  if (theme) theme.content = getComputedStyle(document.documentElement).getPropertyValue('--p-titanium').trim();

  // Modal controls
  function openModal(id, opener) {
    var el = document.getElementById(id);
    if (!el) return;
    if (id === 'new-item-modal') {
      var preset = opener ? opener.getAttribute('data-preset-direction') : null;
      var form = el.querySelector('form[data-plan-item-form]');
      var dir = form ? form.querySelector('select[name="direction"]') : null;
      var titleEl = document.getElementById('new-item-title');
      if (dir) {
        dir.value = preset === 'income' ? 'income' : 'expense';
        syncPlanForm(form);
      }
      if (titleEl) {
        titleEl.textContent = preset === 'income'
          ? 'Nova entrada no plano'
          : 'Novo lançamento no plano';
      }
    }
    el.classList.add('is-open');
    var first = el.querySelector('input[type="text"], input[name="name"]');
    if (first) first.focus();
  }

  function closeAllModals() {
    document.querySelectorAll('.p-modal-backdrop.is-open').forEach(function (el) {
      el.classList.remove('is-open');
    });
  }

  document.addEventListener('click', function (ev) {
    var opener = ev.target.closest('[data-open-modal]');
    if (opener) {
      ev.preventDefault();
      openModal(opener.getAttribute('data-open-modal'), opener);
      return;
    }
    if (ev.target.closest('[data-close-modal]') || ev.target.classList.contains('p-modal-backdrop')) {
      closeAllModals();
    }
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') {
      closeAllModals();
      closeAssistant();
    }
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'j') {
      ev.preventDefault();
      toggleAssistant();
    }
  });


  // ---- Assistente flutuante global ----
  var HISTORY_KEY = 'lar_finance_ai_history_v1';
  var OPEN_KEY = 'lar_finance_ai_open_v1';
  var drawer = document.getElementById('lar-assistant-drawer');
  var messagesEl = document.getElementById('lar-ai-messages');
  var emptyEl = document.getElementById('lar-ai-empty');
  var formEl = document.getElementById('lar-ai-form');
  var inputEl = document.getElementById('lar-ai-input');
  var modeEl = document.getElementById('lar-ai-mode');
  var clearBtn = document.getElementById('lar-ai-clear');

  function loadHistory() {
    try {
      var raw = window.sessionStorage.getItem(HISTORY_KEY);
      var parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function saveHistory(items) {
    try {
      window.sessionStorage.setItem(HISTORY_KEY, JSON.stringify(items.slice(-12)));
    } catch (e) {
      /* armazenamento indisponivel */
    }
  }

  function addBubble(role, text) {
    var div = document.createElement('div');
    div.className = 'p-ai-msg ' + (role === 'user' ? 'p-ai-msg-user' : 'p-ai-msg-bot');
    div.textContent = text;
    messagesEl.appendChild(div);
    return div;
  }

  function addActions(actions) {
    (actions || []).forEach(function (action) {
      var box = document.createElement('div');
      box.className = 'p-ai-action';
      var label = document.createElement('span');
      label.textContent = '\u2713 ' + (action.label || 'A\u00e7\u00e3o executada');
      box.appendChild(label);
      if (action.url) {
        var link = document.createElement('a');
        link.href = action.url;
        link.textContent = 'Ver';
        box.appendChild(link);
      }
      messagesEl.appendChild(box);
    });
  }

  function addSources(sources) {
    if (!sources || !sources.length) return;
    var wrap = document.createElement('div');
    wrap.className = 'p-ai-sources';
    sources.slice(0, 6).forEach(function (src) {
      var link = document.createElement('a');
      link.href = src.url || '#';
      link.textContent = src.label || 'Fonte';
      wrap.appendChild(link);
    });
    messagesEl.appendChild(wrap);
  }

  function scrollMessages() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function renderStoredHistory() {
    var items = loadHistory();
    if (!items.length) return;
    if (emptyEl) emptyEl.style.display = 'none';
    items.forEach(function (m) {
      addBubble(m.role === 'user' ? 'user' : 'bot', m.text);
    });
    scrollMessages();
  }

  function openAssistant() {
    if (!drawer) return;
    drawer.hidden = false;
    try { window.sessionStorage.setItem(OPEN_KEY, '1'); } catch (e) { /* noop */ }
    if (inputEl) inputEl.focus();
  }

  function closeAssistant() {
    if (!drawer) return;
    drawer.hidden = true;
    try { window.sessionStorage.setItem(OPEN_KEY, '0'); } catch (e) { /* noop */ }
  }

  function toggleAssistant() {
    if (!drawer) return;
    if (drawer.hidden) {
      openAssistant();
    } else {
      closeAssistant();
    }
  }

  document.addEventListener('click', function (ev) {
    if (ev.target.closest('[data-toggle-assistant]')) {
      ev.preventDefault();
      toggleAssistant();
    }
    var quick = ev.target.closest('[data-quick]');
    if (quick && inputEl) {
      inputEl.value = quick.getAttribute('data-quick');
      sendMessage(inputEl.value);
    }
  });

  function sendMessage(text) {
    var message = (text || '').trim();
    if (!message || !drawer) return;
    if (emptyEl) emptyEl.style.display = 'none';

    var history = loadHistory();
    addBubble('user', message);
    var pending = addBubble('bot', '...');
    scrollMessages();
    if (inputEl) inputEl.value = '';

    fetch(drawer.getAttribute('data-chat-url'), {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrfToken(),
        'Accept': 'application/json',
      },
      body: JSON.stringify({
        message: message,
        history: history.slice(-6),
        month: drawer.getAttribute('data-month-key'),
      }),
    })
      .then(function (r) {
        if (!r.ok) throw new Error('Falha ao falar com o assistente.');
        return r.json();
      })
      .then(function (data) {
        pending.textContent = data.answer || 'Sem resposta.';
        addActions(data.actions);
        addSources(data.sources);
        if (modeEl) {
          modeEl.textContent = data.mode === 'gemini' ? 'Gemini (' + data.model + ')' : 'Busca local';
        }
        history.push({ role: 'user', text: message });
        history.push({ role: 'model', text: data.answer || '' });
        saveHistory(history);
        scrollMessages();
        if (data.actions && data.actions.length > 0) {
          try { window.sessionStorage.setItem(OPEN_KEY, '1'); } catch (e) { /* noop */ }
          window.setTimeout(function () { window.location.reload(); }, 650);
        }
      })
      .catch(function (err) {
        pending.textContent = err.message;
      });
  }

  if (formEl) {
    formEl.addEventListener('submit', function (ev) {
      ev.preventDefault();
      sendMessage(inputEl ? inputEl.value : '');
    });
  }

  if (clearBtn) {
    clearBtn.addEventListener('click', function () {
      saveHistory([]);
      messagesEl.querySelectorAll('.p-ai-msg, .p-ai-action, .p-ai-sources').forEach(function (n) {
        n.remove();
      });
      if (emptyEl) emptyEl.style.display = '';
      if (modeEl) modeEl.textContent = 'Pronto';
    });
  }

  renderStoredHistory();
  try {
    if (window.sessionStorage.getItem(OPEN_KEY) === '1') openAssistant();
  } catch (e) { /* noop */ }

  // Dynamic fields inside plan item forms (modal + edit page)
  function syncPlanForm(form) {
    var dir = form.querySelector('select[name="direction"]');
    var debtType = form.querySelector('select[name="debt_type"]');
    var pctWrap = form.querySelector('[data-field-percentage]');
    var amountWrap = form.querySelector('[data-field-amount]');
    var instWrap = form.querySelector('[data-field-installments]');
    var limitWrap = form.querySelector('[data-field-credit-limit]');
    var dueLabel = form.querySelector('[data-due-day-label]');
    var paidLabel = form.querySelector('[data-paid-label]');
    if (!dir || !debtType) return;

    var isIncome = dir.value === 'income';
    Array.from(debtType.options).forEach(function (opt) {
      var incomeOpt = opt.value === 'income_fixed' || opt.value === 'income_extra';
      opt.hidden = isIncome ? !incomeOpt : incomeOpt;
    });
    if (isIncome && debtType.value !== 'income_fixed' && debtType.value !== 'income_extra') {
      debtType.value = 'income_fixed';
    } else if (!isIncome && (debtType.value === 'income_fixed' || debtType.value === 'income_extra')) {
      debtType.value = 'fixed';
    }

    var isAutoPct = !isIncome && debtType.value === 'auto_percent';
    var isInstallment = !isIncome && (debtType.value === 'installment' || debtType.value === 'loan');
    if (pctWrap) pctWrap.style.display = isAutoPct ? 'flex' : 'none';
    if (amountWrap) amountWrap.style.display = isAutoPct ? 'none' : 'flex';
    if (instWrap) instWrap.style.display = isInstallment ? 'grid' : 'none';
    if (limitWrap) limitWrap.style.display = (!isIncome && debtType.value === 'card') ? 'grid' : 'none';
    if (dueLabel) {
      dueLabel.textContent = isIncome ? 'Dia que entra (1 a 31)' : 'Dia do vencimento (1 a 31)';
    }
    if (paidLabel) {
      paidLabel.textContent = isIncome ? 'Já entrou no mês inicial' : 'Já está pago no mês inicial';
    }
  }

  document.querySelectorAll('form[data-plan-item-form]').forEach(function (form) {
    var dirEl = form.querySelector('select[name="direction"]');
    var debtEl = form.querySelector('select[name="debt_type"]');
    var handler = function () {
      syncPlanForm(form);
    };
    if (dirEl) dirEl.addEventListener('change', handler);
    if (debtEl) debtEl.addEventListener('change', handler);
    syncPlanForm(form);
  });

  // 1-click Paid Toggle (JSON fetch, zero page reload)
  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest('[data-toggle-paid-url]');
    if (!btn) return;
    ev.preventDefault();
    var url = btn.getAttribute('data-toggle-paid-url');
    btn.disabled = true;

    fetch(url, {
      method: 'POST',
      headers: {
        'X-CSRFToken': getCsrfToken(),
        'Accept': 'application/json',
      },
    })
      .then(function (r) {
        if (!r.ok) throw new Error('Falha ao atualizar pagamento.');
        return r.json();
      })
      .then(function (data) {
        if (btn.getAttribute('data-reload-on-toggle') === '1') {
          window.location.reload();
          return;
        }
        btn.classList.toggle('is-paid', data.is_paid);
        btn.setAttribute('aria-pressed', data.is_paid ? 'true' : 'false');
        btn.innerHTML = data.is_paid
          ? '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M5.5 12.5l4 4L18.5 7.5"/></svg>'
          : '';

        var row = btn.closest('tr');
        if (row) {
          var st = row.querySelector('[data-status-label]');
          if (st) {
            st.textContent = data.is_paid ? 'Pago' : 'Em aberto';
            st.className = data.is_paid ? 'p-status-paid' : 'p-status-open';
          }
        }

        var remEl = document.querySelector('[data-kpi-remaining]');
        var paidEl = document.querySelector('[data-kpi-paid]');
        var pctEl = document.querySelector('[data-kpi-paid-pct]');
        var barEl = document.querySelector('[data-kpi-paid-bar]');
        var openEl = document.querySelector('[data-kpi-open-count]');
        var cardsOpenEl = document.querySelector('[data-kpi-cards-open]');
        if (remEl) remEl.textContent = data.remaining_total_fmt;
        if (paidEl) paidEl.textContent = 'R$ ' + data.paid_total_fmt;
        if (pctEl) pctEl.textContent = data.paid_pct + '% quitado';
        if (barEl) barEl.style.width = data.paid_pct + '%';
        if (openEl) {
          openEl.textContent =
            data.open_count === 1 ? '1 conta aberta' : data.open_count + ' contas abertas';
        }
        if (cardsOpenEl && data.cards_open_total_fmt) {
          cardsOpenEl.textContent = data.cards_open_total_fmt;
        }
      })
      .catch(function () {
        window.location.reload();
      })
      .finally(function () {
        btn.disabled = false;
      });
  });

  // Inline Month Amount Edit (click any currency figure)
  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest('[data-edit-amount-url]');
    if (!btn) return;
    ev.preventDefault();
    var current = btn.getAttribute('data-current-amount') || '0,00';
    var name = btn.getAttribute('data-item-name') || 'compromisso';
    var nextVal = window.prompt('Novo valor para ' + name + ' neste mês (R$):', current);
    if (nextVal === null) return;

    var formData = new FormData();
    formData.append('amount', nextVal);
    fetch(btn.getAttribute('data-edit-amount-url'), {
      method: 'POST',
      headers: {
        'X-CSRFToken': getCsrfToken(),
        'Accept': 'application/json',
      },
      body: formData,
    })
      .then(function (r) {
        if (!r.ok) return r.json().then(function (d) { throw new Error(d.error || 'Valor inválido.'); });
        return r.json();
      })
      .then(function () {
        window.location.reload();
      })
      .catch(function (err) {
        window.alert(err.message);
      });
  });

  // Prevent accidental double-clicks during Pluggy sync requests
  document.addEventListener('submit', function (ev) {
    var form = ev.target && ev.target.closest ? ev.target.closest('form[data-sync-form]') : null;
    if (!form) return;
    if (form.dataset.submitting === '1') {
      ev.preventDefault();
      return;
    }
    document.querySelectorAll('form[data-sync-form]').forEach(function (syncForm) {
      syncForm.dataset.submitting = '1';
    });
    if (ev.submitter) {
      ev.submitter.textContent = 'Sincronizando...';
    }
    window.setTimeout(function () {
      document.querySelectorAll('form[data-sync-form] button[type="submit"]').forEach(function (btn) {
        btn.disabled = true;
      });
    }, 0);
  });

  // Card statement breakdown modal
  var stmtTitle = document.getElementById('stmt-modal-title');
  var stmtSub = document.getElementById('stmt-modal-sub');
  var stmtMonths = document.getElementById('stmt-months');
  var stmtSummary = document.getElementById('stmt-summary');
  var stmtFilter = document.getElementById('stmt-filter');
  var stmtBody = document.getElementById('stmt-body');
  var activeStatement = null;

  function renderStatementRows() {
    if (!stmtBody || !activeStatement) return;
    stmtBody.innerHTML = '';
    var needle = stmtFilter ? (stmtFilter.value || '').trim().toLowerCase() : '';
    var rows = (activeStatement.charges || []).filter(function (ch) {
      if (!needle) return true;
      return (
        (ch.description || '').toLowerCase().indexOf(needle) !== -1 ||
        (ch.category || '').toLowerCase().indexOf(needle) !== -1
      );
    });

    if (!rows.length) {
      var empty = document.createElement('div');
      empty.style.cssText = 'padding:18px 4px; font-size:13px; color:var(--p-ink-muted);';
      empty.textContent = activeStatement.charges && activeStatement.charges.length
        ? 'Nenhuma compra corresponde ao filtro.'
        : 'Nenhuma compra sincronizada para este mês.';
      stmtBody.appendChild(empty);
      return;
    }

    rows.forEach(function (ch) {
      var row = document.createElement('div');
      row.className = 'p-stmt-row';

      var left = document.createElement('div');
      var desc = document.createElement('div');
      desc.className = 'p-stmt-desc';
      desc.textContent = ch.description;
      left.appendChild(desc);

      var meta = document.createElement('div');
      meta.className = 'p-stmt-meta';
      meta.textContent =
        ch.date +
        (ch.category ? ' · ' + ch.category : '') +
        (ch.original_amount_fmt ? ' · ' + ch.original_currency + ' ' + ch.original_amount_fmt : '') +
        (ch.installment ? ' · Parcela ' + ch.installment : '');
      if (ch.is_projected) {
        var tag = document.createElement('span');
        tag.className = ch.is_recurring_forecast ? 'p-stmt-rec' : 'p-stmt-proj';
        tag.textContent = ch.is_recurring_forecast ? 'Recorrente prevista' : 'Parcela prevista';
        meta.appendChild(tag);
      }
      left.appendChild(meta);

      var amt = document.createElement('div');
      amt.className = 'p-stmt-amt num' + (ch.is_credit ? ' p-stmt-credit' : '');
      amt.textContent = (ch.is_credit ? '- R$ ' + ch.amount_fmt.replace('-', '') : 'R$ ' + ch.amount_fmt);

      row.appendChild(left);
      row.appendChild(amt);
      stmtBody.appendChild(row);
    });
  }

  function loadCardStatement(url) {
    if (!stmtBody) return;
    stmtBody.innerHTML = '<div style="padding:18px 4px; font-size:13px; color:var(--p-ink-muted);">Carregando compras...</div>';
    if (stmtFilter) stmtFilter.value = '';
    openModal('card-statement-modal');

    fetch(url, { headers: { 'Accept': 'application/json' } })
      .then(function (r) {
        if (!r.ok) throw new Error('Falha ao carregar fatura.');
        return r.json();
      })
      .then(function (data) {
        activeStatement = data;
        if (stmtTitle) stmtTitle.textContent = data.card_name;
        if (stmtSub) {
          stmtSub.textContent = data.month_label + ' · ' + data.owner_name + ' · ' + (data.is_paid ? 'Pago' : 'Em aberto');
        }
        if (stmtSummary) {
          stmtSummary.textContent =
            data.charges_count + ' item(ns) · Soma dos itens: R$ ' + data.charges_total_fmt + ' · Fatura no plano: R$ ' + data.entry_amount_fmt;
        }
        if (stmtMonths) {
          stmtMonths.innerHTML = '';
          (data.available_months || []).forEach(function (m) {
            var pill = document.createElement('button');
            pill.type = 'button';
            pill.className = 'p-stmt-pill' + (m.is_current ? ' is-on' : '');
            pill.textContent = m.label;
            pill.addEventListener('click', function () {
              var nextUrl = '/plano/cartoes/' + data.item_id + '/' + m.key + '/extrato/';
              loadCardStatement(nextUrl);
            });
            stmtMonths.appendChild(pill);
          });
        }
        renderStatementRows();
      })
      .catch(function (err) {
        stmtBody.innerHTML = '';
        var errEl = document.createElement('div');
        errEl.style.cssText = 'padding:18px 4px; font-size:13px; color:var(--p-terracotta);';
        errEl.textContent = err.message || 'Erro ao carregar fatura.';
        stmtBody.appendChild(errEl);
      });
  }

  if (stmtFilter) {
    stmtFilter.addEventListener('input', renderStatementRows);
  }

  document.addEventListener('click', function (ev) {
    var opener = ev.target.closest('[data-open-statement-url]');
    if (!opener) return;
    ev.preventDefault();
    loadCardStatement(opener.getAttribute('data-open-statement-url'));
  });

  // ---- Header Live Sync Notification Alert (Webhook / Background Sync) ----
  var syncAlert = document.getElementById('lar-sync-alert');
  var syncAlertText = document.getElementById('lar-sync-alert-text');
  var syncReloadBtn = document.getElementById('lar-sync-alert-reload');
  var syncCloseBtn = document.getElementById('lar-sync-alert-close');
  var bellBtn = document.getElementById('lar-sync-bell');
  var bellDropdown = document.getElementById('lar-sync-dropdown');
  var bellCloseBtn = document.getElementById('lar-bell-close');
  var bellReloadBtn = document.getElementById('lar-bell-reload');
  var bellLastSync = document.getElementById('lar-bell-last-sync');
  var SYNC_SEEN_KEY = 'lar_finance_last_seen_sync_iso';

  if (syncAlert || bellBtn) {
    var statusUrl = syncAlert ? (syncAlert.getAttribute('data-sync-status-url') || '') : '';
    var initialIso = syncAlert ? (syncAlert.getAttribute('data-initial-sync-iso') || '') : '';
    var initialLabel = syncAlert ? (syncAlert.getAttribute('data-initial-sync-label') || '') : '';
    var pendingIso = initialIso;

    function readSeenIso() {
      try { return window.localStorage.getItem(SYNC_SEEN_KEY) || ''; } catch (e) { return ''; }
    }

    function writeSeenIso(val) {
      if (!val) return;
      try { window.localStorage.setItem(SYNC_SEEN_KEY, val); } catch (e) { /* noop */ }
    }

    function closeBellDropdown() {
      if (!bellDropdown) return;
      bellDropdown.hidden = true;
      if (bellBtn) bellBtn.setAttribute('aria-expanded', 'false');
    }

    function markSyncSeen() {
      if (pendingIso) writeSeenIso(pendingIso);
      if (syncAlert) syncAlert.hidden = true;
      if (bellBtn) bellBtn.classList.remove('has-unread');
    }

    function showSyncAlert(iso, label) {
      pendingIso = iso || pendingIso;
      if (syncAlertText) {
        syncAlertText.textContent = label
          ? 'Cartões atualizados · ' + label
          : 'Cartões atualizados';
      }
      if (bellLastSync && label) {
        bellLastSync.textContent = 'Última atualização: ' + label;
      }
      if (syncAlert) syncAlert.hidden = false;
      if (bellBtn) bellBtn.classList.add('has-unread');
    }

    var seenIso = readSeenIso();
    if (initialIso && !seenIso) {
      writeSeenIso(initialIso);
      seenIso = initialIso;
    } else if (initialIso && seenIso && initialIso > seenIso) {
      showSyncAlert(initialIso, initialLabel);
    }

    if (bellBtn && bellDropdown) {
      bellBtn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        var willOpen = bellDropdown.hidden;
        bellDropdown.hidden = !willOpen;
        bellBtn.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
      });
      document.addEventListener('click', function (ev) {
        if (!ev.target.closest('#lar-sync-bell-wrap')) {
          closeBellDropdown();
        }
      });
      document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape') closeBellDropdown();
      });
    }

    if (bellCloseBtn) {
      bellCloseBtn.addEventListener('click', function () {
        closeBellDropdown();
      });
    }

    if (bellReloadBtn) {
      bellReloadBtn.addEventListener('click', function () {
        markSyncSeen();
        window.location.reload();
      });
    }

    if (syncReloadBtn) {
      syncReloadBtn.addEventListener('click', function () {
        markSyncSeen();
        window.location.reload();
      });
    }

    if (syncCloseBtn) {
      syncCloseBtn.addEventListener('click', function () {
        markSyncSeen();
      });
    }

    if (statusUrl) {
      window.setInterval(function () {
        if (document.visibilityState !== 'visible') return;
        fetch(statusUrl, { headers: { 'Accept': 'application/json' } })
          .then(function (r) { return r.ok ? r.json() : null; })
          .then(function (data) {
            if (!data || !data.last_synced_at) return;
            var known = pendingIso || readSeenIso();
            if (!known || data.last_synced_at > known) {
              showSyncAlert(data.last_synced_at, data.last_synced_label || 'agora');
            }
          })
          .catch(function () { /* silent */ });
      }, 60000);
    }
  }
  const categoriesHub = document.querySelector('[data-ct-hub]');
  if (categoriesHub) initCategoriesHub(categoriesHub);

  function initCategoriesHub(hub) {
    const find = selector => hub.querySelector(selector);
    const tabs = Array.from(hub.querySelectorAll('[data-ct-tab]'));
    const pending = find('#ct-pending');
    const queue = find('.ct-queue');
    const worklist = find('.ct-worklist');
    const zero = find('.ct-empty-zero');
    const search = find('input[type="search"]');
    const all = find('[data-ct-all]');
    const alwaysRule = find('[data-ct-always-rule]');
    const bulkRule = find('[data-ct-bulk-rule]');
    const bulk = find('.ct-bulk-bar');
    const badges = Array.from(document.querySelectorAll('[data-ct-badge]'));
    const toast = find('.ct-toast');
    const cards = () => Array.from(queue.children);
    const visible = () => cards().filter(card => !card.hidden);
    const checkbox = card => card.querySelector('[data-ct-select]');
    const selected = () => cards().filter(card => checkbox(card).checked);
    const normalize = text => text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    let focused = null;
    let saving = false;
    let toastTimer;
    let refreshController;

    function notify(message, error = false) {
      clearTimeout(toastTimer);
      toast.classList.toggle('is-error', error);
      toast.textContent = message;
      toastTimer = setTimeout(() => { toast.textContent = ''; }, error ? 6000 : 3200);
    }

    function showTab(tab) {
      const name = tab.dataset.ctTab;
      for (const link of tabs) {
        const current = link === tab;
        link.setAttribute('aria-selected', String(current));
        link.tabIndex = current ? 0 : -1;
        document.getElementById(link.getAttribute('aria-controls')).hidden = !current;
      }
      const url = new URL(location.href);
      url.searchParams.set('aba', name);
      history.replaceState(history.state, '', url);
      find('input[name="aba"]').value = name;
      hub.querySelectorAll('.p-context a').forEach(link => {
        const target = new URL(link.href);
        target.searchParams.set('aba', name);
        link.href = target.href;
      });
      syncSelection();
      tab.focus({ preventScroll: true });
    }

    tabs.forEach((tab, index) => {
      tab.tabIndex = tab.getAttribute('aria-selected') === 'true' ? 0 : -1;
      tab.addEventListener('keydown', event => {
        const targets = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: tabs.length - 1, ' ': index };
        if (!Object.hasOwn(targets, event.key)) return;
        event.preventDefault();
        showTab(tabs[(targets[event.key] + tabs.length) % tabs.length]);
      });
    });

    function focusCard(card, move = false) {
      if (focused) focused.classList.remove('is-focused');
      focused = card;
      if (!card) return;
      card.classList.add('is-focused');
      if (move) {
        card.focus({ preventScroll: true });
        card.scrollIntoView({ block: 'nearest' });
      }
    }

    function syncSelection() {
      const shown = visible();
      const count = selected().length;
      const checked = shown.filter(card => checkbox(card).checked).length;
      all.disabled = !shown.length;
      all.checked = checked > 0 && checked === shown.length;
      all.indeterminate = checked > 0 && !all.checked;
      bulk.hidden = pending.hidden || !count;
      find('[data-ct-selection]').textContent = count + (count === 1 ? ' selecionado' : ' selecionados');
      find('[data-ct-no-results]').hidden = shown.length > 0 || !search.value;
    }

    function setChecked(card, checked) {
      checkbox(card).checked = checked;
      card.classList.toggle('is-selected', checked);
    }

    function filterQueue() {
      const query = normalize(search.value.trim());
      for (const card of cards()) {
        card.hidden = !normalize(card.dataset.pattern + ' ' + card.querySelector('h3').textContent).includes(query);
      }
      if (!focused || focused.hidden || !queue.contains(focused)) focusCard(visible()[0]);
      syncSelection();
    }

    search.addEventListener('input', filterQueue);
    all.addEventListener('change', () => {
      visible().forEach(card => setChecked(card, all.checked));
      syncSelection();
    });
    alwaysRule.addEventListener('change', () => { bulkRule.checked = alwaysRule.checked; });
    bulkRule.addEventListener('change', () => { alwaysRule.checked = bulkRule.checked; });
    queue.addEventListener('change', event => {
      if (!event.target.matches('[data-ct-select]')) return;
      setChecked(event.target.closest('article'), event.target.checked);
      syncSelection();
    });
    queue.addEventListener('focusin', event => focusCard(event.target.closest('article')));

    function updateProgress(data) {
      const count = data.pending_groups_count;
      const charges = data.pending_charges_count;
      const total = data.total_charges_count;
      hub.querySelectorAll('[data-ct-value]').forEach(el => { el.textContent = data[el.dataset.ctValue]; });
      find('[data-ct-unit="pending_groups_count"]').textContent = count === 1 ? 'estabelecimento' : 'estabelecimentos';
      find('[data-ct-unit="pending_charges_count"]').textContent = charges + (charges === 1 ? ' compra' : ' compras');
      find('[data-ct-unit="total_charges_count"]').textContent = total + (total === 1 ? ' compra organizada' : ' compras organizadas');
      find('[data-ct-unit="rules_count"]').textContent = data.rules_count === 1 ? 'regra ativa' : 'regras ativas';
      find('.ct-hero progress').value = data.categorized_pct;
      const status = find('[data-ct-status]');
      status.textContent = count ? 'Pendente' : 'Inbox Zero';
      status.classList.toggle('is-zero', !count);
      if (hub.dataset.owner === 'all') {
        badge.textContent = charges;
        badge.hidden = !charges;
      }
    }

    // O JSON traz o progresso do titular. Só a página inclui o badge do Lar,
    // a distribuição mensal e as regras com seus identificadores.
    async function refreshDetails(reconcileQueue) {
      if (refreshController) refreshController.abort();
      refreshController = new AbortController();
      const { signal } = refreshController;
      try {
        const response = await fetch(location.href, { signal, cache: 'no-store' });
        if (!response.ok) throw new Error();
        const page = new DOMParser().parseFromString(await response.text(), 'text/html');
        if (signal.aborted) return;
        const fresh = page.querySelector('[data-ct-hub]');
        if (!fresh) throw new Error();
        const freshBadge = page.querySelector('[data-ct-badge]');
        if (freshBadge) {
          badges.forEach(b => {
            b.textContent = freshBadge.textContent;
            b.hidden = freshBadge.hidden;
          });
        }
        find('[data-ct-categories]').textContent = fresh.querySelector('[data-ct-categories]').textContent;
        for (const id of ['#ct-overview', '#ct-rules']) {
          const panel = find(id);
          const updated = fresh.querySelector(id);
          // Preserve edições iniciadas enquanto a consulta estava em curso.
          for (const select of panel.querySelectorAll('select')) {
            if (select.selectedOptions[0]?.defaultSelected) continue;
            const field = updated.querySelector(`form[action="${select.form.getAttribute('action')}"] select`);
            if (field) field.value = select.value;
          }
          panel.replaceChildren(...updated.childNodes);
        }
        if (reconcileQueue) {
          const keep = new Set(selected().map(card => card.dataset.ids));
          const previous = focused && focused.dataset.ids;
          queue.replaceChildren(...fresh.querySelector('.ct-queue').children);
          cards().forEach(card => setChecked(card, keep.has(card.dataset.ids)));
          focusCard(cards().find(card => card.dataset.ids === previous));
          filterQueue();
        }
        find('[data-ct-stale]').hidden = true;
      } catch (error) {
        if (!signal.aborted) find('[data-ct-stale]').hidden = false;
      }
    }

    async function categorize(items, category, isBulk = false) {
      if (saving || !items.length || !category) return;
      saving = true;
      const ids = items.flatMap(card => card.dataset.ids.split(',').map(Number));
      const payload = {
        charge_ids: ids, category, owner: hub.dataset.owner,
        apply_to_merchant: alwaysRule.checked ? '1' : '0',
      };
      if (!isBulk) payload.pattern = items[0].dataset.pattern;
      const url = isBulk ? hub.dataset.bulkUrl : hub.dataset.triageUrl;
      worklist.setAttribute('aria-busy', 'true');
      bulk.querySelector('button').disabled = true;
      try {
        const response = await fetch(url, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-CSRFToken': getCsrfToken() },
          body: JSON.stringify(payload),
        });
        const data = await response.json();
        if (!response.ok || data.status !== 'ok') {
          notify(data.message || 'Não foi possível salvar a categoria.', true);
          return;
        }

        const previousCount = visible().indexOf(focused);
        const remainsPending = data.category === 'Outros';
        const removed = remainsPending ? [] : items;
        const label = isBulk ? data.message : '“' + data.pattern + '” → ' + data.category;
        notify(label + (data.rule_saved ? ' · Regra salva' : '') + (remainsPending ? ' · Continua em Pendentes' : ''));
        updateProgress(data);
        if (Element.prototype.animate && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
          await Promise.all(removed.filter(card => !card.hidden).map(card =>
            card.animate([{ opacity: 1 }, { opacity: 0, transform: 'translateX(-16px)' }],
              { duration: 180, easing: 'ease-out' }).finished.catch(() => {})
          ));
        }
        const restoreFocus = bulk.contains(document.activeElement) || removed.some(card => card.contains(document.activeElement));
        items.forEach(card => setChecked(card, false));
        removed.forEach(card => card.remove());
        if (!data.pending_groups_count) queue.replaceChildren();
        worklist.hidden = !data.pending_groups_count;
        zero.hidden = !worklist.hidden;
        if (isBulk) bulk.querySelector('select').value = '';
        const shown = visible();
        if (!queue.contains(focused)) focusCard(shown[Math.min(Math.max(0, previousCount), shown.length - 1)]);
        syncSelection();
        if (restoreFocus && !pending.hidden) {
          if (focused) focusCard(focused, true);
          else (zero.hidden ? search : zero).focus();
        }

        // Uma regra pode alcançar outras compras, inclusive parte de outro grupo.
        const mismatch = queue.childElementCount !== data.pending_groups_count ||
          cards().reduce((sum, card) => sum + card.dataset.ids.split(',').length, 0) !== data.pending_charges_count;
        const refresh = refreshDetails(mismatch);
        if (mismatch) await refresh;
      } catch (error) {
        notify('Não foi possível confirmar a alteração. Atualize a página para conferir.', true);
      } finally {
        saving = false;
        worklist.removeAttribute('aria-busy');
        bulk.querySelector('button').disabled = false;
      }
    }

    hub.addEventListener('click', event => {
      const tab = event.target.closest('[data-ct-tab], [data-ct-open-overview]');
      if (tab && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
        event.preventDefault();
        showTab(tab.matches('[data-ct-tab]') ? tab : find('#ct-tab-overview'));
        return;
      }
      const card = event.target.closest('.ct-triage-card');
      if (!card) return;
      focusCard(card);
      const suggestion = event.target.closest('[data-ct-suggestion]');
      if (suggestion) categorize([card], suggestion.dataset.ctSuggestion);
      if (event.target.closest('[data-ct-confirm]')) {
        const select = card.querySelector('select');
        if (select.reportValidity()) categorize([card], select.value);
      }
    });

    bulk.addEventListener('submit', event => {
      event.preventDefault();
      categorize(selected(), bulk.querySelector('select').value, true);
    });
    hub.addEventListener('submit', event => {
      const pattern = event.target.dataset.ctDelete;
      if (pattern && !window.confirm('Excluir a regra de “' + pattern + '”?')) event.preventDefault();
    });

    document.addEventListener('keydown', event => {
      if (pending.hidden || worklist.hidden || event.defaultPrevented || event.altKey || event.ctrlKey ||
          event.metaKey || event.isComposing || event.target.isContentEditable ||
          event.target.closest('input, select, textarea, [contenteditable], [role="dialog"]') ||
          document.querySelector('.p-modal-backdrop.is-open, .p-ai-drawer:not([hidden]), .p-bell-dropdown:not([hidden])')) return;
      const key = event.key.toLowerCase();
      if (!['j', 'k', ' ', '1', '2', '3', '4', '5', '6'].includes(key)) return;
      if (key === ' ' && event.target.closest('button, a')) return;
      const shown = visible();
      if (!shown.length) return;
      event.preventDefault();
      if (key === 'j' || key === 'k') {
        const next = shown.indexOf(focused) + (key === 'j' ? 1 : -1);
        focusCard(shown[Math.max(0, Math.min(next, shown.length - 1))], true);
      } else if (!event.repeat && focused && !saving) {
        if (key === ' ') {
          setChecked(focused, !checkbox(focused).checked);
          syncSelection();
        } else {
          const suggestion = focused.querySelectorAll('[data-ct-suggestion]')[Number(key) - 1];
          if (suggestion) categorize([focused], suggestion.dataset.ctSuggestion);
        }
      }
    });

    filterQueue();
  }

})();

// ---- Mobile-First Sub-Views, Touch Swipe Card Decks & Accordions ----
(function () {
  var mobMq = window.matchMedia ? window.matchMedia('(max-width: 899px)') : null;

  function isMobileViewport() {
    return mobMq ? mobMq.matches : window.innerWidth <= 899;
  }

  function applyMobTab(group, paneKey) {
    if (!group || !paneKey) return;
    document.querySelectorAll('[data-mob-tabs="' + group + '"] [data-mob-tab]').forEach(function (btn) {
      var active = btn.getAttribute('data-mob-tab') === paneKey;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    document.querySelectorAll('[data-mob-group="' + group + '"]').forEach(function (pane) {
      var keys = (pane.getAttribute('data-mob-pane') || '').split(/\s+/);
      pane.classList.toggle('mob-pane-active', keys.indexOf(paneKey) !== -1);
    });
  }

  window.larSwitchMobTab = function (group, paneKey) {
    applyMobTab(group, paneKey);
    if (isMobileViewport()) {
      var bar = document.querySelector('[data-mob-tabs="' + group + '"]');
      if (bar) {
        bar.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    }
  };

  function initMobileSegmentedViews() {
    document.querySelectorAll('[data-mob-tabs]').forEach(function (bar) {
      var group = bar.getAttribute('data-mob-tabs');
      var buttons = Array.prototype.slice.call(bar.querySelectorAll('[data-mob-tab]'));
      if (!group || !buttons.length) return;
      var initialBtn = buttons.find(function (b) { return b.classList.contains('is-active'); }) || buttons[0];
      applyMobTab(group, initialBtn.getAttribute('data-mob-tab'));
      buttons.forEach(function (btn) {
        btn.addEventListener('click', function () {
          applyMobTab(group, btn.getAttribute('data-mob-tab'));
        });
      });
    });
  }

  function initCardDeckSwipe() {
    document.querySelectorAll('[data-card-deck]').forEach(function (deck) {
      var stage = deck.querySelector('.cx-deck-stage') || deck.querySelector('.mx-card-deck') || deck;
      var startX = 0;
      var startY = 0;
      var tracking = false;
      stage.addEventListener('touchstart', function (ev) {
        if (!ev.touches || ev.touches.length !== 1) return;
        startX = ev.touches[0].clientX;
        startY = ev.touches[0].clientY;
        tracking = true;
      }, { passive: true });
      stage.addEventListener('touchend', function (ev) {
        if (!tracking || !ev.changedTouches || !ev.changedTouches.length) return;
        tracking = false;
        var dx = ev.changedTouches[0].clientX - startX;
        var dy = ev.changedTouches[0].clientY - startY;
        if (Math.abs(dx) > 42 && Math.abs(dx) > Math.abs(dy) * 1.2) {
          var targetBtn = deck.querySelector(dx < 0 ? '[data-deck-next]' : '[data-deck-prev]');
          if (targetBtn) targetBtn.click();
        }
      }, { passive: true });
    });
  }

  function initPullToRefresh() {
    var ptr = document.getElementById('lar-ptr');
    if (!ptr) return;
    var label = ptr.querySelector('.p-ptr-label');
    var threshold = 68;
    var start = null;
    var overlays = '.p-modal-backdrop.is-open, #lar-assistant-drawer:not([hidden]), ' +
      '.fx-drawer-backdrop:not([hidden]), #lar-sync-dropdown:not([hidden])';

    function canPull() {
      return isMobileViewport() && window.scrollY <= 1 && !document.querySelector(overlays);
    }

    function reset() {
      start = null;
      document.removeEventListener('touchmove', onMove);
      ptr.classList.remove('is-pulling', 'is-ready', 'is-refreshing');
      ptr.setAttribute('aria-hidden', 'true');
      ptr.style.removeProperty('--ptr-rot');
      ptr.style.removeProperty('--ptr-shift');
      label.textContent = 'Puxe para atualizar';
    }

    function onStart(ev) {
      if (start) reset();
      if (ev.touches.length !== 1 || ptr.classList.contains('is-refreshing') || !canPull()) return;
      for (var el = ev.target; el && el !== document.scrollingElement; el = el.parentElement) {
        if (el.scrollTop > 0) return;
      }
      start = ev.touches[0];
      document.addEventListener('touchmove', onMove, { passive: false });
    }

    function onMove(ev) {
      if (ev.touches.length !== 1 || !canPull()) return reset();
      var dx = ev.touches[0].clientX - start.clientX;
      var dy = ev.touches[0].clientY - start.clientY;
      if (dy <= 0 || Math.abs(dx) > Math.abs(dy)) return reset();
      if (ev.cancelable) ev.preventDefault();

      // O deslocamento perde força conforme o dedo se afasta do topo.
      var distance = dy / (1 + dy / 160);
      var ready = distance >= threshold;
      ptr.style.setProperty('--ptr-rot', (distance / threshold * 360) + 'deg');
      ptr.style.setProperty('--ptr-shift', (distance * 0.25) + 'px');
      ptr.setAttribute('aria-hidden', 'false');
      ptr.classList.add('is-pulling');
      if (ptr.classList.contains('is-ready') !== ready) {
        ptr.classList.toggle('is-ready', ready);
        label.textContent = ready ? 'Solte para atualizar' : 'Puxe para atualizar';
      }
    }

    function onEnd(ev) {
      if (!start) return;
      if (ev.touches.length || !ptr.classList.contains('is-ready') || !canPull()) return reset();
      start = null;
      document.removeEventListener('touchmove', onMove);
      ptr.classList.remove('is-pulling', 'is-ready');
      ptr.classList.add('is-refreshing');
      ptr.style.removeProperty('--ptr-shift');
      label.textContent = 'Atualizando...';
      window.setTimeout(function () {
        try { window.location.reload(); } catch (err) { reset(); }
      }, 150);
    }

    document.addEventListener('touchstart', onStart, { passive: true });
    document.addEventListener('touchend', onEnd, { passive: true });
    document.addEventListener('touchcancel', function () {
      if (start) reset();
    }, { passive: true });
  }

  function initMobileAccordions() {
    document.querySelectorAll('[data-mob-accordion]').forEach(function (card) {
      var trigger = card.querySelector('[data-mob-acc-trigger]');
      if (!trigger) return;
      trigger.setAttribute('aria-expanded', card.classList.contains('is-open') ? 'true' : 'false');
      trigger.addEventListener('click', function (ev) {
        if (!isMobileViewport()) return;
        if (ev.target.closest('a, button:not([data-mob-acc-trigger])')) return;
        var open = card.classList.toggle('is-open');
        trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    });
  }

  function initLimitTabs() {
    document.querySelectorAll('[data-lm-tabs]').forEach(function (bar) {
      var group = bar.getAttribute('data-lm-tabs');
      var buttons = Array.prototype.slice.call(bar.querySelectorAll('[data-lm-tab]'));
      if (!group || !buttons.length) return;
      function apply(paneKey) {
        buttons.forEach(function (btn) {
          var active = btn.getAttribute('data-lm-tab') === paneKey;
          btn.classList.toggle('is-active', active);
          btn.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        document.querySelectorAll('[data-lm-group="' + group + '"]').forEach(function (pane) {
          pane.classList.toggle('is-active', pane.getAttribute('data-lm-pane') === paneKey);
        });
      }
      var initialBtn = buttons.find(function (b) { return b.classList.contains('is-active'); }) || buttons[0];
      apply(initialBtn.getAttribute('data-lm-tab'));
      buttons.forEach(function (btn) {
        btn.addEventListener('click', function () {
          apply(btn.getAttribute('data-lm-tab'));
        });
      });
    });
  }

  function initBankBalancesModal() {
    var modal = document.getElementById('bank-balances-modal');
    if (!modal) return;
    var eyeBtn = document.getElementById('lar-bal-privacy');
    var refreshBtn = document.getElementById('lar-bal-refresh');
    var updatedEl = document.getElementById('lar-bal-updated');
    var errorEl = modal.querySelector('[data-bal-error]');
    var totalEl = modal.querySelector('[data-bal-total]');
    var countEl = modal.querySelector('[data-bal-count]');
    var heroLabelEl = modal.querySelector('[data-bal-hero-label]');
    var listEl = modal.querySelector('[data-bal-list]');
    var activeOwner = 'all';
    var privacyOn = false;
    try { privacyOn = localStorage.getItem('lar_bal_privacy') === '1'; } catch (err) {}

    function formatCount(n) {
      return n === 1 ? '1 conta' : (n + ' contas');
    }

    function applyPrivacy() {
      if (eyeBtn) {
        eyeBtn.setAttribute('aria-pressed', privacyOn ? 'true' : 'false');
        eyeBtn.setAttribute('aria-label', privacyOn ? 'Mostrar saldos' : 'Ocultar saldos');
        eyeBtn.setAttribute('title', privacyOn ? 'Mostrar saldos' : 'Ocultar saldos');
      }
      modal.classList.toggle('is-private', privacyOn);
      modal.querySelectorAll('[data-bal-money]').forEach(function (el) {
        if (privacyOn) {
          if (!el.dataset.realText) el.dataset.realText = el.textContent.trim();
          el.textContent = 'R$ ••••';
        } else if (el.dataset.realText) {
          el.textContent = el.dataset.realText;
        }
      });
    }

    function applyFilter(ownerKey) {
      activeOwner = ownerKey || 'all';
      modal.querySelectorAll('[data-bal-filter]').forEach(function (btn) {
        btn.classList.toggle('is-on', btn.getAttribute('data-bal-filter') === activeOwner);
      });
      modal.querySelectorAll('.p-bal-row').forEach(function (row) {
        var match = activeOwner === 'all' || row.getAttribute('data-bal-owner') === activeOwner;
        row.hidden = !match;
      });
      if (totalEl) {
        var nextText = totalEl.getAttribute('data-total-' + activeOwner) || totalEl.getAttribute('data-total-all') || '—';
        var isNeg = totalEl.getAttribute('data-neg-' + activeOwner) === '1';
        var nextCount = parseInt(totalEl.getAttribute('data-count-' + activeOwner) || totalEl.getAttribute('data-count-all') || '0', 10);
        totalEl.dataset.realText = nextText;
        totalEl.textContent = privacyOn ? 'R$ ••••' : nextText;
        totalEl.classList.toggle('is-neg', isNeg);
        if (countEl && !isNaN(nextCount)) countEl.textContent = formatCount(nextCount);
      }
      if (heroLabelEl) {
        if (activeOwner === 'self') heroLabelEl.textContent = 'Em dinheiro · Eu';
        else if (activeOwner === 'spouse') heroLabelEl.textContent = 'Em dinheiro · Esposa';
        else heroLabelEl.textContent = 'Total em dinheiro';
      }
    }

    function bindFilterButtons() {
      modal.querySelectorAll('[data-bal-filter]').forEach(function (btn) {
        btn.onclick = function () { applyFilter(btn.getAttribute('data-bal-filter')); };
      });
      modal.querySelectorAll('[data-bal-owner-jump]').forEach(function (chip) {
        chip.onclick = function () {
          var key = chip.getAttribute('data-bal-owner-jump');
          applyFilter(activeOwner === key ? 'all' : key);
        };
      });
    }

    function renderSummary(summary) {
      if (!summary) return;
      if (updatedEl) {
        updatedEl.textContent = summary.last_updated_label
          ? 'Atualizado em ' + summary.last_updated_label
          : (summary.accounts_count ? 'Aguardando primeira sincronização' : 'Nenhuma conta bancária conectada');
      }
      if (totalEl) {
        totalEl.setAttribute('data-total-all', summary.total_balance_fmt || '—');
        totalEl.setAttribute('data-neg-all', summary.is_negative ? '1' : '0');
        totalEl.setAttribute('data-count-all', String(summary.accounts_count || 0));
        (summary.by_owner || []).forEach(function (b) {
          totalEl.setAttribute('data-total-' + b.owner_key, b.total_balance_fmt || '—');
          totalEl.setAttribute('data-neg-' + b.owner_key, b.is_negative ? '1' : '0');
          totalEl.setAttribute('data-count-' + b.owner_key, String(b.accounts_count || 0));
          var chipVal = modal.querySelector('[data-owner-chip-val="' + b.owner_key + '"]');
          if (chipVal) {
            chipVal.dataset.realText = b.total_balance_fmt || '—';
            chipVal.textContent = privacyOn ? 'R$ ••••' : (b.total_balance_fmt || '—');
            chipVal.classList.toggle('is-neg', !!b.is_negative);
          }
        });
      }
      if (listEl && Array.isArray(summary.accounts) && summary.accounts.length) {
        listEl.innerHTML = '';
        summary.accounts.forEach(function (acc) {
          var row = document.createElement('div');
          row.className = 'p-bal-row';
          row.setAttribute('data-bal-owner', acc.owner_key || 'self');

          var badge = document.createElement('span');
          badge.className = 'p-bal-badge';
          badge.setAttribute('aria-hidden', 'true');
          badge.textContent = acc.abbr || 'CT';

          var info = document.createElement('div');
          info.className = 'p-bal-info';
          var name = document.createElement('div');
          name.className = 'p-bal-name';
          name.textContent = acc.bank_name || 'Conta';
          var meta = document.createElement('div');
          meta.className = 'p-bal-meta';
          meta.textContent = (acc.subtype_label || 'Conta corrente') + ' · ' + (acc.owner_label || '');
          info.appendChild(name);
          info.appendChild(meta);

          var val = document.createElement('div');
          val.className = 'p-bal-val num' + (acc.is_negative ? ' is-neg' : (acc.balance === null ? ' is-empty' : ''));
          val.setAttribute('data-bal-money', '');
          val.dataset.realText = acc.balance_fmt || '—';
          val.textContent = privacyOn ? 'R$ ••••' : (acc.balance_fmt || '—');

          row.appendChild(badge);
          row.appendChild(info);
          row.appendChild(val);
          listEl.appendChild(row);
        });
      }
      applyFilter(activeOwner);
      applyPrivacy();
    }

    if (eyeBtn) {
      eyeBtn.addEventListener('click', function () {
        privacyOn = !privacyOn;
        try { localStorage.setItem('lar_bal_privacy', privacyOn ? '1' : '0'); } catch (err) {}
        applyPrivacy();
      });
    }

    if (refreshBtn) {
      refreshBtn.addEventListener('click', function () {
        var url = modal.getAttribute('data-sync-url');
        if (!url) return;
        var labelSpan = refreshBtn.querySelector('span');
        var origLabel = labelSpan ? labelSpan.textContent : 'Atualizar saldos';
        refreshBtn.disabled = true;
        refreshBtn.classList.add('is-loading');
        if (labelSpan) labelSpan.textContent = 'Atualizando…';
        if (errorEl) { errorEl.hidden = true; errorEl.textContent = ''; }

        var csrf = (document.querySelector('meta[name="csrf-token"]') || {}).content || '';
        fetch(url, {
          method: 'POST',
          headers: {
            'X-CSRFToken': csrf,
            'Accept': 'application/json',
          },
          credentials: 'same-origin',
        })
          .then(function (resp) {
            return resp.json().then(function (data) { return { status: resp.status, data: data }; });
          })
          .then(function (res) {
            if (res.data && res.data.summary) renderSummary(res.data.summary);
            if (!res.data || !res.data.ok) {
              var msg = (res.data && res.data.errors && res.data.errors.length)
                ? res.data.errors.join(' · ')
                : 'Não foi possível atualizar os saldos agora.';
              if (errorEl) { errorEl.textContent = msg; errorEl.hidden = false; }
            }
          })
          .catch(function () {
            if (errorEl) { errorEl.textContent = 'Sem conexão com o servidor.'; errorEl.hidden = false; }
          })
          .finally(function () {
            refreshBtn.disabled = false;
            refreshBtn.classList.remove('is-loading');
            if (labelSpan) labelSpan.textContent = origLabel;
          });
      });
    }

    bindFilterButtons();
    applyPrivacy();
  }

  function initMobileViews() {
    initMobileSegmentedViews();
    initLimitTabs();
    initCardDeckSwipe();
    initMobileAccordions();
    initPullToRefresh();
    initBankBalancesModal();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initMobileViews);
  } else {
    initMobileViews();
  }
})();
