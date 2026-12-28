#!/bin/bash
# Compiles the web demo of an app: apps/<app>/web/*.v3, plus the files in
# apps/<app>/web/DEPS, to apps/<app>/web/<app>.wasm. Unlike the wasm-* targets, the
# result imports nothing but web/System.v3's functions and what the demo declares.

if [ $# = 0 ]; then
    echo "Usage: compile-web.bash <app>..."
    echo ""
    echo "To view a demo, run \"python3 -m http.server\" in the root of this repository"
    echo "and open http://localhost:8000/apps/<app>/web/"
    exit 1
fi

ROOT=$(builtin cd "$(dirname "${BASH_SOURCE[0]}")/.." >/dev/null && builtin pwd)
V3C=${V3C:=$ROOT/config/v3c}
if [ ! -x "$V3C" ]; then
    echo "Error: no compiler at $V3C. Run ./configure."
    exit 1
fi

# Find the garbage collector and other runtime code next to the compiler.
if [ -z "$VIRGIL_RT" ]; then
    LINK=$(readlink "$V3C")
    VIRGIL_RT=$(builtin cd "$(dirname "${LINK:-$V3C}")/../rt" >/dev/null && builtin pwd)
fi
N=$VIRGIL_RT/native
RT_FILES=$(echo $ROOT/web/*.v3 $VIRGIL_RT/wasm-wave/ShadowStackScanner.v3 $N/NativeGlobalsScanner.v3 $N/NativeFileStream.v3 $VIRGIL_RT/gc/*.v3)

status=0
for app in "$@"; do
    app=${app#apps/}
    app=${app%%/}
    printf "##+compiling web %s\n" "$app"
    if (builtin cd "$ROOT/apps/$app/web" &&
	"$V3C" -O3 -heap-size=16m $V3C_OPTS -target=wasm -rt.gc -rt.gctables -rt.files="$RT_FILES" \
	    -program-name="$app" -output=. *.v3 $(cat DEPS 2>/dev/null)); then
	printf "##-ok\n"
    else
	printf "##-fail\n"
	status=1
    fi
done
exit $status
