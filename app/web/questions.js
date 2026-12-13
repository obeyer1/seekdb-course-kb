"use strict";

const historyPageSize = 5;
let historyPage = 0;
let questionRequest;
let passageRequest;

function questionPath() {
  return `/courses/${materialsState.course.id}/questions`;
}

function resetAnswer() {
  message("question-error");
  message("answer-index-notice");
  byId("question-result").hidden = true;
  byId("answer-sources").hidden = true;
  byId("answer-text").replaceChildren();
  byId("answer-citations").replaceChildren();
}

function generating(busy) {
  byId("course-question").readOnly = busy;
  byId("question-submit").hidden = busy;
  byId("question-stop").hidden = !busy;
  byId("question-history").disabled = busy;
  message("question-loading", busy ? "正在检索资料…" : "");
}

function questionView(view) {
  questionRequest?.abort();
  questionRequest = new AbortController();
  resetAnswer();
  generating(false);
  byId("question-form").hidden = view !== "new";
  byId("history-panel").hidden = view !== "list";
  byId("history-detail").hidden = view !== "detail";
  byId("question-new").setAttribute("aria-pressed", view === "new");
  byId("question-history").setAttribute("aria-pressed", view !== "new");
  byId("question-dialog").scrollTop = 0;
  return questionRequest.signal;
}

function closeQuestion() {
  closePassage();
  questionRequest?.abort();
  byId("question-dialog").close();
  byId("question-form").reset();
  byId("history-list").replaceChildren();
  for (const id of ["question-course", "history-question", "history-time"]) byId(id).textContent = "";
  resetAnswer();
}

function openQuestion() {
  if (state.busy) return;
  questionView("new");
  byId("question-course").textContent = materialsState.course.title;
  byId("question-dialog").showModal();
}

function closePassage() {
  passageRequest?.abort();
  byId("passage-dialog").close();
  for (const id of ["passage-content", "passage-title", "passage-file", "passage-location"]) {
    byId(id).replaceChildren();
  }
}

function locateHighlight() {
  byId("passage-content").querySelector("mark")?.scrollIntoView({ block: "center" });
}

async function openPassage(source) {
  passageRequest = new AbortController();
  const { signal } = passageRequest;
  const content = byId("passage-content");
  content.hidden = true;
  byId("passage-locate").hidden = true;
  byId("passage-title").textContent = `[${source.number}] ${source.title}`;
  byId("passage-file").textContent = source.file_name;
  message("passage-location", "正在定位原文…");
  byId("passage-dialog").showModal();
  try {
    const query = new URLSearchParams({ position: source.position, file_revision: source.file_revision });
    const precise = source.sentence_start != null && source.sentence_end != null;
    if (precise) {
      query.set("sentence_start", source.sentence_start);
      query.set("sentence_end", source.sentence_end);
    }
    const url = `${materialsEndpoint()}/${source.material_id}/passage?${query}`;
    const data = await request(url, { signal });
    if (signal.aborted) return;
    if (precise && data.highlight !== source.excerpt) {
      throw new Error("引用与原文不一致，请重新提问。");
    }
    const mark = document.createElement("mark");
    mark.textContent = data.highlight;
    content.replaceChildren(data.before, mark, data.after);
    const label = precise ? "已高亮引用原句" : `命中片段 ${source.position + 1}`;
    message("passage-location", `${data.location} · ${label}`);
    content.hidden = false;
    byId("passage-locate").hidden = false;
    locateHighlight();
  } catch (error) {
    if (!signal.aborted) message("passage-location", error.message, "error");
  }
}

function renderCitation(source) {
  const item = document.createElement("li");
  const title = document.createElement("strong");
  const metadata = document.createElement("p");
  const excerpt = document.createElement("p");
  const header = document.createElement("div");
  header.className = "qa-header";
  title.textContent = `[${source.number}] ${source.title}`;
  const locate = actionButton("定位原文", "secondary", () => void openPassage(source));
  locate.setAttribute("aria-label", `定位原文 ${source.number}，${source.title}`);
  header.append(title, locate);
  const scope = source.visibility === "course" ? "课程公共资料" : "我的私人资料";
  const from = source.context_start + 1;
  const to = source.context_end + 1;
  const range = from === to ? String(from) : `${from}–${to}`;
  metadata.textContent = `${scope} · ${source.file_name} · ${source.location || `片段 ${range}`}`;
  metadata.className = "form-help";
  excerpt.textContent = source.excerpt;
  item.append(header, metadata, excerpt);
  if (source.excerpt.length > 140) {
    excerpt.className = "short-excerpt";
    const expand = actionButton("展开片段", "excerpt-toggle", () => {
      const short = excerpt.classList.toggle("short-excerpt");
      expand.textContent = short ? "展开片段" : "收起片段";
      expand.setAttribute("aria-expanded", !short);
    });
    expand.setAttribute("aria-expanded", "false");
    item.append(expand);
  }
  return item;
}

function showAnswer(result) {
  const text = byId("answer-text");
  text.replaceChildren();
  let end = 0;
  for (const match of result.answer.matchAll(/\[([0-9]+)\]/g)) {
    const source = result.citations.find((item) => item.number === Number(match[1]));
    if (!source) continue;
    const link = actionButton(match[0], "citation-link", () => void openPassage(source));
    link.title = source.location
      ? `${source.title} · ${source.location}\n${source.excerpt}` : `定位原文 · ${source.title}`;
    link.setAttribute("aria-label", `查看引用 ${source.number}，${source.title}`);
    text.append(result.answer.slice(end, match.index), link);
    end = match.index + match[0].length;
  }
  text.append(result.answer.slice(end));
  message("answer-index-notice", result.index_notice || "");
  byId("answer-citations").replaceChildren(...result.citations.map(renderCitation));
  byId("answer-sources").hidden = !result.citations.length;
  byId("question-result").hidden = false;
}

// The server emits one JSON data line per event. HTTP chunks may split a UTF-8 character or an event.
async function readAnswer(body, signal) {
  const reader = body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (!signal.aborted) {
      const { value, done } = await reader.read();
      if (signal.aborted) return;
      if (done) break;
      buffer += value;
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop();
      for (const frame of frames) {
        const [name, line] = frame.split(/\r?\n/);
        const data = JSON.parse(line.slice(6));
        if (name === "event: start") {
          message("question-loading", "正在生成回答…");
          message("answer-index-notice", data.index_notice || "");
        } else if (name === "event: delta") {
          const dialog = byId("question-dialog");
          const atEnd = dialog.scrollHeight - dialog.scrollTop - dialog.clientHeight < 40;
          byId("question-result").hidden = false;
          byId("answer-text").append(data.text);
          if (atEnd) dialog.scrollTop = dialog.scrollHeight;
        } else if (name === "event: done") {
          showAnswer(data);
          return;
        } else if (name === "event: error") {
          throw new RequestError(data.status, data.detail);
        }
      }
    }
    throw new RequestError(0, "回答中断，请重新提问。");
  } finally {
    await reader.cancel().catch(() => {});
  }
}

byId("question-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (byId("course-question").readOnly) return;
  const question = byId("course-question").value.trim();
  const signal = questionView("new");
  if (!question) {
    message("question-error", "请输入你的问题。");
    return;
  }
  generating(true);
  try {
    const body = await request(`/courses/${materialsState.course.id}/ask/stream`, {
      method: "POST", body: { question }, stream: true, signal,
    });
    await readAnswer(body, signal);
  } catch (error) {
    if (signal.aborted) return;
    resetAnswer();
    message("question-error", error instanceof RequestError ? error.message : "回答中断，请重新提问。");
  } finally {
    if (!signal.aborted) generating(false);
  }
});

function historyTime(item) {
  return item.created_at.replace("T", " ").slice(0, 16);
}

function historyRow(item) {
  const row = document.createElement("li");
  const open = actionButton("", "history-open", () => void showHistory(item));
  const title = document.createElement("span");
  const time = document.createElement("time");
  title.textContent = item.question;
  time.textContent = historyTime(item);
  time.dateTime = item.created_at;
  open.append(title, time);
  const remove = actionButton("删除", "text-danger", async () => {
    if (!window.confirm("确定永久删除这条问答记录吗？")) return;
    const { signal } = questionRequest;
    remove.disabled = true;
    try {
      await request(`${questionPath()}/${item.id}`, { method: "DELETE", signal });
      if (!signal.aborted) await loadHistory(historyPage);
    } catch (error) {
      if (!signal.aborted) message("question-error", error.message);
      remove.disabled = false;
    }
  });
  remove.setAttribute("aria-label", `删除问答，${item.question}`);
  row.append(open, remove);
  return row;
}

async function loadHistory(page = 0) {
  const signal = questionView("list");
  const list = byId("history-list");
  list.replaceChildren();
  byId("history-pages").hidden = true;
  message("history-status", "正在读取问答历史…");
  try {
    const query = new URLSearchParams({ limit: historyPageSize + 1, offset: page * historyPageSize });
    const items = await request(`${questionPath()}?${query}`, { signal });
    if (signal.aborted) return;
    if (!items.length && page > 0) return loadHistory(page - 1);
    historyPage = page;
    const hasNext = items.length > historyPageSize;
    message("history-status", items.length ? "仅显示你在本课程的提问，最近的排在前面。" : "本课程还没有问答记录。");
    list.replaceChildren(...items.slice(0, historyPageSize).map(historyRow));
    byId("history-pages").hidden = !page && !hasNext;
    byId("history-page").textContent = `第 ${page + 1} 页`;
    byId("history-prev").disabled = !page;
    byId("history-next").disabled = !hasNext;
  } catch (error) {
    if (!signal.aborted) {
      message("history-status");
      message("question-error", error.message);
    }
  }
}

async function showHistory(item) {
  const signal = questionView("detail");
  byId("history-question").textContent = item.question;
  byId("history-time").textContent = historyTime(item);
  message("history-loading", "正在读取回答…");
  try {
    const result = await request(`${questionPath()}/${item.id}`, { signal });
    if (!signal.aborted) showAnswer(result);
  } catch (error) {
    if (!signal.aborted) message("question-error", error.message);
  } finally {
    if (!signal.aborted) message("history-loading");
  }
}

byId("open-question").addEventListener("click", openQuestion);
byId("question-new").addEventListener("click", () => {
  if (byId("question-form").hidden) questionView("new");
  byId("course-question").focus();
});
byId("question-stop").addEventListener("click", () => {
  questionView("new");
  message("question-loading", "已停止生成");
});
byId("question-history").addEventListener("click", () => void loadHistory());
byId("history-prev").addEventListener("click", () => void loadHistory(historyPage - 1));
byId("history-next").addEventListener("click", () => void loadHistory(historyPage + 1));
byId("history-back").addEventListener("click", () => void loadHistory(historyPage));
byId("history-reuse").addEventListener("click", () => {
  questionView("new");
  byId("course-question").value = byId("history-question").textContent;
  byId("course-question").focus();
});
for (const [name, close] of [["question", closeQuestion], ["passage", closePassage]]) {
  byId(`${name}-close`).addEventListener("click", close);
  byId(`${name}-dialog`).addEventListener("cancel", (event) => {
    event.preventDefault();
    close();
  });
}
byId("passage-locate").addEventListener("click", locateHighlight);
