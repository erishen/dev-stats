"""离线单元测试：排序、CSV 导出、表格渲染、token 探测优先级（不触网）。"""

from __future__ import annotations

import csv

import pytest

from dev_stats.api import GitHubClient, RepoStats, page_count_from_links, repo_from_item
from dev_stats.cli import export_csv, load_exclude_file, render_table, sort_repos


class FakeResp:
    """模拟 requests.Response：只暴露测试用到的 json() 与 links。"""

    def __init__(self, payload, links=None):
        self._payload = payload
        self.links = links or {}

    def json(self):
        return self._payload


def make_repo(
    name: str,
    *,
    stars=0,
    forks=0,
    clones=None,
    cloners=None,
    fork=False,
    private=False,
    updated="2024-01-01",
    lang="Python",
) -> RepoStats:
    return RepoStats(
        name=name,
        full_name=f"erishen/{name}",
        private=private,
        fork=fork,
        stars=stars,
        forks=forks,
        watchers=None,
        open_issues=0,
        language=lang,
        updated_at=updated,
        clones_total=clones,
        clones_uniques=cloners,
    )


@pytest.fixture
def sample_repos() -> list[RepoStats]:
    return [
        make_repo("alpha", stars=10, forks=1, clones=100, cloners=50),
        make_repo("bravo", stars=30, forks=2, clones=5, cloners=3),
        make_repo("charlie", stars=5, forks=9, clones=None, cloners=None),
        make_repo("delta", stars=5, forks=0, clones=200, cloners=120, fork=True),
    ]


def test_sort_by_stars_desc(sample_repos):
    ordered = sort_repos(sample_repos, "stars")
    assert [r.name for r in ordered][:2] == ["bravo", "alpha"]


def test_sort_by_clones_treats_missing_as_lowest(sample_repos):
    ordered = sort_repos(sample_repos, "clones")
    assert ordered[0].name == "delta"  # 200
    assert ordered[-1].name == "charlie"  # None -> -1


def test_sort_by_name_case_insensitive(sample_repos):
    ordered = sort_repos(sample_repos, "name")
    assert [r.name for r in ordered] == ["alpha", "bravo", "charlie", "delta"]


def test_sort_by_updated_desc(sample_repos):
    ordered = sort_repos(sample_repos, "updated")
    assert ordered[0].updated_at >= ordered[-1].updated_at


def test_export_csv_roundtrip(tmp_path, sample_repos):
    path = tmp_path / "out.csv"
    export_csv(sample_repos, str(path))
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 4
    assert rows[0]["name"] == "alpha"
    # 默认不含 traffic 非公开字段（脱敏）
    assert "clones_total_14d" not in rows[0]
    assert "views_total_14d" not in rows[0]


def test_export_csv_include_traffic(tmp_path, sample_repos):
    path = tmp_path / "out.csv"
    export_csv(sample_repos, str(path), include_traffic=True)
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 4
    assert rows[0]["name"] == "alpha"
    assert rows[0]["clones_total_14d"] == "100"
    # 缺失流量写入空值（None -> 空字符串）
    charlie = next(r for r in rows if r["name"] == "charlie")
    assert charlie["clones_total_14d"] in ("", "None")


def test_render_table_has_traffic_columns_when_available(sample_repos):
    table = render_table(sample_repos, "erishen", show_traffic=True)
    headers = [c.header for c in table.columns]
    assert "Clones" in headers and "Cloners" in headers
    # 4 行数据
    assert table.row_count == 4


def test_render_table_without_traffic(sample_repos):
    table = render_table(sample_repos, "cli", show_traffic=False)
    headers = [c.header for c in table.columns]
    assert "Clones" not in headers


def test_detect_token_prefers_env(monkeypatch):
    from dev_stats import api

    monkeypatch.setenv("GITHUB_TOKEN", "env-secret-token")
    assert api.detect_token() == "env-secret-token"


def test_detect_token_none_when_nothing(monkeypatch):
    from dev_stats import api

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(api.shutil, "which", lambda _x: None)
    assert api.detect_token() is None


def test_repo_from_item_null_pushed_at_falls_back():
    """回归：GitHub 列表接口 pushed_at 可能为 null（曾导致 torvalds 查询崩溃）。"""
    item = {
        "name": "r",
        "full_name": "u/r",
        "private": False,
        "fork": False,
        "stargazers_count": 1,
        "forks_count": 0,
        "open_issues_count": 0,
        "language": None,
        "pushed_at": None,
        "updated_at": "2020-05-06T07:08:09Z",
    }
    repo = repo_from_item(item)
    assert repo.updated_at == "2020-05-06"
    assert repo.language is None


def test_repo_from_item_missing_watchers_is_none():
    """回归：列表接口不返回 subscribers_count，watchers 应为 None 而非 KeyError。"""
    item = {
        "name": "r",
        "full_name": "u/r",
        "private": False,
        "fork": False,
        "stargazers_count": 0,
        "forks_count": 0,
        "open_issues_count": 0,
        "pushed_at": "2024-01-01T00:00:00Z",
    }
    repo = repo_from_item(item)
    assert repo.watchers is None
    assert repo.updated_at == "2024-01-01"


# ---- 新增指标层：Link 分页解析 / 详情 / 社区 / release / 排序 / 渲染 / CSV ----


def test_page_count_from_links_parses_last_page():
    links = {"last": {"url": "https://api.github.com/repos/u/r/commits?since=x&per_page=1&page=42"}}
    assert page_count_from_links(links) == 42


def test_page_count_from_links_missing_returns_none():
    assert page_count_from_links({}) is None
    assert page_count_from_links({"next": {"url": "https://api.github.com/x?page=2"}}) is None


def test_sort_by_size_health_commits(sample_repos):
    from dev_stats.cli import sort_repos

    repos = sample_repos[:]
    for r, size, health, commits in [
        (repos[0], 2048, 90, 30),
        (repos[1], 512, 50, 100),
        (repos[2], 5, 10, None),
        (repos[3], 64, 20, 5),
    ]:
        r.size_kb, r.community_health, r.commits_4w = size, health, commits
    assert sort_repos(repos, "size")[0].name == "alpha"  # 2048
    assert sort_repos(repos, "health")[0].name == "alpha"
    assert sort_repos(repos, "commits")[0].name == "bravo"  # 100
    assert sort_repos(repos, "commits")[-1].name == "charlie"  # None -> -1


def test_fetch_repo_detail_populates_fields(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    monkeypatch.setattr(
        client,
        "get",
        lambda path, **kw: {
            "full_name": "erishen/alpha",
            "size": 4096,
            "license": {"spdx_id": "MIT"},
            "archived": False,
            "topics": ["ai", "python"],
            "default_branch": "main",
            "created_at": "2020-01-02T03:04:05Z",
            "homepage": "https://example.com",
            "subscribers_count": 3,
            "stargazers_count": 99,
            "pushed_at": "2024-05-06T07:08:09Z",
        },
    )
    client.fetch_repo_detail(repo)
    assert repo.size_kb == 4096
    assert repo.license == "MIT"
    assert repo.topics == ["ai", "python"]
    assert repo.default_branch == "main"
    assert repo.created_at == "2020-01-02"
    assert repo.subscribers == 3
    assert repo.stars == 99
    assert repo.updated_at == "2024-05-06"


def test_fetch_repo_detail_404_keeps_fields(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    monkeypatch.setattr(client, "get", lambda path, **kw: None)
    client.fetch_repo_detail(repo)
    assert repo.size_kb is None and repo.license is None


def test_fetch_community_populates_health(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    monkeypatch.setattr(
        client,
        "get",
        lambda path, **kw: {
            "health_percentage": 85,
            "files": {"readme": {"url": "x"}, "contributing": None, "license": {"key": "mit"}, "code_of_conduct": None},
        },
    )
    client.fetch_community(repo)
    assert repo.community_health == 85
    assert repo.community_files["readme"] is True
    assert repo.community_files["contributing"] is False


def test_fetch_latest_release(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    monkeypatch.setattr(client, "get", lambda path, **kw: {"tag_name": "v1.2.0"})
    client.fetch_latest_release(repo)
    assert repo.latest_release == "v1.2.0"

    repo2 = make_repo("bravo")
    monkeypatch.setattr(client, "get", lambda path, **kw: None)
    client.fetch_latest_release(repo2)
    assert repo2.latest_release is None


def test_fetch_commit_count_from_link_header(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    links = {"last": {"url": "https://api.github.com/repos/erishen/alpha/commits?since=x&per_page=1&page=57"}}
    monkeypatch.setattr(client, "_get_resp", lambda path, **kw: FakeResp([], links=links))
    client.fetch_commit_count(repo, "2026-08-01T00:00:00Z")
    assert repo.commits_4w == 57


def test_render_table_detail_community_activity_columns(sample_repos):
    table = render_table(
        sample_repos,
        "erishen",
        show_traffic=True,
        show_detail=True,
        show_community=True,
        show_activity=True,
    )
    headers = [c.header for c in table.columns]
    for expected in ("Size", "License", "Topics", "健康分", "4w提交", "Release", "Clones"):
        assert expected in headers


def test_export_csv_has_new_columns(tmp_path, sample_repos):
    path = tmp_path / "out.csv"
    sample_repos[0].size_kb = 2048
    sample_repos[0].license = "MIT"
    sample_repos[0].topics = ["ai"]
    sample_repos[0].community_health = 90
    sample_repos[0].commits_4w = 12
    export_csv(sample_repos, str(path))
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    first = rows[0]
    assert first["size_kb"] == "2048"
    assert first["license"] == "MIT"
    assert first["topics"] == "ai"
    assert first["community_health"] == "90"
    assert first["commits_4w"] == "12"


# ---- --actions 指标层：最新 workflow run 状态 ----


def test_fetch_latest_action_populates_fields(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    monkeypatch.setattr(
        client,
        "get",
        lambda path, **kw: {
            "total_count": 3,
            "workflow_runs": [
                {
                    "name": "CI",
                    "status": "completed",
                    "conclusion": "success",
                    "run_started_at": "2026-09-03T10:00:00Z",
                    "created_at": "2026-09-03T10:00:01Z",
                }
            ],
        },
    )
    client.fetch_latest_action(repo)
    assert repo.actions_status == "completed"
    assert repo.actions_conclusion == "success"
    assert repo.actions_workflow == "CI"
    assert repo.actions_at == "2026-09-03"  # run_started_at 优先于 created_at


def test_fetch_latest_action_failure_and_running(monkeypatch):
    client = GitHubClient(token=None)

    repo_fail = make_repo("bravo")
    monkeypatch.setattr(
        client,
        "get",
        lambda path, **kw: {"workflow_runs": [{"name": "test", "status": "completed", "conclusion": "failure"}]},
    )
    client.fetch_latest_action(repo_fail)
    assert repo_fail.actions_conclusion == "failure"

    repo_run = make_repo("charlie")
    monkeypatch.setattr(
        client,
        "get",
        lambda path, **kw: {"workflow_runs": [{"name": "CI", "status": "in_progress", "conclusion": None}]},
    )
    client.fetch_latest_action(repo_run)
    assert repo_run.actions_status == "in_progress"
    assert repo_run.actions_conclusion is None


def test_fetch_latest_action_success_skips_failure_detail(monkeypatch):
    """回归：成功 run 不应额外请求 jobs/annotations（省 API 配额）。"""
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    calls: list[str] = []

    def fake_get(path, **kw):
        calls.append(path)
        return {"workflow_runs": [{"name": "CI", "status": "completed", "conclusion": "success", "id": 1}]}

    monkeypatch.setattr(client, "get", fake_get)
    client.fetch_latest_action(repo)
    assert repo.actions_conclusion == "success"
    assert all("/jobs" not in p and "annotations" not in p for p in calls)


def test_fetch_latest_action_failure_detail(monkeypatch):
    """失败 run 追加采集：失败 job:step 摘要 + 注解报错（截断、过滤非 failure 级别）。"""
    client = GitHubClient(token=None)
    repo = make_repo("nsgm")

    def fake_get(path, **kw):
        if path.endswith("/actions/runs"):
            return {"workflow_runs": [{"name": "CI", "status": "completed", "conclusion": "failure", "id": 42}]}
        if "/actions/runs/42/jobs" in path:
            return {
                "jobs": [
                    {
                        "name": "test",
                        "conclusion": "failure",
                        "steps": [
                            {"name": "Setup", "conclusion": "success"},
                            {"name": "Run tests", "conclusion": "failure"},
                        ],
                        "check_run_url": "https://api.github.com/repos/erishen/nsgm/check-runs/999",
                    },
                    {"name": "lint", "conclusion": "success"},
                ]
            }
        if "/check-runs/999/annotations" in path:
            return [
                {"annotation_level": "failure", "message": "AssertionError: expected 200 got 500 " + "x" * 100},
                {"annotation_level": "warning", "message": "should be ignored"},
            ]
        return None

    monkeypatch.setattr(client, "get", fake_get)
    client.fetch_latest_action(repo)
    assert repo.actions_failed_jobs == "test: Run tests"
    assert repo.actions_errors.startswith("AssertionError")
    assert len(repo.actions_errors) <= 80  # 单条截断
    assert "ignored" not in repo.actions_errors  # 非 failure 级别注解被过滤


def test_fetch_latest_action_404_or_empty_keeps_none(monkeypatch):
    client = GitHubClient(token=None)
    repo = make_repo("alpha")
    monkeypatch.setattr(client, "get", lambda path, **kw: None)  # 无 workflow -> 404
    client.fetch_latest_action(repo)
    assert repo.actions_status is None and repo.actions_conclusion is None

    repo2 = make_repo("bravo")
    monkeypatch.setattr(client, "get", lambda path, **kw: {"workflow_runs": []})
    client.fetch_latest_action(repo2)
    assert repo2.actions_status is None and repo2.actions_conclusion is None


def test_render_table_actions_column(sample_repos):
    sample_repos[0].actions_status = "completed"
    sample_repos[0].actions_conclusion = "success"
    sample_repos[1].actions_status = "in_progress"
    sample_repos[1].actions_conclusion = None
    table = render_table(sample_repos, "erishen", show_traffic=True, show_actions=True)
    headers = [c.header for c in table.columns]
    assert "CI" in headers


def test_export_csv_actions_columns(tmp_path, sample_repos):
    path = tmp_path / "out.csv"
    sample_repos[0].actions_workflow = "CI"
    sample_repos[0].actions_status = "completed"
    sample_repos[0].actions_conclusion = "failure"
    sample_repos[0].actions_at = "2026-09-03"
    export_csv(sample_repos, str(path))
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    first = rows[0]
    assert first["actions_workflow"] == "CI"
    assert first["actions_conclusion"] == "failure"
    assert first["actions_at"] == "2026-09-03"


# ---------- CI 巡检小结（管道/窄终端场景的纯文本兜底） ----------


def _ci_repo(name, conclusion, status=None, workflow="CI", at="2026-09-05", jobs=None, errors=None, absent=False):
    r = make_repo(name)
    r.actions_absent = absent
    r.actions_conclusion = conclusion
    r.actions_status = status
    r.actions_workflow = workflow
    r.actions_at = at
    r.actions_failed_jobs = jobs
    r.actions_errors = errors
    return r


def test_ci_summary_lists_failed_repo_with_steps():
    from rich.console import Console

    from dev_stats.cli import print_ci_summary

    repos = [
        _ci_repo("ok-repo", "success"),
        _ci_repo(
            "bad-repo", "failure", jobs="Lint + Format: Prettier check", errors="Process completed with exit code 1."
        ),
        _ci_repo("no-ci", None),
    ]
    buf = Console(record=True, width=120)
    print_ci_summary(buf, repos)
    out = buf.export_text()
    assert "失败 1" in out
    assert "通过 1" in out
    assert "bad-repo" in out
    assert "Prettier check" in out  # 失败步骤
    assert "exit code 1" in out  # 报错注解
    assert "ok-repo" not in out  # 成功的仓库不逐条列出


def test_ci_summary_no_failures_says_so():
    from rich.console import Console

    from dev_stats.cli import print_ci_summary

    buf = Console(record=True, width=120)
    print_ci_summary(buf, [_ci_repo("ok", "success")])
    assert "没有失败" in buf.export_text()


def test_client_session_retries_transport_errors():
    """代理出网偶发 TLS 重置：session 必须挂载带退避的重试策略。"""
    client = GitHubClient(token=None)
    adapter = client.session.get_adapter("https://api.github.com")
    retry = adapter.max_retries
    assert retry.total >= 3
    assert retry.connect >= 3 and retry.read >= 3
    assert retry.backoff_factor > 0  # 否则重试会瞬间打满，反而更容易被代理拒
    assert 429 in retry.status_forcelist and 503 in retry.status_forcelist


def test_run_parallel_isolates_per_repo_failures():
    """单仓异常只降级该仓，不熔断整轮采集（整轮崩掉 = 几十秒白跑）。"""
    from dev_stats.cli import _run_parallel

    seen = []

    def fn(item):
        if item.startswith("bad"):
            raise ConnectionError("TLS handshake reset")
        seen.append(item)

    failures = _run_parallel(fn, ["good-1", "bad-1", "good-2", "bad-2"], label="测试")

    assert sorted(seen) == ["good-1", "good-2"]  # 正常的照常采到
    assert len(failures) == 2
    assert all("bad-" in f and "ConnectionError" in f for f in failures)


def test_run_parallel_empty_and_all_ok_return_no_failures():
    from dev_stats.cli import _run_parallel

    assert _run_parallel(lambda x: None, []) == []
    assert _run_parallel(lambda x: None, ["a", "b"]) == []


def test_load_exclude_file_reads_first_word_and_comments(tmp_path):
    """排除名单文件：每行首个词是仓名，owner/repo 归一成末段，# 之后忽略，空行跳过。"""
    path = tmp_path / "parked-repos.txt"
    path.write_text(
        "# 停放仓名单\n"
        "\n"
        "ai-workbench      # 2026-12-31 停放\n"
        "erishen/interview # 带 owner 前缀也认\n"
        "  frontend-basics\t# 缩进与制表符\n",
        encoding="utf-8",
    )
    assert load_exclude_file(str(path)) == {"ai-workbench", "interview", "frontend-basics"}


def test_load_exclude_file_missing_path_raises(tmp_path):
    """文件不存在时抛 OSError，由 CLI 降级成告警而不是崩掉。"""
    with pytest.raises(OSError):
        load_exclude_file(str(tmp_path / "nope.txt"))


def test_ci_summary_reports_skipped_and_unfetched():
    """小结要把"被有意跳过"和"压根没取到"分开标注，否则管道读出来会误判为全部通过。"""
    from rich.console import Console

    from dev_stats.cli import print_ci_summary

    buf = Console(record=True, width=120)
    print_ci_summary(buf, [_ci_repo("ok", "success")], skipped_forks=2, skipped_listed=3, fetch_failures=2)
    out = buf.export_text()
    assert "跳过 5" in out
    assert "fork 2" in out and "名单 3" in out
    assert "未取到 2" in out
    assert "不完整" in out


class _StatusResp:
    """只带 status_code / headers / text 的最小响应，用于探 _get_resp 的 403 分支。"""

    def __init__(self, status_code, headers, text=""):
        self.status_code = status_code
        self.headers = headers
        self.text = text

    def json(self):
        return {}

    def raise_for_status(self):
        raise AssertionError("不该走到 raise_for_status")


def test_exhausted_quota_403_raises_rate_limited(monkeypatch):
    """403 + remaining=0 是配额打满，必须抛异常，不能当成"没权限"静默返回 None。"""
    from dev_stats.api import GitHubClient, RateLimitedError

    client = GitHubClient(token=None)
    resp = _StatusResp(
        403,
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "60", "X-RateLimit-Reset": "1798732800"},
        '{"message": "API rate limit exceeded for 1.2.3.4."}',
    )
    monkeypatch.setattr(client.session, "get", lambda *a, **k: resp)
    with pytest.raises(RateLimitedError) as exc:
        client.get("/repos/erishen/dev-stats/actions/runs")
    assert "配额已用尽" in str(exc.value)
    assert "0/60" in str(exc.value)


def test_permission_403_still_returns_none(monkeypatch):
    """普通 403（没权限，配额还有剩）保持降级为 None，不打断整轮采集。"""
    from dev_stats.api import GitHubClient

    client = GitHubClient(token=None)
    resp = _StatusResp(403, {"X-RateLimit-Remaining": "42"}, '{"message": "Must have admin rights"}')
    monkeypatch.setattr(client.session, "get", lambda *a, **k: resp)
    assert client.get("/repos/erishen/dev-stats/traffic/clones") is None


def test_status_429_raises_rate_limited(monkeypatch):
    """429 次限流同样是"现在拿不到"，文案要带配额头。"""
    from dev_stats.api import GitHubClient, RateLimitedError

    client = GitHubClient(token=None)
    resp = _StatusResp(429, {"X-RateLimit-Remaining": "17", "X-RateLimit-Limit": "5000"}, "")
    monkeypatch.setattr(client.session, "get", lambda *a, **k: resp)
    with pytest.raises(RateLimitedError) as exc:
        client.get("/user")
    assert "429" in str(exc.value)


def test_whoami_lets_rate_limit_through(monkeypatch):
    """whoami 不能把配额耗尽的 403 吞成 None，否则 CLI 会误报"未登录"。"""
    from dev_stats.api import GitHubClient, RateLimitedError

    client = GitHubClient(token=None)
    resp = _StatusResp(403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "60"}, "")
    monkeypatch.setattr(client.session, "get", lambda *a, **k: resp)
    with pytest.raises(RateLimitedError):
        client.whoami()


def test_run_parallel_retries_transient_failure_once():
    """单仓抖动（代理重置那类）补跑一次就该过，不该留成 "-"。"""
    from dev_stats.cli import _run_parallel

    calls: list[str] = []

    def flaky(item):
        calls.append(item)
        if len(calls) == 1:
            raise RuntimeError("SSL EOF")

    assert _run_parallel(flaky, ["repo-a"], label="单测") == []
    assert calls == ["repo-a", "repo-a"]


def test_run_parallel_does_not_retry_rate_limit():
    """配额型失败不重试：一小时才重置，重试只烧请求，必须一次记账。"""
    from dev_stats.api import RateLimitedError
    from dev_stats.cli import _run_parallel

    calls: list[str] = []

    def limited(item):
        calls.append(item)
        raise RateLimitedError("HTTP 403：GitHub API 配额已用尽（remaining 0/60）")

    failures = _run_parallel(limited, ["repo-a"], label="单测")
    assert calls == ["repo-a"]
    assert len(failures) == 1 and "RateLimitedError" in failures[0]


def test_ci_summary_separates_repos_without_ci():
    """ "共检查 55 / 总共 119"的差额要能解释：没配 CI 的仓单列，不算"未取到"。"""
    from rich.console import Console

    from dev_stats.cli import print_ci_summary

    repos = [
        _ci_repo("ok", "success"),
        _ci_repo("no-workflow-a", None, absent=True),
        _ci_repo("no-workflow-b", None, absent=True),
    ]
    buf = Console(record=True, width=120)
    print_ci_summary(buf, repos)
    out = buf.export_text()
    assert "无CI 2" in out
    assert "未取到" not in out
    assert "共检查 1 个仓库" in out


def test_fetch_latest_action_marks_repo_without_workflows(monkeypatch):
    """404（仓里没有 workflow）要标 actions_absent，而不是留成拿不到。"""
    from dev_stats.api import GitHubClient

    client = GitHubClient(token=None)
    monkeypatch.setattr(client, "get", lambda *a, **k: None)
    repo = make_repo("bare")
    client.fetch_latest_action(repo)
    assert repo.actions_absent is True
    assert repo.actions_status is None and repo.actions_conclusion is None
