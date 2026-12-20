#!/usr/bin/env bash
# 电脑体检：看要用的东西齐不齐。只看，不装也不改。
# 这时候 Python 可能还没有，所以用 bash 写，要能在 Mac 自带的 3.2 上跑。
set -u

usage="用法：bash scripts/checkup.sh [工具…]，工具是 claude、codex、antigravity、grok、qwen 里你有的那几个"
for tool; do
  case $tool in
    claude | codex | antigravity | grok | qwen) ;;
    -h | --help) echo "$usage"; exit 0 ;;
    *) echo "不认识「${tool}」。${usage}" >&2; exit 2 ;;
  esac
done

system=$(uname)
case $system in
  Darwin | Linux) ;;
  *) echo "暂时只支持 Mac 和 Linux" >&2; exit 2 ;;
esac

# 派活时这些会被清掉，留着会误报已登录。
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN OPENAI_API_KEY CODEX_API_KEY \
  GEMINI_API_KEY XAI_API_KEY

# 工具的输出可能带账号，只用来判断，不打印。
out=$(mktemp) || exit 2
trap 'rm -f "$out"' EXIT
wait_seconds=${CHECKUP_WAIT:-20}
places=("${HOME:-}/.local/bin" /opt/homebrew/bin /usr/local/bin)
missing=0

row() {
  echo "| $1 | $2 |"
  case $2 in ✗*) missing=$((missing + 1)) ;; esac
}

# 跑一条命令，输出放进 $out，等太久就结束它，返回 124。Mac 没有 timeout 命令。
try() {
  local ticks=0 pid
  set -m # 让它自成一组，结束时连它启动的程序一起结束
  "$@" </dev/null >"$out" 2>&1 &
  pid=$!
  set +m
  while kill -0 "$pid" 2>/dev/null; do
    if [ $ticks -ge $((wait_seconds * 5)) ]; then
      kill -9 -- "-$pid" 2>/dev/null
      wait "$pid" 2>/dev/null
      return 124
    fi
    sleep 0.2
    ticks=$((ticks + 1))
  done
  wait "$pid" 2>/dev/null
}

# 把程序的位置放进 $bin，没有就是空的。
find_program() {
  bin=$(type -P "$1")
  # Mac 没装开发工具时，/usr/bin 里的 git、python3 是空壳，一碰就弹窗。
  if [ "$system" = Darwin ] && [ "${bin#/usr/bin/}" != "$bin" ] && ! xcode-select -p >/dev/null 2>&1; then
    bin=
  fi
  [ -n "$bin" ]
}

# 没找到程序，说清是没装，还是装了但这个窗口看不到。
not_found() {
  local place
  for place in "${places[@]}"; do
    [ -x "$place/$1" ] && echo "✗ 装了，但这个窗口还找不到，关掉窗口重开" && return
  done
  echo "✗ 没装"
}

# 把 $out 里的版本号放进 $version，看够不够 $1.$2。
new_enough() {
  version=
  [[ $(cat "$out") =~ ([0-9]+)\.([0-9]+) ]] || return 1
  version=${BASH_REMATCH[0]}
  [ "${BASH_REMATCH[1]}" -gt "$1" ] || { [ "${BASH_REMATCH[1]}" -eq "$1" ] && [ "${BASH_REMATCH[2]}" -ge "$2" ]; }
}

python_ok() {
  version=
  try "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' && new_enough 3 11
}

# crew-cli.py 也按这个顺序找，改的时候一起改。
newer_python() {
  local place minor
  for minor in 20 19 18 17 16 15 14 13 12 11; do
    for place in "${places[@]}" ""; do
      if [ -n "$place" ]; then bin=$place/python3.$minor; else bin=$(type -P python3.$minor); fi
      [ -x "$bin" ] && python_ok "$bin" && return
    done
  done
  return 1
}

# 跑一条查登录的命令，说结果。
login() {
  try "$@"
  case $? in
    0) if grep -qi "not logged in" "$out"; then echo "✗ 没登录"; else echo "✓ 有了"; fi ;; # grok 没登录也返回 0
    124) echo "✗ 等太久没反应，可能是网络不通" ;;
    *) if grep -qi "error connecting" "$out"; then echo "✗ 连不上，看看网络"; else echo "✗ 没登录"; fi ;;
  esac
}

echo "| 要用的 | 有没有 |"
echo "|---|---|"

git_status="✓ 有了"
signed="✗ 先装好 git"
if find_program git; then
  if ! try "$bin" --version; then
    git_status="✗ 装了，但跑不起来"
  else
    new_enough 2 31 || git_status="✗ 太旧，你的是 ${version}"
    signed="✓ 有了"
    for key in user.name user.email; do
      try "$bin" config --global "$key" && [ -s "$out" ] || signed="✗ 还没设"
    done
  fi
else
  git_status=$(not_found git)
fi
row "git（存产品的每个版本）" "$git_status"
row "git 的署名（存档时写谁的名字）" "$signed"

python_status="✓ 有了"
if ! find_program python3; then
  python_status=$(not_found python3)
elif ! python_ok "$bin"; then
  old=${version:-未知版本}
  newer_python || python_status="✗ 太旧，你的是 $old"
fi
row "Python（让这套东西跑起来）" "$python_status"

if find_program gh; then
  row "gh（连上 GitHub）" "✓ 有了"
  row "GitHub 登录" "$(login "$bin" api user --silent)"
else
  row "gh（连上 GitHub）" "$(not_found gh)"
  row "GitHub 登录" "✗ 先装好 gh"
fi

for tool; do
  program=$tool
  case $tool in
    claude) name="Claude Code"; ask="auth status" ;;
    codex) name="Codex"; ask="login status" ;;
    antigravity) name="Antigravity CLI"; ask="models"; program=agy ;;
    grok) name="Grok CLI"; ask="whoami" ;;
    qwen) name="Qwen Code"; ask= ;;
  esac
  if ! find_program "$program"; then
    row "$name" "$(not_found "$program")"
  elif [ -z "$ask" ]; then
    row "$name" "？装了，有没有登录要你自己打开看一眼"
  else
    row "$name" "$(login "$bin" $ask)"
  fi
done

echo
if [ $missing -gt 0 ]; then
  echo "还差 $missing 样"
  exit 1
fi
echo "都齐了"
