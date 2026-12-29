. /t/common.sh; v(){ pacman -Q | grep '27\.0\.0' | tr '\n' ' '; }
sed -i 's/^CheckSpace/#CheckSpace/;/^\[options\]/a DisableSandbox' /etc/pacman.conf; pacman -Sy --noconfirm >/dev/null 2>&1; cp /etc/pacman.conf /tmp/conf
P=$(find /n/anew -name 'mesa-aurora-[0-9f]*.pkg.tar.*' -o -name 'vulkan-aurora-[0-9]*.pkg.tar.*' | grep -v '\.sig'); yes | pacman -U $P >/dev/null 2>&1; echo "start: $(v)"
touch /var/lib/pacman/db.lck; run; ok "back to 6e98, with a lock left behind" '[[ $r == 0 && $(v) != *ec37c* && $(grep -c 6e98bc6c < <(pacman -Q)) == 3 ]]'
run; ok "second run is harmless" '[[ $r == 0 && $(grep -c aurora-graphics-back /etc/pacman.conf) == 1 ]]'
mkdir /repo; cp $P /repo/; repo-add -q /repo/t.db.tar.gz /repo/*.pkg.tar.* >/dev/null 2>&1; printf '[t]\nSigLevel = Never\nServer = file:///repo\n' >/tmp/t.repo
awk '/^\[core\]/&&!d{while((getline l<"/tmp/t.repo")>0)print l;d=1}{print}' /etc/pacman.conf >/tmp/c && cp /tmp/c /etc/pacman.conf; pacman -Sy --noconfirm >/dev/null 2>&1
ok "an update leaves the driver out" '! pacman -Qu | grep -v ignored | grep -q ec37c'
run forward >/dev/null; yes | pacman -U $P >/dev/null 2>&1; (exec 9>/var/lib/pacman/db.lck; sleep 12; rm /var/lib/pacman/db.lck) & sleep 1; run; ok "waits for another update" '[[ $r == 0 && $(v) != *ec37c* ]]'
run forward; ok "forward: the update offers it again" 'pacman -Qu | grep -v ignored | grep -q ec37c'
sed -i '/^\[t\]$/,+2d' /etc/pacman.conf; ok "pacman.conf as before" 'cmp /tmp/conf /etc/pacman.conf'; echo "END $F"
