"use strict";

const byId = (id) => document.getElementById(id);
const pageSize = 9;
const sessionKey = "course-kb.access-token";
const state = {
  user: null,
  token: sessionStorage.getItem(sessionKey),
  view: null,
  page: 0,
  courseFilters: { q: "", seats: "all" },
  requestId: 0,
  busy: false,
  editing: null,
  confirmation: null,
};

const views = {
  teaching: {
    title: "课程管理",
    description: "创建课程、调整容量并查看选课人数。",
    emptyTitle: "还没有课程",
    emptyDescription: "点击新建课程，添加你的第一门课。",
    endpoint: "/courses/overview",
  },
  catalog: {
    title: "课程列表",
    description: "浏览课程，查看授课教师和可用名额。",
    emptyTitle: "暂无可浏览课程",
    emptyDescription: "教师发布课程后，课程将显示在这里。",
    endpoint: "/courses/overview",
  },
  enrolled: {
    title: "我的课程",
    description: "查看已选课程，也可以在这里退课。",
    emptyTitle: "你还没有选课",
    emptyDescription: "在课程列表中选择你想学习的课程。",
    endpoint: "/me/courses/overview",
  },
};

class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function request(path, { method = "GET", body, authenticated = true, download = false, stream = false, signal } = {}) {
  const headers = new Headers({ Accept: stream ? "text/event-stream" : "application/json" });
  const token = state.token;
  if (authenticated && token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  const json = body !== undefined && !(body instanceof FormData);
  if (json) {
    headers.set("Content-Type", "application/json");
  }

  let response;
  try {
    response = await fetch(path, { method, headers, signal, body: json ? JSON.stringify(body) : body });
  } catch {
    throw new RequestError(0, "无法连接课程服务，请稍后重试。");
  }

  if (response.ok && stream) return response.body;
  if (response.ok && download) return response.blob();
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    const message = response.status === 413 ? "文件不能超过 5 MiB。"
      : typeof data?.detail === "string" ? data.detail
      : response.status === 422 ? "请检查输入内容是否符合要求。"
      : "操作失败，请稍后重试。";
    if (authenticated && response.status === 401 && token === state.token) {
      showLogin(message);
    }
    throw new RequestError(response.status, message);
  }
  return data;
}

function message(id, text = "", kind = "") {
  const element = byId(id);
  element.textContent = text;
  element.hidden = !text;
  if (kind) {
    element.dataset.kind = kind;
  } else {
    delete element.dataset.kind;
  }
}

function showLogin(error = "") {
  state.requestId += 1;
  state.token = null;
  state.user = null;
  sessionStorage.removeItem(sessionKey);
  byId("course-dialog").close();
  byId("confirm-dialog").close();
  closeAccountSettings();
  closeMaterials();
  byId("workspace").hidden = true;
  byId("login-form").reset();
  byId("login-view").hidden = false;
  message("login-notice");
  message("login-error", error);
  byId("username").focus();
}

function showWorkspace(user) {
  const teacher = user.role === "teacher";
  state.user = user;
  byId("login-form").reset();
  byId("login-view").hidden = true;
  byId("workspace").hidden = false;
  byId("teacher-nav").hidden = !teacher;
  byId("catalog-nav").hidden = teacher;
  byId("enrolled-nav").hidden = teacher;
  byId("account-name").textContent = user.display_name;
  byId("account-role").textContent = teacher ? "教师" : "学生";
  byId("workspace-role").textContent = teacher ? "教师工作台" : "学生工作台";
  changeView(teacher ? "teaching" : "catalog");
}

function changeView(view) {
  closeMaterials();
  state.view = view;
  byId("course-filter").reset();
  state.courseFilters = { q: "", seats: "all" };
  state.page = 0;
  for (const button of byId("workspace-nav").querySelectorAll("button[data-view]")) {
    if (button.dataset.view === view) {
      button.setAttribute("aria-current", "page");
    } else {
      button.removeAttribute("aria-current");
    }
  }
  const details = views[view];
  byId("view-title").textContent = details.title;
  byId("view-description").textContent = details.description;
  byId("empty-title").textContent = details.emptyTitle;
  byId("empty-description").textContent = details.emptyDescription;
  byId("new-course").hidden = view !== "teaching";
  message("notice");
  byId("view-title").focus();
  void loadCourses();
}

async function loadCourses() {
  const requestId = ++state.requestId;
  const { view, page } = state;
  const list = byId("course-list");
  list.replaceChildren();
  for (const id of ["load-error", "empty-state", "pagination", "course-stats"]) {
    byId(id).hidden = true;
  }
  byId("loading").hidden = false;
  try {
    const query = pageQuery(state.courseFilters, page);
    const { items, stats } = await request(`${views[view].endpoint}?${query}`);
    if (requestId !== state.requestId) return;
    if (!items.length && page > 0) {
      state.page = Math.max(0, Math.ceil(stats.course_count / pageSize) - 1);
      return loadCourses();
    }
    byId("course-stat-count").textContent = stats.course_count;
    byId("course-stat-enrollments").textContent = stats.enrollment_count;
    byId("course-stat-materials").textContent = stats.material_count;
    byId("course-stats").hidden = false;
    list.replaceChildren(...items.map((course) => createCourseCard(course, view)));
    const filtered = state.courseFilters.q !== "" || state.courseFilters.seats !== "all";
    byId("empty-title").textContent = filtered ? "没有符合条件的课程" : views[view].emptyTitle;
    byId("empty-description").textContent = filtered ? "可以修改或清除筛选条件。" : views[view].emptyDescription;
    byId("empty-state").hidden = items.length > 0;
    const hasNext = (page + 1) * pageSize < stats.course_count;
    byId("pagination").hidden = page === 0 && !hasNext;
    byId("previous-page").disabled = page === 0;
    byId("next-page").disabled = !hasNext;
    byId("page-label").textContent = `第 ${page + 1} 页`;
  } catch (error) {
    if (requestId !== state.requestId) return;
    byId("load-error-message").textContent = error.message;
    byId("load-error").hidden = false;
  } finally {
    if (requestId === state.requestId) {
      byId("loading").hidden = true;
    }
  }
}

function pageQuery(filters, page) {
  return new URLSearchParams({ ...filters, limit: pageSize, offset: page * pageSize });
}

function bindFilters(formId, resetId, apply) {
  const form = byId(formId);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!state.busy) apply(new FormData(form));
  });
  byId(resetId).addEventListener("click", () => {
    if (state.busy) return;
    form.reset();
    form.requestSubmit();
  });
}

bindFilters("course-filter", "course-filter-reset", (form) => {
  state.courseFilters = { q: form.get("q").trim(), seats: form.get("seats") };
  state.page = 0;
  message("notice");
  void loadCourses();
});

function actionButton(label, style, callback) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = `button ${style}`;
  button.textContent = label;
  button.addEventListener("click", callback);
  return button;
}

function createCourseCard(course, view) {
  const card = byId("course-template").content.firstElementChild.cloneNode(true);
  const full = course.enrolled_count >= course.capacity;
  const badge = card.querySelector(".badge");
  badge.textContent = course.is_enrolled ? "已选课" : full ? "已满员" : "有余量";
  badge.dataset.status = course.is_enrolled ? "enrolled" : full ? "full" : "open";
  card.querySelector(".course-title").textContent = course.title;
  card.querySelector(".course-teacher").textContent = `授课教师 · ${course.teacher_name}`;
  const description = card.querySelector(".course-description");
  description.textContent = course.description;
  description.hidden = !course.description;
  card.querySelector(".seat-count").textContent = `${course.enrolled_count} / ${course.capacity}`;
  const progress = card.querySelector(".seat-progress");
  progress.max = course.capacity;
  progress.value = course.enrolled_count;

  const actions = card.querySelector(".card-actions");
  const canAccessMaterials = view === "teaching" || course.is_enrolled;
  card.querySelector(".course-material-count").textContent = canAccessMaterials
    ? `可见资料 ${course.visible_material_count} 份` : "选课后可查看资料";
  if (canAccessMaterials) {
    actions.append(actionButton("课程资料", "secondary", () => openMaterials(course)));
  }
  if (view === "teaching") {
    actions.append(
      actionButton("编辑课程", "secondary", () => openCourseEditor(course)),
      actionButton("删除课程", "text-danger", () => openConfirmation("delete", course)),
    );
  } else if (course.is_enrolled) {
    actions.append(actionButton("退课", "secondary", () => openConfirmation("withdraw", course)));
  } else {
    const button = actionButton("选课", "primary", (event) => void enroll(course, event.currentTarget));
    button.disabled = full;
    actions.append(button);
  }
  return card;
}

function lockAction(button, action) {
  if (state.busy) return;
  state.busy = true;
  button.disabled = true;
  return action().finally(() => {
    state.busy = false;
    button.disabled = false;
  });
}

async function enroll(course, button) {
  await lockAction(button, async () => {
    message("notice");
    try {
      await request(`/courses/${course.id}/enrollment`, { method: "POST" });
      if (!state.user) return;
      message("notice", `已选课：${course.title}`, "success");
      await loadCourses();
    } catch (error) {
      if (!state.user) return;
      message("notice", error.message, "error");
      if (error.status === 409) await loadCourses();
    }
  });
}

function openCourseEditor(course = null) {
  if (state.busy) return;
  state.editing = course;
  byId("course-form").reset();
  byId("course-dialog-title").textContent = course ? "编辑课程" : "新建课程";
  byId("course-title-input").value = course?.title ?? "";
  byId("course-description-input").value = course?.description ?? "";
  byId("course-capacity-input").value = course?.capacity ?? "";
  message("course-error");
  byId("course-dialog").showModal();
}

function openConfirmation(kind, course) {
  if (state.busy) return;
  state.confirmation = { kind, course };
  const deleting = kind === "delete";
  byId("confirm-title").textContent = deleting ? "删除课程" : "确认退课";
  byId("confirm-message").textContent = deleting
    ? `确定删除「${course.title}」吗？有选课历史或资料的课程无法删除。`
    : `确定退出「${course.title}」吗？该课程将从你的已选列表中移除。`;
  byId("confirm-submit").textContent = deleting ? "删除课程" : "确认退课";
  message("confirm-error");
  byId("confirm-dialog").showModal();
}

byId("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  await lockAction(byId("login-submit"), async () => {
    message("login-error");
    message("login-notice");
    try {
      const result = await request("/auth/login", {
        method: "POST",
        body: { username: form.get("username").trim(), password: form.get("password") },
        authenticated: false,
      });
      state.token = result.access_token;
      sessionStorage.setItem(sessionKey, state.token);
      showWorkspace(result.user);
    } catch (error) {
      message("login-error", error.message);
    }
  });
});

byId("course-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const title = form.get("title").trim();
  if (!title) {
    message("course-error", "请输入课程名称。");
    return;
  }
  const course = state.editing;
  await lockAction(byId("course-submit"), async () => {
    message("course-error");
    try {
      await request(course ? `/courses/${course.id}` : "/courses", {
        method: course ? "PUT" : "POST",
        body: {
          title,
          description: form.get("description").trim(),
          capacity: Number(form.get("capacity")),
        },
      });
      byId("course-dialog").close();
      message("notice", course ? "课程已更新。" : "课程已创建。", "success");
      await loadCourses();
    } catch (error) {
      if (state.user) message("course-error", error.message);
    }
  });
});

byId("confirm-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const { kind, course } = state.confirmation;
  const deleting = kind === "delete";
  await lockAction(byId("confirm-submit"), async () => {
    message("confirm-error");
    try {
      await request(`/courses/${course.id}${deleting ? "" : "/enrollment"}`, { method: "DELETE" });
      byId("confirm-dialog").close();
      message("notice", deleting ? "课程已删除。" : `已退课：${course.title}`, "success");
      await loadCourses();
    } catch (error) {
      if (state.user) message("confirm-error", error.message);
    }
  });
});

for (const button of byId("workspace-nav").querySelectorAll("button[data-view]")) {
  button.addEventListener("click", () => {
    if (!state.busy && (state.view !== button.dataset.view || !byId("materials-view").hidden)) {
      changeView(button.dataset.view);
    }
  });
}
byId("logout").addEventListener("click", () => {
  if (!state.busy) showLogin();
});
byId("new-course").addEventListener("click", () => openCourseEditor());
byId("retry").addEventListener("click", () => void loadCourses());
for (const [id, direction] of [["previous-page", -1], ["next-page", 1]]) {
  byId(id).addEventListener("click", () => {
    if (state.busy) return;
    state.page += direction;
    message("notice");
    void loadCourses();
  });
}
for (const [dialog, cancel] of [["course-dialog", "course-cancel"], ["confirm-dialog", "confirm-cancel"]]) {
  byId(cancel).addEventListener("click", () => {
    if (!state.busy) byId(dialog).close();
  });
  byId(dialog).addEventListener("cancel", (event) => {
    if (state.busy) event.preventDefault();
  });
}

async function restoreSession() {
  if (!state.token) return;
  byId("login-submit").disabled = true;
  try {
    showWorkspace(await request("/auth/me"));
  } catch (error) {
    if (error.status !== 401) showLogin(error.message);
  } finally {
    byId("login-submit").disabled = false;
  }
}

document.addEventListener("DOMContentLoaded", () => void restoreSession());
