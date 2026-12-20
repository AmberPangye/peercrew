"""Run a local demo: one AI edits a small page, another AI reviews it."""
from argparse import Namespace
from contextlib import chdir, redirect_stdout
from datetime import UTC, datetime
import io
from pathlib import Path
import shutil

from . import choose, dispatch, install, ledger, manual, spec
from .repo import Repo, git

MANUAL = "演示要能自动干活的会员，你的这家要手动粘贴，这次先不演示"


def check_target(folder):
    kit = install.KIT.resolve()
    example = kit / "examples/分账"
    if not (example / "index.html").is_file() or not (example / "任务.md").is_file():
        raise ValueError("请在套件文件夹里跑")
    raw = folder.expanduser()
    if raw.is_symlink():
        raise ValueError("演示文件夹不能是快捷方式，请换一个新名字")
    folder = raw.resolve()
    if ((folder.exists() and any(p.exists() and p.samefile(folder) for p in (Path.home(), kit, *kit.parents)))
            or any(p.exists() and p.samefile(kit) for p in folder.parents)):
        raise ValueError("演示要单独放一个文件夹，不能是家目录，也不能和套件互相套着")
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise ValueError("演示文件夹已经有东西了，请换一个新名字")
    results = folder.with_name(folder.name + "-结果")
    if results.is_symlink() or (results.exists() and (not results.is_dir() or any(results.iterdir()))):
        raise ValueError(f"放结果的文件夹 {results} 已经有东西了，请换一个新名字")
    if not shutil.which("git"):
        raise ValueError("电脑上没有 git，请先装好")
    return folder, results, example


def setup_repo(folder, example, today):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "-b", "main")
    git(folder, "config", "commit.gpgsign", "false")
    for key, fallback in (("user.name", "demo"), ("user.email", "demo@example.invalid")):
        try:
            git(folder, "config", key)
        except ValueError:
            git(folder, "config", key, fallback)
    git(folder, "commit", "--allow-empty", "-m", "开始")
    git(folder, "switch", "-c", "crew-setup")
    shutil.copy2(example / "index.html", folder / "index.html")
    with redirect_stdout(io.StringIO()):
        install.run(folder, today)
    git(folder, "add", "-A")
    git(folder, "commit", "-m", "准备演示")
    git(folder, "switch", "main")
    git(folder, "merge", "--ff-only", "crew-setup")
    git(folder, "branch", "-d", "crew-setup")
    git(folder, "switch", "-c", "demo")


def left_note(where, *paths):
    if kept := "、".join(str(p) for p in paths if p.exists()):
        print(f"{where}，留下了：{kept}。重跑请换个新名字。", flush=True)


def send(number, heading, role, task, output, repo, results):
    candidates = choose.prepare(repo, role, False, None, ledger.state_dir(), datetime.now(UTC)).selection.candidates
    if candidates and candidates[0].split("/")[0] == manual.POOL:
        print(MANUAL, flush=True)
        code = 8
    else:
        print(heading, flush=True)
        code = dispatch.run(Namespace(role=role, task=task, output=output, workdir=repo.root, with_file=[],
                                      spec=None, no_spec=None, spec_only=False, code=role.endswith("审查"), plan=False, allow_tests=False,
                                      allow_cmd=None, timeout=900.0, risky=False, lead=None, only=None, allow_same_vendor=False))
        if code == 8:
            print(MANUAL, flush=True)
            with chdir(repo.root):
                dispatch.done(Namespace(cancel=True, model=None))
    if code:
        left_note(f"停在第 {number} 步", repo.root, results)
    return code


def last_ok(repo, role):
    rows = [r for _, r in ledger.records(ledger.state_dir(), repo.id, repo.branch) if r["role"] == role and r["result"] == "ok"]
    if not rows:
        raise ValueError("找不到刚才那一步的记录")
    return rows[-1]


def run(folder, today):
    dispatch.check_not_child()
    folder, results, example = check_target(folder)
    install.plan(folder, today)
    try:
        setup_repo(folder, example, today)
        results.mkdir(parents=True, exist_ok=True)
        demo_repo = Repo(folder)
    except BaseException:
        left_note("停在准备阶段", folder, results)
        raise
    root = demo_repo.root
    task = example / "任务.md"
    if code := send(1, "第 1 步：一家 AI 在改，大概要几分钟", "实现", task, results / "实现.md", demo_repo, results):
        return code
    page = root / "index.html"
    if (demo_repo.uncommitted() != ["index.html"] or page.is_symlink() or not page.is_file()
            or not demo_repo.git("diff", "--no-ext-diff", "HEAD", "--", "index.html")):
        left_note("这次没改成", root, results)
        return 1
    writer = last_ok(demo_repo, "implementer")
    demo_repo.git("add", "--", "index.html")
    demo_repo.git("commit", "-m", f"完成演示改动\n\nImplemented-By: {writer['pool']}/{writer['model']}")
    print(f"{writer['model']} 改好了", flush=True)
    review_task = results / "审查任务.md"
    review_task.write_text("检查这次改动有没有做到任务里要求的：\n\n" + task.read_text(encoding="utf-8"), encoding="utf-8")
    review_out = results / "审查.md"
    single = choose.repo_single_vendor(demo_repo, demo_repo.base, *choose.load_roster(demo_repo, demo_repo.base))
    review_heading = "第 2 步：同一家 AI 另开干净窗口在检查" if single else "第 2 步：另一家 AI 在检查"
    if code := send(2, review_heading, "审查", review_task, review_out, demo_repo, results):
        return code
    reviewer = last_ok(demo_repo, "reviewer")["model"]
    verdict = {True: "检查过，没有大问题。", False: "挑出了毛病，真正干活时会改好再查一遍。", None: "这次没给出明确结论。"}[
        spec.verdict(review_out.read_text(encoding="utf-8"))]
    print(f"{reviewer} {verdict}\n"
          f"它说了什么：{review_out}\n"
          f"你可以这样试：打开 {root / 'index.html'}，填 100 元、3 个人，看三个人加起来是不是正好 100。\n"
          f"看完了，这两个文件夹可以删掉：{root}、{results}")
    return 0
