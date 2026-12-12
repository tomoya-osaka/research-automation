#!/bin/bash
# 研究用 Worktree を準備する（research-auto の setup_command から呼ぶ。macOS の APFS 用）。
#
# 1. git に入っていないもの（データ、生成物、埋め込み、実験結果、外部の仮想環境など）を、
#    元のチェックアウトから APFS のクローン（cp -c）で複製する。
#    クローンはディスクをほとんど使わず、Worktree の中で書き換えても元のファイルは変わらない。
#    クローンできない（別のボリュームなど）ときは、大量にコピーせずに失敗する。
# 2. 複製した仮想環境の中で元のチェックアウトを指しているパス
#    （bin/ のスクリプトの 1 行目、.pth など）を Worktree に書き換える。
#    書き換えないと、bin/pip などが元の仮想環境を変えてしまう。
# 3. RA_SETUP_UV_PROJECTS に書いたフォルダの仮想環境（.venv）は複製せず、uv で作り直す。
#
# 複製しないもの: .venv、RA_SETUP_UV_PROJECTS の .venv、キャッシュ、.claude、.DS_Store、.env（API キー）、
# RA_SETUP_EXCLUDE に書いたフォルダ。
# 実験で API を使わせるときは、skip() の .env の行を消してください。
#
# .env で変えられる値（research-auto が .env を読んで、このスクリプトに渡す）:
#   RA_SETUP_UV_PROJECTS  uv で仮想環境を作り直すフォルダ（リポジトリからの相対パス。空白で区切って複数）
#   RA_SETUP_EXCLUDE      複製しないフォルダ（リポジトリの一番上からの相対パス。空白で区切って複数）
set -euo pipefail
: "${RA_SOURCE_REPO:?research-auto から呼んでください}" "${RA_WORKTREE:?research-auto から呼んでください}"
src="${RA_SOURCE_REPO%/}"
dst="${RA_WORKTREE%/}"

skip() {
  local d
  case "$1" in
    .venv/* | .venv/) return 0 ;;
    *__pycache__* | *.ruff_cache* | *.pytest_cache* | *.mypy_cache*) return 0 ;;
    .claude/* | .claude/) return 0 ;;
    *.DS_Store) return 0 ;;
    .env | */.env) return 0 ;; # API キー。使わせるならこの行を消す
  esac
  for d in ${RA_SETUP_UV_PROJECTS:-}; do
    case "$1" in "${d%/}/.venv/"* | "${d%/}/.venv/") return 0 ;; esac
  done
  for d in ${RA_SETUP_EXCLUDE:-}; do
    case "$1" in "${d%/}/"* | "${d%/}/") return 0 ;; esac
  done
  return 1
}

count=0
while IFS= read -r -d '' path; do
  skip "$path" && continue
  rel="${path%/}"
  parent="$(dirname "$rel")"
  mkdir -p "$dst/$parent"
  cp -c -R "$src/$rel" "$dst/$parent/"
  count=$((count + 1))
done < <(git -C "$src" ls-files --others --ignored --exclude-standard --directory -z)
echo "git に入っていないもの ${count} 件をクローンで複製しました"

fixed=0
while IFS= read -r -d '' cfg; do
  venv="$(dirname "$cfg")"
  while IFS= read -r -d '' f; do
    sed -i '' "s#${src}/#${dst}/#g" "$f"
    fixed=$((fixed + 1))
  done < <(grep -rlIF --null "${src}/" "$venv" || true)
done < <(find "$dst" -name pyvenv.cfg -not -path "$dst/.git/*" -print0)
echo "複製した仮想環境の中のパスを ${fixed} ファイルで Worktree に書き換えました"

for d in ${RA_SETUP_UV_PROJECTS:-}; do
  d="${d%/}"
  if [ -f "$dst/$d/pyproject.toml" ] && command -v uv >/dev/null; then
    echo "$d の仮想環境を uv で作ります"
    (cd "$dst/$d" && uv sync --frozen --quiet)
  fi
done
