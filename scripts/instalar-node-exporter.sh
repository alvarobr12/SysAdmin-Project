#!/usr/bin/env bash
# Prepara un servidor Linux para ser monitorizado y reparado por monitorasir.
#
#   1. Instala node_exporter (puerto 9100) vigilando los servicios systemd indicados.
#   2. Crea el usuario "monitorasir" con la clave pública de n8n y permisos sudo
#      LIMITADOS: solo reiniciar esos servicios y limpiar logs/caché de paquetes.
#
# Uso (como root), copiando antes la clave pública:
#   scp scripts/instalar-node-exporter.sh ssh/id_ed25519.pub usuario@servidor:
#   ssh usuario@servidor 'sudo SERVICIOS="nginx mysql" bash instalar-node-exporter.sh id_ed25519.pub'
#
# Variables opcionales:
#   SERVICIOS   servicios systemd a vigilar y que se podrán reiniciar (por defecto: nginx apache2 mysql mariadb postgresql docker)
#   PROMETHEUS_IP  si se indica, el puerto 9100 y el SSH del usuario solo aceptan esta IP
set -euo pipefail

VERSION="1.9.1"
USUARIO="monitorasir"
SERVICIOS="${SERVICIOS:-nginx apache2 mysql mariadb postgresql docker}"
CLAVE_PUB="${1:-}"

[ "$(id -u)" -eq 0 ] || { echo "Ejecuta como root (sudo)"; exit 1; }

# ---------- 1. node_exporter ----------
case "$(uname -m)" in
  x86_64) ARCH=amd64 ;; aarch64) ARCH=arm64 ;; armv7l) ARCH=armv7 ;;
  *) echo "Arquitectura no soportada: $(uname -m)"; exit 1 ;;
esac
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
curl -fsSL -o "$TMP/ne.tgz" "https://github.com/prometheus/node_exporter/releases/download/v${VERSION}/node_exporter-${VERSION}.linux-${ARCH}.tar.gz"
tar xzf "$TMP/ne.tgz" -C "$TMP"
install -m 0755 "$TMP/node_exporter-${VERSION}.linux-${ARCH}/node_exporter" /usr/local/bin/node_exporter
id node_exporter &>/dev/null || useradd --system --no-create-home --shell /usr/sbin/nologin node_exporter

UNIDADES=$(echo "$SERVICIOS" | tr ' ' '\n' | sed '/^$/d; s/$/\\.service/' | paste -sd'|')
cat > /etc/systemd/system/node_exporter.service <<UNIT
[Unit]
Description=Prometheus Node Exporter
After=network-online.target

[Service]
User=node_exporter
ExecStart=/usr/local/bin/node_exporter --collector.systemd --collector.systemd.unit-include=(${UNIDADES})
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now node_exporter
systemctl restart node_exporter
echo "✔ node_exporter escuchando en :9100 (vigilando: $SERVICIOS)"

# ---------- 2. Usuario SSH para auto-reparación ----------
if [ -n "$CLAVE_PUB" ]; then
  [ -f "$CLAVE_PUB" ] || { echo "No encuentro la clave pública $CLAVE_PUB"; exit 1; }
  id "$USUARIO" &>/dev/null || useradd --create-home --shell /bin/bash "$USUARIO"
  install -d -m 700 -o "$USUARIO" -g "$USUARIO" "/home/$USUARIO/.ssh"
  OPC='no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty'
  [ -n "${PROMETHEUS_IP:-}" ] && OPC="from=\"${PROMETHEUS_IP}\",$OPC"
  echo "$OPC $(cat "$CLAVE_PUB")" > "/home/$USUARIO/.ssh/authorized_keys"
  chown "$USUARIO:$USUARIO" "/home/$USUARIO/.ssh/authorized_keys"; chmod 600 "/home/$USUARIO/.ssh/authorized_keys"

  SYSTEMCTL=$(command -v systemctl); JOURNALCTL=$(command -v journalctl)
  {
    echo "# Generado por monitorasir: permisos mínimos para auto-reparación"
    for s in $SERVICIOS; do
      echo "$USUARIO ALL=(root) NOPASSWD: $SYSTEMCTL restart $s, $SYSTEMCTL is-active $s"
    done
    echo "$USUARIO ALL=(root) NOPASSWD: $JOURNALCTL --vacuum-size=200M"
    command -v apt-get >/dev/null && echo "$USUARIO ALL=(root) NOPASSWD: $(command -v apt-get) clean"
    command -v dnf >/dev/null && echo "$USUARIO ALL=(root) NOPASSWD: $(command -v dnf) clean all"
  } > /etc/sudoers.d/monitorasir
  chmod 440 /etc/sudoers.d/monitorasir
  visudo -cf /etc/sudoers.d/monitorasir >/dev/null
  echo "✔ Usuario $USUARIO creado con permisos limitados (reiniciar: $SERVICIOS; limpiar logs)"
else
  echo "ℹ Sin clave pública: no se crea el usuario SSH (la auto-reparación remota no estará disponible)"
fi

echo
echo "Siguiente paso: añade este servidor en prometheus/targets/servidores.yml"
echo "Firewall recomendado:  ufw allow from <IP_PROMETHEUS> to any port 9100 proto tcp"
