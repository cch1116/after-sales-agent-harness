const loginForm = document.getElementById("login-form");
const usernameInput = document.getElementById("username");
const passwordInput = document.getElementById("password");
const loginButton = document.getElementById("login-btn");
const loginError = document.getElementById("login-error");

function showError(message) {
  loginError.textContent = message;
  loginError.classList.toggle("visible", Boolean(message));
}

document.querySelectorAll(".demo-account").forEach((button) => {
  button.addEventListener("click", () => {
    usernameInput.value = button.dataset.username;
    passwordInput.value = button.dataset.password;
    showError("");
    passwordInput.focus();
  });
});

loginForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const username = usernameInput.value.trim();
  const password = passwordInput.value;
  if (!username || !password) {
    showError("请输入账号和密码。");
    return;
  }

  showError("");
  loginButton.disabled = true;
  loginButton.textContent = "正在登录…";
  try {
    const response = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      throw new Error(
        typeof data?.detail === "string"
          ? data.detail
          : "登录失败，请稍后重试。",
      );
    }
    localStorage.setItem("after_sales_token", data.access_token);
    localStorage.setItem("after_sales_user", JSON.stringify(data.user));
    window.location.replace(data.user.role === "user" ? "/" : "/admin");
  } catch (error) {
    showError(error.message);
  } finally {
    loginButton.disabled = false;
    loginButton.textContent = "登录";
  }
});
