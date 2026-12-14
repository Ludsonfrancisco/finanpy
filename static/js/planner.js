(function () {
  'use strict';

  function getCsrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  // Modal controls
  function openModal(id) {
    var el = document.getElementById(id);
    if (!el) return;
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
      openModal(opener.getAttribute('data-open-modal'));
      return;
    }
    if (ev.target.closest('[data-close-modal]') || ev.target.classList.contains('p-modal-backdrop')) {
      closeAllModals();
    }
  });

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') {
      closeAllModals();
    }
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === 'j') {
      ev.preventDefault();
      openModal('assistant-preview-modal');
    }
  });

  // Dynamic fields inside "+ Novo lançamento" modal
  function syncFormFields() {
    var dir = document.getElementById('id_direction');
    var debtType = document.getElementById('id_debt_type');
    var pctWrap = document.getElementById('field-percentage-wrap');
    var amountWrap = document.getElementById('field-amount-wrap');
    var instWrap = document.getElementById('field-installments-wrap');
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
  }

  var dirEl = document.getElementById('id_direction');
  var debtEl = document.getElementById('id_debt_type');
  if (dirEl) dirEl.addEventListener('change', syncFormFields);
  if (debtEl) debtEl.addEventListener('change', syncFormFields);
  syncFormFields();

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
        if (remEl) remEl.textContent = data.remaining_total_fmt;
        if (paidEl) paidEl.textContent = 'R$ ' + data.paid_total_fmt;
        if (pctEl) pctEl.textContent = data.paid_pct + '% quitado';
        if (barEl) barEl.style.width = data.paid_pct + '%';
        if (openEl) {
          openEl.textContent =
            data.open_count === 1 ? '1 conta aberta' : data.open_count + ' contas abertas';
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
})();
