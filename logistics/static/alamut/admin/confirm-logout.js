document.getElementById("logout-form")?.addEventListener("submit", (event) => {
    if (!window.confirm("مطمئنی می‌خوای از این حساب خارج بشی؟")) {
        event.preventDefault();
    }
});
