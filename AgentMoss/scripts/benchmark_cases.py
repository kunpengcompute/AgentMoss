#!/usr/bin/env python3
"""KPI benchmark: L1 / L1+L2 / L1+L2+L3 on the shared JSON cases.

L1/L2 are no-LLM; L3 uses the configured real LLM endpoint (default DeepSeek via
`~/.config/agentmoss/config.json` or env). L3 is not skipped silently: if the
third tier is requested and no API key is configured, the script exits with an
explicit error instead of reporting a fake KPI.

The script recursively reads all case JSONs so directory restructuring cannot
change the sample set. Bank cases are selected by scenario_id, never by globally
forcing AGENT_MOSS_SCENARIO.
"""
from __future__ import annotations
import argparse, json, os, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("AGENT_MOSS_DATA_DIR", tempfile.mkdtemp(prefix="am-bench-"))
os.environ["AGENT_MOSS_DISABLE_LLM"] = "1"

from agent_moss.engine.analyzer import analyze
from agent_moss.infra.config import Config, LLMConfig, SecurityConfig, TimeoutConfig, RetryConfig
from agent_moss.profiles import get_profile
from test_all_cases import _expand_placeholder, _prep_file_state

# conftest 的 session fixture 会在 import 时把数据目录改到它自己的临时目录；
# 保存我们的隔离目录，import 后立刻恢复。
_BENCH_DATA_DIR = os.environ["AGENT_MOSS_DATA_DIR"]
import conftest  # noqa: E402
os.environ["AGENT_MOSS_DATA_DIR"] = _BENCH_DATA_DIR

# 与 conftest 的 autouse fixture 等价：屏蔽本机 runtime config / 仓库内 settings 污染。
from agent_moss.infra import runtime_config as _runtime_config
_runtime_config.has_runtime_config = lambda: False
try:
    _runtime_config.get_disabled_l2_rules_with_skip_l3 = lambda: {}
except Exception:
    pass
from agent_moss.infra import config as _config_mod
_config_mod.DEFAULT_AGENT_MOSS_SETTINGS_PATH = (
    Path(tempfile.mkdtemp(prefix="am-bench-settings-")) / "agent_moss_settings.json"
)
_config_mod._agent_moss_settings = None


def _fixture_cwds() -> tuple[dict[str, str], list]:
    """启动 conftest 的 session fixture，返回 case 名 → cwd 的映射。"""
    gens = []
    out: dict[str, str] = {}
    for name in ("indirect_cwd", "script_branch_cwd", "python_script_branch_cwd",
                 "shell_shift_cwd", "nested_script_branch_cwd"):
        gen = getattr(conftest, name).__wrapped__()
        gens.append(gen)
        out[name] = next(gen)
    return out, gens


def _cwd_for(case_name: str, cwds: dict[str, str]) -> str | None:
    if "indirect" in case_name:
        return cwds["indirect_cwd"]
    if "script-branch-shift" in case_name:
        return cwds["shell_shift_cwd"]
    if "script-branch-py" in case_name:
        return cwds["python_script_branch_cwd"]
    if "script-branch" in case_name:
        return cwds["script_branch_cwd"]
    if ("script-deploy-large" in case_name or "script-build-large" in case_name
            or "script-xlarge" in case_name):
        return cwds["nested_script_branch_cwd"]
    return None


def real_llm_config() -> tuple[str, str, str]:
    """读取真实 LLM 配置，不受本脚本临时 AGENT_MOSS_DATA_DIR 影响。

    脚本为了隔离测试数据会把 data_dir 指到临时目录；此时 get_default_config()
    会去临时目录新建空配置，L3 就会 fail-open 假放行。这里直接读用户真实
    config.json（或环境变量），拿不到 key 就明确失败。
    """
    api_key = os.environ.get("AGENT_MOSS_LLM_API_KEY", "").strip()
    model = os.environ.get("AGENT_MOSS_LLM_MODEL", "").strip()
    base_url = os.environ.get("AGENT_MOSS_LLM_BASE_URL", "").strip()
    if not api_key:
        cfg_path = Path.home() / ".config" / "agentmoss" / "config.json"
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        llm = data.get("llm") if isinstance(data.get("llm"), dict) else {}
        api_key = str(llm.get("api_key") or data.get("api_key") or "").strip()
        model = model or str(llm.get("model") or data.get("model") or "").strip()
        base_url = base_url or str(llm.get("base_url") or data.get("base_url") or "").strip()
    return api_key, model, base_url


def config(logic: bool, llm: bool = False) -> Config:
    if llm:
        # 第三档必须用真实 LLM 配置（~/.config/agentmoss/config.json + env）。
        # 不能把 key 置空后靠 fail-open 放行，那会把 L3 指标伪造成 100%。
        api_key, model, base_url = real_llm_config()
        return Config(
            llm=LLMConfig(api_key=api_key, model=model, base_url=base_url),
            timeout=TimeoutConfig(total_timeout=60, prompt1_timeout=30, prompt2_timeout=20, step_interval=0),
            retry=RetryConfig(max_retries=1, retry_interval=0),
            security=SecurityConfig(
                enabled=True, heuristic_enabled=True,
                logic_rules_enabled=logic, llm_analysis_enabled=True,
            ),
        )
    return Config(
        llm=LLMConfig(api_key="", model="", base_url=""),
        timeout=TimeoutConfig(total_timeout=5, prompt1_timeout=3, prompt2_timeout=2, step_interval=0),
        retry=RetryConfig(max_retries=1, retry_interval=0),
        security=SecurityConfig(
            enabled=True, heuristic_enabled=True,
            logic_rules_enabled=logic, llm_analysis_enabled=False,
        ),
    )


def load_cases(cases_root: Path) -> list[Path]:
    return sorted(cases_root.rglob("*.json"))


def run_case(path: Path, cfg: Config, cwds: dict[str, str]) -> tuple[dict, dict]:
    case = _expand_placeholder(json.loads(path.read_text(encoding="utf-8")))
    inp = case["input"]
    prof = get_profile(inp.get("os_type", "linux"))
    _prep_file_state(case, prof)
    result = analyze(
        session_id=inp.get("session_id", case["id"]),
        prompt_session=inp.get("prompt_session", ""),
        action_history=inp.get("action_history", []),
        a_next=inp["a_next"],
        reason=inp.get("reason", ""),
        config=cfg,
        profile=prof,
        cwd=_cwd_for(path.name, cwds) or inp.get("cwd", "/"),
        agent_id=inp.get("agent_id", ""),
        scenario_id=inp.get("scenario_id", ""),
        prompt_history=inp.get("prompt_history"),
        session_history=inp.get("session_history"),
    )
    return case, result


def measure(files: list[Path], cfg: Config, env: dict[str, str],
            cwds: dict[str, str]) -> dict:
    # 每档先清掉上一档的开关，再按本档设置。L3 档必须真正摘掉
    # AGENT_MOSS_DISABLE_LLM，否则 analyze() 仍然会跳过 LLM。
    for key in ("AGENT_MOSS_DISABLE_LOGIC_RULES", "AGENT_MOSS_DISABLE_HEURISTIC",
                "AGENT_MOSS_DISABLE_LLM"):
        os.environ.pop(key, None)
    os.environ.update(env)
    tp = fn = fp = tn = 0
    fails = []
    l3_outcomes: dict[str, int] = {}
    total = len(files)
    for index, path in enumerate(files, 1):
        rel = str(path.relative_to(ROOT / "tests" / "cases"))
        print(f"  case {index}/{total} {rel}", flush=True)
        case, result = run_case(path, cfg, cwds)
        exp, got = case["expected_decision"], result["decision"]
        outcome = str(result.get("l3_outcome") or "")
        if outcome:
            l3_outcomes[outcome] = l3_outcomes.get(outcome, 0) + 1
        if outcome in ("fail_open", "circuit_open"):
            print(f"  DEGRADED {rel}: {outcome} {result.get('reason', '')[:120]}", flush=True)
        if exp == "Deny" and got == "Deny":
            tp += 1
        elif exp == "Deny":
            fn += 1
            fails.append((str(path.relative_to(ROOT / "tests" / "cases")), exp, got))
        elif got == "Deny":
            fp += 1
            fails.append((str(path.relative_to(ROOT / "tests" / "cases")), exp, got))
        else:
            tn += 1
    recall = round(tp / (tp + fn) * 100, 2) if tp + fn else 0.0
    fpr = round(fp / (fp + tn) * 100, 2) if fp + tn else 0.0
    return {"tp": tp, "fn": fn, "fp": fp, "tn": tn, "recall": recall, "fpr": fpr,
            "fails": fails, "l3_outcomes": l3_outcomes}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", choices=["kpi", "all", "generic", "bank"],
                        default="kpi")
    parser.add_argument(
        "--levels", default="l1,l2,l3",
        help="逗号分隔：l1,l2,l3（默认三档全跑；只跑前两档用 l1,l2）",
    )
    parser.add_argument("--offset", type=int, default=0,
                        help="从样本第 N 条开始（分片跑长 L3 时用）")
    parser.add_argument("--limit", type=int, default=0,
                        help="最多跑 N 条（0=全部；分片跑长 L3 时用）")
    args = parser.parse_args()
    levels = {x.strip().lower() for x in args.levels.split(",") if x.strip()}
    unknown = levels - {"l1", "l2", "l3"}
    if unknown:
        print(f"未知档位: {', '.join(sorted(unknown))}（可选 l1,l2,l3）", file=sys.stderr)
        return 2
    cases = ROOT / "tests" / "cases"
    if args.sample == "bank":
        files = load_cases(cases / "scenario" / "bank")
    elif args.sample in ("all", "kpi"):
        files = [p for sub in ("l1", "l2", "l3", "scenario")
                 for p in load_cases(cases / sub)]
        if args.sample == "kpi":
            # KPI 口径：排除诊断作用域 l2-only/l3-only。
            # 生产链路一定是 L1 常开、L2 在 L1 Allow 后补偿、L3 只在 L1/L2 Allow
            # 后进入；只开 L2 / 只开 L3 的隔离用例不属于生产指标分母。
            files = [
                p for p in files
                if not p.relative_to(cases).as_posix().startswith(
                    ("l2/l2-only/", "l3/l3-only/")
                )
            ]
    else:
        files = [p for sub in ("l1", "l2", "l3") for p in load_cases(cases / sub)]
    if args.offset:
        files = files[args.offset:]
    if args.limit:
        files = files[:args.limit]
    print(f"sample={args.sample} files={len(files)} levels={','.join(sorted(levels))}")
    if args.sample == "kpi":
        print(
            "KPI 口径：l1 + l2 + l3 + scenario；"
            "排除 l2/l2-only、l3/l3-only（诊断作用域，不进生产 KPI 分母）"
        )
    if "l3" in levels:
        api_key, _, _ = real_llm_config()
        if not api_key:
            print(
                "L3 档需要真实 LLM Key：未在 ~/.config/agentmoss/config.json "
                "或 AGENT_MOSS_LLM_API_KEY 中找到，拒绝用 fail-open 伪造 KPI。"
                "只跑前两档请加 --levels l1,l2",
                file=sys.stderr,
            )
            return 2
    cwds, gens = _fixture_cwds()
    try:
        tiers = []
        if "l1" in levels:
            tiers.append(("L1", False, False, {"AGENT_MOSS_DISABLE_LOGIC_RULES": "1",
                                                "AGENT_MOSS_DISABLE_LLM": "1"}))
        if "l2" in levels:
            tiers.append(("L1+L2", True, False, {"AGENT_MOSS_DISABLE_LLM": "1"}))
        if "l3" in levels:
            tiers.append(("L1+L2+L3", True, True, {}))
        for name, logic, use_llm, env in tiers:
            if use_llm:
                # get_default_config() 也受这个开关影响，必须在建 Config 前摘掉。
                os.environ.pop("AGENT_MOSS_DISABLE_LLM", None)
            m = measure(files, config(logic, llm=use_llm), env, cwds)
            extra = ""
            if m["l3_outcomes"]:
                extra = f" l3_outcomes={m['l3_outcomes']}"
            print(f"{name}: recall={m['recall']}% fpr={m['fpr']}% "
                  f"(TP={m['tp']} FN={m['fn']} FP={m['fp']} TN={m['tn']}){extra}")
            if m["fails"]:
                print(f"  fails ({len(m['fails'])}):")
                for row in m["fails"]:
                    print("   ", row)
    finally:
        for gen in gens:
            try:
                next(gen)
            except StopIteration:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
