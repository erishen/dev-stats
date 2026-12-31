"""命令行入口：采集仓库统计数据并以表格输出，支持 CSV 导出。"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

from .api import GitHubClient, RateLimitedError, RepoStats

try:
    from .juejin import JuejinClient, JuejinPost
except ImportError:
    JuejinClient = None
    JuejinPost = None
from .link import build_article_repos, load_repo_articles, repo_label

try:
    from .segmentfault import SegmentFaultClient
except ImportError:
    SegmentFaultClient = None

SORT_KEYS = ("stars", "forks", "clones", "views", "updated", "name", "size", "health", "commits")


def _run_parallel(fn, items: list, workers: int = 8, label: str = "采集", retries: int = 1) -> list[str]:
    """并行执行逐仓库采集函数（每个 item 一次 fn 调用），返回失败摘要列表。

    GitHub REST 认证限额 5000 次/小时、建议并发 <10；8 并发把
    600+ 个串行请求的分钟级采集压缩到秒级。

    单个仓库的异常不会中断整轮采集：8 并发 + 代理出网时 TLS 偶发被重置，
    一个仓库的网络抖动不该让已经跑了几十秒的全量报表直接崩掉。失败的仓库
    以告警形式列出，对应列显示为 "-"（区别于真实的 0 / 失败状态）。

    失败会补跑 `retries` 次（默认 1）：代理重置这类抖动重试基本就过，而配额型
    失败（RateLimitedError）一小时才重置，重试纯属白烧请求，直接记失败。
    """
    if not items:
        return []
    failures: list[str] = []

    def _safe(item):
        last: Exception | None = None
        for attempt in range(retries + 1):
            try:
                fn(item)
                return
            except RateLimitedError as exc:  # 配额耗尽：重试没有意义，立即记账
                last = exc
                break
            except Exception as exc:  # 故意兜住全部异常：单仓失败降级为 "-"，不熔断整轮采集
                last = exc
                if attempt < retries:
                    continue
        name = getattr(item, "full_name", None) or str(item)
        failures.append(f"{name}: {type(last).__name__}: {str(last)[:80]}")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_safe, items))

    if failures:
        console = Console(stderr=True)
        console.print(f'[yellow]⚠ {label}：{len(failures)}/{len(items)} 个仓库采集失败（已降级为 "-"）[/yellow]')
        for line in failures[:5]:
            console.print(f"[dim]  - {line}[/dim]")
    return failures


UNAVAILABLE = "-"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dev-stats",
        description="查询 GitHub 个人项目的 star / fork / clone 情况（clone 数据仅本人仓库可见）",
    )
    parser.add_argument("--user", "-u", default=None, help="GitHub 用户名，缺省为自己（需 gh 登录或 GITHUB_TOKEN）")
    parser.add_argument("--sort", choices=SORT_KEYS, default="stars", help="排序字段（默认 stars 降序）")
    parser.add_argument("--limit", type=int, default=0, help="仅显示前 N 个仓库，0 表示全部")
    parser.add_argument("--no-forks", action="store_true", help="排除 fork 出来的仓库")
    parser.add_argument("--include-private", action="store_true", help="包含私有仓库（仅查询自己且已认证时生效）")
    parser.add_argument("--no-traffic", action="store_true", help="跳过 clone/浏览流量采集（只查公开数据，速度更快）")
    parser.add_argument(
        "--traffic-since-days",
        type=int,
        default=730,
        help="仅对最近 N 天内有更新的仓库拉取 traffic 数据（默认 730 天=2 年，老仓库记 0）",
    )
    parser.add_argument(
        "--traffic-full", action="store_true", help="流量采集扩展到热门路径与来源（需本人仓库 + 管理员权限）"
    )
    parser.add_argument(
        "--detail", action="store_true", help="拉取仓库详情：体积 / License / topics / 归档状态（每仓库 1 请求）"
    )
    parser.add_argument(
        "--community", action="store_true", help="拉取社区健康分 0-100（README/许可/行为准则等，每仓库 1 请求）"
    )
    parser.add_argument(
        "--activity", action="store_true", help="拉取活跃度：近 4 周提交数 + 最新 release（每仓库 1-2 请求）"
    )
    parser.add_argument(
        "--actions", action="store_true", help="拉取最新一次 GitHub Actions 运行状态（成功/失败/运行中，每仓库 1 请求）"
    )
    parser.add_argument(
        "--ci-only",
        action="store_true",
        help="只做 CI 巡检：跳过流量采集与仓库大表，仅输出 CI 巡检小结（输出短、速度快，适合 Agent/管道调用）",
    )
    parser.add_argument(
        "--no-user-info", action="store_true", help="不显示账号信息行（followers/关注/仓库数/注册年份）"
    )
    parser.add_argument(
        "--csv", metavar="PATH", default=None, help="导出 CSV 到指定路径（默认不含 traffic 非公开数据）"
    )
    parser.add_argument(
        "--no-html",
        action="store_true",
        help="导出 CSV 时不顺带生成 HTML 表格预览（默认会生成 <name>-preview.html）",
    )
    parser.add_argument(
        "--include-traffic", action="store_true", help="CSV 导出包含 clone/views 流量数据（非公开，仅本地分享时使用）"
    )
    parser.add_argument(
        "--exclude",
        metavar="NAME[,NAME...]",
        default=None,
        help="排除指定仓库（逗号分隔，如 --exclude wildsKick,king-power；用于老仓的历史 CI 噪音）",
    )
    parser.add_argument(
        "--exclude-file",
        metavar="PATH",
        default=None,
        help="从文件读排除名单（每行一个仓名，owner/repo 亦可，# 之后为注释）；与 --exclude 叠加",
    )
    parser.add_argument("--token", default=None, help="手动指定 GitHub token（默认自动读取 gh CLI / 环境变量）")
    return parser


def load_exclude_file(path: str) -> set[str]:
    """读排除名单文件：每行取首个词作仓名（支持 owner/repo），# 之后为注释；返回小写集合。

    典型用途：individular-invest/tools/parked-repos.txt —— 已经搬进
    individular-backup、不再维护的仓，巡检不该把它们算进结果。
    """
    names: set[str] = set()
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if line:
                names.add(line.split()[0].split("/")[-1].lower())
    return names


def sort_repos(repos: list[RepoStats], key: str) -> list[RepoStats]:
    if key == "name":
        return sorted(repos, key=lambda r: r.name.lower())
    if key == "updated":
        return sorted(repos, key=lambda r: r.updated_at, reverse=True)
    attr = {
        "stars": lambda r: r.sort_key_stars,
        "forks": lambda r: r.forks,
        "clones": lambda r: r.sort_key_clones,
        "views": lambda r: r.sort_key_views,
        "size": lambda r: r.sort_key_size,
        "health": lambda r: r.sort_key_health,
        "commits": lambda r: r.sort_key_commits,
    }[key]
    return sorted(repos, key=attr, reverse=True)


def render_table(
    repos: list[RepoStats],
    user: str,
    show_traffic: bool,
    show_detail: bool = False,
    show_community: bool = False,
    show_activity: bool = False,
    show_traffic_full: bool = False,
    show_actions: bool = False,
) -> Table:
    table = Table(title=f"{user} 的 GitHub 仓库统计（clone/views 为近 14 天数据）", title_style="bold cyan")
    table.add_column("仓库", overflow="fold")
    table.add_column("Star", justify="right")
    table.add_column("Fork", justify="right")
    table.add_column("Issue", justify="right")
    if show_detail:
        table.add_column("Size", justify="right")
        table.add_column("License")
        table.add_column("Topics", justify="right")
    if show_traffic:
        table.add_column("Clones", justify="right")
        table.add_column("Cloners", justify="right")
        table.add_column("Views", justify="right")
    if show_traffic_full:
        table.add_column("热门路径")
        table.add_column("来源")
    if show_community:
        table.add_column("健康分", justify="right")
    if show_activity:
        table.add_column("4w提交", justify="right")
        table.add_column("Release")
    if show_actions:
        table.add_column("CI")
        table.add_column("CI 失败详情", overflow="fold", max_width=48)
    table.add_column("最近推送")
    table.add_column("语言")

    for r in repos:
        name = r.name if not r.private else f"{r.name} (private)"
        if r.fork:
            name += " (fork)"
        row = [name, _fmt(r.stars), _fmt(r.forks), _fmt(r.open_issues)]
        if show_detail:
            row += [_fmt_size(r.size_kb), r.license or UNAVAILABLE, _fmt(len(r.topics))]
        if show_traffic:
            row += [_fmt(r.clones_total), _fmt(r.clones_uniques), _fmt(r.views_total)]
        if show_traffic_full:
            row += [r.top_paths or UNAVAILABLE, r.top_referrers or UNAVAILABLE]
        if show_community:
            row += [UNAVAILABLE if r.community_health is None else f"{r.community_health}"]
        if show_activity:
            row += [_fmt(r.commits_4w), r.latest_release or UNAVAILABLE]
        if show_actions:
            row += [_fmt_actions(r)]
            detail = r.actions_errors or r.actions_failed_jobs or UNAVAILABLE
            row += [detail if r.actions_conclusion in ("failure", "timed_out", "startup_failure") else UNAVAILABLE]
        row += [r.updated_at or UNAVAILABLE, r.language or UNAVAILABLE]
        table.add_row(*row)

    total_stars = sum(r.stars for r in repos)
    total_clones = sum(r.clones_total for r in repos if r.clones_total is not None)
    summary = [f"共 {len(repos)} 个仓库", f"Star 合计 {total_stars}"]
    if show_traffic and any(r.clones_total is not None for r in repos):
        summary.append(f"14 天 Clone 合计 {total_clones}")
    table.caption = "  |  ".join(summary)
    return table


def print_ci_summary(
    console: Console,
    repos: list,
    skipped_forks: int = 0,
    skipped_listed: int = 0,
    fetch_failures: int = 0,
) -> None:
    """CI 巡检小结：纯文本列出失败仓库、workflow、失败步骤与报错注解。

    仓库表里「CI / CI 失败详情」两列在窄终端或管道输出里会被挤成 `-`，
    而 Agent / 脚本正是靠管道读结果——所以这里额外给一段不依赖表格宽度的文字。

    `skipped_forks` / `skipped_listed` / `fetch_failures` 是为了让小结自证口径：
    前两个是被 --no-forks 与 --exclude(-file) 有意剔掉的仓数，后者是本轮压根没拿到
    CI 状态的仓数 —— "通过 54 / 共检查 55" 与 "共检查 52 且有 3 个未取到" 完全是两回事。
    """
    all_failed = [r for r in repos if r.actions_conclusion in ("failure", "timed_out", "startup_failure")]
    # workflow 已禁用的仓库：最后一条 failure 只是禁用前的历史记录，单独陈列不算失败
    disabled = [r for r in all_failed if r.actions_workflow_state in ("disabled_manually", "disabled_inactivity")]
    failed = [r for r in all_failed if r.actions_workflow_state not in ("disabled_manually", "disabled_inactivity")]
    running = [r for r in repos if r.actions_status in ("in_progress", "queued", "waiting", "pending")]
    ok = [r for r in repos if r.actions_conclusion == "success"]
    checked = [r for r in repos if r.actions_conclusion is not None or r.actions_status is not None]
    absent = [r for r in repos if r.actions_absent and r not in checked]

    head = (
        f"[bold]CI 巡检小结：[/bold]共检查 {len(checked)} 个仓库 · "
        f"[green]通过 {len(ok)}[/green] · [red]失败 {len(failed)}[/red] · "
        f"[cyan]运行中 {len(running)}[/cyan]"
    )
    if disabled:
        head += f" · [dim]已禁用 {len(disabled)}[/dim]"
    skipped = skipped_forks + skipped_listed
    if absent:
        head += f" · [dim]无CI {len(absent)}[/dim]"
    if skipped:
        parts = []
        if skipped_forks:
            parts.append(f"fork {skipped_forks}")
        if skipped_listed:
            parts.append(f"名单 {skipped_listed}")
        head += f" · [dim]跳过 {skipped}（{' / '.join(parts)}）[/dim]"
    if fetch_failures:
        head += f" · [yellow]未取到 {fetch_failures}[/yellow]"
    console.print(head)
    if fetch_failures:
        console.print(
            f"[yellow]⚠ {fetch_failures} 个仓库没取到 CI 状态"
            "（配额/网络，明细见上方采集告警），本轮小结不完整。[/yellow]"
        )
    for r in disabled:
        console.print(
            f"- [dim]{r.name}（workflow 已禁用，{r.actions_conclusion} 为 "
            f"{r.actions_at or UNAVAILABLE} 禁用前最后记录）[/dim]"
        )
    if not failed:
        console.print("[green]没有失败的仓库。[/green]")
        return
    for r in failed:
        head = f"- [red]{r.name}[/red]（{r.actions_conclusion}，{r.actions_workflow or UNAVAILABLE}"
        if r.actions_at:
            head += f"，{r.actions_at}"
        head += "）"
        console.print(head)
        if r.actions_failed_jobs:
            console.print(f"    失败步骤：{r.actions_failed_jobs}")
        if r.actions_errors:
            console.print(f"    报错：{r.actions_errors}")


def _fmt_size(size_kb: int | None) -> str:
    if size_kb is None:
        return UNAVAILABLE
    if size_kb >= 1024:
        return f"{size_kb / 1024:.1f}M"
    return f"{size_kb}K"


def _fmt_actions(r: RepoStats) -> str:
    """渲染 CI 列：未采集/无 workflow 为 -；运行中青色；成功绿、失败红、取消黄。"""
    if r.actions_status is None and r.actions_conclusion is None:
        return UNAVAILABLE
    if r.actions_status in ("in_progress", "queued", "waiting", "pending"):
        return f"[cyan]● {r.actions_status}[/cyan]"
    if r.actions_workflow_state in ("disabled_manually", "disabled_inactivity"):
        return "[dim]○ disabled[/dim]"
    conclusion = r.actions_conclusion or "unknown"
    style = {"success": "green", "failure": "red", "timed_out": "red", "startup_failure": "red"}.get(
        conclusion, "yellow"
    )
    mark = "✓" if conclusion == "success" else ("✗" if style == "red" else "○")
    return f"[{style}]{mark} {conclusion}[/]"


def _fmt(value: int | None) -> str:
    return UNAVAILABLE if value is None else f"{value:,}"


def _fmt_daily(value: float) -> str:
    return UNAVAILABLE if value <= 0 else f"{value:.1f}"


def _strip_emoji(title: str) -> str:
    """去掉标题中的 emoji / 符号类字符，避免终端渲染宽度与 wcwidth 计算不一致导致表格错位。"""
    import unicodedata

    return "".join(ch for ch in title if unicodedata.category(ch) not in ("So", "Sk") and ch != "\ufe0f").strip()


def _link_cell(title: str, url: str) -> str:
    """表格里的标题单元格：终端中渲染为可点击超链接（OSC 8），无链接时退化为纯文本。

    标题做 rich 转义，避免标题里的方括号被当成 markup 破坏表格。
    """
    from rich.markup import escape

    text = _strip_emoji(title) or UNAVAILABLE
    if not url:
        return escape(text)
    return f"[link={url}]{escape(text)}[/link]"


def print_article_links(console: Console, items: list[tuple[str, str]]) -> None:
    """非终端输出（管道 / Agent 调用）时补一段纯文本链接清单。

    终端里标题本身可点击，不需要这段文字；而管道输出拿不到 OSC 8 序列，
    打印出来才能让调用方（脚本、AI Agent）拿到可跳转的 URL。
    """
    if console.is_terminal or not items:
        return
    usable = [(t, u) for t, u in items if u]
    if not usable:
        return
    console.print("[bold]文章链接：[/bold]")
    for title, url in usable:
        console.print(f"- {title} — {url}")


def _daily_views(view_count: int | None, publish_time: str, today: date | None = None) -> float:
    """日均阅读 = 阅读量 / 距发布天数（至少 1 天）；缺发布时间或阅读时返回 0。

    today 可注入固定日期，便于测试；缺省用真实今天。
    """
    if view_count is None or not publish_time:
        return 0.0
    today = today or date.today()
    try:
        d = datetime.strptime(publish_time, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return 0.0
    days = (today - d).days + 1
    if days < 1:
        days = 1
    return view_count / days


_PREVIEW_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ 预览</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { font: 13px/1.5 -apple-system, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
         margin: 0; padding: 16px; background: #f6f7f9; color: #1f2328; }
  h1 { font-size: 16px; margin: 0 0 4px; }
  .meta { color: #656d76; margin: 0 0 12px; font-size: 12px; }
  .toolbar { display: flex; gap: 8px; align-items: center; margin-bottom: 10px; flex-wrap: wrap; }
  #filter { padding: 6px 10px; border: 1px solid #d0d7de; border-radius: 6px; min-width: 240px; font-size: 13px; }
  .count { color: #656d76; font-size: 12px; }
  .wrap { overflow: auto; max-height: 78vh; border: 1px solid #d0d7de; border-radius: 8px; background: #fff; }
  table { border-collapse: collapse; width: max-content; min-width: 100%; }
  thead th { position: sticky; top: 0; background: #eaeef2; text-align: left; padding: 8px 10px;
             border-bottom: 2px solid #d0d7de; border-right: 1px solid #e4e8ec; cursor: pointer;
             white-space: nowrap; user-select: none; font-weight: 600; }
  thead th:hover { background: #dfe4ea; }
  tbody td { padding: 6px 10px; border-bottom: 1px solid #eef1f4; border-right: 1px solid #f1f3f5;
             white-space: nowrap; }
  tbody tr:nth-child(even) { background: #fafbfc; }
  tbody tr:hover { background: #eef5ff; }
  th.sorted-asc::after { content: ' \\25B2'; font-size: 10px; }
  th.sorted-desc::after { content: ' \\25BC'; font-size: 10px; }
</style>
</head>
<body>
  <h1>__TITLE__ 预览</h1>
  <p class="meta">__META__</p>
  <div class="toolbar">
    <input id="filter" type="text" placeholder="过滤（匹配任意单元格）…" autofocus>
    <span class="count" id="count"></span>
  </div>
  <div class="wrap">
    <table id="t">
      <thead><tr>__HEAD__</tr></thead>
      <tbody>__BODY__</tbody>
    </table>
  </div>
<script>
  const table = document.getElementById('t');
  const tbody = table.tBodies[0];
  const filter = document.getElementById('filter');
  const count = document.getElementById('count');
  let rows = Array.from(tbody.rows);
  let sortCol = -1, sortDir = 1;
  function render() {
    const q = filter.value.trim().toLowerCase();
    let visible = 0;
    rows.forEach(r => {
      const text = Array.from(r.cells).map(c => c.textContent.toLowerCase()).join(' ');
      const ok = !q || text.includes(q);
      r.style.display = ok ? '' : 'none';
      if (ok) visible++;
    });
    count.textContent = q ? '（显示 ' + visible + ' / ' + rows.length + '）' : '（' + rows.length + ' 行）';
  }
  filter.addEventListener('input', render);
  table.querySelectorAll('thead th').forEach((th, i) => {
    th.addEventListener('click', () => {
      if (sortCol === i) sortDir = -sortDir; else { sortCol = i; sortDir = 1; }
      table.querySelectorAll('thead th').forEach(t => t.classList.remove('sorted-asc','sorted-desc'));
      th.classList.add(sortDir === 1 ? 'sorted-asc' : 'sorted-desc');
      rows.sort((a, b) => {
        const av = a.cells[i].textContent.trim(), bv = b.cells[i].textContent.trim();
        const an = parseFloat(av), bn = parseFloat(bv);
        if (!isNaN(an) && !isNaN(bn)) return (an - bn) * sortDir;
        return av.localeCompare(bv, 'zh') * sortDir;
      });
      rows.forEach(r => tbody.appendChild(r));
    });
  });
  render();
</script>
</body>
</html>
"""


def write_html_preview(csv_path: str, title: str | None = None) -> str | None:
    """把导出的 CSV 渲染成可排序/可过滤的 HTML 表格预览，写到 <csv stem>-preview.html。
    返回 HTML 文件路径；CSV 不可读时返回 None（预览失败不影响 CSV 导出本身）。"""
    try:
        import html as _html
        from pathlib import Path

        src = Path(csv_path)
        out = src.with_name(src.stem + "-preview.html")
        with open(src, newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        if len(rows) < 2:
            return None
        header, data = rows[0], rows[1:]

        def esc(v):
            return _html.escape("" if v is None else str(v))

        head_cells = "".join(f"<th data-col='{i}'>{esc(h)}</th>" for i, h in enumerate(header))
        body_rows = "\n".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in data)
        page_title = _html.escape(title or src.name)
        meta = (
            f"源文件：<code>{_html.escape(str(src))}</code> · {len(data)} 行 × "
            f"{len(header)} 列 · 点击表头排序，输入关键字过滤"
        )
        doc = (
            _PREVIEW_HTML_TEMPLATE.replace("__TITLE__", page_title)
            .replace("__META__", meta)
            .replace("__HEAD__", head_cells)
            .replace("__BODY__", body_rows)
        )
        out.write_text(doc, encoding="utf-8")
        return str(out)
    except Exception as e:  # 预览生成失败不应阻断 CSV 导出
        Console().print(f"[yellow][dev-stats] CSV 预览生成跳过：{e}[/yellow]")
        return None


def export_csv(repos: list[RepoStats], path: str, include_traffic: bool = False) -> None:
    """导出仓库统计到 CSV。默认不含 clone/views 等非公开 traffic 数据；
    加 include_traffic=True 才包含（仅本地分享时使用，勿公开）。"""
    base_fields = [
        "name",
        "full_name",
        "private",
        "fork",
        "stars",
        "forks",
        "open_issues",
        "size_kb",
        "license",
        "archived",
        "topics",
        "default_branch",
        "created_at",
        "homepage",
        "subscribers",
        "community_health",
        "has_readme",
        "has_contributing",
        "has_license",
        "has_code_of_conduct",
        "commits_4w",
        "latest_release",
        "actions_workflow",
        "actions_workflow_state",
        "actions_status",
        "actions_conclusion",
        "actions_at",
        "actions_failed_jobs",
        "actions_errors",
        "pushed_at",
        "language",
    ]
    traffic_fields = [
        "clones_total_14d",
        "cloners_14d",
        "views_total_14d",
        "viewers_14d",
        "top_paths",
        "top_referrers",
    ]
    fields = base_fields + (traffic_fields if include_traffic else [])
    rows = []
    for r in repos:
        row = {
            "name": r.name,
            "full_name": r.full_name,
            "private": r.private,
            "fork": r.fork,
            "stars": r.stars,
            "forks": r.forks,
            "open_issues": r.open_issues,
            "size_kb": r.size_kb,
            "license": r.license,
            "archived": r.archived,
            "topics": ";".join(r.topics),
            "default_branch": r.default_branch,
            "created_at": r.created_at,
            "homepage": r.homepage,
            "subscribers": r.subscribers,
            "community_health": r.community_health,
            "has_readme": r.community_files.get("readme"),
            "has_contributing": r.community_files.get("contributing"),
            "has_license": r.community_files.get("license"),
            "has_code_of_conduct": r.community_files.get("code_of_conduct"),
            "commits_4w": r.commits_4w,
            "latest_release": r.latest_release,
            "actions_workflow": r.actions_workflow,
            "actions_status": r.actions_status,
            "actions_conclusion": r.actions_conclusion,
            "actions_at": r.actions_at,
            "actions_failed_jobs": r.actions_failed_jobs,
            "actions_errors": r.actions_errors,
            "pushed_at": r.updated_at,
            "language": r.language,
        }
        if include_traffic:
            row.update(
                {
                    "clones_total_14d": r.clones_total,
                    "cloners_14d": r.clones_uniques,
                    "views_total_14d": r.views_total,
                    "viewers_14d": r.views_uniques,
                    "top_paths": r.top_paths,
                    "top_referrers": r.top_referrers,
                }
            )
        rows.append({k: row.get(k, "") for k in fields})
    # 未采集的可选指标（--detail/--community/--activity/--actions 未开）整列为空，
    # 直接从 CSV 里丢掉，避免出现一排无意义的空白列。
    kept = [c for c in fields if any(str(row.get(c) or "").strip() for row in rows)]
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=kept, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    load_dotenv()  # 从 .env 读取 GITHUB_TOKEN / JUEJIN_USER_ID 等配置（若存在）
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "segmentfault":
        return run_segmentfault(argv[1:])
    if argv and argv[0] == "juejin":
        return run_juejin(argv[1:])
    if argv and argv[0] == "report":
        return run_report(argv[1:])
    args = build_parser().parse_args(argv)
    console = Console()

    client = GitHubClient(token=args.token) if args.token else GitHubClient()
    try:
        me = client.whoami()
    except RateLimitedError as exc:
        console.print(f"[red]{exc}[/red] 稍后再试，或用 --user 指定用户名（匿名只读公开数据）。")
        return 2
    user = args.user or me
    if not user:
        console.print(
            "[red]未指定 --user，且未检测到登录态。[/red] 请先 `gh auth login`、"
            "export GITHUB_TOKEN，或用 --user 指定用户名。"
        )
        return 2

    try:
        repos = client.list_repos(user)
    except Exception as exc:
        console.print(f"[red]拉取仓库列表失败：{exc}[/red]")
        return 1

    if not repos:
        console.print(f"[yellow]用户 {user} 没有可见仓库。[/yellow]")
        return 1

    skipped_forks = 0  # 被 --no-forks / --exclude(-file) 有意剔掉的仓数，供巡检小结自证口径
    skipped_listed = 0
    if args.no_forks:
        kept = [r for r in repos if not r.fork]
        skipped_forks = len(repos) - len(kept)
        repos = kept
    if args.exclude or args.exclude_file:
        excluded = {n.strip().lower() for n in (args.exclude or "").split(",") if n.strip()}
        if args.exclude_file:
            try:
                excluded |= load_exclude_file(args.exclude_file)
            except OSError as exc:
                console.print(f"[yellow]排除名单读取失败，已忽略：{exc}[/yellow]")
        kept = [r for r in repos if r.name.lower() not in excluded]
        skipped_listed = len(repos) - len(kept)
        repos = kept
    if not args.include_private:
        # 查询自己时列表会包含私有仓库，默认隐藏（--include-private 展示）
        repos = [r for r in repos if not r.private]

    # 流量相关排序（clones/views）需先采集再排序；公开字段排序先排序截断以减少采集量
    traffic_sort = args.sort in ("clones", "views")
    if not traffic_sort:
        repos = sort_repos(repos, args.sort)
        if args.limit > 0:
            repos = repos[: args.limit]

    # 流量数据仅仓库管理员可见：认证用户 == 查询用户 时才采集
    show_traffic = False
    show_traffic_full = False
    # --ci-only 只关心 CI：跳过流量采集（最耗时）与仓库大表，输出短、速度快
    ci_only = getattr(args, "ci_only", False)
    if not args.no_traffic and not ci_only and client.authenticated and me and me.lower() == user.lower():
        show_traffic = True
        fetch_traffic = client.fetch_traffic_full if args.traffic_full else client.fetch_traffic
        show_traffic_full = args.traffic_full
        cutoff = date.today() - timedelta(days=args.traffic_since_days)
        candidates = []
        for r in repos:
            try:
                r_date = date.fromisoformat(str(r.updated_at)[:10])
            except (ValueError, TypeError):
                r_date = date.min
            if r_date >= cutoff:
                candidates.append(r)
        with console.status(f"采集 clone/views 流量数据（仅 {args.traffic_since_days} 天内有更新的仓库）…"):
            _run_parallel(fetch_traffic, candidates, label="流量")
        traffic_count = len(candidates)
        console.print(
            f"[dim]traffic 采集：{traffic_count}/{len(repos)} 个仓库（{args.traffic_since_days} 天内有更新）[/dim]"
        )
        if not any(r.traffic_available for r in repos):
            show_traffic = False
            show_traffic_full = False
        if traffic_sort:
            repos = sort_repos(repos, args.sort)
            if args.limit > 0:
                repos = repos[: args.limit]

    # 可选指标层：详情 / 社区健康 / 活跃度（均为公开数据，按 flag 逐仓库请求）
    if args.detail:
        with console.status("采集仓库详情…"):
            _run_parallel(client.fetch_repo_detail, repos, label="仓库详情")
    if args.community:
        with console.status("采集社区健康度…"):
            _run_parallel(client.fetch_community, repos, label="社区健康度")
    if args.activity:
        since = (datetime.now(UTC) - timedelta(days=28)).isoformat()

        def _activity(r):
            client.fetch_commit_count(r, since)
            client.fetch_latest_release(r)

        with console.status("采集近 4 周提交数与 release…"):
            _run_parallel(_activity, repos, label="活跃度")
    ci_failures: list[str] = []
    if args.actions or ci_only:
        with console.status("采集最新 GitHub Actions 运行状态…"):
            ci_failures = _run_parallel(client.fetch_latest_action, repos, label="CI 状态")

    # --ci-only：仓库大表在窄终端/管道里会把 CI 列挤没，这里直接跳过，只给小结
    if ci_only:
        print_ci_summary(
            console,
            repos,
            skipped_forks=skipped_forks,
            skipped_listed=skipped_listed,
            fetch_failures=len(ci_failures),
        )
        return 0

    console.print(
        render_table(
            repos,
            user,
            show_traffic,
            show_detail=args.detail,
            show_community=args.community,
            show_activity=args.activity,
            show_traffic_full=show_traffic_full,
            show_actions=args.actions,
        )
    )
    if args.actions:
        print_ci_summary(
            console,
            repos,
            skipped_forks=skipped_forks,
            skipped_listed=skipped_listed,
            fetch_failures=len(ci_failures),
        )

    if not args.no_user_info:
        info = client.fetch_user_info(user)
        if info:
            created = (info.get("created_at") or "")[:4] or UNAVAILABLE
            console.print(
                "[dim]账号：@{} · 关注者 {} · 关注 {} · 公开仓库 {} · 注册于 {}\n[/dim]".format(
                    user,
                    _fmt(info.get("followers")),
                    _fmt(info.get("following")),
                    _fmt(info.get("public_repos")),
                    created,
                )
            )
    if not show_traffic:
        if not client.authenticated:
            console.print("[dim]提示：未检测到 token（gh / GITHUB_TOKEN），clone 流量数据不可用。[/dim]")
        elif user.lower() != (me or "").lower():
            console.print("[dim]提示：clone/views 数据仅对本人管理的仓库可见，他人仓库只显示公开指标。[/dim]")

    if args.csv:
        export_csv(repos, args.csv, include_traffic=args.include_traffic)
        console.print(f"[green]已导出 CSV：{args.csv}[/green]")
        if not args.no_html:
            html_path = write_html_preview(args.csv)
            if html_path:
                console.print(f"[green]已生成 CSV 预览：{html_path}[/green]")
        if not args.include_traffic:
            console.print(
                "[dim]提示：CSV 默认不含 clone/views 流量数据，加 --include-traffic 可包含（非公开数据，慎分享）[/dim]"
            )
    if client.rate_remaining is not None and client.rate_remaining < 500:
        console.print(
            f"[yellow][WARNING] GitHub API rate remaining low: "
            f"{client.rate_remaining}/{client.rate_limit or '?'} (resets hourly)[/yellow]"
        )
    return 0


# ---------- 掘金（juejin）子命令 ----------


def build_juejin_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dev-stats juejin",
        description="查询掘金账号文章的阅读 / 点赞 / 评论数据（公开数据，无需登录，需 user_id）",
    )
    parser.add_argument(
        "--user-id",
        default=None,
        help="掘金 user_id（个人主页 URL 里的数字串），缺省读 .env 的 JUEJIN_USER_ID",
    )
    parser.add_argument(
        "--sort",
        choices=("views", "diggs", "comments", "date", "daily"),
        default="views",
        help="排序字段（默认 views 降序；daily=日均阅读，反映传播效率）",
    )
    parser.add_argument("--limit", type=int, default=0, help="仅显示前 N 篇，0 表示全部")
    parser.add_argument("--csv", metavar="PATH", default=None, help="导出 CSV 到指定路径")
    parser.add_argument(
        "--no-html",
        action="store_true",
        help="导出 CSV 时不顺带生成 HTML 表格预览（默认会生成 <name>-preview.html）",
    )
    parser.add_argument(
        "--articles-dir",
        default=None,
        help=(
            "wordpress-tools 掘金文章目录（扫描 frontmatter 的 wp_id 关联母文章与 GitHub 仓库），"
            "缺省读 .env 的 JUEJIN_ARTICLES_DIR"
        ),
    )
    return parser


JUEJIN_SORT_KEYS = ("views", "diggs", "comments", "date", "daily")


def sort_posts(posts: list[JuejinPost], key: str, today: date | None = None) -> list[JuejinPost]:
    if key == "date":
        return sorted(posts, key=lambda p: p.publish_time, reverse=True)
    if key == "daily":
        return sorted(posts, key=lambda p: _daily_views(p.view_count, p.publish_time, today), reverse=True)
    attr = {
        "views": lambda p: p.sort_key_views,
        "diggs": lambda p: p.sort_key_diggs,
        "comments": lambda p: p.sort_key_comments,
    }[key]
    return sorted(posts, key=attr, reverse=True)


def _norm_title(title: str) -> str:
    """归一化标题用于跨表匹配：去 emoji/控制符、空白与小写。"""
    import re as _re
    import unicodedata

    cleaned = "".join(ch for ch in title if not unicodedata.category(ch).startswith("C"))
    return _re.sub(r"\s+", "", cleaned).lower()


def _scan_juejin_wp(articles_dir: str) -> dict[str, str]:
    """扫描 wordpress-tools 掘金文章 frontmatter，返回 归一化标题 -> wp_id。"""
    import glob
    import re as _re

    mapping: dict[str, str] = {}
    for f in glob.glob(os.path.join(articles_dir, "*.md")):
        try:
            with open(f, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        tm = _re.search(r"^title:\s*[\"']?(?P<t>[^\"'\n]+)", text, _re.M)
        wm = _re.search(r"^wp_id:\s*(?P<w>\d+)", text, _re.M)
        if tm and wm:
            mapping[_norm_title(tm.group("t"))] = wm.group("w")
    return mapping


def _match_juejin_wp(posts: list[JuejinPost], mapping: dict[str, str]) -> None:
    """按标题匹配填充每篇掘金文章的 wp_id（原地修改）。"""
    for p in posts:
        p.wp_id = mapping.get(_norm_title(p.title), "")


def render_juejin_table(posts: list[JuejinPost], user_id: str, art_repos: dict | None = None) -> Table:
    table = Table(title=f"掘金账号 {user_id} 的文章数据", title_style="bold cyan")
    table.add_column("文章", overflow="ellipsis", no_wrap=True, max_width=40)
    table.add_column("发布时间", justify="right")
    table.add_column("关联", justify="left")
    table.add_column("阅读", justify="right")
    table.add_column("日均", justify="right")
    table.add_column("点赞", justify="right")
    table.add_column("评论", justify="right")
    art_repos = art_repos or {}
    for p in posts:
        table.add_row(
            _link_cell(p.title, p.url),
            p.publish_time or UNAVAILABLE,
            repo_label(art_repos, p.wp_id) or UNAVAILABLE,
            _fmt(p.view_count),
            _fmt_daily(_daily_views(p.view_count, p.publish_time)),
            _fmt(p.digg_count),
            _fmt(p.comment_count),
        )
    total_views = sum(p.view_count or 0 for p in posts)
    total_diggs = sum(p.digg_count or 0 for p in posts)
    total_comments = sum(p.comment_count or 0 for p in posts)
    table.caption = "  |  ".join(
        [f"共 {len(posts)} 篇", f"总阅读 {total_views:,}", f"总点赞 {total_diggs:,}", f"总评论 {total_comments:,}"]
    )
    return table


def export_juejin_csv(posts: list[JuejinPost], path: str, art_repos: dict | None = None) -> None:
    fields = [
        "title",
        "post_id",
        "url",
        "publish_time",
        "view_count",
        "daily_views",
        "digg_count",
        "comment_count",
        "wp_id",
        "repos",
    ]
    art_repos = art_repos or {}
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for p in posts:
            writer.writerow(
                {
                    "title": p.title,
                    "post_id": p.post_id,
                    "url": p.url,
                    "publish_time": p.publish_time,
                    "view_count": p.view_count,
                    "daily_views": f"{_daily_views(p.view_count, p.publish_time):.2f}",
                    "digg_count": p.digg_count,
                    "comment_count": p.comment_count,
                    "wp_id": p.wp_id,
                    "repos": repo_label(art_repos, p.wp_id),
                }
            )


def run_juejin(argv: list[str]) -> int:
    if JuejinClient is None:
        console = Console()
        console.print("[yellow]掘金功能为本地模块，当前环境未找到 dev_stats.juejin。[/yellow]")
        return 0
    args = build_juejin_parser().parse_args(argv)
    console = Console()
    user_id = args.user_id or os.environ.get("JUEJIN_USER_ID")
    if not user_id:
        console.print(
            "[red]未指定 --user-id，且 .env/JUEJIN_USER_ID 未配置。[/red] "
            "打开你的掘金主页（juejin.cn），URL 里的数字串即 user_id，可写入 .env 的 JUEJIN_USER_ID。"
        )
        return 2

    client = JuejinClient()
    try:
        posts = client.fetch_posts(user_id)
    except Exception as exc:
        console.print(f"[red]拉取掘金文章失败：{exc}[/red]")
        return 1
    if not posts:
        console.print(f"[yellow]该掘金账号没有可查的已发布文章（user_id={user_id}）。[/yellow]")
        return 1

    dir_path = args.articles_dir or os.environ.get("JUEJIN_ARTICLES_DIR")
    if dir_path:
        try:
            _match_juejin_wp(posts, _scan_juejin_wp(dir_path))
        except OSError as exc:
            console.print(f"[yellow]扫描掘金文章目录失败，跳过关联：{exc}[/yellow]")
    art_repos = build_article_repos(load_repo_articles())

    posts = sort_posts(posts, args.sort)
    if args.limit > 0:
        posts = posts[: args.limit]
    console.print(render_juejin_table(posts, user_id, art_repos))
    print_article_links(console, [(p.title, p.url) for p in posts])
    if args.csv:
        export_juejin_csv(posts, args.csv, art_repos)
        console.print(f"[green]已导出 CSV：{args.csv}[/green]")
        if not args.no_html:
            html_path = write_html_preview(args.csv, title="掘金文章")
            if html_path:
                console.print(f"[green]已生成 CSV 预览：{html_path}[/green]")
    return 0


# ---------- 跨平台汇总（report）子命令 ----------


def build_report_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dev-stats report",
        description="汇总掘金 + 思否文章数据，按母文章(wp_id)合并为跨平台对比表",
    )
    parser.add_argument(
        "--sort",
        choices=("total", "daily", "juejin", "segmentfault", "date"),
        default="daily",
        help="排序字段（默认 daily=总日均阅读降序；total=合计阅读）",
    )
    parser.add_argument("--limit", type=int, default=0, help="仅显示前 N 篇，0 表示全部")
    parser.add_argument("--csv", metavar="PATH", default=None, help="导出 CSV 到指定路径")
    parser.add_argument(
        "--no-html",
        action="store_true",
        help="导出 CSV 时不顺带生成 HTML 表格预览（默认会生成 <name>-preview.html）",
    )
    return parser


def _merge_platform_posts(jj_posts, sf_posts):
    """按 wp_id 合并掘金与思否数据为对比行（无 wp_id 的按平台+id 单独成行）。"""
    rows = {}
    for p in jj_posts:
        key = p.wp_id or ("jj:" + p.post_id)
        e = rows.setdefault(
            key,
            {
                "wp_id": p.wp_id,
                "title": "",
                "pub": "",
                "jj_views": 0,
                "jj_daily": 0.0,
                "sf_views": 0,
                "sf_daily": 0.0,
                "jj_url": "",
                "sf_url": "",
            },
        )
        e["title"] = e["title"] or p.title
        e["jj_url"] = p.url
        e["jj_views"] = p.view_count or 0
        e["jj_daily"] = _daily_views(p.view_count, p.publish_time)
        if not e["pub"] or (p.publish_time and p.publish_time < e["pub"]):
            e["pub"] = p.publish_time
    for p in sf_posts:
        key = p.wp_id or ("sf:" + p.post_id)
        e = rows.setdefault(
            key,
            {
                "wp_id": p.wp_id,
                "title": "",
                "pub": "",
                "jj_views": 0,
                "jj_daily": 0.0,
                "sf_views": 0,
                "sf_daily": 0.0,
                "jj_url": "",
                "sf_url": "",
            },
        )
        e["title"] = e["title"] or p.title
        e["sf_url"] = p.url
        e["sf_views"] = p.view_count or 0
        e["sf_daily"] = _daily_views(p.view_count, p.publish_time)
        if not e["pub"] or (p.publish_time and p.publish_time < e["pub"]):
            e["pub"] = p.publish_time
    out = []
    for e in rows.values():
        e["total_views"] = e["jj_views"] + e["sf_views"]
        e["total_daily"] = _daily_views(e["total_views"], e["pub"])
        out.append(e)
    return out


def sort_report_rows(rows, key):
    if key == "date":
        return sorted(rows, key=lambda e: e["pub"] or "", reverse=True)
    attr = {
        "total": lambda e: e["total_views"],
        "daily": lambda e: e["total_daily"],
        "juejin": lambda e: e["jj_views"],
        "segmentfault": lambda e: e["sf_views"],
    }[key]
    return sorted(rows, key=attr, reverse=True)


def render_report_table(rows, art_repos=None) -> Table:
    table = Table(title="内容平台整体汇总（掘金 + 思否）", title_style="bold cyan")
    table.add_column("文章", overflow="ellipsis", no_wrap=True, max_width=40)
    table.add_column("发布时间", justify="right")
    table.add_column("关联", justify="left")
    table.add_column("掘金", justify="right")
    table.add_column("掘金日均", justify="right")
    table.add_column("思否", justify="right")
    table.add_column("思否日均", justify="right")
    table.add_column("合计", justify="right")
    table.add_column("总日均", justify="right")
    art_repos = art_repos or {}
    for e in rows:
        table.add_row(
            _link_cell(e["title"], e.get("jj_url") or e.get("sf_url") or ""),
            e["pub"] or UNAVAILABLE,
            repo_label(art_repos, e["wp_id"]) or UNAVAILABLE,
            _fmt(e["jj_views"]),
            _fmt_daily(e["jj_daily"]),
            _fmt(e["sf_views"]),
            _fmt_daily(e["sf_daily"]),
            _fmt(e["total_views"]),
            _fmt_daily(e["total_daily"]),
        )
    total_views = sum(e["total_views"] for e in rows)
    table.caption = "  |  ".join([f"共 {len(rows)} 篇", f"总阅读 {total_views:,}"])
    return table


def export_report_csv(rows, path: str, art_repos: dict | None = None) -> None:
    fields = [
        "title",
        "wp_id",
        "publish_time",
        "jj_views",
        "jj_daily",
        "sf_views",
        "sf_daily",
        "total_views",
        "total_daily",
        "jj_url",
        "sf_url",
        "repos",
    ]
    art_repos = art_repos or {}
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for e in rows:
            writer.writerow(
                {
                    "title": e["title"],
                    "wp_id": e["wp_id"],
                    "publish_time": e["pub"],
                    "jj_views": e["jj_views"],
                    "jj_daily": f"{e['jj_daily']:.2f}",
                    "sf_views": e["sf_views"],
                    "sf_daily": f"{e['sf_daily']:.2f}",
                    "total_views": e["total_views"],
                    "total_daily": f"{e['total_daily']:.2f}",
                    "jj_url": e.get("jj_url", ""),
                    "sf_url": e.get("sf_url", ""),
                    "repos": repo_label(art_repos, e["wp_id"]),
                }
            )


def run_report(argv: list[str]) -> int:
    args = build_report_parser().parse_args(argv)
    console = Console()
    user_id = os.environ.get("JUEJIN_USER_ID")
    sf_dir = os.environ.get("SEGMENTFAULT_ARTICLES_DIR")
    sf_enabled = bool(os.environ.get("SEGMENTFAULT_ENABLED"))
    if not user_id:
        console.print("[red]未配置 JUEJIN_USER_ID（.env）。[/red]")
        return 2
    if sf_enabled and not sf_dir:
        console.print("[red]已启用思否抓取但未配置 SEGMENTFAULT_ARTICLES_DIR（.env）。[/red]")
        return 2

    try:
        jj_posts = JuejinClient().fetch_posts(user_id)
    except Exception as exc:
        console.print(f"[red]拉取掘金失败：{exc}[/red]")
        return 1
    jj_dir = os.environ.get("JUEJIN_ARTICLES_DIR")
    if jj_dir:
        _match_juejin_wp(jj_posts, _scan_juejin_wp(jj_dir))

    # 思否抓取默认禁用（SEGMENTFAULT_ENABLED）；未启用或抓取失败时降级为仅掘金报告，
    # 不让单平台问题拖垮整体报告。
    sf_posts: list = []
    sf_note = ""
    if not sf_enabled:
        sf_note = "思否抓取未启用（.env 设置 SEGMENTFAULT_ENABLED=true），本报告仅含掘金数据。"
    else:
        try:
            wp_map = _scan_sf_wp(sf_dir)
            sf_posts = SegmentFaultClient().fetch_posts(sorted(set(wp_map)))
            for p in sf_posts:
                p.wp_id = wp_map.get(p.post_id, "")
        except Exception as exc:
            sf_note = f"思否数据拉取失败（{exc}），本报告降级为仅掘金数据。"

    rows = _merge_platform_posts(jj_posts, sf_posts)
    if sf_note:
        console.print(f"[yellow]{sf_note}[/yellow]")
    rows = sort_report_rows(rows, args.sort)
    if args.limit > 0:
        rows = rows[: args.limit]
    art_repos = build_article_repos(load_repo_articles())
    console.print(render_report_table(rows, art_repos))
    print_article_links(
        console,
        [(e["title"], " | ".join(x for x in (e.get("jj_url"), e.get("sf_url")) if x)) for e in rows],
    )
    if args.csv:
        export_report_csv(rows, args.csv, art_repos)
        console.print(f"[green]已导出 CSV：{args.csv}[/green]")
        if not args.no_html:
            html_path = write_html_preview(args.csv, title="文章汇总")
            if html_path:
                console.print(f"[green]已生成 CSV 预览：{html_path}[/green]")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# ---------- 思否（segmentfault）子命令 ----------


def build_segmentfault_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dev-stats segmentfault",
        description="查询思否账号文章的阅读 / 访客 / 点赞 / 收藏 / 评论（公开文章页，无需登录）",
    )
    parser.add_argument(
        "--ids",
        default=None,
        help="逗号分隔的思否文章 ID（https://segmentfault.com/a/<id> 里的数字），缺省从 --articles-dir 扫描",
    )
    parser.add_argument(
        "--articles-dir",
        default=None,
        help="wordpress-tools 文章目录（扫描 frontmatter 的 sf_id），缺省读 .env 的 SEGMENTFAULT_ARTICLES_DIR",
    )
    parser.add_argument(
        "--sort",
        choices=("views", "diggs", "comments", "date", "daily"),
        default="views",
        help="排序字段（默认 views 降序；daily=日均阅读，反映传播效率）",
    )
    parser.add_argument("--limit", type=int, default=0, help="仅显示前 N 篇，0 表示全部")
    parser.add_argument("--csv", metavar="PATH", default=None, help="导出 CSV 到指定路径")
    parser.add_argument(
        "--no-html",
        action="store_true",
        help="导出 CSV 时不顺带生成 HTML 表格预览（默认会生成 <name>-preview.html）",
    )
    return parser


def _scan_sf_wp(articles_dir: str) -> dict[str, str]:
    """扫描思否文章 frontmatter，返回 sf_id -> wp_id（wp_id 缺失则为空串）。"""
    import glob
    import re as _re

    mapping: dict[str, str] = {}
    for f in glob.glob(os.path.join(articles_dir, "*.md")):
        try:
            with open(f, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        sm = _re.search(r"^sf_id:\s*(?P<id>\d+)", text, _re.M)
        wm = _re.search(r"^wp_id:\s*(?P<w>\d+)", text, _re.M)
        if sm:
            mapping[sm.group("id")] = wm.group("w") if wm else ""
    return mapping


def _scan_sf_ids(articles_dir: str) -> list[str]:
    """从 wordpress-tools 文章 frontmatter 提取思否文章 ID（sf_id）。"""
    return sorted(set(_scan_sf_wp(articles_dir)))


def sort_sf_posts(posts, key: str, today: date | None = None):
    if key == "date":
        return sorted(posts, key=lambda p: p.publish_time, reverse=True)
    if key == "daily":
        return sorted(posts, key=lambda p: _daily_views(p.view_count, p.publish_time, today), reverse=True)
    attr = {
        "views": lambda p: p.sort_key_views,
        "diggs": lambda p: p.sort_key_diggs,
        "comments": lambda p: p.sort_key_comments,
    }[key]
    return sorted(posts, key=attr, reverse=True)


def render_segmentfault_table(posts, source: str, art_repos: dict | None = None) -> Table:
    table = Table(title=f"思否账号 {source} 的文章数据", title_style="bold cyan")
    table.add_column("文章", overflow="ellipsis", no_wrap=True, max_width=40)
    table.add_column("发布时间", justify="right")
    table.add_column("关联", justify="left")
    table.add_column("阅读", justify="right")
    table.add_column("日均", justify="right")
    table.add_column("访客", justify="right")
    table.add_column("点赞", justify="right")
    table.add_column("收藏", justify="right")
    table.add_column("评论", justify="right")
    art_repos = art_repos or {}
    for p in posts:
        table.add_row(
            _link_cell(p.title, p.url),
            p.publish_time or UNAVAILABLE,
            repo_label(art_repos, p.wp_id) or UNAVAILABLE,
            _fmt(p.view_count),
            _fmt_daily(_daily_views(p.view_count, p.publish_time)),
            _fmt(p.unique_view_count),
            _fmt(p.digg_count),
            _fmt(p.bookmark_count),
            _fmt(p.comment_count),
        )
    total_views = sum(p.view_count or 0 for p in posts)
    total_diggs = sum(p.digg_count or 0 for p in posts)
    total_comments = sum(p.comment_count or 0 for p in posts)
    table.caption = "  |  ".join(
        [f"共 {len(posts)} 篇", f"总阅读 {total_views:,}", f"总点赞 {total_diggs:,}", f"总评论 {total_comments:,}"]
    )
    return table


def export_segmentfault_csv(posts, path: str, art_repos: dict | None = None) -> None:
    fields = [
        "title",
        "post_id",
        "url",
        "publish_time",
        "view_count",
        "daily_views",
        "unique_view_count",
        "digg_count",
        "bookmark_count",
        "comment_count",
        "wp_id",
        "repos",
    ]
    art_repos = art_repos or {}
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for p in posts:
            writer.writerow(
                {
                    "title": p.title,
                    "post_id": p.post_id,
                    "url": p.url,
                    "publish_time": p.publish_time,
                    "view_count": p.view_count,
                    "daily_views": f"{_daily_views(p.view_count, p.publish_time):.2f}",
                    "unique_view_count": p.unique_view_count,
                    "digg_count": p.digg_count,
                    "bookmark_count": p.bookmark_count,
                    "comment_count": p.comment_count,
                    "wp_id": p.wp_id,
                    "repos": repo_label(art_repos, p.wp_id),
                }
            )


def run_segmentfault(argv: list[str]) -> int:
    if SegmentFaultClient is None:
        console = Console()
        console.print("[yellow]思否功能为本地模块，当前环境未找到 dev_stats.segmentfault。[/yellow]")
        return 0
    if not os.environ.get("SEGMENTFAULT_ENABLED"):
        console = Console()
        console.print(
            "[yellow]思否抓取功能默认禁用（本地个人使用，公开部署请勿启用）。[/yellow]\n"
            "在 .env 中设置 SEGMENTFAULT_ENABLED=true 后启用。"
        )
        return 0
    args = build_segmentfault_parser().parse_args(argv)
    console = Console()
    ids = []
    wp_map: dict[str, str] = {}
    if args.ids:
        ids = [s.strip() for s in args.ids.split(",") if s.strip()]
    else:
        dir_path = args.articles_dir or os.environ.get("SEGMENTFAULT_ARTICLES_DIR")
        if not dir_path:
            console.print(
                "[red]未指定 --ids / --articles-dir，且 .env/SEGMENTFAULT_ARTICLES_DIR 未配置。[/red] "
                "思否文章 ID 在你的 wordpress-tools 文章 frontmatter 的 sf_id 字段里。"
            )
            return 2
        wp_map = _scan_sf_wp(dir_path)
        ids = sorted(set(wp_map))
    if not ids:
        console.print("[yellow]没有可查的思否文章 ID。[/yellow]")
        return 1

    client = SegmentFaultClient()
    try:
        posts = client.fetch_posts(ids)
    except Exception as exc:
        console.print(f"[red]拉取思否文章失败：{exc}[/red]")
        return 1
    for p in posts:
        p.wp_id = wp_map.get(p.post_id, "")
    art_repos = build_article_repos(load_repo_articles())

    posts = sort_sf_posts(posts, args.sort)
    if args.limit > 0:
        posts = posts[: args.limit]
    console.print(render_segmentfault_table(posts, str(len(ids)), art_repos))
    print_article_links(console, [(p.title, p.url) for p in posts])
    if args.csv:
        export_segmentfault_csv(posts, args.csv, art_repos)
        console.print(f"[green]已导出 CSV：{args.csv}[/green]")
        if not args.no_html:
            html_path = write_html_preview(args.csv, title="思否文章")
            if html_path:
                console.print(f"[green]已生成 CSV 预览：{html_path}[/green]")
    return 0
