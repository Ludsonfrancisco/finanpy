(function () {
  'use strict';

  function getCsrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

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

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () {
      initMobileSegmentedViews();
      initLimitTabs();
      initCardDeckSwipe();
      initMobileAccordions();
    });
  } else {
    initMobileSegmentedViews();
    initLimitTabs();
    initCardDeckSwipe();
    initMobileAccordions();
  }
})();
