async function checkQrLogin() {
  try {
    const response = await fetch('/parser/telegram/qr-state', {cache: 'no-store'});
    if (!response.ok) throw new Error('Status unavailable');
    const state = await response.json();
    if (state.stage === 'unavailable') throw new Error('Parser unavailable');
    if (state.stage !== 'qr') {
      window.location.replace('/parser/telegram');
      return;
    }
    document.getElementById('login-qr').src = '/parser/telegram/qr-image?t=' + Date.now();
    document.getElementById('qr-status').textContent = 'Ожидаем подтверждения. QR обновляется автоматически.';
  } catch (_) {
    document.getElementById('qr-status').textContent = 'Не удалось обновить состояние. Повторяем подключение…';
  }
  window.setTimeout(checkQrLogin, 3000);
}
window.setTimeout(checkQrLogin, 3000);
