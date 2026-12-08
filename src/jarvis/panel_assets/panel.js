const byId = (id) => document.getElementById(id);
const active = new Set(["queued", "assigned", "running", "cancel_requested"]);
const taskLabels = {
  queued: "В очереди",
  assigned: "Назначена",
  running: "В работе",
  cancel_requested: "Запрошена отмена",
  succeeded: "Завершена",
  failed: "Ошибка",
  cancelled: "Отменена",
  interrupted: "Прервана",
};
const turnLabels = {
  queued: "В очереди",
  processing: "Обработка",
  completed: "Готово",
  failed: "Ошибка",
};
const displayDate = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium",
  timeStyle: "short",
});
const state = {
  connection: null,
  tasks: [],
  revision: 0,
  view: "tasks",
  filter: "all",
  selected: null,
  taskDraft: null,
  detailKey: null,
  session: null,
  turnDraft: null,
  turns: new Map(),
  audioUrls: new Set(),
};

class ApiError extends Error {
  constructor(status) {
    super("Jarvis API request failed");
    this.status = status;
  }
}

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function notice(id, text = "", error = false) {
  const node = byId(id);
  node.textContent = text;
  node.dataset.error = String(error);
}

function setConnection(label, phase) {
  const node = byId("connection-state");
  node.dataset.state = phase;
  node.textContent = label;
}

function describeError(error, fallback) {
  if (error.status === 409) return "Данные изменились. Обновите состояние и повторите действие.";
  if (error.status === 413 || error.status === 415 || error.status === 422) {
    return "Проверьте введённые данные и формат файла.";
  }
  if (!error.status) return "Нет ответа от Jarvis. Проверьте связь и повторите действие.";
  return fallback;
}

function showView(view) {
  state.view = view;
  byId("tasks-tab").setAttribute("aria-pressed", String(view === "tasks"));
  byId("dialogue-tab").setAttribute("aria-pressed", String(view === "dialogue"));
  byId("tasks-view").hidden = !state.connection || view !== "tasks";
  byId("dialogue-view").hidden = !state.connection || view !== "dialogue";
}

function resetDialogue() {
  state.session = null;
  state.turnDraft = null;
  state.turns.clear();
  for (const url of state.audioUrls) URL.revokeObjectURL(url);
  state.audioUrls.clear();
  byId("session-form").reset();
  byId("turn-form").reset();
  byId("turns").replaceChildren();
  byId("turns").hidden = true;
  byId("session-form").hidden = false;
  byId("turn-form").hidden = true;
  byId("new-session").hidden = true;
  byId("start-session").disabled = false;
  byId("send-text").disabled = false;
  byId("send-wav").disabled = false;
  notice("dialogue-notice");
}

function disconnect(message = "", showFocus = true) {
  const prior = state.connection;
  state.connection = null;
  if (prior) {
    prior.token = "";
    prior.controller.abort();
  }
  state.tasks = [];
  state.taskDraft = null;
  state.selected = null;
  state.detailKey = null;
  state.filter = "all";
  byId("task-form").reset();
  byId("create-task").disabled = false;
  byId("task-list").replaceChildren();
  byId("all-count").textContent = "0";
  byId("active-count").textContent = "0";
  for (const id of ["detail-heading", "detail-status", "detail-prompt", "task-facts", "report"]) {
    byId(id).replaceChildren();
  }
  for (const id of ["queue-notice", "task-notice", "detail-notice"]) notice(id);
  resetDialogue();
  byId("token").value = "";
  byId("navigation").hidden = true;
  byId("disconnect").hidden = true;
  byId("connect-view").hidden = false;
  byId("connect-button").disabled = false;
  showView("tasks");
  setConnection("Не подключено", "disconnected");
  notice("connect-notice", message, Boolean(message));
  if (showFocus) byId("token").focus();
}

async function api(connection, path, options = {}, audio = false) {
  if (state.connection !== connection) throw new ApiError(0);
  const response = await fetch(`/api/v1${path}`, {
    ...options,
    mode: "same-origin",
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    signal: AbortSignal.any([connection.controller.signal, AbortSignal.timeout(12000)]),
    headers: { ...options.headers, Authorization: `Bearer ${connection.token}` },
  });
  if (response.status === 401 && state.connection === connection) {
    disconnect("Токен отклонён. Введите действующий токен устройства.");
  }
  if (!response.ok) throw new ApiError(response.status);
  if (audio) {
    if (!response.headers.get("content-type")?.startsWith("audio/wav")) throw new ApiError(415);
    return response.blob();
  }
  return response.json();
}

function postJson(body, key) {
  return {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(key ? { "Idempotency-Key": key } : {}),
    },
    body: JSON.stringify(body),
  };
}

function formatDate(value) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? displayDate.format(date) : "—";
}

function badge(status, labels = taskLabels) {
  const node = element("span", labels[status] ?? "Неизвестный статус", "badge");
  node.dataset.status = status;
  return node;
}

function setFilter(name) {
  state.filter = name;
  renderTaskList();
}

function renderTaskList() {
  const focused = document.activeElement?.dataset.task;
  const subset = state.tasks.filter((task) => state.filter === "all" || active.has(task.status));
  byId("filter-all").setAttribute("aria-pressed", String(state.filter === "all"));
  byId("filter-active").setAttribute("aria-pressed", String(state.filter === "active"));
  byId("all-count").textContent = state.tasks.length;
  byId("active-count").textContent = state.tasks.filter((task) => active.has(task.status)).length;
  const rows = subset.map((task) => {
    const item = element("li");
    const button = element("button", null, "task-row");
    button.type = "button";
    button.dataset.task = task.id;
    button.setAttribute("aria-current", String(state.selected === task.id));
    button.addEventListener("click", () => openTask(task.id));
    const header = element("span", null, "row-head");
    header.append(element("span", task.project_id, "row-project"), badge(task.status));
    const timestamp = element("time", formatDate(task.updated_at), "row-date");
    timestamp.dateTime = task.updated_at;
    button.append(header, element("span", task.prompt, "row-prompt"), timestamp);
    item.append(button);
    return item;
  });
  if (!rows.length) {
    rows.push(element("li", state.filter === "active" ? "Нет активных задач" : "Задач пока нет", "empty"));
  }
  byId("task-list").replaceChildren(...rows);
  if (focused) {
    rows.find((row) => row.firstElementChild?.dataset.task === focused)
      ?.firstElementChild.focus({ preventScroll: true });
  }
}

function sortTasks(tasks) {
  return [...tasks].sort((left, right) => new Date(right.updated_at) - new Date(left.updated_at));
}

function setTasks(tasks) {
  const sorted = sortTasks(tasks);
  const unchanged = sorted.length === state.tasks.length && sorted.every((task, i) => (
    task.id === state.tasks[i].id && task.updated_at === state.tasks[i].updated_at
  ));
  state.tasks = sorted;
  if (!unchanged) renderTaskList();
  if (state.selected) renderDetail();
}

async function refreshTasks(connection, announce = false) {
  const revision = ++state.revision;
  byId("refresh").disabled = true;
  try {
    const tasks = await api(connection, "/tasks");
    if (!Array.isArray(tasks)) throw new ApiError(500);
    if (state.connection !== connection || revision !== state.revision) return;
    setTasks(tasks);
    setConnection("Подключено", "online");
    notice("queue-notice", announce ? "Список обновлён." : "");
  } catch (error) {
    if (state.connection !== connection || revision !== state.revision) return;
    setConnection("Нет связи", "offline");
    notice("queue-notice", describeError(error, "Не удалось обновить задачи."), true);
  } finally {
    if (state.connection === connection && revision === state.revision) {
      byId("refresh").disabled = false;
    }
  }
}

byId("connect-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (state.connection) return;
  const token = byId("token").value.trim();
  byId("token").value = "";
  if (!token) return;
  if (!/^[!-~]+$/.test(token)) {
    notice("connect-notice", "Токен должен состоять из видимых символов ASCII.", true);
    byId("token").focus();
    return;
  }
  const connection = { token, controller: new AbortController() };
  state.connection = connection;
  byId("connect-button").disabled = true;
  notice("connect-notice");
  setConnection("Проверка токена", "checking");
  try {
    const tasks = await api(connection, "/tasks");
    if (!Array.isArray(tasks)) throw new ApiError(500);
    if (state.connection !== connection) return;
    byId("navigation").hidden = false;
    byId("disconnect").hidden = false;
    byId("connect-view").hidden = true;
    byId("connect-button").disabled = false;
    setTasks(tasks);
    renderTaskList();
    showView("tasks");
    showComposer(false);
    setConnection("Подключено", "online");
    byId("new-task").focus();
  } catch (error) {
    if (state.connection === connection) {
      disconnect(describeError(error, "Не удалось подключиться к Jarvis."));
    }
  }
});

function showComposer(focus = true) {
  state.selected = null;
  state.detailKey = null;
  byId("composer").hidden = false;
  byId("task-detail").hidden = true;
  document.querySelector(".workspace").dataset.workspace = "composer";
  renderTaskList();
  if (focus) byId("project-id").focus();
}

function showQueue() {
  document.querySelector(".workspace").dataset.workspace = "queue";
  byId("task-list").querySelector('[aria-current="true"]')?.focus();
}

function openTask(id) {
  if (!state.tasks.some((task) => task.id === id)) {
    notice("queue-notice", "Задача не найдена.", true);
    return;
  }
  state.selected = id;
  state.detailKey = null;
  byId("composer").hidden = true;
  byId("task-detail").hidden = false;
  document.querySelector(".workspace").dataset.workspace = "detail";
  notice("detail-notice");
  renderTaskList();
  renderDetail();
  byId("detail-heading").focus();
}

function addFact(list, name, value, code = false) {
  if (value == null || value === "") return;
  list.append(element("dt", name), element("dd", value, code ? "fact-code" : ""));
}

function renderReport(report) {
  const section = element("section", null, "report-section");
  section.append(element("h3", "Отчёт"));
  if (report.summary) section.append(element("p", report.summary, "long-text"));
  const facts = element("dl", null, "facts");
  addFact(facts, "Ветка", report.branch, true);
  addFact(facts, "Worktree", report.worktree, true);
  addFact(facts, "Сессия", report.session_id ?? report.codex_thread_id, true);
  addFact(facts, "Ход", report.codex_turn_id, true);
  if (facts.childElementCount) section.append(facts);
  if (report.git_status) {
    const git = element("details");
    git.append(element("summary", "Состояние Git"), element("pre", report.git_status, "long-text"));
    section.append(git);
  }
  if (Array.isArray(report.checks) && report.checks.length) {
    const checks = element("ul", null, "checks");
    for (const check of report.checks) {
      const item = element("li");
      const entry = element("details");
      const command = Array.isArray(check.command) ? check.command.join(" ") : "Команда";
      const exit = Number.isInteger(check.exit_code) ? `Код ${check.exit_code}` : "Нет кода выхода";
      entry.append(element("summary", `${exit} · ${command}`));
      entry.append(element("pre", check.output || "Вывода нет", "long-text"));
      item.append(entry);
      checks.append(item);
    }
    section.append(checks);
  }
  return section;
}

function renderDetail() {
  const task = state.tasks.find((item) => item.id === state.selected);
  if (!task) {
    showComposer(false);
    return;
  }
  const key = `${task.id} ${task.updated_at}`;
  if (state.detailKey === key) return;
  state.detailKey = key;
  byId("detail-heading").textContent = task.project_id;
  byId("detail-status").replaceWith(Object.assign(badge(task.status), { id: "detail-status" }));
  const facts = byId("task-facts");
  facts.replaceChildren();
  addFact(facts, "ID", task.id, true);
  addFact(facts, "Исполнитель", task.worker_id, true);
  addFact(facts, "Попытка", task.attempt_id, true);
  addFact(facts, "Обновлено", formatDate(task.updated_at));
  byId("detail-prompt").textContent = task.prompt;
  byId("report").replaceChildren(...(task.report ? [renderReport(task.report)] : []));
  const cancelButton = byId("cancel-task");
  cancelButton.hidden = !active.has(task.status);
  cancelButton.disabled = task.status === "cancel_requested";
  cancelButton.textContent = task.status === "cancel_requested" ? "Отмена запрошена" : "Запросить отмену";
}

function acceptTask(task) {
  ++state.revision;
  setTasks([task, ...state.tasks.filter((item) => item.id !== task.id)]);
  byId("refresh").disabled = false;
}

byId("task-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const connection = state.connection;
  const project = byId("project-id").value.trim();
  const prompt = byId("prompt").value;
  if (!connection || !project || !prompt.trim() || byId("create-task").disabled) return;
  if (state.taskDraft?.project !== project || state.taskDraft?.prompt !== prompt) {
    state.taskDraft = { project, prompt, key: crypto.randomUUID() };
  }
  const draft = state.taskDraft;
  byId("create-task").disabled = true;
  notice("task-notice", "Отправка задачи…");
  try {
    const task = await api(connection, "/tasks", postJson({ project_id: project, prompt }, draft.key));
    if (state.connection !== connection) return;
    state.taskDraft = null;
    byId("prompt").value = "";
    notice("task-notice");
    acceptTask(task);
    openTask(task.id);
    notice("detail-notice", "Задача поставлена.");
  } catch (error) {
    if (state.connection === connection) {
      const message = error.status === 404 ? "Проект недоступен для этого устройства." :
        describeError(error, "Не удалось поставить задачу.");
      notice("task-notice", message, true);
    }
  } finally {
    if (state.connection === connection) byId("create-task").disabled = false;
  }
});

byId("cancel-task").addEventListener("click", async () => {
  const connection = state.connection;
  const id = state.selected;
  const button = byId("cancel-task");
  if (!connection || !id || button.disabled) return;
  button.disabled = true;
  try {
    const task = await api(connection, `/tasks/${encodeURIComponent(id)}/cancel`, { method: "POST" });
    if (state.connection !== connection) return;
    acceptTask(task);
    if (state.selected === id) {
      notice("detail-notice", task.status === "cancelled" ? "Задача отменена." : "Запрос принят.");
    }
  } catch (error) {
    if (state.connection === connection && state.selected === id) {
      notice("detail-notice", describeError(error, "Не удалось запросить отмену."), true);
    }
  } finally {
    if (state.connection === connection && state.selected === id) {
      state.detailKey = null;
      renderDetail();
    }
  }
});

byId("session-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const connection = state.connection;
  if (!connection || state.session || byId("start-session").disabled) return;
  const project = byId("dialogue-project").value.trim();
  byId("start-session").disabled = true;
  notice("dialogue-notice", "Открытие диалога…");
  try {
    const response = await api(connection, "/sessions", postJson(project ? { project_id: project } : {}));
    if (state.connection !== connection) return;
    state.session = response.id;
    byId("session-form").hidden = true;
    byId("turn-form").hidden = false;
    byId("turns").hidden = false;
    byId("new-session").hidden = false;
    notice("dialogue-notice");
    byId("dialogue-text").focus();
  } catch (error) {
    if (state.connection === connection) {
      const missing = project ? "Проект или диалог недоступен." : "На этом сервере диалог недоступен.";
      notice("dialogue-notice", error.status === 404 ? missing : describeError(error, "Не удалось начать диалог."), true);
    }
  } finally {
    if (state.connection === connection) byId("start-session").disabled = false;
  }
});

async function loadAudio(id, turn, button) {
  const connection = state.connection;
  const session = state.session;
  if (!connection || button.disabled) return;
  button.disabled = true;
  try {
    const blob = await api(connection, `/turns/${encodeURIComponent(id)}/audio`, {}, true);
    if (state.connection !== connection || state.session !== session) return;
    const url = URL.createObjectURL(blob);
    state.audioUrls.add(url);
    const audio = element("audio");
    audio.controls = true;
    audio.src = url;
    audio.setAttribute("aria-label", "Озвученный ответ");
    turn.replaceChild(audio, button);
    audio.focus();
  } catch (error) {
    if (state.connection === connection && state.session === session) {
      notice("dialogue-notice", describeError(error, "Не удалось получить звук ответа."), true);
      button.disabled = false;
    }
  }
}

function openLinkedTask(id) {
  const connection = state.connection;
  if (!connection) return;
  showView("tasks");
  if (state.tasks.some((task) => task.id === id)) {
    openTask(id);
  } else {
    refreshTasks(connection).then(() => {
      if (state.connection === connection && state.view === "tasks") openTask(id);
    });
  }
}

function renderTurn(turn) {
  const previous = state.turns.get(turn.id);
  if (previous?.record.updated_at === turn.updated_at) return;
  const item = previous?.element ?? element("li", null, "turn");
  state.turns.set(turn.id, { record: turn, element: item });
  item.replaceChildren(element("p", turn.text || "Запись WAV", "long-text"), badge(turn.status, turnLabels));
  if (turn.reply) item.append(element("p", turn.reply, "long-text"));
  if (turn.status === "failed") item.append(element("p", "Не удалось обработать реплику.", "notice"));
  if (turn.task_id) {
    const linked = element("button", "Открыть связанную задачу", "text-button");
    linked.type = "button";
    linked.addEventListener("click", () => openLinkedTask(turn.task_id));
    item.append(linked);
  }
  if (turn.audio_available) {
    const button = element("button", "Загрузить озвученный ответ", "secondary");
    button.type = "button";
    button.addEventListener("click", () => loadAudio(turn.id, item, button));
    item.append(button);
  }
  if (!previous) byId("turns").append(item);
}

async function sendTurn(input, wav = false) {
  const connection = state.connection;
  const session = state.session;
  if (!connection || !session || byId("send-text").disabled) return;
  if (!input || (!wav && !input.trim()) || (wav && (input.size === 0 || input.size > 1048576))) {
    notice("dialogue-notice", wav ? "Выберите WAV до 30 секунд, PCM16, 16 кГц, моно." : "Введите текст реплики.", true);
    return;
  }
  if (state.turnDraft?.input !== input) state.turnDraft = { input, key: crypto.randomUUID() };
  const key = state.turnDraft.key;
  const options = wav ? {
    method: "POST",
    headers: { "Content-Type": "audio/wav", "Idempotency-Key": key },
    body: input,
  } : postJson({ text: input }, key);
  byId("send-text").disabled = true;
  byId("send-wav").disabled = true;
  notice("dialogue-notice", "Отправка реплики…");
  try {
    const turn = await api(connection, `/sessions/${encodeURIComponent(session)}/turns`, options);
    if (state.connection !== connection || state.session !== session) return;
    state.turnDraft = null;
    byId(wav ? "dialogue-wav" : "dialogue-text").value = "";
    renderTurn(turn);
    notice("dialogue-notice");
  } catch (error) {
    if (state.connection === connection && state.session === session) {
      const detail = error.status === 503 ? "Речевой адаптер недоступен." :
        describeError(error, "Не удалось отправить реплику.");
      notice("dialogue-notice", detail, true);
    }
  } finally {
    if (state.connection === connection && state.session === session) {
      byId("send-text").disabled = false;
      byId("send-wav").disabled = false;
    }
  }
}

async function refreshTurns(connection) {
  const session = state.session;
  const pending = [...state.turns.values()].filter(({ record }) =>
    record.status === "queued" || record.status === "processing");
  for (const { record } of pending) {
    try {
      const turn = await api(connection, `/turns/${encodeURIComponent(record.id)}`);
      if (state.connection !== connection || state.session !== session) return;
      renderTurn(turn);
    } catch (error) {
      if (state.connection === connection && state.session === session) {
        notice("dialogue-notice", describeError(error, "Не удалось обновить реплику."), true);
      }
      return;
    }
  }
}

byId("turn-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void sendTurn(byId("dialogue-text").value);
});
byId("send-wav").addEventListener("click", () => { void sendTurn(byId("dialogue-wav").files[0], true); });
byId("new-session").addEventListener("click", () => { resetDialogue(); byId("dialogue-project").focus(); });
byId("disconnect").addEventListener("click", () => disconnect());
byId("tasks-tab").addEventListener("click", () => showView("tasks"));
byId("dialogue-tab").addEventListener("click", () => showView("dialogue"));
byId("new-task").addEventListener("click", () => showComposer());
byId("back-to-queue").addEventListener("click", showQueue);
byId("filter-all").addEventListener("click", () => setFilter("all"));
byId("filter-active").addEventListener("click", () => setFilter("active"));
byId("refresh").addEventListener("click", () => { if (state.connection) void refreshTasks(state.connection, true); });
window.addEventListener("pagehide", () => disconnect("", false));

let polling = false;
window.setInterval(async () => {
  const connection = state.connection;
  if (!connection || document.hidden || polling || byId("connect-button").disabled) return;
  polling = true;
  try {
    await Promise.all([refreshTasks(connection), refreshTurns(connection)]);
  } finally {
    polling = false;
  }
}, 2200);
