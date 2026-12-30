. /t/common.sh; D=$1; export DEBIAN_FRONTEND=noninteractive; apt-get -qq update; apt-get install -y -qq --no-install-recommends curl dpkg-dev python3-minimal >/dev/null 2>&1
v(){ dpkg-query -W -f '${Package}=${Version}\n' | grep 27.0.0 | sed 's/.*6e98bc6c[0-9a-f]*//' | sort | uniq -c | tr -s ' \n' ' '; }
mk(){ mkdir -p /repo/$1; for p in libgbm1 libgl1-mesa-dri mesa-libgallium libglx-mesa0 libegl-mesa0 mesa-vulkan-drivers; do dpkg-deb -R /o/$D-$p.deb /tmp/x; sed -i "s/6e98bc6c[0-9a-f]*/&+$1/g" /tmp/x/DEBIAN/control; dpkg-deb -Zgzip -z1 -b /tmp/x /repo/$1/$p.deb >/dev/null; rm -rf /tmp/x; done; }
ix(){ (cd /repo && apt-ftparchive packages . >Packages); apt-get -qq update 2>/dev/null; }
mk bad; apt-get install -y -qq --no-install-recommends apt-utils /repo/bad/*.deb >/dev/null 2>&1; echo "start: $(v)"
echo 'deb [trusted=yes] file:/repo ./' >/etc/apt/sources.list.d/t.list; ix
if [ "$2" = plain ]; then
apt-mark auto libegl-mesa0 libgbm1 >/dev/null || exit 1
apt-mark manual libgl1-mesa-dri >/dev/null || exit 1
marks() {
	apt-mark showauto | LC_ALL=C sort
}
before_auto=$(marks)
ok "mixed automatic and manual packages" 'grep -qx libegl-mesa0 <<<"$before_auto" && ! grep -qx libgl1-mesa-dri <<<"$before_auto"'
run; ok "back" '[[ $r == 0 && $(v) == " 6 -1 " ]]'
after_auto=$(marks)
ok "keep automatic and manual selections" '[[ "$before_auto" == "$after_auto" ]]'
run; ok "second run is harmless" '[[ $r == 0 ]]'
apt-get -y -qq upgrade >/tmp/up 2>&1; ok "an update doesn't bring the bad one back" '[[ $(v) == " 6 -1 " ]]'
run forward >/dev/null; dpkg -i /repo/bad/mesa-vulkan-drivers.deb >/tmp/i 2>&1 || tail -3 /tmp/i; echo "mixed: $(v)"; ok "only one package updated" '[[ $(v) == " 1 +bad-1 5 -1 " ]]'
run; apt-get -y -qq dist-upgrade >/tmp/up 2>&1; a=$(v); run; apt-get -y -qq dist-upgrade >/tmp/up 2>&1; ok "after a half update all stay back, twice" '[[ $a == " 6 -1 " && $(v) == " 6 -1 " ]]'
mk fixed; ix; apt-get -y -qq dist-upgrade >/tmp/up 2>&1; ok "a later repair arrives by itself" '[[ $(v) == " 6 +fixed-1 " ]]'; echo "now: $(v)"
run forward; ok "forward removes the block" '[[ ! -e /etc/apt/preferences.d/00aurora-graphics-back ]]'
else
mk cut; dpkg --unpack /repo/cut/*.deb >/dev/null 2>&1; echo "cut off: $(dpkg-query -W -f '${db:Status-Status}\n' mesa-vulkan-drivers) $(v)"; run; ok "back after an update that was cut off" '[[ $r == 0 && $(v) == " 6 -1 " && $(dpkg-query -W -f "\${db:Status-Status}" mesa-vulkan-drivers) == installed ]]'; run forward >/dev/null
apt-get install -y -qq --allow-downgrades /repo/bad/*.deb >/dev/null 2>&1; mkdir -p /tmp/d/DEBIAN; printf 'Package: needsnew\nVersion: 1\nArchitecture: all\nMaintainer: x <x@x>\nDescription: x\nDepends: mesa-libgallium (= %s)\n' "$(dpkg-query -W -f '${Version}' mesa-libgallium)" >/tmp/d/DEBIAN/control; dpkg-deb -b /tmp/d /tmp/d.deb >/dev/null; dpkg -i /tmp/d.deb >/dev/null 2>&1
run; ok "stops and names a package that needs the new driver" '[[ $r != 0 && $(v) == " 6 +bad-1 " ]] && grep -q needsnew /tmp/run.log && dpkg -s needsnew >/dev/null && [[ ! -e /etc/apt/preferences.d/00aurora-graphics-back ]]'; dpkg -r needsnew >/dev/null
python3 -c 'import fcntl,time; f=open("/var/lib/dpkg/lock-frontend","w"); fcntl.lockf(f,fcntl.LOCK_EX); open("/tmp/locked","w"); time.sleep(20)' & while [ ! -e /tmp/locked ]; do sleep .2; done
run; ok "waits for another update" '[[ $r == 0 && $(v) == " 6 -1 " ]]'
s(){ dpkg-query -W -f '${db:Status-Status} ${Version}\n' | grep 27.0.0 | cut -d' ' -f1 | sort | uniq -c | tr -s ' \n' ' '; }
dpkg --unpack /o/$D-mesa-vulkan-drivers.deb >/dev/null 2>&1; echo "right version, not set up: $(s)"; run; ok "sets up a package that was only unpacked" '[[ $r == 0 && $(v) == " 6 -1 " && $(s) == " 6 installed " ]]'
for p in libgbm1 libgl1-mesa-dri mesa-libgallium libglx-mesa0 libegl-mesa0 mesa-vulkan-drivers; do for how in --unpack --install; do dpkg --force-depends $how /repo/bad/$p.deb >/dev/null 2>&1; a="$(v)$(s)"; run >/dev/null; ok "back when only $p was updated ($how)" '[[ $a == *bad* && $r == 0 && $(v) == " 6 -1 " && $(s) == " 6 installed " ]]'; [[ $r == 0 ]] || { tail -4 /tmp/run.log; dpkg --force-depends -i /o/$D-$p.deb >/dev/null 2>&1; }; done; done
fi
echo "END $F"
