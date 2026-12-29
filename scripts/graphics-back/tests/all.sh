#!/bin/bash
# all.sh STAGE NEWER LOGS [test...]: run the container tests side by side.
here=$(cd "$(dirname "$0")" && pwd); O=$1 N=$2 L=$3; shift 3; [ $# -gt 0 ] || set -- fedora arch debian debian-trouble ubuntu ubuntu-trouble flatpak
r(){ local n=$1 i=$2; shift 2; timeout 900 docker run --rm $P --name gback-$n --platform linux/arm64 -v $N:/n:ro -v $O:/o:ro -v $here:/t:ro $i bash "$@" >$L/t-$n.log 2>&1; }
for t; do case $t in
fedora) P= r fedora registry.fedoraproject.org/fedora:45 /t/fedora.sh & ;; arch) P= r arch menci/archlinuxarm:base-devel /t/arch.sh & ;;
debian) P= r debian debian:testing /t/apt.sh debian plain & ;; debian-trouble) P= r debian-trouble debian:testing /t/apt.sh debian trouble & ;;
ubuntu) P= r ubuntu arm64v8/ubuntu:26.04 /t/apt.sh ubuntu plain & ;; ubuntu-trouble) P= r ubuntu-trouble arm64v8/ubuntu:26.04 /t/apt.sh ubuntu trouble & ;;
flatpak) P=--privileged r flatpak debian:testing /t/flatpak.sh & ;; esac; done; wait
for t; do echo "== $t"; grep -E '^(PASS|FAIL|END|start|now|mixed)|Note' $L/t-$t.log | cut -c1-150; done
