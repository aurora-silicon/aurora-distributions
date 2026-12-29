. /t/common.sh; export DEBIAN_FRONTEND=noninteractive; apt-get -qq update; apt-get install -y -qq --no-install-recommends flatpak curl zstd libarchive-tools >/dev/null 2>&1; echo "flatpak: $(flatpak --version)"
v(){ for b in 25.08 26.08; do cut -c1-8 "$(flatpak info --system --show-location org.freedesktop.Platform.GL.aurora//$b)/files/.aurora-mesa-commit"; done | tr '\n' ' '; }
# the newer driver: the old package with the newer build's contents and number
dpkg-deb -R /o/debian-aurora-flatpak-gl.deb /tmp/x; R=/tmp/x/usr/share/aurora-flatpak-gl/repo; rm -r $R; mkdir /tmp/n; bsdtar xf /n/anewgl/out/packages/aurora-flatpak-gl-1_*.pkg.tar.xz -C /tmp/n; mv /tmp/n/usr/share/aurora-flatpak-gl/repo $R
sed -i '/^Version:/s/6e98bc6c[0-9a-f]*/&+bad/' /tmp/x/DEBIAN/control; rm -f /tmp/x/DEBIAN/md5sums; dpkg-deb -Zgzip -z1 -b /tmp/x /tmp/new.deb | tail -2; rm -r /tmp/x /tmp/n
apt-get install -y -qq --no-install-recommends /tmp/new.deb /o/debian-libgl1-mesa-dri.deb /o/debian-mesa-libgallium.deb /o/debian-libgbm1.deb /o/debian-mesa-vulkan-drivers.deb >/tmp/i 2>&1 || tail -8 /tmp/i; echo "start: $(dpkg-query -W -f '${Version}' aurora-flatpak-gl) apps use: $(v)"; ok "newer driver in Flatpak" '[[ $(v) == "ec37c220 ec37c220 " ]]'
run; ok "package and Flatpak driver both back" '[[ $r == 0 && $(v) == "6e98bc6c 6e98bc6c " && $(dpkg-query -W -f "\${Version}" aurora-flatpak-gl) != *bad* ]]'; ok "no note" '! grep -q Note /tmp/run.log'
run; ok "second run is harmless" '[[ $r == 0 && $(v) == "6e98bc6c 6e98bc6c " ]]'
/usr/lib/aurora-flatpak-gl/aurora-flatpak-gl enable >/tmp/e 2>&1; ok "the package's own setup is content afterwards" '[[ $? == 0 && $(v) == "6e98bc6c 6e98bc6c " ]]'; echo "END $F"
