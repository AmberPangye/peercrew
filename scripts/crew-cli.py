#!/usr/bin/env python3
import os
import sys

if sys.version_info < (3, 11):  # a Mac's own python3 is 3.9; checkup.sh looks in the same places
    import shutil
    import subprocess
    places = [os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin", os.environ.get("PATH", "")]
    for name in ["python3.%d" % minor for minor in range(20, 10, -1)]:
        for found in [shutil.which(name, path=place) for place in places]:
            try:
                if found and not subprocess.call([found, "-c", "import sys; sys.exit(sys.version_info < (3, 11))"],
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL):
                    os.execv(found, [found] + sys.argv)
            except OSError:
                pass  # cannot run on this computer
    print("Python 太旧，请跑一下 bash scripts/checkup.sh", file=sys.stderr)
    sys.exit(2)

import argparse
from datetime import UTC, datetime
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

from crew import demo, docreview, handoff, install, ledger, make_roster, merge, report, research, reviews, skips, status, upgrade, wrapup
from crew.dispatch import done, run
from crew.process_io import BoundaryError
from crew.choose import prepare, roster_row
from crew.repo import Repo
from crew.tables import role_key


class CrewParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "命令写法有误，请查看 " + self.prog + " --help\n")


def main(argv, now, *, host=None):
    parser = CrewParser()
    commands = parser.add_subparsers(dest="command", required=True)
    hand = commands.add_parser("handoff", help="只读交接核验").add_subparsers(dest="mode", required=True)
    pack = hand.add_parser("pack", allow_abbrev=False)
    pack.add_argument("--no-tail", action="store_true")
    pack.add_argument("--receiver")
    pack.add_argument("--save", action="store_true")
    verify = hand.add_parser("verify", allow_abbrev=False)
    verify.add_argument("path", metavar="快照ID或完整路径或-")
    for sub in (pack, verify):
        sub.add_argument("--json", action="store_true")
    commands.add_parser("status", help="只读查看审查、进度与待办")
    commands.add_parser("restore-review", help="由本人在终端确认恢复上次通过")
    commands.add_parser("continue-review", help="由本人确认危险审查停点后再派一轮")
    update = commands.add_parser("upgrade", help="预览套件升级差异")
    update.add_argument("project", type=Path)
    update.add_argument("--apply", action="store_true", help="在升级分支写入已核对的变更")
    who = commands.add_parser("who", help="查看谁能接这个岗位")
    do = commands.add_parser("do", help="派活并保存结果")
    commands.add_parser("roster", help="按表 1 的订阅排班，写进表 2")
    commands.add_parser("install", help="把套件装进项目").add_argument("project", type=Path, metavar="项目文件夹")
    commands.add_parser("wrapup", help="汇报前检查存档和推送")
    usage = commands.add_parser("usage", help="看各家最近派活和用量")
    usage.add_argument("--days", type=int, default=7, metavar="天数", help="看最近几天（默认 7）")
    commands.add_parser("demo", help="跑一次演示：一家 AI 写，另一家 AI 审").add_argument("folder", type=Path, metavar="演示文件夹")
    check = commands.add_parser("check", help="检查有没有跳过测试或放松检查")
    check.add_argument("--base", metavar="提交", help="指定基准提交，只看已提交改动")
    commands.add_parser("merge", help="另一家审过、检查全过，就合并当前分支")
    finish = commands.add_parser("done", help="交手动做完的活，或者取消")
    how = finish.add_mutually_exclusive_group(required=True)
    how.add_argument("--model", metavar="型号", help="用户真正用的型号")
    how.add_argument("--cancel", action="store_true", help="不做了，写了一半的存起来再还原")
    for command in (who, do):
        command.add_argument("role", metavar="岗位")
        command.add_argument("--risky", action="store_true", help="按危险代码排班")
        command.add_argument("--lead", metavar="型号", help="主导的型号：写了说明或未提交改动的话")
        command.add_argument("--only", metavar="名字", help="查资料时点名让哪一家查")
        command.add_argument("--allow-same-vendor", action="store_true",
                             help="另一家暂时不可用且用户确认后，允许本次由同一家另开窗口审查")
    do.add_argument("task", type=Path, metavar="任务文件")
    do.add_argument("output", type=Path, metavar="输出文件")
    do.add_argument("--workdir", type=Path, default=Path("."), metavar="目录")
    do.add_argument("--with-file", type=Path, action="append", default=[], metavar="文件")
    plan = do.add_mutually_exclusive_group()
    plan.add_argument("--spec", type=Path, metavar="说明", help="改危险代码的说明，没审过会先送审")
    plan.add_argument("--no-spec", metavar="原因", help="改危险代码但不用审说明的原因")
    do.add_argument("--spec-only", action="store_true", help="只审说明，先不派人写")
    do.add_argument("--code", action="store_true", help="审的是已提交的代码")
    do.add_argument("--plan", action="store_true", help="审的是方案，不是代码")
    do.add_argument("--allow-tests", action="store_true", help="允许改动已有的普通测试")
    do.add_argument("--allow-cmd", action="append", metavar="前缀")
    do.add_argument("--doc", action="store_true", help="审一份材料，不需要 Git，也不算代码审查")
    do.add_argument("--decide", action="store_true", help="查完要拿来做决定：两家各查各的，只有一家则两轮独立查")
    do.add_argument("--timeout", type=float, default=900, metavar="秒")
    args = parser.parse_args(argv)
    try:
        if args.command == "handoff":
            return handoff.run(args, now, host)
        if args.command == "status":
            return status.run(Path.cwd())
        if args.command in {"restore-review", "continue-review"}:
            return reviews.decide(Path.cwd(), resume=args.command == "continue-review")
        if args.command == "upgrade":
            return upgrade.upgrade(args.project, args.apply)
        if args.command == "install":
            return install.run(args.project, now.astimezone().date())
        if args.command == "demo":
            return demo.run(args.folder, now.astimezone().date())
        if args.command == "roster":
            return make_roster.run(Path.cwd(), now.astimezone().date())
        if args.command == "wrapup":
            return wrapup.run(Path.cwd(), ledger.state_dir())
        if args.command == "usage":
            return report.run(ledger.state_dir(), args.days, now)
        if args.command == "done":
            return done(args)
        if args.command == "merge":
            return merge.run(Path.cwd())
        if args.command == "check":
            return skips.run(Path.cwd(), args.base)
        looking_up = role_key(args.role) == "researcher"
        if args.only and not looking_up:
            raise ValueError("只有查资料能用 --only 点名")
        if args.allow_same_vendor and looking_up:
            raise ValueError("查资料不需要用 --allow-same-vendor")
        if args.command == "do":
            if getattr(args, "decide", False) and not looking_up:
                raise ValueError("只有查资料能用 --decide")
            if getattr(args, "doc", False) and not looking_up:
                return docreview.run(args, now)
            return research.run(args, now) if looking_up else run(args)
        if looking_up:
            result = research.select(research.source(Path("."))[1], args.only, ledger.state_dir(), now)
            role = "researcher"
        else:
            repo = Repo(".")
            if repo.local:
                print("仓库没有远端，用本地 main 作基准。")
            prepared = prepare(repo, args.role, args.risky, args.lead, ledger.state_dir(), now,
                               allow_same_vendor=args.allow_same_vendor)
            result, role = prepared.selection, roster_row(args.role, prepared.risky)
        for reason in result.reasons:
            print(reason)
        if result.candidates:
            model = result.candidates[0].split("/", 1)[1].partition("@")[0]
            if warning := report.streak_warning(ledger.state_dir(), model, role):
                print(warning, file=sys.stderr)
            print("按顺序可派给 " + "、".join(result.candidates))
            return 0
        if result.earliest:
            print(f"合格的人都在冷却，最早 {result.earliest.astimezone():%Y-%m-%d %H:%M:%S %Z} 恢复")
            return 6
        print("排不出合格的人，请换个订阅或让人来定")
        return 5
    except BoundaryError as e:
        print(e, file=sys.stderr)
        return 3
    except ValueError as e:
        message = str(e)
    except OSError as e:
        message = f"读写失败，请检查 {e.filename or '仓库和状态目录'} 是否存在并有权限"
    print(message.encode("utf-8", "backslashreplace").decode("utf-8"), file=sys.stderr)
    return 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    argv = [os.fsencode(arg).decode("utf-8", "surrogateescape") for arg in sys.argv[1:]]
    sys.exit(main(argv, datetime.now(UTC)))
