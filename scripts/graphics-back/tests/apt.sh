. /t/common.sh; D=$1; export DEBIAN_FRONTEND=noninteractive; apt-get -qq update; apt-get install -y -qq --no-install-recommends curl dpkg-dev >/dev/null 2>&1
v(){ dpkg-query -W -f '${Package}=${Version}\n' | grep 27.0.0 | sed 's/.*6e98bc6c[0-9a-f]*//' | sort | uniq -c | tr -s ' \n' ' '; }
mk(){ mkdir -p /repo/$1; for p in libgbm1 libgl1-mesa-dri mesa-libgallium libglx-mesa0 libegl-mesa0 mesa-vulkan-drivers; do dpkg-deb -R /o/$D-$p.deb /tmp/x; sed -i "s/6e98bc6c[0-9a-f]*/&+$1/g" /tmp/x/DEBIAN/control; dpkg-deb -Zgzip -z1 -b /tmp/x /repo/$1/$p.deb >/dev/null; rm -rf /tmp/x; done; }
ix(){ (cd /repo && apt-ftparchive packages . >Packages); apt-get -qq update 2>/dev/null; }
mk bad; apt-get install -y -qq --no-install-recommends apt-utils /repo/bad/*.deb >/dev/null 2>&1; echo "start: $(v)"
echo 'deb [trusted=yes] file:/repo ./' >/etc/apt/sources.list.d/t.list; ix
run; ok "back" '[[ $r == 0 && $(v) == " 6 -1 " ]]'
run; ok "second run is harmless" '[[ $r == 0 ]]'
apt-get -y -qq upgrade >/tmp/up 2>&1; ok "an update doesn't bring the bad one back" '[[ $(v) == " 6 -1 " ]]'
mk fixed; ix; apt-get -y -qq dist-upgrade >/tmp/up 2>&1; ok "a later repair arrives by itself" '[[ $(v) == " 6 +fixed-1 " ]]'; echo "now: $(v)"
run forward; ok "forward removes the block" '[[ ! -e /etc/apt/preferences.d/00aurora-graphics-back ]]'; echo "END $F"
