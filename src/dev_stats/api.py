"""GitHub REST API 客户端：仓库列表 + star/fork 公开数据 + clone/views 流量数据。"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

API_ROOT = "https://api.github.com"
TIMEOUT = 15


class RateLimitedError(requests.RequestException):
    """403/429 且属于配额耗尽或次级限流 —— "现在拿不到"，不是"没权限"。

    两者必须分开：`get()` 把 403 一律当"没权限"返回 None 时，配额打满会让整轮
    采集静默退化成一堆 `-`，小结反而显示"全部通过"。
    """


def rate_limit_message(resp: requests.Response, why: str) -> str:
    """把配额头拼成人话：remaining/limit + 重置时刻（本地时间）。"""
    remaining = resp.headers.get("X-RateLimit-Remaining", "?")
    limit = resp.headers.get("X-RateLimit-Limit", "?")
    reset = (resp.headers.get("X-RateLimit-Reset") or "").strip()
    when = ""
    if reset.isdigit():
        when = "，%s 重置" % time.strftime("%H:%M", time.localtime(int(reset)))
    return f"{why}：GitHub API 配额已用尽（remaining {remaining}/{limit}{when}）"


# 本机常驻 HTTP(S)_PROXY=127.0.0.1:7897 出网，代理偶发在建连阶段重置 TLS
# （ssl.SSLEOFError: UNEXPECTED_EOF_WHILE_READING，直连不复现），8 并发采集会放大
# 命中率。requests 默认 max_retries=0，一次抖动就会让整轮采集抛异常中断，
# 所以这里在传输层统一退避重试：连接/读取类错误与 429/5xx 各最多 3 次。
RETRY = Retry(
    total=3,
    connect=3,
    read=3,
    status=3,
    backoff_factor=0.8,
    status_forcelist=(429, 500, 502, 503, 504),
    allowed_methods=frozenset(["GET"]),
    raise_on_status=False,
    respect_retry_after_header=True,
)


def detect_token() -> str | None:
    """按优先级获取 token：环境变量 GITHUB_TOKEN -> gh CLI。"""
    env_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if env_token and env_token.strip():
        return env_token.strip()

    if shutil.which("gh"):
        try:
            result = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except (subprocess.SubprocessError, OSError):
            pass
    return None


@dataclass
class RepoStats:
    """单个仓库的统计数据。traffic 字段为 None 表示不可得（非本人仓库 / 未认证）。"""

    name: str
    full_name: str
    private: bool
    fork: bool
    stars: int
    forks: int
    watchers: int | None  # 列表接口不返回，仅单仓库详情可得
    open_issues: int
    language: str | None
    updated_at: str
    # 仓库详情（--detail，/repos/{full_name}，每仓库 1 请求）
    size_kb: int | None = None
    license: str | None = None
    archived: bool | None = None
    topics: list[str] = field(default_factory=list)
    default_branch: str | None = None
    created_at: str | None = None
    homepage: str | None = None
    subscribers: int | None = None
    # 社区健康（--community，/community/profile，每仓库 1 请求）
    community_health: int | None = None  # 0-100
    community_files: dict = field(default_factory=dict, repr=False)
    # 活跃度（--activity，每仓库 1-2 请求）
    commits_4w: int | None = None  # 近 4 周提交数（基于 Link header 估算）
    latest_release: str | None = None  # 最新 release tag
    # CI 状态（--actions，/actions/runs，公开，每仓库 1 请求）
    actions_absent: bool = False  # 该仓没有任何 Actions 运行（404/空列表），区别于"没取到"
    actions_status: str | None = None  # latest run: queued / in_progress / completed
    actions_conclusion: str | None = None  # latest run: success / failure / cancelled / ...
    actions_workflow: str | None = None  # 触发该次运行的 workflow 名称
    actions_workflow_state: str | None = None  # 该 workflow 当前状态（active / disabled_*；仅失败 run 时查询）
    actions_at: str | None = None  # 该次运行开始时间（YYYY-MM-DD）
    # CI 失败详情（仅失败 run 追加，每失败仓库 +1~2 请求：jobs + annotations）
    actions_failed_jobs: str | None = None  # 摘要 "job: 失败step"，多 job 用 ; 连接
    actions_errors: str | None = None  # 注解报错消息摘要（前 2 条，各截 80 字符）
    # 完整流量（--traffic-full，需管理员权限）
    top_paths: str | None = None  # 近 14 天热门路径摘要
    top_referrers: str | None = None  # 近 14 天流量来源摘要
    # 近 14 天 clone/浏览（仅本人仓库可见）
    clones_total: int | None = None  # 近 14 天总 clone 次数
    clones_uniques: int | None = None  # 近 14 天独立克隆者数
    views_total: int | None = None
    views_uniques: int | None = None
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def traffic_available(self) -> bool:
        return self.clones_total is not None

    @property
    def sort_key_stars(self) -> int:
        return self.stars

    @property
    def sort_key_clones(self) -> int:
        return self.clones_total if self.clones_total is not None else -1

    @property
    def sort_key_views(self) -> int:
        return self.views_total if self.views_total is not None else -1

    @property
    def sort_key_size(self) -> int:
        return self.size_kb if self.size_kb is not None else -1

    @property
    def sort_key_health(self) -> int:
        return self.community_health if self.community_health is not None else -1

    @property
    def sort_key_commits(self) -> int:
        return self.commits_4w if self.commits_4w is not None else -1


def repo_from_item(item: dict) -> RepoStats:
    """将 /repos 列表接口的 JSON 项转换为 RepoStats。"""
    return RepoStats(
        name=item["name"],
        full_name=item["full_name"],
        private=item["private"],
        fork=item["fork"],
        stars=item["stargazers_count"],
        forks=item["forks_count"],
        watchers=item.get("subscribers_count"),
        open_issues=item["open_issues_count"],
        language=item.get("language"),
        updated_at=(item.get("pushed_at") or item.get("updated_at") or "")[:10],
    )


def page_count_from_links(links: dict) -> int | None:
    """从响应 Link header 的 rel=last 解析总页数（per_page=1 时即总数）。"""
    last = links.get("last")
    if not last:
        return None
    query = parse_qs(urlparse(last["url"]).query)
    pages = query.get("page", [])
    try:
        return int(pages[0])
    except (ValueError, IndexError):
        return None


class GitHubClient:
    """轻量 GitHub API 封装，自动分页与错误降级。"""

    def __init__(self, token: str | None = ..., per_page: int = 100):
        self.session = requests.Session()
        # 池容量对齐默认 8 并发（含重试后的突发），避免 "connection pool is full" 告警
        adapter = HTTPAdapter(max_retries=RETRY, pool_connections=16, pool_maxsize=16)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "dev-stats-cli",
        }
        self.token = detect_token() if token is ... else token
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        self.session.headers.update(headers)
        self.per_page = per_page
        self.rate_remaining: int | None = None
        self.rate_limit: int | None = None

    @property
    def authenticated(self) -> bool:
        return bool(self.token)

    def _get_resp(self, path: str, **params) -> requests.Response | None:
        """GET 请求返回原始响应；404/403（权限或限流）返回 None，其余错误抛出。"""
        url = f"{API_ROOT}{path}"
        resp = self.session.get(url, params=params or None, timeout=TIMEOUT)
        remaining = resp.headers.get("X-RateLimit-Remaining")
        if remaining is not None:
            self.rate_remaining = int(remaining)
        limit = resp.headers.get("X-RateLimit-Limit")
        if limit is not None:
            self.rate_limit = int(limit)
        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise RateLimitedError(rate_limit_message(resp, "HTTP 429"))
        if resp.status_code == 403:
            # 403 有两条完全不同的含义：没权限（私有仓/受限接口）→ 返回 None；
            # 配额耗尽 / 次级限流 → 抛异常，让调用方把它算成"未取到"而不是"无数据"。
            body = ""
            try:
                body = (resp.text or "")[:300].lower()
            except Exception:
                body = ""
            exhausted = (resp.headers.get("X-RateLimit-Remaining") or "").strip() == "0"
            if exhausted or "rate limit" in body or "abuse detection" in body:
                raise RateLimitedError(rate_limit_message(resp, "HTTP 403"))
            return None
        resp.raise_for_status()
        return resp

    def get(self, path: str, **params) -> dict | list | None:
        """GET 请求；404/403 返回 None，其余错误抛出。"""
        resp = self._get_resp(path, **params)
        if resp is None:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def whoami(self) -> str | None:
        """当前登录用户名；无 token / 取不到时返回 None。

        配额耗尽的 403 不能在这里被吞成 None —— 调用方会把它误判成
        "未登录"并提示用户去 gh auth login，真正的问题（限额）反而被藏起来。
        """
        try:
            data = self.get("/user")
        except RateLimitedError:
            raise
        except (requests.RequestException, ValueError):
            return None
        return data["login"] if isinstance(data, dict) else None

    def list_repos(self, user: str) -> list[RepoStats]:
        """列出用户全部仓库（自动分页）。"""
        repos: list[RepoStats] = []
        page = 1
        while True:
            data = self.get(
                f"/users/{user}/repos",
                per_page=self.per_page,
                page=page,
                sort="pushed",
                type="all",
            )
            if not data:
                break
            repos.extend(repo_from_item(item) for item in data)
            if len(data) < self.per_page:
                break
            page += 1
        return repos

    def fetch_traffic(self, repo: RepoStats) -> None:
        """拉取近 14 天 clone / 浏览量（仅仓库管理员可见，失败则保持 None）。"""
        clones = self.get(f"/repos/{repo.full_name}/traffic/clones")
        if isinstance(clones, dict):
            repo.clones_total = clones.get("count")
            repo.clones_uniques = clones.get("uniques")
        views = self.get(f"/repos/{repo.full_name}/traffic/views")
        if isinstance(views, dict):
            repo.views_total = views.get("count")
            repo.views_uniques = views.get("uniques")

    def fetch_traffic_full(self, repo: RepoStats) -> None:
        """在 clone/views 基础上追加热门路径与流量来源（仅仓库管理员可见）。"""
        self.fetch_traffic(repo)
        paths = self.get(f"/repos/{repo.full_name}/traffic/popular/paths")
        if isinstance(paths, list):
            repo.top_paths = (
                "; ".join(f"{p.get('path')}×{p.get('count')}" for p in paths[:3] if isinstance(p, dict)) or None
            )
        referrers = self.get(f"/repos/{repo.full_name}/traffic/popular/referrers")
        if isinstance(referrers, list):
            repo.top_referrers = (
                "; ".join(f"{r.get('referrer')}×{r.get('count')}" for r in referrers[:3] if isinstance(r, dict)) or None
            )

    def fetch_user_info(self, user: str) -> dict | None:
        """拉取账号公开信息：followers / following / 仓库数 / 注册时间。"""
        data = self.get(f"/users/{user}")
        return data if isinstance(data, dict) else None

    def fetch_repo_detail(self, repo: RepoStats) -> None:
        """拉取仓库详情字段（/repos/{full_name}，公开，每仓库 1 请求）。"""
        data = self.get(f"/repos/{repo.full_name}")
        if not isinstance(data, dict):
            return
        repo.size_kb = data.get("size")
        license_meta = data.get("license") or {}
        repo.license = license_meta.get("spdx_id") or None
        repo.archived = bool(data.get("archived"))
        repo.topics = data.get("topics") or []
        repo.default_branch = data.get("default_branch")
        repo.created_at = (data.get("created_at") or "")[:10] or None
        repo.homepage = data.get("homepage") or None
        repo.subscribers = data.get("subscribers_count")
        repo.stars = data.get("stargazers_count", repo.stars)
        repo.updated_at = (data.get("pushed_at") or repo.updated_at)[:10]

    def fetch_community(self, repo: RepoStats) -> None:
        """拉取社区健康度（/community/profile，公开，fork 返回 404 保持 None）。"""
        data = self.get(f"/repos/{repo.full_name}/community/profile")
        if not isinstance(data, dict):
            return
        repo.community_health = data.get("health_percentage")
        files = data.get("files") or {}
        repo.community_files = {
            "readme": bool(files.get("readme")),
            "contributing": bool(files.get("contributing")),
            "license": bool(files.get("license")),
            "code_of_conduct": bool(files.get("code_of_conduct")),
        }

    def fetch_commit_count(self, repo: RepoStats, since: str) -> None:
        """按 since 统计提交数（per_page=1 + Link header 估算，公开，每仓库 1 请求）。"""
        resp = self._get_resp(f"/repos/{repo.full_name}/commits", since=since, per_page=1)
        if resp is None:
            return
        try:
            data = resp.json()
        except ValueError:
            return
        if not isinstance(data, list):
            return
        count = page_count_from_links(resp.links)
        if count is not None:
            repo.commits_4w = count

    def fetch_latest_release(self, repo: RepoStats) -> None:
        """拉取最新 release tag（无 release 时 404 保持 None）。"""
        data = self.get(f"/repos/{repo.full_name}/releases/latest")
        if isinstance(data, dict):
            repo.latest_release = data.get("tag_name") or None

    def fetch_latest_action(self, repo: RepoStats) -> None:
        """拉取最新一次 GitHub Actions 运行状态（公开，每仓库 1 请求，无 workflow 时 404 保持 None）。

        失败 run 追加采集失败步骤与报错注解（每失败仓库 +1~2 请求）。
        """
        data = self.get(f"/repos/{repo.full_name}/actions/runs", per_page=1)
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if not runs or not isinstance(runs[0], dict):
            # 404 / 空列表 = 这个仓压根没配 CI。标出来，巡检小结才能解释
            # "共检查 55" 与"总共 119 个仓"的差额，而不是让它无声消失。
            repo.actions_absent = True
            return
        run = runs[0]
        repo.actions_status = run.get("status") or None
        repo.actions_conclusion = run.get("conclusion") or None
        repo.actions_workflow = run.get("name") or None
        repo.actions_at = (run.get("run_started_at") or run.get("created_at") or "")[:10] or None
        if repo.actions_conclusion not in ("failure", "timed_out", "startup_failure"):
            return
        # 历史失败 ≠ 当前失败：workflow 已禁用（如手动关闭 CI）时，这条 failure 只是
        # 禁用前留下的最后一条记录，不该再进失败清单。+1 请求仅发生在失败仓库上。
        wf = self.get(f"/repos/{repo.full_name}/actions/workflows/{run.get('workflow_id')}")
        if isinstance(wf, dict):
            repo.actions_workflow_state = wf.get("state") or None
            if repo.actions_workflow_state in ("disabled_manually", "disabled_inactivity"):
                return
        self._fetch_action_failure_detail(repo, run.get("id"))

    def _fetch_action_failure_detail(self, repo: RepoStats, run_id) -> None:
        """采集失败 run 的失败 job/step 与注解报错（公开数据，+1~2 请求）。"""
        if not run_id:
            return
        jobs = self.get(f"/repos/{repo.full_name}/actions/runs/{run_id}/jobs", per_page=100)
        if not isinstance(jobs, dict):
            return
        failed = [j for j in jobs.get("jobs") or [] if isinstance(j, dict) and j.get("conclusion") == "failure"]
        if not failed:
            return
        parts = []
        for j in failed:
            failed_steps = [
                s.get("name")
                for s in (j.get("steps") or [])
                if isinstance(s, dict) and s.get("conclusion") == "failure"
            ]
            label = j.get("name") or "?"
            parts.append(f"{label}: {failed_steps[0]}" if failed_steps else label)
        repo.actions_failed_jobs = "; ".join(parts)
        # 注解报错：取第一个失败 job 的 check-run 注解（最多 2 条，各截 80 字符）
        check_run_url = failed[0].get("check_run_url") or ""
        check_run_id = check_run_url.rstrip("/").rsplit("/", 1)[-1]
        if not check_run_id.isdigit():
            return
        anns = self.get(f"/repos/{repo.full_name}/check-runs/{check_run_id}/annotations")
        if not isinstance(anns, list):
            return
        msgs = []
        for a in anns:
            if isinstance(a, dict) and a.get("annotation_level") == "failure" and a.get("message"):
                msgs.append(a["message"][:80])
            if len(msgs) >= 2:
                break
        repo.actions_errors = "; ".join(msgs) or None
