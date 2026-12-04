#!/usr/bin/env bash
# Приёмка Download Accelerator: гейты 1-6 плана. Файлы — в /tmp, сеть — только чтение.
# Переменная DACC_URL меняет тестовый файл. Проверено 04.12.2026 из домашней сети:
# cdn.kernel.org стабилен (до 7 МБ/с); speed.hetzner.de недоступен,
# proof.ovh.net рвёт соединения, huggingface медленнее 1 МБ/с.
set -u
cd "$(dirname "$0")/.."
PY=.venv/bin/python
URL="${DACC_URL:-https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-6.12.tar.xz}"
OUT=/tmp/dacc-test.bin
SINGLE=/tmp/dacc-single.bin
NORANGE=/tmp/dacc-norange.bin

sha() { shasum -a 256 "$1" | awk '{print $1}'; }

echo "== гейт 4/5: тесты и линтер"
.venv/bin/pytest -q 2>&1 | tail -1
.venv/bin/ruff check . && echo "ruff: чисто"

echo "== гейт 1: 100 МБ, -n 8, SHA256 против однопоточного скачивания"
rm -f "$OUT" "$SINGLE" "$OUT.meta.json"
$PY main.py "$URL" -n 8 -o "$OUT" > /tmp/dacc-multi.log 2>&1
echo "rc многопоточного: $?"
$PY main.py "$URL" -n 1 --max-workers 1 --no-probe -o "$SINGLE" > /tmp/dacc-single.log 2>&1
echo "rc однопоточного: $?"
s_multi=$(sha "$OUT"); s_single=$(sha "$SINGLE")
echo "sha многопоточного: $s_multi"
echo "sha однопоточного:  $s_single"
[ "$s_multi" = "$s_single" ] && echo "гейт 1: OK" || echo "гейт 1: FAIL (SHA разные)"

echo "== гейт 2: SIGINT на ~50%, перезапуск, докачка"
rm -f "$OUT" "$OUT.meta.json"
$PY main.py "$URL" -n 4 -o "$OUT" > /tmp/dacc-resume1.log 2>&1 &
pid=$!
total=$($PY -c "import httpx; c = httpx.Client(follow_redirects=True, timeout=30); r = c.get('$URL', headers={'Range': 'bytes=0-0'}); print(int(r.headers['content-range'].rsplit('/', 1)[1]))")
while :; do
  have=$(stat -f%z "$OUT" 2>/dev/null || echo 0)
  [ "$have" -ge $((total / 2)) ] && break
  kill -0 "$pid" 2>/dev/null || break
  sleep 1
done
kill -INT "$pid" 2>/dev/null; wait "$pid"
echo "после SIGINT: скачано $have из $total; meta: $(test -f "$OUT.meta.json" && echo есть || echo нет)"
$PY main.py "$URL" -n 4 -o "$OUT" > /tmp/dacc-resume2.log 2>&1
rc_resume=$?
s_resumed=$(sha "$OUT")
meta_left=$(test -f "$OUT.meta.json" && echo есть || echo "нет")
echo "rc докачки: $rc_resume; sha: $s_resumed; meta после: $meta_left"
if [ "$rc_resume" = 0 ] && [ "$s_resumed" = "$s_single" ] && [ "$meta_left" = "нет" ]; then
  echo "гейт 2: OK"
else
  echo "гейт 2: FAIL"
fi

echo "== гейт 3: сервер без Accept-Ranges — предупреждение, 1 поток, файл цел"
$PY - <<'PY'
from pathlib import Path
from main import main
from tests.mock_server import MockServer

DATA = bytes(range(256)) * 40
out = Path("/tmp/dacc-norange.bin")
with MockServer(DATA, ignore_range=True) as srv:
    rc = main([srv.url, "-o", str(out), "--no-probe"])
ok = rc == 0 and out.read_bytes() == DATA
print("гейт 3:", "OK" if ok else f"FAIL (rc={rc})")
PY

echo "== гейт 6: рост соединений и выбранный протокол (лог многопоточного прогона)"
grep -o 'поток [0-9]*' /tmp/dacc-multi.log | sort -u | tail -3
grep -m1 'протокол' /tmp/dacc-multi.log || echo "протокол в логе не найден"
echo "итоги прогонов: /tmp/dacc-multi.log /tmp/dacc-single.log /tmp/dacc-resume1.log /tmp/dacc-resume2.log"
