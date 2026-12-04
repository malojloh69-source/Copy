const $ = (id) => document.getElementById(id);
const telegram = window.Telegram?.WebApp;
let token = '';
const MANUAL = ':manual';
const effortLabels = {
  none: 'Без размышления',
  minimal: 'Минимальный',
  low: 'Низкий',
  medium: 'Средний',
  high: 'Высокий',
  xhigh: 'Очень высокий',
  max: 'Максимальный',
};
let models = new Map();
let allEfforts = [];
let step = 1;
let working = false;
let configured = false;
let activePoll = 0;
let reference = null;
let referenceCheck = 0;

telegram?.ready();
telegram?.expand();

function showStep(next) {
  step = next;
  ['login', 'provider', 'project'].forEach((name, index) => {
    const current = index + 1 === next;
    $(name + '-panel').hidden = !current;
    const item = $('step-' + (index + 1));
    if (current) item.setAttribute('aria-current', 'step');
    else item.removeAttribute('aria-current');
  });
  $('logout').hidden = next < 2;
  $('back-to-project').hidden = !configured;
  if (next !== 3) $('result-panel').hidden = true;
}

function status(message, error = false) {
  $('status').hidden = !message;
  $('status').textContent = message;
  $('status').classList.toggle('error', error);
}

function setWorking(value) {
  working = value;
  $('generate').disabled = value;
  $('settings').disabled = value;
  $('generate').textContent = value ? 'Собираю проект…' : 'Собрать проект';
}

function clearSession() {
  token = '';
  configured = false;
  activePoll += 1;
  $('setup-code').value = '';
  $('setup-code-row').hidden = true;
  $('key').value = '';
  $('manual-model').value = '';
  $('model').value = '';
  $('model-list-status').hidden = true;
  $('check-reference').disabled = true;
  clearReference();
  models.clear();
  renderModelOptions();
  $('project-form').reset();
  $('download').removeAttribute('href');
  $('download').hidden = true;
  setWorking(false);
  showStep(1);
}

async function api(path, method = 'GET', body) {
  const headers = {};
  if (token) headers.Authorization = 'Bearer ' + token;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api' + path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
    cache: 'no-store', credentials: 'omit',
  });
  if (response.status === 204) return null;
  let data;
  try { data = await response.json(); } catch { data = {}; }
  if (!response.ok) {
    if (response.status === 401 && path !== '/login') clearSession();
    const message = typeof data.detail === 'string' ? data.detail : data.detail?.message;
    const error = new Error(message || 'Ошибка сервера. Попробуй ещё раз.');
    error.code = data.detail?.code;
    throw error;
  }
  return data;
}

$('login').addEventListener('click', async () => {
  $('login').disabled = true;
  status('');
  try {
    const result = await api('/login', 'POST', {
      init_data: telegram.initData,
      setup_code: $('setup-code').value.trim(),
    });
    token = result.token;
    $('setup-code').value = '';
    $('setup-code-row').hidden = true;
    allEfforts = result.efforts;
    $('account').textContent = result.account;
    $('check-reference').disabled = !result.telegram_session_configured;
    $('telegram-session-hint').textContent = result.telegram_session_configured
      ? 'Ищу бота по ссылке или @username из задачи через сессию твоего аккаунта.'
      : 'Для проверки ботов настрой личную сессию Telegram в переменных Bothost.';
    renderModelOptions();
    showStep(2);
  } catch (error) {
    if (error.code === 'owner_setup_required') {
      $('setup-code-row').hidden = false;
      $('setup-code').focus();
    }
    status(error.message, error.code !== 'owner_setup_required');
  } finally {
    $('login').disabled = false;
  }
});

$('logout').addEventListener('click', async () => {
  $('logout').disabled = true;
  try {
    await api('/logout', 'POST');
    clearSession();
    status('Сессия закрыта.');
  } catch (error) {
    status(error.message, true);
  } finally {
    $('logout').disabled = false;
  }
});

function option(value, label) {
  const entry = document.createElement('option');
  entry.value = value;
  entry.textContent = label;
  return entry;
}

function chosenModel() {
  const value = $('model').value;
  return value === MANUAL ? $('manual-model').value.trim() : value;
}

function renderEfforts() {
  const model = chosenModel();
  const manual = $('model').value === MANUAL;
  $('manual-model-row').hidden = !manual;
  $('manual-model').required = manual;
  const choices = model ? (models.get(model) ?? allEfforts) : [];
  const retained = $('effort').value;
  $('effort').replaceChildren(
    option('', 'По умолчанию'),
    ...choices.map((effort) => option(effort, effortLabels[effort] || effort)),
  );
  $('effort').value = choices.includes(retained) ? retained : '';
  const hint = $('effort-hint');
  hint.hidden = !model || (models.has(model) && choices.length > 0 && choices.length < allEfforts.length);
  hint.textContent = choices.length
    ? 'OpenAI проверит, поддерживает ли модель выбранный уровень.'
    : 'Для этой модели используется её стандартный режим.';
}

function renderModelOptions(select = '', useFirst = false) {
  $('model').replaceChildren(
    option('', 'Выбери модель'),
    ...Array.from(models.keys(), (model) => option(model, model)),
    option(MANUAL, 'Ввести ID вручную'),
  );
  if (select && models.has(select)) {
    $('model').value = select;
  } else if (select) {
    $('model').value = MANUAL;
    $('manual-model').value = select;
  } else {
    $('model').value = useFirst ? (models.keys().next().value || MANUAL) : '';
  }
  renderEfforts();
}

$('model').addEventListener('change', renderEfforts);
$('manual-model').addEventListener('input', renderEfforts);

$('load-models').addEventListener('click', async () => {
  const button = $('load-models');
  const note = $('model-list-status');
  button.disabled = true;
  note.hidden = false;
  note.classList.remove('error');
  note.textContent = 'Получаю модели OpenAI…';
  const login = token;
  try {
    const result = await api('/openai/models', 'POST', {key: $('key').value.trim()});
    if (login !== token) return;
    const selected = chosenModel();
    models = new Map(result.models.map(({id, efforts}) => [id, efforts]));
    renderModelOptions(selected, true);
    note.textContent = models.size
      ? 'Список получен из OpenAI.'
      : 'OpenAI вернул пустой список. Можно ввести ID модели вручную.';
  } catch (error) {
    if (login !== token) return;
    note.classList.add('error');
    note.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

$('openai-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  status('');
  const login = token;
  try {
    const result = await api('/openai/settings', 'PUT', {
      model: chosenModel(),
      effort: $('effort').value,
      key: $('key').value.trim(),
    });
    if (login !== token) return;
    $('key').value = '';
    configured = true;
    $('active-model').textContent = result.effort
      ? result.model + ' · ' + (effortLabels[result.effort] || result.effort)
      : result.model;
    showStep(3);
  } catch (error) {
    status(error.message, true);
  } finally {
    button.disabled = false;
  }
});

$('settings').addEventListener('click', () => {
  if (working) return;
  status('');
  showStep(2);
});

$('back-to-project').addEventListener('click', () => {
  $('key').value = '';
  status('');
  showStep(3);
});

function referenceStatus(message, failed = false) {
  const output = $('reference-status');
  output.hidden = !message;
  output.textContent = message;
  output.classList.toggle('error', failed);
}

function clearReference() {
  reference = null;
  referenceCheck += 1;
  $('reference-preview').hidden = true;
  $('reference-replies').replaceChildren();
  referenceStatus('');
}

function renderReference(result) {
  reference = result;
  $('reference-name').textContent = result.name + ' · @' + result.username;
  $('reference-about').textContent = result.about;
  $('reference-about').hidden = !result.about;
  $('reference-commands').textContent = result.commands.map((command) => '/' + command).join(' · ');
  $('reference-commands').hidden = result.commands.length === 0;
  $('open-reference-chat').href = result.chat_url;
  const link = $('open-reference-app');
  link.hidden = !result.mini_app;
  if (result.mini_app) {
    link.href = result.mini_app.url;
    link.textContent = 'Открыть Mini App · ' + result.mini_app.title;
  } else {
    link.removeAttribute('href');
  }
  $('send-reference-start').disabled = false;
  $('reference-preview').hidden = false;
}

$('check-reference').addEventListener('click', async () => {
  clearReference();
  const check = referenceCheck;
  const login = token;
  const button = $('check-reference');
  button.disabled = true;
  referenceStatus('Проверяю через Telegram…');
  try {
    const result = await api('/telegram/reference', 'POST', {
      target: $('target').value.trim(), task: $('task').value.trim(),
    });
    if (login !== token || check !== referenceCheck) return;
    referenceStatus('');
    renderReference(result);
  } catch (error) {
    if (login === token && check === referenceCheck) referenceStatus(error.message, true);
  } finally {
    if (login === token) button.disabled = false;
  }
});

$('target').addEventListener('input', clearReference);

for (const name of ['open-reference-chat', 'open-reference-app']) {
  $(name).addEventListener('click', (event) => {
    if (typeof telegram?.openTelegramLink !== 'function') return;
    try {
      telegram.openTelegramLink($(name).href);
      event.preventDefault();
    } catch {
      // The link also opens in browsers that do not support Telegram WebApp actions.
    }
  });
}

$('send-reference-start').addEventListener('click', async () => {
  const selected = reference;
  if (!selected) return;
  const button = $('send-reference-start');
  button.disabled = true;
  referenceStatus('Жду новые ответы от @' + selected.username + '…');
  try {
    const result = await api('/telegram/reference/start', 'POST', {reference_id: selected.id});
    if (reference !== selected) return;
    const replies = $('reference-replies');
    replies.replaceChildren();
    for (const reply of result.replies) {
      const item = document.createElement('div');
      item.className = 'reply';
      const message = document.createElement('p');
      message.textContent = reply.text;
      item.append(message);
      if (reply.buttons.length) {
        const buttons = document.createElement('p');
        buttons.className = 'hint';
        buttons.textContent = reply.buttons.join(' · ');
        item.append(buttons);
      }
      replies.append(item);
    }
    referenceStatus(result.replies.length ? 'Показаны новые ответы бота.' : 'Бот пока не ответил. Проверь чат в Telegram.');
  } catch (error) {
    if (reference === selected) referenceStatus(error.message, true);
  }
});

function renderProject(project) {
  const details = $('run-details');
  details.replaceChildren();
  details.hidden = !project.actual_model;
  if (project.actual_model) {
    const rows = [
      ['Модель в ответе OpenAI', project.actual_model],
      ['Запрошенная модель', project.requested_model !== project.actual_model ? project.requested_model : ''],
      ['Уровень в запросе', project.requested_effort],
      ['Уровень в ответе OpenAI', project.reported_effort],
    ];
    for (const [label, value] of rows) {
      if (!value) continue;
      const term = document.createElement('dt');
      const description = document.createElement('dd');
      term.textContent = label;
      description.textContent = value;
      details.append(term, description);
    }
  }
  $('summary').textContent = project.summary;
  $('files').replaceChildren(...project.files.map((file) => {
    const entry = document.createElement('li');
    entry.textContent = file;
    return entry;
  }));
  $('files').hidden = project.files.length === 0;
  if (project.download) $('download').href = project.download;
  else $('download').removeAttribute('href');
  $('download').hidden = !project.download;
  $('result-title').textContent = project.download ? 'Проект готов' : 'Результат';
  $('result-panel').hidden = false;
  $('result-panel').focus();
}

async function pollProject(id, poll) {
  let recoveries = 0;
  while (poll === activePoll) {
    let project;
    try {
      project = await api('/projects/' + id);
      recoveries = 0;
    } catch (error) {
      if (!(error instanceof TypeError) || !token || ++recoveries > 5) throw error;
      await new Promise((resolve) => setTimeout(resolve, 2200));
      continue;
    }
    if (poll !== activePoll) return;
    if (project.stage === 'error') throw new Error(project.summary);
    if (project.stage === 'done') {
      status('');
      renderProject(project);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
}

$('project-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (working) return;
  const poll = ++activePoll;
  setWorking(true);
  $('result-panel').hidden = true;
  status('Генерирую файлы. Время зависит от модели и уровня размышления.');
  try {
    const fields = Object.fromEntries(new FormData(event.currentTarget));
    const {id} = await api('/projects', 'POST', fields);
    await pollProject(id, poll);
  } catch (error) {
    if (poll === activePoll || step === 1) status(error.message, true);
  } finally {
    if (poll === activePoll) setWorking(false);
  }
});

$('download').addEventListener('click', (event) => {
  if (telegram?.isVersionAtLeast('8.0') && typeof telegram.downloadFile === 'function') {
    try {
      telegram.downloadFile({url: $('download').href, file_name: 'project.zip'});
      event.preventDefault();
    } catch {
      // The standard link handles older or unsupported clients.
    }
  }
});

if (!telegram?.initData) {
  $('login').disabled = true;
  $('outside-telegram').hidden = false;
}
