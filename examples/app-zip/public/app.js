const send = document.getElementById("send");
const reply = document.getElementById("reply");
send.addEventListener("click", async () => {
  send.disabled = true;
  reply.textContent = "返事を待っています…";
  try {
    const response = await fetch("/api/app/hello");
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (typeof data.message !== "string") throw new Error();
    reply.textContent = data.message;
  } catch {
    reply.textContent = "返事を受け取れませんでした。管理画面で起動状態を確認してください。";
  } finally {
    send.disabled = false;
  }
});
