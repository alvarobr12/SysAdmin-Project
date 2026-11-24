# monitorasir — Monitorización de servidores

Prometheus + Grafana + Alertmanager + n8n + Slack + IA (Claude).

## Componentes
| Servicio          | URL                   | Función |
|-------------------|-----------------------|---------|
| Grafana           | http://localhost:3000 | Dashboards: *Servidores*, *Webs y servicios*, *Histórico de incidencias* |
| Prometheus        | http://localhost:9090 | Recoge y guarda las métricas (40 días) |
| Alertmanager      | http://localhost:9093 | Agrupa las alertas, silencios |
| n8n               | http://localhost:5678 | Automatización (6 workflows) |
| node-exporter     | :9100                 | Métricas del host local |
| cAdvisor          | :8080                 | Métricas de contenedores |
| blackbox-exporter | (interno)             | Comprueba webs (HTTP + SSL), puertos TCP y ping |
| incidencias-db    | (interno)             | PostgreSQL con el histórico de incidencias y acciones |
| docker-proxy      | (interno)             | Acceso limitado a Docker para n8n |
| slack-socket      | (interno)             | Conector Socket Mode: botones y `/monitor` sin exponer nada a internet |

```bash
docker compose up -d
bash scripts/importar-workflows.sh     # solo la primera vez o tras cambiar los workflows
```

---

## 1. Configurar Slack (una vez)
La app ya existe: **monitorasir** (`A0CG6JR5LH1`).

1. Crea los canales `#alertas` y `#alertas-criticas`.
2. https://api.slack.com/apps/A0CG6JR5LH1/app-manifest → pestaña **YAML** → pega `slack/manifest.yml` → **Save**.
   (Activa Socket Mode, interactividad, el comando `/monitor` y los permisos `chat:write`, `chat:write.public`, `commands`.)
3. **Install App** → *Install to Workspace* → copia el **Bot User OAuth Token** (`xoxb-…`) → `.env` → `SLACK_BOT_TOKEN=`
4. **Basic Information → App-Level Tokens** → abre *Default monitorasir App Token* → copia (`xapp-…`) → `.env` → `SLACK_APP_TOKEN=`
5. `SLACK_SIGNING_SECRET` ya está configurado.
6. Aplica: `docker compose up -d` y comprueba `docker logs slack-socket` → `✔ Conectado a Slack (Socket Mode)`.
7. Prueba en Slack: `/monitor estado`

## 2. Configurar la IA (opcional, con OpenRouter)
1. Crea una clave en https://openrouter.ai/keys (y añade saldo en *Credits*).
2. `.env` → `OPENROUTER_API_KEY=sk-or-...` → `docker compose up -d n8n`.
3. Modelo en `IA_MODELO` (lista en https://openrouter.ai/models):
   `anthropic/claude-opus-5.5` (por defecto, mejor calidad) · `anthropic/claude-sonnet-5.5` · `anthropic/claude-haiku-5.5` (muy barato).
`IA_AUTO_CRITICAS=true` analiza solas las alertas críticas. Alternativa: `ANTHROPIC_API_KEY` (API directa de Anthropic, solo si la de OpenRouter está vacía).

## 3. Añadir servidores remotos
```bash
scp scripts/instalar-node-exporter.sh ssh/id_ed25519.pub usuario@SERVIDOR:
ssh usuario@SERVIDOR 'sudo SERVICIOS="nginx mysql" PROMETHEUS_IP=<IP_de_este_equipo> bash instalar-node-exporter.sh id_ed25519.pub'
```
Instala node_exporter (vigilando esos servicios systemd) y crea el usuario `monitorasir` con la clave de n8n y
**sudo limitado**: solo `systemctl restart/is-active` de esos servicios, `journalctl --vacuum-size=200M` y limpiar la caché de paquetes.
Después añádelo en `prometheus/targets/servidores.yml` (se recarga solo).

## 4. Añadir webs a vigilar
`prometheus/webs/webs.yml` — módulos `http_2xx` (web + certificado SSL), `tcp_connect` (puerto), `icmp` (ping).

---

## Qué hace el sistema

### Alertas (`prometheus/rules/alertas.yml`)
ServidorCaido · CPUAlta · MemoriaAlta · DiscoCasiLleno · CargaAlta · **ServicioCaido** (systemd) · **WebCaida** · **WebLenta** · **CertificadoSSLCaduca** (<14 días) · **CertificadoSSLCaducado**

### Workflows de n8n (`n8n/workflows/`, generados por `scripts/generar-workflows.py`)
| # | Workflow | Qué hace |
|---|---|---|
| 1 | Alertas → Slack | Críticas a `#alertas-criticas` con @channel, avisos a `#alertas`. Repeticiones y resolución en el **hilo**; al resolverse se tacha el original. **Botones**: Silenciar 1 h / 24 h, Analizar con IA, Reiniciar servicio, Limpiar disco. Guarda cada incidencia en la BD. **Auto-reparación**: `DiscoCasiLleno` → limpia Docker (local) o logs/caché por SSH (remoto); `ServicioCaido` → `systemctl restart` por SSH. **IA**: analiza las críticas y responde en el hilo con *qué pasa / causa probable / qué hacer*. |
| 2 | Escalado | Crítica sin resolver ni silenciar tras `ESCALADO_MINUTOS` → re-aviso con botón "Me encargo (silenciar 2 h)". |
| 3 | Auto-reparación de contenedores | Reinicia los de `AUTOHEAL_CONTAINERS` caídos con error o *unhealthy* (máx. 3/hora; después pide ayuda con botón "Reintentar"). |
| 4 | Informe diario (08:00) | Servidores, webs, incidencias y reparaciones de 24 h, discos que se llenarán, certificados que caducan, top contenedores. |
| 5 | Slack interactivo | Recibe botones y `/monitor`, **verifica la firma de Slack** y ejecuta la acción. |
| 6 | Informe mensual (día 1, 09:00) | Disponibilidad por servidor y web frente al objetivo 99,9 %, incidencias, MTTR, acciones y valoración de la IA. |

### Comando `/monitor` en Slack
`estado [servidor]` · `cpu` · `ram` · `disco` · `alertas` · `webs` · `incidencias [días]` ·
`silenciar <alerta> [servidor] [horas]` · `reiniciar <servidor> <servicio>` · `informe` · `ia <pregunta>` · `ayuda`

Ejecutar a mano: `curl -X POST localhost:5678/webhook/{informe|informe-mensual|escalado|autoheal}`

---

## Seguridad
- Nada está expuesto a internet: Slack llega por **Socket Mode** (conexión saliente).
- Toda petición de Slack se verifica con HMAC (Signing Secret); las falsas se rechazan.
- n8n accede a Docker solo a través de `docker-proxy` (listar, reiniciar, limpiar imágenes/caché; **nunca** borra contenedores ni volúmenes).
- Por SSH, n8n solo puede ejecutar los comandos permitidos en `/etc/sudoers.d/monitorasir` de cada servidor.
- `.env` y `ssh/id_ed25519` son secretos (están en `.gitignore`).

## Comandos útiles
```bash
docker compose ps                    # estado
docker compose logs -f n8n           # logs de un servicio
docker logs slack-socket             # ¿está conectado a Slack?
python3 scripts/generar-workflows.py && bash scripts/importar-workflows.sh   # tras editar workflows
docker compose down                  # parar (los datos se conservan)
```
