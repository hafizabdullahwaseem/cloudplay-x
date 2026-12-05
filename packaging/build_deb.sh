#!/bin/sh
# Build cloudplayx_<version>-1_all.deb from this repository.
#   Usage: packaging/build_deb.sh [output-dir]       (needs dpkg-deb, python3)
# Builds in a temporary directory; the source tree is never modified and the
# user's database / credentials are never packaged.  Any failed check aborts.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APPVER="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from src.version import VERSION; print(VERSION)' "$ROOT")"
[ -n "$APPVER" ] || { echo "cannot read src/version.py" >&2; exit 1; }
VERSION="${APPVER}-1"        # package version always follows the app version
PKG="cloudplayx"
OUT="${1:-$ROOT/dist}"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$OUT"
D="$STAGE/${PKG}_${VERSION}_all"
fail() { echo "build_deb: $*" >&2; exit 1; }

for need in src/cli/main.py src/gui/app.py src/api/server.py frontend/index.html \
            frontend/assets/img/logo.svg src/core/services/cloudplayx.service \
            packaging/launcher.tpl packaging/cloudplayx.desktop; do
  [ -f "$ROOT/$need" ] || fail "missing required file: $need"
done

mkdir -p "$D/DEBIAN" "$D/opt/cloudplayx" "$D/usr/bin" "$D/usr/share/applications" \
         "$D/usr/share/icons/hicolor/scalable/apps" "$D/usr/share/doc/$PKG"

# ---- application files -------------------------------------------------
for part in src frontend config; do
  [ -d "$ROOT/$part" ] && cp -r "$ROOT/$part" "$D/opt/cloudplayx/$part"
done
find "$D/opt/cloudplayx" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$D/opt/cloudplayx" -name '*.pyc' -delete
cp "$ROOT/README.md" "$ROOT/BUILD_STATUS.md" "$D/usr/share/doc/$PKG/"
[ -d "$ROOT/docs" ] && cp -r "$ROOT/docs" "$D/usr/share/doc/$PKG/docs"

# ---- refuse to ship user data or credentials ----------------------------------
bad="$(find "$D" \( -iname '*.db' -o -iname '*.db-*' -o -iname '*.sqlite*' -o -iname 'rclone.conf' \
        -o -iname '.env' -o -iname '*.pem' -o -iname '*.key' -o -iname 'id_rsa*' \
        -o -iname 'credentials*' -o -iname 'token*.json' -o -iname 'instance.json' \) -print)"
[ -z "$bad" ] || fail "refusing to package private data:
$bad"

# ---- the code must at least compile ---------------------------------------------
PYTHONPYCACHEPREFIX="$STAGE/pyc" python3 -m compileall -q "$D/opt/cloudplayx" \
  || fail "python sources do not compile"

# ---- launchers --------------------------------------------------------------------
for spec in "cloudplay:src.cli.main" "cloudplayx-gui:src.gui.app"; do
  name="${spec%%:*}"; mod="${spec##*:}"
  sed -e "s|@APP_ROOT@|/opt/cloudplayx|" -e "s|@PYTHON@|/usr/bin/python3|" \
      -e "s|@MODULE@|$mod|" "$ROOT/packaging/launcher.tpl" > "$D/usr/bin/$name"
  chmod 755 "$D/usr/bin/$name"
  sh -n "$D/usr/bin/$name" || fail "generated launcher $name is invalid"
done
cp "$ROOT/frontend/assets/img/logo.svg" "$D/usr/share/icons/hicolor/scalable/apps/cloudplayx.svg"
sed -e "s|@GUI@|cloudplayx-gui|" "$ROOT/packaging/cloudplayx.desktop" \
  > "$D/usr/share/applications/cloudplayx.desktop"
if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "$D/usr/share/applications/cloudplayx.desktop" || fail "invalid .desktop file"
fi

# ---- maintainer scripts ------------------------------------------------------------
cat > "$D/DEBIAN/postinst" <<'EOS'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
  if ! /usr/bin/python3 -m compileall -q /opt/cloudplayx; then
    echo "cloudplayx: warning: byte-compilation failed; the app still runs but starts slower" >&2
  fi
  if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || echo "cloudplayx: warning: update-desktop-database failed" >&2
  fi
  if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t /usr/share/icons/hicolor || echo "cloudplayx: warning: icon cache update failed" >&2
  fi
  if [ -n "${2:-}" ]; then
    echo "cloudplayx: upgraded. A running CLOUDPLAY X keeps the old code until it is restarted;"
    echo "cloudplayx: if you use the background service run: systemctl --user restart cloudplayx"
  else
    echo "cloudplayx: start it from the applications menu or with: cloudplayx-gui"
    echo "cloudplayx: optional background service: cloudplay install-service"
  fi
fi
exit 0
EOS
cat > "$D/DEBIAN/prerm" <<'EOS'
#!/bin/sh
set -e
# byte-code made by postinst is not tracked by dpkg; drop it so directories can go
find /opt/cloudplayx -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
if [ "$1" = "remove" ]; then
  for u in /home/*/.config/systemd/user/cloudplayx.service /root/.config/systemd/user/cloudplayx.service; do
    [ -f "$u" ] && echo "cloudplayx: a user service exists ($u); run 'cloudplay uninstall-service' as that user to stop and remove it. User data is never deleted."
  done
fi
exit 0
EOS
cat > "$D/DEBIAN/postrm" <<'EOS'
#!/bin/sh
set -e
case "$1" in
  remove|purge)
    # application files only; ~/.local/share/cloudplayx (user data) is never touched
    find /opt/cloudplayx -depth -type d -empty -delete 2>/dev/null || true
    ;;
esac
exit 0
EOS
chmod 755 "$D/DEBIAN/postinst" "$D/DEBIAN/prerm" "$D/DEBIAN/postrm"
for s in postinst prerm postrm; do sh -n "$D/DEBIAN/$s" || fail "$s is invalid"; done

SIZE="$(du -sk "$D" | cut -f1)"
cat > "$D/DEBIAN/control" <<CTRL
Package: $PKG
Version: $VERSION
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.10)
Recommends: python3-gi, gir1.2-webkit2-4.1, rclone, fuse3
Installed-Size: $SIZE
Maintainer: CloudPlay X <noreply@localhost>
Description: CLOUDPLAY X - intelligent cloud storage and cache platform
 Local cache manager for games, AI models, agents and skills, with a
 desktop window (GTK/WebKit, browser fallback), REST API and CLI.
 Cloud accounts, drive mounting and the cloud file browser are managed
 entirely from the GUI and need rclone and fuse3 (installed as
 recommended packages).
CTRL
( cd "$D" && find opt usr -type f -print0 | sort -z | xargs -0 md5sum > DEBIAN/md5sums )

dpkg-deb --build --root-owner-group "$D" "$OUT/${PKG}_${VERSION}_all.deb" >/dev/null \
  || fail "dpkg-deb failed"
echo "Built $OUT/${PKG}_${VERSION}_all.deb"
