"use strict";

const materialsState = {
  course: null,
  editing: null,
  deleting: null,
  page: 0,
  filters: { q: "", visibility: "all" },
  requestId: 0,
  refreshTimer: null,
};

const indexLabels = {
  pending: "等待建立索引",
  indexing: "正在建立索引",
  ready: "可用于问答",
  no_text: "未提取到文字，仅可下载",
  failed: "索引失败，暂不能用于问答",
};

function materialsEndpoint() {
  return `/courses/${materialsState.course.id}/materials`;
}

function openMaterials(course) {
  if (state.busy) return;
  materialsState.course = course;
  materialsState.page = 0;
  materialsState.filters = { q: "", visibility: "all" };
  byId("materials-filter").reset();
  const teacher = state.user.role === "teacher";
  byId("materials-private-filter").hidden = teacher;
  byId("materials-private-filter").disabled = teacher;
  byId("materials-private-stat").hidden = teacher;
  byId("materials-course").textContent = course.title;
  byId("materials-access").textContent = teacher
    ? "你上传的课程公共资料可供已选课学生查看。"
    : "课程公共资料和你上传的私人资料。";
  message("materials-notice");
  byId("courses-view").hidden = true;
  byId("materials-view").hidden = false;
  byId("materials-title").focus();
  void loadMaterials();
}

function closeMaterials() {
  window.clearTimeout(materialsState.refreshTimer);
  materialsState.requestId += 1;
  materialsState.course = null;
  materialsState.editing = null;
  materialsState.deleting = null;
  byId("materials-view").hidden = true;
  byId("materials-course").textContent = "";
  closeQuestion();
  byId("materials-list").replaceChildren();
  byId("material-form").reset();
  byId("material-dialog").close();
  byId("delete-material-dialog").close();
  for (const id of ["materials-notice", "material-existing", "delete-material-message"]) message(id);
  byId("courses-view").hidden = false;
}

async function loadMaterials(refresh = false) {
  window.clearTimeout(materialsState.refreshTimer);
  const requestId = ++materialsState.requestId;
  const list = byId("materials-list");
  if (!refresh) {
    list.replaceChildren();
    for (const id of ["materials-error", "materials-empty", "materials-pagination", "new-material", "open-question", "materials-stats"]) {
      byId(id).hidden = true;
    }
    byId("materials-loading").hidden = false;
  }
  try {
    const page = materialsState.page;
    const query = pageQuery(materialsState.filters, page);
    const { items, stats } = await request(`${materialsEndpoint()}/overview?${query}`);
    if (requestId !== materialsState.requestId) return;
    if (items.length === 0 && page > 0) {
      materialsState.page = Math.max(0, Math.ceil(stats.material_count / pageSize) - 1);
      return loadMaterials();
    }
    byId("new-material").hidden = false;
    byId("open-question").hidden = state.user.role !== "student";
    byId("materials-stat-count").textContent = stats.material_count;
    byId("materials-stat-public").textContent = stats.public_count;
    byId("materials-stat-private").textContent = stats.private_count;
    byId("materials-stats").hidden = false;
    list.replaceChildren(...items.map(materialRow));
    const filtered = materialsState.filters.q !== "" || materialsState.filters.visibility !== "all";
    byId("materials-empty-title").textContent = filtered ? "没有符合条件的资料" : "暂无可查看的资料";
    byId("materials-empty").hidden = items.length !== 0;
    const hasNext = (page + 1) * pageSize < stats.material_count;
    byId("materials-pagination").hidden = page === 0 && !hasNext;
    byId("materials-previous").disabled = page === 0;
    byId("materials-next").disabled = !hasNext;
    byId("materials-page-label").textContent = `第 ${page + 1} 页`;
    if (items.some((item) => ["pending", "indexing"].includes(item.index_status))) {
      materialsState.refreshTimer = window.setTimeout(() => void loadMaterials(true), 2500);
    }
  } catch (error) {
    if (requestId !== materialsState.requestId) return;
    list.replaceChildren();
    byId("materials-stats").hidden = true;
    byId("materials-pagination").hidden = true;
    byId("new-material").hidden = true;
    byId("open-question").hidden = true;
    byId("materials-error-message").textContent = error.message;
    byId("materials-error").hidden = false;
  } finally {
    if (requestId === materialsState.requestId) byId("materials-loading").hidden = true;
  }
}

function formatBytes(size) {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KiB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MiB`;
}

function materialRow(material) {
  const row = byId("material-template").content.firstElementChild.cloneNode(true);
  const badge = row.querySelector(".resource-badge");
  badge.textContent = material.visibility === "course" ? "课程公共" : "仅自己可见";
  badge.dataset.status = material.visibility === "course" ? "open" : "enrolled";
  row.querySelector(".resource-title").textContent = material.title;
  row.querySelector(".resource-file").textContent = material.file_name
    ? `${material.file_name} · ${formatBytes(material.file_size)}`
    : "暂无附件";
  const status = row.querySelector(".index-status");
  status.textContent = indexLabels[material.index_status];
  status.dataset.status = material.index_status;
  status.hidden = !material.file_name;
  const buttons = row.querySelector(".resource-actions");
  if (material.file_name) {
    buttons.append(actionButton("下载", "secondary", (event) => void downloadMaterial(material, event.currentTarget)));
  }
  if (material.can_manage) {
    if (material.index_status === "failed") {
      buttons.append(actionButton("重试索引", "secondary", (event) => void retryIndex(material, event.currentTarget)));
    }
    buttons.append(
      actionButton("编辑资料", "secondary", () => openMaterialEditor(material)),
      actionButton("删除资料", "text-danger", () => confirmMaterialDeletion(material)),
    );
  }
  return row;
}

async function retryIndex(material, button) {
  await lockAction(button, async () => {
    try {
      await request(`${materialsEndpoint()}/${material.id}/reindex`, { method: "POST" });
      message("materials-notice", "已重新安排索引。", "success");
      await loadMaterials();
    } catch (error) {
      if (state.user) message("materials-notice", error.message, "error");
    }
  });
}

async function downloadMaterial(material, button) {
  await lockAction(button, async () => {
    message("materials-notice");
    try {
      const file = await request(`${materialsEndpoint()}/${material.id}/download`, { download: true });
      const url = URL.createObjectURL(file);
      const link = document.createElement("a");
      link.href = url;
      link.download = material.file_name;
      link.hidden = true;
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      if (state.user) message("materials-notice", error.message, "error");
    }
  });
}

function openMaterialEditor(material = null) {
  if (state.busy) return;
  materialsState.editing = material;
  byId("material-form").reset();
  byId("material-dialog-title").textContent = material ? "编辑资料" : "上传资料";
  byId("material-title").value = material?.title ?? "";
  byId("material-file").required = !material;
  byId("material-file-label").textContent = material ? "替换文件（可选）" : "选择文件";
  byId("material-submit").textContent = material ? "保存修改" : "确认上传";
  message("material-existing", material?.file_name ? `当前文件：${material.file_name}` : "");
  message("material-error");
  byId("material-dialog").showModal();
}

function confirmMaterialDeletion(material) {
  if (state.busy) return;
  materialsState.deleting = material;
  message("delete-material-message", `确定删除「${material.title}」及其附件吗？`);
  message("delete-material-error");
  byId("delete-material-dialog").showModal();
}

byId("material-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const title = form.get("title").trim();
  if (!title) {
    message("material-error", "请输入资料标题。");
    return;
  }
  form.set("title", title);
  const file = form.get("file");
  if (!file?.name) {
    form.delete("file");
  } else if (file.size > 5 * 1024 * 1024) {
    message("material-error", "文件不能超过 5 MiB。");
    return;
  }
  const item = materialsState.editing;
  await lockAction(byId("material-submit"), async () => {
    message("material-error");
    try {
      await request(item ? `${materialsEndpoint()}/${item.id}` : materialsEndpoint(), {
        method: item ? "PUT" : "POST",
        body: form,
      });
      byId("material-dialog").close();
      if (!item) materialsState.page = 0;
      message("materials-notice", item ? "资料已更新。" : "资料已上传。", "success");
      await loadMaterials();
    } catch (error) {
      if (state.user) message("material-error", error.message);
    }
  });
});

byId("delete-material-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  await lockAction(byId("delete-material-submit"), async () => {
    message("delete-material-error");
    try {
      await request(`${materialsEndpoint()}/${materialsState.deleting.id}`, { method: "DELETE" });
      byId("delete-material-dialog").close();
      message("materials-notice", "资料已删除。", "success");
      await loadMaterials();
    } catch (error) {
      if (state.user) message("delete-material-error", error.message);
    }
  });
});

byId("materials-back").addEventListener("click", () => {
  if (state.busy) return;
  closeMaterials();
  byId("view-title").focus();
  void loadCourses();
});
bindFilters("materials-filter", "materials-filter-reset", (form) => {
  materialsState.filters = { q: form.get("q").trim(), visibility: form.get("visibility") };
  materialsState.page = 0;
  message("materials-notice");
  void loadMaterials();
});
byId("materials-retry").addEventListener("click", () => void loadMaterials());
byId("new-material").addEventListener("click", () => openMaterialEditor());
for (const [id, direction] of [["materials-previous", -1], ["materials-next", 1]]) {
  byId(id).addEventListener("click", () => {
    if (state.busy) return;
    materialsState.page += direction;
    message("materials-notice");
    void loadMaterials();
  });
}
for (const [dialog, cancel] of [
  ["material-dialog", "material-cancel"],
  ["delete-material-dialog", "delete-material-cancel"],
]) {
  byId(cancel).addEventListener("click", () => {
    if (!state.busy) byId(dialog).close();
  });
  byId(dialog).addEventListener("cancel", (event) => {
    if (state.busy) event.preventDefault();
  });
}

function resetAnswer() {
  message("question-error");
  message("answer-index-notice");
  byId("question-result").hidden = true;
  byId("answer-sources").hidden = true;
  byId("answer-text").textContent = "";
  byId("answer-citations").replaceChildren();
}

function closeQuestion() {
  byId("question-dialog").close();
  byId("question-form").reset();
  byId("question-course").textContent = "";
  byId("question-loading").hidden = true;
  resetAnswer();
}

function openQuestion() {
  if (state.busy) return;
  closeQuestion();
  byId("question-course").textContent = materialsState.course.title;
  byId("question-dialog").showModal();
}

function renderCitation(source) {
  const item = document.createElement("li");
  const title = document.createElement("strong");
  const metadata = document.createElement("p");
  const excerpt = document.createElement("p");
  title.textContent = `[${source.number}] ${source.title}`;
  const scope = source.visibility === "course" ? "课程公共资料" : "我的私人资料";
  const from = (source.context_start ?? source.position) + 1;
  const to = (source.context_end ?? source.position) + 1;
  const range = from === to ? String(from) : `${from}–${to}`;
  metadata.textContent = `${scope} · ${source.file_name} · 片段 ${range}`;
  metadata.className = "form-help";
  excerpt.textContent = source.excerpt;
  item.append(title, metadata, excerpt);
  return item;
}

byId("open-question").addEventListener("click", openQuestion);
byId("question-close").addEventListener("click", () => {
  if (!state.busy) closeQuestion();
});
byId("question-dialog").addEventListener("cancel", (event) => {
  event.preventDefault();
  if (!state.busy) closeQuestion();
});
byId("question-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const question = byId("course-question").value.trim();
  resetAnswer();
  if (!question) {
    message("question-error", "请输入你的问题。");
    return;
  }
  await lockAction(byId("question-submit"), async () => {
    byId("question-loading").hidden = false;
    try {
      const result = await request(`/courses/${materialsState.course.id}/ask`, {
        method: "POST",
        body: { question },
      });
      byId("answer-text").textContent = result.answer;
      message("answer-index-notice", result.index_notice || "");
      byId("answer-citations").replaceChildren(...result.citations.map(renderCitation));
      byId("answer-sources").hidden = !result.citations.length;
      byId("question-result").hidden = false;
    } catch (error) {
      if (state.user) message("question-error", error.message);
    } finally {
      byId("question-loading").hidden = true;
    }
  });
});
