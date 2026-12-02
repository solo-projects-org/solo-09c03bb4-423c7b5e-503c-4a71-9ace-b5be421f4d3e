#!/bin/sh
# End-to-end walkthrough against a running server; mirrors samples/README.txt.
set -eu
BASE="${BASE_URL:-http://localhost:8000}"
SAMPLE_DIR="${SAMPLE_DIR:-$(dirname "$0")/../samples}"

echo "== 1. 现有已生效数据 =="
curl -s "$BASE/api/townships" | python3 -m json.tool

echo
echo "== 2. 先删掉 B 期 0601 的对照（当前没有图幅用它，允许删） =="
curl -s -o /dev/null -w 'mapping delete -> HTTP %{http_code}\n' \
  -F "mapping_text=B,0601," "$BASE/mapping"

echo "== 3. 上传用到 0601 的 HX-03，应被退回（缺对照） =="
curl -s -o /dev/null -w 'sheet HX-03 -> HTTP %{http_code}\n' \
  -F "township=河西乡" -F "name=HX-03" \
  -F "file_a=@$SAMPLE_DIR/sheet_hexi3_a.csv" \
  -F "file_b=@$SAMPLE_DIR/sheet_hexi3_b.csv" \
  "$BASE/sheets"
echo "退回后仍可照常查数："
curl -s -o /dev/null -w 'query HX-01 township -> HTTP %{http_code}\n' \
  "$BASE/api/townships/1/transitions"

echo "== 4. 补回 0601 对照后再交 HX-03，应成功 =="
curl -s -o /dev/null -w 'mapping add -> HTTP %{http_code}\n' \
  -F "mapping_text=B,0601,未利用地" "$BASE/mapping"
curl -s -o /dev/null -w 'sheet HX-03 -> HTTP %{http_code}\n' \
  -F "township=河西乡" -F "name=HX-03" \
  -F "file_a=@$SAMPLE_DIR/sheet_hexi3_a.csv" \
  -F "file_b=@$SAMPLE_DIR/sheet_hexi3_b.csv" \
  "$BASE/sheets"

echo "== 5. 两期尺寸不符，应被退回且不动 HX-01 =="
curl -s -o /dev/null -w 'bad size -> HTTP %{http_code}\n' \
  -F "township=河西乡" -F "name=HX-01" \
  -F "file_a=@$SAMPLE_DIR/bad_size_a.csv" \
  -F "file_b=@$SAMPLE_DIR/bad_size_b.csv" \
  "$BASE/sheets"

echo "== 6. 换 HX-01（6×6），只替换本图幅 =="
curl -s -o /dev/null -w 'replace HX-01 -> HTTP %{http_code}\n' \
  -F "township=河西乡" -F "name=HX-01" \
  -F "file_a=@$SAMPLE_DIR/sheet_hexi_a_v2.csv" \
  -F "file_b=@$SAMPLE_DIR/sheet_hexi_b_v2.csv" \
  "$BASE/sheets"

echo "== 7. 河西乡取数（响应头 X-State-Version 为该快照版本） =="
tid=$(curl -s "$BASE/api/townships" | python3 -c 'import json,sys;print(next(t["id"] for t in json.load(sys.stdin)["townships"] if t["name"]=="河西乡"))')
curl -s -D /tmp/hdr.txt "$BASE/api/townships/$tid/transitions" | python3 -m json.tool
grep -i 'x-state-version' /tmp/hdr.txt
