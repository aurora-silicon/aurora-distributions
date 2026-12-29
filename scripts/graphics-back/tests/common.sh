export AURORA_BACK_URL=file:///o; F=0
ok(){ if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; F=1; fi; }
run(){ bash /o/back.sh "$@" >/tmp/run.log 2>&1; r=$?; sed 's/^/   | /' /tmp/run.log | tail -${N:-12}; return $r; }
