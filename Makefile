.PHONY: help sync run test lint lint-fix fmt check lock-standalone csv juejin segmentfault report actions clean

# 本机 shell 里常驻 UV_DEFAULT_INDEX=<国内镜像>，而 uv 会把"解析时用的索引"写进锁
# （registry + 每个产物 URL），所以任何一次 uv 解析都会把镜像地址烤回 uv.lock——
# 连上一层 work/python 的 workspace 锁也会一起被重染。这里把索引钉成官方，
# 免得前面的清洗成果被下一次 make 覆盖；需要镜像加速时显式覆盖即可：
#   make check UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple/
# 注意用 := 而不是 ?=：环境里已经存在的 UV_DEFAULT_INDEX 会让 ?= 直接沿用镜像值，
# 必须强制覆盖；命令行上显式给值仍然优先（make 的命令行变量最高优先级）。
export UV_DEFAULT_INDEX := https://pypi.org/simple

# 默认 GitHub 用户名：无 gh 登录 / GITHUB_TOKEN 时 dev-stats 必须显式 --user，
# 否则直接"未指定 --user，且未检测到登录态"退出。可用 make ... USER=其它 覆盖。
DEFAULT_USER ?= erishen

# 老仓 CI 噪音：静态排除名单（可用 make ... EXCLUDE=a,b 覆盖）
EXCLUDE ?= wildsKick,king-power,skeleton-ssr

# 停放仓名单：individular-invest/tools/parked-repos.txt —— 本地目录已搬进
# individular-backup、不再维护的仓。单独 clone 本仓时该文件不存在，自动跳过。
PARKED_FILE ?= ../../../tools/parked-repos.txt
PARKED_ARG = $(if $(wildcard $(PARKED_FILE)),--exclude-file $(PARKED_FILE),)

# 默认目标：从带 ## 注释的行提取并列出所有可用命令
help:
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  \033[36m%-9s\033[0m %s\n", $$1, $$2}'

# 安装/同步依赖（含 dev 组的 pytest/ruff）。uv 走 workspace 根的统一锁文件
sync: ## 同步依赖（uv sync）
	uv sync

run: ## 运行 CLI，透传参数：make run ARGS="--sort clones --limit 10"
	@uv run dev-stats $(ARGS)

test: ## 跑离线单测（不触网，token 探测与 API 字段回归均有 mock 用例）
	uv run pytest -q

# lint 与 check 里的 format --check 分开：只校验不自动改文件，
# 避免"跑个检查"却悄悄重排全仓库代码
lint: ## ruff 静态检查（不改代码）
	uv run ruff check src tests

lint-fix: ## ruff 检查并自动修复可修项
	uv run ruff check --fix src tests

fmt: ## ruff format 格式化 src 与 tests
	uv run ruff format src tests

check: ## 提交/收尾前一把梭：lint + 格式校验 + 测试
	@$(MAKE) --no-print-directory lint
	uv run ruff format --check src tests
	@$(MAKE) --no-print-directory test

# 锁校验必须换到"独立副本"里做：站在仓里跑 `uv lock --check` 校验的是上一层
# work/python 的工作区锁，不是仓里提交的这份 uv.lock（CI 独立 clone 时用的才是它）。
lock-standalone: ## 在独立副本里校验仓内 uv.lock 与 pyproject 是否同步（绕开 workspace 锁）
	@scripts/check-lock-standalone.sh

# output/ 已在 .gitignore 中（运行时数据导出，不入库）
# 与 juejin/actions/ci 一致支持 ARGS 透传：容器/无 gh 登录时可用
# make csv ARGS="--user erishen"，或覆盖默认参数 make csv ARGS="--no-html"
# 导出类目标同样跳过停放仓（PARKED_ARG），保持与 actions/ci 口径一致：
# 停放仓流量≈0、也不再维护，混进 CSV 只会稀释 clone/活跃度分析。
# 需要全量快照时用 make csv PARKED_FILE= 关掉。
csv: ## 导出仓库公开统计到 output/stats.csv（含详情/社区/活跃度，--no-traffic 不采流量所以快；不含 clone 列，按最近更新排序；同时生成 stats-preview.html）
	@mkdir -p output
	@uv run dev-stats --sort updated --detail --community --activity --no-traffic --csv output/stats.csv $(PARKED_ARG) $(if $(ARGS),$(ARGS))

csv-traffic: ## 导出含 clone/views 流量的完整统计（= csv + 流量采集 + --include-traffic；clone/热度分析必须用这个）
	@mkdir -p output
	@uv run dev-stats --sort clones --detail --community --activity --include-traffic --csv output/stats.csv $(PARKED_ARG) $(if $(ARGS),$(ARGS))

# 内容平台查询：默认按日均阅读（传播效率）排序；可加 ARGS 覆盖，
# 如 make juejin ARGS="--sort views --limit 5" 或 make segmentfault ARGS="--csv sf.csv"
juejin: ## 查掘金文章阅读/点赞/评论（默认 --sort daily，可 ARGS 覆盖）
	@uv run dev-stats juejin $(if $(ARGS),$(ARGS),--sort daily)

segmentfault: ## 查思否文章阅读/访客/点赞/收藏/评论（默认 --sort daily，可 ARGS 覆盖）
	@uv run dev-stats segmentfault $(if $(ARGS),$(ARGS),--sort daily)

report: ## 汇总掘金 + 思否，按母文章合并对比（默认 --sort daily，可 ARGS 覆盖）
	@uv run dev-stats report $(if $(ARGS),$(ARGS),--sort daily)

# CI 巡检：默认排除 fork、按最近推送排序（先看最近活跃仓库的 CI 是否挂了），
# 失败仓库自动带出失败步骤与报错注解；可 ARGS 覆盖，如 make actions ARGS="--limit 20"
actions: ## 巡检各仓库 CI 状态（--actions，默认排除 fork 与老仓 CI 噪音，按最近推送排序，可 ARGS 覆盖）
	@uv run dev-stats --user $(DEFAULT_USER) --actions --no-forks --sort updated --exclude $(EXCLUDE) $(PARKED_ARG) $(if $(ARGS),$(ARGS))

# 只巡检 CI：跳过流量采集与 97 行仓库大表，仅输出「CI 巡检小结」。
# 表格在窄终端/管道里会把 CI 列挤成 "-"，Agent 调用请用这个目标。
ci: ## 只输出 CI 巡检小结（跳过流量采集与仓库大表，输出短、速度快，适合 Agent/管道）
	@uv run dev-stats --user $(DEFAULT_USER) --ci-only --no-forks --sort updated --exclude $(EXCLUDE) $(PARKED_ARG) $(if $(ARGS),$(ARGS))

# 遵守"不永久删除"约定：缓存与构建产物一律移进废纸篓（可恢复），不用 rm -rf
clean: ## 将测试/格式缓存与构建产物移入废纸篓
	@for d in .pytest_cache .ruff_cache dist build; do \
		[ -d $$d ] || continue; \
		mv $$d ~/.Trash/dev-stats-$$d-$$(date +%Y%m%d-%H%M%S) && echo "已移入废纸篓: $$d"; \
	done
	@find src tests -type d -name __pycache__ 2>/dev/null | while read d; do \
		mv $$d ~/.Trash/dev-stats-$$(echo $$d | tr / -)-$$(date +%s) && echo "已移入废纸篓: $$d"; \
	done; true
