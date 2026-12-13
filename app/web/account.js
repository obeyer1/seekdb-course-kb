"use strict";

function closeAccountSettings() {
  byId("account-dialog").close();
  byId("profile-form").reset();
  byId("password-form").reset();
  byId("settings-username").textContent = "";
  byId("settings-role").textContent = "";
  message("profile-error");
  message("password-error");
}

function selectSettingsPane(password) {
  byId("profile-option").setAttribute("aria-pressed", String(!password));
  byId("password-option").setAttribute("aria-pressed", String(password));
  byId("profile-form").hidden = password;
  byId("password-form").hidden = !password;
  if (password) {
    byId("password-form").elements.username.value = state.user.username;
  } else {
    byId("password-form").reset();
    message("password-error");
  }
}

byId("account-settings").addEventListener("click", () => {
  if (state.busy || !state.user) return;
  byId("settings-username").textContent = `用户名 · ${state.user.username}`;
  byId("settings-role").textContent = state.user.role === "teacher" ? "教师" : "学生";
  byId("display-name").value = state.user.display_name;
  selectSettingsPane(false);
  byId("account-dialog").showModal();
});

for (const [id, password] of [["profile-option", false], ["password-option", true]]) {
  byId(id).addEventListener("click", () => {
    if (state.busy) return;
    selectSettingsPane(password);
    byId(password ? "current-password" : "display-name").focus();
  });
}

for (const button of document.querySelectorAll(".settings-cancel")) {
  button.addEventListener("click", () => {
    if (!state.busy) closeAccountSettings();
  });
}
byId("account-dialog").addEventListener("cancel", (event) => {
  event.preventDefault();
  if (!state.busy) closeAccountSettings();
});

byId("profile-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = byId("display-name").value.trim();
  if (!name) {
    message("profile-error", "请输入显示名称。");
    byId("display-name").focus();
    return;
  }
  await lockAction(byId("profile-submit"), async () => {
    message("profile-error");
    try {
      const user = await request("/auth/me", { method: "PATCH", body: { display_name: name } });
      if (!state.user) return;
      state.user = user;
      byId("account-name").textContent = user.display_name;
      closeAccountSettings();
      const inCourses = byId("materials-view").hidden;
      message(inCourses ? "notice" : "materials-notice", "显示名称已更新。", "success");
      if (inCourses && user.role === "teacher") await loadCourses();
    } catch (error) {
      if (state.user) message("profile-error", error.message);
    }
  });
});

byId("password-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const current = byId("current-password").value;
  const next = byId("new-password").value;
  if (next === current) {
    message("password-error", "新密码不能与原密码相同。");
    byId("new-password").focus();
    return;
  }
  if (next !== byId("confirm-password").value) {
    message("password-error", "两次输入的新密码不一致。");
    byId("confirm-password").focus();
    return;
  }
  const username = state.user.username;
  await lockAction(byId("password-submit"), async () => {
    message("password-error");
    try {
      await request("/auth/me/password", {
        method: "PUT", body: { current_password: current, new_password: next },
      });
      showLogin();
      byId("username").value = username;
      message("login-notice", "密码已修改，请使用新密码重新登录。", "success");
      byId("password").focus();
    } catch (error) {
      if (state.user) {
        message("password-error", error.message);
        if (error.status === 400) {
          byId("current-password").value = "";
          byId("current-password").focus();
        }
      }
    }
  });
});
