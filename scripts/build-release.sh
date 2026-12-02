#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUT="${1:-${ROOT_DIR}/outputs/vps-control-release.tar.gz}"
WORK_DIR="$(mktemp -d)"
STAGE="${WORK_DIR}/vps-control-release"
trap 'rm -rf -- "${WORK_DIR}"' EXIT

for command_name in curl go gzip node npm openssl rsync sha256sum tar; do
  command -v "${command_name}" >/dev/null 2>&1 || { echo "Missing command: ${command_name}" >&2; exit 1; }
done
[[ "$(uname -s)" == "Linux" ]] || { echo "Release must be built on Linux." >&2; exit 1; }
if [[ "${RELEASE_SKIP_INSTALL:-0}" == "1" && ! -d "${ROOT_DIR}/node_modules" ]]; then
  echo "RELEASE_SKIP_INSTALL=1 requires dependencies installed with npm ci in the project directory." >&2
  exit 1
fi

mkdir -p "${STAGE}" "$(dirname -- "${OUTPUT}")"
CACHE_DIR="${RELEASE_CACHE_DIR:-${WORK_DIR}/cache}"
RUNTIME_DIR="${RELEASE_RUNTIME_DIR:-${WORK_DIR}/runtime}"
mkdir -p "${CACHE_DIR}/downloads" "${RUNTIME_DIR}"
rsync -a --delete \
  --exclude '.git/' --exclude '.idea/' --exclude '.runtime/' --exclude '.vinext/' \
  --exclude '.wrangler/' --exclude 'node_modules/' --exclude 'dist/' --exclude 'outputs/' \
  --exclude '__pycache__/' --exclude '*.pyc' \
  --include '/docs/' \
  --include '/docs/PRIVACY_POLICY.md' --include '/docs/TERMS_OF_USE.md' \
  --exclude '/docs/***' \
  --exclude '/docs/audit/' --exclude '/.servers/' --exclude 'AGENTS.md' \
  --exclude '/docs/.audit/' --exclude '/docs/.backlog/' --exclude '/docs/.plans/' \
  --exclude '/docs/backlog/' --exclude '/docs/plans/' --exclude '/docs/direct-audit/' \
  --include '/.env.example' --exclude '.env*' --exclude 'venv/' --exclude '.venv/' \
  "${ROOT_DIR}/" "${STAGE}/"
rm -f -- "${STAGE}/docs/CONNECTION_GUIDE.md"

# Check the staged release, not an ignored file left in a developer's workspace.
cf_ca="${STAGE}/api/resources/cloudflare-origin-pull-ca.pem"
[[ -s "${cf_ca}" ]] || { echo "Missing public Cloudflare origin-pull CA in release." >&2; exit 1; }
openssl x509 -in "${cf_ca}" -noout -checkend 2592000 >/dev/null \
  || { echo "Invalid or expiring public Cloudflare origin-pull CA." >&2; exit 1; }

# A release manager with CRLF line endings cannot even enter its rollback path:
# bash parses the carriage return as part of `pipefail`. Fail the build before
# publishing an archive that would strand the update action on the server.
while IFS= read -r -d '' shell_script; do
  if LC_ALL=C grep -q $'\r' "${shell_script}"; then
    echo "Shell script contains CRLF line endings: ${shell_script#${STAGE}/}" >&2
    exit 1
  fi
done < <(find "${STAGE}" -type f \( -name '*.sh' -o -name 'vpn-monitor-sample' \) -print0)

find "${STAGE}/protocol-images" -type f \( -name 'install.sh' -o -name 'uninstall.sh' \) -exec chmod 0755 {} +

# Mihomo is bundled into the prepared release. The server module uses the same
# pinned binary for config validation; client profiles never download an
# unverified core from the VPS.
MIHOMO_VERSION="1.19.34"
case "$(uname -m)" in
  x86_64|amd64)
    mihomo_asset="mihomo-linux-amd64-compatible-v${MIHOMO_VERSION}.gz"
    mihomo_sha256="2763f5b414527f7baf6dc57e3f82f3ab561eedf34bfd7c2f2cde1f7e592efe06"
    ;;
  aarch64|arm64)
    mihomo_asset="mihomo-linux-arm64-v${MIHOMO_VERSION}.gz"
    mihomo_sha256="daaf78a6240a282cdfd75bcbf98fe321f6bd52765cc29e79f344191198f0b50f"
    ;;
  *)
    echo "Unsupported Mihomo release architecture: $(uname -m)" >&2
    exit 1
    ;;
esac

mihomo_archive="${CACHE_DIR}/downloads/${mihomo_asset}"
if ! printf '%s  %s\n' "${mihomo_sha256}" "${mihomo_archive}" | sha256sum -c - >/dev/null 2>&1; then
  curl -fL --retry 4 --retry-all-errors \
    -o "${mihomo_archive}" \
    "https://github.com/MetaCubeX/mihomo/releases/download/v${MIHOMO_VERSION}/${mihomo_asset}"
fi
printf '%s  %s\n' "${mihomo_sha256}" "${mihomo_archive}" | sha256sum -c -

mkdir -p "${STAGE}/api/bin"
XRAY_CACHE_DIR="${CACHE_DIR}/xray" bash "${ROOT_DIR}/scripts/build-xray.sh" "${STAGE}/api/bin/xray"
caddy_package="$(python3 "${STAGE}/api/runtime_dependencies.py" download --directory "${CACHE_DIR}/downloads")"
mkdir -p "${STAGE}/api/packages"
cp -- "${caddy_package}" "${STAGE}/api/packages/"
gzip -dc "${mihomo_archive}" >"${STAGE}/api/bin/mihomo"
chmod 0755 "${STAGE}/api/bin/mihomo"
"${STAGE}/api/bin/mihomo" -v | grep -F "Mihomo Meta v${MIHOMO_VERSION} " >/dev/null

python3 - "${STAGE}/protocol-images/mihomo/manifest.json" "${MIHOMO_VERSION}" <<'PY'
import json, sys
path, version = sys.argv[1:]
with open(path, encoding="utf-8") as handle:
    manifest = json.load(handle)
manifest["version"] = version
with open(path, "w", encoding="utf-8") as handle:
    json.dump(manifest, handle, ensure_ascii=False, indent=2)
    handle.write("\n")
PY

RELEASE_EDITION="${RELEASE_EDITION:-pro}"
RELEASE_CHANNEL="${RELEASE_CHANNEL:-production}"
[[ "${RELEASE_EDITION}" == "pro" ]] || { echo "Invalid release edition: ${RELEASE_EDITION}" >&2; exit 1; }
[[ "${RELEASE_CHANNEL}" == "production" || "${RELEASE_CHANNEL}" == "test" ]] \
  || { echo "Invalid release channel: ${RELEASE_CHANNEL}" >&2; exit 1; }
commit="${BUILD_COMMIT:-$(git -C "${ROOT_DIR}" rev-parse HEAD 2>/dev/null || printf manual)}"
[[ "${commit}" =~ ^[0-9a-f]{40}$ ]] || { echo "Release requires a full git commit SHA: ${commit}" >&2; exit 1; }
app_version="${RELEASE_VERSION:-$(node -e 'process.stdout.write("v"+require(process.argv[1]).version)' "${ROOT_DIR}/package.json")}"
[[ "${app_version}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid release version: ${app_version}" >&2; exit 1; }
release_version="${RELEASE_BUILD_VERSION:-${app_version}}"
if [[ "${RELEASE_CHANNEL}" == "test" ]]; then
  [[ "${release_version}" == "${app_version}-rc."* && "${release_version#"${app_version}-rc."}" =~ ^[1-9][0-9]*$ ]] \
    || { echo "Test builds require RELEASE_BUILD_VERSION=${app_version}-rc.N from the verified release plan" >&2; exit 1; }
else
  [[ "${release_version}" == "${app_version}" ]] || { echo "Production release must use the stable application version" >&2; exit 1; }
fi
application_tree="${APPLICATION_TREE:-$(git -C "${ROOT_DIR}" rev-parse HEAD^{tree})}"
[[ "$(git -C "${ROOT_DIR}" rev-parse HEAD^{tree})" == "${application_tree}" ]] \
  || { echo "Application tree changed after verification" >&2; exit 1; }
[[ "$(git -C "${ROOT_DIR}" rev-parse "${commit}^{tree}")" == "${application_tree}" ]] \
  || { echo "Build commit does not identify the verified code" >&2; exit 1; }
case "$(uname -m)" in
  x86_64|amd64) release_architecture="amd64" ;;
  aarch64|arm64) release_architecture="arm64" ;;
  *) echo "Unsupported release architecture: $(uname -m)" >&2; exit 1 ;;
esac

(
  cd "${ROOT_DIR}"
  export NEXT_PUBLIC_APP_VERSION="${app_version}"
  export NEXT_PUBLIC_RELEASE_VERSION="${release_version}"
  export NEXT_PUBLIC_BUILD_COMMIT="${commit}"
  export NEXT_PUBLIC_RELEASE_CHANNEL="${RELEASE_CHANNEL}"
  # CI already installed and checked these dependencies in this same job.
  # Standalone release builds still install from the lockfile by default.
  if [[ "${RELEASE_SKIP_INSTALL:-0}" != "1" ]]; then
    npm ci --include=dev --include=optional --ignore-scripts
  fi
  node scripts/harden-picomatch.mjs
  npm run build
)

cp -a "${ROOT_DIR}/dist" "${STAGE}/dist"

node "${ROOT_DIR}/scripts/runtime-manifest.mjs"
runtime_key="$(
  { node --version; uname -sm; sha256sum "${ROOT_DIR}/scripts/runtime/package.json" "${ROOT_DIR}/scripts/runtime/package-lock.json" | awk '{print $1}'; } | sha256sum | awk '{print $1}'
)"
cp -- "${ROOT_DIR}/scripts/runtime/package.json" "${ROOT_DIR}/scripts/runtime/package-lock.json" "${RUNTIME_DIR}/"
(
  cd "${RUNTIME_DIR}"
  if [[ ! -f install.key || "$(cat install.key)" != "${runtime_key}" || ! -d node_modules ]] || ! npm ls --omit=dev --depth=0 || ! node --input-type=module -e "await import('rolldown')"; then
    npm ci --include=optional --ignore-scripts --no-audit --no-fund
    printf '%s\n' "${runtime_key}" >install.key
  fi
  node "${ROOT_DIR}/scripts/harden-picomatch.mjs"
)
cp -- "${RUNTIME_DIR}/package.json" "${RUNTIME_DIR}/package-lock.json" "${STAGE}/"
cp -a "${RUNTIME_DIR}/node_modules" "${STAGE}/node_modules"
(
  cd "${STAGE}"
  # Audit and import the actual runtime tree on every build, including cache hits.
  node "${ROOT_DIR}/scripts/audit-runtime.mjs"
  node --input-type=module -e "await import('rolldown')"
)

printf 'schema=1\nedition=%s\nchannel=%s\nversion=%s\ncommit=%s\nbuilt_at=%s\nplatform=linux\narchitecture=%s\nmihomo=%s\nxray=26.3.27+vps1\nrelease_version=%s\napplication_tree=%s\n' \
  "${RELEASE_EDITION}" "${RELEASE_CHANNEL}" "${app_version}" "${commit}" \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${release_architecture}" "${MIHOMO_VERSION}" "${release_version}" "${application_tree}" \
  >"${STAGE}/.prebuilt-release"
python3 "${STAGE}/api/release_metadata.py" "${STAGE}" --channel "${RELEASE_CHANNEL}" --commit "${commit}" --tree "${application_tree}"

(
  cd "${STAGE}"
  find . -type f ! -name release.sha256 -print0 | sort -z | xargs -0 sha256sum >release.sha256
)

if command -v pigz >/dev/null 2>&1; then
  echo "Compressing release with parallel gzip"
  tar -C "${WORK_DIR}" -cf - vps-control-release | pigz >"${OUTPUT}"
else
  tar -C "${WORK_DIR}" -czf "${OUTPUT}" vps-control-release
fi
echo "Prepared release: ${OUTPUT}"
