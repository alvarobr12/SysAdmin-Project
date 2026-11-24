"""Genera los workflows de n8n de monitorasir en n8n/workflows/*.json

Uso:  python3 scripts/generar-workflows.py n8n/workflows && bash scripts/importar-workflows.sh
"""
import json, sys, os

OUT = sys.argv[1] if len(sys.argv) > 1 else "n8n/workflows"

# =====================================================================================
# Librería común (se incluye al principio de cada Code node)
# =====================================================================================
COMMON = r'''
// ================= utilidades comunes monitorasir =================
const TZ = $env.GENERIC_TIMEZONE || 'Europe/Madrid';
const fmt = d => new Date(d).toLocaleString('es-ES', { timeZone: TZ });
const hora = d => new Date(d).toLocaleTimeString('es-ES', { timeZone: TZ, hour: '2-digit', minute: '2-digit' });
const dur = ms => { const m = Math.max(0, Math.round(ms / 60000)); return m < 60 ? `${m} min` : m < 1440 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${Math.floor(m / 1440)} d ${Math.floor(m % 1440 / 60)} h`; };
const http = opts => this.helpers.httpRequest({ json: true, ...opts });
const interactivo = !!$env.SLACK_SIGNING_SECRET;

// ---- Slack ----
const slack = async (method, body) => {
  if (!$env.SLACK_BOT_TOKEN) throw new Error('Falta SLACK_BOT_TOKEN en el fichero .env');
  const r = await http({ method: 'POST', url: `${$env.SLACK_API_URL || 'https://slack.com/api'}/${method}`,
    headers: { Authorization: `Bearer ${$env.SLACK_BOT_TOKEN}`, 'Content-Type': 'application/json; charset=utf-8' }, body });
  if (r && r.ok === false) throw new Error(`Slack ${method}: ${r.error}`);
  return r || {};
};
const enHilo = (channel, thread_ts, text, extra = {}) => thread_ts
  ? slack('chat.postMessage', { channel, thread_ts, text, ...extra })
  : slack('chat.postMessage', { channel, text, ...extra });
const section = text => ({ type: 'section', text: { type: 'mrkdwn', text: String(text).slice(0, 2990) } });
const context = text => ({ type: 'context', elements: [{ type: 'mrkdwn', text }] });
const boton = (text, action_id, value, style, confirm) => {
  const b = { type: 'button', text: { type: 'plain_text', text, emoji: true }, action_id: `${action_id}:${Math.random().toString(36).slice(2, 8)}`, value: JSON.stringify(value) };
  if (style) b.style = style;
  if (confirm) b.confirm = { title: { type: 'plain_text', text: '¿Seguro?' }, text: { type: 'mrkdwn', text: confirm },
    confirm: { type: 'plain_text', text: 'Sí' }, deny: { type: 'plain_text', text: 'Cancelar' } };
  return b;
};

// ---- Prometheus / Alertmanager ----
const prom = async (expr, time) => (await http({ url: `${$env.PROMETHEUS_URL}/api/v1/query`, qs: time ? { query: expr, time } : { query: expr } })).data.result;
const silenciar = async (matchers, horas, autor, comentario) => {
  const ahora = new Date();
  const r = await http({ method: 'POST', url: `${$env.ALERTMANAGER_URL}/api/v2/silences`, body: {
    matchers: Object.entries(matchers).filter(([, v]) => v).map(([name, value]) => ({ name, value, isRegex: false, isEqual: true })),
    startsAt: ahora.toISOString(), endsAt: new Date(ahora.getTime() + horas * 3600e3).toISOString(),
    createdBy: autor, comment: comentario || `Silenciada desde Slack por ${autor}` } });
  return { id: r.silenceID, hasta: new Date(ahora.getTime() + horas * 3600e3) };
};

// ---- Base de datos de incidencias ----
const db = async (sql, params = []) => {
  const { Client } = require('pg');
  const c = new Client({ host: $env.DB_HOST, database: $env.DB_NAME, user: $env.DB_USER, password: $env.DB_PASSWORD, connectionTimeoutMillis: 5000 });
  await c.connect();
  try { return (await c.query(sql, params)).rows; } finally { await c.end(); }
};
const dbSeguro = async (sql, params) => { try { return await db(sql, params); } catch (e) { console.log('[monitorasir] BD:', e.message); return []; } };
const registrarAccion = (origen, usuario, accion, objetivo, resultado, ok) =>
  dbSeguro('INSERT INTO acciones (origen, usuario, accion, objetivo, resultado, ok) VALUES ($1,$2,$3,$4,$5,$6)',
    [origen, usuario, accion, objetivo, String(resultado || '').slice(0, 2000), ok]);
const actualizarIncidencia = (fingerprint, campo, valor) =>
  dbSeguro(`UPDATE incidencias SET ${campo} = $1 WHERE id = (SELECT id FROM incidencias WHERE fingerprint = $2 ORDER BY inicio DESC LIMIT 1)`, [valor, fingerprint]);

// ---- SSH a servidores remotos ----
const hostDe = instance => String(instance || '').replace(/:\d+$/, '');
const ssh = (host, cmd) => new Promise((resolve, reject) => {
  const { Client } = require('ssh2');
  const c = new Client(); let out = '';
  const t = setTimeout(() => { c.end(); reject(new Error('tiempo de espera agotado')); }, 60000);
  c.on('ready', () => c.exec(cmd, (err, s) => {
    if (err) { clearTimeout(t); c.end(); return reject(err); }
    s.on('data', d => out += d).stderr.on('data', d => out += d);
    s.on('close', code => { clearTimeout(t); c.end(); resolve({ code, out: out.trim() }); });
  })).on('error', e => { clearTimeout(t); reject(e); })
    .connect({ host, port: Number($env.SSH_PUERTO || 22), username: $env.SSH_USUARIO || 'monitorasir', privateKey: require('fs').readFileSync($env.SSH_CLAVE), readyTimeout: 10000 });
});

// ---- Acciones de reparación (las usan la auto-reparación y los botones) ----
const gb = b => (b / 1024 ** 3).toFixed(2) + ' GB';
const REPARAR = {
  // Disco lleno: en este host limpia Docker; en remotos limpia logs y caché de paquetes por SSH
  async limpiarDisco(instance, mountpoint) {
    if (instance === $env.INSTANCIA_LOCAL) {
      const D = $env.DOCKER_API_URL;
      const img = await http({ method: 'POST', url: `${D}/images/prune`, qs: { filters: JSON.stringify({ dangling: ['true'] }) } });
      const bld = await http({ method: 'POST', url: `${D}/build/prune` });
      const lib = (img.SpaceReclaimed || 0) + (bld.SpaceReclaimed || 0);
      return { ok: true, texto: `limpieza de Docker → liberados *${gb(lib)}* (${(img.ImagesDeleted || []).length} imágenes huérfanas, caché de build)` };
    }
    const mp = /^[\w\/.\-]+$/.test(mountpoint || '') ? mountpoint : '/';
    const r = await ssh(hostDe(instance), `sudo -n journalctl --vacuum-size=200M 2>&1 | tail -1; (sudo -n apt-get clean 2>/dev/null || sudo -n dnf clean all 2>/dev/null); df -h --output=pcent,avail ${mp} | tail -1`);
    return { ok: r.code === 0, texto: `limpieza de logs y caché de paquetes por SSH → \`${mp}\` ahora: ${r.out.split('\n').pop().trim()}` };
  },
  // Servicio caído: systemctl restart por SSH y comprobar que vuelve a estar activo
  async reiniciarServicio(instance, servicio) {
    const s = String(servicio || '').replace(/\.service$/, '');
    if (!/^[\w@.\-]+$/.test(s)) return { ok: false, texto: `nombre de servicio no válido: ${servicio}` };
    const r = await ssh(hostDe(instance), `sudo -n systemctl restart ${s} && sleep 3; sudo -n systemctl is-active ${s}`);
    const ok = /^active$/m.test(r.out);
    return { ok, texto: `\`systemctl restart ${s}\` → ${ok ? '✅ activo de nuevo' : '❌ sigue sin arrancar: ' + r.out.slice(-300)}` };
  },
  // Contenedor de este host
  async reiniciarContenedor(id) {
    const D = $env.DOCKER_API_URL;
    await http({ method: 'POST', url: `${D}/containers/${id}/restart`, qs: { t: 10 }, json: false });
    await new Promise(r => setTimeout(r, 10000));
    const info = await http({ url: `${D}/containers/${id}/json` });
    const ok = info.State.Running && !(info.State.Health && info.State.Health.Status === 'unhealthy');
    return { ok, texto: ok ? '✅ reiniciado y funcionando' : `❌ sigue fallando (${info.State.Status})` };
  },
};

// ---- IA (Claude) ----
const IA_SISTEMA = `Eres un administrador de sistemas Linux experto que ayuda a un equipo a entender las alertas de su monitorización (Prometheus + node_exporter + blackbox_exporter + cAdvisor).
Responde SIEMPRE en español, en formato Slack mrkdwn: negrita con *un asterisco*, listas con "•", código con \`comillas\`. Nada de títulos con #.
Sé breve (máximo unas 180 palabras) y concreto. Basa tus conclusiones en las métricas que se te dan; si faltan datos para afirmar algo, dilo.`;
// Proveedor: OpenRouter si hay OPENROUTER_API_KEY; si no, API de Anthropic si hay ANTHROPIC_API_KEY
const iaActiva = !!($env.OPENROUTER_API_KEY || $env.ANTHROPIC_API_KEY);
const ia = async (texto, sistema = IA_SISTEMA) => {
  if ($env.OPENROUTER_API_KEY) {
    const r = await http({ method: 'POST', url: `${$env.OPENROUTER_API_URL || 'https://openrouter.ai/api/v1'}/chat/completions`, timeout: 180000,
      headers: { Authorization: `Bearer ${$env.OPENROUTER_API_KEY}`, 'Content-Type': 'application/json', 'X-Title': 'monitorasir' },
      body: { model: $env.IA_MODELO || 'anthropic/claude-opus-5.5', max_tokens: 4000, reasoning: { effort: 'low' },
              messages: [{ role: 'system', content: sistema }, { role: 'user', content: texto }] } });
    if (r.error) throw new Error(`OpenRouter: ${r.error.message || JSON.stringify(r.error)}`);
    const msg = (r.choices && r.choices[0] && r.choices[0].message) || {};
    return String(msg.content || '').trim() || '_(sin respuesta)_';
  }
  if (!$env.ANTHROPIC_API_KEY) return null;
  const r = await http({ method: 'POST', url: `${$env.ANTHROPIC_API_URL || 'https://api.anthropic.com'}/v1/messages`, timeout: 180000,
    headers: { 'x-api-key': $env.ANTHROPIC_API_KEY, 'anthropic-version': '2026-10-21',
               'anthropic-beta': 'server-side-fallback-2026-07-01', 'content-type': 'application/json' },
    body: { model: $env.IA_MODELO || 'claude-opus-5-5', max_tokens: 16000, fallbacks: 'default',
            output_config: { effort: 'low' }, system: sistema, messages: [{ role: 'user', content: texto }] } });
  if (r.stop_reason === 'refusal') return '_La IA no ha podido analizar esto._';
  return (r.content || []).filter(b => b.type === 'text').map(b => b.text).join('\n').trim() || '_(sin respuesta)_';
};
// Métricas relevantes de una instancia para dárselas a la IA
const contextoInstancia = async instance => {
  const s = `instance="${instance}"`;
  const consultas = [
    ['Activo (up)', `up{${s}}`],
    ['Núcleos CPU', `count(node_cpu_seconds_total{mode="idle",${s}})`],
    ['CPU % últimos 5 min', `100 - avg(rate(node_cpu_seconds_total{mode="idle",${s}}[5m])) * 100`],
    ['CPU % hace 1 h', `100 - avg(rate(node_cpu_seconds_total{mode="idle",${s}}[5m] offset 1h)) * 100`],
    ['CPU % por modo', `sum by (mode) (rate(node_cpu_seconds_total{mode!="idle",${s}}[5m])) / scalar(count(node_cpu_seconds_total{mode="idle",${s}})) * 100`],
    ['Carga 1m', `node_load1{${s}}`], ['Carga 5m', `node_load5{${s}}`], ['Carga 15m', `node_load15{${s}}`],
    ['RAM usada %', `(1 - node_memory_MemAvailable_bytes{${s}} / node_memory_MemTotal_bytes{${s}}) * 100`],
    ['RAM total GB', `node_memory_MemTotal_bytes{${s}} / 1e9`],
    ['Swap usada GB', `(node_memory_SwapTotal_bytes{${s}} - node_memory_SwapFree_bytes{${s}}) / 1e9`],
    ['Disco usado % por montaje', `(1 - node_filesystem_avail_bytes{${s},${FS}} / node_filesystem_size_bytes{${s},${FS}}) * 100`],
    ['Disco: GB libres previstos en 24 h', `predict_linear(node_filesystem_avail_bytes{${s},${FS}}[6h], 86400) / 1e9`],
    ['Disco % tiempo ocupado (E/S)', `rate(node_disk_io_time_seconds_total{${s}}[5m]) * 100`],
    ['Red recibido MB/s', `rate(node_network_receive_bytes_total{${s},device!~"lo|veth.*|docker.*|br-.*"}[5m]) / 1e6`],
    ['Red enviado MB/s', `rate(node_network_transmit_bytes_total{${s},device!~"lo|veth.*|docker.*|br-.*"}[5m]) / 1e6`],
    ['Uptime horas', `(time() - node_boot_time_seconds{${s}}) / 3600`],
    ['Servicios systemd', `node_systemd_unit_state{${s},state=~"active|failed|inactive"} == 1`],
    ['Web: éxito', `probe_success{${s}}`], ['Web: segundos', `probe_duration_seconds{${s}}`],
    ['Web: código HTTP', `probe_http_status_code{${s}}`], ['Web: días hasta caducar SSL', `(probe_ssl_earliest_cert_expiry{${s}} - time()) / 86400`],
    ['Alertas activas', `ALERTS{${s},alertstate="firing"}`],
  ];
  if (instance === $env.INSTANCIA_LOCAL) {
    consultas.push(['Contenedores: CPU %', 'topk(5, sum by (name) (rate(container_cpu_usage_seconds_total{name!=""}[5m])) * 100)']);
    consultas.push(['Contenedores: RAM MB', 'topk(5, sum by (name) (container_memory_working_set_bytes{name!=""}) / 1e6)']);
  }
  const lineas = [];
  for (const [nombre, q] of consultas) {
    try {
      const r = await prom(q);
      if (!r.length) continue;
      lineas.push(`${nombre}: ` + r.slice(0, 12).map(x => {
        const et = Object.entries(x.metric).filter(([k]) => !['__name__', 'instance', 'job', 'instance_name', 'entorno', 'modulo'].includes(k)).map(([k, v]) => `${k}=${v}`).join(',');
        return `${et ? '[' + et + '] ' : ''}${Number(x.value[1]).toFixed(2)}`;
      }).join('; '));
    } catch (e) { /* consulta no aplicable */ }
  }
  return lineas.join('\n');
};
const analizarAlerta = async (labels, annotations, startsAt) => {
  const ctx = await contextoInstancia(labels.instance);
  return ia(`Alerta: ${labels.alertname} (gravedad ${labels.severity || '?'})
Servidor: ${labels.instance_name || ''} (${labels.instance})
Resumen: ${annotations.summary || ''}
Detalle: ${annotations.description || ''}
Activa desde: ${fmt(startsAt)} (hace ${dur(Date.now() - new Date(startsAt))})

Métricas actuales del servidor:
${ctx || '(sin métricas disponibles: puede que el servidor no responda)'}

Responde con tres apartados: *Qué pasa* (lenguaje sencillo), *Causa probable* y *Qué hacer* (pasos concretos, con comandos si aplica).`);
};

// ---- Resumen de estado de todos los servidores (comando /monitor y IA) ----
const porInst = rs => Object.fromEntries(rs.map(r => [r.metric.instance, Number(r.value[1])]));
const estadoServidores = async () => {
  const [up, cpu, mem, disco] = await Promise.all([
    prom('up{job="node"}'),
    prom('100 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100'),
    prom('(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100'),
    prom(`max by (instance) ((1 - node_filesystem_avail_bytes{${FS}} / node_filesystem_size_bytes{${FS}}) * 100)`),
  ]);
  const C = porInst(cpu), M = porInst(mem), D = porInst(disco);
  return up.map(s => ({ instance: s.metric.instance, nombre: s.metric.instance_name || s.metric.instance,
    entorno: s.metric.entorno, vivo: s.value[1] === '1', cpu: C[s.metric.instance], ram: M[s.metric.instance], disco: D[s.metric.instance] }))
    .sort((a, b) => a.nombre.localeCompare(b.nombre));
};
const pct = v => v === undefined || isNaN(v) ? '—' : `${v.toFixed(0)}%`;
const peorDe = s => Math.max(s.cpu || 0, s.ram || 0, s.disco || 0);
const semaforo = s => !s.vivo ? '🔴' : peorDe(s) > 85 ? '🔴' : peorDe(s) > 70 ? '🟠' : '🟢';
// =================================================================
'''
# Filtro de sistemas de ficheros reales (definido antes de COMMON)
COMMON = "const FS = 'fstype!~\"tmpfs|overlay|squashfs\",mountpoint!~\"/(snap|var/snap|run)(/.*)?\"';\n" + COMMON

# =====================================================================================
# 1. Alertas -> Slack (+BD, botones, auto-reparación, IA)
# =====================================================================================
ALERTAS = COMMON + r'''
const st = $getWorkflowStaticData('global');
st.hilos = st.hilos || {};
const body = $input.first().json.body || {};
const icon = { critical: '🔴', warning: '🟠', info: '🔵' };
const out = [];

for (const a of body.alerts || []) {
  const L = a.labels || {}, A = a.annotations || {};
  const sev = (L.severity || 'info').toLowerCase();
  const critica = sev === 'critical';
  const canal = critica ? $env.SLACK_CANAL_CRITICAS : $env.SLACK_CANAL_ALERTAS;
  const srv = L.instance_name || L.instance || 'desconocido';
  const hilo = st.hilos[a.fingerprint];
  const pie = context(`Instancia: \`${L.instance || '-'}\` · Entorno: ${L.entorno || '-'} · <${$env.GRAFANA_URL}/d/servidores|Grafana> · <${$env.ALERTMANAGER_PUBLIC_URL}/#/alerts|Alertmanager>`);

  if (a.status === 'firing') {
    if (hilo && hilo.startsAt === a.startsAt) {          // repetición -> en el hilo
      await enHilo(hilo.channel, hilo.ts, `🔁 Sigue activa desde hace ${dur(Date.now() - new Date(a.startsAt))}`);
      continue;
    }
    const titulo = `${icon[sev] || '⚪'} *${critica ? 'CRÍTICA' : 'AVISO'}* · ${L.alertname} · *${srv}*`;
    const text = `${critica ? '<!channel> ' : ''}${titulo}\n${A.summary || ''}\n${A.description || ''}\n_Desde ${fmt(a.startsAt)}_`;
    const blocks = [section(text), pie];
    if (interactivo) {
      const v = { a: L.alertname, i: L.instance, fp: a.fingerprint };
      const bs = [boton('🔇 Silenciar 1 h', 'silenciar', { ...v, h: 1 }), boton('🔇 24 h', 'silenciar', { ...v, h: 24 })];
      if (iaActiva) bs.push(boton('🤖 Analizar con IA', 'analizar', v, 'primary'));
      if (L.alertname === 'ServicioCaido' && L.name)
        bs.push(boton(`🔄 Reiniciar ${L.name.replace(/\.service$/, '')}`, 'reiniciar_servicio', { ...v, s: L.name }, 'danger', `Se ejecutará \`systemctl restart ${L.name}\` en *${srv}*.`));
      if (L.alertname === 'DiscoCasiLleno')
        bs.push(boton('🧹 Limpiar disco', 'limpiar_disco', { ...v, m: L.mountpoint }, 'danger', `Se limpiarán logs/caché en *${srv}*.`));
      blocks.splice(1, 0, { type: 'actions', elements: bs });
    }
    const r = await slack('chat.postMessage', { channel: canal, text, blocks });
    st.hilos[a.fingerprint] = { channel: r.channel || canal, ts: r.ts, startsAt: a.startsAt, titulo, pie, creado: Date.now() };

    await dbSeguro(`INSERT INTO incidencias (fingerprint, alerta, severidad, servidor, instancia, entorno, resumen, descripcion, inicio)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT (fingerprint, inicio) DO NOTHING`,
                   [a.fingerprint, L.alertname, sev, srv, L.instance, L.entorno, A.summary, A.description, a.startsAt]);

    let reparar = null;
    if (L.alertname === 'DiscoCasiLleno') reparar = 'limpiarDisco';
    if (L.alertname === 'ServicioCaido') reparar = 'reiniciarServicio';
    const analizar = critica && $env.IA_AUTO_CRITICAS === 'true' && iaActiva;
    if (reparar || analizar) out.push({ json: { fingerprint: a.fingerprint, labels: L, annotations: A, startsAt: a.startsAt, srv,
                                                channel: r.channel || canal, ts: r.ts, reparar, analizar } });
  } else {
    const t = `✅ *Resuelta* tras ${dur(new Date(a.endsAt) - new Date(a.startsAt))} · ${L.alertname} · *${srv}*`;
    if (hilo && hilo.ts) {
      await enHilo(hilo.channel, hilo.ts, t);
      const nuevo = `✅ ~${hilo.titulo.replace(/\*/g, '')}~  (resuelta ${fmt(a.endsAt)})`;
      await slack('chat.update', { channel: hilo.channel, ts: hilo.ts, text: nuevo, blocks: [section(nuevo), hilo.pie] });
    } else {
      await slack('chat.postMessage', { channel: canal, text: t });
    }
    const upd = await dbSeguro('UPDATE incidencias SET fin = $3 WHERE fingerprint = $1 AND inicio = $2 RETURNING id', [a.fingerprint, a.startsAt, a.endsAt]);
    if (!upd.length) await dbSeguro(`INSERT INTO incidencias (fingerprint, alerta, severidad, servidor, instancia, entorno, resumen, descripcion, inicio, fin)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT (fingerprint, inicio) DO UPDATE SET fin = EXCLUDED.fin`,
                   [a.fingerprint, L.alertname, sev, srv, L.instance, L.entorno, A.summary, A.description, a.startsAt, a.endsAt]);
    delete st.hilos[a.fingerprint];
  }
}
for (const [k, v] of Object.entries(st.hilos)) if (Date.now() - (v.creado || 0) > 7 * 864e5) delete st.hilos[k];
return out;
'''

AUTO_REPARAR = COMMON + r'''
for (const it of $input.all()) {
  const j = it.json;
  if (!j.reparar) continue;
  let res;
  try {
    res = j.reparar === 'limpiarDisco'
      ? await REPARAR.limpiarDisco(j.labels.instance, j.labels.mountpoint)
      : await REPARAR.reiniciarServicio(j.labels.instance, j.labels.name);
  } catch (e) {
    res = { ok: false, texto: `❌ no se pudo ejecutar (${e.message}). ¿Está preparado el servidor con scripts/instalar-node-exporter.sh?` };
  }
  await enHilo(j.channel, j.ts, `🛠️ *Auto-reparación* en *${j.srv}*: ${res.texto}`, { reply_broadcast: true });
  await actualizarIncidencia(j.fingerprint, 'reparacion', res.texto.replace(/[*`]/g, ''));
  await registrarAccion('auto', 'n8n', j.reparar, `${j.srv} (${j.labels.instance})`, res.texto, res.ok);
}
return $input.all();
'''

ANALISIS_IA = COMMON + r'''
for (const it of $input.all()) {
  const j = it.json;
  if (!j.analizar) continue;
  try {
    const txt = await analizarAlerta(j.labels, j.annotations, j.startsAt);
    if (!txt) continue;
    await enHilo(j.channel, j.ts, `🤖 *Análisis IA*\n${txt}`);
    await actualizarIncidencia(j.fingerprint, 'analisis_ia', txt);
  } catch (e) {
    await enHilo(j.channel, j.ts, `🤖 No se pudo hacer el análisis IA: ${e.message}`);
  }
}
return [{ json: { ok: true } }];
'''

# =====================================================================================
# 2. Escalado
# =====================================================================================
ESCALADO = COMMON + r'''
const st = $getWorkflowStaticData('global');
st.escaladas = st.escaladas || {};
const limite = Number($env.ESCALADO_MINUTOS || 15);
const alertas = await http({ url: `${$env.ALERTMANAGER_URL}/api/v2/alerts`, qs: { active: true, silenced: false, inhibited: false } });
const activas = new Set(); let n = 0;
for (const a of alertas) {
  if ((a.labels.severity || '') !== 'critical') continue;
  const key = `${a.fingerprint}|${a.startsAt}`;
  activas.add(key);
  const min = (Date.now() - new Date(a.startsAt)) / 60000;
  if (min < limite || st.escaladas[key]) continue;
  const srv = a.labels.instance_name || a.labels.instance;
  const text = `<!channel> ⏫ *ESCALADO* · ${a.labels.alertname} en *${srv}* lleva *${Math.round(min)} min* sin resolver.\n${a.annotations.summary || ''}`;
  const blocks = [section(text)];
  if (interactivo) blocks.push({ type: 'actions', elements: [
    boton('🙋 Me encargo (silenciar 2 h)', 'silenciar', { a: a.labels.alertname, i: a.labels.instance, fp: a.fingerprint, h: 2 }, 'primary'),
    ...(iaActiva ? [boton('🤖 Analizar con IA', 'analizar', { a: a.labels.alertname, i: a.labels.instance, fp: a.fingerprint })] : []) ] });
  blocks.push(context(`Silenciarla detiene los avisos mientras alguien la arregla · <${$env.ALERTMANAGER_PUBLIC_URL}/#/alerts|Alertmanager>`));
  await slack('chat.postMessage', { channel: $env.SLACK_CANAL_CRITICAS, text, blocks });
  await actualizarIncidencia(a.fingerprint, 'escalada', true);
  st.escaladas[key] = Date.now(); n++;
}
for (const k of Object.keys(st.escaladas)) if (!activas.has(k)) delete st.escaladas[k];
return [{ json: { criticasActivas: activas.size, escaladasAhora: n } }];
'''

# =====================================================================================
# 3. Auto-reparación de contenedores
# =====================================================================================
AUTOHEAL = COMMON + r'''
const D = $env.DOCKER_API_URL;
const lista = ($env.AUTOHEAL_CONTAINERS || '').split(',').map(s => s.trim()).filter(Boolean);
const todos = lista.includes('*');
const st = $getWorkflowStaticData('global');
st.reinicios = st.reinicios || {}; st.rendido = st.rendido || {};
const MAX = 3;
const res = [];
const contenedores = await http({ url: `${D}/containers/json`, qs: { all: true } });

for (const c of contenedores) {
  const name = (c.Names[0] || '').replace(/^\//, '');
  if (!todos && !lista.includes(name)) continue;
  const m = /Exited \((\d+)\)/.exec(c.Status || '');
  const caido = c.State === 'exited' && m && m[1] !== '0';
  const enfermo = /\(unhealthy\)/.test(c.Status || '');
  if (!caido && !enfermo) { delete st.rendido[name]; continue; }

  const hist = (st.reinicios[name] || []).filter(t => Date.now() - t < 3600e3);
  if (hist.length >= MAX) {
    if (!st.rendido[name]) {
      const text = `<!channel> 🆘 *${name}* sigue caído tras ${MAX} reinicios automáticos en la última hora. Revisa: \`docker logs ${name}\``;
      const blocks = [section(text)];
      if (interactivo) blocks.push({ type: 'actions', elements: [boton('🔄 Reintentar ahora', 'reiniciar_contenedor', { id: c.Id, n: name }, 'danger')] });
      await slack('chat.postMessage', { channel: $env.SLACK_CANAL_CRITICAS, text, blocks });
      st.rendido[name] = Date.now();
    }
    continue;
  }
  const motivo = caido ? `caído (código de salida ${m[1]})` : 'en estado *unhealthy*';
  let r;
  try { r = await REPARAR.reiniciarContenedor(c.Id); } catch (e) { r = { ok: false, texto: `❌ error: ${e.message}` }; }
  hist.push(Date.now()); st.reinicios[name] = hist;
  await slack('chat.postMessage', { channel: r.ok ? $env.SLACK_CANAL_ALERTAS : $env.SLACK_CANAL_CRITICAS,
    text: `🛠️ *Auto-reparación*: *${name}* estaba ${motivo} → ${r.texto} (intento ${hist.length}/${MAX} en la última hora)` });
  await registrarAccion('auto', 'n8n', 'reiniciar contenedor', name, `${motivo} → ${r.texto}`, r.ok);
  res.push({ json: { name, ok: r.ok } });
}
return res.length ? res : [{ json: { revisados: contenedores.length, reparados: 0 } }];
'''

# =====================================================================================
# 4. Informe diario
# =====================================================================================
INFORME = COMMON + r'''
const [up, disp, cpuMed, cpuMax, mem, disco, uptime, lleno, disparadas, topMem, webs, ssl] = await Promise.all([
  prom('up{job="node"}'),
  prom('avg_over_time(up{job="node"}[24h]) * 100'),
  prom('avg_over_time((100 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)[24h:5m])'),
  prom('max_over_time((100 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)[24h:5m])'),
  prom('(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100'),
  prom(`max by (instance) ((1 - node_filesystem_avail_bytes{${FS}} / node_filesystem_size_bytes{${FS}}) * 100)`),
  prom('time() - node_boot_time_seconds'),
  prom(`predict_linear(node_filesystem_avail_bytes{${FS}}[6h], 7 * 86400) < 0`),
  prom('count by (alertname) (max_over_time(ALERTS{alertstate="firing"}[24h]))'),
  prom('topk(5, sum by (name) (container_memory_working_set_bytes{name!=""}))'),
  prom('avg_over_time(probe_success{job="blackbox"}[24h]) * 100'),
  prom('(probe_ssl_earliest_cert_expiry{job="blackbox"} - time()) / 86400 < 30'),
]);
const activas = await http({ url: `${$env.ALERTMANAGER_URL}/api/v2/alerts`, qs: { active: true, silenced: false } });
const inc = (await dbSeguro(`SELECT count(*)::int AS n, coalesce(avg(duracion_seg),0)::int AS mttr,
  count(*) FILTER (WHERE escalada)::int AS esc FROM incidencias WHERE inicio > now() - interval '24 hours'`))[0] || {};
const rep = (await dbSeguro(`SELECT count(*)::int AS n FROM acciones WHERE origen='auto' AND fecha > now() - interval '24 hours'`))[0] || {};

const D = porInst(disp), CM = porInst(cpuMed), CX = porInst(cpuMax), M = porInst(mem), DK = porInst(disco), U = porInst(uptime);
const f = (v, s = '%') => v === undefined || isNaN(v) ? '—' : `${v.toFixed(1)}${s}`;
const bloques = [{ type: 'header', text: { type: 'plain_text', text: `📊 Informe diario · ${new Date().toLocaleDateString('es-ES', { timeZone: TZ })}` } }];
let caidos = 0;
for (const s of up.sort((a, b) => (a.metric.instance_name || '').localeCompare(b.metric.instance_name || ''))) {
  const i = s.metric.instance, nombre = s.metric.instance_name || i, vivo = s.value[1] === '1';
  if (!vivo) caidos++;
  const peor = Math.max(M[i] || 0, DK[i] || 0, CM[i] || 0);
  const estado = !vivo ? '🔴 CAÍDO' : peor > 85 ? '🔴' : peor > 70 ? '🟠' : '🟢';
  bloques.push({ type: 'section', text: { type: 'mrkdwn', text: `*${estado} ${nombre}*  \`${i}\`` }, fields: [
    { type: 'mrkdwn', text: `*Disponibilidad 24h:* ${f(D[i])}` }, { type: 'mrkdwn', text: `*Uptime:* ${U[i] === undefined ? '—' : dur(U[i] * 1000)}` },
    { type: 'mrkdwn', text: `*CPU media / pico:* ${f(CM[i])} / ${f(CX[i])}` }, { type: 'mrkdwn', text: `*RAM ahora:* ${f(M[i])}` },
    { type: 'mrkdwn', text: `*Disco más lleno:* ${f(DK[i])}` } ] });
}
bloques.push({ type: 'divider' });
bloques.push(section(`*🚨 Últimas 24 h:* ${inc.n || 0} incidencias${inc.n ? ` (resolución media ${dur((inc.mttr || 0) * 1000)}, ${inc.esc || 0} escaladas)` : ''} · ${rep.n || 0} reparaciones automáticas
*Tipos:* ${disparadas.length ? disparadas.map(r => `${r.metric.alertname} (${r.value[1]})`).join(', ') : 'ninguna 🎉'}
*Activas ahora:* ${activas.length}${caidos ? ` · *Servidores caídos:* ${caidos}` : ''}`));
if (webs.length) {
  const malas = webs.filter(w => Number(w.value[1]) < 99.9);
  bloques.push(section(`*🌐 Webs (${webs.length})* — ${malas.length ? malas.map(w => `${w.metric.instance}: ${Number(w.value[1]).toFixed(2)}%`).join(', ') : 'todas al 100% ✅'}`));
}
const avisos = [];
for (const r of lleno) avisos.push(`💽 *${r.metric.instance_name || r.metric.instance}*: \`${r.metric.mountpoint}\` se llenará en menos de 7 días`);
for (const r of ssl) avisos.push(`🔐 Certificado de *${r.metric.instance}* caduca en ${Math.round(Number(r.value[1]))} días`);
if (avisos.length) bloques.push(section(`*🔮 Atención próximamente*\n${avisos.join('\n')}`));
if (topMem.length) bloques.push(section(`*🐳 Contenedores que más RAM usan*\n${topMem.map(r => `• ${r.metric.name}: ${(Number(r.value[1]) / 1024 ** 2).toFixed(0)} MB`).join('\n')}`));
bloques.push(context(`<${$env.GRAFANA_URL}/d/servidores|Servidores> · <${$env.GRAFANA_URL}/d/webs|Webs> · <${$env.GRAFANA_URL}/d/incidencias|Incidencias>`));
await slack('chat.postMessage', { channel: $env.SLACK_CANAL_ALERTAS, text: 'Informe diario de servidores', blocks: bloques });
return [{ json: { servidores: up.length, caidos, alertas24h: disparadas.length } }];
'''

# =====================================================================================
# 5. Slack interactivo: botones y comando /monitor
# =====================================================================================
SLACK_ENTRADA = COMMON + r'''
const crypto = require('crypto');
const it = $input.first();
const h = it.json.headers || {};
const deny = (status, text) => [{ json: { status, respuesta: { text }, tarea: null } }];
if (!$env.SLACK_SIGNING_SECRET) return deny(503, 'Falta SLACK_SIGNING_SECRET en .env');

// --- Verificar que la petición viene de Slack (firma HMAC) ---
let raw = '';
try { raw = (await this.helpers.getBinaryDataBuffer(0, 'data')).toString('utf8'); } catch (e) { return deny(400, 'sin cuerpo'); }
const ts = Number(h['x-slack-request-timestamp'] || 0);
if (Math.abs(Date.now() / 1000 - ts) > 300) return deny(401, 'petición caducada');
const esperado = 'v0=' + crypto.createHmac('sha256', $env.SLACK_SIGNING_SECRET).update(`v0:${ts}:${raw}`).digest('hex');
const firma = String(h['x-slack-signature'] || '');
if (firma.length !== esperado.length || !crypto.timingSafeEqual(Buffer.from(firma), Buffer.from(esperado))) return deny(401, 'firma no válida');

const p = { ...require('querystring').parse(raw) };
const ok = (respuesta, tarea = null) => [{ json: { status: 200, respuesta, tarea } }];
const efimero = text => ({ response_type: 'ephemeral', text });

// --- Botones ---
if (p.payload) {
  const pl = JSON.parse(p.payload);
  if (pl.type !== 'block_actions') return ok({});
  const ac = pl.actions[0] || {};
  if (!ac.value) return ok({});  // botones de enlace
  return ok({}, { tipo: 'boton', accion: String(ac.action_id).split(':')[0], valor: JSON.parse(ac.value),
                  usuario: pl.user.username || pl.user.name || pl.user.id, canal: pl.channel && pl.channel.id,
                  hilo: (pl.message && (pl.message.thread_ts || pl.message.ts)) || (pl.container && pl.container.message_ts),
                  response_url: pl.response_url });
}

// --- Comando /monitor ---
const usuario = p.user_name || p.user_id;
const [sub = 'ayuda', ...args] = String(p.text || '').trim().split(/\s+/).filter(Boolean);
const buscar = (lista, q) => lista.find(s => s.nombre.toLowerCase() === q.toLowerCase() || s.instance === q) ||
                             lista.find(s => s.nombre.toLowerCase().includes(q.toLowerCase()) || s.instance.includes(q));
const AYUDA = `*Comandos de /monitor*
• \`/monitor estado\` — resumen de todos los servidores
• \`/monitor estado <servidor>\` — detalle de un servidor
• \`/monitor cpu\` · \`ram\` · \`disco\` — ranking de servidores
• \`/monitor alertas\` — alertas activas
• \`/monitor webs\` — estado de las webs vigiladas
• \`/monitor incidencias [días]\` — resumen del histórico (7 días por defecto)
• \`/monitor silenciar <alerta> [servidor] [horas]\` — silenciar una alerta
• \`/monitor reiniciar <servidor> <servicio>\` — reiniciar un servicio por SSH
• \`/monitor informe\` — enviar ahora el informe diario
• \`/monitor ia <pregunta>\` — preguntar a la IA sobre el estado actual`;

try {
switch (sub.toLowerCase()) {
  case 'estado': {
    const lista = await estadoServidores();
    if (!args.length) return ok(efimero(`*Estado de ${lista.length} servidores*\n` + lista.map(s =>
      `${semaforo(s)} *${s.nombre}* — ${s.vivo ? `CPU ${pct(s.cpu)} · RAM ${pct(s.ram)} · Disco ${pct(s.disco)}` : 'NO RESPONDE'}`).join('\n')));
    const s = buscar(lista, args[0]);
    if (!s) return ok(efimero(`No encuentro el servidor "${args[0]}". Prueba \`/monitor estado\`.`));
    const det = await contextoInstancia(s.instance);
    return ok(efimero(`${semaforo(s)} *${s.nombre}* (\`${s.instance}\`)\n\`\`\`${det.slice(0, 2800)}\`\`\``));
  }
  case 'cpu': case 'ram': case 'disco': {
    const k = sub.toLowerCase(); const lista = (await estadoServidores()).filter(s => s.vivo).sort((a, b) => (b[k] || 0) - (a[k] || 0));
    return ok(efimero(`*Ranking de ${k.toUpperCase()}*\n` + lista.map((s, i) => `${i + 1}. ${semaforo(s)} *${s.nombre}*: ${pct(s[k])}`).join('\n')));
  }
  case 'alertas': {
    const al = await http({ url: `${$env.ALERTMANAGER_URL}/api/v2/alerts`, qs: { active: true } });
    if (!al.length) return ok(efimero('✅ No hay alertas activas.'));
    return ok(efimero(`*${al.length} alertas activas*\n` + al.map(a => `${a.labels.severity === 'critical' ? '🔴' : '🟠'} *${a.labels.alertname}* · ${a.labels.instance_name || a.labels.instance} · hace ${dur(Date.now() - new Date(a.startsAt))}${a.status.silencedBy.length ? ' 🔇' : ''}`).join('\n')));
  }
  case 'webs': {
    const [okw, t, ssl] = await Promise.all([prom('probe_success{job="blackbox"}'), prom('probe_duration_seconds{job="blackbox"}'), prom('(probe_ssl_earliest_cert_expiry{job="blackbox"} - time()) / 86400')]);
    if (!okw.length) return ok(efimero('No hay webs configuradas (prometheus/webs/webs.yml).'));
    const T = porInst(t), S = porInst(ssl);
    return ok(efimero('*Webs y servicios*\n' + okw.map(w => `${w.value[1] === '1' ? '🟢' : '🔴'} ${w.metric.instance} — ${(T[w.metric.instance] || 0).toFixed(2)} s${S[w.metric.instance] !== undefined ? ` · SSL ${Math.round(S[w.metric.instance])} días` : ''}`).join('\n')));
  }
  case 'incidencias': {
    const d = Math.min(365, Number(args[0]) || 7);
    const [r] = await db(`SELECT count(*)::int n, count(*) FILTER (WHERE fin IS NULL)::int abiertas, coalesce(avg(duracion_seg),0)::int mttr FROM incidencias WHERE inicio > now() - make_interval(days => $1)`, [d]);
    const top = await db(`SELECT servidor, count(*)::int n FROM incidencias WHERE inicio > now() - make_interval(days => $1) GROUP BY 1 ORDER BY 2 DESC LIMIT 5`, [d]);
    return ok(efimero(`*Incidencias últimos ${d} días:* ${r.n} (${r.abiertas} abiertas) · resolución media ${dur(r.mttr * 1000)}\n${top.map(x => `• ${x.servidor}: ${x.n}`).join('\n')}\n<${$env.GRAFANA_URL}/d/incidencias|Ver histórico en Grafana>`));
  }
  case 'silenciar': {
    if (!args[0]) return ok(efimero('Uso: `/monitor silenciar <alerta> [servidor] [horas]`'));
    let horas = 1, srv = null;
    for (const x of args.slice(1)) { if (/^\d+$/.test(x)) horas = Math.min(168, Number(x)); else srv = x; }
    let instance = null;
    if (srv) { const s = buscar(await estadoServidores(), srv); instance = s ? s.instance : srv; }
    const r = await silenciar({ alertname: args[0], instance }, horas, usuario);
    await registrarAccion('comando', usuario, 'silenciar', `${args[0]} ${instance || '(todas)'}`, `${horas} h`, true);
    return ok({ response_type: 'in_channel', text: `🔇 *${usuario}* ha silenciado *${args[0]}*${instance ? ` en ${srv}` : ''} durante ${horas} h (hasta las ${hora(r.hasta)}).` });
  }
  case 'reiniciar': {
    if (args.length < 2) return ok(efimero('Uso: `/monitor reiniciar <servidor> <servicio>`'));
    const s = buscar(await estadoServidores(), args[0]);
    if (!s) return ok(efimero(`No encuentro el servidor "${args[0]}".`));
    return ok({ response_type: 'in_channel', text: `⏳ *${usuario}* está reiniciando \`${args[1]}\` en *${s.nombre}*…` },
              { tipo: 'reiniciar', instance: s.instance, nombre: s.nombre, servicio: args[1], usuario, response_url: p.response_url });
  }
  case 'informe':
    return ok(efimero('⏳ Generando el informe diario…'), { tipo: 'informe' });
  case 'ia': {
    if (!iaActiva) return ok(efimero('La IA no está configurada (falta OPENROUTER_API_KEY en .env).'));
    const pregunta = args.join(' ') || '¿Cómo están los servidores? ¿Hay algo preocupante?';
    return ok({ response_type: 'in_channel', text: `🤖 *${usuario}* pregunta: _${pregunta}_\n⏳ Analizando…` },
              { tipo: 'ia', pregunta, usuario, response_url: p.response_url });
  }
  default:
    return ok(efimero(AYUDA));
}
} catch (e) { return ok(efimero(`❌ Error: ${e.message}`)); }
'''

SLACK_TAREA = COMMON + r'''
const t = $input.first().json.tarea;
if (!t) return [{ json: { nada: true } }];
const responder = (text, tipo = 'in_channel') => http({ method: 'POST', url: t.response_url, body: { response_type: tipo, replace_original: false, text } });

if (t.tipo === 'boton') {
  const v = t.valor;
  const decir = text => enHilo(t.canal, t.hilo, text);
  try {
    switch (t.accion) {
      case 'silenciar': {
        const r = await silenciar({ alertname: v.a, instance: v.i }, v.h, t.usuario);
        await decir(`🔇 Silenciada ${v.h} h por ${t.usuario} (hasta las ${hora(r.hasta)}).`);
        if (v.fp) await actualizarIncidencia(v.fp, 'silenciada_por', t.usuario);
        await registrarAccion('slack', t.usuario, 'silenciar', `${v.a} ${v.i}`, `${v.h} h`, true);
        break;
      }
      case 'analizar': {
        await decir(`🤖 Analizando a petición de ${t.usuario}…`);
        const al = (await http({ url: `${$env.ALERTMANAGER_URL}/api/v2/alerts`, qs: { active: true } })).find(a => a.fingerprint === v.fp)
                || { labels: { alertname: v.a, instance: v.i }, annotations: {}, startsAt: new Date().toISOString() };
        const txt = await analizarAlerta(al.labels, al.annotations, al.startsAt);
        await decir(`🤖 *Análisis IA*\n${txt}`);
        if (v.fp) await actualizarIncidencia(v.fp, 'analisis_ia', txt);
        break;
      }
      case 'reiniciar_servicio': case 'limpiar_disco': {
        await decir(`⏳ ${t.usuario} ha pedido ${t.accion === 'limpiar_disco' ? 'limpiar el disco' : `reiniciar ${v.s}`}…`);
        const r = t.accion === 'limpiar_disco' ? await REPARAR.limpiarDisco(v.i, v.m) : await REPARAR.reiniciarServicio(v.i, v.s);
        await decir(`🛠️ ${r.texto}`);
        if (v.fp) await actualizarIncidencia(v.fp, 'reparacion', `${t.usuario}: ${r.texto.replace(/[*`]/g, '')}`);
        await registrarAccion('slack', t.usuario, t.accion, v.i, r.texto, r.ok);
        break;
      }
      case 'reiniciar_contenedor': {
        await decir(`⏳ ${t.usuario} está reintentando arrancar ${v.n}…`);
        const r = await REPARAR.reiniciarContenedor(v.id);
        await decir(`🛠️ *${v.n}*: ${r.texto}`);
        await registrarAccion('slack', t.usuario, 'reiniciar contenedor', v.n, r.texto, r.ok);
        break;
      }
    }
  } catch (e) { await decir(`❌ Error: ${e.message}`); }
  return [{ json: { hecho: t.accion } }];
}

if (t.tipo === 'reiniciar') {
  let r;
  try { r = await REPARAR.reiniciarServicio(t.instance, t.servicio); } catch (e) { r = { ok: false, texto: `❌ no se pudo conectar por SSH: ${e.message}` }; }
  await responder(`🛠️ *${t.nombre}*: ${r.texto}`);
  await registrarAccion('comando', t.usuario, 'reiniciar servicio', `${t.nombre} ${t.servicio}`, r.texto, r.ok);
}
if (t.tipo === 'informe') await http({ method: 'POST', url: 'http://localhost:5678/webhook/informe', body: {} });
if (t.tipo === 'ia') {
  try {
    const lista = await estadoServidores();
    const al = await http({ url: `${$env.ALERTMANAGER_URL}/api/v2/alerts`, qs: { active: true } });
    const [inc] = await dbSeguro(`SELECT count(*)::int n FROM incidencias WHERE inicio > now() - interval '7 days'`);
    const ultimas = await dbSeguro(`SELECT alerta, servidor, inicio, duracion_seg FROM incidencias ORDER BY inicio DESC LIMIT 15`);
    const mencionados = lista.filter(s => t.pregunta.toLowerCase().includes(s.nombre.toLowerCase()));
    let detalle = '';
    for (const s of mencionados.slice(0, 3)) detalle += `\n--- Detalle de ${s.nombre} ---\n${await contextoInstancia(s.instance)}\n`;
    const txt = await ia(`Pregunta del equipo: ${t.pregunta}

Servidores (CPU/RAM/disco actuales):
${lista.map(s => `- ${s.nombre} (${s.instance}, ${s.entorno || 'sin entorno'}): ${s.vivo ? `CPU ${pct(s.cpu)}, RAM ${pct(s.ram)}, disco más lleno ${pct(s.disco)}` : 'NO RESPONDE'}`).join('\n')}

Alertas activas (${al.length}):
${al.map(a => `- ${a.labels.alertname} en ${a.labels.instance_name || a.labels.instance} desde hace ${dur(Date.now() - new Date(a.startsAt))}: ${a.annotations.summary || ''}`).join('\n') || 'ninguna'}

Incidencias últimos 7 días: ${inc ? inc.n : '?'}. Últimas:
${ultimas.map(u => `- ${fmt(u.inicio)} ${u.alerta} en ${u.servidor} (${u.duracion_seg ? dur(u.duracion_seg * 1000) : 'abierta'})`).join('\n') || 'ninguna'}
${detalle}`);
    await responder(`🤖 *Respuesta para ${t.usuario}*\n${txt}`);
  } catch (e) { await responder(`🤖 Error al consultar la IA: ${e.message}`, 'ephemeral'); }
}
return [{ json: { hecho: t.tipo } }];
'''

# =====================================================================================
# 6. Informe mensual
# =====================================================================================
MENSUAL = COMMON + r'''
// Mes anterior completo; si se lanza a mano (webhook): últimos 30 días
const ahora = new Date();
let ini = new Date(ahora.getFullYear(), ahora.getMonth() - 1, 1), fin = new Date(ahora.getFullYear(), ahora.getMonth(), 1);
const manual = !!$input.first().json.body;
if (manual) { fin = ahora; ini = new Date(ahora.getTime() - 30 * 864e5); }
const dias = Math.max(1, Math.round((fin - ini) / 864e5));
const t = fin.getTime() / 1000;
const titulo = manual ? 'últimos 30 días' : ini.toLocaleDateString('es-ES', { month: 'long', year: 'numeric', timeZone: TZ });

const [disp, webs, cpu] = await Promise.all([
  prom(`avg_over_time(up{job="node"}[${dias}d]) * 100`, t),
  prom(`avg_over_time(probe_success{job="blackbox"}[${dias}d]) * 100`, t),
  prom(`avg_over_time((100 - avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100)[${dias}d:15m])`, t),
]);
const C = porInst(cpu);
const P = [ini.toISOString(), fin.toISOString()];
const [tot] = await dbSeguro(`SELECT count(*)::int n, count(*) FILTER (WHERE severidad='critical')::int criticas,
   coalesce(sum(duracion_seg),0)::int total, coalesce(avg(duracion_seg),0)::int mttr, count(*) FILTER (WHERE escalada)::int escaladas,
   count(*) FILTER (WHERE reparacion IS NOT NULL)::int reparadas FROM incidencias WHERE inicio >= $1 AND inicio < $2`, P);
const porSrv = await dbSeguro(`SELECT servidor, count(*)::int n, coalesce(sum(duracion_seg),0)::int total FROM incidencias
   WHERE inicio >= $1 AND inicio < $2 GROUP BY 1 ORDER BY 2 DESC LIMIT 10`, P);
const porTipo = await dbSeguro(`SELECT alerta, count(*)::int n FROM incidencias WHERE inicio >= $1 AND inicio < $2 GROUP BY 1 ORDER BY 2 DESC LIMIT 5`, P);
const [acc] = await dbSeguro(`SELECT count(*) FILTER (WHERE origen='auto')::int auto, count(*) FILTER (WHERE origen<>'auto')::int manual,
   count(*) FILTER (WHERE ok)::int ok FROM acciones WHERE fecha >= $1 AND fecha < $2`, P);

const SLA = 99.9;
const filasDisp = disp.sort((a, b) => Number(a.value[1]) - Number(b.value[1])).map(r => ({ n: r.metric.instance_name || r.metric.instance, v: Number(r.value[1]), cpu: C[r.metric.instance] }));
const filasWebs = webs.map(r => ({ n: r.metric.instance, v: Number(r.value[1]) }));
const T = tot || {};
const bloques = [
  { type: 'header', text: { type: 'plain_text', text: `📅 Informe de disponibilidad · ${titulo}` } },
  section(`*🖥️ Servidores* (objetivo ${SLA}%)\n${filasDisp.map(f => `${f.v >= SLA ? '🟢' : f.v >= 99 ? '🟠' : '🔴'} *${f.n}*: ${f.v.toFixed(3)}% · CPU media ${pct(f.cpu)}`).join('\n') || 'sin datos'}`),
];
if (filasWebs.length) bloques.push(section(`*🌐 Webs*\n${filasWebs.map(f => `${f.v >= SLA ? '🟢' : '🔴'} ${f.n}: ${f.v.toFixed(3)}%`).join('\n')}`));
bloques.push(section(`*🚨 Incidencias:* ${T.n || 0} (${T.criticas || 0} críticas, ${T.escaladas || 0} escaladas)
*Tiempo total afectado:* ${dur((T.total || 0) * 1000)} · *Resolución media (MTTR):* ${dur((T.mttr || 0) * 1000)}
*Acciones:* ${acc ? acc.auto : 0} reparaciones automáticas, ${acc ? acc.manual : 0} desde Slack (${acc ? acc.ok : 0} con éxito)`));
if (porSrv.length) bloques.push(section(`*Servidores con más incidencias*\n${porSrv.map(s => `• ${s.servidor}: ${s.n} (${dur(s.total * 1000)})`).join('\n')}`));
if (porTipo.length) bloques.push(section(`*Alertas más frecuentes*\n${porTipo.map(s => `• ${s.alerta}: ${s.n}`).join('\n')}`));

let resumen = null;
try {
  resumen = await ia(`Escribe un resumen ejecutivo (máximo 120 palabras) del periodo "${titulo}" de monitorización para el responsable del equipo: valora la disponibilidad frente al objetivo del ${SLA}%, destaca los problemas recurrentes y propone 2-3 mejoras concretas.
Disponibilidad de servidores: ${JSON.stringify(filasDisp)}
Disponibilidad de webs: ${JSON.stringify(filasWebs)}
Incidencias: ${JSON.stringify(T)}; por servidor: ${JSON.stringify(porSrv)}; por tipo: ${JSON.stringify(porTipo)}; acciones: ${JSON.stringify(acc)}`);
} catch (e) { /* sin IA */ }
if (resumen) bloques.push(section(`*🤖 Valoración*\n${resumen}`));
bloques.push(context(`<${$env.GRAFANA_URL}/d/incidencias|Histórico de incidencias en Grafana>`));
await slack('chat.postMessage', { channel: $env.SLACK_CANAL_ALERTAS, text: `Informe de disponibilidad · ${titulo}`, blocks: bloques });
return [{ json: { periodo: titulo, incidencias: T.n || 0 } }];
'''

# =====================================================================================
def code(id_, name, js, x, y=0):
    return {"id": id_, "name": name, "type": "n8n-nodes-base.code", "typeVersion": 2,
            "position": [x, y], "parameters": {"jsCode": js.strip()}}

def webhook(id_, name, path, x=0, y=0, mode="onReceived", raw=False):
    return {"id": id_, "name": name, "type": "n8n-nodes-base.webhook", "typeVersion": 2,
            "position": [x, y], "webhookId": path,
            "parameters": {"httpMethod": "POST", "path": path, "responseMode": mode,
                           "options": {"rawBody": True} if raw else {}}}

def schedule(id_, name, rule, y=0):
    return {"id": id_, "name": name, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2,
            "position": [0, y], "parameters": {"rule": {"interval": [rule]}}}

def respond(id_, name, x):
    return {"id": id_, "name": name, "type": "n8n-nodes-base.respondToWebhook", "typeVersion": 1.1,
            "position": [x, 0], "parameters": {"respondWith": "json", "responseBody": "={{ JSON.stringify($json.respuesta || {}) }}",
                                               "options": {"responseCode": "={{ $json.status || 200 }}"}}}

def chain(*names):
    c = {}
    for a, b in zip(names, names[1:]):
        c.setdefault(a, {"main": [[]]})["main"][0].append({"node": b, "type": "main", "index": 0})
    return c

def into(target, *trig):
    return {t: {"main": [[{"node": target, "type": "main", "index": 0}]]} for t in trig}

def wf(id_, name, nodes, connections):
    return {"id": id_, "name": name, "active": False, "nodes": nodes, "connections": connections,
            "settings": {"executionOrder": "v1", "timezone": "Europe/Madrid"}}

N1 = ("Webhook Alertmanager", "Slack + histórico (canal según gravedad, hilos, botones)",
      "Auto-reparación (disco / servicios por SSH)", "Análisis IA de alertas críticas")
N5 = ("Webhook Slack", "Verificar firma y responder rápido", "Responder a Slack", "Ejecutar acción (silenciar, IA, SSH…)")
flows = {
  "1-alertas-slack.json": wf("alertasSlack0001", "1 · Alertas Prometheus → Slack", [
      webhook("w1", N1[0], "alertmanager"), code("c1", N1[1], ALERTAS, 300),
      code("c2", N1[2], AUTO_REPARAR, 600), code("c3", N1[3], ANALISIS_IA, 900)], chain(*N1)),
  "2-escalado.json": wf("monEscalado00001", "2 · Escalado de alertas críticas", [
      schedule("s1", "Cada 5 minutos", {"field": "minutes", "minutesInterval": 5}),
      webhook("w1", "Ejecutar ahora (webhook)", "escalado", 0, 200),
      code("c1", "Escalar críticas sin resolver", ESCALADO, 300)],
      into("Escalar críticas sin resolver", "Cada 5 minutos", "Ejecutar ahora (webhook)")),
  "3-autoheal.json": wf("monAutoheal00001", "3 · Auto-reparación de contenedores", [
      schedule("s1", "Cada minuto", {"field": "minutes", "minutesInterval": 1}),
      webhook("w1", "Ejecutar ahora (webhook)", "autoheal", 0, 200),
      code("c1", "Reiniciar contenedores caídos", AUTOHEAL, 300)],
      into("Reiniciar contenedores caídos", "Cada minuto", "Ejecutar ahora (webhook)")),
  "4-informe-diario.json": wf("monInforme000001", "4 · Informe diario a Slack", [
      schedule("s1", "Todos los días 08:00", {"field": "cronExpression", "expression": "0 8 * * *"}),
      webhook("w1", "Ejecutar ahora (webhook)", "informe", 0, 200),
      code("c1", "Generar y enviar informe", INFORME, 300)],
      into("Generar y enviar informe", "Todos los días 08:00", "Ejecutar ahora (webhook)")),
  "5-slack-interactivo.json": wf("monSlackInter001", "5 · Slack interactivo (botones y /monitor)", [
      webhook("w1", N5[0], "slack", mode="responseNode", raw=True), code("c1", N5[1], SLACK_ENTRADA, 300),
      respond("r1", N5[2], 600), code("c2", N5[3], SLACK_TAREA, 900)], chain(*N5)),
  "6-informe-mensual.json": wf("monMensual000001", "6 · Informe mensual de disponibilidad", [
      schedule("s1", "Día 1 de cada mes 09:00", {"field": "cronExpression", "expression": "0 9 1 * *"}),
      webhook("w1", "Ejecutar ahora (webhook)", "informe-mensual", 0, 200),
      code("c1", "Generar informe mensual", MENSUAL, 300)],
      into("Generar informe mensual", "Día 1 de cada mes 09:00", "Ejecutar ahora (webhook)")),
}
os.makedirs(OUT, exist_ok=True)
for fn, w in flows.items():
    json.dump(w, open(os.path.join(OUT, fn), "w"), indent=2, ensure_ascii=False)
print("\n".join(flows))
