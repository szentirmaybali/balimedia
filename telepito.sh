#!/usr/bin/env bash
# balimedia telepítő.
#   bash telepito.sh           üres gépre: a balimedia, a Prowlarr, a qBittorrent és a lejátszó telepítése és beállítása.
#                              Előbb kérdez és megmutatja, mit fog csinálni; újra is futtatható.
#   bash telepito.sh --check   csak megnézi a Dockert, a futó appokat és a mappák bekötését. Nem módosít semmit.
set -u

MIN_COMPOSE="2.24"
APPS="prowlarr qbittorrent jellyfin plex balimedia"
declare -A PORT=([prowlarr]=9696 [qbittorrent]=8080 [jellyfin]=8096 [plex]=32400 [balimedia]=8095)
declare -A LABEL=([prowlarr]=Prowlarr [qbittorrent]=qBittorrent [jellyfin]=Jellyfin [plex]=Plex [balimedia]=balimedia)
declare -A C_NAME C_RUN C_NET C_MOUNTS C_PORTS C_ENV C_NETS C_WEB   # app -> its container
BAD=0 WARN=0

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' B=$'\e[1m' N=$'\e[0m'; else G='' Y='' R='' B='' N=''; fi
head_() { printf '\n%s%s%s\n' "$B" "$1" "$N"; }
ok()    { printf '  %s✓%s %s\n' "$G" "$N" "$1"; }
info()  { printf '  · %s\n' "$1"; }
warn()  { printf '  %s!%s %s\n' "$Y" "$N" "$1"; WARN=$((WARN + 1)); }
bad()   { printf '  %s✗ %s%s\n' "$R" "$1" "$N"; BAD=$((BAD + 1)); }
todo()  { printf '      → %s\n' "$1"; }

usage() { sed -n '2,5s/^# \{0,1\}//p' "$0"; }

# ---- a rendszer ---------------------------------------------------------------------------------

at_least() { [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | head -n1)" = "$1" ]; }   # at_least 2.24 2.40.3

check_system() {
  head_ "Rendszer"
  local os arch
  os=$( (. /etc/os-release 2>/dev/null && echo "${PRETTY_NAME:-}") || true)
  arch=$(uname -m)
  case $arch in
    x86_64|aarch64|arm64) ok "${os:-ismeretlen rendszer}, $arch" ;;
    *) bad "$arch processzorhoz nincs kész balimedia (amd64 és arm64 van)" ;;
  esac
}

check_docker() {   # 1 = nincs mivel folytatni
  head_ "Docker"
  if ! command -v docker >/dev/null 2>&1; then
    bad "nincs telepítve a Docker"
    todo "Leírás: https://docs.docker.com/engine/install/"
    return 1
  fi
  local err ver compose
  if ! ver=$(docker version --format '{{.Server.Version}}' 2>/dev/null) || [ -z "$ver" ]; then
    err=$(docker version 2>&1 >/dev/null || true)
    case $err in
      *"permission denied"*)
        bad "a Docker fut, de nincs jogod használni"
        todo "Futtasd sudo-val, vagy vedd fel magad a docker csoportba: sudo usermod -aG docker \$USER, majd lépj ki és be" ;;
      *)
        bad "a Docker telepítve van, de nem fut"
        todo "Indítsd el: sudo systemctl enable --now docker" ;;
    esac
    return 1
  fi
  ok "Docker $ver"
  compose=$(docker compose version --short 2>/dev/null || true); compose=${compose#v}
  if [ -z "$compose" ]; then
    bad "hiányzik a Docker Compose"
    todo "Ubuntun és Debianon: sudo apt install docker-compose-plugin (vagy docker-compose-v2)"
  elif at_least "$MIN_COMPOSE" "$compose"; then
    ok "Docker Compose $compose"
  else
    bad "a Docker Compose túl régi: $compose, legalább $MIN_COMPOSE kell"
  fi
  case $(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true) in
    /var/snap/*) warn "a Docker snap csomagból fut: a saját mappádon kívüli lemezeket általában nem látja" ;;
  esac
  return 0
}

# ---- a futó appok -------------------------------------------------------------------------------

app_of() {   # image neve -> app
  local name=${1##*/}; name=${name%%@*}; name=${name%%:*}
  case $name in
    prowlarr|arch-prowlarr) echo prowlarr ;;
    qbittorrent|qbittorrent-nox|docker-qbittorrent*|arch-qbittorrent*) echo qbittorrent ;;
    jellyfin|arch-jellyfin) echo jellyfin ;;
    plex|pms-docker|arch-plex|arch-plexpass) echo plex ;;
    balimedia) echo balimedia ;;
  esac
}

# Csak a felsorolt környezeti változókat kéri le: jelszó vagy kulcs nem kerül ide.
FORMAT='{{.Name}}|{{.Config.Image}}|{{.State.Running}}|{{.HostConfig.NetworkMode}}|{{range .Mounts}}{{.Source}}>{{.Destination}};{{end}}|{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}{{$p}}={{.HostPort}}@{{.HostIp}};{{end}}{{end}}|{{range .Config.Env}}{{$e := split . "="}}{{if eq (index $e 0) "PUID" "PGID" "WEBUI_PORT"}}{{.}};{{end}}{{end}}|{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}'

find_apps() {
  local ids app name image run net mounts ports env nets
  ids=$(docker ps -aq) || return 0
  [ -n "$ids" ] || return 0
  while IFS='|' read -r name image run net mounts ports env nets; do
    app=$(app_of "$image"); [ -n "$app" ] || continue
    if [ -n "${C_NAME[$app]:-}" ]; then   # több is van: a futó számít, azon belül az, amelyiknek az app a neve
      if [ "$run" != true ]; then continue; fi
      if [ "${C_RUN[$app]}" = true ]; then
        if [ "${name#/}" != "$app" ]; then warn "több ${LABEL[$app]} konténer fut; ezt nem nézem: ${name#/}"; continue; fi
        warn "több ${LABEL[$app]} konténer fut; ezt nem nézem: ${C_NAME[$app]}"
      fi
    fi
    case $net in container:*)   # egy másik konténer hálózatán (VPN): a portjai annál vannak
      ports=$(docker inspect --format '{{range $p, $b := .HostConfig.PortBindings}}{{range $b}}{{$p}}={{.HostPort}}@{{.HostIp}};{{end}}{{end}}' "${net#container:}" 2>/dev/null || true) ;;
    esac
    C_NAME[$app]=${name#/} C_RUN[$app]=$run C_NET[$app]=$net C_MOUNTS[$app]=$mounts C_PORTS[$app]=$ports C_ENV[$app]=$env C_NETS[$app]=$nets
  done < <(docker inspect --format "$FORMAT" $ids 2>/dev/null)
}

env_of() { local e; IFS=';' read -ra e <<<"${C_ENV[$1]:-}"; for e in "${e[@]}"; do [ "${e%%=*}" = "$2" ] && echo "${e#*=}"; done; }

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

inner_port() { local p; [ "$1" = qbittorrent ] && p=$(env_of "$1" WEBUI_PORT); echo "${p:-${PORT[$1]}}"; }

published() {   # a konténer webes portja kívülről: "port@cím", vagy semmi
  local p inner; inner=$(inner_port "$1")
  if [ "${C_NET[$1]}" = host ]; then echo "$inner@"; return; fi
  IFS=';' read -ra p <<<"${C_PORTS[$1]}"
  for p in "${p[@]}"; do [ "${p%%=*}" = "$inner/tcp" ] && { echo "${p#*=}"; return; }; done
}

check_apps() {
  head_ "Appok"
  local app pub port ip
  for app in $APPS; do
    if [ -z "${C_NAME[$app]:-}" ]; then
      if port_open "${PORT[$app]}"; then warn "${LABEL[$app]}: nincs ilyen konténer, de a ${PORT[$app]} portot már használja valami"
      else info "${LABEL[$app]}: nincs (a ${PORT[$app]} port szabad)"; fi
      continue
    fi
    if [ "${C_RUN[$app]}" != true ]; then warn "${LABEL[$app]}: van konténere (${C_NAME[$app]}), de áll"; continue; fi
    pub=$(published "$app"); port=${pub%@*} ip=${pub#*@}
    C_WEB[$app]=$port
    if [ -z "$pub" ]; then
      warn "${LABEL[$app]}: fut, de nem ad ki portot a gépre"
      [ "$app" = balimedia ] || todo "a balimediát a hálózatára kell kötni: ${C_NETS[$app]% } (README, B rész), a cím http://${C_NAME[$app]}:$(inner_port "$app")"
    elif ! port_open "$port" && [ "$ip" != 127.0.0.1 ] && [ -z "${ip//[0.:]/}" ]; then
      warn "${LABEL[$app]}: fut, de a $port porton nem válaszol"
    elif [ "$ip" = 127.0.0.1 ] && [ "$app" != balimedia ]; then
      warn "${LABEL[$app]}: a $port port csak a gépről magáról érhető el, egy másik konténerből nem"
    else
      ok "${LABEL[$app]}: fut, port: $port"
    fi
    if [ "$app" = qbittorrent ] && [ -n "$pub" ] && [ "$port" != "$(inner_port "$app")" ]; then
      bad "a qBittorrent külső portja ($port) nem egyezik a sajátjával ($(inner_port "$app")): így minden belépést elutasít"
      todo "legyen a WEBUI_PORT értéke is $port, és a port sora $port:$port"
    fi
  done
}

# ---- a mappák -----------------------------------------------------------------------------------

mount_of() {   # app útvonal -> a leghosszabb egyező csatolás: "gép>konténer"
  local m list best='' dst
  IFS=';' read -ra list <<<"${C_MOUNTS[$1]:-}"
  for m in "${list[@]}"; do
    dst=${m##*>}
    case $2/ in "${dst%/}"/*) [ ${#dst} -gt ${#best} ] && best=$dst && echo "$m" ;; esac
  done | tail -n1
}

host_path() { local m; m=$(mount_of "$1" "$2"); [ -n "$m" ] || return 0; local dst=${m##*>}; echo "${m%>*}${2#"${dst%/}"}"; }

device() { local p=$1; while [ ! -e "$p" ] && [ "$p" != / ]; do p=$(dirname "$p"); done; stat -Lc %d "$p" 2>/dev/null; }

sees() {   # látja-e az app a gép $2 mappáját (bármilyen néven)
  local m list src
  IFS=';' read -ra list <<<"${C_MOUNTS[$1]:-}"
  for m in "${list[@]}"; do src=${m%>*}; case $2/ in "${src%/}"/*) echo "${m##*>}${2#"${src%/}"}"; return ;; esac; done
}

owner() { stat -Lc '%u:%g' "$1" 2>/dev/null; }

free_gb() { df -Pk "$1" 2>/dev/null | awk 'NR == 2 { printf "%d", $4 / 1048576 }'; }

MEDIA='' FOLDERS_OK=0 SAVE=/data/downloads
check_folders() {
  head_ "Mappák"
  local app m list dir dl want got seen=0
  if [ -z "${C_NAME[qbittorrent]:-}" ]; then
    info "nincs qBittorrent, ezért nincs mihez igazodni: a médialemezt te választod ki"
    df -Pk -x tmpfs -x devtmpfs -x overlay -x squashfs -x efivarfs 2>/dev/null | awk 'NR > 1 && $4 > 20971520 && $6 !~ /^\/(boot|var\/lib\/docker|snap)/ { printf "  · szabad hely: %d GB itt: %s\n", $4 / 1048576, $6 }'
    return
  fi
  # Ahová a qBittorrent alapból tölt, ha az a médialemezen van; különben a balimedia szokásos mappája
  if [ "${C_RUN[qbittorrent]}" = true ]; then
    got=$(docker exec "${C_NAME[qbittorrent]}" sed -n 's/^Session\\DefaultSavePath=//p' /config/qBittorrent/qBittorrent.conf 2>/dev/null | head -n1)
    case $got in /data/?*) SAVE=${got%/} ;; esac
  fi
  dl=${SAVE#/data/}
  m=$(mount_of qbittorrent "$SAVE")
  if [ -z "$m" ] || [ "$m" != "$(mount_of qbittorrent /data/media/movies)" ]; then
    bad "a qBittorrent nem egyben, /data néven kapja meg a médialemezt: így a kész letöltés nem tehető a mappájába"
    IFS=';' read -ra list <<<"${C_MOUNTS[qbittorrent]}"
    for m in "${list[@]}"; do case ${m##*>} in ''|/config|/config/*) ;; *) info "most ezt látja: ${m%>*} néven ${m##*>}" ;; esac; done
    todo "a compose fájljában a letöltések és a média közös szülőmappáját add meg: - /a/kozos/mappa:/data"
    todo "a már futó letöltések helyét utána a qBittorrentben is át kell állítani"
    return
  fi
  MEDIA=$(host_path qbittorrent /data)
  ok "médialemez: $MEDIA (a qBittorrentben /data), szabad hely: $(free_gb "$MEDIA") GB"
  FOLDERS_OK=1
  for dir in "$dl" media/movies media/tv; do
    if [ -d "$MEDIA/$dir" ]; then ok "$dir megvan"
    else warn "$MEDIA/$dir nincs: hozd létre, vagy a Beállításokban add meg, nálad mi a neve"; fi
  done
  if [ -d "$MEDIA/$dl" ] && [ "${C_RUN[qbittorrent]}" = true ] && [ -n "$(env_of qbittorrent PUID)" ] &&
     ! docker exec -u "$(env_of qbittorrent PUID):$(env_of qbittorrent PGID)" "${C_NAME[qbittorrent]}" test -w "$SAVE" 2>/dev/null; then
    bad "a qBittorrent nem tud írni a letöltések mappájába: $MEDIA/$dl"
    todo "sudo chown $(env_of qbittorrent PUID):$(env_of qbittorrent PGID) $MEDIA/$dl"
    FOLDERS_OK=0
  fi
  if [ "$(device "$MEDIA/$dl")" != "$(device "$MEDIA/media/movies")" ] || [ "$(device "$MEDIA/$dl")" != "$(device "$MEDIA/media/tv")" ]; then
    bad "a letöltések és a media külön lemezen van: a kész letöltés nem tehető át dupla helyfoglalás nélkül"
    FOLDERS_OK=0
  fi
  want=$(env_of qbittorrent PUID):$(env_of qbittorrent PGID); got=$(owner "$MEDIA/media/movies")
  if [ "$want" != : ] && [ -n "$got" ] && [ "$want" != "$got" ]; then
    warn "a qBittorrent $want nevében fut, a filmek mappája viszont $got tulajdona"
  fi
  for app in jellyfin plex; do
    [ -n "${C_NAME[$app]:-}" ] || continue
    seen=1
    for dir in media/movies media/tv; do
      got=$(sees "$app" "$MEDIA/$dir")
      if [ -n "$got" ]; then ok "${LABEL[$app]} látja: $dir (nála $got)"
      else bad "${LABEL[$app]} nem látja ezt a mappát: $MEDIA/$dir"; todo "a compose fájljába: - $MEDIA/media:/data/media"; FOLDERS_OK=0; fi
    done
  done
  [ $seen = 1 ] || info "nincs lejátszó konténer"
  [ -z "${C_NAME[balimedia]:-}" ] || [ "$(host_path balimedia /data)" = "$MEDIA" ] ||
    warn "a futó balimedia nem látja a médialemezt /data néven: az önálló módhoz az új compose fájl kell"
}

# ---- a futó balimedia önmagáról -----------------------------------------------------------------

check_balimedia() {
  [ "${C_RUN[balimedia]:-}" = true ] || return 0
  head_ "A futó balimedia kapcsolatai"
  local state text out
  if ! docker exec "${C_NAME[balimedia]}" test -f app/selfcheck.py 2>/dev/null; then
    info "ez a változat még nem tudja ellenőrizni magát; a Beállítások oldala mutatja"
    return
  fi
  out=$(docker exec "${C_NAME[balimedia]}" python -m app.selfcheck 2>/dev/null) || { bad "az önellenőrzés nem futott le"; return; }
  while IFS=$'\t' read -r state text; do
    case $state in ok) ok "$text" ;; warn) warn "$text" ;; bad) bad "$text" ;; esac
  done <<<"$out"
}

# ---- mi a teendő --------------------------------------------------------------------------------

summary() {
  head_ "Összegzés"
  local app missing='' cfg
  for app in prowlarr qbittorrent; do [ -n "${C_NAME[$app]:-}" ] || missing+="$app,"; done
  [ -n "${C_NAME[jellyfin]:-}${C_NAME[plex]:-}" ] || missing+="jellyfin,"
  missing=${missing%,}
  if [ -n "${C_NAME[balimedia]:-}" ]; then info "a balimedia már telepítve van ezen a gépen"
  elif [ "$missing" = prowlarr,qbittorrent,jellyfin ]; then info "üres gép: minden app telepíthető a balimediával együtt"
  elif [ -n "$missing" ]; then info "részben kész: ezek hiányoznak még: ${missing//,/, }"
  else info "minden app megvan: csak a balimediát kell mellé telepíteni"; fi
  if [ -z "${C_NAME[qbittorrent]:-}" ] || [ $FOLDERS_OK = 1 ]; then
    info "a .env fájlba ez illik:"
    printf '        MEDIA_DIR=%s\n        COMPOSE_PROFILES=%s\n' "${MEDIA:-<a médialemez mappája>}" "$missing"
    [ -z "${C_NAME[prowlarr]:-}" ] || { cfg=$(host_path prowlarr /config); [ -z "$cfg" ] || printf '        PROWLARR_CONFIG=%s\n' "$cfg"; }
    app=$(env_of qbittorrent PUID); [ -z "$app" ] || printf '        PUID=%s\n        PGID=%s\n' "$app" "$(env_of qbittorrent PGID)"
    [ "$SAVE" = /data/downloads ] || printf '        QBIT_FOLDER=%s\n' "$SAVE"
    [ -z "${C_WEB[qbittorrent]:-}" ] || [ "${C_WEB[qbittorrent]}" = 8080 ] || printf '        QBIT_PORT=%s\n' "${C_WEB[qbittorrent]}"
  fi
}

finish() {
  echo
  if [ $BAD -gt 0 ]; then printf '%s%d hiba%s, %d figyelmeztetés. Nem módosítottam semmit.\n' "$R" $BAD "$N" $WARN; exit 1; fi
  printf '%sNincs hiba%s, %d figyelmeztetés. Nem módosítottam semmit.\n' "$G" "$N" $WARN
}

# ---- telepítés üres gépre -----------------------------------------------------------------------

RAW=https://raw.githubusercontent.com/szentirmaybali/balimedia/main
DIR='' ACCOUNT='' PASSWORD='' TMDB='' CLAIM='' PLAYERS='' QPORT=8080 BPORT=8095 RUN_UID='' RUN_GID='' RESUME=0

stop_() { printf '\n%s%s%s\n' "$R" "$1" "$N"; exit 1; }

ask() {   # ask változó "kérdés" [alapérték]
  local answer
  printf '\n%s%s%s%s: ' "$B" "$2" "$N" "${3:+ [$3]}"
  IFS= read -r answer || stop_ "Megszakítva."
  printf -v "$1" '%s' "${answer:-${3:-}}"
}

secret() {   # a begépelt szöveg nem látszik
  local answer
  printf '\n%s%s%s: ' "$B" "$2" "$N"
  if [ -t 0 ]; then IFS= read -rs answer || stop_ "Megszakítva."; echo; else IFS= read -r answer || stop_ "Megszakítva."; fi
  printf -v "$1" '%s' "$answer"
}

yes_() { local a; ask a "$1 (i/n)"; case $a in i|I|igen|Igen|IGEN) return 0 ;; esac; return 1; }

install_docker() {   # a Docker hivatalos telepítője, csak igen után
  local id script
  id=$( (. /etc/os-release 2>/dev/null && echo "${ID:-}") || true)
  case $id in
    ubuntu|debian) ;;
    *) stop_ "Ezen a rendszeren neked kell telepítened a Dockert: https://docs.docker.com/engine/install/ . Utána indítsd újra ezt a telepítőt." ;;
  esac
  head_ "Docker"
  info "ezen a gépen nincs Docker, a balimedia pedig abban fut"
  info "a hivatalos telepítőt tölteném le (https://get.docker.com), és sudo-val futtatnám; a jelszavadat a sudo kéri"
  info "utána a felhasználódat ($(id -un)) felvenném a docker csoportba: a csoport tagjai a gépen rendszergazdai jogot kapnak"
  yes_ "Telepítsem a Dockert?" || stop_ "Docker nélkül nem megy tovább. Semmit nem módosítottam."
  script=$(mktemp)
  curl -fsSL https://get.docker.com -o "$script" || stop_ "Nem sikerült letölteni a Docker telepítőjét."
  as_root sh "$script" || stop_ "A Docker telepítése nem sikerült, a hibaüzenet fent van."
  rm -f "$script"
  [ "$(id -u)" = 0 ] || as_root usermod -aG docker "$(id -un)"
}

as_root() { if [ "$(id -u)" = 0 ]; then "$@"; else sudo "$@"; fi; }

need_docker() {
  command -v docker >/dev/null 2>&1 || install_docker
  # a most kapott csoporttagság csak új belépéskor él: ezt a futást az sg indítja újra vele
  if ! docker version >/dev/null 2>&1 && [ -z "${BALIMEDIA_SG:-}" ] && id -nG "$(id -un)" | tr ' ' '\n' | grep -qx docker && command -v sg >/dev/null; then
    BALIMEDIA_SG=1 exec sg docker -c "bash $(printf '%q' "$(readlink -f "$0")")"
  fi
  check_docker && [ $BAD = 0 ] || stop_ "Előbb ezt kell megoldani, aztán indítsd újra a telepítőt."
}

plain_path() { case $1 in /*) ;; *) return 1 ;; esac; case $1 in *[\'\"\$\\\#:\`]*|*..*) return 1 ;; esac; }

shared() {   # hálózati, vagy a virtuális gépbe a gazdagépről megosztott mappa?
  local p=$1
  while [ ! -e "$p" ] && [ "$p" != / ]; do p=$(dirname "$p"); done
  case $(stat -fc %T "$p" 2>/dev/null; df -PT "$p" 2>/dev/null | awk 'NR == 2 { print $2 }') in *vboxsf*|*nfs*|*cifs*|*smb*|*9p*|*virtiofs*|*sshfs*|*vmhgfs*) return 0 ;; esac
  return 1
}

folder_question() {   # folder_question változó "kérdés" alapérték
  while :; do
    ask "$1" "$2" "$3"
    printf -v "$1" '%s' "${!1%/}"
    if ! plain_path "${!1}"; then
      warn "teljes útvonal kell (/-rel kezdődik), idézőjel, kettőspont, # és \$ nélkül"
    elif shared "${!1}"; then
      warn "ez hálózati vagy megosztott mappa, nem a gép saját lemeze"
    else return; fi
  done
}

disks() {   # "szabad kB, hely": csak saját, linuxos lemezek; hálózati és megosztott mappa, pendrive nem
  df -Pk -t ext4 -t ext3 -t xfs -t btrfs -t zfs -t f2fs 2>/dev/null | awk 'NR > 1 && $6 !~ /^\/(boot|var|snap|etc)/ { free = $4; sub(/^([^ ]+ +){5}/, ""); print free, $0 }' | sort -rn
}

best_disk() {   # a legtöbb szabad helyű, amelyre írhatsz; a rendszerlemezen a saját mappádban
  local free at
  while read -r free at; do
    case $at in ''|/|/home|"$HOME") continue ;; esac
    if [ -d "$at" ] && [ -w "$at" ]; then echo "$at"; return; fi
  done < <(disks)
  echo "$HOME/media"
}

free_port() { local p=$1; while port_open "$p"; do p=$((p + 1)); done; echo "$p"; }

questions() {
  if [ -e "$DIR/.env" ] || [ -e "$DIR/compose.yaml" ]; then stop_ "A $DIR mappában már van egy telepítés, azt nem írom felül. Válassz másikat."; fi
  local free at
  while read -r free at; do info "$((free / 1048576)) GB szabad itt: $at"; done < <(disks)
  folder_question MEDIA "Hová kerüljenek a letöltések, a filmek és a sorozatok? (egy lemezre)" "$(best_disk)"
  local a again
  while [ -z "$PLAYERS" ]; do
    ask a "Lejátszó: 1 = Jellyfin, 2 = Plex, 3 = mindkettő, 0 = egyik sem" 1
    case $a in 1) PLAYERS=jellyfin ;; 2) PLAYERS=plex ;; 3) PLAYERS=jellyfin,plex ;; 0) PLAYERS=none ;; esac
  done
  [ "$PLAYERS" != none ] || PLAYERS=''
  printf '\n  · Egy közös fiók készül a balimediához, a Prowlarrhoz, a qBittorrenthez%s.\n' "$(case $PLAYERS in *jellyfin*) echo ' és a Jellyfinhez' ;; esac)"
  account_question
  while :; do
    secret PASSWORD "Jelszó (legalább 8 karakter, nem látszik)"
    if [ ${#PASSWORD} -lt 8 ]; then warn "legalább 8 karakter kell"; continue; fi
    secret again "Még egyszer"
    [ "$PASSWORD" = "$again" ] && break
    warn "a kettő nem egyezik"
  done
  printf '\n  · A TMDB-kulcs ingyenes: https://www.themoviedb.org/settings/api. Ebből ismeri fel a filmeket.\n'
  secret TMDB "TMDB-kulcs (nem látszik; Enter = később, a Beállításokban)"
  TMDB=${TMDB//[[:space:]]/}
}

account_question() {
  while :; do
    ask ACCOUNT "Felhasználónév" "$(id -un)"
    [[ $ACCOUNT =~ ^[A-Za-z0-9._-]{3,32}$ ]] && return
    warn "3-32 karakter: ékezet nélküli betű, szám, pont, kötőjel vagy aláhúzás"
  done
}

ports() {
  local app
  for app in prowlarr ${PLAYERS//,/ }; do
    ! port_open "${PORT[$app]}" || stop_ "A ${PORT[$app]} portot már használja valami, a ${LABEL[$app]} pedig ezen fut. Állítsd le, ami foglalja, és indítsd újra a telepítőt."
  done
  QPORT=$(free_port 8080) BPORT=$(free_port 8095)
}

plan() {
  local app
  head_ "Ez fog történni"
  info "mappák, ha még nincsenek: $MEDIA/downloads, $MEDIA/media/movies, $MEDIA/media/tv"
  info "beállítások: $DIR (compose.yaml, .env és az appok adatai)"
  info "letöltés és indítás: balimedia, prowlarr, qbittorrent${PLAYERS:+, ${PLAYERS//,/, }} (1-3 GB)"
  info "portok: balimedia $BPORT, Prowlarr 9696, qBittorrent $QPORT$(for app in ${PLAYERS//,/ }; do printf ', %s %s' "${LABEL[$app]}" "${PORT[$app]}"; done)"
  info "az appok a gép indulásakor maguktól elindulnak, a fájlok $(id -nu "$RUN_UID" 2>/dev/null || echo "$RUN_UID") nevében készülnek"
  info "a közös fiók beállítása mindegyikben; a jelszó egyik fájlba sem kerül olvashatóan, kivéve a balimedia adatbázisát, ahonnan a qBittorrentbe belép"
  yes_ "Mehet?" || stop_ "Rendben, semmit nem módosítottam."
}

make_folders() {
  local d
  for d in "$DIR" "$MEDIA" "$MEDIA/downloads" "$MEDIA/media" "$MEDIA/media/movies" "$MEDIA/media/tv"; do
    [ -d "$d" ] && continue
    if ! mkdir -p "$d" 2>/dev/null; then
      info "a $d létrehozásához rendszergazdai jog kell, a sudo kérheti a jelszavadat"
      as_root mkdir -p "$d" && as_root chown "$RUN_UID:$RUN_GID" "$d" || stop_ "Nem sikerült létrehozni: $d"
    fi
    [ "$(id -u)" != 0 ] || chown "$RUN_UID:$RUN_GID" "$d"
  done
  for d in "$MEDIA/downloads" "$MEDIA/media/movies" "$MEDIA/media/tv"; do
    [ "$(id -u)" = 0 ] || [ -w "$d" ] || stop_ "Nincs jogod írni ide: $d . Javítás: sudo chown $RUN_UID:$RUN_GID $d"
  done
  [ "$(device "$MEDIA/downloads")" = "$(device "$MEDIA/media/movies")" ] && [ "$(device "$MEDIA/downloads")" = "$(device "$MEDIA/media/tv")" ] ||
    stop_ "A letöltések és a média külön lemezen van. Olyan mappát adj meg, amelyben mind egy lemezen van."
  d=.balimedia-proba-$$
  if ! { : >"$MEDIA/downloads/$d" && ln "$MEDIA/downloads/$d" "$MEDIA/media/movies/$d"; } 2>/dev/null; then
    rm -f "$MEDIA/downloads/$d"
    stop_ "Ezen a lemezen nem lehet egy fájlt két helyen mutatni (hardlink), ilyen például az exFAT. Linuxos fájlrendszer kell, például ext4."
  fi
  rm -f "$MEDIA/downloads/$d" "$MEDIA/media/movies/$d"
  mkdir -p "$DIR/data" "$DIR/config/prowlarr" "$DIR/config/qbittorrent"
  for d in ${PLAYERS//,/ }; do mkdir -p "$DIR/config/$d"; done
  chmod 700 "$DIR/data"   # a balimedia adatbázisában kulcsok vannak
  [ "$(id -u)" != 0 ] || chown -R "$RUN_UID:$RUN_GID" "$DIR"
  ok "a mappák megvannak"
}

write_files() {
  local here tz
  here=$(dirname "$(readlink -f "$0")")
  if [ -f "$here/compose.yaml" ]; then cp "$here/compose.yaml" "$DIR/compose.yaml"
  else curl -fsSL "$RAW/compose.yaml" -o "$DIR/compose.yaml"; fi || stop_ "Nem sikerült letölteni a compose.yaml fájlt."
  tz=$(cat /etc/timezone 2>/dev/null || readlink /etc/localtime 2>/dev/null | sed 's|.*/zoneinfo/||')
  case $tz in Etc/*|*UTC*) tz=Europe/Budapest ;; */*) ;; *) tz=Europe/Budapest ;; esac   # a szerverek alapból UTC-n állnak
  (umask 077 && cat >"$DIR/.env") <<EOF || stop_ "Nem sikerült írni ide: $DIR"
# A telepito.sh írta. A lehetőségek leírása: $RAW/.env.example
MEDIA_DIR='$MEDIA'
COMPOSE_PROFILES=prowlarr,qbittorrent${PLAYERS:+,$PLAYERS}
PUID=$RUN_UID
PGID=$RUN_GID
BALIMEDIA_USER=$RUN_UID:$RUN_GID
TZ=$tz
BALIMEDIA_PORT=$BPORT
QBIT_PORT=$QPORT
# Az appok a compose saját hálózatán érik el egymást
PROWLARR_URL=http://prowlarr:9696
QBIT_URL=http://qbittorrent:$QPORT
JELLYFIN_URL=http://jellyfin:8096
EOF
  [ -z "${BALIMEDIA_IMAGE:-}" ] || echo "BALIMEDIA_IMAGE=$BALIMEDIA_IMAGE" >>"$DIR/.env"
  ok "kész a compose.yaml és a .env"
}

compose() { docker compose --project-directory "$DIR" -f "$DIR/compose.yaml" "$@"; }

start_apps() {
  local here; here=$(dirname "$(readlink -f "$0")")
  head_ "Letöltés és indítás"
  if [ -f "$here/balimedia-image.tar.gz" ]; then docker load -i "$here/balimedia-image.tar.gz" </dev/null || stop_ "Nem sikerült betölteni a mellékelt image-et."; fi
  compose pull --policy missing </dev/null || stop_ "Nem sikerült letölteni az appokat. Indítsd újra a telepítőt, onnan folytatja."
  case $PLAYERS in *plex*)
    if [ -z "$(ls -A "$DIR/config/plex")" ]; then
      printf '\n  · Az új Plex szervert a fiókodhoz kell kötni: https://www.plex.tv/claim . A kód 4 percig jó, ezért csak most kérem.\n'
      ask CLAIM "Plex-kód (claim-…; Enter = kihagyom)"
    fi ;;
  esac
  PLEX_CLAIM="$CLAIM" compose up -d --remove-orphans </dev/null || stop_ "Nem sikerült elindítani az appokat, a hibaüzenet fent van."
}

setup() {   # setup rész: a balimedia konténerében futó beállító; a sorait írja ki
  local state text out
  NONE=0
  out=$(compose exec -T balimedia python -m app.setup "$1") || { bad "a beállító nem futott le"; return 1; }
  while IFS=$'\t' read -r state text; do
    case $state in ok) ok "$text" ;; warn) warn "$text" ;; bad) bad "$text" ;; none) NONE=1 ;; esac
  done <<<"$out"
}

set_up_apps() {
  head_ "Beállítás"
  info "az első indulás pár percig is eltarthat"
  local first=''
  for _ in $(seq 60); do   # a qBittorrent az első indításkor a naplójába írja az ideiglenes jelszavát
    first=$(compose logs --no-log-prefix qbittorrent 2>/dev/null </dev/null | sed -n 's/.*temporary password[^:]*: *\([^ ]*\).*/\1/p' | tail -n1 | tr -d '\r')
    [ -z "$first" ] || break
    [ $RESUME = 0 ] || break
    sleep 1
  done
  setup apps <<EOF
user=$ACCOUNT
password=$PASSWORD
tmdb=$TMDB
qbit_first=$first
jellyfin=$(case $PLAYERS in *jellyfin*) echo 1 ;; esac)
EOF
  setup folders </dev/null
  compose restart balimedia >/dev/null 2>&1 </dev/null   # az új beállításokkal
}

address() { local ip; ip=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p'); echo "${ip:-localhost}"; }

ask_trackers() {
  head_ "Trackerek"
  local a
  info "ezt csak te tudod megadni: nyisd meg a http://$(address):9696 oldalt, lépj be a közös fiókkal"
  info "Indexers → Add Indexer: vedd fel a trackereidet"
  while :; do
    ask a "Ha kész, nyomj Entert (k = kihagyom, később a Beállításokban választom ki)"
    case $a in k|K) warn "tracker még nincs: a balimedia addig üres"; return ;; esac
    setup trackers </dev/null || return
    [ "$NONE" = 1 ] || break
    warn "a Prowlarrban még nincs tracker"
  done
  compose restart balimedia >/dev/null 2>&1 </dev/null
}

done_() {
  local ip; ip=$(address)
  for _ in $(seq 60); do curl -fs -o /dev/null "http://127.0.0.1:$BPORT/login" 2>/dev/null && break; sleep 1; done
  head_ "Címek"
  info "balimedia:   http://$ip:$BPORT"
  info "Prowlarr:    http://$ip:9696"
  info "qBittorrent: http://$ip:$QPORT"
  case $PLAYERS in *jellyfin*) info "Jellyfin:    http://$ip:8096" ;; esac
  case $PLAYERS in *plex*)
    info "Plex:        http://$ip:32400/web"
    todo "vegyél fel benne egy Filmek (/data/media/movies) és egy Sorozatok (/data/media/tv) könyvtárat"
    todo "majd a balimedia Beállításaiban: Belépés a Plexszel" ;;
  esac
  info "ellenőrzés bármikor: bash telepito.sh --check"
  echo
  if [ $BAD -gt 0 ]; then printf '%s%d hiba%s: javítás után indítsd újra a telepítőt, onnan folytatja.\n' "$R" $BAD "$N"; exit 1; fi
  printf '%sKész.%s Belépés mindenhová: %s és a megadott jelszó.\n' "$G" "$N" "$ACCOUNT"
}

own_install() {   # van már innen indított telepítés? -> a mappája
  local dir
  [ -n "${C_NAME[balimedia]:-}" ] || return 0
  dir=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "${C_NAME[balimedia]}" 2>/dev/null)
  if ours "$dir"; then echo "$dir"; fi
}

ours() { head -n1 "$1/.env" 2>/dev/null | grep -q 'A telepito.sh írta'; }

resume() {   # egy korábbi, akár félbeszakadt telepítés folytatása
  RESUME=1 MEDIA=$(from_env MEDIA_DIR) BPORT=$(from_env BALIMEDIA_PORT) QPORT=$(from_env QBIT_PORT)
  PLAYERS=$(from_env COMPOSE_PROFILES); PLAYERS=${PLAYERS#prowlarr,qbittorrent}; PLAYERS=${PLAYERS#,}
  head_ "Folytatás"
  info "ezt a telepítést folytatom: $DIR. Ami már be van állítva, ahhoz nem nyúlok."
  account_question
  secret PASSWORD "A telepítéskor megadott közös jelszó"
  [ ${#PASSWORD} -ge 8 ] || stop_ "A jelszó legalább 8 karakter."
  secret TMDB "TMDB-kulcs (nem látszik; Enter = marad, ami van)"
  TMDB=${TMDB//[[:space:]]/}
}

from_env() { sed -n "s/^$1=//p" "$DIR/.env" | tail -n1 | tr -d "'"; }

install() {
  local app others=''
  RUN_UID=${SUDO_UID:-$(id -u)} RUN_GID=${SUDO_GID:-$(id -g)}
  check_system
  [ $BAD = 0 ] || exit 1
  need_docker
  find_apps
  DIR=$(own_install)
  if [ -n "$DIR" ]; then
    resume
  else
    for app in $APPS; do [ -z "${C_NAME[$app]:-}" ] || others+="${LABEL[$app]}, "; done
    [ -z "$others" ] || stop_ "Ezen a gépen már van: ${others%, }. Meglévő appok mellé a telepítő még nem tud telepíteni; a README B része leírja, és a bash telepito.sh --check segít. Semmit nem módosítottam."
    head_ "Kérdések"
    info "az Enter a zárójelben lévő választ fogadja el; a végén megmutatom, mi fog történni, és csak igen után kezdem"
    folder_question DIR "Hová kerüljenek a balimedia és az appok beállításai?" "$HOME/balimedia"
    if ours "$DIR"; then resume
    else
      questions
      ports
      plan
      head_ "Mappák és fájlok"
      make_folders
      write_files
    fi
  fi
  start_apps
  set_up_apps
  ask_trackers
  done_
}

case ${1:-} in
  --check) ;;
  '') install; exit 0 ;;
  -h|--help) usage; exit 0 ;;
  *) usage; exit 2 ;;
esac
check_system
if check_docker; then
  find_apps
  check_apps
  check_folders
  check_balimedia
  summary
fi
finish
