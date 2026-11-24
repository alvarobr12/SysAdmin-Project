// Conector Slack Socket Mode -> n8n (sin dependencias, Node >= 22)
// Slack envía botones y comandos por un WebSocket abierto DESDE aquí: no hace falta URL pública.
// Cada evento se reenvía a n8n firmado con el Signing Secret, igual que si llegara por HTTP.
const crypto = require('crypto');
const APP_TOKEN = process.env.SLACK_APP_TOKEN, SECRET = process.env.SLACK_SIGNING_SECRET;
const API = process.env.SLACK_API_URL || 'https://slack.com/api';
const DESTINO = process.env.N8N_SLACK_URL || 'http://n8n:5678/webhook/slack';
const log = (...a) => console.log(new Date().toISOString(), ...a);

// Métricas para Prometheus en :9101/metrics
const M = { conectado: 0, eventos: 0, errores: 0, reconexiones: 0, ultimoEvento: 0 };
require('http').createServer((req, res) => {
  res.setHeader('Content-Type', 'text/plain; version=0.0.4');
  res.end([
    '# HELP slack_socket_conectado 1 si hay conexión abierta con Slack', '# TYPE slack_socket_conectado gauge', `slack_socket_conectado ${M.conectado}`,
    '# TYPE slack_socket_eventos_total counter', `slack_socket_eventos_total ${M.eventos}`,
    '# TYPE slack_socket_errores_total counter', `slack_socket_errores_total ${M.errores}`,
    '# TYPE slack_socket_reconexiones_total counter', `slack_socket_reconexiones_total ${M.reconexiones}`,
    '# TYPE slack_socket_ultimo_evento_segundos gauge', `slack_socket_ultimo_evento_segundos ${M.ultimoEvento}`, ''].join('\n'));
}).listen(9101);

async function reenviar(cuerpo) {
  const ts = Math.floor(Date.now() / 1000);
  const firma = 'v0=' + crypto.createHmac('sha256', SECRET).update(`v0:${ts}:${cuerpo}`).digest('hex');
  const r = await fetch(DESTINO, { method: 'POST', body: cuerpo, signal: AbortSignal.timeout(2500),
    headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-Slack-Request-Timestamp': String(ts), 'X-Slack-Signature': firma } });
  const t = await r.text();
  try { return JSON.parse(t); } catch { return null; }
}

async function conectar() {
  let url;
  try {
    const r = await (await fetch(`${API}/apps.connections.open`, { method: 'POST', headers: { Authorization: `Bearer ${APP_TOKEN}` } })).json();
    if (!r.ok) throw new Error(r.error);
    url = r.url;
  } catch (e) { M.conectado = 0; M.errores++; log('No se pudo abrir la conexión con Slack:', e.message); return setTimeout(conectar, 15000); }

  const ws = new WebSocket(url);
  let cerrado = false;
  const reconectar = motivo => { if (cerrado) return; cerrado = true; M.conectado = 0; M.reconexiones++; log('Reconectando:', motivo); setTimeout(conectar, 2000); };
  ws.onopen = () => { M.conectado = 1; log('✔ Conectado a Slack (Socket Mode)'); };
  ws.onclose = () => reconectar('conexión cerrada');
  ws.onerror = e => log('Error WebSocket:', e.message || e.type);
  ws.onmessage = async ev => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type === 'hello') return;
    if (m.type === 'disconnect') { ws.close(); return reconectar(m.reason); }
    if (!m.envelope_id) return;
    let cuerpo = null;
    if (m.type === 'slash_commands') cuerpo = new URLSearchParams(m.payload).toString();
    else if (m.type === 'interactive') cuerpo = 'payload=' + encodeURIComponent(JSON.stringify(m.payload));
    let resp = null;
    if (cuerpo) {
      try { resp = await reenviar(cuerpo); }
      catch (e) { M.errores++; log('n8n no responde:', e.message); if (m.type === 'slash_commands') resp = { response_type: 'ephemeral', text: '⚠️ n8n no responde ahora mismo, inténtalo en un momento.' }; }
    }
    M.eventos++; M.ultimoEvento = Math.floor(Date.now() / 1000);
    const ack = { envelope_id: m.envelope_id };
    if (m.accepts_response_payload && resp && Object.keys(resp).length) ack.payload = resp;
    ws.send(JSON.stringify(ack));
    log(`${m.type} → n8n${m.type === 'slash_commands' ? ` (${m.payload.command} ${m.payload.text || ''})` : ''}`);
  };
}

if (require.main === module) {
  if (!APP_TOKEN || !SECRET) { log('Faltan SLACK_APP_TOKEN o SLACK_SIGNING_SECRET en .env; el conector queda en espera.'); setInterval(() => {}, 1 << 30); }
  else conectar();
}
module.exports = { reenviar };
