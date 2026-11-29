#!/bin/bash
# ============================================================================
#  install.sh: instala (o actualiza) Orbi360 NVR sin Docker en un LXC Debian 12
#
#  Se ejecuta DENTRO del contenedor, como root:
#    bash -c "$(wget -qO- https://raw.githubusercontent.com/cristiangone/orbi360-nvr/orbi360/orbi360/lxc/install.sh)"
#
#  Para actualizar a la ultima version de la rama, se vuelve a ejecutar el mismo
#  comando. Los pasos pesados (compilar nginx, modelos, etc.) solo se repiten
#  si cambiaron; FORCE=1 obliga a rehacer todo.
#
#  Replica la receta de docker/main/Dockerfile: mismas rutas (/opt/frigate,
#  /config, /media/frigate) para no divergir del proyecto original, pero los
#  servicios de s6-overlay se reemplazan por unidades de systemd.
# ============================================================================
set -Eeuo pipefail

REPO_URL="${REPO_URL:-https://github.com/cristiangone/orbi360-nvr.git}"
BRANCH="${BRANCH:-orbi360}"
SRC=/opt/orbi360-src
STAMPS=/var/lib/orbi360-install
NODE_MAJOR=22

# "pct enter" abre una consola con un PATH minimo, sin /usr/local/bin (donde quedan pip3 y yq)
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"
export DEBIAN_FRONTEND=noninteractive
export LC_ALL=C.UTF-8
export TARGETARCH=amd64
export PIP_BREAK_SYSTEM_PACKAGES=1   # contenedor dedicado: paquetes de Python a nivel sistema, igual que la imagen Docker
export PIP_ROOT_USER_ACTION=ignore

LOG=/var/log/orbi360-install.log
if [[ -z "${ORBI360_REEXEC:-}" ]]; then
  exec > >(tee -a "$LOG") 2>&1
fi

msg() { echo -e "\n\033[1;36m==> $*\033[0m"; }
die() { echo -e "\n\033[1;31mERROR: $*\033[0m" >&2; exit 1; }
trap 'echo -e "\n\033[1;31mERROR: la instalacion fallo (linea $LINENO). Revisar $LOG y volver a ejecutar el mismo comando para continuar.\033[0m" >&2' ERR

# Ejecuta un paso solo si no se hizo antes con la misma "llave"
step() {
  local name="$1" key="$2"; shift 2
  local stamp="$STAMPS/$name"
  if [[ "${FORCE:-0}" != 1 && -f "$stamp" && "$(cat "$stamp")" == "$key" ]]; then
    echo "--- $name: ya hecho, se omite"
    return 0
  fi
  msg "$name"
  "$@"
  echo "$key" > "$stamp"
}

# Ejecuta un script del repo en un directorio temporal limpio (los scripts descargan al cwd)
run_in_tmp() {
  local dir; dir="$(mktemp -d)"
  (cd "$dir" && bash "$@")
  rm -rf "$dir"
}

file_hash() { cat "$@" | sha256sum | cut -c1-16; }

# ---------------------------------------------------------------------------
[[ $EUID -eq 0 ]] || die "Ejecutar como root"
[[ "$(dpkg --print-architecture)" == "amd64" ]] || die "Solo se soporta amd64"
source /etc/os-release
[[ "$VERSION_ID" == "12" ]] || die "Se requiere Debian 12 (bookworm); este sistema es $PRETTY_NAME"
mkdir -p "$STAMPS"

# Los scripts de Frigate editan /etc/apt/sources.list.d/debian.sources (formato deb822),
# pero la plantilla de Proxmox usa el viejo /etc/apt/sources.list.
reset_apt_sources() {
  cat > /etc/apt/sources.list.d/debian.sources <<'EOF'
Types: deb
URIs: http://deb.debian.org/debian
Suites: bookworm bookworm-updates
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: http://security.debian.org/debian-security
Suites: bookworm-security
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
  if [[ -s /etc/apt/sources.list ]]; then
    mv /etc/apt/sources.list /etc/apt/sources.list.orbi360-bak
  fi
}

# ---------------------------------------------------------------------------
msg "Preparando sistema base"
reset_apt_sources
apt-get -qq update
apt-get -qq install -y --no-install-recommends \
  git ca-certificates curl wget gnupg xz-utils unzip rsync jq procps \
  build-essential pkg-config cmake gfortran \
  python3.11 python3.11-dev python3.11-venv \
  libopenblas-dev liblapack-dev libssl-dev libsqlite3-dev tclsh openssl

msg "Descargando codigo de $REPO_URL ($BRANCH)"
if [[ -d "$SRC/.git" ]]; then
  git -C "$SRC" fetch --depth 1 origin "$BRANCH"
  git -C "$SRC" reset --hard FETCH_HEAD
else
  git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$SRC"
fi
# raw.githubusercontent.com cachea el script unos minutos: lo que se descargo con wget
# puede ser una version vieja. Se continua siempre con la copia del commit recien clonado.
if [[ -z "${ORBI360_REEXEC:-}" ]]; then
  export ORBI360_REEXEC=1
  exec bash "$SRC/orbi360/lxc/install.sh"
fi
COMMIT="$(git -C "$SRC" rev-parse --short HEAD)"
DOCKER="$SRC/docker/main"
echo "Commit: $COMMIT"

# --- Compilaciones nativas (etapas "nginx" y "sqlite-vec" del Dockerfile) ---
build_nginx() {
  rm -rf /tmp/nginx /tmp/nginx-vod-module /tmp/nginx-secure-token-module /tmp/ngx_devel_kit /tmp/nginx-set-misc-module
  run_in_tmp "$DOCKER/build_nginx.sh"
  rm -rf /tmp/nginx /tmp/nginx-vod-module /tmp/nginx-secure-token-module /tmp/ngx_devel_kit /tmp/nginx-set-misc-module
  reset_apt_sources
}
step nginx "$(file_hash "$DOCKER/build_nginx.sh")" build_nginx

build_sqlite_vec() {
  rm -rf /tmp/sqlite_vec
  run_in_tmp "$DOCKER/build_sqlite_vec.sh"
  rm -rf /tmp/sqlite_vec
  reset_apt_sources
}
step sqlite-vec "$(file_hash "$DOCKER/build_sqlite_vec.sh")" build_sqlite_vec

# --- Dependencias de Python (etapa "wheels") ---
install_python() {
  update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.11 1
  wget -q https://bootstrap.pypa.io/get-pip.py -O /tmp/get-pip.py
  sed -i 's/args.append("setuptools")/args.append("setuptools==77.0.3")/' /tmp/get-pip.py
  python3 /tmp/get-pip.py "pip"
  rm -f /tmp/get-pip.py
  pip3 install -r "$DOCKER/requirements.txt"
  rm -rf /wheels
  run_in_tmp "$DOCKER/build_pysqlite3.sh"
  pip3 install -r "$DOCKER/requirements-wheels.txt"
  pip3 install -U /wheels/*.whl
  rm -rf /wheels
}
step python "$(file_hash "$DOCKER/requirements.txt" "$DOCKER/requirements-wheels.txt" "$DOCKER/build_pysqlite3.sh")" install_python

# --- Librerias de ejecucion, ffmpeg y drivers ---
# Equivale a docker/main/install_deps.sh, con una diferencia importante: ese script
# trae libva2/libvpl2 de Debian 13 (para Battlemage) y eso arrastra libc6 y
# base-files de trixie, dejando un sistema hibrido que se rompe con "apt upgrade".
# Aca todo sale de Debian 12. Los .deb de Intel compute-runtime de upstream exigen
# glibc 2.38 (Debian 13); los drivers de GPU nuevos salen del repositorio de Intel
# para Ubuntu 22.04 (paso intel-gpu, mas abajo).
# Al actualizar desde upstream, revisar install_deps.sh por cambios de versiones.
install_runtime() {
  local deps="$DOCKER/install_deps.sh"
  apt-get -qq update   # algunos scripts de compilacion borran /var/lib/apt/lists
  apt-get -qq install -y --no-install-recommends \
    apt-transport-https ca-certificates gnupg wget lbzip2 procps vainfo \
    unzip locales tzdata libxml2 xz-utils curl lsof jq nethogs \
    libgl1 libglib2.0-0 libusb-1.0.0 python3-h2 libgomp1

  # Coral (Edge TPU)
  local edgetpu_url
  edgetpu_url="$(grep -oP 'https://github.com/feranick/libedgetpu/[^"]+' "$deps" | head -1)"
  edgetpu_url="${edgetpu_url//\$\{TARGETARCH\}/amd64}"
  wget -q -O /tmp/libedgetpu1-max.deb "$edgetpu_url"
  # El paquete pregunta si aceptar la frecuencia maxima. Con el frontend "teletype" la
  # pregunta es de texto y "yes" la responde; si no, en una consola real aparece un
  # dialogo interactivo. "yes" termina con SIGPIPE, por eso sin pipefail.
  (set +o pipefail; yes | DEBIAN_FRONTEND=teletype dpkg -i /tmp/libedgetpu1-max.deb)
  rm -f /tmp/libedgetpu1-max.deb

  # ffmpeg 5.0, 7.0 y 8.0 (builds estaticos de NickM-27, mismas URLs que upstream)
  local url ver
  while read -r url; do
    ver="$(grep -oP 'gpl-\K[0-9]+' <<<"$url").0"
    mkdir -p "/usr/lib/ffmpeg/$ver"
    wget -qO /tmp/ffmpeg.tar.xz "$url"
    tar --no-same-owner -xf /tmp/ffmpeg.tar.xz -C "/usr/lib/ffmpeg/$ver" --strip-components 1 amd64/bin/ffmpeg amd64/bin/ffprobe
    rm -f /tmp/ffmpeg.tar.xz
  done < <(grep -oP 'https://github.com/NickM-27/FFmpeg-Builds/[^"]+linux64[^"]+' "$deps")

  # Drivers de video Intel/AMD de Debian 12
  sed -i -E "/^Components: main$/s/main/main contrib non-free non-free-firmware/" /etc/apt/sources.list.d/debian.sources
  apt-get -qq update
  apt-get -qq install -y --no-install-recommends \
    i965-va-driver-shaders intel-media-va-driver-non-free \
    intel-gpu-tools onevpl-tools libva-drm2 mesa-va-drivers \
    intel-opencl-icd ocl-icd-libopencl1 libtbb12 libvulkan1 mesa-vulkan-drivers
  reset_apt_sources
  apt-get -qq update

  # yq (lo usan los scripts de arranque)
  curl -fsSL "$(grep -oP 'https://github.com/mikefarah/yq/releases/download/[^"]+' "$deps" | sed 's/\$(dpkg --print-architecture)/amd64/')" \
    --output /usr/local/bin/yq
  chmod +x /usr/local/bin/yq
}
step runtime "$(file_hash "$DOCKER/install_deps.sh")-v2" install_runtime

# --- libva 2.22 en /usr/local ---
# Los ffmpeg 7.0 y 8.0 incluidos llaman a vaMapBuffer2, que recien existe en libva 2.21;
# Debian 12 trae 2.17 y la decodificacion VA-API aborta. Upstream lo resuelve trayendo
# libva de Debian 13; aca se compila aparte en /usr/local (que el linker prioriza) y el
# resto del sistema sigue en Debian 12. Los drivers (iHD, i965) son los de Debian.
LIBVA_VERSION=2.22.0
install_libva() {
  apt-get -qq install -y --no-install-recommends meson ninja-build libdrm-dev
  local work; work="$(mktemp -d)"
  wget -qO "$work/libva.tar.gz" "https://github.com/intel/libva/archive/refs/tags/${LIBVA_VERSION}.tar.gz"
  tar --no-same-owner -xf "$work/libva.tar.gz" -C "$work"
  (cd "$work/libva-${LIBVA_VERSION}" \
    && meson setup build --prefix=/usr/local --libdir=lib/x86_64-linux-gnu \
         -Ddriverdir=/usr/lib/x86_64-linux-gnu/dri \
         -Dwith_x11=no -Dwith_glx=no -Dwith_wayland=no \
    && ninja -C build install)
  ldconfig
  rm -rf "$work"
}
step libva "$LIBVA_VERSION" install_libva

# --- Drivers de GPU Intel recientes (repositorio de Intel para Ubuntu 22.04) ---
# Los de Debian 12 (iHD 23.1, OpenCL 22.43) no reconocen las iGPU nuevas: en un
# Intel N150 (Twin Lake, 2026-10-17) VA-API daba "init failed" y OpenVINO solo veia
# la CPU, el detector no arrancaba y el NVR se reiniciaba en bucle. Los paquetes de
# Intel para jammy usan glibc 2.35, compatible con Debian 12. El pin limita ese
# repositorio a estos drivers: todo lo demas sigue saliendo de Debian 12.
INTEL_GPU_PKGS="intel-media-va-driver-non-free intel-opencl-icd libigdgmm12 libigc1 libigdfcl1 intel-igc-cm"
install_intel_gpu() {
  wget -qO- https://repositories.intel.com/gpu/intel-graphics.key \
    | gpg --yes --dearmor -o /usr/share/keyrings/intel-graphics.gpg
  echo "deb [arch=amd64 signed-by=/usr/share/keyrings/intel-graphics.gpg] https://repositories.intel.com/gpu/ubuntu jammy client" \
    > /etc/apt/sources.list.d/intel-gpu-jammy.list
  printf 'Package: *\nPin: origin repositories.intel.com\nPin-Priority: 100\n\nPackage: %s\nPin: origin repositories.intel.com\nPin-Priority: 700\n' \
    "$INTEL_GPU_PKGS" > /etc/apt/preferences.d/intel-gpu
  apt-get -qq update
  # shellcheck disable=SC2086
  apt-get -qq install -y --no-install-recommends $INTEL_GPU_PKGS
}
step intel-gpu "jammy-client-v1" install_intel_gpu

# --- Acceso a la iGPU Intel (si el CT la tiene) ---
HAS_IGPU=0
if [[ -e /dev/dri/renderD128 ]]; then
  HAS_IGPU=1
  for grp in render video; do
    getent group "$grp" >/dev/null && usermod -aG "$grp" root
  done
  vainfo --display drm --device /dev/dri/renderD128 2>&1 | grep -iE "driver version|vainfo: VA-API" || true
fi

# --- go2rtc y tempio ---
GO2RTC_URL="$(grep -oP 'https://github.com/AlexxIT/go2rtc/releases/download/[^"]+' "$DOCKER/Dockerfile" | head -1)"
GO2RTC_URL="${GO2RTC_URL//\$\{TARGETARCH\}/amd64}"
install_go2rtc() {
  mkdir -p /usr/local/go2rtc/bin
  wget -q -O /usr/local/go2rtc/bin/go2rtc "$GO2RTC_URL"
  chmod 755 /usr/local/go2rtc/bin/go2rtc
}
step go2rtc "$GO2RTC_URL" install_go2rtc

install_tempio() {
  run_in_tmp "$DOCKER/install_tempio.sh"
  mkdir -p /usr/local/tempio
  cp -a /rootfs/usr/local/tempio/. /usr/local/tempio/
  rm -rf /rootfs
}
step tempio "$(file_hash "$DOCKER/install_tempio.sh")" install_tempio

# --- Modelos de deteccion (etapas "ov-converter" y "models") ---
install_models() {
  local work; work="$(mktemp -d)"
  wget -qO /edgetpu_model.tflite https://github.com/google-coral/test_data/raw/release-frogfish/ssdlite_mobiledet_coco_qat_postprocess_edgetpu.tflite
  wget -qO /cpu_model.tflite https://github.com/google-coral/test_data/raw/release-frogfish/ssdlite_mobiledet_coco_qat_postprocess.tflite
  cp "$SRC/labelmap.txt" /labelmap.txt
  cp "$SRC/audio-labelmap.txt" /audio-labelmap.txt

  # Convertir SSDLite MobileNet v2 a OpenVINO IR en un entorno aislado.
  # --no-same-owner: en un LXC sin privilegios los uid originales del tar no existen
  python3 -m venv "$work/venv"
  "$work/venv/bin/pip" install -q -r "$DOCKER/requirements-ov.txt"
  rm -rf /models && mkdir /models
  mkdir -p /openvino-model
  # En algunas CPU la conversion de OpenVINO aborta (free(): invalid next size); en ese
  # caso se usa el mismo modelo ya convertido que viene en el repo (orbi360/openvino-model)
  if (cd /models \
      && wget -q http://download.tensorflow.org/models/object_detection/ssdlite_mobilenet_v2_coco_2018_05_09.tar.gz \
      && tar --no-same-owner -xf ssdlite_mobilenet_v2_coco_2018_05_09.tar.gz \
      && "$work/venv/bin/python" "$DOCKER/build_ov_model.py"); then
    cp /models/ssdlite_mobilenet_v2.xml /models/ssdlite_mobilenet_v2.bin /openvino-model/
  else
    echo "Aviso: fallo la conversion del modelo OpenVINO, se usa la copia del repo"
    cp "$SRC/orbi360/openvino-model/ssdlite_mobilenet_v2.xml" "$SRC/orbi360/openvino-model/ssdlite_mobilenet_v2.bin" /openvino-model/
  fi
  wget -q https://github.com/openvinotoolkit/open_model_zoo/raw/master/data/dataset_classes/coco_91cl_bkgr.txt -O /openvino-model/coco_91cl_bkgr.txt
  sed -i 's/truck/car/g' /openvino-model/coco_91cl_bkgr.txt

  # Modelo de audio
  (cd "$work" \
    && wget -qO - https://www.kaggle.com/api/v1/models/google/yamnet/tfLite/classification-tflite/1/download | tar --no-same-owner -xz \
    && mv 1.tflite /cpu_audio_model.tflite)
  chmod 644 /cpu_audio_model.tflite
  rm -rf /models "$work"
}
step models "$(file_hash "$DOCKER/build_ov_model.py" "$DOCKER/requirements-ov.txt")" install_models

# --- Node.js para compilar la interfaz web ---
install_node() {
  curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash -
  apt-get -qq install -y nodejs
}
step node "$NODE_MAJOR" install_node

# --- Interfaz web (etapa "web-build") ---
build_web() {
  echo "VITE_GIT_COMMIT_HASH=$COMMIT" > "$SRC/web/.env"
  # vite necesita mas memoria que el limite por defecto de Node (~2 GB)
  (cd "$SRC/web" && npm ci --no-audit --no-fund && NODE_OPTIONS=--max-old-space-size=4096 npm run build)
  mv "$SRC/web/dist/BASE_PATH/monacoeditorwork/"* "$SRC/web/dist/assets/"
  rm -rf "$SRC/web/dist/BASE_PATH"
  mkdir -p /opt/frigate/web
  rsync -a --delete "$SRC/web/dist/" /opt/frigate/web/
}
step web "$COMMIT" build_web

# --- Codigo de la aplicacion y archivos de configuracion del sistema ---
msg "Instalando la aplicacion"
VERSION="$(grep -oP '^VERSION = \K.*' "$SRC/Makefile")"
mkdir -p /opt/frigate /config /media/frigate /tmp/cache
rsync -a --delete "$SRC/frigate/" /opt/frigate/frigate/
rsync -a --delete "$SRC/migrations/" /opt/frigate/migrations/
echo "VERSION = \"$VERSION-$COMMIT\"" > /opt/frigate/frigate/version.py
cp -a "$DOCKER/rootfs/." /
ldconfig

# Scripts de arranque: los mismos run de s6-overlay, sin los comandos propios de s6
mkdir -p /usr/local/orbi360/run /usr/local/orbi360/bin
for svc in frigate go2rtc nginx; do
  sed -e '1s|.*|#!/bin/bash|' \
      -e '/s6-svc -O \./d' \
      -e '/s6-notifyoncheck/d' \
      "$DOCKER/rootfs/etc/s6-overlay/s6-rc.d/$svc/run" > "/usr/local/orbi360/run/$svc"
  chmod 755 "/usr/local/orbi360/run/$svc"
done
install -m 755 "$SRC/orbi360/lxc/orbi360-log.py" /usr/local/orbi360/bin/orbi360-log

# Atajo para actualizar: vuelve a correr este instalador desde el repositorio
cat > /usr/local/bin/orbi360-actualizar <<EOF
#!/bin/bash
# Actualiza Orbi360 NVR a la ultima version de la rama $BRANCH
exec bash -c "\$(wget -qO- https://raw.githubusercontent.com/cristiangone/orbi360-nvr/$BRANCH/orbi360/lxc/install.sh)"
EOF
chmod 755 /usr/local/bin/orbi360-actualizar
# pct enter abre la consola con un PATH minimo, sin /usr/local/bin
ln -sf /usr/local/bin/orbi360-actualizar /usr/sbin/orbi360-actualizar
# Respaldo y restauracion de la configuracion (cambio de equipo)
for tool in respaldo restaurar; do
  install -m 755 "$SRC/orbi360/lxc/orbi360-$tool.sh" "/usr/local/bin/orbi360-$tool"
  ln -sf "/usr/local/bin/orbi360-$tool" "/usr/sbin/orbi360-$tool"
done
# Clave nueva para admin sin reiniciar (en vez de auth.reset_admin_password, que la
# cambia en cada reinicio mientras siga en config.yml)
printf '#!/bin/bash\ncd /opt/frigate && exec python3 -m frigate.orbi360.adminpassword "$@"\n' \
  > /usr/local/bin/orbi360-clave-admin
chmod 755 /usr/local/bin/orbi360-clave-admin
ln -sf /usr/local/bin/orbi360-clave-admin /usr/sbin/orbi360-clave-admin

# Variables de entorno de la imagen Docker
DEFAULT_FFMPEG_VERSION="$(grep -oP 'ENV DEFAULT_FFMPEG_VERSION="\K[^"]+' "$DOCKER/Dockerfile")"
# Las variables FRIGATE_* (por ejemplo FRIGATE_RTSP_PASSWORD) las agrega el usuario:
# se conservan al regenerar el archivo
USER_VARS="$(grep -E '^FRIGATE_' /etc/orbi360-nvr.env 2>/dev/null || true)"
cat > /etc/orbi360-nvr.env <<EOF
PATH=/usr/local/go2rtc/bin:/usr/local/tempio/bin:/usr/local/nginx/sbin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
LANG=C.UTF-8
DEFAULT_FFMPEG_VERSION=$DEFAULT_FFMPEG_VERSION
INCLUDED_FFMPEG_VERSIONS=$DEFAULT_FFMPEG_VERSION:7.0:5.0
TOKENIZERS_PARALLELISM=true
TRANSFORMERS_NO_ADVISORY_WARNINGS=1
OPENCV_FFMPEG_LOGLEVEL=8
PYTHONWARNINGS=ignore:::numpy.core.getlimits
HAILORT_LOGGER_PATH=NONE
TF_CPP_MIN_LOG_LEVEL=3
TF_CPP_MIN_VLOG_LEVEL=3
TF_ENABLE_ONEDNN_OPTS=0
AUTOGRAPH_VERBOSITY=0
GLOG_minloglevel=3
GLOG_logtostderr=0
EOF
if [[ -n "$USER_VARS" ]]; then
  echo "$USER_VARS" >> /etc/orbi360-nvr.env
fi
chmod 600 /etc/orbi360-nvr.env

# Config inicial: si no existe, Frigate genera una con OpenVINO en CPU. Con iGPU Intel
# conviene detectar en la GPU y decodificar el video por VA-API.
if [[ $HAS_IGPU == 1 && ! -e /config/config.yml && ! -e /config/config.yaml ]]; then
  CONFIG_VERSION="$(grep -oP 'CURRENT_CONFIG_VERSION = "\K[^"]+' "$SRC/frigate/util/config.py")"
  cat > /config/config.yml <<EOF
mqtt:
  enabled: false

detectors:
  ov:
    type: openvino
    device: GPU

model:
  width: 300
  height: 300
  input_tensor: nhwc
  input_pixel_format: bgr
  path: /openvino-model/ssdlite_mobilenet_v2.xml
  labelmap_path: /openvino-model/coco_91cl_bkgr.txt

# ffmpeg 5.0 + VA-API: la combinacion validada en el laboratorio para leer las camaras
ffmpeg:
  path: "5.0"
  hwaccel_args: preset-vaapi

detect:
  enabled: true

# 7 dias de todo lo que tenga movimiento y de las alertas y detecciones de la IA
record:
  enabled: true
  motion:
    days: 7
  alerts:
    retain:
      days: 7
  detections:
    retain:
      days: 7

objects:
  track:
    - person
    - car

cameras: {}  # Sin camaras: agregarlas desde Ajustes > Red de camaras
version: $CONFIG_VERSION
EOF
fi

# Puertos internos solo en localhost. En Docker el 5000 (API sin login, con permisos
# de admin) y el 1984 (API de go2rtc) quedan dentro del contenedor; instalado nativo
# escucharian en toda la red. La interfaz web sigue en el 8971 (con login) via nginx.
# Si config.yml todavia no existe, se crea con la misma config por defecto de Frigate.
CONFIG_VERSION="$(grep -oP 'CURRENT_CONFIG_VERSION = "\K[^"]+' "$SRC/frigate/util/config.py")"
CONFIG_VERSION="$CONFIG_VERSION" python3 - <<'EOF'
import os
from pathlib import Path
from ruamel.yaml import YAML

yaml = YAML()
path = Path("/config/config.yml")
if path.exists():
    cfg = yaml.load(path.read_text()) or {}
else:
    cfg = yaml.load(
        "mqtt:\n  enabled: false\n"
        "detectors:\n  ov:\n    type: openvino\n    device: CPU\n"
        "model:\n  width: 300\n  height: 300\n  input_tensor: nhwc\n"
        "  input_pixel_format: bgr\n"
        "  path: /openvino-model/ssdlite_mobilenet_v2.xml\n"
        "  labelmap_path: /openvino-model/coco_91cl_bkgr.txt\n"
        "detect:\n  enabled: true\n"
        "objects:\n  track:\n    - person\n    - car\n"
        "cameras: {}\n"
        f"version: {os.environ['CONFIG_VERSION']}\n"
    )

changed = not path.exists()
listen = cfg.setdefault("networking", {}).setdefault("listen", {})
if "internal" not in listen:
    listen["internal"] = "127.0.0.1:5000"
    changed = True
api = cfg.setdefault("go2rtc", {}).setdefault("api", {})
if "listen" not in api:
    api["listen"] = "127.0.0.1:1984"
    changed = True
# Frigate trae la deteccion apagada por defecto: sin esta clave las camaras graban
# pero no se registra ningun objeto (ni eventos ni busqueda). Si ya existe, se respeta.
if "detect" not in cfg:
    cfg["detect"] = {"enabled": True}
    changed = True
    print("config.yml: deteccion de objetos activada")
# Tambien trae la grabacion apagada: una camara agregada se veria en vivo sin guardar nada
if "record" not in cfg:
    cfg["record"] = {
        "enabled": True,
        "motion": {"days": 7},
        "alerts": {"retain": {"days": 7}},
        "detections": {"retain": {"days": 7}},
    }
    changed = True
    print("config.yml: grabacion activada (7 dias)")

# reset_admin_password olvidado en config.yml cambia la clave de admin en cada
# reinicio (paso dos veces en el laboratorio, 2026-11): se usa orbi360-clave-admin
auth = cfg.get("auth")
if isinstance(auth, dict) and auth.get("reset_admin_password"):
    del auth["reset_admin_password"]
    if not auth:
        del cfg["auth"]
    changed = True
    print("config.yml: quitado auth.reset_admin_password (para otra clave: orbi360-clave-admin)")

if changed:
    with path.open("w") as f:
        yaml.dump(cfg, f)
    print("config.yml actualizado (puertos internos solo en localhost)")
EOF

# Cache de grabaciones en RAM, como el tmpfs que recomienda la documentacion
if ! grep -q " /tmp/cache " /etc/fstab; then
  echo "tmpfs /tmp/cache tmpfs defaults,nofail,size=1g 0 0" >> /etc/fstab
fi
mountpoint -q /tmp/cache || mount /tmp/cache || echo "Aviso: no se pudo montar tmpfs en /tmp/cache, se usara disco"

# --- Servicios systemd (reemplazan a s6-overlay) ---
msg "Configurando servicios"
LOGGER=/usr/local/orbi360/bin/orbi360-log

cat > /etc/systemd/system/orbi360-go2rtc.service <<EOF
[Unit]
Description=Orbi360 NVR - go2rtc (restream de camaras)
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=/etc/orbi360-nvr.env
ExecStartPre=/bin/mkdir -p /tmp/cache /config
ExecStart=/bin/bash -c 'exec /usr/local/orbi360/run/go2rtc 2>&1 | $LOGGER go2rtc'
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# Frigate regenera la config de go2rtc al arrancar, por eso lo reinicia (como el reinicio
# completo del contenedor en Docker). Wants= y no Requires= para no crear un ciclo.
cat > /etc/systemd/system/orbi360-nvr.service <<EOF
[Unit]
Description=Orbi360 NVR
After=network-online.target orbi360-go2rtc.service
Wants=network-online.target orbi360-go2rtc.service

[Service]
EnvironmentFile=/etc/orbi360-nvr.env
ExecStartPre=/bin/rm -f /dev/shm/.frigate-is-stopping
ExecStartPre=/bin/mkdir -p /tmp/cache /config /media/frigate
ExecStartPre=-/bin/systemctl --no-block restart orbi360-go2rtc.service
ExecStart=/bin/bash -c 'exec /usr/local/orbi360/run/frigate 2>&1 | $LOGGER frigate'
Restart=always
RestartSec=5
TimeoutStopSec=60
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/orbi360-nginx.service <<EOF
[Unit]
Description=Orbi360 NVR - nginx (interfaz web y API)
After=network-online.target orbi360-nvr.service
Wants=network-online.target

[Service]
EnvironmentFile=/etc/orbi360-nvr.env
ExecStart=/bin/bash -c 'exec /usr/local/orbi360/run/nginx 2>&1 | $LOGGER nginx'
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

# --- Mosaicos SRT (orbi360/mosaico + Ajustes > Mosaico SRT en la interfaz) ---
# Cada mosaico es una instancia de orbi360-mosaico@<id>.service. La lista vive en
# /config/orbi360/mosaics.json y se administra desde la interfaz web.
command -v srt-live-transmit >/dev/null || apt-get -qq install -y --no-install-recommends srt-tools
# Si el script cambia, los mosaicos en marcha se reinician al final: "mosaics apply"
# solo reinicia los que cambiaron de configuracion y seguirian con el script viejo
MOSAIC_BIN=/usr/local/orbi360/bin/orbi360-mosaico
MOSAIC_SCRIPT_CHANGED=0
cmp -s "$SRC/orbi360/mosaico/orbi360-mosaico.sh" "$MOSAIC_BIN" || MOSAIC_SCRIPT_CHANGED=1
install -m 755 "$SRC/orbi360/mosaico/orbi360-mosaico.sh" "$MOSAIC_BIN"

cat > /etc/systemd/system/orbi360-mosaico@.service <<EOF
[Unit]
Description=Orbi360 NVR - mosaico SRT %i
After=orbi360-go2rtc.service
Wants=orbi360-go2rtc.service

[Service]
Environment=CONF=/config/orbi360/mosaics/%i.conf
ExecStart=/usr/local/orbi360/bin/orbi360-mosaico
Restart=always
RestartSec=5
KillMode=control-group

[Install]
WantedBy=multi-user.target
EOF

# --- Localizador de camaras por MAC (frigate/orbi360/camlocator.py) ---
# Cada 3 minutos escanea la red: si una camara cambio de IP por DHCP actualiza su
# direccion, y avisa de equipos nuevos con RTSP. Se ve en Ajustes > Red de camaras.
command -v arp-scan >/dev/null || apt-get -qq install -y --no-install-recommends arp-scan

cat > /etc/systemd/system/orbi360-camlocator.service <<EOF
[Unit]
Description=Orbi360 NVR - localizador de camaras por MAC
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/opt/frigate
ExecStart=/usr/bin/python3 -m frigate.orbi360.camlocator run
TimeoutStartSec=300
EOF

cat > /etc/systemd/system/orbi360-camlocator.timer <<EOF
[Unit]
Description=Orbi360 NVR - escanea la red de camaras cada 3 minutos

[Timer]
OnBootSec=3min
OnUnitActiveSec=3min

[Install]
WantedBy=timers.target
EOF

# Version anterior: un unico servicio configurado en /etc/orbi360-mosaico.conf
if [[ -f /etc/systemd/system/orbi360-mosaico.service ]]; then
  if [[ -d /run/systemd/system ]]; then
    systemctl disable --now orbi360-mosaico.service || true
  fi
  rm -f /etc/systemd/system/orbi360-mosaico.service
fi

mosaics() { (cd /opt/frigate && python3 -m frigate.orbi360.mosaics "$@"); }

if [[ -f /etc/orbi360-mosaico.conf && ! -f /config/orbi360/mosaics.json ]]; then
  mosaics migrate && mv /etc/orbi360-mosaico.conf /etc/orbi360-mosaico.conf.migrado
fi

# Instalacion nueva: crear un mosaico con las primeras 4 camaras, si ya hay 4
if [[ ! -f /config/orbi360/mosaics.json ]]; then
  (cd /opt/frigate && python3 - <<'EOF'
from ruamel.yaml import YAML
from frigate.orbi360 import mosaics

try:
    cfg = YAML(typ="safe").load(open("/config/config.yml")) or {}
except FileNotFoundError:
    cfg = {}
cams = list(cfg.get("cameras") or {})[:4]
streams = set((cfg.get("go2rtc") or {}).get("streams") or {})
if len(cams) == 4:
    picked = [f"{c}_sub" if f"{c}_sub" in streams else c for c in cams]
    mosaics.save(mosaics.MosaicList(mosaics=[
        mosaics.Mosaic(id="principal", name="Principal", streams=picked, srt_port=9999)
    ]))
    print("Mosaico 'principal' creado con:", ", ".join(picked))
EOF
  )
fi

if [[ -d /run/systemd/system ]]; then
  systemctl daemon-reload
  systemctl enable orbi360-go2rtc.service orbi360-nvr.service orbi360-nginx.service
  systemctl restart orbi360-go2rtc.service orbi360-nvr.service orbi360-nginx.service
  mosaics apply || echo "Aviso: no se pudieron aplicar los mosaicos SRT"
  systemctl enable --now orbi360-camlocator.timer || echo "Aviso: no se pudo activar el localizador de camaras"
  if (( MOSAIC_SCRIPT_CHANGED )); then
    echo "Script de mosaicos actualizado: reiniciando los mosaicos en marcha"
    systemctl try-restart 'orbi360-mosaico@*.service' || true
  fi
else
  echo "Aviso: systemd no esta activo; los servicios quedaron instalados pero no se iniciaron"
fi

IP_ADDR="$(hostname -I | awk '{print $1}')"
msg "Orbi360 NVR $VERSION-$COMMIT instalado"
cat <<EOF

  Interfaz web:   https://$IP_ADDR:8971   (certificado autofirmado: aceptar la advertencia)

  El primer arranque tarda 1-2 minutos. La contrasena inicial del usuario
  "admin" aparece en el log; para verla:

    grep -A2 -i password /dev/shm/logs/frigate/current

  Comandos utiles:
    systemctl status orbi360-nvr          estado del servicio
    journalctl -u orbi360-nvr -f          log en vivo
    nano /config/config.yml               configuracion
    orbi360-actualizar                    actualizar a la ultima version
    orbi360-respaldo                      respaldar la configuracion (cambio de equipo)

  Camaras: Ajustes > Red de camaras (clave de las camaras, escanear, Agregar)
  Mosaicos SRT y avisos por Telegram: Ajustes > Mosaico SRT

  Log de esta instalacion: $LOG
EOF
