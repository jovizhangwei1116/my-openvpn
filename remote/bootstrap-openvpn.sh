#!/usr/bin/env bash

set -euo pipefail

require_env() {
  local name="$1"
  [[ -n "${!name:-}" ]] || {
    printf '[ERROR] missing env: %s\n' "$name" >&2
    exit 1
  }
}

trim() {
  printf '%s' "$1" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}

install_docker() {
  if command -v docker >/dev/null 2>&1; then
    systemctl enable --now docker >/dev/null 2>&1 || true
    return
  fi

  export DEBIAN_FRONTEND=noninteractive
  if command -v dnf >/dev/null 2>&1; then
    dnf -y install docker >/dev/null 2>&1 || true
  fi
  if ! command -v docker >/dev/null 2>&1 && command -v yum >/dev/null 2>&1; then
    yum -y install docker >/dev/null 2>&1 || true
  fi
  if ! command -v docker >/dev/null 2>&1 && command -v apt-get >/dev/null 2>&1; then
    apt-get update -y >/dev/null 2>&1
    apt-get install -y docker.io >/dev/null 2>&1
  fi
  if ! command -v docker >/dev/null 2>&1; then
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL https://get.docker.com | sh
    elif command -v wget >/dev/null 2>&1; then
      wget -qO- https://get.docker.com | sh
    else
      printf '[ERROR] unable to install docker automatically: neither package manager install nor curl/wget fallback worked\n' >&2
      exit 1
    fi
  fi

  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl enable --now docker
}

ensure_ip_forwarding() {
  cat >/etc/sysctl.d/99-openvpn-ip-forward.conf <<'EOF'
net.ipv4.ip_forward = 1
EOF
  sysctl --system >/dev/null
}

docker_file_exists() {
  local path="$1"
  docker run --rm -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" "${OPENVPN_IMAGE}" sh -lc "test -f ${path@Q}"
}

existing_server_url() {
  docker run --rm -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" "${OPENVPN_IMAGE}" sh -lc '
    test -r /etc/openvpn/ovpn_env.sh || exit 0
    . /etc/openvpn/ovpn_env.sh
    printf "%s" "${OVPN_SERVER_URL:-}"
  ' 2>/dev/null || true
}

render_dns_args() {
  local dns_csv="$1"
  local dns item out=()
  IFS=',' read -r -a dns <<<"$dns_csv"
  for item in "${dns[@]}"; do
    item="$(trim "$item")"
    [[ -n "$item" ]] && out+=(-n "$item")
  done
  printf '%s\0' "${out[@]}"
}

ensure_export_dir() {
  mkdir -p "$CLIENT_EXPORT_DIR"
  if id "$EXPORT_OWNER" >/dev/null 2>&1; then
    chown "$EXPORT_OWNER":"$EXPORT_OWNER" "$CLIENT_EXPORT_DIR"
  fi
}

generate_openvpn_server() {
  local expected_url="${VPN_PROTO}://${VPN_PUBLIC_HOST}:${VPN_PORT}"
  local current_url
  current_url="$(existing_server_url)"

  if [[ "$current_url" != "$expected_url" ]]; then
    local dns_args=()
    while IFS= read -r -d '' item; do
      dns_args+=("$item")
    done < <(render_dns_args "$VPN_DNS_SERVERS")

    docker run --rm -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" "${OPENVPN_IMAGE}" \
      ovpn_genconfig -u "$expected_url" -s "$VPN_SUBNET" -N "${dns_args[@]}"
  fi

  if ! docker_file_exists "/etc/openvpn/pki/ca.crt"; then
    EASYRSA_BATCH=1 docker run --rm -e EASYRSA_BATCH=1 -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" "${OPENVPN_IMAGE}" ovpn_initpki nopass
  fi
}

restart_openvpn_container() {
  docker rm -f "${OPENVPN_CONTAINER_NAME}" >/dev/null 2>&1 || true
  docker run -d \
    --name "${OPENVPN_CONTAINER_NAME}" \
    --restart unless-stopped \
    -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" \
    -p "${VPN_PORT}:${VPN_PORT}/${VPN_PROTO}" \
    --cap-add=NET_ADMIN \
    "${OPENVPN_IMAGE}" >/dev/null
}

generate_client_profiles() {
  local clients client profile
  ensure_export_dir
  IFS=',' read -r -a clients <<<"${CLIENT_NAMES:-}"
  for client in "${clients[@]}"; do
    client="$(trim "$client")"
    [[ -n "$client" ]] || continue

    if ! docker_file_exists "/etc/openvpn/pki/issued/${client}.crt"; then
      docker run --rm -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" "${OPENVPN_IMAGE}" easyrsa build-client-full "$client" nopass
    fi

    profile="${CLIENT_EXPORT_DIR}/${client}.ovpn"
    docker run --rm -v "${OPENVPN_DATA_VOLUME}:/etc/openvpn" "${OPENVPN_IMAGE}" ovpn_getclient "$client" >"$profile"
    if id "$EXPORT_OWNER" >/dev/null 2>&1; then
      chown "$EXPORT_OWNER":"$EXPORT_OWNER" "$profile"
    fi
    chmod 600 "$profile"
  done
}

main() {
  require_env OPENVPN_IMAGE
  require_env OPENVPN_CONTAINER_NAME
  require_env OPENVPN_DATA_VOLUME
  require_env VPN_PROTO
  require_env VPN_PORT
  require_env VPN_SUBNET
  require_env VPN_DNS_SERVERS
  require_env VPN_PUBLIC_HOST
  require_env CLIENT_EXPORT_DIR
  require_env EXPORT_OWNER

  install_docker
  ensure_ip_forwarding
  docker volume create "${OPENVPN_DATA_VOLUME}" >/dev/null
  generate_openvpn_server
  restart_openvpn_container
  generate_client_profiles
}

main "$@"
